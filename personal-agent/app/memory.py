"""记忆：画像（YAML，人可读）+ 情节（Postgres）。

画像是主副本（memory/profile.yaml），数据库只存情节和检索用的分块。
画像不放进向量库——它会漂移、会丢、改不了。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import yaml

from .config import settings
from .db import pool
from .docmeta import clean_text

_lock = threading.Lock()
_cache: tuple[float, dict] | None = None


def profile_path() -> Path:
    return settings.memory_dir / "profile.yaml"


def load_profile() -> dict:
    global _cache
    path = profile_path()
    stat = path.stat() if path.exists() else None
    with _lock:
        if _cache is not None and stat is not None and stat.st_mtime == _cache[0]:
            return _cache[1]
        if stat is None:
            data: dict = {}
        else:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        _cache = (stat.st_mtime if stat else 0.0, data)
        return data


def save_profile_text(text: str) -> dict:
    """接收原始 YAML 文本，先校验再落盘。"""
    parsed = yaml.safe_load(text)
    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise ValueError("画像必须是 YAML 映射（key: value）")
    path = profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    global _cache
    _cache = (path.stat().st_mtime, parsed)
    return parsed


def render_profile(profile: dict) -> str:
    lines: list[str] = []

    identity = profile.get("identity") or {}
    if identity:
        bits = [f"{k}={v}" for k, v in identity.items() if v]
        if bits:
            lines.append("身份：" + "，".join(bits))

    traits = [str(t.get("claim")) for t in (profile.get("traits") or []) if t.get("claim")]
    if traits:
        lines.append("特征：" + "；".join(traits[:12]))

    prefs = profile.get("preferences") or {}
    if prefs:
        lines.append("偏好：" + "；".join(f"{k}={v}" for k, v in prefs.items()))

    goals = [str(g.get("text")) for g in (profile.get("goals") or []) if g.get("text")]
    if goals:
        lines.append("当前目标：" + "；".join(goals[:6]))

    # 注意：red_lines 故意不注入对话提示词。
    # 它们约束的是"能不能执行某个动作"，该由执行层在调用前判断，
    # 而不是让模型在回答里复述——小模型看到红线会把它当成自己的能力限制，
    # 说出"我无法查看你的资料"这类莫名其妙的话。
    return "\n".join(lines) if lines else "（画像还是空的，先填写 memory/profile.yaml）"


async def recent_episodes(session_id: str, limit: int = 8) -> list[dict]:
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            "select role, content from episodes where session_id = $1 order by id desc limit $2",
            session_id,
            limit,
        )
    return [dict(r) for r in reversed(rows)]


async def append_episode(
    session_id: str, role: str, content: str, meta: dict | None = None
) -> None:
    payload = json.dumps(meta or {}, ensure_ascii=False)
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                insert into sessions (id) values ($1)
                on conflict (id) do update set updated_at = now()
                """,
                session_id,
            )
            await conn.execute(
                "insert into episodes (session_id, role, content, meta) values ($1, $2, $3, $4::jsonb)",
                session_id,
                role,
                clean_text(content),
                payload,
            )
