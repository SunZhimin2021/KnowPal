#!/usr/bin/env python3
"""资料库纯函数的自测。不需要装 httpx/asyncpg，直接跑：

    python3 scripts/test_docmeta.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.docmeta import (  # noqa: E402
    clean_title,
    detect_lang,
    guess_category,
    match_score,
    normalize_analysis,
    safe_relpath,
    slugify,
    std_number,
    title_key,
)

FAILED = 0


def check(name: str, got, want) -> None:
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"{'✓' if ok else '✗'} {name}")
    if not ok:
        print(f"    期望: {want!r}\n    实际: {got!r}")


def main() -> int:
    # 路径安全
    check("相对路径保留层级", safe_relpath("标准/GB-T 22239.pdf"), "标准/GB-T 22239.pdf")
    check("反斜杠转正斜杠", safe_relpath("a\\b\\c.pdf"), "a/b/c.pdf")
    check("去掉 ..", safe_relpath("../../etc/passwd"), "etc/passwd")
    check("去掉盘符", safe_relpath("C:/Users/x/a.pdf"), "Users/x/a.pdf")
    check("空路径", safe_relpath(""), None)
    check("只有分隔符", safe_relpath("///"), None)
    check("非法字符被替换", safe_relpath('a<b>c|d.pdf'), "a_b_c_d.pdf")

    # 语言
    check("中文为主", detect_lang("这是一段中文文本，用来测试语言判断。" * 5), "zh")
    check("英文为主", detect_lang("This is a paper about retrieval augmented generation. " * 5), "en")
    check("无文本", detect_lang(""), "unknown")

    # 标准号
    check("GB/T 标准号", std_number("依据 GB/T 22239-2019 的要求"), "GB/T 22239-2019")
    check("ISO 标准号", std_number("see ISO/IEC 27001 for details"), "ISO/IEC 27001")
    check("没有标准号", std_number("这是一份普通文档"), "")

    # 标题清洗与配对
    check("清洗下划线和版本号", clean_title("HAMMER_Framework_v2_final"), "HAMMER Framework")
    check("同一份的中英文件名能配上",
          match_score({"title_key": title_key("HAMMER Framework"), "original_name": "HAMMER Framework.pdf"},
                      {"title_key": title_key("HAMMER 框架"), "original_name": "HAMMER 框架.pdf"}) >= 0.6,
          True)
    check("不相关的不会误配",
          match_score({"title_key": title_key("Zero Trust Architecture"), "original_name": "zta.pdf"},
                      {"title_key": title_key("人工智能安全治理框架"), "original_name": "ai-gov.pdf"}) < 0.6,
          True)
    check("标准号相同直接判同源",
          match_score({"title_key": "a", "doc_number": "GB/T 22239-2019"},
                      {"title_key": "b", "doc_number": "GB/T 22239-2019"}) >= 0.9,
          True)

    # 兜底分类
    check("标准类",
          guess_category(Path("GB-T 22239.pdf"), "规范性引用文件 本标准规定了等级保护要求，术语和定义如下"),
          "standard")
    check("论文类",
          guess_category(Path("paper.pdf"), "摘要：本文提出一种方法。Abstract: we propose... 参考文献 [1]"),
          "paper")
    check("方案类",
          guess_category(Path("solution.pdf"), "白皮书 本方案介绍整体架构与部署方式"),
          "solution")
    check("认不出来的归到 other", guess_category(Path("x.pdf"), "随便写点什么"), "other")

    # 模型输出归一化
    norm = normalize_analysis({"category": "PAPER", "lang": "ZH", "tags": "安全",
                               "key_points": ["a", "a", "b"], "extra": 1})
    check("类别小写化", norm["category"], "paper")
    check("语言小写化", norm["lang"], "zh")
    check("字符串标签转列表", norm["tags"], ["安全"])
    check("要点去重", norm["key_points"], ["a", "b"])
    check("非法类别清空", normalize_analysis({"category": "乱写"})["category"], "")

    # 归档文件名
    check("slug 去空格", slugify("HAMMER Framework 指南"), "HAMMER-Framework-指南")
    check("slug 兜底", slugify("///"), "doc")

    print()
    if FAILED:
        print(f"✗ {FAILED} 项失败")
        return 1
    print("✓ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
