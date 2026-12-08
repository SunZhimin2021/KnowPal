"""后台任务：从 jobs 表领取摄入任务并执行。

不用 Redis，Postgres 的 FOR UPDATE SKIP LOCKED 对单用户够用，
少一个组件就少一个半夜会挂的东西。
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from . import ingest, library
from .config import settings
from .db import close, connect, pool

log = logging.getLogger("worker")

POLL_SECONDS = 2.0


async def claim() -> dict | None:
    async with pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            update jobs
               set status = 'running', started_at = now()
             where id = (
                   select id from jobs
                    where status = 'queued'
                    order by id
                    limit 1
                    for update skip locked
             )
            returning id, kind, payload
            """
        )
    return dict(row) if row else None


async def finish(job_id: int, status: str, result: dict | None = None, error: str | None = None) -> None:
    payload = json.dumps(result, ensure_ascii=False) if result is not None else None
    async with pool().acquire() as conn:
        await conn.execute(
            """
            update jobs
               set status = $2, result = $3::jsonb, error = $4, finished_at = now()
             where id = $1
            """,
            job_id,
            status,
            payload,
            error,
        )


async def run_once() -> bool:
    row = await claim()
    if row is None:
        return False

    job_id = row["id"]
    kind = row["kind"]
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    log.info("领取任务 %s kind=%s", job_id, kind)

    try:
        if kind == "ingest":
            result = await ingest.ingest_file(
                Path(payload["path"]), tier=payload.get("tier", "internal")
            )
        elif kind == "ingest_batch":
            result = await library.process_batch(job_id, payload)
        else:
            raise ValueError(f"未知任务类型：{kind}")
        await finish(job_id, "done", result=result)
        log.info("任务 %s 完成 %s", job_id, result)
    except Exception as exc:  # noqa: BLE001
        log.exception("任务 %s 失败", job_id)
        await finish(job_id, "failed", error=str(exc)[:2000])
    return True


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    await connect()
    settings.upload_temp_dir.mkdir(parents=True, exist_ok=True)
    settings.docs_dir.mkdir(parents=True, exist_ok=True)
    log.info("worker 启动，等待任务")
    try:
        while True:
            if not await run_once():
                await asyncio.sleep(POLL_SECONDS)
    finally:
        await close()


if __name__ == "__main__":
    asyncio.run(main())
