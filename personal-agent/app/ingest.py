"""摄入流水线：解析 → 分块 → 批量 embedding → 写 pgvector。

v1 用 pypdf 抽文本，够用且零依赖风险。
版面复杂的 PDF（双栏、图表多）再换 MinerU/Docling，输出 Markdown 后走同一条流水线。

资料库（app/library.py）会先自己插 docs 行，再调 index_document() 只写 chunks，
这样归类、中英文名、译稿配对可以先落库，入库失败也能留下失败记录。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import llm
from .db import pool
from .docmeta import clean_text, read_docx
from .retrieval import vector_literal

TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".rst"}
SUPPORTED = TEXT_SUFFIXES | {".pdf", ".docx"}


def doc_id_for(path: Path) -> str:
    return hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]


def read_pages(path: Path) -> list[tuple[int | None, str]]:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages: list[tuple[int | None, str]] = []
        for number, page in enumerate(reader.pages, start=1):
            pages.append((number, page.extract_text() or ""))
        return pages
    if suffix == ".docx":
        return [(None, read_docx(path))]
    return [(None, path.read_text(encoding="utf-8", errors="ignore"))]


def split_paragraphs(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = re.split(r"\n\s*\n", normalized)
    return [part.strip() for part in parts if part.strip()]


def chunk_text(text: str, size: int = 600, overlap: int = 80) -> list[str]:
    # PDF 抽出来的文本可能含 NUL 等控制字符，Postgres 存不进去，先清掉
    text = clean_text(text)
    chunks: list[str] = []
    buffer = ""
    for para in split_paragraphs(text):
        if len(para) > size:
            if buffer:
                chunks.append(buffer)
                buffer = ""
            step = max(1, size - overlap)
            for start in range(0, len(para), step):
                chunks.append(para[start : start + size])
            continue
        if len(buffer) + len(para) + 2 <= size:
            buffer = f"{buffer}\n\n{para}".strip() if buffer else para
        else:
            if buffer:
                chunks.append(buffer)
            buffer = para
    if buffer:
        chunks.append(buffer)
    return [chunk for chunk in chunks if len(chunk) >= 30]


async def index_document(doc_id: str, path: Path) -> dict:
    """解析一份文件并把分块写进 chunks（先删后插，可重复执行）。"""
    path = path.resolve()
    if not path.exists():
        raise FileNotFoundError(f"文件不存在: {path}")
    if path.suffix.lower() not in SUPPORTED:
        raise ValueError(f"暂不支持的类型: {path.suffix}（支持 pdf/docx/md/txt/rst）")

    pages = read_pages(path)
    rows: list[tuple[int | None, str]] = []
    for page_no, page_text in pages:
        for chunk in chunk_text(page_text):
            rows.append((page_no, chunk))
    if not rows:
        raise ValueError(f"没有提取到可索引的文本（可能是扫描版 PDF）: {path.name}")

    embeddings = llm.embed([content for _, content in rows])

    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("delete from chunks where doc_id = $1", doc_id)
            await conn.executemany(
                """
                -- 必须写成 $6::text::vector：直接 $6::vector 会让 Postgres 把参数
                -- 推断成 vector 类型，asyncpg 没有它的编码器，会直接报错。
                insert into chunks (doc_id, ord, page, heading, content, embedding)
                values ($1, $2, $3, $4, $5, $6::text::vector)
                """,
                [
                    (doc_id, index, page_no, None, content, vector_literal(vec))
                    for index, ((page_no, content), vec) in enumerate(zip(rows, embeddings))
                ],
            )

    return {"doc_id": doc_id, "chunks": len(rows), "pages": len(pages)}


async def ingest_file(path: Path, tier: str = "internal") -> dict:
    """老的单文件入库：自己建 docs 行再索引。资料库走的是 library.process_file。"""
    path = path.resolve()
    doc_id = doc_id_for(path)
    async with pool().acquire() as conn:
        await conn.execute(
            """
            insert into docs (id, seq, path, title, tier, status)
            values ($1, nextval('docs_seq'), $2, $3, $4, 'processing')
            on conflict (path) do update
                set title = excluded.title,
                    tier = excluded.tier,
                    status = 'processing',
                    updated_at = now()
            """,
            doc_id,
            str(path),
            path.stem,
            tier,
        )
    stats = await index_document(doc_id, path)
    async with pool().acquire() as conn:
        await conn.execute(
            "update docs set pages = $2, status = 'ready', updated_at = now() where id = $1",
            doc_id,
            stats["pages"],
        )
    return {**stats, "title": path.stem}
