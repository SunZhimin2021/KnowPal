#!/usr/bin/env python3
"""在一段录音上对比几种解码配置，看清到底是"模型不够大"还是"参数不合适"。

    python scripts/asr_compare.py ~/apps/voice-asr/clips/xxx.wav
    python scripts/asr_compare.py clip.wav --models ~/apps/voice-asr/models

识别不准的时候，别靠调参碰运气：同一段音频跑一遍，看哪种配置给出的
文本最长、置信度最高，再决定换模型还是改参数。
"""
from __future__ import annotations

import argparse
import time
import wave
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel

PROMPT = (
    "以下是普通话的句子，请加标点，使用简体中文。"
    "常用词：资料库、论文、白皮书、行业标准、零信任、向量检索、上传、下载、文档、摘要。"
)


def load_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as wf:
        channels, width, rate = wf.getnchannels(), wf.getsampwidth(), wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if width != 2:
        raise SystemExit(f"只支持 16-bit PCM，收到 {width * 8}-bit")
    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1)
    if rate != 16000:
        factor = rate // 16000 if rate % 16000 == 0 else 0
        if factor:
            usable = len(pcm) - len(pcm) % factor
            pcm = pcm[:usable].reshape(-1, factor).mean(axis=1)
        else:
            target = int(len(pcm) / rate * 16000)
            pcm = np.interp(np.linspace(0, len(pcm) - 1, target), np.arange(len(pcm)), pcm)
    return pcm, 16000


def run(model: WhisperModel, pcm: np.ndarray, **kw) -> tuple[str, float, int]:
    started = time.time()
    segments, _ = model.transcribe(pcm, language="zh", **kw)
    pieces, logprobs = [], []
    for seg in segments:
        pieces.append(seg.text.strip())
        logprobs.append(float(getattr(seg, "avg_logprob", 0.0) or 0.0))
    text = "".join(pieces).strip()
    conf = sum(logprobs) / len(logprobs) if logprobs else 0.0
    return text, conf, int((time.time() - started) * 1000)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("clip")
    ap.add_argument("--models", default=str(Path.home() / "apps/voice-asr/models"))
    args = ap.parse_args()

    clip = Path(args.clip).expanduser()
    models = Path(args.models).expanduser()
    pcm, _ = load_wav(clip)
    peak = float(np.abs(pcm).max())
    print(f"音频 {clip.name}  {len(pcm)/16000:.2f}s  峰值 {peak:.3f}")
    if 0.001 < peak < 0.2:
        gain = min(4.0, 0.9 / peak)
        pcm = pcm * gain
        print(f"峰值偏低，整体放大 {gain:.2f} 倍")
    print()

    plan = [
        ("turbo beam5 +VAD +提示词", "large-v3-turbo", dict(
            beam_size=5, initial_prompt=PROMPT, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            condition_on_previous_text=False,
            temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0])),
        ("turbo beam5 无VAD", "large-v3-turbo", dict(
            beam_size=5, initial_prompt=PROMPT, vad_filter=False,
            condition_on_previous_text=False,
            temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0])),
        ("turbo beam5 无提示词", "large-v3-turbo", dict(
            beam_size=5, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            condition_on_previous_text=False,
            temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0])),
        ("turbo beam10", "large-v3-turbo", dict(
            beam_size=10, initial_prompt=PROMPT, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            condition_on_previous_text=False,
            temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0])),
    ]
    if (models / "large-v3" / "model.bin").exists():
        plan.append(("large-v3 beam5", "large-v3", dict(
            beam_size=5, initial_prompt=PROMPT, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            condition_on_previous_text=False,
            temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0])))
    else:
        print("（没找到 large-v3 模型，跳过对比；下它：bash scripts/fetch_voice_model.sh ~/apps/voice-asr/models large-v3）\n")

    cache: dict[str, WhisperModel] = {}
    for label, name, kw in plan:
        path = models / name
        if not (path / "model.bin").exists():
            print(f"{label:26s} 跳过（没有 {path}）")
            continue
        if name not in cache:
            cache[name] = WhisperModel(str(path), device="mps", compute_type="float32", cpu_threads=8)
        try:
            text, conf, ms = run(cache[name], pcm, **kw)
        except Exception as exc:  # noqa: BLE001
            print(f"{label:26s} 失败 {type(exc).__name__}: {exc}")
            continue
        print(f"{label:26s} {ms:5d}ms 置信{conf:6.3f}  {text}")


if __name__ == "__main__":
    main()
