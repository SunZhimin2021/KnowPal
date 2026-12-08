"""资料库：上传暂存 → 分类 / 分析 → 归档入库。

两段式，目的是"上传不阻塞"：

  1. 上传接口只把文件落到 UPLOAD_TEMP_DIR/<batch_id>/ 下，建一条 ingest_batch 任务就返回；
  2. worker 领到任务后逐份处理：抽样读文本 → 判断三类 + 语言 + 中英文名 → 初步分析
     → 配中译稿 → 搬到 DOCS_DIR/<类目>/ 下 → 分块 embedding 入库。

分类优先用模型判断，模型不可用时退回关键词启发式，保证"模型挂了也能归类"。
纯函数在 app/docmeta.py，这里只管流程和数据库。
"""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

from . import ingest, llm
from .config import settings
from .db import pool
from .docmeta import (  # noqa: F401  main.py 也从这里取 CATEGORY_KEYS / safe_relpath
    ANALYZE_PROMPT,
    CATEGORIES,
    CATEGORY_KEYS,
    clean_title,
    detect_lang,
    fallback_tags,
    guess_category,
    match_score,
    normalize_analysis,
    safe_relpath,
    sample_text,
    sha256_of,
    slugify,
    std_number,
    strip_json,
    title_key,
)


def analyze_document(path: Path) -> dict:
    """同步函数：worker 里用 asyncio.to_thread 调，别阻塞事件循环。"""
    text = sample_text(path)
    stem = path.stem
    lang = detect_lang(text, stem)
    heuristic_category = guess_category(path, text)

    raw: dict = {}
    if text:
        try:
            reply = llm.chat(
                [
                    {"role": "system", "content": ANALYZE_PROMPT},
                    {"role": "user", "content": f"文件名：{path.name}\n\n正文开头：\n{text}"},
                ],
                max_tokens=1000,
                temperature=0.1,
                timeout=180.0,
            )
            raw = normalize_analysis(json.loads(strip_json(reply)))
        except Exception:  # noqa: BLE001 模型挂了就退回启发式
            raw = {}

    category = raw.get("category") or heuristic_category
    lang = raw.get("lang") or lang
    title_zh = raw.get("title_zh") or ""
    title_en = raw.get("title_en") or ""
    # 模型没抄到标题时用文件名兜底，至少列表里不是空的
    if not title_zh and lang in {"zh", "mixed"}:
        title_zh = clean_title(stem)[:200]
    if not title_en and lang in {"en", "mixed"}:
        title_en = clean_title(stem)[:200]

    number = raw.get("doc_number") or std_number(text)
    if category == "standard" and not number:
        number = std_number(path.name)

    return {
        "category": category,
        "lang": lang,
        "title_zh": title_zh,
        "title_en": title_en,
        "summary": raw.get("summary") or "",
        "tags": raw.get("tags") or fallback_tags(category, text),
        "doc_number": number,
        "is_translation": raw.get("is_translation", False),
        "title_key": title_key(title_en, title_zh, stem),
        "source": "llm" if raw else "heuristic",
        "heuristic": heuristic_category,
    }


async def set_progress(job_id: int, data: dict) -> None:
    async with pool().acquire() as conn:
        await conn.execute(
            "update jobs set progress = $2::jsonb where id = $1",
            job_id,
            json.dumps(data, ensure_ascii=False),
        )


def archive_path(seq: int, meta: dict, source: Path) -> Path:
    slug = slugify(meta.get("title_en") or meta.get("title_zh") or source.stem)
    folder = settings.docs_dir / (meta.get("category") or "other")
    return folder / f"{seq:04d}-{slug}{source.suffix.lower()}"


async def insert_doc(doc_id: str, seq: int, path: Path, rel: str, meta: dict, digest: str, size: int) -> None:
    async with pool().acquire() as conn:
        await conn.execute(
            """
            insert into docs (id, seq, path, title, tier, category, title_zh, title_en, lang,
                              summary, tags, sha256, size_bytes, original_name, title_key,
                              status, analysis, pages, updated_at)
            values ($1, $2, $3, $4, 'internal', $5, $6, $7, $8,
                    $9, $10, $11, $12, $13, $14,
                    'processing', $15::jsonb, null, now())
            """,
            doc_id,
            seq,
            str(path),
            meta.get("title_zh") or meta.get("title_en") or Path(rel).stem,
            meta.get("category") or "other",
            meta.get("title_zh") or None,
            meta.get("title_en") or None,
            meta.get("lang"),
            meta.get("summary") or None,
            meta.get("tags") or [],
            digest,
            size,
            Path(rel).name,
            meta.get("title_key") or None,
            json.dumps(
                {
                    "key_points": meta.get("key_points") or [],
                    "doc_number": meta.get("doc_number") or "",
                    "is_translation": bool(meta.get("is_translation")),
                    "source": meta.get("source"),
                    "heuristic": meta.get("heuristic"),
                    "original_relpath": rel,
                },
                ensure_ascii=False,
            ),
        )


# 配对阈值。同一个语言的两份要配上的话，证据必须更强——因为中译稿的
# 正文可能整段是英文（双语排版、前几页是英文原文），lang 会被误判成和原文一致。
_SAME_LANG_THRESHOLD = 0.85
_CROSS_LANG_THRESHOLD = 0.6


def _as_meta(row: dict) -> dict:
    """行记录 → match_score 需要的形状。doc_number 藏在 analysis 里。"""
    item = dict(row)
    analysis = item.get("analysis")
    if isinstance(analysis, str):
        try:
            analysis = json.loads(analysis)
        except ValueError:
            analysis = {}
    item["doc_number"] = (analysis or {}).get("doc_number", "") or ""
    return item


async def _unpaired_candidates(doc_id: str) -> list[dict]:
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """
            select id, seq, lang, title_key, original_name, title_en, title_zh, analysis
              from docs
             where id <> $1
               and coalesce(lang, '') in ('zh', 'en')
               and pair_id is null
             order by seq desc
             limit 400
            """,
            doc_id,
        )
    return [_as_meta(dict(row)) for row in rows]


async def pair_docs(doc_id: str, other_id: str) -> None:
    async with pool().acquire() as conn:
        async with conn.transaction():
            # 先解开双方原有的配对，避免出现三角关系
            await conn.execute(
                "update docs set pair_id = null where id in ($1, $2) or pair_id in ($1, $2)",
                doc_id,
                other_id,
            )
            await conn.execute(
                "update docs set pair_id = $2, updated_at = now() where id = $1", doc_id, other_id
            )
            await conn.execute(
                "update docs set pair_id = $2, updated_at = now() where id = $1", other_id, doc_id
            )


async def link_translation(doc_id: str, meta: dict) -> str | None:
    """在已入库的文档里找同一份的另一版本，双向写 pair_id。"""
    lang = meta.get("lang")
    if lang not in {"zh", "en"}:
        return None
    best_id, best_score = None, -1.0
    for item in await _unpaired_candidates(doc_id):
        score = match_score(meta, item)
        threshold = _SAME_LANG_THRESHOLD if item.get("lang") == lang else _CROSS_LANG_THRESHOLD
        if score >= threshold and score > best_score:
            best_id, best_score = item["id"], score
    if best_id:
        await pair_docs(doc_id, best_id)
        return best_id
    return None


async def unpair(doc_id: str) -> str | None:
    """解除配对，两边都清空。"""
    async with pool().acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchval("select pair_id from docs where id = $1", doc_id)
            await conn.execute(
                "update docs set pair_id = null, updated_at = now() where id = $1", doc_id
            )
            if old:
                await conn.execute(
                    "update docs set pair_id = null, updated_at = now() where id = $1", old
                )
    return old


async def rebuild_pairs() -> dict:
    """按当前规则把未配对的文档重跑一遍。改过匹配逻辑后用它补齐历史数据。"""
    async with pool().acquire() as conn:
        rows = await conn.fetch(
            """
            select id, seq, lang, title_key, original_name, title_en, title_zh, analysis
              from docs
             where pair_id is null
               and status = 'ready'
               and coalesce(lang, '') in ('zh', 'en')
             order by seq
            """
        )
    pairs = []
    paired_ids: set[str] = set()
    for row in rows:
        item = _as_meta(dict(row))
        # 前面刚配上的不能再作为"落单"的一份参与匹配，否则会把刚配好的抢走
        if item["id"] in paired_ids:
            continue
        mate = await link_translation(item["id"], item)
        if mate:
            paired_ids.add(item["id"])
            paired_ids.add(mate)
            pairs.append({"doc_id": item["id"], "seq": item["seq"], "pair_id": mate})
    return {"checked": len(rows), "pairs": pairs}


async def process_file(path: Path, rel: str) -> dict:
    """处理单份文件。返回 {skipped: True, ...} 表示没入库，但不算失败。"""
    suffix = path.suffix.lower()
    if suffix not in ingest.SUPPORTED:
        return {"skipped": True, "file": rel, "reason": f"不支持的类型 {suffix or '(无扩展名)'}"}

    digest = sha256_of(path)
    async with pool().acquire() as conn:
        existing = await conn.fetchrow(
            "select id, seq, title_zh, title_en, status, path from docs where sha256 = $1", digest
        )
    if existing and existing["status"] == "ready":
        # 说清楚"它已经在库里、是哪一号"，否则用户会以为文件被拒了
        label = existing["title_zh"] or existing["title_en"] or ""
        where = f"已入库为 #{existing['seq']:04d}" + (f"《{label}》" if label else "")
        return {
            "skipped": True,
            "file": rel,
            "reason": f"{where}，内容完全相同，没有重复入库",
            "doc_id": existing["id"],
            "seq": existing["seq"],
        }
    if existing:
        # 上次处理失败或半截（status=processing），先清掉再重来，否则 sha256 唯一索引会挡住重传
        async with pool().acquire() as conn:
            await conn.execute("delete from docs where id = $1", existing["id"])
        try:
            Path(existing["path"]).unlink(missing_ok=True)
        except OSError:
            pass

    meta = await asyncio.to_thread(analyze_document, path)

    async with pool().acquire() as conn:
        seq = await conn.fetchval("select nextval('docs_seq')")

    dest = archive_path(seq, meta, path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(dest))

    doc_id = ingest.doc_id_for(dest)
    size = dest.stat().st_size
    await insert_doc(doc_id, seq, dest, rel, meta, digest, size)

    try:
        pair_id = await link_translation(doc_id, meta)
        stats = await ingest.index_document(doc_id, dest)
        async with pool().acquire() as conn:
            await conn.execute(
                "update docs set pages = $2, status = 'ready', updated_at = now() where id = $1",
                doc_id,
                stats["pages"],
            )
    except Exception as exc:  # noqa: BLE001 单份失败不影响整批
        async with pool().acquire() as conn:
            await conn.execute(
                """
                update docs
                   set status = 'failed',
                       analysis = analysis || $2::jsonb,
                       updated_at = now()
                 where id = $1
                """,
                doc_id,
                json.dumps({"error": str(exc)[:500]}, ensure_ascii=False),
            )
        raise

    return {
        "file": rel,
        "doc_id": doc_id,
        "seq": seq,
        "category": meta["category"],
        "title_zh": meta["title_zh"],
        "title_en": meta["title_en"],
        "lang": meta["lang"],
        "pair_id": pair_id,
    }


async def process_batch(job_id: int, payload: dict) -> dict:
    root = Path(payload["root"])
    rels: list[str] = payload.get("files") or []
    total = len(rels)
    docs: list[dict] = []
    skipped: list[dict] = []
    failed: list[dict] = []

    for index, rel in enumerate(rels, start=1):
        await set_progress(
            job_id,
            {
                "total": total,
                "done": index - 1,
                "current": rel,
                "docs": docs[-30:],
                "skipped": skipped[-20:],
                "failed": failed[-20:],
            },
        )
        try:
            result = await process_file(root / rel, rel)
        except Exception as exc:  # noqa: BLE001
            failed.append({"file": rel, "error": str(exc)[:300]})
            continue
        if result.get("skipped"):
            skipped.append(result)
        else:
            docs.append(result)

    await set_progress(
        job_id,
        {
            "total": total,
            "done": total,
            "current": "",
            "docs": docs[-30:],
            "skipped": skipped[-20:],
            "failed": failed[-20:],
        },
    )
    shutil.rmtree(root, ignore_errors=True)
    return {
        "batch_id": payload.get("batch_id"),
        "total": total,
        "done": len(docs),
        "skipped": len(skipped),
        "failed": len(failed),
        "docs": docs,
        "skipped_items": skipped,
        "failed_items": failed,
    }
