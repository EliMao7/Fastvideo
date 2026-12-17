"""音频工具：时长测量与拼接（纯标准库，无额外依赖）。"""

from __future__ import annotations

import wave
from pathlib import Path


def wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate() or 16000)
    except Exception:
        from fastvideo4.utils.ffmpeg import probe_duration

        return probe_duration(path)


def concat_wavs(paths: list[Path], out: Path, gap_sec: float = 0.0) -> Path:
    """同规格 WAV 顺序拼接，句间可插静音。

    gap 的必要性：多句对白零间隔拼接听起来像抢话，口型模型也会被不间断语音
    驱动得过于紧绷；0.2-0.3s 的换气间隔接近真人对话节奏。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    if not paths:
        raise ValueError("no wavs to concat")
    with wave.open(str(paths[0]), "rb") as first:
        params = first.getparams()
    silence = b""
    n_silence = 0
    if gap_sec > 0:
        n_silence = int(params.framerate * gap_sec)
        silence = b"\x00" * (n_silence * params.nchannels * params.sampwidth)
    with wave.open(str(out), "wb") as w:
        w.setparams(params)
        for i, p in enumerate(paths):
            if i and n_silence:
                w.writeframes(silence)
            with wave.open(str(p), "rb") as r:
                w.writeframes(r.readframes(r.getnframes()))
    return out


# `normalize_wav`（对白响度归一到 -16 LUFS）已于 2026-11-25 删除：它唯一的生产调用方是
# m6 的 `_shot_wav` —— 那条"把我们的 TTS 母带当驱动音频喂给口型模型"的 A/B 链，
# 已随换轨机制一起下线（C 链没有驱动音频，口型是模型对着自己发声画的）。
# 成片侧的响度归一在 `ffmpeg.final_master` 里做（loudnorm 两 pass linear），不经这里。
