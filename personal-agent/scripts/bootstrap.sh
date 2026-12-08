#!/usr/bin/env bash
# 一次性初始化：生成 .env、建目录、起服务。
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v docker >/dev/null 2>&1; then
  echo "✗ 找不到 docker。推荐：brew install orbstack"
  exit 1
fi

if [ ! -f .env ]; then
  echo "→ 生成 .env"
  cp .env.example .env

  default_jetson="192.168.1.50"
  printf "Jetson 的局域网地址（IP 或主机名）[%s]: " "$default_jetson"
  read -r jetson || true
  jetson=${jetson:-$default_jetson}

  printf "本地聊天模型 [qwen3:14b]: "
  read -r model || true
  model=${model:-qwen3:14b}

  api_token=$(openssl rand -hex 24)
  dsh_token=$(openssl rand -hex 24)
  workspace="$HOME/agent-workspaces/default"

  python3 - "$api_token" "$dsh_token" "$jetson" "$model" "$workspace" <<'PY'
import pathlib
import sys

api_token, dsh_token, jetson, model, workspace = sys.argv[1:6]
replacements = {
    "API_TOKEN=": f"API_TOKEN={api_token}",
    "DSH_BRIDGE_TOKEN=": f"DSH_BRIDGE_TOKEN={dsh_token}",
    "LOCAL_BASE_URL=": f"LOCAL_BASE_URL=http://{jetson}:11434/v1",
    "LOCAL_CHAT_MODEL=": f"LOCAL_CHAT_MODEL={model}",
    "DSH_DEFAULT_WORKSPACE=": f"DSH_DEFAULT_WORKSPACE={workspace}",
}
path = pathlib.Path(".env")
lines = []
for line in path.read_text(encoding="utf-8").splitlines():
    for prefix, value in replacements.items():
        if line.startswith(prefix):
            line = value
            break
    lines.append(line)
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
print("已写入 .env")
PY
else
  echo "✓ .env 已存在，跳过"
fi

mkdir -p corpus/inbox memory data uploads library "$HOME/agent-workspaces/default"

# 画像是私人的，仓库里只有模板；第一次跑的时候生成一份可编辑的
if [ ! -f memory/profile.yaml ] && [ -f memory/profile.example.yaml ]; then
  cp memory/profile.example.yaml memory/profile.yaml
  echo "→ 已从模板生成 memory/profile.yaml（记得填）"
fi

echo "→ 构建并启动（第一次要拉镜像，几分钟）"
docker compose up -d --build

echo "→ 等待服务就绪"
ready=0
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8080/health >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 3
done

if [ "$ready" -ne 1 ]; then
  echo "✗ 服务没有起来，看日志：docker compose logs api"
  exit 1
fi

echo
echo "✓ 就绪"
echo "  API_TOKEN = $(grep '^API_TOKEN=' .env | cut -d= -f2)"
echo "  浏览器打开 http://127.0.0.1:8080"
echo "  下一步：bash scripts/smoke.sh"
