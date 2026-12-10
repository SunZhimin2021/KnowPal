#!/usr/bin/env python3
"""MCP 客户端自测：两种传输、配置解析、工具过滤，全部在一个进程里跑完。

    python scripts/test_mcp.py

只依赖标准库 + httpx（app/mcp.py 本身也就这两个），所以可以直接在
宿主机上跑，也可以在容器里跑：
    docker compose exec -T api python scripts/test_mcp.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import mcp  # noqa: E402

PASS = 0
FAIL = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✓ {label}")
    else:
        FAIL += 1
        print(f"  ✗ {label}" + (f"  —— {detail}" if detail else ""))


# --------------------------------------------------------------------------- #
# 一个假的 HTTP MCP 服务器：同一套处理逻辑，可选 JSON 或 SSE 回包
# --------------------------------------------------------------------------- #

HTTP_TOOLS = [
    {
        "name": "http_echo",
        "description": "回显",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "secret",
        "description": "用来测 allowedTools 过滤",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def http_handle(method: str, params: dict) -> dict | None:
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion") or mcp.PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-http", "version": "1.0"},
        }
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": HTTP_TOOLS}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "http_echo":
            return {"content": [{"type": "text", "text": "http:" + str(args.get("text"))}]}
        return {"content": [{"type": "text", "text": "no such tool"}], "isError": True}
    raise KeyError(method)


def make_handler(use_sse: bool):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):  # 别刷屏
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length)
            msg = json.loads(raw or b"{}")
            try:
                result = http_handle(msg.get("method") or "", msg.get("params") or {})
            except KeyError:
                self._send_json(
                    {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32601, "message": "Method not found"}}
                )
                return
            if result is None:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            payload = {"jsonrpc": "2.0", "id": msg.get("id"), "result": result}
            if use_sse:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                body = b"event: message\ndata: " + data + b"\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._send_json(payload, session="sess-1" if msg.get("method") == "initialize" else "")

        def _send_json(self, payload: dict, session: str = "") -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if session:
                self.send_header("Mcp-Session-Id", session)
            self.end_headers()
            self.wfile.write(data)

    return Handler


def start_http_server(use_sse: bool) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(use_sse))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/mcp"


# --------------------------------------------------------------------------- #
# 测试
# --------------------------------------------------------------------------- #


async def main() -> int:
    example = ROOT / "mcp" / "example_server.py"
    os.environ["TEST_MCP_TOKEN"] = "abc123"

    servers = [start_http_server(False), start_http_server(True)]
    json_url = servers[0][1]
    sse_url = servers[1][1]

    config = {
        "mcpServers": {
            "local": {
                "command": sys.executable,
                "args": [str(example)],
                "timeout": 15,
            },
            "http-json": {"url": json_url, "timeout": 15},
            "http-sse": {"url": sse_url, "timeout": 15},
            "http-filtered": {"url": json_url, "allowedTools": ["http_echo"], "timeout": 15},
            "disabled": {"url": json_url, "enabled": False},
            "broken": {"url": "http://127.0.0.1:1/mcp", "timeout": 3},
            "with-env": {
                "url": json_url,
                "headers": {"Authorization": "Bearer ${TEST_MCP_TOKEN}"},
                "timeout": 15,
            },
        }
    }

    print("\n[1] 配置解析")
    parsed, warnings = mcp.parse_servers(config)
    names = {item.name for item in parsed}
    check("读取到 6 个启用的服务器", len(parsed) == 6, str(sorted(names)))
    check("enabled:false 被跳过", "disabled" not in names, str(sorted(names)))
    check("没有警告", not warnings, "；".join(warnings))
    with_env = next(item for item in parsed if item.name == "with-env")
    check("${VAR} 展开", with_env.headers.get("Authorization") == "Bearer abc123",
          str(with_env.headers))

    repo_config, repo_warn = mcp.load_servers(ROOT / "mcp_servers.json")
    check("仓库里的 mcp_servers.json 能正常解析",
          isinstance(repo_config, list) and not any("不是合法" in w for w in repo_warn),
          f"解析出 {len(repo_config)} 个：" + "；".join(repo_warn))
    missing, missing_warn = mcp.load_servers(ROOT / "nope.json")
    check("配置不存在时不炸，只给一句提示",
          missing == [] and "没有配置文件" in (missing_warn[0] if missing_warn else ""))

    print("\n[2] 连接（stdio + HTTP/JSON + HTTP/SSE + 坏地址）")
    manager = mcp.Manager()
    await manager.attach(parsed)
    status = {item["name"]: item for item in await manager.status()}
    check("stdio 连上", status["local"]["connected"] is True, status["local"].get("error", ""))
    check("stdio 工具齐全",
          sorted(status["local"]["tools"]) == ["add", "echo", "server_time"],
          str(status["local"]["tools"]))
    check("HTTP(JSON) 连上", status["http-json"]["connected"] is True,
          status["http-json"].get("error", ""))
    check("HTTP(SSE) 连上", status["http-sse"]["connected"] is True,
          status["http-sse"].get("error", ""))
    check("allowedTools 生效",
          status["http-filtered"]["tools"] == ["http_echo"], str(status["http-filtered"]["tools"]))
    check("坏地址只失败它自己", status["broken"]["connected"] is False,
          status["broken"].get("error", ""))
    check("坏地址没拖累别人", status["local"]["connected"] is True)

    print("\n[3] 调用工具")
    result = await manager.call("local", "add", {"a": 2, "b": 3})
    check("stdio add(2,3)=5", mcp.render_tool_result(result) == "5", mcp.render_tool_result(result))
    result = await manager.call("local", "echo", {"text": "零信任架构 ZTNA"})
    check("中文回显没乱码", mcp.render_tool_result(result) == "零信任架构 ZTNA",
          mcp.render_tool_result(result))
    result = await manager.call("http-json", "http_echo", {"text": "hi"})
    check("HTTP/JSON 调用", mcp.render_tool_result(result) == "http:hi",
          mcp.render_tool_result(result))
    result = await manager.call("http-sse", "http_echo", {"text": "sse"})
    check("HTTP/SSE 调用", mcp.render_tool_result(result) == "http:sse",
          mcp.render_tool_result(result))
    result = await manager.call("local", "server_time", {})
    check("无参数工具", ":" in mcp.render_tool_result(result), mcp.render_tool_result(result))

    print("\n[4] 错误处理")
    # 规范里"工具不存在"可以是 JSON-RPC 错误，也可以是 isError 的结果。
    # 我们两种都认：前者抛 MCPError，后者原样带 isError 回来。
    try:
        result = await manager.call("local", "no_such_tool", {})
        check("工具不存在时带 isError", result.get("isError") is True,
              json.dumps(result, ensure_ascii=False)[:150])
    except mcp.MCPError as exc:
        check("工具不存在时抛错", "no_such_tool" in str(exc), str(exc))
    try:
        await manager.call("nope", "x", {})
        check("服务器不存在时报错", False, "居然没报错")
    except mcp.MCPError as exc:
        check("服务器不存在时报错", "没有名为 nope" in str(exc), str(exc))
    try:
        await manager.call("broken", "x", {})
        check("连不上的服务器报错", False, "居然没报错")
    except mcp.MCPError as exc:
        check("连不上的服务器报错", "未连接" in str(exc) or "失败" in str(exc), str(exc))

    print("\n[5] 重载")
    await manager.attach(parsed)
    status2 = {item["name"]: item for item in await manager.status()}
    check("重载后仍然连着", status2["local"]["connected"] is True)
    check("重载没有累积旧进程", len(status2) == len(status), f"{len(status2)} vs {len(status)}")

    await manager.close()
    for server, _ in servers:
        server.shutdown()

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
