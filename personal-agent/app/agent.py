"""一轮带工具的问答。

循环很简单：模型 → 要工具就真去执行 → 把结果按工具消息回填 → 再问一次，
直到模型给出正文，或者步数用完强制它收敛。

几条经验写在这里，别的地方别再实现一遍：
  - 工具报错不抛异常，把错误文本回填给模型，让它自己决定换参数还是跟用户解释；
  - 步数用完之前不再给 tools，逼它输出结论（不然小模型会一直要工具）；
  - 强模型（STRONG_*）不一定支持 tools，第一次报错就整轮降级为无工具。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

from . import llm, tools
from .config import settings

log = logging.getLogger("agent")


@dataclass
class AgentResult:
    answer: str
    tool_calls: list[dict] = field(default_factory=list)
    steps: int = 1
    degraded: bool = False
    error: str = ""


def _assistant_message(msg: dict) -> dict:
    """把模型返回的 tool_calls 规整成可以直接回填的 assistant 消息。

    Ollama 的 /v1 给的是 arguments 字符串，别的端点可能直接给对象；
    回填时统一成字符串——OpenAI 协议里它就是字符串。
    """
    calls = []
    for index, call in enumerate(msg.get("tool_calls") or []):
        fn = call.get("function") or {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args or {}, ensure_ascii=False)
        calls.append(
            {
                "id": call.get("id") or f"call_{index}",
                "type": "function",
                "function": {"name": fn.get("name") or "", "arguments": args},
            }
        )
    return {"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls}


def _parse_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def _one_call(call: dict, events: list[dict]) -> dict:
    fn = call.get("function") or {}
    name = str(fn.get("name") or "")
    args = _parse_args(fn.get("arguments"))
    result = await tools.run(name, args)
    events.append(result.event(args))
    return {"role": "tool", "tool_call_id": call.get("id") or "", "content": result.text}


async def run(
    messages: list[dict],
    *,
    strong: bool = False,
    with_tools: bool = True,
    max_steps: int | None = None,
) -> AgentResult:
    schemas = tools.openai_schemas() if with_tools else []
    if not schemas:
        content = await asyncio.to_thread(llm.chat, messages, strong=strong)
        return AgentResult(answer=content.strip(), steps=1)

    steps = max(1, max_steps or settings.tool_max_steps)
    convo = [dict(item) for item in messages]
    events: list[dict] = []
    started = time.perf_counter()
    degraded = False

    for step in range(1, steps + 1):
        try:
            msg = await asyncio.to_thread(
                llm.chat_message, convo, strong=strong, tools=schemas
            )
        except llm.LLMError as exc:
            # 端点不认 tools 字段（换了模型/中转常见）：整轮退化成普通问答
            if step == 1:
                log.warning("带工具调用失败，降级为无工具：%s", exc)
                content = await asyncio.to_thread(llm.chat, convo, strong=strong)
                return AgentResult(
                    answer=content.strip(), steps=1, degraded=True, error=str(exc)
                )
            raise

        calls = msg.get("tool_calls") or []
        content = (msg.get("content") or "").strip()
        if not calls:
            log.info(
                "问答完成：%d 步，%d 次工具调用，%dms",
                step,
                len(events),
                round((time.perf_counter() - started) * 1000),
            )
            return AgentResult(answer=content, tool_calls=events, steps=step, degraded=degraded)

        convo.append(_assistant_message(msg))
        for call in calls:
            convo.append(await _one_call(call, events))
        # 没给正文只要工具（qwen 有时 content 和 tool_calls 同时有内容），继续循环

    # 步数用完：不带工具再问一次，逼它把已有结果讲完
    log.info("工具步数用完（%d 步），强制收敛", steps)
    convo.append(
        {
            "role": "user",
            "content": "（工具调用次数已用完。请只根据上面工具返回的结果直接回答，不要再调用工具。）",
        }
    )
    try:
        msg = await asyncio.to_thread(llm.chat_message, convo, strong=strong, tools=None)
        content = (msg.get("content") or "").strip()
    except llm.LLMError as exc:
        return AgentResult(
            answer="", tool_calls=events, steps=steps, degraded=True, error=str(exc)
        )
    return AgentResult(
        answer=content, tool_calls=events, steps=steps, degraded=True,
    )
