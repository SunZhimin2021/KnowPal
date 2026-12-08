"""调用 Mac 宿主机上的 DSH 桥（scripts/dsh_bridge.py）。

为什么不让 DSH 跑在容器里：任务要操作的是你 Mac 上的真实文件，
而且 DSH 的本地沙箱在容器里行为不确定。放在宿主、用窄 HTTP 接口连，边界更清楚。
"""
from __future__ import annotations

import httpx

from .config import settings


async def run_task(task: str, workspace: str = "", timeout: int = 900) -> dict:
    if not settings.dsh_enabled:
        return {
            "ok": False,
            "error": "DSH 未启用。把 .env 里 DSH_ENABLED 改成 true，并在 Mac 上启动 scripts/dsh_bridge.py",
        }
    workspace = workspace or settings.dsh_default_workspace
    if not workspace:
        return {"ok": False, "error": "没有指定工作区（DSH_DEFAULT_WORKSPACE 或请求里传 workspace）"}

    headers = {}
    if settings.dsh_bridge_token:
        headers["Authorization"] = f"Bearer {settings.dsh_bridge_token}"

    try:
        async with httpx.AsyncClient(timeout=timeout + 30) as client:
            resp = await client.post(
                f"{settings.dsh_bridge_url}/run",
                json={"task": task, "workspace": workspace, "timeout": timeout},
                headers=headers,
            )
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"连接 DSH 桥失败：{exc}"}
