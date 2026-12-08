"""三档路由：fast（本地）/ deep（外部强模型）/ do（DSH 执行）。

先用规则判，判不出来才走默认。规则是白盒的，改了能立刻验证。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_EXEC = re.compile(
    "|".join(
        [
            r"帮我(改|写|生成|整理|转换|做一个|做一份)",
            r"(跑一下|执行|部署|提交|回滚|重跑)",
            r"(代码|脚本|仓库|git|docker|依赖)",
            r"(批量|把所有|逐个|全部改)",
        ]
    )
)
_DEEP = re.compile("|".join([r"(分析|论证|比较|评估|权衡|推演|利弊|为什么|根因|设计|审视)"]))

_COMMANDS = ("/do", "/deep", "/fast")


@dataclass(frozen=True)
class Decision:
    route: str
    reason: str


def decide(text: str, *, dsh_enabled: bool) -> Decision:
    raw = text.strip()
    for command in _COMMANDS:
        if raw.startswith(command + " "):
            route = command.lstrip("/")
            return Decision(route, f"用户显式 {command}")
    if dsh_enabled and len(raw) < 400 and _EXEC.search(raw):
        return Decision("do", "命中执行意图")
    if len(raw) > 300 or _DEEP.search(raw):
        return Decision("deep", "长文本或高难意图")
    return Decision("fast", "默认快答")


def strip_command(text: str) -> str:
    raw = text.strip()
    for command in _COMMANDS:
        if raw.startswith(command + " "):
            return raw[len(command) + 1 :].strip()
    return raw
