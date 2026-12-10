"""MCP 客户端（Model Context Protocol）。

自己实现，不引官方 SDK，理由：
  - 真正要用到的只有 initialize / tools/list / tools/call 三个方法，
    协议本身是行分隔的 JSON-RPC 2.0，两百行能讲清楚；
  - 官方 SDK 会再拉 anyio / sse-starlette / pydantic-settings 一串依赖，
    而这个镜像的依赖越少越稳——墙内装依赖本来就是主要风险点；
  - 超时、进程回收、stderr 留痕、输出截断、并发去重这些都得自己说了算。

两种传输：
  - stdio：拉起子进程，按行收发 JSON。适合容器里能跑的东西（python / uvx）。
  - streamable HTTP：POST 一个 JSON-RPC，响应可能是 application/json，
    也可能是 text/event-stream（SSE）。适合跑在 Mac 宿主机或远端服务上的 MCP。

配置格式兼容 Claude Desktop / Cursor 的 {"mcpServers": {...}}，另外多认几个字段：
  enabled      是否启用（默认 true）
  timeout      单次调用超时秒数（默认 30）
  allowedTools 只暴露这几个工具（留空 = 全部）
  note         给人看的备注
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("mcp")

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "personal-agent", "version": "0.1.0"}

# 单行 JSON 可能很长（工具列表、工具返回的长文本），默认 64KiB 会直接报
# "Separator is found, but chunk is longer than limit"
_STREAM_LIMIT = 16 * 1024 * 1024

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class MCPError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #


@dataclass
class ServerConfig:
    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    timeout: float = 30.0
    allowed_tools: tuple[str, ...] = ()
    note: str = ""

    @property
    def transport(self) -> str:
        return "http" if self.url else "stdio"


def _expand(value: Any, warnings: list[str], where: str) -> Any:
    """把 ${VAR} 换成环境变量。配置里放密钥时别写明文，写 ${MY_TOKEN}。"""
    if isinstance(value, str):
        def sub(match: re.Match[str]) -> str:
            key = match.group(1)
            if key in os.environ:
                return os.environ[key]
            warnings.append(f"{where}: 环境变量 {key} 没设置，按空串处理")
            return ""

        return _ENV_RE.sub(sub, value)
    if isinstance(value, list):
        return [_expand(v, warnings, where) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v, warnings, f"{where}.{k}") for k, v in value.items()}
    return value


def parse_servers(raw: Any, source: str = "配置") -> tuple[list[ServerConfig], list[str]]:
    """把 {"mcpServers": {...}} 解析成服务器列表。解析和读文件分开，方便测试。"""
    warnings: list[str] = []
    block = raw.get("mcpServers") if isinstance(raw, dict) else None
    if block is None and isinstance(raw, dict):
        block = raw  # 也接受裸字典 {名字: {...}}
    if not isinstance(block, dict):
        return [], [f"{source} 里没有 mcpServers 对象"]

    servers: list[ServerConfig] = []
    for name, item in block.items():
        if not isinstance(item, dict):
            warnings.append(f"{name}: 配置必须是对象，已跳过")
            continue
        if item.get("enabled") is False:
            continue
        item = _expand(item, warnings, name)

        command = str(item.get("command") or "").strip()
        url = str(item.get("url") or item.get("httpUrl") or "").strip()
        if not command and not url:
            warnings.append(f"{name}: 既没有 command 也没有 url，已跳过")
            continue
        if command and url:
            warnings.append(f"{name}: command 和 url 同时给了，按 url（HTTP）处理")

        args = item.get("args") or []
        if not isinstance(args, list):
            warnings.append(f"{name}: args 必须是数组，已按空数组处理")
            args = []
        try:
            timeout = float(item.get("timeout") or 30)
        except (TypeError, ValueError):
            timeout = 30.0
        allowed = item.get("allowedTools") or item.get("allowed_tools") or []

        servers.append(
            ServerConfig(
                name=str(name),
                command=command,
                args=[str(a) for a in args],
                env={str(k): str(v) for k, v in (item.get("env") or {}).items()},
                cwd=str(item.get("cwd") or ""),
                url=url,
                headers={str(k): str(v) for k, v in (item.get("headers") or {}).items()},
                timeout=max(1.0, min(timeout, 600.0)),
                allowed_tools=tuple(str(x) for x in allowed) if isinstance(allowed, list) else (),
                note=str(item.get("note") or ""),
            )
        )
    return servers, warnings


def load_servers(path: Path) -> tuple[list[ServerConfig], list[str]]:
    """读配置文件。文件不存在不算错误（等于没配服务器）。"""
    if not path.exists():
        return [], [f"没有配置文件 {path}（MCP 服务器为空）"]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [], [f"{path} 不是合法 JSON：{exc}"]
    return parse_servers(raw, str(path))


# --------------------------------------------------------------------------- #
# 传输层
# --------------------------------------------------------------------------- #


class _StdioChannel:
    """子进程 + 行分隔 JSON-RPC。读循环把响应派发给对应的 future。"""

    kind = "stdio"

    def __init__(self, cfg: ServerConfig):
        self.cfg = cfg
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        self._stderr: asyncio.Task | None = None
        self._tail: list[str] = ["(还没有输出)"]
        self._closed = False

    async def start(self) -> None:
        env = dict(os.environ)
        env.update(self.cfg.env)
        try:
            self.proc = await asyncio.create_subprocess_exec(
                self.cfg.command,
                *self.cfg.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=self.cfg.cwd or None,
                limit=_STREAM_LIMIT,
            )
        except FileNotFoundError as exc:
            raise MCPError(f"找不到可执行文件 {self.cfg.command}") from exc
        except OSError as exc:
            raise MCPError(f"启动 {self.cfg.command} 失败：{exc}") from exc
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr = asyncio.create_task(self._stderr_loop())

    async def _stderr_loop(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self._tail.append(text)
                del self._tail[:-20]
                log.debug("[%s] %s", self.cfg.name, text)

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    # 有些服务器会把日志打到 stdout，不致命，留着排查
                    log.debug("[%s] 非 JSON 输出：%s", self.cfg.name, line[:200])
                    continue
                await self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] 读循环异常：%s", self.cfg.name, exc)
        finally:
            self._fail_all()

    async def _dispatch(self, msg: Any) -> None:
        if not isinstance(msg, dict):
            return
        # 服务器发起的请求（采样、roots 等）：我们都不支持，必须回错误，
        # 否则对方会一直等，表现为"调用卡死"
        if "method" in msg and "id" in msg:
            await self._write(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32601, "message": "客户端不支持服务端发起的方法"},
                }
            )
            return
        if "id" in msg:
            future = self._pending.pop(msg["id"], None)
            if future is None or future.done():
                return
            if "error" in msg:
                err = msg["error"] or {}
                future.set_exception(
                    MCPError(f"{err.get('message') or '未知错误'}"
                             f"（code {err.get('code')}）")
                )
            else:
                future.set_result(msg.get("result") or {})
            return
        # 通知：tools/list_changed 之类，记一笔就行，用到时再拉
        method = msg.get("method")
        if method:
            log.debug("[%s] 通知 %s", self.cfg.name, method)

    async def _write(self, payload: dict) -> None:
        if not self.proc or not self.proc.stdin:
            raise MCPError("MCP 进程未启动")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.proc.stdin.write(data)
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, RuntimeError) as exc:
            raise MCPError(f"写入 MCP 进程失败（可能已退出）：{exc}") from exc

    def _fail_all(self) -> None:
        tail = " | ".join(self._tail[-3:])
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(MCPError(f"MCP 进程中断：{tail}"))
        self._pending.clear()

    async def request(self, method: str, params: dict | None = None,
                      timeout: float | None = None) -> dict:
        if self._closed:
            raise MCPError("连接已关闭")
        self._next_id += 1
        rid = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            await self._write(payload)
            return await asyncio.wait_for(future, timeout or self.cfg.timeout)
        except asyncio.TimeoutError:
            raise MCPError(f"{method} 超时（{timeout or self.cfg.timeout:g}s）") from None
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: dict | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._write(payload)

    async def close(self) -> None:
        self._closed = True
        for task in (self._reader, self._stderr):
            if task:
                task.cancel()
        if self.proc is None:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            await asyncio.wait_for(self.proc.wait(), 3)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), 2)
            except (asyncio.TimeoutError, ProcessLookupError):
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass

    @property
    def alive(self) -> bool:
        return bool(self.proc and self.proc.returncode is None and not self._closed)


class _HttpChannel:
    """streamable HTTP：一次 POST 一个 JSON-RPC，响应可能是 JSON 也可能是 SSE。"""

    kind = "http"

    def __init__(self, cfg: ServerConfig):
        self.cfg = cfg
        self.client: httpx.AsyncClient | None = None
        self.session_id = ""
        self._next_id = 0
        self._closed = False

    async def start(self) -> None:
        # trust_env=False：MCP 服务器基本都在本机/内网，系统里配了代理（比如 Clash 挂掉
        # 之后残留的 HTTP_PROXY）会把请求带进黑洞，表现成"服务器连不上"。
        self.client = httpx.AsyncClient(
            timeout=self.cfg.timeout, follow_redirects=True, trust_env=False
        )

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        headers.update(self.cfg.headers)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    async def _post(self, payload: dict, timeout: float | None = None) -> dict | None:
        assert self.client is not None
        wanted = payload.get("id")
        try:
            async with self.client.stream(
                "POST",
                self.cfg.url,
                json=payload,
                headers=self._headers(),
                timeout=timeout or self.cfg.timeout,
            ) as resp:
                sid = resp.headers.get("mcp-session-id")
                if sid:
                    self.session_id = sid
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    raise MCPError(f"HTTP {resp.status_code}：{body[:300]}")
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" not in ctype:
                    raw = await resp.aread()
                    if not raw:
                        return None
                    try:
                        return json.loads(raw)
                    except ValueError as exc:
                        raise MCPError(f"返回的不是 JSON：{raw[:200]!r}") from exc
                return await self._read_sse(resp, wanted)
        except httpx.HTTPError as exc:
            raise MCPError(f"请求 {self.cfg.url} 失败：{exc}") from exc

    async def _read_sse(self, resp: httpx.Response, wanted: Any) -> dict | None:
        data_lines: list[str] = []
        async for line in resp.aiter_lines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
                continue
            if line.strip():
                continue  # event: / id: / 注释行
            if not data_lines:
                continue
            chunk = "\n".join(data_lines)
            data_lines = []
            try:
                msg = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == wanted:
                return msg
        # 流结束了还没拿到（少数服务器会把响应发完就关连接）
        if data_lines:
            try:
                msg = json.loads("\n".join(data_lines))
                if isinstance(msg, dict) and msg.get("id") == wanted:
                    return msg
            except ValueError:
                pass
        raise MCPError("SSE 流结束了，但没收到对应的响应")

    async def request(self, method: str, params: dict | None = None,
                      timeout: float | None = None) -> dict:
        if self._closed:
            raise MCPError("连接已关闭")
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            msg = await asyncio.wait_for(
                self._post(payload, timeout), timeout or self.cfg.timeout
            )
        except asyncio.TimeoutError:
            raise MCPError(f"{method} 超时（{timeout or self.cfg.timeout:g}s）") from None
        if msg is None:
            raise MCPError(f"{method} 没有返回内容")
        if "error" in msg:
            err = msg["error"] or {}
            raise MCPError(f"{err.get('message') or '未知错误'}（code {err.get('code')}）")
        return msg.get("result") or {}

    async def notify(self, method: str, params: dict | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._post(payload)

    async def close(self) -> None:
        self._closed = True
        if self.client is None:
            return
        try:
            if self.session_id:
                await self.client.delete(
                    self.cfg.url, headers=self._headers(), timeout=3
                )
        except httpx.HTTPError:
            pass
        await self.client.aclose()

    @property
    def alive(self) -> bool:
        return self.client is not None and not self._closed


# --------------------------------------------------------------------------- #
# 服务器会话
# --------------------------------------------------------------------------- #


class MCPServer:
    def __init__(self, cfg: ServerConfig):
        self.cfg = cfg
        self.channel: _StdioChannel | _HttpChannel | None = None
        self.tools: list[dict] = []
        self.protocol = ""
        self.server_info: dict = {}
        self.capabilities: dict = {}
        self.error = ""
        self.connected = False

    async def connect(self) -> None:
        channel = _HttpChannel(self.cfg) if self.cfg.transport == "http" else _StdioChannel(self.cfg)
        await channel.start()
        self.channel = channel
        result = await channel.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
            timeout=max(self.cfg.timeout, 30),
        )
        self.protocol = str(result.get("protocolVersion") or "")
        self.server_info = result.get("serverInfo") or {}
        self.capabilities = result.get("capabilities") or {}
        await channel.notify("notifications/initialized")
        await self.refresh_tools()
        self.connected = True
        log.info(
            "MCP %s（%s）已连接：%s，%d 个工具",
            self.cfg.name,
            self.cfg.transport,
            self.server_info.get("name") or "未命名",
            len(self.tools),
        )

    async def refresh_tools(self) -> None:
        if self.channel is None:
            raise MCPError("未连接")
        collected: list[dict] = []
        cursor = None
        for _ in range(20):  # 分页上限，防止服务器无限给 cursor
            params = {"cursor": cursor} if cursor else {}
            try:
                result = await self.channel.request(
                    "tools/list", params, timeout=self.cfg.timeout
                )
            except MCPError as exc:
                # 只提供 resources / prompts 的服务器会对 tools/list 报 -32601，
                # 这种服务器是合法的，记下来当"没有工具"即可
                if "32601" in str(exc) or "Method not found" in str(exc):
                    break
                raise
            items = result.get("tools") or []
            for item in items:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                name = str(item["name"])
                if self.cfg.allowed_tools and name not in self.cfg.allowed_tools:
                    continue
                collected.append(
                    {
                        "name": name,
                        "description": str(item.get("description") or ""),
                        "inputSchema": item.get("inputSchema")
                        or {"type": "object", "properties": {}},
                    }
                )
            cursor = result.get("nextCursor")
            if not cursor:
                break
        self.tools = collected

    async def call(self, tool: str, arguments: dict, timeout: float | None = None) -> dict:
        if self.channel is None:
            raise MCPError("未连接")
        return await self.channel.request(
            "tools/call",
            {"name": tool, "arguments": arguments or {}},
            timeout=timeout or self.cfg.timeout,
        )

    async def close(self) -> None:
        self.connected = False
        if self.channel is not None:
            try:
                await self.channel.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("关闭 MCP %s 出错：%s", self.cfg.name, exc)
            self.channel = None

    def status(self) -> dict:
        return {
            "name": self.cfg.name,
            "transport": self.cfg.transport,
            "target": self.cfg.url if self.cfg.transport == "http"
            else " ".join([self.cfg.command, *self.cfg.args]).strip(),
            "connected": self.connected,
            "alive": bool(self.channel and self.channel.alive),
            "protocol": self.protocol,
            "server": (self.server_info or {}).get("name", ""),
            "version": (self.server_info or {}).get("version", ""),
            "tools": [t["name"] for t in self.tools],
            "error": self.error,
            "note": self.cfg.note,
        }


# --------------------------------------------------------------------------- #
# 管理器
# --------------------------------------------------------------------------- #


class Manager:
    def __init__(self) -> None:
        self.servers: dict[str, MCPServer] = {}
        self.warnings: list[str] = []
        self.config_path: Path | None = None
        self._lock = asyncio.Lock()

    async def load(self, path: Path) -> None:
        self.config_path = path
        configs, warnings = load_servers(path)
        await self.attach(configs, warnings, path)

    async def attach(
        self, configs: list[ServerConfig], warnings: list[str] | None = None,
        path: Path | None = None,
    ) -> None:
        """按给定的服务器列表重建连接。配置文件没变但进程需要重连时也走这里。"""
        async with self._lock:
            await self._close_all()
            if path is not None:
                self.config_path = path
            self.warnings = warnings or []
            for item in self.warnings:
                log.warning("MCP 配置：%s", item)
            if not configs:
                for item in self.warnings:
                    log.info("MCP：%s", item)
                return

            self.servers = {}
            results = await asyncio.gather(
                *(self._connect_one(cfg) for cfg in configs), return_exceptions=True
            )
            for cfg, result in zip(configs, results):
                if isinstance(result, BaseException):
                    server = MCPServer(cfg)
                    server.error = f"{type(result).__name__}: {result}"
                    log.warning("MCP %s 连接失败：%s", cfg.name, server.error)
                    self.servers[cfg.name] = server

    async def _connect_one(self, cfg: ServerConfig) -> None:
        server = MCPServer(cfg)
        try:
            await server.connect()
        except BaseException:
            # 半途失败也要把子进程收掉，否则每重载一次泄漏一个进程
            await server.close()
            raise
        self.servers[cfg.name] = server

    async def _close_all(self) -> None:
        for server in list(self.servers.values()):
            await server.close()
        self.servers = {}

    async def close(self) -> None:
        async with self._lock:
            await self._close_all()

    def tools(self) -> list[tuple[str, dict]]:
        """返回 [(服务器名, 工具定义)]，只含已连接的服务器。"""
        out: list[tuple[str, dict]] = []
        for server in self.servers.values():
            if not server.connected:
                continue
            for item in server.tools:
                out.append((server.cfg.name, item))
        return out

    async def call(self, server_name: str, tool: str, arguments: dict,
                   timeout: float | None = None) -> dict:
        server = self.servers.get(server_name)
        if server is None:
            raise MCPError(f"没有名为 {server_name} 的 MCP 服务器")
        if not server.connected or server.channel is None:
            raise MCPError(f"MCP 服务器 {server_name} 未连接：{server.error or '已断开'}")
        try:
            return await server.call(tool, arguments, timeout=timeout)
        except MCPError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MCPError(f"调用 {server_name}/{tool} 失败：{exc}") from exc

    async def status(self) -> list[dict]:
        return [server.status() for server in self.servers.values()]

    @property
    def ready(self) -> bool:
        return any(server.connected for server in self.servers.values())


manager = Manager()


def render_tool_result(result: dict) -> str:
    """把 MCP 的 tools/call 结果压成一段纯文本喂给模型。

    MCP 允许返回多段内容（text / image / resource），模型只认文字，
    图片和资源给一句占位说明，别让它以为拿到了内容。
    """
    blocks = result.get("content")
    if isinstance(blocks, str):
        return blocks
    parts: list[str] = []
    for block in blocks or []:
        if not isinstance(block, dict):
            parts.append(str(block))
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text") or ""))
        elif kind == "image":
            parts.append(f"[图片 {block.get('mimeType') or ''}，无法显示]")
        elif kind == "resource":
            res = block.get("resource") or {}
            text = res.get("text")
            if text:
                parts.append(str(text))
            else:
                parts.append(f"[资源 {res.get('uri') or ''}]")
        elif kind == "audio":
            parts.append("[音频]")
        else:
            parts.append(json.dumps(block, ensure_ascii=False)[:500])
    text = "\n".join(p for p in parts if p is not None).strip()
    if result.get("isError"):
        text = "工具报错：" + (text or "没有错误信息")
    return text
