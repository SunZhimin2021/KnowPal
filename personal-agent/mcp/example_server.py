#!/usr/bin/env python3
"""一个最小的 MCP 服务器（stdio 传输，纯标准库，不依赖任何包）。

存在的意义有两个：
  1. 让 personal-agent 的 MCP 客户端有个确定能跑起来的对端，用来验证链路；
  2. 当模板：要写自己的 MCP 服务器，照这个改就行，不用先啃官方 SDK。

协议：行分隔的 JSON-RPC 2.0，一行一条消息。
支持的方法：initialize / notifications/initialized / ping / tools/list / tools/call。

单独跑起来手测（每行输入一条 JSON）：
    echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | python3 mcp/example_server.py
"""

from __future__ import annotations

import json
import sys
import traceback
from datetime import datetime, timezone

SERVER_INFO = {"name": "example-server", "version": "0.1.0"}
PROTOCOL = "2025-06-18"

TOOLS = [
    {
        "name": "add",
        "description": "把两个数字相加。用来验证参数传递。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number", "description": "第一个数"},
                "b": {"type": "number", "description": "第二个数"},
            },
            "required": ["a", "b"],
        },
    },
    {
        "name": "echo",
        "description": "原样返回你给的文本。用来验证中文和长文本的编解码。",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要回显的文本"}},
            "required": ["text"],
        },
    },
    {
        "name": "server_time",
        "description": "返回这个 MCP 服务器所在机器的当前时间（UTC）。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def log(message: str) -> None:
    # 注意：stdout 是协议通道，任何日志都必须走 stderr
    print(f"[example-mcp] {message}", file=sys.stderr, flush=True)


def text_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def call_tool(name: str, arguments: dict) -> dict:
    if name == "add":
        try:
            a = float(arguments.get("a"))
            b = float(arguments.get("b"))
        except (TypeError, ValueError):
            return text_result("a 和 b 都必须是数字", is_error=True)
        total = a + b
        pretty = int(total) if total == int(total) else total
        return text_result(f"{pretty}")
    if name == "echo":
        return text_result(str(arguments.get("text") or ""))
    if name == "server_time":
        now = datetime.now(timezone.utc).astimezone()
        return text_result(now.strftime("%Y-%m-%d %H:%M:%S %Z"))
    return text_result(f"没有叫 {name} 的工具", is_error=True)


def handle(method: str, params: dict) -> dict:
    if method == "initialize":
        requested = (params or {}).get("protocolVersion") or PROTOCOL
        return {
            "protocolVersion": requested,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        params = params or {}
        return call_tool(str(params.get("name") or ""), params.get("arguments") or {})
    raise KeyError(method)


def send(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    log("started，等待 JSON-RPC 请求")
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            log(f"收到非 JSON：{raw[:100]}")
            send({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(message, dict):
            continue

        is_notification = "id" not in message
        method = str(message.get("method") or "")
        mid = message.get("id")
        try:
            result = handle(method, message.get("params") or {})
        except KeyError:
            if not is_notification:
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32601, "message": f"Method not found: {method}"}})
            continue
        except Exception as exc:  # noqa: BLE001
            log(traceback.format_exc())
            if not is_notification:
                send({"jsonrpc": "2.0", "id": mid,
                      "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}})
            continue

        if not is_notification:
            send({"jsonrpc": "2.0", "id": mid, "result": result})
    log("stdin 关闭，退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
