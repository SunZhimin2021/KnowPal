"""数据库连接池与建表。表结构用 schema.sql，维度在启动时注入。"""
from __future__ import annotations

import pathlib

import asyncpg

from .config import settings

_pool: asyncpg.Pool | None = None


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("数据库连接池尚未初始化，应先调用 connect()")
    return _pool


async def connect() -> asyncpg.Pool:
    global _pool
    if _pool is not None:
        return _pool
    _pool = await asyncpg.create_pool(dsn=settings.database_url, min_size=1, max_size=8)
    sql = pathlib.Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    sql = sql.replace("{dim}", str(settings.embed_dim))
    async with _pool.acquire() as conn:
        await conn.execute(sql)
    return _pool


async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
