#!/usr/bin/env bash
# 在临时库 pa_test 里跑一遍「建表 + 关键查询」，验证 schema 没写错。
# 不碰正式库（跑完自动 drop）。
#
#   bash scripts/db_selftest.sh
set -euo pipefail
cd "$(dirname "$0")/.."

DIM=$(grep '^EMBED_DIM=' .env 2>/dev/null | cut -d= -f2 || true)
DIM=${DIM:-1024}
SVC=${DB_SERVICE:-db}
DBUSER=${DB_USER:-agent}

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
sed "s/{dim}/$DIM/g" app/schema.sql > "$tmp"
printf '\n' >> "$tmp"
cat scripts/sql_selftest.sql >> "$tmp"

echo "→ 建临时库（维度 $DIM）"
docker compose exec -T "$SVC" psql -U "$DBUSER" -d postgres -q -c "drop database if exists pa_test" >/dev/null
docker compose exec -T "$SVC" psql -U "$DBUSER" -d postgres -q -c "create database pa_test" >/dev/null

docker compose cp "$tmp" "$SVC:/tmp/pa_schema_test.sql" >/dev/null
echo "→ 跑 schema + 查询"
docker compose exec -T "$SVC" psql -U "$DBUSER" -d pa_test -v ON_ERROR_STOP=1 -q -f /tmp/pa_schema_test.sql

echo "→ 清理"
docker compose exec -T "$SVC" psql -U "$DBUSER" -d postgres -q -c "drop database pa_test" >/dev/null
echo "✓ schema 自检通过"
