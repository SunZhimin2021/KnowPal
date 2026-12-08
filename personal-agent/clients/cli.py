#!/usr/bin/env python3
"""笔记本 / 桌面上的命令行客户端，只用标准库。

    export PA_URL=https://mac-mini.<tailnet>.ts.net
    export PA_TOKEN=<API_TOKEN>
    python3 clients/cli.py ask "上周那个框架叫什么"
    python3 clients/cli.py upload ~/Documents/报告.pdf
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE = os.environ.get("PA_URL", "http://127.0.0.1:8080").rstrip("/")
TOKEN = os.environ.get("PA_TOKEN", "")
TIMEOUT = float(os.environ.get("PA_TIMEOUT", "1800"))


def _request(method: str, path: str, payload: dict | None = None,
             raw: bytes | None = None, content_type: str | None = None) -> dict:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif raw is not None:
        data = raw
        if content_type:
            headers["Content-Type"] = content_type

    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:800]
        sys.exit(f"HTTP {exc.code}: {body}")
    except urllib.error.URLError as exc:
        sys.exit(f"连不上 {BASE}：{exc.reason}")


def cmd_ask(args: argparse.Namespace) -> None:
    text = " ".join(args.text)
    result = _request("POST", "/ask", {"text": text, "session_id": args.session})
    print(result["answer"])
    print(f"\n[{result['route']}] {result['reason']}", file=sys.stderr)
    for cite in result.get("citations") or []:
        label = cite.get("heading") or cite.get("doc_id")
        page = f" p.{cite['page']}" if cite.get("page") else ""
        print(f"  [{cite['n']}] {label}{page}", file=sys.stderr)


def cmd_task(args: argparse.Namespace) -> None:
    result = _request("POST", "/tasks", {"task": " ".join(args.text), "workspace": args.workspace})
    print(result.get("text") or json.dumps(result, ensure_ascii=False, indent=2))


def cmd_upload(args: argparse.Namespace) -> None:
    path = Path(args.path).expanduser()
    if not path.is_file():
        sys.exit(f"文件不存在：{path}")
    boundary = "----pa" + os.urandom(8).hex()
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    body = head + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    result = _request(
        "POST", "/files", raw=body,
        content_type=f"multipart/form-data; boundary={boundary}",
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_status(args: argparse.Namespace) -> None:
    print(json.dumps(_request("GET", f"/jobs/{args.job_id}"), ensure_ascii=False, indent=2))


def cmd_docs(_: argparse.Namespace) -> None:
    data = _request("GET", "/documents")
    docs = data.get("documents") or []
    if not docs:
        print("还没有任何资料")
        return
    for doc in docs:
        print(f"{doc['chunks']:>5} 块  {doc['title']}  ({doc['pages']} 页)")


def cmd_profile(args: argparse.Namespace) -> None:
    data = _request("GET", "/profile")
    print(data.get("raw") or "（空画像）")
    if args.set:
        raw = Path(args.set).expanduser().read_text(encoding="utf-8")
        print(json.dumps(_request("PUT", "/profile", {"raw": raw}), ensure_ascii=False))


def cmd_health(_: argparse.Namespace) -> None:
    print(json.dumps(_request("GET", "/health"), ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(prog="pa", description="个人助理命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    ask = sub.add_parser("ask", help="提问")
    ask.add_argument("text", nargs="+")
    ask.add_argument("--session", default="cli")
    ask.set_defaults(func=cmd_ask)

    task = sub.add_parser("task", help="让 DSH 执行任务")
    task.add_argument("text", nargs="+")
    task.add_argument("--workspace", default="")
    task.set_defaults(func=cmd_task)

    upload = sub.add_parser("upload", help="上传资料并排队入库")
    upload.add_argument("path")
    upload.set_defaults(func=cmd_upload)

    status = sub.add_parser("status", help="查看入库任务")
    status.add_argument("job_id", type=int)
    status.set_defaults(func=cmd_status)

    docs = sub.add_parser("docs", help="列出已入库资料")
    docs.set_defaults(func=cmd_docs)

    profile = sub.add_parser("profile", help="查看/替换画像")
    profile.add_argument("--set", help="用某个 YAML 文件替换画像")
    profile.set_defaults(func=cmd_profile)

    health = sub.add_parser("health", help="健康检查")
    health.set_defaults(func=cmd_health)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
