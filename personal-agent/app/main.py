from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import agent, db, dsh, llm, mcp, memory, retrieval, router, skills, tools
from . import library
from .config import settings
from .docmeta import clean_text
from .prompts import build_system, build_user_message

log = logging.getLogger("api")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    await db.connect()
    settings.upload_temp_dir.mkdir(parents=True, exist_ok=True)
    settings.docs_dir.mkdir(parents=True, exist_ok=True)
    settings.skills_dir.mkdir(parents=True, exist_ok=True)
    if settings.skills_enabled:
        log.info(
            "技能：%d 个已加载（%s）%s",
            len(skills.registry.enabled()),
            settings.skills_dir,
            "，允许执行自带脚本" if settings.skills_allow_exec else "",
        )
        for problem in skills.registry.errors():
            log.warning("技能有问题：%s", problem)
    log.info(
        "启动完成 local=%s embed=%s strong=%s dsh=%s",
        settings.local_chat_model,
        settings.local_embed_model,
        settings.strong_ready,
        settings.dsh_enabled,
    )
    if settings.api_token:
        log.info("鉴权：已开启（API_TOKEN 已设置）")
    else:
        log.warning(
            "鉴权：**已关闭**（API_TOKEN 为空）。能连上本端口的任何人都可以读写资料库，"
            "请勿把该端口映射到公网"
        )
    # MCP 服务器在后台连：某个服务器卡住（比如 uvx 首次下载）不能拖住 API 启动，
    # 否则 healthcheck 会一直失败，整个服务被判定为不健康。
    mcp_task: asyncio.Task | None = None
    if settings.mcp_enabled:
        async def _boot_mcp() -> None:
            try:
                await mcp.manager.load(settings.mcp_config)
            except Exception as exc:  # noqa: BLE001
                log.warning("MCP 初始化失败：%s", exc)

        mcp_task = asyncio.create_task(_boot_mcp())

    try:
        yield
    finally:
        if mcp_task is not None and not mcp_task.done():
            mcp_task.cancel()
        await mcp.manager.close()
        await db.close()


app = FastAPI(title="personal-agent", version="0.1.0", lifespan=lifespan)


def require_token(
    authorization: Annotated[str | None, Header()] = None,
    x_api_token: Annotated[str | None, Header()] = None,
) -> None:
    # API_TOKEN 留空 = 关闭鉴权。此时的边界是"能连上这个端口的人都能读写资料库"，
    # 只适合本机访问或可信内网，端口绝不能往公网映射。
    if not settings.api_token:
        return
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif x_api_token:
        token = x_api_token.strip()
    if not secrets.compare_digest(token, settings.api_token):
        raise HTTPException(401, "token 无效")


AUTH = [Depends(require_token)]


class AskRequest(BaseModel):
    text: str
    session_id: str = "main"
    client_id: str = "unknown"


class AskResponse(BaseModel):
    route: str
    reason: str
    answer: str
    citations: list[dict] = []
    degraded: bool = False
    tool_calls: list[dict] = []
    steps: int = 1


class ToolCallRequest(BaseModel):
    name: str
    args: dict = {}


class TaskRequest(BaseModel):
    task: str
    workspace: str = ""


class DocChatRequest(BaseModel):
    question: str
    thread_id: int | None = None


class DocPatch(BaseModel):
    title_zh: str | None = None
    title_en: str | None = None
    category: str | None = None
    summary: str | None = None
    tags: list[str] | None = None


DOC_CHAT_HINT = """

## 本次任务
用户正在读《{title}》这份文档，只针对它提问。
- 只依据上面检索到的**这一份文档**的片段回答；文档里没有的，直接说"这份文档里没有提到"。
- 引用时写成 `[n]`，需要定位就补页码 `[n] p.页码`。
"""


@app.get("/health")
async def health() -> dict:
    """不需要鉴权：给容器 healthcheck 和手机上的小圆点用。"""
    out: dict = {
        "ok": True,
        "local_model": settings.local_chat_model,
        "embed_model": settings.local_embed_model,
        "strong_ready": settings.strong_ready,
        "dsh": settings.dsh_enabled,
        # 前端据此决定要不要显示 token 输入框
        "auth_required": bool(settings.api_token),
        "tools_enabled": settings.tools_enabled,
        "tools": len(tools.catalog()) if settings.tools_enabled else 0,
        "skills": len(skills.registry.enabled()) if settings.skills_enabled else 0,
        "mcp": [
            {"name": s["name"], "connected": s["connected"], "tools": len(s["tools"])}
            for s in await mcp.manager.status()
        ],
    }
    try:
        async with db.pool().acquire() as conn:
            await conn.fetchval("select 1")
        out["db"] = "ok"
    except Exception as exc:  # noqa: BLE001
        out["db"] = f"error: {exc}"
        out["ok"] = False
    return out


@app.post("/selftest", dependencies=AUTH)
async def selftest() -> dict:
    """部署后自检：分别验证 embedding 和聊天，返回耗时和维度。"""
    out: dict = {}

    started = time.perf_counter()
    try:
        vec = (await asyncio.to_thread(llm.embed, ["自检文本"]))[0]
        out["embed"] = {
            "ok": True,
            "dim": len(vec),
            "ms": round((time.perf_counter() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        out["embed"] = {"ok": False, "error": str(exc)}

    started = time.perf_counter()
    try:
        sample = await asyncio.to_thread(
            llm.chat, [{"role": "user", "content": "用一句话打个招呼"}], max_tokens=64
        )
        out["chat"] = {
            "ok": True,
            "sample": sample[:40],
            "ms": round((time.perf_counter() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        out["chat"] = {"ok": False, "error": str(exc)}

    out["ok"] = bool(out["embed"].get("ok")) and bool(out["chat"].get("ok"))
    return out


@app.post("/ask", response_model=AskResponse, dependencies=AUTH)
async def ask(req: AskRequest) -> AskResponse:
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "空的提问")

    decision = router.decide(text, dsh_enabled=settings.dsh_enabled)
    clean = router.strip_command(text)
    history = await memory.recent_episodes(req.session_id, limit=6)
    await memory.append_episode(req.session_id, "user", text, {"route": decision.route})

    if decision.route == "do":
        result = await dsh.run_task(clean, workspace="")
        ok = bool(result.get("ok"))
        answer = result.get("text") if ok else f"执行没有成功：{result.get('error', '未知错误')}"
        answer = answer or "（任务完成，但没有输出）"
        await memory.append_episode(req.session_id, "assistant", answer, {"route": "do"})
        return AskResponse(route="do", reason=decision.reason, answer=answer, degraded=not ok)

    try:
        hits = await retrieval.search(clean)
    except llm.LLMError as exc:
        raise HTTPException(503, f"检索失败（检查 Jetson 上的 embedding 服务）：{exc}") from exc

    context, citations = retrieval.build_context(hits)
    profile_text = memory.render_profile(memory.load_profile())
    tool_list = [
        {"name": item["name"], "description": item["description"]}
        for item in tools.catalog()
    ] if settings.tools_enabled else []
    skill_list = (
        skills.prompt_lines(settings.skills_max_in_prompt)
        if settings.skills_enabled and settings.tools_enabled
        else []
    )

    messages = [{
        "role": "system",
        "content": build_system(profile_text, context, tools=tool_list, skill_list=skill_list),
    }]
    messages += [{"role": item["role"], "content": item["content"]} for item in history]
    user_text = build_user_message(clean, context)
    if skill_list:
        # 实测有效：技能清单放系统提示里，模型有一半概率当没看见；
        # 在问题后面补一句，命中率明显上去，而且不会让无关问题乱调技能。
        user_text += "\n\n（如果这次请求能对上某个技能，第一个动作必须是 use_skill 加载它。）"
    messages.append({"role": "user", "content": user_text})

    strong = decision.route == "deep"
    degraded = False
    reason = decision.reason
    if strong and not settings.strong_ready:
        strong = False
        degraded = True
        reason = decision.reason + "（未配置强模型，已降级本地）"

    try:
        result = await agent.run(
            messages, strong=strong, max_steps=settings.tool_max_steps
        )
    except llm.LLMError as exc:
        raise HTTPException(503, f"模型调用失败：{exc}") from exc

    answer = result.answer
    degraded = degraded or result.degraded
    if not answer:
        answer = "（模型返回了空内容，可能是上下文超长或模型异常）"

    await memory.append_episode(
        req.session_id, "assistant", answer,
        {
            "route": decision.route,
            "citations": citations,
            "tools": [item["name"] for item in result.tool_calls],
        },
    )
    return AskResponse(
        route=decision.route, reason=reason, answer=answer,
        citations=citations, degraded=degraded,
        tool_calls=result.tool_calls, steps=result.steps,
    )


@app.post("/tasks", dependencies=AUTH)
async def run_task(req: TaskRequest) -> dict:
    if not req.task.strip():
        raise HTTPException(400, "空任务")
    return await dsh.run_task(req.task.strip(), workspace=req.workspace)


# ============ 工具与 MCP ============


@app.get("/tools", dependencies=AUTH)
async def list_tools() -> dict:
    """当前模型能调用哪些工具，以及 MCP 服务器连上没有。

    排查 MCP 先看这个：服务器连上了但工具列表是空的，说明 tools/list 有问题；
    根本没出现，说明配置文件没读进去（看 warnings 和 config 路径）。
    """
    return {
        "enabled": settings.tools_enabled,
        "max_steps": settings.tool_max_steps,
        "timeout": settings.tool_timeout,
        "max_output": settings.tool_max_output,
        "tools": tools.catalog(),
        "mcp": {
            "enabled": settings.mcp_enabled,
            "config": str(settings.mcp_config),
            "servers": await mcp.manager.status(),
            "warnings": mcp.manager.warnings,
        },
    }


@app.post("/tools/call", dependencies=AUTH)
async def call_tool(req: ToolCallRequest) -> dict:
    """手工调一个工具。接新 MCP 服务器时先用它打一枪，比问模型快。"""
    result = await tools.run(req.name.strip(), req.args or {})
    return {
        "ok": result.ok,
        "name": result.name,
        "source": result.source,
        "server": result.server,
        "ms": result.ms,
        "text": result.text,
    }


@app.get("/mcp/config", dependencies=AUTH)
async def mcp_config_get() -> dict:
    """mcp_servers.json 的原文，给工具页的编辑器用。"""
    path = settings.mcp_config
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = '{\n  "mcpServers": {}\n}\n'
    except OSError as exc:
        raise HTTPException(500, f"读不到 {path}：{exc}") from exc
    return {
        "path": str(path),
        "text": text,
        "servers": await mcp.manager.status(),
        "warnings": mcp.manager.warnings,
    }


class MCPConfigBody(BaseModel):
    text: str


@app.put("/mcp/config", dependencies=AUTH)
async def mcp_config_put(req: MCPConfigBody) -> dict:
    """保存 MCP 配置并重连。先解析校验，坏配置不落盘。"""
    try:
        data = json.loads(req.text)
    except ValueError as exc:
        raise HTTPException(400, f"不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers"), dict):
        raise HTTPException(400, '顶层要有 "mcpServers" 对象，例如 {"mcpServers": {...}}')

    servers, warnings = mcp.parse_servers(data)  # 只校验，不连
    path = settings.mcp_config
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(req.text, encoding="utf-8")
    except OSError as exc:
        raise HTTPException(500, f"写不进去（{path} 可能是只读挂载）：{exc}") from exc

    await mcp.manager.load(path)
    return {
        "ok": True,
        "count": len(servers),
        "servers": await mcp.manager.status(),
        "warnings": warnings + mcp.manager.warnings,
    }


@app.post("/mcp/reload", dependencies=AUTH)
async def mcp_reload() -> dict:
    """改完 mcp_servers.json 不用重启容器，调这个重新连一遍。"""
    await mcp.manager.load(settings.mcp_config)
    return {
        "ok": True,
        "servers": await mcp.manager.status(),
        "warnings": mcp.manager.warnings,
    }


# ============ 技能 ============


@app.get("/skills", dependencies=AUTH)
async def skills_list() -> dict:
    skills.registry.reload()
    return {
        "enabled": settings.skills_enabled,
        "dir": str(settings.skills_dir),
        "allow_exec": settings.skills_allow_exec,
        "max_in_prompt": settings.skills_max_in_prompt,
        "skills": [item.catalog() for item in skills.registry.all()],
        "errors": skills.registry.errors(),
    }


@app.get("/skills/{name}", dependencies=AUTH)
async def skill_detail(name: str) -> dict:
    skill = skills.registry.get(name)
    if skill is None:
        raise HTTPException(404, f"没有叫 {name} 的技能")
    data = skill.catalog()
    data["body"] = skill.body[:20000]
    # 编辑要的是**整份文件**（含 frontmatter），body 是去掉头部之后的正文
    md = skill.path / "SKILL.md"
    try:
        data["raw"] = md.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        data["raw"] = skill.body
        data["error"] = f"读不到 SKILL.md：{exc}"
    return data


class SkillToggle(BaseModel):
    enabled: bool


class SkillBody(BaseModel):
    """网页上编辑 SKILL.md 的全文（含 frontmatter）。"""

    body: str


class SkillNew(BaseModel):
    name: str
    description: str
    body: str = ""


@app.post("/skills", dependencies=AUTH)
async def skill_create(req: SkillNew) -> dict:
    try:
        result = await asyncio.to_thread(skills.create, req.name, req.description, req.body)
    except skills.SkillError as exc:
        raise HTTPException(400, str(exc)) from exc
    await asyncio.to_thread(skills.registry.reload)
    result["skill"] = skills.registry.get(result["name"]).catalog()
    return result


@app.put("/skills/{name}", dependencies=AUTH)
async def skill_update(name: str, req: SkillBody) -> dict:
    try:
        result = await asyncio.to_thread(skills.save_body, name, req.body)
    except skills.SkillError as exc:
        raise HTTPException(400, str(exc)) from exc
    await asyncio.to_thread(skills.registry.reload)
    skill = skills.registry.get(result["name"])
    result["skill"] = skill.catalog() if skill else None
    return result


@app.post("/skills/{name}/toggle", dependencies=AUTH)
async def skill_toggle(name: str, req: SkillToggle) -> dict:
    try:
        skill = skills.registry.set_enabled(name, req.enabled)
    except skills.SkillError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True, "skill": skill.catalog()}


@app.delete("/skills/{name}", dependencies=AUTH)
async def skill_delete(name: str) -> dict:
    try:
        return skills.delete(name)
    except skills.SkillError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/skills/import", dependencies=AUTH)
async def skills_import(files: list[UploadFile] = File(...), paths: str = Form("")) -> dict:
    """导入技能：传一个 zip，或者直接把技能目录拖进来（含 SKILL.md 的那一层）。

    zip 里可以是单个技能，也可以是多份（每份一个含 SKILL.md 的目录）。
    同名技能会被覆盖——这是有意的：改完技能重新传一次就行。
    """
    if not files:
        raise HTTPException(400, "没有收到文件")

    hinted: list[str] = []
    if paths.strip():
        try:
            parsed = json.loads(paths)
            if isinstance(parsed, list):
                hinted = [str(x) for x in parsed]
        except ValueError:
            hinted = []

    batch = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
    root = settings.upload_temp_dir / f"skills-{batch}"
    limit_bytes = settings.max_upload_mb * 1024 * 1024

    def save_all() -> list[Path]:
        root.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []
        total = 0
        for index, item in enumerate(files):
            hint = hinted[index] if index < len(hinted) else ""
            rel = library.safe_relpath(hint or item.filename or "")
            if not rel:
                continue
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as out:
                shutil.copyfileobj(item.file, out)
            total += dest.stat().st_size
            if total > limit_bytes:
                raise ValueError(f"文件总量超过上限 {settings.max_upload_mb} MB")
            saved.append(dest)
        return saved

    try:
        saved = await asyncio.to_thread(save_all)
        if not saved:
            raise HTTPException(400, "没有可导入的文件")
        if len(saved) == 1 and saved[0].suffix.lower() == ".zip":
            result = await asyncio.to_thread(skills.import_zip, saved[0])
        elif len(saved) == 1 and saved[0].suffix.lower() == ".md":
            result = await asyncio.to_thread(
                skills.import_md, saved[0].name, saved[0].read_text(encoding="utf-8")
            )
        else:
            result = await asyncio.to_thread(skills.import_dir, root)
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc
    except skills.SkillError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        shutil.rmtree(root, ignore_errors=True)

    result["skills"] = [item.catalog() for item in skills.registry.all()]
    return result


@app.post("/files", dependencies=AUTH)
async def upload(file: UploadFile = File(...), tier: str = Query("internal")) -> dict:
    inbox = settings.corpus_dir / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    name = Path(file.filename or "upload.bin").name
    target = inbox / name
    with target.open("wb") as handle:
        shutil.copyfileobj(file.file, handle)
    payload = json.dumps({"path": str(target), "tier": tier}, ensure_ascii=False)
    async with db.pool().acquire() as conn:
        job_id = await conn.fetchval(
            "insert into jobs (kind, payload) values ('ingest', $1::jsonb) returning id",
            payload,
        )
    return {"job_id": job_id, "path": str(target), "size": target.stat().st_size}


def _as_json(value):
    return json.loads(value) if isinstance(value, str) else value


@app.get("/jobs/{job_id}", dependencies=AUTH)
async def job_status(job_id: int) -> dict:
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow("select * from jobs where id = $1", job_id)
    if row is None:
        raise HTTPException(404, "任务不存在")
    data = dict(row)
    data["payload"] = _as_json(data.get("payload"))
    data["result"] = _as_json(data.get("result"))
    data["progress"] = _as_json(data.get("progress"))
    for key in ("created_at", "started_at", "finished_at"):
        if data.get(key) is not None:
            data[key] = data[key].isoformat()
    return data


@app.get("/documents", dependencies=AUTH)
async def documents() -> dict:
    async with db.pool().acquire() as conn:
        rows = await conn.fetch(
            """
            select d.id, d.title, d.path, d.pages, d.tier, count(c.id) as chunks
              from docs d
              left join chunks c on c.doc_id = d.id
             group by d.id, d.title, d.path, d.pages, d.tier
             order by d.created_at desc
            """
        )
    return {"documents": [dict(r) for r in rows]}


@app.get("/profile", dependencies=AUTH)
async def get_profile() -> dict:
    path = memory.profile_path()
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    return {"path": str(path), "raw": raw, "parsed": memory.load_profile()}


@app.put("/profile", dependencies=AUTH)
async def put_profile(payload: dict) -> dict:
    raw = payload.get("raw")
    if not isinstance(raw, str):
        raise HTTPException(400, '请求体需要 {"raw": "<完整 YAML>"}')
    try:
        parsed = memory.save_profile_text(raw)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"YAML 解析失败：{exc}") from exc
    return {"ok": True, "keys": sorted(parsed)}


# ============ 资料库：整理 / 浏览 / 与文档对话 ============


@app.post("/library/upload", dependencies=AUTH)
async def library_upload(
    files: list[UploadFile] = File(...),
    paths: str = Form(""),
) -> dict:
    """接收文件或整个目录（浏览器传 webkitRelativePath 作为文件名）。

    只负责落盘到临时目录 + 建后台任务，立刻返回；解析、分类、embedding 都在 worker 里做。
    paths 是并行的相对路径 JSON 数组：有些浏览器会把 multipart 的 filename 里的目录剥掉，
    这时用 paths 兜底，保证目录结构不丢。
    """
    if not files:
        raise HTTPException(400, "没有收到文件")

    hinted: list[str] = []
    if paths.strip():
        try:
            parsed = json.loads(paths)
            if isinstance(parsed, list):
                hinted = [str(x) for x in parsed]
        except ValueError:
            hinted = []

    batch_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
    root = settings.upload_temp_dir / batch_id
    limit_bytes = settings.max_upload_mb * 1024 * 1024

    def save_all() -> tuple[list[str], int]:
        root.mkdir(parents=True, exist_ok=True)
        saved: list[str] = []
        total = 0
        for index, item in enumerate(files):
            hint = hinted[index] if index < len(hinted) else ""
            rel = library.safe_relpath(hint or item.filename or "")
            if not rel:
                continue
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as out:
                shutil.copyfileobj(item.file, out)
            total += dest.stat().st_size
            if total > limit_bytes:
                raise ValueError(f"文件总量超过上限 {settings.max_upload_mb} MB")
            saved.append(rel)
        return saved, total

    try:
        saved, total = await asyncio.to_thread(save_all)
    except ValueError as exc:
        shutil.rmtree(root, ignore_errors=True)
        raise HTTPException(413, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(root, ignore_errors=True)
        raise HTTPException(500, f"落盘失败：{exc}") from exc

    if not saved:
        shutil.rmtree(root, ignore_errors=True)
        raise HTTPException(400, "没有可处理的文件")

    payload = json.dumps(
        {"batch_id": batch_id, "root": str(root), "files": saved}, ensure_ascii=False
    )
    async with db.pool().acquire() as conn:
        job_id = await conn.fetchval(
            "insert into jobs (kind, payload) values ('ingest_batch', $1::jsonb) returning id",
            payload,
        )
    return {"batch_id": batch_id, "job_id": job_id, "files": len(saved), "bytes": total}


@app.get("/library/docs", dependencies=AUTH)
async def library_list(
    q: str = "",
    category: str = "",
    tag: str = "",
    status: str = "",
    limit: int = 300,
) -> dict:
    where = ["true"]
    args: list = []

    def arg(value) -> str:
        args.append(value)
        return f"${len(args)}"

    if q.strip():
        like = arg(f"%{q.strip()}%")
        where.append(
            f"(coalesce(d.title_zh, '') ilike {like} or coalesce(d.title_en, '') ilike {like}"
            f" or coalesce(d.title, '') ilike {like} or coalesce(d.original_name, '') ilike {like})"
        )
    if category.strip():
        where.append(f"d.category = {arg(category.strip())}")
    if tag.strip():
        where.append(f"{arg(tag.strip())} = any(d.tags)")
    if status.strip():
        where.append(f"d.status = {arg(status.strip())}")

    size = max(1, min(int(limit), 1000))
    sql = f"""
        select d.id, d.seq, d.category, d.title, d.title_zh, d.title_en, d.lang,
               d.pages, d.summary, d.status, d.pair_id, d.tags, d.created_at,
               d.original_name, d.size_bytes,
               (select count(*) from chunks c where c.doc_id = d.id) as chunks
          from docs d
         where {' and '.join(where)}
         order by d.seq desc nulls last
         limit {size}
    """
    async with db.pool().acquire() as conn:
        rows = await conn.fetch(sql, *args)

    docs = []
    for row in rows:
        item = dict(row)
        item["created_at"] = item["created_at"].isoformat() if item.get("created_at") else None
        item["tags"] = list(item.get("tags") or [])
        docs.append(item)
    return {"docs": docs, "count": len(docs)}


@app.get("/library/tags", dependencies=AUTH)
async def library_tags() -> dict:
    async with db.pool().acquire() as conn:
        rows = await conn.fetch(
            """
            select tag, count(*) as n
              from (select unnest(tags) as tag from docs) s
             where tag <> ''
             group by tag
             order by n desc, tag
             limit 100
            """
        )
    return {"tags": [{"tag": r["tag"], "count": r["n"]} for r in rows]}


@app.get("/library/docs/{doc_id}", dependencies=AUTH)
async def library_detail(doc_id: str) -> dict:
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow("select * from docs where id = $1", doc_id)
        if row is None:
            raise HTTPException(404, "文档不存在")
        threads = await conn.fetchval(
            "select count(*) from doc_threads where doc_id = $1", doc_id
        )
    item = dict(row)
    item["analysis"] = _as_json(item.get("analysis"))
    item["tags"] = list(item.get("tags") or [])
    for key in ("created_at", "updated_at"):
        if item.get(key) is not None:
            item[key] = item[key].isoformat()
    item["threads"] = threads
    item["exists"] = Path(item["path"]).exists()
    # 前端要显示"对照译文 #0015"，直接给编号省一次查询
    item["pair_seq"] = None
    if item.get("pair_id"):
        async with db.pool().acquire() as conn:
            item["pair_seq"] = await conn.fetchval(
                "select seq from docs where id = $1", item["pair_id"]
            )
    return item


@app.patch("/library/docs/{doc_id}", dependencies=AUTH)
async def library_patch(doc_id: str, patch: DocPatch) -> dict:
    if patch.category is not None and patch.category not in library.CATEGORY_KEYS:
        raise HTTPException(400, f"category 只能是 {library.CATEGORY_KEYS}")
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            update docs
               set title_zh = coalesce($2, title_zh),
                   title_en = coalesce($3, title_en),
                   category = coalesce($4, category),
                   summary  = coalesce($5, summary),
                   tags     = coalesce($6, tags),
                   updated_at = now()
             where id = $1
            returning id, seq, category, title_zh, title_en, tags, summary
            """,
            doc_id,
            patch.title_zh,
            patch.title_en,
            patch.category,
            patch.summary,
            patch.tags,
        )
    if row is None:
        raise HTTPException(404, "文档不存在")
    return {"ok": True, "doc": dict(row)}


class PairRequest(BaseModel):
    seq: int


@app.post("/library/docs/{doc_id}/pair", dependencies=AUTH)
async def library_pair(doc_id: str, req: PairRequest) -> dict:
    """手动配对：把这份和编号 seq 那份设为中英对照（自动配对认错时的兜底）。"""
    async with db.pool().acquire() as conn:
        me = await conn.fetchrow("select id, seq from docs where id = $1", doc_id)
        if me is None:
            raise HTTPException(404, "文档不存在")
        other = await conn.fetchrow("select id, seq from docs where seq = $1", req.seq)
        if other is None:
            raise HTTPException(404, f"没有编号 #{req.seq:04d} 的文档")
        if other["id"] == doc_id:
            raise HTTPException(400, "不能和自己配对")
    await library.pair_docs(doc_id, other["id"])
    return {"ok": True, "doc_id": doc_id, "pair_id": other["id"], "pair_seq": other["seq"]}


@app.post("/library/docs/{doc_id}/unpair", dependencies=AUTH)
async def library_unpair(doc_id: str) -> dict:
    old = await library.unpair(doc_id)
    return {"ok": True, "doc_id": doc_id, "removed": old}


@app.post("/library/pairs/rebuild", dependencies=AUTH)
async def library_pairs_rebuild() -> dict:
    """按当前匹配规则重跑一遍未配对的文档（改了匹配逻辑之后用）。"""
    return await library.rebuild_pairs()


@app.get("/library/docs/{doc_id}/file", dependencies=AUTH)
async def library_file(doc_id: str):
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow("select path, original_name from docs where id = $1", doc_id)
    if row is None:
        raise HTTPException(404, "文档不存在")

    path = Path(row["path"]).resolve()
    allowed = [settings.docs_dir.resolve(), settings.corpus_dir.resolve()]
    if not any(path == base or base in path.parents for base in allowed):
        raise HTTPException(403, "文件不在允许的目录内")
    if not path.exists():
        raise HTTPException(404, "文件已不在磁盘上（可能被手动移走了）")

    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(str(path), media_type=media)


@app.get("/library/docs/{doc_id}/text", dependencies=AUTH)
async def library_text(doc_id: str) -> dict:
    """给浏览器直接看的纯文本（docx / txt 用；PDF 走 /file 内嵌预览）。"""
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow("select path from docs where id = $1", doc_id)
    if row is None:
        raise HTTPException(404, "文档不存在")
    path = Path(row["path"]).resolve()
    allowed = [settings.docs_dir.resolve(), settings.corpus_dir.resolve()]
    if not any(path == base or base in path.parents for base in allowed):
        raise HTTPException(403, "文件不在允许的目录内")
    if not path.exists():
        raise HTTPException(404, "文件已不在磁盘上")

    def extract() -> str:
        from . import ingest

        pages = ingest.read_pages(path)
        return "\n\n".join(text for _, text in pages if text.strip())[:500_000]

    try:
        text = await asyncio.to_thread(extract)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(422, f"解析失败：{exc}") from exc
    return {"text": text, "chars": len(text)}


@app.get("/library/docs/{doc_id}/threads", dependencies=AUTH)
async def library_threads(doc_id: str) -> dict:
    async with db.pool().acquire() as conn:
        rows = await conn.fetch(
            """
            select t.id, t.title, t.created_at, t.updated_at, count(m.id) as messages
              from doc_threads t
              left join doc_messages m on m.thread_id = t.id
             where t.doc_id = $1
             group by t.id
             order by t.updated_at desc, t.id desc
             limit 100
            """,
            doc_id,
        )
    return {
        "threads": [
            {
                "id": r["id"],
                "title": r["title"],
                "messages": r["messages"],
                "created_at": r["created_at"].isoformat(),
                "updated_at": r["updated_at"].isoformat(),
            }
            for r in rows
        ]
    }


@app.get("/library/threads/{thread_id}", dependencies=AUTH)
async def library_thread(thread_id: int) -> dict:
    async with db.pool().acquire() as conn:
        thread = await conn.fetchrow("select * from doc_threads where id = $1", thread_id)
        if thread is None:
            raise HTTPException(404, "对话不存在")
        rows = await conn.fetch(
            """
            select id, role, content, citations, created_at
              from doc_messages
             where thread_id = $1
             order by id
            """,
            thread_id,
        )
    return {
        "thread": {
            "id": thread["id"],
            "doc_id": thread["doc_id"],
            "title": thread["title"],
            "created_at": thread["created_at"].isoformat(),
        },
        "messages": [
            {
                "id": r["id"],
                "role": r["role"],
                "content": r["content"],
                "citations": _as_json(r["citations"]) or [],
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ],
    }


@app.delete("/library/threads/{thread_id}", dependencies=AUTH)
async def library_thread_delete(thread_id: int) -> dict:
    async with db.pool().acquire() as conn:
        deleted = await conn.fetchval(
            "delete from doc_threads where id = $1 returning id", thread_id
        )
    if deleted is None:
        raise HTTPException(404, "对话不存在")
    return {"ok": True}


@app.post("/library/docs/{doc_id}/chat", dependencies=AUTH)
async def library_chat(doc_id: str, req: DocChatRequest) -> dict:
    question = req.question.strip()
    if not question:
        raise HTTPException(400, "空的提问")

    async with db.pool().acquire() as conn:
        doc = await conn.fetchrow(
            "select id, title, title_zh, title_en from docs where id = $1", doc_id
        )
    if doc is None:
        raise HTTPException(404, "文档不存在")
    label = doc["title_zh"] or doc["title_en"] or doc["title"] or "这份文档"

    thread_id = req.thread_id
    if thread_id is None:
        async with db.pool().acquire() as conn:
            thread_id = await conn.fetchval(
                "insert into doc_threads (doc_id, title) values ($1, $2) returning id",
                doc_id,
                question[:40],
            )
    else:
        async with db.pool().acquire() as conn:
            owner = await conn.fetchval("select doc_id from doc_threads where id = $1", thread_id)
        if owner != doc_id:
            raise HTTPException(404, "对话不存在或不属于这份文档")

    async with db.pool().acquire() as conn:
        rows = await conn.fetch(
            "select role, content from doc_messages where thread_id = $1 order by id desc limit 6",
            thread_id,
        )
    history = [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    hits = await retrieval.search(question, k=12, doc_id=doc_id)
    # 单文档问答放宽阈值：库里只有这一份，没必要用全局的 0.5 卡掉相关片段
    context, citations = retrieval.build_context(hits, limit=6, min_score=0.15)
    profile_text = memory.render_profile(memory.load_profile())
    system = build_system(profile_text, context) + DOC_CHAT_HINT.replace("{title}", label)
    messages = [{"role": "system", "content": system}, *history]
    messages.append({"role": "user", "content": build_user_message(question, context)})

    try:
        answer = await asyncio.to_thread(llm.chat, messages)
    except llm.LLMError as exc:
        raise HTTPException(503, f"模型调用失败：{exc}") from exc
    if not answer:
        answer = "（模型返回了空内容，可能上下文超长）"

    async with db.pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "insert into doc_messages (thread_id, role, content) values ($1, 'user', $2)",
                thread_id,
                clean_text(question),
            )
            await conn.execute(
                """
                insert into doc_messages (thread_id, role, content, citations)
                values ($1, 'assistant', $2, $3::jsonb)
                """,
                thread_id,
                clean_text(answer),
                json.dumps(citations, ensure_ascii=False),
            )
            await conn.execute("update doc_threads set updated_at = now() where id = $1", thread_id)

    return {"thread_id": thread_id, "doc_id": doc_id, "answer": answer, "citations": citations}


@app.get("/")
async def index() -> FileResponse:
    # no-cache：页面是挂载进容器的，改完刷新就该看到新的。
    # 不加这个，浏览器会拿旧的 index.html 缓存，表现成"菜单变了但功能没变"。
    return FileResponse(
        str(STATIC_DIR / "index.html"), headers={"Cache-Control": "no-cache, must-revalidate"}
    )


@app.get("/voice")
async def voice_page() -> FileResponse:
    """语音模式：给会议室那台机器全屏用，和资料浏览完全是两套界面。"""
    return FileResponse(
        str(STATIC_DIR / "voice.html"), headers={"Cache-Control": "no-cache, must-revalidate"}
    )


MAX_VOICE_BYTES = 32 * 1024 * 1024


class AsrResponse(BaseModel):
    text: str
    ms: int = 0
    total_ms: int = 0
    seconds: float = 0.0


def _post_asr(body: bytes) -> dict:
    resp = httpx.post(
        f"{settings.voice_asr_url}/asr",
        content=body,
        headers={"Content-Type": "audio/wav"},
        timeout=settings.voice_asr_timeout,
    )
    if resp.status_code != 200:
        detail = resp.text[:300]
        try:
            detail = resp.json().get("error") or detail
        except ValueError:
            pass
        raise HTTPException(resp.status_code if resp.status_code < 500 else 502, f"识别服务返回：{detail}")
    return resp.json()


@app.post("/voice/asr", response_model=AsrResponse, dependencies=AUTH)
async def voice_asr(request: Request) -> AsrResponse:
    """收一段 16k 单声道 WAV，返回文字。

    识别本身在宿主机上跑（faster-whisper），这里只做转发：
    容器不装模型，模型只在 Apple 芯片上跑一次，换机器时改 VOICE_ASR_URL 就行。
    """
    if not settings.voice_asr_url:
        raise HTTPException(503, "没有配置语音识别服务（VOICE_ASR_URL 为空）")

    body = await request.body()
    if not body:
        raise HTTPException(400, "空的音频")
    if len(body) > MAX_VOICE_BYTES:
        raise HTTPException(413, f"音频太大：{len(body)} 字节")

    try:
        data = await asyncio.to_thread(_post_asr, body)
    except httpx.HTTPError as exc:
        raise HTTPException(
            503, f"连不上识别服务 {settings.voice_asr_url}（在 Mac 上启动 voice/asr_server.py）"
        ) from exc

    return AsrResponse(
        text=clean_text(data.get("text") or ""),
        ms=int(data.get("ms") or 0),
        total_ms=int(data.get("total_ms") or 0),
        seconds=float(data.get("seconds") or 0.0),
    )


@app.get("/voice/health", dependencies=AUTH)
async def voice_health() -> dict:
    """识别服务在不在。查这个比翻 /health 好定位。"""
    if not settings.voice_asr_url:
        return {"configured": False, "ok": False, "hint": "VOICE_ASR_URL 为空"}
    try:
        resp = await asyncio.to_thread(
            httpx.get, f"{settings.voice_asr_url}/health", timeout=5.0
        )
        return {"configured": True, "url": settings.voice_asr_url,
                "ok": resp.status_code == 200, "upstream": resp.json()}
    except (httpx.HTTPError, ValueError) as exc:
        return {"configured": True, "url": settings.voice_asr_url, "ok": False,
                "error": str(exc)}


class TtsRequest(BaseModel):
    text: str
    voice: str = ""
    rate: int = 0


@app.get("/voice/voices", dependencies=AUTH)
async def voice_voices() -> dict:
    """宿主机上装了哪些说话人（`say -v '?'`）。前端据此填下拉框。"""
    if not settings.voice_asr_url:
        return {"voices": [], "hint": "VOICE_ASR_URL 为空"}
    try:
        resp = await asyncio.to_thread(
            httpx.get, f"{settings.voice_asr_url}/voices", timeout=10.0
        )
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        return {"voices": [], "error": str(exc)}


@app.post("/voice/tts", dependencies=AUTH)
async def voice_tts(req: TtsRequest) -> Response:
    """把一段文字念成 WAV 返回。

    用宿主机的 say，不用浏览器 speechSynthesis：kiosk 里浏览器能不能拿到
    系统音色是不确定的，而这台机器上装了哪些声音是确定的。
    """
    if not settings.voice_asr_url:
        raise HTTPException(503, "没有配置语音服务（VOICE_ASR_URL 为空）")
    text = clean_text(req.text).strip()
    if not text:
        raise HTTPException(400, "空文本")

    try:
        resp = await asyncio.to_thread(
            httpx.post,
            f"{settings.voice_asr_url}/tts",
            json={"text": text, "voice": req.voice, "rate": req.rate},
            timeout=90.0,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(503, f"连不上语音服务：{exc}") from exc

    if resp.status_code != 200:
        detail = resp.text[:300]
        try:
            detail = resp.json().get("error") or detail
        except ValueError:
            pass
        raise HTTPException(502 if resp.status_code >= 500 else resp.status_code, f"朗读失败：{detail}")

    return Response(content=resp.content, media_type="audio/wav")


@app.get("/voice/debug", dependencies=AUTH)
async def voice_debug(msg: str = "") -> dict:
    """自检用的上报通道：页面把每一步的状态打到这里，方便远程看卡在哪。

    只有带 ?autotest=1 / ?dbg=1 的页面才会调它，正常使用不会产生噪音。
    """
    log.info("[voice-debug] %s", clean_text(msg)[:300])
    return {"ok": True}


class ClientError(BaseModel):
    text: str = ""
    ua: str = ""
    href: str = ""


@app.post("/debug/client")
async def client_error(req: ClientError) -> dict:
    """浏览器里的 JS 报错上报（不带鉴权：页面自己出问题时，token 也可能是原因之一）。

    没有这个，远端浏览器白屏就只能靠猜——控制台在别人屏幕上。
    """
    log.warning(
        "[client-error] %s | ua=%s | href=%s",
        clean_text(req.text)[:1200],
        clean_text(req.ua)[:120],
        clean_text(req.href)[:200],
    )
    return {"ok": True}


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
