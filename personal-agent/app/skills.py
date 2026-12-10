"""技能（skills）：给模型"按需加载"的操作手册。

一个技能就是一个目录：

    skills/<名字>/SKILL.md        ← 必需：YAML frontmatter + 正文
    skills/<名字>/scripts/...      ← 可选：技能自带的脚本、模板、参考资料

SKILL.md 的头部长这样（和 Claude / DSH 的技能格式一致，拷进来就能用）：

    ---
    name: doc-brief
    description: 把一份文档整理成结构化速读笔记：结论 / 要点 / 风险 / 可复用点
    allowed-tools: [search_library]
    ---
    正文：模型加载这一份之后照着做的流程说明。

为什么不一上来就把正文塞进提示词：
  10 个技能 × 每个 2000 字，就是两万字上下文，还没开口说话就把窗口占满了。
  所以系统提示里只放 name + description（几十个字），模型觉得任务对得上，
  再调用 use_skill 把那一份正文取出来。这就是"按需调用"的全部含义。

技能是**文本**，不是代码。要跑技能自带的脚本必须显式打开 SKILLS_ALLOW_EXEC，
因为那等于允许上传技能的人在这个容器里执行任意命令。
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .config import settings

log = logging.getLogger("skills")

# ── 限制：技能是用户上传的东西，任何一项都得有上限 ─────────────────────────
MAX_SKILL_BYTES = 10 * 1024 * 1024      # 单个技能目录总大小
MAX_SKILL_FILES = 200                   # 单个技能文件数
MAX_MD_BYTES = 512 * 1024               # 单个文件读出来的上限
MAX_ZIP_BYTES = 40 * 1024 * 1024        # 上传 zip 的大小上限
MAX_BODY_CHARS = 12000                  # 正文喂给模型的上限
MAX_SCRIPT_SECONDS = 60
MAX_SCRIPT_OUTPUT = 6000

_NAME_OK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FRONT = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*\r?\n?", re.S)
_SKIP_DIRS = {"__MACOSX", ".git", "node_modules", "__pycache__", ".venv"}


class SkillError(RuntimeError):
    """技能层面的可预期错误，消息会直接展示给用户/模型。"""


def slug(value: str) -> str:
    """把任意名字压成合法目录名：小写、只留 a-z0-9_-、截 64。"""
    text = re.sub(r"[^a-z0-9_-]+", "-", str(value).strip().lower()).strip("-_")
    return text[:64] or "skill"


@dataclass
class Skill:
    name: str
    description: str
    body: str
    path: Path
    files: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    enabled: bool = True
    error: str = ""
    version: str = ""
    meta: dict = field(default_factory=dict)
    mtime: float = 0.0

    def catalog(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "files": self.files,
            "allowed_tools": self.allowed_tools,
            "enabled": self.enabled,
            "version": self.version,
            "error": self.error,
            "path": str(self.path),
            "body_chars": len(self.body),
        }


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #


def parse_skill_text(raw: str, dir_name: str, *, enabled: bool = True,
                     mtime: float = 0.0, path: Path | None = None) -> Skill:
    """解析一份 SKILL.md 的文本。名字缺省用目录名，说明缺省用正文第一行。

    文本和文件分开，是为了让"网页上编辑/新建"能在**写盘之前**先校验一遍。
    """
    if len(raw) > MAX_MD_BYTES:
        raw = raw[:MAX_MD_BYTES]
    head: dict[str, Any] = {}
    body = raw
    match = _FRONT.match(raw)
    if match:
        try:
            loaded = yaml.safe_load(match.group(1))
        except yaml.YAMLError as exc:
            raise SkillError(f"frontmatter 不是合法 YAML：{exc}") from exc
        if loaded is not None and not isinstance(loaded, dict):
            raise SkillError("frontmatter 必须是 key: value 形式")
        head = loaded or {}
        body = raw[match.end():]

    body = body.strip()
    if not body:
        raise SkillError("SKILL.md 只有头部、没有正文（正文才是模型要照做的东西）")

    name = slug(head.get("name") or dir_name)
    description = str(head.get("description") or "").strip()
    if not description:
        # 没写说明的技能等于没装：模型在清单里看不到任何线索，永远不会加载它
        for line in body.splitlines():
            text = line.strip().lstrip("#").strip()
            if text:
                description = text[:160]
                break
    allowed = head.get("allowed-tools") or head.get("allowed_tools") or []
    if isinstance(allowed, str):
        allowed = [part.strip() for part in allowed.split(",") if part.strip()]
    if not isinstance(allowed, list):
        allowed = []

    return Skill(
        name=name,
        description=description or "（没有说明）",
        body=body,
        path=path or Path(dir_name),
        allowed_tools=[str(x) for x in allowed],
        enabled=enabled,
        version=str(head.get("version") or ""),
        meta={k: v for k, v in head.items() if k not in {"name", "description", "allowed-tools"}},
        mtime=mtime,
    )


def parse_skill_file(path: Path, *, enabled: bool = True) -> Skill:
    raw = path.read_text(encoding="utf-8", errors="replace")
    return parse_skill_text(
        raw, path.parent.name, enabled=enabled,
        mtime=path.stat().st_mtime, path=path.parent,
    )


def list_files(root: Path) -> list[str]:
    """技能目录下的相对路径清单（跳过隐藏文件和垃圾），给模型看有哪些可用资源。"""
    out: list[str] = []
    for item in sorted(root.rglob("*")):
        if len(out) >= MAX_SKILL_FILES:
            break
        if any(part in _SKIP_DIRS or part.startswith(".") for part in item.relative_to(root).parts):
            continue
        if item.is_file() and item.name != "SKILL.md":
            out.append(str(item.relative_to(root)).replace("\\", "/"))
    return out


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #


class Registry:
    def __init__(self) -> None:
        self._skills: dict[str, Skill] = {}
        self._loaded_at = 0.0
        self._errors: list[str] = []

    @property
    def root(self) -> Path:
        return settings.skills_dir

    def _state_path(self) -> Path:
        return self.root / ".state.json"

    def _disabled(self) -> set[str]:
        path = self._state_path()
        if not path.exists():
            return set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return set()
        names = data.get("disabled") if isinstance(data, dict) else None
        return {str(x) for x in names} if isinstance(names, list) else set()

    def _save_disabled(self, names: set[str]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._state_path().write_text(
            json.dumps({"disabled": sorted(names)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def reload(self, ttl: float = 0.0) -> None:
        """扫一遍 skills 目录。默认每次调用都扫（几十个目录，1ms 量级）。"""
        now = time.monotonic()
        if ttl and now - self._loaded_at < ttl:
            return
        self._loaded_at = now
        self._errors = []
        skills: dict[str, Skill] = {}

        root = self.root
        if not settings.skills_enabled:
            self._skills = {}
            return
        if not root.exists():
            self._skills = {}
            return

        disabled = self._disabled()
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or child.name in _SKIP_DIRS:
                continue
            md = child / "SKILL.md"
            if not md.exists():
                # 允许多套一层：skills/<作者>/<技能>/SKILL.md
                nested = [p for p in child.iterdir() if p.is_dir() and (p / "SKILL.md").exists()]
                if len(nested) == 1:
                    md = nested[0] / "SKILL.md"
                elif len(nested) > 1:
                    self._errors.append(f"{child.name}: 这一层有多个技能，请一个一个放（{', '.join(p.name for p in nested)}）")
                    continue
                else:
                    continue
            try:
                skill = parse_skill_file(md, enabled=md.parent.name not in disabled)
            except SkillError as exc:
                self._errors.append(f"{md.parent.name}: {exc}")
                continue
            except OSError as exc:
                self._errors.append(f"{md.parent.name}: 读不了 {md}：{exc}")
                continue
            skill.files = list_files(skill.path)
            if md.parent.name in disabled:
                skill.enabled = False
            if skill.name in skills:
                self._errors.append(f"{skill.name}: 和另一个技能重名，已忽略 {md.parent}")
                continue
            skills[skill.name] = skill

        self._skills = skills

    def all(self) -> list[Skill]:
        self.reload(ttl=1.0)
        return [self._skills[key] for key in sorted(self._skills)]

    def enabled(self) -> list[Skill]:
        return [item for item in self.all() if item.enabled and not item.error]

    def get(self, name: str) -> Skill | None:
        self.reload(ttl=1.0)
        target = slug(name)
        if target in self._skills:
            return self._skills[target]
        # 允许直接用目录名/原名大小写不一致地找
        for key, item in self._skills.items():
            if key.lower() == target.lower():
                return item
        return None

    def errors(self) -> list[str]:
        self.reload(ttl=1.0)
        return list(self._errors)

    def set_enabled(self, name: str, value: bool) -> Skill:
        skill = self.get(name)
        if skill is None:
            raise SkillError(f"没有叫 {name} 的技能")
        disabled = self._disabled()
        if value:
            disabled.discard(skill.path.name)
        else:
            disabled.add(skill.path.name)
        self._save_disabled(disabled)
        self.reload()
        return self.get(skill.name) or skill


registry = Registry()


# --------------------------------------------------------------------------- #
# 给模型看的清单 / 加载
# --------------------------------------------------------------------------- #


def prompt_lines(limit: int | None = None) -> list[dict]:
    """系统提示里的技能清单：只给名字和一句说明。"""
    items = registry.enabled()
    if limit and len(items) > limit:
        items = items[:limit]
    return [{"name": item.name, "description": item.description[:160]} for item in items]


def available() -> bool:
    return bool(settings.skills_enabled and registry.enabled())


def load_body(name: str) -> str:
    """use_skill 的实现：把某一份技能说明完整取出来。"""
    skill = registry.get(name)
    if skill is None:
        known = "、".join(item.name for item in registry.enabled()) or "（一个都没有）"
        raise SkillError(f"没有叫 {name} 的技能。可用的是：{known}")
    if not skill.enabled:
        raise SkillError(f"技能 {skill.name} 已停用，需要在「技能」页打开")
    if skill.error:
        raise SkillError(f"技能 {skill.name} 有问题：{skill.error}")

    parts = [f"技能 {skill.name}：{skill.description}", ""]
    if skill.files:
        parts.append("自带文件（需要时用 use_skill(name=%r, file=...) 读）：" % skill.name)
        parts.extend(f"- {item}" for item in skill.files)
        parts.append("")
    body = skill.body
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + f"\n……（正文还有 {len(skill.body) - MAX_BODY_CHARS} 字，已截断）"
    parts.append("--- 技能说明 ---")
    parts.append(body)
    parts.append("--- 说明结束 ---")
    parts.append("请照着上面的流程做；需要资料或工具时正常调用别的工具。")
    return "\n".join(parts)


def read_file(name: str, relpath: str) -> str:
    """读技能自带的文件（必须在这个技能目录里，不许跳出去）。"""
    skill = registry.get(name)
    if skill is None:
        raise SkillError(f"没有叫 {name} 的技能")
    if not relpath.strip():
        raise SkillError("要读哪个文件？file 不能为空")

    root = skill.path.resolve()
    target = (root / relpath).resolve()
    if target != root and root not in target.parents:
        raise SkillError("文件路径越界了（只能读这个技能目录里的文件）")
    if not target.exists() or not target.is_file():
        listing = "、".join(skill.files) or "（没有自带文件）"
        raise SkillError(f"{relpath} 不存在。这个技能里有：{listing}")
    if target.stat().st_size > MAX_MD_BYTES:
        raise SkillError(f"{relpath} 太大了（>{MAX_MD_BYTES // 1024}KB），不适合整份读")

    text = target.read_text(encoding="utf-8", errors="replace")
    return f"技能 {skill.name} 的文件 {relpath}：\n\n{text}"


# --------------------------------------------------------------------------- #
# 自带脚本（默认关闭）
# --------------------------------------------------------------------------- #


def _interpreter(suffix: str) -> list[str] | None:
    if suffix == ".py":
        return [sys.executable]
    if suffix == ".sh":
        return ["bash"]
    if suffix == ".js":
        return ["node"]
    return None


def run_script(name: str, script: str, args: list[str]) -> str:
    """跑技能自带脚本。这是本模块唯一能执行代码的入口，必须显式打开开关。"""
    if not settings.skills_allow_exec:
        raise SkillError(
            "技能脚本执行是关着的（SKILLS_ALLOW_EXEC=false）。"
            "要让技能跑脚本，在 .env 里打开它并重启 api——这会允许上传的技能执行任意命令。"
        )
    skill = registry.get(name)
    if skill is None:
        raise SkillError(f"没有叫 {name} 的技能")

    root = skill.path.resolve()
    target = (root / script).resolve()
    if target != root and root not in target.parents:
        raise SkillError("脚本路径越界了")
    if not target.exists() or not target.is_file():
        raise SkillError(f"{script} 不存在。这个技能里有：{'、'.join(skill.files) or '（没有自带文件）'}")

    prefix = _interpreter(target.suffix.lower())
    if prefix is None:
        raise SkillError(f"不认识的文件类型 {target.suffix}（只支持 .py / .sh / .js）")
    if prefix[0] != sys.executable and shutil.which(prefix[0]) is None:
        raise SkillError(f"容器里没有 {prefix[0]}，跑不了这个脚本")

    command = [*prefix, str(target), *[str(a) for a in args]]
    log.info("跑技能脚本：%s", " ".join(command))
    try:
        done = subprocess.run(
            command,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=MAX_SCRIPT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise SkillError(f"脚本超过 {MAX_SCRIPT_SECONDS} 秒没跑完，已杀掉") from None
    except OSError as exc:
        raise SkillError(f"启动脚本失败：{exc}") from exc

    output = (done.stdout or "") + (("\n[stderr]\n" + done.stderr) if done.stderr.strip() else "")
    output = output.strip() or "（脚本没有任何输出）"
    if len(output) > MAX_SCRIPT_OUTPUT:
        output = output[:MAX_SCRIPT_OUTPUT] + "\n……（输出过长已截断）"
    if done.returncode != 0:
        return f"脚本 {script} 退出码 {done.returncode}：\n{output}"
    return output


# --------------------------------------------------------------------------- #
# 导入 / 删除
# --------------------------------------------------------------------------- #


def _safe_member(name: str) -> str:
    """zip 成员的相对路径：去掉绝对路径和 ..，跳过垃圾。"""
    raw = name.replace("\\", "/").strip()
    if not raw or raw.endswith("/"):
        return ""
    parts = [part for part in raw.split("/") if part not in {"", ".", ".."}]
    if not parts or parts[0] in _SKIP_DIRS:
        return ""
    if any(part in _SKIP_DIRS or part.startswith(".") for part in parts):
        return ""
    return "/".join(parts)


def _copy_tree(src: Path, dest: Path) -> tuple[int, int]:
    """把 src 拷进 dest，边拷边算大小/文件数，超限就回滚。"""
    if dest.exists():
        shutil.rmtree(dest)
    total = 0
    count = 0
    dest.mkdir(parents=True, exist_ok=True)
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        if any(part in _SKIP_DIRS or part.startswith(".") for part in rel.parts):
            continue
        if item.is_dir():
            continue
        count += 1
        total += item.stat().st_size
        if count > MAX_SKILL_FILES:
            shutil.rmtree(dest, ignore_errors=True)
            raise SkillError(f"文件太多（>{MAX_SKILL_FILES} 个）")
        if total > MAX_SKILL_BYTES:
            shutil.rmtree(dest, ignore_errors=True)
            raise SkillError(f"太大了（>{MAX_SKILL_BYTES // 1024 // 1024}MB）")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
    return count, total


def _candidate_roots(root: Path) -> list[Path]:
    """在解压/上传的目录里找出所有技能根（含 SKILL.md 的目录）。"""
    if (root / "SKILL.md").exists():
        return [root]
    found = [item for item in sorted(root.rglob("SKILL.md")) if item.is_file()]
    roots: list[Path] = []
    for md in found:
        parent = md.parent
        # 同一个技能被套了多层目录时，取最外层的那个
        if root not in parent.parents and parent != root:
            roots.append(parent)
        else:
            roots.append(parent)
    # 去重：去掉被更外层目录包含的
    unique: list[Path] = []
    for item in roots:
        if any(item != other and other in item.parents for other in roots):
            continue
        unique.append(item)
    return unique


def import_dir(src: Path, *, overwrite: bool = True) -> dict:
    """把一个目录当作一个或多个技能导入。"""
    if not src.exists():
        raise SkillError(f"{src} 不存在")
    results = []
    for root in _candidate_roots(src):
        md = root / "SKILL.md"
        if not md.exists():
            continue
        try:
            parsed = parse_skill_file(md)
        except SkillError as exc:
            results.append({"ok": False, "name": root.name, "error": str(exc)})
            continue
        name = parsed.name
        dest = settings.skills_dir / name
        if dest.exists() and not overwrite:
            results.append({"ok": False, "name": name, "error": "已存在同名技能"})
            continue
        try:
            count, total = _copy_tree(root, dest)
        except SkillError as exc:
            results.append({"ok": False, "name": name, "error": str(exc)})
            continue
        results.append({
            "ok": True,
            "name": name,
            "files": count,
            "bytes": total,
            "replaced": md.parent.name != name and dest.exists(),
        })
    if not results:
        raise SkillError("没找到 SKILL.md。一个技能至少要有一个「<名字>/SKILL.md」文件")
    registry.reload()
    return {"imported": [r for r in results if r["ok"]], "failed": [r for r in results if not r["ok"]]}


def import_zip(path: Path, *, overwrite: bool = True) -> dict:
    # 上传的 zip 先落到临时目录，再按目录导入；临时目录由调用方清理
    if path.stat().st_size > MAX_ZIP_BYTES:
        raise SkillError(f"zip 太大了（>{MAX_ZIP_BYTES // 1024 // 1024}MB）")
    if not zipfile.is_zipfile(path):
        raise SkillError("这个文件不是 zip")
    work = path.parent / (path.stem + "-unzip")
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as zf:
        total = 0
        for info in zf.infolist():
            rel = _safe_member(info.filename)
            if not rel:
                continue
            total += info.file_size
            if total > MAX_ZIP_BYTES:
                raise SkillError("解压后太大，已中止")
            target = (work / rel).resolve()
            if work not in target.parents and target != work:
                continue  # 路径穿越，直接丢
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
    try:
        return import_dir(work, overwrite=overwrite)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def delete(name: str) -> dict:
    skill = registry.get(name)
    if skill is None:
        raise SkillError(f"没有叫 {name} 的技能")
    dest = skill.path.resolve()
    root = settings.skills_dir.resolve()
    if root not in dest.parents:
        raise SkillError("这个技能不在 skills 目录里，拒绝删除")
    shutil.rmtree(dest, ignore_errors=True)
    registry.reload()
    return {"ok": True, "name": skill.name, "deleted": str(dest)}


# --------------------------------------------------------------------------- #
# 新建 / 编辑（网页上直接写）
# --------------------------------------------------------------------------- #

SKELETON = """## 什么时候用

（写清楚什么情况下该用这个技能——模型主要靠这句话判断要不要加载它）

## 步骤

1. 
2. 
3. 

## 输出格式

（要求什么样的结构，就写成模板）
"""


def _check_name(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise SkillError("名字不能为空")
    name = slug(raw)
    # slug 会把中文和符号都吃掉，只剩兜底的 "skill"。这种情况要说清楚，别偷偷改名
    if name == "skill" and raw.lower() != "skill":
        raise SkillError(f"名字 {raw!r} 里没有可用的英文字符（只能用 a-z 0-9 - _）")
    if not _NAME_OK.match(name):
        raise SkillError(f"名字不合法：{name}（只能用 a-z 0-9 - _，且不超过 64 个字符）")
    return name


def create(name: str = "", description: str = "", body: str = "") -> dict:
    """新建一个技能。写盘之前先用解析器校验一遍，坏内容不落盘。"""
    if not settings.skills_enabled:
        raise SkillError("技能功能关着（SKILLS_ENABLED=false）")
    if not str(name or "").strip():
        raise SkillError("名字不能为空")
    target = _check_name(name)
    description = str(description or "").strip()
    if not description:
        raise SkillError("说明不能为空——模型就是靠这句话判断什么时候该加载它")
    text = f"---\nname: {target}\ndescription: {description}\n---\n\n{(body or '').strip() or SKELETON.strip()}\n"
    parse_skill_text(text, target)

    dest = settings.skills_dir / target
    if dest.exists():
        raise SkillError(f"已经有叫 {target} 的技能了")
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "SKILL.md").write_text(text, encoding="utf-8")
    registry.reload()
    return {"ok": True, "name": target, "path": str(dest), "body": text}


def save_body(name: str, text: str) -> dict:
    """网页上编辑 SKILL.md 全文。改 frontmatter 里的 name 会连目录一起改。"""
    skill = registry.get(name)
    if skill is None:
        raise SkillError(f"没有叫 {name} 的技能")
    text = str(text or "")
    if not text.strip():
        raise SkillError("内容不能为空")

    parsed = parse_skill_text(text, skill.path.name)  # 先校验，坏的不落盘
    rename_to = ""
    if parsed.name != skill.name:
        root = settings.skills_dir.resolve()
        if skill.path.resolve().parent != root:
            raise SkillError("这个技能在子目录里，改名字请手动移动目录")
        if (root / parsed.name).exists():
            raise SkillError(f"已经有叫 {parsed.name} 的技能了")
        rename_to = parsed.name

    (skill.path / "SKILL.md").write_text(text, encoding="utf-8")
    if rename_to:
        skill.path.rename(settings.skills_dir / rename_to)
    registry.reload()
    final = registry.get(rename_to or skill.name)
    return {
        "ok": True,
        "name": final.name if final else (rename_to or skill.name),
        "renamed": rename_to,
    }


def _head(raw: str) -> dict:
    """取 frontmatter 里的字段，解析失败就当空（这里只用来判断有没有 name）。"""
    match = _FRONT.match(raw or "")
    if not match:
        return {}
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def import_md(filename: str, text: str) -> dict:
    """单个 .md 文件的导入。frontmatter 里的 name 优先，其次用文件名。"""
    raw = str(text or "")
    if not raw.strip():
        raise SkillError("文件是空的")
    declared = str(_head(raw).get("name") or "").strip()
    if declared:
        target = _check_name(declared)
    else:
        stem = Path(str(filename or "")).stem.strip()
        if not stem or stem.lower() in {"skill", "skillmd"}:
            raise SkillError(
                "这个文件叫 SKILL.md，里面又没写 name。请在 frontmatter 里加一行 name，"
                "或者把文件名改成技能名（例如 weekly-notes.md）"
            )
        target = _check_name(stem)
    parse_skill_text(raw, target)
    dest = settings.skills_dir / target
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "SKILL.md").write_text(raw, encoding="utf-8")
    registry.reload()
    return {
        "imported": [{"ok": True, "name": target, "files": 1, "bytes": len(raw.encode("utf-8"))}],
        "failed": [],
    }
