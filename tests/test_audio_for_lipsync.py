"""对白音频的质量回归。

守三件事：① 多句拼接（`concat_wavs`）—— m7 在"镜头没被场景片段覆盖"时用它把该镜各句
母带拼成一条对白音轨叠进画面，拼接必须不多不少、不改动母带本身；② 情绪韵律（全平=AI 感）
要映射到 TTS 参数；③ 两条架构性质：双人对白默认不喂单音轨口型（错口型比无口型更糟）、
fallback 通道不吃 .env 覆盖（否则换道等于原地重试）。

（原来还测 `_shot_wav` 的句间换气与响度归一 —— 那是"把我们的 TTS 母带当驱动音频喂口型
模型"的 A/B 链，已随换轨机制于 2026-11-25 下线；`concat_wavs` 的 `gap_sec` 现在生产侧
不再传值，保留为工具函数的可选行为。）
"""

from __future__ import annotations

import wave
from pathlib import Path

from fastvideo4.providers.base import Capability
from fastvideo4.providers.factory import make_fallback
from fastvideo4.utils.audio import concat_wavs, wav_duration


def _wav(path: Path, sec: float = 0.2, rate: int = 44100) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * sec))
    return path


def test_concat_inserts_breathing_gap(tmp_path):
    a = _wav(tmp_path / "a.wav")
    b = _wav(tmp_path / "b.wav")
    out = concat_wavs([a, b], tmp_path / "out.wav", gap_sec=0.25)
    dur = wav_duration(out)
    assert 0.6 < dur < 0.7, f"0.2+0.25+0.2 ≈ 0.65，实际 {dur}"
    tight = concat_wavs([a, b], tmp_path / "tight.wav")
    assert abs(wav_duration(tight) - 0.4) < 0.02  # 不传 gap 时行为不变


def test_concat_does_not_touch_the_master_wavs(tmp_path):
    """拼接只产新文件：母带 `line_*.wav` 是配音的记账对象，被就地改掉就对不上账。"""
    a = _wav(tmp_path / "line_s1_0.wav")
    b = _wav(tmp_path / "line_s1_1.wav")
    before = (a.read_bytes(), b.read_bytes())
    out = concat_wavs([a, b], tmp_path / "merged.wav")
    assert out.exists() and out.name == "merged.wav"
    assert abs(wav_duration(out) - 0.4) < 0.02
    assert (a.read_bytes(), b.read_bytes()) == before


def test_edge_tts_emotion_maps_to_prosody(tmp_path, monkeypatch):
    """emotion 不再被丢弃：angry 应带提速+升调进入 Communicate。

    音调幅度按 (乘子-1)×40 折算成整数 Hz，所以断言**跟着表走**而不是写死数字
    —— 写死过一次，改表时测试红了一遍却没人知道哪个才是对的。
    """
    import asyncio
    import sys
    import types

    captured: dict = {}

    class FakeCommunicate:
        def __init__(self, text, voice, rate="+0%", pitch="+0Hz", **kw):
            captured.update(rate=rate, pitch=pitch, voice=voice)

        async def save(self, path):
            Path(path).write_bytes(b"fake-mp3")

    stub = types.ModuleType("edge_tts")
    stub.Communicate = FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", stub)

    # 绕过真 ffmpeg：把 mp3→wav 的转换替换成直接造 wav
    import fastvideo4.utils.ffmpeg as ff

    def fake_run(args, **kw):
        _wav(Path(args[-1]))
        return None

    monkeypatch.setattr(ff, "run_ffmpeg", fake_run)

    from fastvideo4.providers.edge_tts import EdgeTTSProvider

    dest = tmp_path / "line.wav"
    asyncio.run(
        EdgeTTSProvider().synthesize(
            "测试台词", voice="zh-CN-YunxiNeural", emotion="angry", dest=dest
        )
    )
    from fastvideo4.providers.edge_tts import edge_prosody

    # 断言跟着表走，不写死数字：写死过一次，改表时测试全红却没人知道哪个才是对的
    assert (captured["rate"], captured["pitch"]) == edge_prosody("angry")
    assert captured["rate"] != "+0%" and captured["pitch"] != "+0Hz", "angry 必须提速升调"
    assert int(captured["rate"].rstrip("%")) > 0 and int(captured["pitch"].rstrip("Hz")) > 0


def test_fallback_provider_ignores_env_override(cfg):
    """.env/run 的能力级模型覆盖不能污染兜底通道：否则主备同一个模型，换道等于原地重试。

    原先这条挂在口型上（主 = wan2.7 driving_audio、备 = wan2.2-s2v，两条链 2026-11-04 已删，
    口型现在根本没有兜底通道）；性质本身与通道无关，所以搬到仍在用的 t2i 兜底上继续守：
    `make_fallback` 走的是 `overrides={}`，兜底只能拿 yaml 里它自己那个模型名。
    """
    from fastvideo4.core.config import ProviderRouting

    cfg.fake = False  # make_fallback 在 fake 模式下恒返回 None（Fake 全家桶不需要兜底）
    cfg.routing["t2i"] = ProviderRouting(default="dashscope_wan27_image", fallback="dashscope_t2i")
    cfg.model_overrides["t2i"] = "qwen-image-3.0"
    cfg.dashscope_api_key = "sk-test"
    fb = make_fallback(Capability.T2I, cfg)
    assert fb is not None
    # 关键性质：兜底模型 ≠ .env 覆盖值（否则主备同一个未开通的模型，换道等于原地重试）
    assert fb.model != "qwen-image-3.0", f"兜底被 .env 污染: {fb.model}"
    # 主通道那边则**必须**尊重 .env 覆盖 —— 两边不是一条规则，别改成一个一个不改
    assert cfg.model_for("t2i", "dashscope_t2i27", "wan2.7-image") == "qwen-image-3.0"
