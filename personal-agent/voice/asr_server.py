#!/usr/bin/env python3
"""本地语音服务：faster-whisper 识别 + macOS `say` 合成，标准库 HTTP，只监听 127.0.0.1。

为什么不塞进 api 容器：模型 1.5G、要跑在 Apple 芯片上、还带一份自己的
Python 依赖，混进镜像会让 api 每次构建都很慢。这里单独一个进程，
api 通过 host.docker.internal:8081 调它。

接口：
    POST /asr      请求体是 16k 单声道 WAV 字节 → {"text": ...}
    POST /tts      {"text","voice"} → audio/wav
    GET  /voices   系统里有哪些说话人
    GET  /health

没有 multipart、没有 base64，出问题时 curl 一条命令就能验：

    curl -s --data-binary @a.wav -H 'Content-Type: audio/wav' \
         http://127.0.0.1:8081/asr
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel

SAMPLE_RATE = 16000
MAX_BYTES = 32 * 1024 * 1024
MAX_TTS_CHARS = 1500

ROOT = Path(__file__).resolve().parent
MODEL_NAME = os.environ.get("ASR_MODEL", "large-v3-turbo")
LANGUAGE = os.environ.get("ASR_LANGUAGE", "zh")
# 实测（M4，5.83s 中文）：int8+beam5 4.4s，float32+MPS+beam1 1.6s。
# MPS 是 Apple Metal，CT2 里仍标 experimental，所以加载失败时自动退回 CPU。
DEVICE = os.environ.get("ASR_DEVICE", "mps")
COMPUTE = os.environ.get("ASR_COMPUTE", "float32")
# 一开始用 1 是为了快，但实测中文里像"上传"这种词会直接丢掉，
# "论文"会变成"论位/论维"——贪心解码搜得太窄。MPS 上 beam=5 只多花 0.7 秒，值得。
BEAM = int(os.environ.get("ASR_BEAM", "5"))
THREADS = int(os.environ.get("ASR_THREADS", "8"))

# 留一份原始音频，出问题时能拿真录音回放、换参数重试，而不是靠猜
SAVE_DIR = os.environ.get("ASR_SAVE_DIR", "")
SAVE_KEEP = int(os.environ.get("ASR_SAVE_KEEP", "30"))

# 模型目录依次找：显式指定的 → 脚本旁边的 models/ → ~/apps/voice-asr/models。
# 模型 1.5G，绝不能让它悄悄改成在线下载：国内连 HF 基本是不通的，
# 那样只会卡很久然后报一句看不懂的 SSL 错误。
MODEL_ROOTS = [
    Path(os.environ["ASR_MODEL_DIR"]) if os.environ.get("ASR_MODEL_DIR") else None,
    ROOT / "models",
    Path.home() / "apps" / "voice-asr" / "models",
]

# 中文加标点和书面化，靠 initial_prompt 引导，比后处理靠谱。
# 末尾那串是这台机器上高频出现的词：提示词会把解码往这些词上偏，
# "上传/论文/白皮书"这类被漏字、被同音替换的情况能少很多。
PROMPT = os.environ.get(
    "ASR_PROMPT",
    "以下是普通话的句子，请加标点，使用简体中文。"
    "常用词：资料库、论文、白皮书、行业标准、零信任、向量检索、上传、下载、文档、摘要。",
)

_model: WhisperModel | None = None
_lock = threading.Lock()


def _resolve() -> str:
    """找到本地模型目录。找不到就明确报错，不要联网。"""
    raw = MODEL_NAME
    if os.sep in raw or raw.startswith("~"):
        path = Path(raw).expanduser()
        if (path / "model.bin").exists():
            return str(path)

    tried = []
    for root in MODEL_ROOTS:
        if root is None:
            continue
        candidate = root / MODEL_NAME
        tried.append(str(candidate))
        if (candidate / "model.bin").exists():
            return str(candidate)

    raise RuntimeError(
        f"没找到本地模型 {MODEL_NAME}。找过这些位置：\n  "
        + "\n  ".join(tried)
        + "\n下载（国内可用镜像）：\n"
        "  bash scripts/fetch_voice_model.sh"
    )


def load_model() -> WhisperModel:
    global _model
    if _model is not None:
        return _model

    path = _resolve()
    attempts = [(DEVICE, COMPUTE)]
    if DEVICE != "cpu":
        attempts.append(("cpu", "float32"))

    last: Exception | None = None
    for device, compute in attempts:
        started = time.time()
        try:
            model = WhisperModel(
                path, device=device, compute_type=compute, cpu_threads=THREADS
            )
            # 预热：第一次推理要建内核，空跑 1 秒静音把它吃掉，
            # 顺便把"后端不可用"这种问题在启动时就暴露出来，而不是留给第一个用户。
            _transcribe(model, np.zeros(SAMPLE_RATE, dtype=np.float32))
        except Exception as exc:  # noqa: BLE001
            last = exc
            print(f"[asr] {device}/{compute} 不可用：{type(exc).__name__}: {exc}", flush=True)
            continue
        _model = model
        print(
            f"[asr] 模型已加载 {MODEL_NAME} ({device}/{compute}, {THREADS} 线程, beam={BEAM}) "
            f"{time.time() - started:.1f}s",
            flush=True,
        )
        return _model

    raise RuntimeError(f"模型 {MODEL_NAME} 加载失败：{last}")


def _resample(pcm: np.ndarray, rate: int) -> np.ndarray:
    """非 16k 的音源先做个简单重采样。语音够用了，不值得为它引 scipy。"""
    if rate == SAMPLE_RATE:
        return pcm
    if rate % SAMPLE_RATE == 0:
        # 48k/32k 这类整数倍，先平均做抗混叠再抽取，比直接抽样干净
        factor = rate // SAMPLE_RATE
        usable = len(pcm) - len(pcm) % factor
        return pcm[:usable].reshape(-1, factor).mean(axis=1)
    duration = len(pcm) / rate
    target = int(duration * SAMPLE_RATE)
    src_idx = np.linspace(0, len(pcm) - 1, target)
    return np.interp(src_idx, np.arange(len(pcm)), pcm)


def decode_wav(body: bytes) -> np.ndarray:
    """WAV → float32 单声道 16k。浏览器那边直接录的就是这种。"""
    with wave.open(io.BytesIO(body), "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if width != 2:
        raise ValueError(f"只支持 16-bit PCM，收到 {width * 8}-bit")

    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1)
    return _resample(pcm, rate)


_HALF_TO_FULL = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；"}


def _zh_punct(text: str) -> str:
    """whisper 中文常输出半角标点（"零信任,架构?"）。界面上看很别扭，转成全角。

    只在中日韩文本里转，英文句子和 "1,234" 这种不动。
    """
    if not text or not any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text
    out: list[str] = []
    for i, ch in enumerate(text):
        if ch in _HALF_TO_FULL:
            prev = text[i - 1] if i else ""
            nxt = text[i + 1] if i + 1 < len(text) else ""
            if ch == "," and prev.isdigit() and nxt.isdigit():
                out.append(ch)
                continue
            out.append(_HALF_TO_FULL[ch])
        else:
            out.append(ch)
    return "".join(out)


def _transcribe(model: WhisperModel, pcm: np.ndarray) -> tuple[str, str, float, float]:
    segments, info = model.transcribe(
        pcm,
        language=LANGUAGE,
        beam_size=BEAM,
        initial_prompt=PROMPT,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 400},
        condition_on_previous_text=False,
        no_speech_threshold=0.6,
        # 不能写死 temperature=0：那样等于关掉 whisper 的自带兜底。
        # 解码质量差的时候（压缩比高、平均对数概率低）它会自动调高温度重试，
        # 这是"掉字、重复、乱码"的标准解法。
        temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
        compression_ratio_threshold=2.4,
        log_prob_threshold=-1.0,
    )
    pieces: list[str] = []
    logprobs: list[float] = []
    for seg in segments:
        pieces.append(seg.text.strip())
        logprobs.append(float(getattr(seg, "avg_logprob", 0.0) or 0.0))
    text = "".join(pieces)
    confidence = sum(logprobs) / len(logprobs) if logprobs else 0.0
    return _zh_punct(text.strip()), info.language, float(info.language_probability), confidence


def transcribe(body: bytes) -> dict:
    pcm = decode_wav(body)
    seconds = len(pcm) / SAMPLE_RATE
    if seconds < 0.2:
        return {"text": "", "seconds": round(seconds, 2), "ms": 0, "empty": True}

    # 说话人离麦克风远、或者系统增益偏低时，波形很小，whisper 在这种输入上
    # 掉字很厉害（"上传"被吞就是典型）。峰值低就整体拉一下，最多 4 倍，
    # 免得把底噪一起放大。
    peak = float(np.abs(pcm).max()) if pcm.size else 0.0
    gain = 1.0
    if 0.001 < peak < 0.2:
        gain = min(4.0, 0.9 / peak)
        pcm = pcm * gain

    started = time.time()
    with _lock:
        text, lang, prob, conf = _transcribe(load_model(), pcm)

    return {
        "text": text,
        "seconds": round(seconds, 2),
        "ms": int((time.time() - started) * 1000),
        "lang": lang,
        "probability": round(prob, 3),
        "confidence": round(conf, 3),
        "gain": round(gain, 2),
        "peak": round(peak, 3),
    }


def _silence() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"\x00\x00" * SAMPLE_RATE)
    return buf.getvalue()


# ---------------- 朗读 ----------------
# 用 macOS 自带的 say 而不是浏览器 speechSynthesis：kiosk 里浏览器
# 能不能拿到系统音色、第一次 speak 会不会吞字，都是玄学；say 是确定性的。
SAY = shutil.which("say")
_voices: list[dict] | None = None


def list_voices() -> list[dict]:
    global _voices
    if _voices is not None:
        return _voices
    if not SAY:
        _voices = []
        return _voices
    out = subprocess.run(
        [SAY, "-v", "?"], capture_output=True, text=True, timeout=20
    ).stdout
    voices = []
    for line in out.splitlines():
        # 格式："Tingting            zh_CN    # 你好，我叫婷婷。"
        m = re.match(r"^(.+?)\s{2,}(\S+)\s+#\s*(.*)$", line)
        if not m:
            continue
        voices.append(
            {
                "name": m.group(1).strip(),
                "lang": m.group(2).strip(),
                "sample": m.group(3).strip(),
            }
        )
    _voices = voices
    return voices


def synthesize(text: str, voice: str = "", rate: int = 0) -> bytes:
    if not SAY:
        raise RuntimeError("这台机器没有 say 命令（不是 macOS？）")
    text = text.strip()[:MAX_TTS_CHARS]
    if not text:
        raise ValueError("空文本")

    with tempfile.TemporaryDirectory() as tmp:
        txt = Path(tmp) / "say.txt"
        wav = Path(tmp) / "say.wav"
        txt.write_text(text, encoding="utf-8")
        cmd = [SAY, "--file-format=WAVE", "--data-format=LEI16@22050", "-o", str(wav)]
        if voice:
            cmd += ["-v", voice]
        if rate:
            cmd += ["-r", str(int(rate))]
        cmd += ["-f", str(txt)]

        proc = subprocess.run(cmd, capture_output=True, timeout=90)
        if proc.returncode != 0 or not wav.exists():
            raise RuntimeError(
                "say 合成失败：" + proc.stderr.decode("utf-8", "replace")[:200]
            )
        return wav.read_bytes()


def _save_clip(body: bytes) -> None:
    """把这次送来的音频留一份，只留最近 SAVE_KEEP 个。"""
    if not SAVE_DIR:
        return
    try:
        folder = Path(SAVE_DIR).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (folder / f"{stamp}-{int(time.time() * 1000) % 1000:03d}.wav").write_bytes(body)
        clips = sorted(folder.glob("*.wav"))
        for old in clips[:-SAVE_KEEP]:
            old.unlink()
    except Exception as exc:  # noqa: BLE001  留档失败不能影响识别
        print(f"[asr] 存档失败：{exc!r}", flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "PAVoice/1.0"

    def _json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            self._json(
                200,
                {
                    "ok": True,
                    "model": MODEL_NAME,
                    "loaded": _model is not None,
                    "device": DEVICE,
                    "compute": COMPUTE,
                    "beam": BEAM,
                    "language": LANGUAGE,
                    "tts": bool(SAY),
                },
            )
        elif self.path.startswith("/voices"):
            zh = [v for v in list_voices() if v["lang"].startswith("zh")]
            self._json(200, {"voices": list_voices(), "chinese": len(zh)})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.startswith("/asr"):
            self._handle_asr()
        elif self.path.startswith("/tts"):
            self._handle_tts()
        else:
            self._json(404, {"error": "not found"})

    def _handle_tts(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "请求体不是合法 JSON"})
            return

        text = str(payload.get("text") or "")
        voice = str(payload.get("voice") or "")
        rate = payload.get("rate") or 0
        try:
            started = time.time()
            audio = synthesize(text, voice, int(rate))
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            print(f"[tts] 失败：{exc!r}", flush=True)
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(audio)))
        self.end_headers()
        self.wfile.write(audio)
        print(
            f"[tts] {len(text)} 字 → {len(audio) // 1024}KB  {(time.time() - started) * 1000:.0f}ms",
            flush=True,
        )

    def _handle_asr(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json(400, {"error": "空的请求体"})
            return
        if length > MAX_BYTES:
            self._json(413, {"error": f"音频太大（{length} 字节，上限 {MAX_BYTES}）"})
            return

        started = time.time()
        body = self.rfile.read(length)
        _save_clip(body)
        try:
            result = transcribe(body)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except Exception as exc:  # 识别失败要让调用方看到原因，不能静默
            print(f"[asr] 失败：{exc!r}", flush=True)
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return

        result["total_ms"] = int((time.time() - started) * 1000)
        print(
            f"[asr] {result['seconds']}s 峰值{result.get('peak')} 增益{result.get('gain')} "
            f"置信{result.get('confidence')} → {result['ms']}ms「{result['text'][:60]}」",
            flush=True,
        )
        self._json(200, result)

    def log_message(self, fmt: str, *args) -> None:  # 默认日志太吵
        pass


def main() -> None:
    host = os.environ.get("ASR_HOST", "127.0.0.1")
    port = int(os.environ.get("ASR_PORT", "8081"))

    try:
        load_model()
    except RuntimeError as exc:
        print(f"[asr] 启动失败：{exc}", flush=True)
        raise SystemExit(1)
    # 预热：第一次编码要建一次内核，空跑 1 秒静音，把冷启动吃掉
    try:
        transcribe(_silence())
        print("[asr] 预热完成", flush=True)
    except Exception as exc:
        print(f"[asr] 预热失败（不影响使用）：{exc!r}", flush=True)

    server = ThreadingHTTPServer((host, port), Handler)
    print(f"[asr] 监听 http://{host}:{port}  模型={MODEL_NAME}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[asr] 退出", flush=True)
        server.server_close()


def _silence() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"\x00\x00" * SAMPLE_RATE)
    return buf.getvalue()


if __name__ == "__main__":
    sys.exit(main())
