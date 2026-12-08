"""资料分类与命名的纯函数。

这里**不许 import 任何重依赖**（httpx / asyncpg / pypdf / docx 一律在函数内部懒加载），
这样不装依赖也能直接跑单测：`python -m scripts.test_docmeta`（见仓库 scripts/）。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

CATEGORIES: dict[str, str] = {
    "paper": "论文",
    "solution": "方案/白皮书",
    "standard": "标准规范",
    "other": "其他",
}
CATEGORY_KEYS = tuple(CATEGORIES)

# 分析用提示词。只输出 JSON，方便解析；模型偶尔会包 ``` 代码块，strip_json 会剥掉。
ANALYZE_PROMPT = """你是资料整理助手。读下面这份文档的开头，判断它属于哪一类，并提取元数据。

类别只能四选一：
- paper：学术论文、期刊/会议文章、研究报告（有摘要、方法、实验、参考文献）
- solution：解决方案、技术白皮书、产品/架构说明、厂商方案
- standard：行业标准、规范、法规、指南、认证要求（常带标准号，如 GB/T 22239-2019、ISO/IEC 27001）
- other：都不像

只输出 JSON，不要解释、不要代码块：
{"category":"paper|solution|standard|other",
 "title_zh":"文档里出现的中文标题，没有就空字符串",
 "title_en":"文档里出现的英文标题，没有就空字符串",
 "lang":"zh|en|mixed",
 "summary":"2-4 句简体中文：这份文档解决什么问题、核心结论或要求是什么",
 "key_points":["3-5 条要点，简体中文"],
 "tags":["2-5 个简体中文标签"],
 "doc_number":"标准号/版本号，没有就空字符串",
 "is_translation":true 或 false}

硬规则：
- title_zh / title_en 只能抄文档里真实出现的标题，**没有就留空**，不要自己翻译或编造。
- summary、key_points、tags 一律用简体中文。
- 语言看正文主要语言，不看文件名。
- doc_number 只抄真实出现的编号，不要推测。
"""

_CJK = re.compile(r"[\u4e00-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")
_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")
_STD_NO = re.compile(
    r"\b(?:GB|GB/T|GB/Z|ISO|ISO/IEC|IEC|IEEE|ITU|RFC|NIST|EN|DIN|JIS|ANSI|T/CESA|T/CCSA)"
    r"[\s/]*\d{2,6}(?:\.\d+)?(?:[-—]\d{2,4})?\b",
    re.IGNORECASE,
)

# 文件名里的噪音词，配对中译稿时先剥掉
_NOISE = re.compile(
    r"(中文版?|英文版?|中译|译本|译稿|译文|翻译|校对|v\d+(\.\d+)*|rev\.?\s?\d+|final|draft|copy|"
    r"副本|最终版|\((\d+)\)|（(\d+)）|^\d{1,3}[-_.、\s]+)",
    re.IGNORECASE,
)


def safe_relpath(name: str) -> str | None:
    """把浏览器给的 webkitRelativePath 变成安全的相对路径。"""
    raw = (name or "").replace("\\", "/").replace("\x00", "")
    parts: list[str] = []
    for part in raw.split("/"):
        part = part.strip()
        if not part or part in {".", ".."} or part.endswith(":"):
            continue
        part = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", part).strip(" .")
        if part:
            parts.append(part[:120])
    if not parts:
        return None
    return "/".join(parts[-8:])


def sha256_of(path: Path, block: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(block):
            digest.update(chunk)
    return digest.hexdigest()


def read_docx(path: Path) -> str:
    """段落 + 表格，标准里的条款常在表格里。"""
    from docx import Document

    doc = Document(str(path))
    parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n\n".join(parts)


def sample_text(path: Path, limit: int = 5000, pages: int = 3) -> str:
    """取开头一段文本做分析。PDF 只读前几页，别为了分类把整本解析一遍。"""
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            text = "\n".join((p.extract_text() or "") for p in reader.pages[:pages])
        elif suffix == ".docx":
            text = read_docx(path)
        else:
            text = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:  # noqa: BLE001 损坏/加密文件不该让整批失败
        return ""
    return text.strip()[:limit]


def detect_lang(text: str, name: str = "") -> str:
    blob = f"{name} {text[:3000]}"
    cjk = len(_CJK.findall(blob))
    latin = len(_LATIN.findall(blob))
    if cjk + latin == 0:
        return "unknown"
    ratio = cjk / (cjk + latin)
    if ratio >= 0.6:
        return "zh"
    if ratio <= 0.05:
        return "en"
    return "mixed"


def std_number(text: str) -> str:
    found = _STD_NO.search(text or "")
    return found.group(0).strip() if found else ""


def clean_title(stem: str) -> str:
    text = _NOISE.sub(" ", stem.replace("_", " ").replace("-", " "))
    text = re.sub(r"\s+", " ", text).strip(" .-_")
    return text[:200]


def title_key(*values: str) -> str:
    """归一化成用于配对比较的 key。"""
    for value in values:
        if not value:
            continue
        text = _NOISE.sub(" ", value.lower()).replace("_", " ")
        text = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            return text
    return ""


def token_set(text: str) -> set[str]:
    if not text:
        return set()
    words = {w for w in re.split(r"\s+", text) if w}
    # 中文按 2 字滑窗补一些词，否则整段中文只有一个 token
    cjk = "".join(_CJK.findall(text))
    if len(cjk) >= 2:
        words |= {cjk[i : i + 2] for i in range(len(cjk) - 1)}
    return {w for w in words if len(w) > 1}


_NAME_STOP = {
    "pdf", "doc", "docx", "txt", "md", "rst", "ppt", "pptx", "xls", "xlsx", "html",
    "final", "draft", "copy", "version", "ver", "rev", "new", "old",
    "the", "and", "for", "with", "from", "into", "about",
    # 中译稿文件名里的常见后缀，剥掉之后和原文文件名才可比
    "translated", "translation", "translate", "chinese", "english", "simplified",
}


def name_words(name: str) -> set[str]:
    """文件名里的英文词，用来判断两份是不是同一份。**必须去掉扩展名**，
    否则任意两份 .pdf 都会因为共享 'pdf' 被判成同源。"""
    stem = Path(name or "").stem
    words = {w.lower() for w in _ASCII_WORD.findall(stem)}
    return {w for w in words if w not in _NAME_STOP}


def slugify(text: str, fallback: str = "doc") -> str:
    slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", (text or "").strip(), flags=re.UNICODE)
    slug = re.sub(r"-{2,}", "-", slug).strip("-_")
    return slug[:60] or fallback


def guess_category(path: Path, text: str) -> str:
    """模型不可用时的兜底分类：看文件名 + 开头 2000 字里的关键词。"""
    blob = f"{path.name}\n{text[:2000]}".lower()
    scores = {"standard": 0, "paper": 0, "solution": 0}

    for kw in ("标准", "规范", "技术要求", "评测要求", "实施指南", "合规", "条款", "规范性引用文件",
               "standard", "specification", "iso/iec", "gb/t", "rfc ", "requirement"):
        if kw in blob:
            scores["standard"] += 2 if kw in ("标准", "规范", "standard", "specification") else 1

    for kw in ("摘要", "参考文献", "关键词", "abstract", "references", "et al", "doi:", "实验", "dataset"):
        if kw in blob:
            scores["paper"] += 2 if kw in ("摘要", "abstract") else 1

    for kw in ("白皮书", "解决方案", "方案", "架构", "产品", "部署", "whitepaper", "solution", "overview"):
        if kw in blob:
            scores["solution"] += 2 if kw in ("白皮书", "whitepaper", "解决方案") else 1

    best = max(scores, key=lambda key: scores[key])
    return best if scores[best] >= 2 else "other"


def strip_json(raw: str) -> str:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if start >= 0 and end > start else text


# Postgres 的 text 类型存不了 NUL（0x00），而 PDF 抽取的文本和模型输出都可能带。
# 不清理的话整个插入会失败，报 "invalid byte sequence for encoding UTF8: 0x00"，
# 从这条报错完全看不出是哪份文档、哪个字段。
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(value, limit: int = 0) -> str:
    """去掉控制字符（保留 \\t \\n），供所有写库前的文本过一遍。"""
    text = _CTRL_RE.sub("", str(value or "")).strip()
    return text[:limit] if limit > 0 else text


def norm_list(value, limit: int) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = clean_text(item)[:40]
        if text and text not in out:
            out.append(text)
    return out[:limit]


def normalize_analysis(raw: dict) -> dict:
    category = clean_text(raw.get("category")).lower()
    if category not in CATEGORY_KEYS:
        category = ""
    lang = clean_text(raw.get("lang")).lower()
    if lang not in {"zh", "en", "mixed", "unknown"}:
        lang = ""
    return {
        "category": category,
        "title_zh": clean_text(raw.get("title_zh"), 200),
        "title_en": clean_text(raw.get("title_en"), 200),
        "lang": lang,
        "summary": clean_text(raw.get("summary"), 1200),
        "key_points": norm_list(raw.get("key_points"), 5),
        "tags": norm_list(raw.get("tags"), 6),
        "doc_number": clean_text(raw.get("doc_number"), 80),
        "is_translation": bool(raw.get("is_translation")),
    }


def fallback_tags(category: str, text: str) -> list[str]:
    tags = [CATEGORIES.get(category, "其他")]
    number = std_number(text)
    if number:
        tags.append(number)
    return tags


def match_score(a: dict, b: dict) -> float:
    """判断两份文档是不是同一份的中英文版本。宁缺勿滥，阈值给高。"""
    score = 0.0
    ka, kb = a.get("title_key") or "", b.get("title_key") or ""
    if ka and kb:
        if ka == kb:
            score = 1.0
        elif ka in kb or kb in ka:
            score = max(score, 0.8)
        ta, tb = token_set(ka), token_set(kb)
        if ta and tb:
            score = max(score, len(ta & tb) / len(ta | tb))
            score = max(score, 0.9 * len(ta & tb) / min(len(ta), len(tb)))
    # 文件名比模型起的标题可靠：同一份的中英文两版通常只差 _translated / 中文版 这类后缀。
    # 但要用 Jaccard 而不是"有共同词就算 0.7"——否则两份不同的 NIST Technical Brief
    # 会仅仅因为共享 nist/technical/brief 就被配到一起。
    wa = name_words(a.get("original_name", ""))
    wb = name_words(b.get("original_name", ""))
    if wa and wb:
        overlap, union = len(wa & wb), len(wa | wb)
        if overlap and union:
            jac = overlap / union
            if jac >= 0.75:  # 只认高度重合
                score = max(score, jac)
    na, nb = (a.get("doc_number") or "").lower(), (b.get("doc_number") or "").lower()
    if na and na == nb:
        score = max(score, 0.95)
    return round(score, 3)
