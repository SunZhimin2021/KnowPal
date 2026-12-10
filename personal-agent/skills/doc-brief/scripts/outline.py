#!/usr/bin/env python3
"""打印一份速读笔记的空骨架。

用法：python outline.py "#0015 某份白皮书"

这个脚本存在的意义是演示技能自带脚本的链路（run_skill_script），
本身没有业务逻辑，改它不会影响问答。
"""

from __future__ import annotations

import sys

SECTIONS = [
    ("一句话结论", ""),
    ("它在解决什么问题", ""),
    ("关键做法", "1. \n2. \n3. "),
    ("风险 / 限制", ""),
    ("可以直接用的地方", ""),
]


def main() -> int:
    label = " ".join(sys.argv[1:]).strip() or "（未指定资料）"
    print(f"# 速读笔记：{label}")
    print()
    for title, filler in SECTIONS:
        print(f"## {title}")
        print(filler)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
