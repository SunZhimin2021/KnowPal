"""不依赖第三方包，用桩模块验证核心纯逻辑。

第三方库在这台机器上装不上（pip 无外网），所以这里把 httpx / asyncpg / yaml 打成桩，
只验证不依赖它们的那部分：路由判定、分块、词法打分、画像渲染、配置解析。
"""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for name in ("httpx", "asyncpg"):
    sys.modules.setdefault(name, types.ModuleType(name))

_yaml = types.ModuleType("yaml")
_yaml.safe_load = lambda text: {}  # type: ignore[attr-defined]
sys.modules.setdefault("yaml", _yaml)

from app import config, ingest, memory, retrieval, router  # noqa: E402

failures = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"  FAIL {name} {detail}")


print("[router]")
check("闲聊走 fast", router.decide("你好", dsh_enabled=False).route == "fast")
check("显式 /deep", router.decide("/deep 分析一下", dsh_enabled=False).route == "deep")
check("显式 /do", router.decide("/do 改文件", dsh_enabled=True).route == "do")
check(
    "执行意图 + DSH 开启 → do",
    router.decide("帮我改一下这个脚本", dsh_enabled=True).route == "do",
)
check(
    "执行意图 + DSH 关闭 → 不路由到 do",
    router.decide("帮我改一下这个脚本", dsh_enabled=False).route != "do",
)
check("高难意图 → deep", router.decide("分析一下这个方案的利弊", dsh_enabled=False).route == "deep")
check("超长文本 → deep", router.decide("背景" * 200, dsh_enabled=False).route == "deep")
check("strip_command 去前缀", router.strip_command("/do  改文件 ") == "改文件")
check("strip_command 无前缀原样", router.strip_command("普通问题") == "普通问题")

print("[ingest.chunk_text]")
paragraph = "这是第{}段。" + "内容" * 90
text = "\n\n".join(paragraph.format(i) for i in range(12))
chunks = ingest.chunk_text(text, size=600, overlap=80)
check("能切出多块", len(chunks) >= 3, f"got {len(chunks)}")
check("每块不超过 size", all(len(c) <= 600 for c in chunks), f"max {max(len(c) for c in chunks)}")
check("短碎片被丢弃", ingest.chunk_text("短", size=600) == [])
long_para = "字" * 1500
hard = ingest.chunk_text(long_para, size=600, overlap=80)
check("超长段落硬切", len(hard) >= 3, f"got {len(hard)}")

print("[retrieval 词法]")
check("英文词被切出", "rag" in retrieval._tokens("RAG 检索增强"))
check(
    "重叠度为正",
    retrieval.lexical_overlap("RAG 检索", "这里讲 RAG 检索的实现") > 0.0,
)
check("完全不相关为 0", retrieval.lexical_overlap("量子力学", "今天天气不错") == 0.0)
check("向量字面量格式", retrieval.vector_literal([1.0, -0.5]) == "[1.000000,-0.500000]")

print("[memory.render_profile]")
profile = {
    "identity": {"name": "张三", "roles": ["研究"]},
    "traits": [{"claim": "喜欢结论先行"}],
    "preferences": {"format": "表格优先"},
    "goals": [{"text": "完成译校"}],
    "red_lines": ["不许外发"],
}
rendered = memory.render_profile(profile)
for needle in ("张三", "喜欢结论先行", "表格优先", "完成译校", "不许外发"):
    check(f"画像含「{needle}」", needle in rendered)
check("空画像有提示", "画像还是空的" in memory.render_profile({}))

print("[config]")
os.environ["EMBED_DIM"] = "768"
os.environ["LOCAL_BASE_URL"] = "http://jetson:11434/v1/"
cfg = config.Settings.load()
check("EMBED_DIM 可覆盖", cfg.embed_dim == 768)
check("base_url 去尾斜杠", cfg.local_base_url == "http://jetson:11434/v1")
os.environ.pop("EMBED_DIM")
os.environ.pop("LOCAL_BASE_URL")
check("默认维度 1024", config.Settings.load().embed_dim == 1024)
check("未配强模型时 strong_ready=False", config.Settings.load().strong_ready is False)

print()
if failures:
    print(f"✗ {len(failures)} 项失败")
    for item in failures:
        print("  -", item)
    sys.exit(1)
print("✓ 全部通过")
