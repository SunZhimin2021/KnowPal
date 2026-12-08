"""检索与上下文拼装。

v1 用的是「向量召回 + 候选集内词法重排」：
  - 向量召回负责语义，取前 RETRIEVE_K 条
  - 词法重叠负责专有名词、编号（s869、HAMMER 这类纯向量容易漏的）
  - 两者加权融合，不是严格的 RRF，但个人语料规模下够用
等真的出现「对的没排上」的案例，再上 cross-encoder reranker。
"""
from __future__ import annotations

import re

from . import llm
from .config import settings
from .db import pool

_CJK = re.compile(r"[\u4e00-\u9fff]")
_LATIN = re.compile(r"[a-z0-9]+")


def vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


def _tokens(text: str) -> set[str]:
    lowered = text.lower()
    if _CJK.search(lowered):
        try:
            import jieba

            words = [w.strip() for w in jieba.lcut(lowered) if w.strip()]
            return {w for w in words if len(w) > 1 or w.isalnum()}
        except Exception:
            pass
    latin = set(_LATIN.findall(lowered))
    bigrams = {lowered[i : i + 2] for i in range(len(lowered) - 1)}
    return latin | bigrams


def lexical_overlap(query: str, text: str) -> float:
    query_tokens = _tokens(query)
    if not query_tokens:
        return 0.0
    return len(query_tokens & _tokens(text)) / len(query_tokens)


async def search(query: str, k: int | None = None, doc_id: str | None = None) -> list[dict]:
    """doc_id 不为空时只在这份文档里检索（资料库里"和这份文档对话"用）。"""
    k = k or settings.retrieve_k
    query_vec = llm.embed([query])[0]
    literal = vector_literal(query_vec)
    async with pool().acquire() as conn:
        if doc_id:
            rows = await conn.fetch(
                """
                select id, doc_id, page, heading, content,
                       1 - (embedding <=> $1::text::vector) as vec_score
                from chunks
                where doc_id = $3
                order by embedding <=> $1::text::vector
                limit $2
                """,
                literal,
                k,
                doc_id,
            )
        else:
            rows = await conn.fetch(
                """
                select id, doc_id, page, heading, content,
                       1 - (embedding <=> $1::text::vector) as vec_score
                from chunks
                order by embedding <=> $1::text::vector
                limit $2
                """,
                literal,
                k,
            )
    hits: list[dict] = []
    for row in rows:
        item = dict(row)
        lex = lexical_overlap(query, item["content"])
        item["lex_score"] = lex
        # 词法权重给到 0.45：纯向量打分对"你是谁"这种泛问题也会给 0.5+，
        # 只有词法重叠能把"真的在讲这个话题"和"碰巧语义相近"区分开。
        item["score"] = 0.55 * float(item["vec_score"]) + 0.45 * lex
        hits.append(item)
    hits.sort(key=lambda h: h["score"], reverse=True)
    return hits


def build_context(hits: list[dict], limit: int = 4, min_score: float | None = None) -> tuple[str, list[dict]]:
    """按字符预算截断，返回 (上下文文本, 引用列表)。

    低于 MIN_CONTEXT_SCORE 的命中直接丢掉——宁可说"资料里没有"，
    也不要拿 6 条不相关的段落去诱导模型硬扯关系。
    """
    budget = settings.context_char_budget
    threshold = settings.min_context_score if min_score is None else min_score
    used = 0
    blocks: list[str] = []
    citations: list[dict] = []
    for hit in hits:
        if len(citations) >= limit:
            break
        if float(hit["score"]) < threshold:
            continue
        head = (hit.get("heading") or "").strip()
        body = hit["content"].strip()
        number = len(citations) + 1
        page_attr = f' page="{hit["page"]}"' if hit.get("page") else ""
        title_attr = f' heading="{head}"' if head else ""
        block = f'<doc id="{number}"{page_attr}{title_attr}>\n{body}\n</doc>'
        if used + len(block) > budget:
            break
        blocks.append(block)
        citations.append(
            {
                "n": len(citations) + 1,
                "doc_id": hit["doc_id"],
                "page": hit.get("page"),
                "heading": head or None,
                "score": round(float(hit["score"]), 3),
            }
        )
        used += len(block)
    if not blocks:
        return "", []
    return "<documents>\n" + "\n\n".join(blocks) + "\n</documents>", citations
