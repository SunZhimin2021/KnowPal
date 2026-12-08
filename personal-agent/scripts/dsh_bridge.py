#!/usr/bin/env python3
"""把 DSH 的 headless 模式包成一个本地 HTTP 服务。

为什么要有这层：DSH 应该跑在 Mac 宿主上（任务的真实文件在这里），
而 agent 跑在容器里。用一条窄的 HTTP 接口隔开，比把 DSH 塞进容器干净得多。

只用标准库，macOS 自带的 python3 就能跑：

    export DSH_BRIDGE_TOKEN=$(openssl rand -hex 24)
    python3 scripts/dsh_bridge.py --workspace-root ~/agent-workspaces

然后用 pipx（或任意方式）保证 `dsh` 在 PATH 上：

    pipx install deepseek-harness-sdk
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DSH_BIN = os.environ.get("DSH_BIN", "dsh")
TOKEN = os.environ.get("DSH_BRIDGE_TOKEN", "")
WORKSPACE_ROOT = Path(
    os.environ.get("DSH_WORKSPACE_ROOT", str(Path.home() / "agent-workspaces"))
).expanduser()


def run_dsh(task: str, workspace: str, timeout: int) -> dict:
    root = WORKSPACE_ROOT.resolve()
    ws = Path(workspace).expanduser().resolve()
    if ws != root and root not in ws.parents:
        raise ValueError(f"工作区必须位于 {root} 之下")
    if not ws.is_dir():
        raise ValueError(f"工作区不存在：{ws}")

    cmd = [
        DSH_BIN,
        "--profile",
        "headless",
        "--json",
        "--permission-mode",
        "workspace-write",
        "--approval-policy",
        "never",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        input=task,
        text=True,
        capture_output=True,
        cwd=str(ws),
        timeout=timeout,
    )

    events: list[dict] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    session_id = next(
        (e.get("sessionId") for e in events if e.get("type") == "session"), None
    )
    final = next((e for e in events if e.get("type") == "final"), None) or {}
    reason = (final.get("reason") or {}).get("kind")
    # 退出码 0 不等于成功，必须同时看 final.reason.kind
    ok = proc.returncode == 0 and bool(final) and reason == "completed"

    return {
        "ok": ok,
        "text": final.get("text", ""),
        "session_id": session_id,
        "reason": reason,
        "exit_code": proc.returncode,
        "events": len(events),
        "tool_calls": sum(1 for e in events if e.get("type") == "tool_call"),
        "stderr_tail": proc.stderr[-1500:] if proc.stderr else "",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "dsh-bridge/0.1"
    protocol_version = "HTTP/1.1"

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._json(
                200,
                {
                    "ok": True,
                    "dsh_on_path": shutil.which(DSH_BIN) is not None,
                    "workspace_root": str(WORKSPACE_ROOT),
                },
            )
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/run":
            self._json(404, {"error": "not found"})
            return

        if TOKEN:
            header = self.headers.get("Authorization") or ""
            supplied = header[7:].strip() if header.startswith("Bearer ") else ""
            if not hmac.compare_digest(supplied, TOKEN):
                self._json(401, {"error": "bad token"})
                return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "bad json"})
            return

        task = (payload.get("task") or "").strip()
        if not task:
            self._json(400, {"error": "empty task"})
            return

        workspace = payload.get("workspace") or str(WORKSPACE_ROOT)
        timeout = int(payload.get("timeout") or 900)

        try:
            result = run_dsh(task, workspace, timeout)
        except subprocess.TimeoutExpired:
            self._json(504, {"ok": False, "error": f"执行超时（{timeout}s）"})
            return
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"ok": False, "error": str(exc)})
            return
        self._json(200, result)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("dsh-bridge: " + fmt % args + "\n")


def main() -> None:
    global WORKSPACE_ROOT

    parser = argparse.ArgumentParser(description="DSH headless HTTP 桥")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（容器要访问，默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--workspace-root", default=str(WORKSPACE_ROOT))
    args = parser.parse_args()

    WORKSPACE_ROOT = Path(args.workspace_root).expanduser().resolve()
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)

    if not TOKEN:
        sys.stderr.write(
            "警告：未设置 DSH_BRIDGE_TOKEN，接口无鉴权。建议 export 一个随机串。\n"
        )
    if shutil.which(DSH_BIN) is None:
        sys.stderr.write(f"警告：PATH 上找不到 {DSH_BIN}，/run 会失败。\n")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    sys.stderr.write(
        f"dsh-bridge 监听 http://{args.host}:{args.port}，工作区根 {WORKSPACE_ROOT}\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("dsh-bridge 退出\n")


if __name__ == "__main__":
    main()
