"""工具注册表：内置工具 + MCP 工具，统一成 OpenAI function-calling 的 schema。

设计取舍：
  - 内置工具只放"模型自己拿不到、但确实会问"的几样：当前时间、资料库检索、
    最近上传了哪些文档、读一个网页。其余外部能力一律走 MCP，不在这里长。
  - 工具名必须匹配 ^[a-zA-Z0-9_-]{1,64}$（OpenAI 的硬要求），MCP 那边的名字
    可能带点、可能很长，所以统一加一层别名 mcp_<服务器>_<工具>，别名同时进注册表。
  - 每个工具都要能吃住异常：工具炸了不能让整轮问答炸，也不能把 traceback 喂给模型。
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from . import mcp, retrieval, skills
from .config import settings
from .db import pool

log = logging.getLogger("tools")

ToolHandler = Callable[[dict], Awaitable[str]]


class ToolError(RuntimeError):
    """工具层面的可预期错误：参数不对、目标不存在。消息会直接给模型看。"""


# 和 app/library.py 的 CATEGORY_KEYS 一致，这里只多一份中文标签
CATEGORY_LABELS = {
    "paper": "论文",
    "solution": "方案/白皮书",
    "standard": "标准规范",
    "other": "其他",
}


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    source: str  # "builtin" | "mcp"
    server: str = ""
    remote: str = ""  # MCP 服务器里的原名
    handler: ToolHandler | None = None
    aliases: tuple[str, ...] = field(default_factory=tuple)
    # 单个工具回填给模型的字符上限。0 = 用全局的 TOOL_MAX_OUTPUT。
    # 技能正文动辄几千字，用全局的 4000 会被砍掉一半。
    max_output: int = 0


@dataclass
class ToolResult:
    name: str
    source: str
    server: str
    ok: bool
    text: str
    ms: int

    def event(self, args: dict | None = None) -> dict:
        return {
            "name": self.name,
            "source": self.source,
            "server": self.server,
            "ok": self.ok,
            "ms": self.ms,
            "args": args or {},
            "preview": self.text[:600],
        }


_BUILTINS: dict[str, Tool] = {}


def builtin(
    name: str,
    description: str,
    properties: dict,
    required: list[str] | None = None,
    *,
    max_output: int = 0,
):
    """注册一个内置工具。schema 用 JSON Schema 的 properties 写法。"""

    def wrap(fn: ToolHandler) -> ToolHandler:
        _BUILTINS[name] = Tool(
            name=name,
            description=description.strip(),
            schema={
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            },
            source="builtin",
            handler=fn,
            max_output=max_output,
        )
        return fn

    return wrap


# --------------------------------------------------------------------------- #
# 内置工具
# --------------------------------------------------------------------------- #


@builtin(
    "now",
    "当前日期和时间（含星期）。用户问“现在几点”“今天几号”“今天周几”时调用。",
    {},
)
async def _now(_: dict) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    zone = settings.tool_timezone or "Asia/Shanghai"
    dt = datetime.now(ZoneInfo(zone))
    weekday = "一二三四五六日"[dt.weekday()]
    return f"{dt:%Y-%m-%d %H:%M:%S} 星期{weekday}（{zone}）"


_HTML_DROP = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.S | re.I)
_HTML_TAG = re.compile(r"<[^>]+>")
_HTML_SPACE = re.compile(r"[ \t\r\f\v]+")
_HTML_BLANK = re.compile(r"\n{3,}")


def _html_to_text(raw: str) -> str:
    text = _HTML_DROP.sub(" ", raw)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", text, flags=re.I)
    text = _HTML_TAG.sub("", text)
    text = html.unescape(text)
    text = _HTML_SPACE.sub(" ", text)
    return _HTML_BLANK.sub("\n\n", text).strip()


@builtin(
    "fetch_url",
    "读取一个网页或接口的正文（http/https）。用户给了一个链接、或者说“看看这个页面讲了什么”时调用。"
    "返回的是纯文本，超长会截断。",
    {"url": {"type": "string", "description": "完整的 http/https 地址"}},
    ["url"],
)
async def _fetch_url(args: dict) -> str:
    url = str(args.get("url") or "").strip()
    if not url:
        raise ToolError("url 不能为空")
    if not re.match(r"^https?://", url, re.I):
        raise ToolError("只支持 http/https 地址")

    def fetch() -> tuple[str, str, int]:
        with httpx.Client(timeout=20, follow_redirects=True, trust_env=False) as client:
            resp = client.get(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; personal-agent/0.1)",
                    "Accept": "text/html,application/json,text/plain,*/*",
                },
            )
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            body = resp.content[: 2 * 1024 * 1024].decode(resp.encoding or "utf-8", "replace")
            return ctype, body, len(resp.content)

    try:
        ctype, body, size = await asyncio.to_thread(fetch)
    except httpx.HTTPStatusError as exc:
        raise ToolError(f"{url} 返回 {exc.response.status_code}") from exc
    except httpx.HTTPError as exc:
        raise ToolError(f"打不开 {url}：{exc}") from exc

    if "html" in ctype:
        text = _html_to_text(body)
    elif "json" in ctype or "text/" in ctype or "xml" in ctype:
        text = body
    else:
        raise ToolError(f"这个地址返回的是 {ctype or '未知类型'}，不是文本，读不了")

    cap = max(500, settings.tool_max_output)
    note = f"（原始 {size} 字节）"
    if len(text) > cap:
        return f"来源：{url}{note}\n\n{text[:cap]}\n\n……（后面还有 {len(text) - cap} 字已截断）"
    return f"来源：{url}{note}\n\n{text}"


_DOC_REF = re.compile(r"#\s*(\d{1,4})\b")
_PURE_NUM = re.compile(r"^\s*#?\s*(\d{1,4})\s*$")


async def _doc_by_seq(seq: int) -> dict | None:
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            select id, seq, category, title, title_zh, title_en, pages, created_at
              from docs where seq = $1
            """,
            seq,
        )
    return dict(row) if row else None


async def _doc_profile(doc: dict, k: int) -> str:
    """按编号命中一份文档：用它的标题在这份文档内部检索，给出摘要用的片段。"""
    title = doc.get("title_zh") or doc.get("title_en") or doc.get("title") or "(无标题)"
    cat = CATEGORY_LABELS.get(doc.get("category") or "", doc.get("category") or "未分类")
    when = doc["created_at"].strftime("%Y-%m-%d") if doc.get("created_at") else "?"
    head = (
        f"编号 #{doc['seq']:04d} 是《{title}》"
        f"（{cat}，{doc.get('pages') or '?'} 页，{when} 入库）。"
    )
    try:
        hits = await retrieval.search(title, k=12, doc_id=doc["id"])
    except Exception as exc:  # noqa: BLE001
        return head + f"\n（这份文档的片段检索失败：{exc}）"

    lines: list[str] = []
    for hit in hits:
        if len(lines) >= k:
            break
        page = f" p.{hit['page']}" if hit.get("page") else ""
        heading = (hit.get("heading") or "").strip()
        label = f"[{len(lines) + 1}]{page}{(' · ' + heading) if heading else ''}"
        lines.append(f"{label}\n{(hit['content'] or '').strip()}")
    if not lines:
        return head + "\n这份文档已入库，但没取到正文片段（可能还在处理，或者文件是扫描件）。"
    return head + "\n\n以下是从这份文档里取出的片段：\n\n" + "\n\n".join(lines)


@builtin(
    "search_library",
    "在用户的资料库（已入库的论文、方案、标准）里做语义检索，返回相关片段和文档标题。"
    "用户问“我的资料里有没有…”“那份白皮书讲了什么”“查一下某某标准”时调用。"
    "也支持直接按编号查：query 写成 “#0015” 就返回那一份的摘要。"
    "注意：它只检索资料库，不查互联网。",
    {
        "query": {"type": "string", "description": "检索词，尽量用原问题的关键词。也可以只给编号，如 #0015"},
        "k": {"type": "integer", "description": "返回几段，默认 5，最多 10"},
    },
    ["query"],
)
async def _search_library(args: dict) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("query 不能为空")
    try:
        k = int(args.get("k") or 5)
    except (TypeError, ValueError):
        k = 5
    k = max(1, min(k, 10))

    # 用户/模型经常直接说"#0015"。拿这串字符去和正文做语义检索是没意义的
    # （embedding 里没有"编号"这个概念），所以先按编号精确查一次。
    ref = _DOC_REF.search(query) or _PURE_NUM.match(query)
    if ref:
        doc = await _doc_by_seq(int(ref.group(1)))
        if doc:
            return await _doc_profile(doc, k)

    hits = await retrieval.search(query, k=max(12, k * 3))
    if not hits:
        return "资料库里没有检索到任何内容。"

    ids = list({hit["doc_id"] for hit in hits})
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """
            select id, seq, category, title, title_zh, title_en
              from docs
             where id = any($1::text[])
            """,
            ids,
        )
    meta = {row["id"]: dict(row) for row in rows}
    threshold = settings.min_context_score

    lines: list[str] = []
    used = 0
    shown = 0
    low = 0
    for hit in hits:
        score = float(hit["score"])
        if score < threshold:
            low += 1
            continue
        doc = meta.get(hit["doc_id"]) or {}
        name = doc.get("title_zh") or doc.get("title_en") or doc.get("title") or "(无标题)"
        seq = doc.get("seq")
        head = (hit.get("heading") or "").strip()
        page = f" p.{hit['page']}" if hit.get("page") else ""
        shown += 1
        block = (
            f"[{shown}] #{seq:04d} 《{name}》{page}{(' · ' + head) if head else ''}"
            f"（相关度 {score:.2f}）\n{(hit['content'] or '').strip()}"
        )
        if used + len(block) > max(1000, settings.tool_max_output):
            lines.append(f"……还有 {len(hits) - shown + 1} 段未列出")
            break
        lines.append(block)
        used += len(block)
        if shown >= k:
            break

    if not lines:
        return f"资料库里没有足够相关的内容（{len(hits)} 段候选中最高相关度 {float(hits[0]['score']):.2f}，低于阈值 {threshold}）。"
    tail = f"\n\n（另有 {low} 段相关度低于 {threshold} 已丢弃）" if low else ""
    return "\n\n".join(lines) + tail


@builtin(
    "recent_docs",
    "列出资料库里最近入库的文档（标题、编号、分类、时间）。"
    "用户问“我最近上传了什么”“最新那篇论文是哪份”时调用。",
    {
        "limit": {"type": "integer", "description": "返回几条，默认 8，最多 20"},
        "category": {
            "type": "string",
            "enum": ["paper", "solution", "standard", "other"],
            "description": "可选，只列某个分类：paper 论文 / solution 方案白皮书 / standard 标准规范 / other 其他。不筛选就别传这个字段。",
        },
    },
)
async def _recent_docs(args: dict) -> str:
    try:
        limit = int(args.get("limit") or 8)
    except (TypeError, ValueError):
        limit = 8
    limit = max(1, min(limit, 20))

    note = ""
    category = str(args.get("category") or "").strip().lower()
    # 小模型经常自己造一个 "all" / "全部" 传进来。当成筛选条件会返回"没有文档"，
    # 模型再拿这个空结果去编——所以这里直接忽略非法值，并在结果里说明一句。
    if category and category not in CATEGORY_LABELS:
        note = f"（分类 {category!r} 不认识，已忽略，可选：{'/'.join(CATEGORY_LABELS)}）\n"
        category = ""

    sql = """
        select seq, category, title, title_zh, title_en, pages, created_at, status
          from docs
         where ($1 = '' or category = $1)
         order by created_at desc, seq desc
         limit $2
    """
    async with pool().acquire() as conn:
        rows = await conn.fetch(sql, category, limit)
        total = await conn.fetchval(
            "select count(*) from docs where ($1 = '' or category = $1)", category
        )
    if not rows:
        return "资料库还是空的。" if not category else f"资料库里没有 {category} 分类的文档。"

    label = CATEGORY_LABELS.get(category, "")
    scope = f"（只列了「{label}」这一类的 {len(rows)} 份，全库共 {total} 份）" if category else ""
    out = [note + f"最近 {len(rows)} 份：" + scope]
    for row in rows:
        name = row["title_zh"] or row["title_en"] or row["title"] or "(无标题)"
        when = row["created_at"].strftime("%Y-%m-%d") if row["created_at"] else "?"
        cat = CATEGORY_LABELS.get(row["category"] or "", row["category"] or "未分类")
        state = "已入库" if row["status"] == "ready" else row["status"]
        out.append(f"#{row['seq']:04d} 《{name}》 {cat} · {row['pages'] or '?'}页 · {when} 入库 · {state}")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# 技能（按需加载的操作手册，见 app/skills.py）
# --------------------------------------------------------------------------- #


@builtin(
    "use_skill",
    "加载一个技能的完整说明（操作手册）。系统提示里有技能清单，"
    "只有当这次任务确实匹配某个技能时才调用；加载后照着它的流程做。"
    "也可以用 file 参数读这个技能自带的某个文件（模板、样例、参考资料）。",
    {
        "name": {"type": "string", "description": "技能名，必须和系统提示里的清单一致"},
        "file": {
            "type": "string",
            "description": "可选。要读技能自带的哪个文件，比如 scripts/render.py。不填就返回技能正文",
        },
    },
    ["name"],
    max_output=14000,
)
async def _use_skill(args: dict) -> str:
    name = str(args.get("name") or "").strip()
    if not name:
        raise ToolError("name 不能为空")
    file = str(args.get("file") or "").strip()
    if file:
        try:
            return skills.read_file(name, file)
        except skills.SkillError as exc:
            # 模型经常自己编一个文件名（比如把 scripts/outline.py 说成 render.py）。
            # 这时候别整轮失败——把正文给它，顺手说清楚文件没有，一步就能回到正轨。
            body = skills.load_body(name)
            return f"{body}\n\n（补充：想读的 {file} 读不了——{exc}）"
    return skills.load_body(name)


@builtin(
    "run_skill_script",
    "执行某个技能自带的脚本（.py / .sh / .js），返回标准输出。"
    "只有当技能说明里明确让你运行某个脚本时才用；不要自己猜脚本名。",
    {
        "name": {"type": "string", "description": "技能名"},
        "script": {"type": "string", "description": "脚本相对于技能目录的路径，比如 scripts/render.py"},
        "args": {
            "type": "array",
            "items": {"type": "string"},
            "description": "传给脚本的命令行参数（可选）",
        },
    },
    ["name", "script"],
    max_output=8000,
)
async def _run_skill_script(args: dict) -> str:
    name = str(args.get("name") or "").strip()
    script = str(args.get("script") or "").strip()
    if not name or not script:
        raise ToolError("name 和 script 都不能为空")
    raw = args.get("args") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ToolError("args 必须是字符串数组")
    return await asyncio.to_thread(skills.run_script, name, script, [str(x) for x in raw])


# 这两个工具只在真有技能时才出现在工具清单里：没有技能却挂着 use_skill，
# 模型会去调用它，然后拿到一句"没有技能"，白白浪费一步。
_OPTIONAL = {
    "use_skill": lambda: skills.available(),
    "run_skill_script": lambda: skills.available() and settings.skills_allow_exec,
}

_SKILL_TOOLS = {"use_skill", "run_skill_script"}


# --------------------------------------------------------------------------- #
# 注册表：内置 + MCP
# --------------------------------------------------------------------------- #


_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]")


def _alias(server: str, tool: str) -> str:
    base = _SAFE_RE.sub("_", f"mcp_{server}_{tool}")
    if len(base) <= 64:
        return base
    digest = hashlib.sha1(base.encode()).hexdigest()[:8]
    return base[:55] + "_" + digest


def _describe(item: Tool) -> str:
    """use_skill 的说明里带上当前技能清单。

    为什么非带不可：小模型在选工具时主要看 function.description，
    系统提示里那一段"已安装的技能"它经常整段忽略。把清单塞进说明里，
    命中率明显高（同一个问题：不带清单不调用，带了就调）。
    """
    if item.name == "use_skill":
        lines = skills.prompt_lines(12)
        if lines:
            tail = "；".join(f"{x['name']}（{x['description'][:48]}）" for x in lines)
            return item.description + f" 现在装着：{tail}"
    return item.description


def definitions() -> list[Tool]:
    """当前可用的全部工具：技能工具在前，其余内置居中，MCP 在后。"""
    items = [
        item for item in _BUILTINS.values()
        if _OPTIONAL.get(item.name, lambda: True)()
    ]
    # 技能工具排最前：模型挑工具时越靠前越容易选到
    items.sort(key=lambda item: 0 if item.name in _SKILL_TOOLS else 1)
    if not settings.mcp_enabled:
        return items
    seen = {item.name for item in items}
    for server, spec in mcp.manager.tools():
        alias = _alias(server, spec["name"])
        if alias in seen:  # 理论上不会，真撞了就用哈希后缀区分
            alias = _alias(server, spec["name"])[:52] + "_" + hashlib.sha1(
                f"{server}/{spec['name']}".encode()
            ).hexdigest()[:8]
        seen.add(alias)
        items.append(
            Tool(
                name=alias,
                description=str(spec.get("description") or spec["name"]).strip(),
                schema=spec.get("inputSchema") or {"type": "object", "properties": {}},
                source="mcp",
                server=server,
                remote=spec["name"],
            )
        )
    return items


def enabled() -> bool:
    return bool(settings.tools_enabled) and bool(definitions())


def openai_schemas() -> list[dict]:
    """给 /chat/completions 的 tools 字段。没有工具时返回空列表。"""
    if not settings.tools_enabled:
        return []
    out: list[dict] = []
    for item in definitions():
        out.append(
            {
                "type": "function",
                "function": {
                    "name": item.name,
                    "description": _describe(item)[:1024],
                    "parameters": item.schema,
                },
            }
        )
    return out


def catalog() -> list[dict]:
    """给前端和 /tools 用的可读清单。"""
    out: list[dict] = []
    for item in definitions():
        params = (item.schema or {}).get("properties") or {}
        out.append(
            {
                "name": item.name,
                "description": _describe(item),
                "source": item.source,
                "server": item.server,
                "remote": item.remote,
                "required": list((item.schema or {}).get("required") or []),
                "params": [
                    {
                        "name": key,
                        "type": str((value or {}).get("type") or "string"),
                        "description": str((value or {}).get("description") or ""),
                    }
                    for key, value in params.items()
                ],
            }
        )
    return out


def find(name: str) -> Tool | None:
    if name in _BUILTINS:
        return _BUILTINS[name]
    for item in definitions():
        if item.name == name:
            return item
    return None


def _coerce(item: Tool, args: dict) -> dict:
    """模型给的参数经常带引号（{"limit": "8"}），按 schema 掰一下。"""
    if not isinstance(args, dict):
        raise ToolError("参数必须是对象")
    props = (item.schema or {}).get("properties") or {}
    out: dict[str, Any] = {}
    for key, value in args.items():
        if key not in props:
            continue  # 多余参数直接丢，别让模型带的垃圾把工具搞挂
        want = (props[key] or {}).get("type")
        if want == "integer" and isinstance(value, str):
            try:
                value = int(float(value))
            except ValueError:
                raise ToolError(f"参数 {key} 应该是整数") from None
        elif want == "number" and isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                raise ToolError(f"参数 {key} 应该是数字") from None
        elif want == "boolean" and isinstance(value, str):
            value = value.lower() in {"1", "true", "yes", "on"}
        elif want == "string" and not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
        out[key] = value
    missing = [key for key in (item.schema or {}).get("required") or [] if key not in out]
    if missing:
        raise ToolError(f"缺少必填参数：{'、'.join(missing)}")
    return out


async def run(name: str, args: dict | None = None) -> ToolResult:
    started = time.perf_counter()
    args = args if isinstance(args, dict) else {}

    def done(ok: bool, text: str, item: Tool | None = None) -> ToolResult:
        return ToolResult(
            name=name,
            source=(item.source if item else "unknown"),
            server=(item.server if item else ""),
            ok=ok,
            text=text,
            ms=round((time.perf_counter() - started) * 1000),
        )

    item = find(name)
    if item is None:
        return done(False, f"没有叫 {name} 的工具")

    timeout = float(settings.tool_timeout)
    remote_error = False
    try:
        if item.handler is not None:
            kwargs = _coerce(item, args)
            text = await asyncio.wait_for(item.handler(kwargs), timeout)
        else:
            result = await asyncio.wait_for(
                mcp.manager.call(item.server, item.remote, args, timeout=timeout), timeout + 2
            )
            # MCP 允许"调用成功但结果是错误"（isError），这时不能当成正常结果
            remote_error = bool(result.get("isError"))
            text = mcp.render_tool_result(result)
    except asyncio.TimeoutError:
        log.warning("工具 %s 超时（%.0fs）", name, timeout)
        return done(False, f"工具 {name} 超时（{timeout:.0f}s）", item)
    except ToolError as exc:
        return done(False, f"工具 {name} 参数有问题：{exc}", item)
    except mcp.MCPError as exc:
        log.warning("MCP 工具 %s 失败：%s", name, exc)
        return done(False, f"外部工具 {name} 调用失败：{exc}", item)
    except Exception as exc:  # noqa: BLE001
        log.exception("工具 %s 异常", name)
        return done(False, f"工具 {name} 出错了：{type(exc).__name__}: {exc}", item)

    text = (text or "").strip()
    if not text:
        text = "（工具没有返回内容）"
    cap = max(500, item.max_output or settings.tool_max_output)
    if len(text) > cap:
        text = text[:cap] + f"\n……（输出过长，后面 {len(text) - cap} 字已截断）"
    log.info("工具 %s 完成 %dms，%d 字", name, round((time.perf_counter() - started) * 1000), len(text))
    return done(not remote_error, text, item)
