#!/usr/bin/env bash
# 下语音识别模型（faster-whisper / CTranslate2 格式）。
#
# 为什么用 curl 而不用 huggingface_hub：国内直连 huggingface.co 不通，
# hf-mirror.com 在国内可用，但 python 的 TLS 握手会被它断掉（SSL EOF），
# curl 反而正常。所以下载走 curl，加载时只认本地目录，运行期完全不联网。
#
#   bash scripts/fetch_voice_model.sh [目标目录] [模型名]
#
# 默认下到 ~/apps/voice-asr/models/large-v3-turbo（1.5G）。
set -euo pipefail

DEST_ROOT="${1:-$HOME/apps/voice-asr/models}"
MODEL="${2:-large-v3-turbo}"
BASE_MIRROR="https://hf-mirror.com"

case "$MODEL" in
  large-v3-turbo) REPO="deepdml/faster-whisper-large-v3-turbo-ct2" ;;
  large-v3)       REPO="Systran/faster-whisper-large-v3" ;;
  medium)         REPO="Systran/faster-whisper-medium" ;;
  small)          REPO="Systran/faster-whisper-small" ;;
  base)           REPO="Systran/faster-whisper-base" ;;
  *) echo "不认识的模型：$MODEL（可选 large-v3-turbo / large-v3 / medium / small / base）" >&2; exit 2 ;;
esac

DEST="$DEST_ROOT/$MODEL"
mkdir -p "$DEST"

echo "模型：$MODEL"
echo "来源：$BASE_MIRROR/$REPO"
echo "目标：$DEST"
echo

# config/tokenizer 这些必须一次性拿全；model.bin 最后下，断了可以直接重跑
for f in config.json preprocessor_config.json tokenizer.json vocabulary.json model.bin; do
  if [ -s "$DEST/$f" ]; then
    echo "跳过（已存在）$f"
    continue
  fi
  echo "下载 $f …"
  curl -sSL --fail --retry 3 --retry-delay 3 -o "$DEST/$f" \
    "$BASE_MIRROR/$REPO/resolve/main/$f"
  printf '  %s\n' "$(du -h "$DEST/$f" | cut -f1)"
done

echo
echo "完成：$(du -sh "$DEST" | cut -f1)  $DEST"
echo "启动识别服务：python voice/asr_server.py"
