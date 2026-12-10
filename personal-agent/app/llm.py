"""OpenAI 兼容协议调用。默认打 Jetson 上的 Ollama（/v1），也可换成 LiteLLM 或任何兼容端点。"""
from __future__ import annotations

import httpx

from .config import settings


class LLMError(RuntimeError):
    pass


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _post(url: str, payload: dict, api_key: str, timeout: float) -> dict:
    try:
        resp = httpx.post(url, json=payload, headers=_headers(api_key), timeout=timeout)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise LLMError(f"请求 {url} 失败: {exc}") from exc
    try:
        return resp.json()
    except ValueError as exc:
        raise LLMError(f"{url} 返回的不是 JSON: {resp.text[:200]}") from exc


def embed(texts: list[str]) -> list[list[float]]:
    """批量取向量。一次传多条，别一条一条调。"""
    if not texts:
        return []
    out: list[list[float]] = []
    batch = max(1, settings.embed_batch)
    for start in range(0, len(texts), batch):
        part = texts[start : start + batch]
        data = _post(
            f"{settings.local_base_url}/embeddings",
            {"model": settings.local_embed_model, "input": part},
            settings.local_api_key,
            timeout=180.0,
        )
        items = data.get("data") or []
        if len(items) != len(part):
            raise LLMError(
                f"embedding 返回条数不符：期望 {len(part)}，实际 {len(items)}。"
                "确认模型支持批量输入。"
            )
        items = sorted(items, key=lambda item: item.get("index", 0))
        dims = {len(item["embedding"]) for item in items}
        if dims and dims != {settings.embed_dim}:
            raise LLMError(
                f"embedding 维度不符：期望 {settings.embed_dim}，实际 {sorted(dims)}。"
                "改 EMBED_DIM 后必须重建 chunks 表，否则索引与查询不在同一空间。"
            )
        out.extend(item["embedding"] for item in items)
    return out


def chat_message(
    messages: list[dict],
    *,
    strong: bool = False,
    tools: list[dict] | None = None,
    tool_choice: str = "",
    max_tokens: int = 1200,
    temperature: float = 0.3,
    timeout: float = 300.0,
) -> dict:
    """返回整条 assistant 消息（含 tool_calls），而不是只要正文。

    tools 为空时不带这个字段：有些端点（尤其是中转）看到空数组会报 400。
    """
    if strong:
        base = settings.strong_base_url
        model = settings.strong_chat_model
        key = settings.strong_api_key
        if not (base and model):
            raise LLMError("未配置外部强模型（STRONG_BASE_URL / STRONG_CHAT_MODEL）")
    else:
        base = settings.local_base_url
        model = settings.local_chat_model
        key = settings.local_api_key

    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
    # qwen3 这类模型默认会先生成几百个思考 token 再给正文，而思考内容不返回给调用方。
    # 实测同一问题：不关思考 13.6s / 关掉 2.3s。Ollama 的 /v1 端点用 reasoning_effort="none" 关；
    # 换成不支持该参数的端点时把 LOCAL_REASONING_EFFORT 留空即可。
    if not strong and settings.local_reasoning_effort:
        payload["reasoning_effort"] = settings.local_reasoning_effort

    data = _post(
        f"{base}/chat/completions",
        payload,
        key,
        timeout,
    )
    choices = data.get("choices") or []
    if not choices:
        raise LLMError(f"模型没有返回 choices：{str(data)[:300]}")
    choice = choices[0] or {}
    message = choice.get("message") or {}
    return {
        "role": "assistant",
        "content": message.get("content") or "",
        "tool_calls": message.get("tool_calls") or [],
        "finish_reason": choice.get("finish_reason") or "",
        "usage": data.get("usage") or {},
    }


def chat(
    messages: list[dict],
    *,
    strong: bool = False,
    max_tokens: int = 1200,
    temperature: float = 0.3,
    timeout: float = 300.0,
) -> str:
    return chat_message(
        messages,
        strong=strong,
        max_tokens=max_tokens,
        temperature=temperature,
        timeout=timeout,
    )["content"].strip()
