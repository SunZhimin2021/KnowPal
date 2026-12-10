#!/usr/bin/env bash
# 在这台 Mac 上装语音服务（本地识别 + 系统朗读），装完开机自启。
#
#   bash scripts/install_voice.sh              # 默认 large-v3-turbo
#   bash scripts/install_voice.sh medium       # 想更省内存/更快
#
# 做四件事：
#   1. 建 ~/apps/voice-asr/.venv，装 faster-whisper（走清华源）
#   2. 下模型（走 hf-mirror，GitHub/HF 国内直连不通）
#   3. 写 LaunchAgent，开机自启在 127.0.0.1:8081
#   4. 打印下一步
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
ROOT="$HOME/apps/voice-asr"
MODEL="${1:-large-v3-turbo}"
LABEL="com.personal-agent.asr"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

# ctranslate2 目前只出到 cp312 的轮子，3.13+ 装不上
PY="${VOICE_PYTHON:-}"
if [ -z "$PY" ]; then
  for cand in /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3.12 \
              /usr/local/bin/python3.11 /usr/local/bin/python3.12 python3.11 python3.12; do
    if "$cand" -c 'import sys' >/dev/null 2>&1; then PY="$cand"; break; fi
  done
fi
[ -n "$PY" ] || { echo "找不到 python3.11/3.12。先装：brew install python@3.11" >&2; exit 1; }
echo "== python: $("$PY" -V 2>&1)  ($PY)"

echo "== 虚拟环境：$ROOT/.venv"
mkdir -p "$ROOT"
[ -x "$ROOT/.venv/bin/python" ] || "$PY" -m venv "$ROOT/.venv"
# shellcheck disable=SC1091
. "$ROOT/.venv/bin/activate"

export PIP_INDEX_URL="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
export PIP_TRUSTED_HOST="${PIP_TRUSTED_HOST:-pypi.tuna.tsinghua.edu.cn}"
python -m pip install -q --upgrade pip
echo "== 装 faster-whisper（约 100MB 依赖）"
python -m pip install -q faster-whisper
python - <<'PY'
import ctranslate2, faster_whisper
print(f"   faster-whisper {faster_whisper.__version__} / ctranslate2 {ctranslate2.__version__}")
PY

echo "== 下模型：$MODEL"
bash "$REPO/scripts/fetch_voice_model.sh" "$ROOT/models" "$MODEL"

echo "== 写 LaunchAgent"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>LABEL_PLACEHOLDER</string>
  <key>ProgramArguments</key>
  <array>
    <string>HOME_PLACEHOLDER/apps/voice-asr/.venv/bin/python</string>
    <string>REPO_PLACEHOLDER/voice/asr_server.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>ASR_MODEL_DIR</key><string>HOME_PLACEHOLDER/apps/voice-asr/models</string>
    <key>ASR_MODEL</key><string>MODEL_PLACEHOLDER</string>
    <key>ASR_DEVICE</key><string>mps</string>
    <key>ASR_COMPUTE</key><string>float32</string>
    <key>ASR_BEAM</key><string>5</string>
    <key>ASR_THREADS</key><string>8</string>
    <key>ASR_SAVE_DIR</key><string>HOME_PLACEHOLDER/apps/voice-asr/clips</string>
  </dict>
  <key>WorkingDirectory</key><string>HOME_PLACEHOLDER/apps/voice-asr</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>HOME_PLACEHOLDER/apps/voice-asr/asr.log</string>
  <key>StandardErrorPath</key><string>HOME_PLACEHOLDER/apps/voice-asr/asr.err.log</string>
</dict>
</plist>
PLISTEOF
sed -i '' "s|HOME_PLACEHOLDER|$HOME|g; s|LABEL_PLACEHOLDER|$LABEL|g; s|REPO_PLACEHOLDER|$REPO|g; s|MODEL_PLACEHOLDER|$MODEL|g" "$PLIST"
chmod 644 "$PLIST"
plutil -lint "$PLIST"

echo "== 启动服务"
# 必须 bootout→bootstrap，不能只 kickstart：launchd 在 bootstrap 时把配置
# （含 EnvironmentVariables）缓存下来了，光改 plist 文件再 kickstart，
# 进程还是用旧环境。这个坑踩过一次，表现是 ASR_SAVE_DIR 明明写了却没生效。
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 1
booted=0
for attempt in 1 2 3 4; do
  if launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then booted=1; break; fi
  echo "   bootstrap 第 $attempt 次没成功，等一下再试"
  sleep 2
done
if [ "$booted" = "0" ]; then
  echo "bootstrap 一直失败，退回到只重启进程" >&2
  launchctl kickstart -k "gui/$(id -u)/$LABEL" 2>/dev/null || true
fi

for i in $(seq 1 90); do
  if curl -s --max-time 2 http://127.0.0.1:8081/health >/dev/null 2>&1; then break; fi
  sleep 1
done
if ! curl -s --max-time 3 http://127.0.0.1:8081/health; then
  echo
  echo "服务没起来。看日志：" >&2
  tail -20 "$ROOT/asr.err.log" 2>/dev/null
  tail -20 "$ROOT/asr.log" 2>/dev/null
  exit 1
fi
echo

cat <<EOF

装好了。接下来三步：

1) 让 api 知道识别服务在哪（只需一次，重启后读的是 .env）：
     echo 'VOICE_ASR_URL=http://host.docker.internal:8081' >> .env
     docker compose up -d api

2) 插上 Jabra，把系统默认输入输出切过去：
     .venv/bin/python voice/audio_device.py            # 先看名字
     .venv/bin/python voice/audio_device.py --input Jabra --output Jabra

3) 打开 http://127.0.0.1:8080/voice

想开机自动全屏打开这个页面：bash scripts/install_kiosk.sh
EOF
