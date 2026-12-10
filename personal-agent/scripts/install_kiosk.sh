#!/usr/bin/env bash
# 让这台 Mac 登录后自动全屏打开语音页面（会议室常驻终端用）。
#
#   bash scripts/install_kiosk.sh                       # 默认 http://127.0.0.1:8080/voice
#   bash scripts/install_kiosk.sh http://其他地址/voice
#   bash scripts/install_kiosk.sh --remove              # 取消自动打开
#
# 注意：macOS 关机重启后如果没开自动登录，会停在登录界面，
# 这里的东西要等人登录后才跑起来。
set -euo pipefail

LABEL="com.personal-agent.kiosk"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ "${1:-}" = "--remove" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "已取消开机自动打开"
  exit 0
fi
URL="${1:-http://127.0.0.1:8080/voice}"
BROWSER="Google Chrome"
[ -d "/Applications/$BROWSER.app" ] || BROWSER="Microsoft Edge"
[ -d "/Applications/$BROWSER.app" ] || { echo "没找到 Chrome 或 Edge" >&2; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/open</string>
    <string>-na</string>
    <string>BROWSER_PLACEHOLDER</string>
    <string>--args</string>
    <string>--app=URL_PLACEHOLDER</string>
    <string>--autoplay-policy=no-user-gesture-required</string>
    <string>--use-fake-ui-for-media-stream</string>
    <string>--no-first-run</string>
    <string>--no-default-browser-check</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Interactive</string>
</dict>
</plist>
PLISTEOF
sed -i '' "s|BROWSER_PLACEHOLDER|$BROWSER|g; s|URL_PLACEHOLDER|$URL|g" "$PLIST"
chmod 644 "$PLIST"
plutil -lint "$PLIST"

if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$(id -u)/$LABEL"
else
  for attempt in 1 2 3; do
    if launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then break; fi
    sleep 2
  done
fi
echo "已设置：登录后用 $BROWSER 全屏打开 $URL"
echo "（--use-fake-ui-for-media-stream 让它不再弹麦克风授权框）"
