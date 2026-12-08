#!/usr/bin/env bash
# 资料库自检：上传 → 后台处理 → 列表 → 对话 → 历史，一条命令跑完。
#
#   bash scripts/smoke_library.sh
#
# 会往库里真实写入 2 份测试文档（中文标准 + 英文论文）。不想留就删掉那两条。
set -euo pipefail
cd "$(dirname "$0")/.."

BASE="${PA_URL:-http://127.0.0.1:8080}"
TOKEN="${PA_TOKEN:-$(grep '^API_TOKEN=' .env 2>/dev/null | cut -d= -f2)}"
# .env 里 API_TOKEN 留空 = 服务端关了鉴权，这时不带 Authorization 头
if [ -n "${TOKEN:-}" ]; then
  api() { curl -sS -H "Authorization: Bearer $TOKEN" "$@"; }
else
  echo "→ .env 里没有 API_TOKEN，按未启用鉴权处理"
  api() { curl -sS "$@"; }
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/标准" "$tmp/papers"

cat > "$tmp/标准/GB-T 99999-2026 测试规范.txt" <<'TXT'
信息技术安全 测试规范
GB/T 99999-2026

1 范围
本标准规定了测试环境下的安全要求与评测方法。
2 规范性引用文件
GB/T 22239-2019 信息安全技术 网络安全等级保护基本要求
3 术语和定义
3.1 测试对象：被评测的信息系统。
4 安全要求
4.1 身份鉴别：应对登录用户进行身份标识和鉴别。
4.2 访问控制：应限制默认账户的访问权限。
TXT

cat > "$tmp/papers/a-survey-of-retrieval-augmented-generation.txt" <<'TXT'
A Survey of Retrieval-Augmented Generation

Abstract
Retrieval-augmented generation (RAG) combines a dense retriever with a
generator to ground answers in external documents. We review 120 papers,
categorize retrieval strategies, and report that hybrid lexical-dense
retrieval improves answer accuracy by 11% on open-domain QA.

1 Introduction
Large language models hallucinate. RAG mitigates this by retrieving evidence.

References
[1] Lewis et al., 2020. Retrieval-Augmented Generation for Knowledge-Intensive NLP.
TXT

echo "→ 1/4 上传（模拟一个目录：标准/ + papers/）"
resp=$(api -X POST "$BASE/library/upload" \
  -F "files=@$tmp/标准/GB-T 99999-2026 测试规范.txt;filename=标准/GB-T 99999-2026 测试规范.txt" \
  -F "files=@$tmp/papers/a-survey-of-retrieval-augmented-generation.txt;filename=papers/a-survey-of-retrieval-augmented-generation.txt" \
  --form-string "paths=[\"标准/GB-T 99999-2026 测试规范.txt\",\"papers/a-survey-of-retrieval-augmented-generation.txt\"]")
echo "   $resp"
printf '%s' "$resp" > "$tmp/upload.json"
job=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["job_id"])' "$tmp/upload.json")

echo "→ 2/4 等后台处理（每 2 秒查一次，最多 3 分钟）"
state=""
for i in $(seq 1 90); do
  api "$BASE/jobs/$job" > "$tmp/job.json"
  state=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["status"])' "$tmp/job.json")
  if [ $((i % 5)) -eq 1 ]; then
    python3 -c 'import json,sys; p=json.load(open(sys.argv[1])).get("progress") or {}; print("   " + str(p.get("done",0)) + "/" + str(p.get("total",0)) + " " + str(p.get("current") or ""))' "$tmp/job.json"
  fi
  [ "$state" = "done" ] && break
  if [ "$state" = "failed" ]; then
    echo "✗ 任务失败"
    python3 -m json.tool "$tmp/job.json"
    exit 1
  fi
  sleep 2
done

python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
r = d.get("result") or {}
print("   成功 %s / 跳过 %s / 失败 %s" % (r.get("done"), r.get("skipped"), r.get("failed")))
for item in r.get("docs") or []:
    print("   #%04d [%s] %s  id=%s" % (item["seq"], item["category"],
          item.get("title_zh") or item.get("title_en"), item["doc_id"]))
for item in r.get("failed_items") or []:
    print("   ✗ %s: %s" % (item["file"], item["error"]))
for item in r.get("skipped_items") or []:
    print("   - %s: %s" % (item["file"], item.get("reason")))
' "$tmp/job.json"

doc=$(python3 -c 'import json,sys; r=json.load(open(sys.argv[1])).get("result") or {}; docs=r.get("docs") or []; print(docs[0]["doc_id"] if docs else "")' "$tmp/job.json")
if [ -z "$doc" ]; then
  echo "（这次没有新文档入库，跳过对话测试）"
  exit 0
fi

echo "→ 3/4 和文档对话"
api -X POST "$BASE/library/docs/$doc/chat" -H 'Content-Type: application/json' \
  -d '{"question":"这份文档的核心要求或结论是什么？"}' > "$tmp/ans.json"
python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
print("   thread=%s" % d["thread_id"])
print("   %s" % d["answer"][:300].replace("\n", " "))
print("   引用 %d 条" % len(d.get("citations") or []))
' "$tmp/ans.json"

echo "→ 4/4 历史对话"
api "$BASE/library/docs/$doc/threads" > "$tmp/threads.json"
python3 -c '
import json, sys
ts = json.load(open(sys.argv[1]))["threads"]
print("   %d 条对话记录" % len(ts))
for t in ts:
    print("   - #%s %s（%s 条）" % (t["id"], t["title"], t["messages"]))
' "$tmp/threads.json"

echo
echo "✓ 资料库自检通过。浏览器打开 $BASE，看左侧「资料浏览」。"
