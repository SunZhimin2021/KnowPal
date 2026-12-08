#!/usr/bin/env bash
# 部署后自检：确认 DB、embedding、聊天三条链路都通。
set -euo pipefail
cd "$(dirname "$0")/.."

set -a
# shellcheck disable=SC1091
. ./.env
set +a

BASE="${PA_URL:-http://127.0.0.1:8080}"
AUTH="Authorization: Bearer ${API_TOKEN}"

echo "== 1/3 健康检查"
curl -fsS "$BASE/health" | python3 -m json.tool

echo
echo "== 2/3 模型自检（embedding 维度 + 一次真实对话）"
curl -fsS -X POST "$BASE/selftest" -H "$AUTH" | python3 -m json.tool

echo
echo "== 3/3 端到端提问"
curl -fsS -X POST "$BASE/ask" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"text":"用一句话说明你现在能做什么","session_id":"smoke"}' \
  | python3 -m json.tool

echo
echo "✓ 自检完成。如果第 2 步的 embed.dim 不是 1024，去改 .env 的 EMBED_DIM 并重建索引。"
