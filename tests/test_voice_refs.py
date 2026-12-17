"""音色参考取样（`core/voiceref`）：从**用户录的角色语音**里切出一段合规样本。

产品规则（用户裁定）：只有用户输入过音频才发 `reference_audio`；没录音的角色一个都不发。
所以本模块的来源只有 `audio/voice_{cid}.wav` —— 曾经"没录音就从配音母带切一段机造嗓"
那条路已整体删除（它给角色发明了一把用户没要过的嗓子，还把"有参考 vs 无参考"的
对照污染成"两边都有参考"，见 INTEGRATION 2026-11-22 一节）。

官方硬限制（不是实现偏好）：`reference_audio` **≤5 段且总时长 ≤15 秒**、
单文件 ≤15MB —— 超了服务端 400，而报文只说"参数非法"，所以发之前必须自查。
"""

from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest

from fastvideo4.core import voiceref
from fastvideo4.core.scenegroup import VOICE_REF_SEC
from fastvideo4.core.storage import RunStorage
from fastvideo4.core.voiceref import (
    MIN_USER_VOICE_SEC,
    USER_SAMPLE_CAP_SEC,
    build_voice_refs,
    trim_wav,
    user_voice_rel,
    user_voices,
    within_budget,
)


@pytest.fixture
def storage(tmp_path):
    st = RunStorage("vr_run", root=tmp_path / "out")
    (st.root / "events.jsonl").write_text("", encoding="utf-8")
    return st


def _rec(st: RunStorage, cid: str, seconds: float) -> Path:
    p = st.path("audio", f"voice_{cid}.wav")
    p.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    return p


# ─────────────────────── 裁剪本身 ───────────────────────
async def test_trim_caps_at_budget_and_keeps_playable_wav(tmp_path):
    src = tmp_path / "long.wav"
    with wave.open(str(src), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * 9.0))
    out = trim_wav(src, tmp_path / "ref.wav", VOICE_REF_SEC)
    assert out is not None and out.exists()
    assert voiceref.wav_duration(out) <= VOICE_REF_SEC + 0.05
    assert out.stat().st_size > 1024


def test_trim_missing_source_returns_none(tmp_path):
    assert trim_wav(tmp_path / "nope.wav", tmp_path / "o.wav", 4.0) is None


# ─────────────────────── 取材与血缘 ───────────────────────
def test_build_voice_refs_writes_samples_and_records_lineage(storage):
    _rec(storage, "c1", 6.0)
    got, skipped = build_voice_refs(storage, ("c1",))
    assert skipped == [] and "c1" in got, skipped
    rel = "audio/_voiceref_c1.wav"
    assert Path(got["c1"]).name == "_voiceref_c1.wav"
    # 血缘上游必须是那段**录音**（写绝对路径的话 dependents_of 匹配不上，作废链就断了）
    assert storage.upstream_of(rel) == [user_voice_rel("c1")]
    assert voiceref.ref_kind(storage, "c1") == "record"


def test_characters_without_a_recording_are_reported(storage):
    """没录音 ⇒ 不发、且**给下一步**（去角色页录一段），而不是静默给一把机造嗓。"""
    got, skipped = build_voice_refs(storage, ("c1", "c2"))
    assert got == {}
    assert len(skipped) == 2 and all("角色页" in s or "按住说话" in s for s in skipped), skipped
    assert not (storage.root / "audio" / "_voiceref_c1.wav").exists()


def test_too_short_recording_is_skipped_not_sent(storage):
    dur = MIN_USER_VOICE_SEC / 2
    _rec(storage, "c1", seconds=dur)
    got, skipped = build_voice_refs(storage, ("c1",))
    assert got == {}
    assert any("重录" in s for s in skipped), skipped


def test_second_call_reuses_the_sample_without_recutting(storage):
    """同一段录音第二次取材必须复用：重注册/重切都无意义，且反复改 stale 会误导作废。"""
    _rec(storage, "c1", 6.0)
    a, _ = build_voice_refs(storage, ("c1",))
    b, _ = build_voice_refs(storage, ("c1",))
    assert a == b
    assert voiceref.sample_sec(b["c1"]) == voiceref.sample_sec(a["c1"])


def test_discovery_reads_the_audio_dir(storage):
    assert user_voices(storage) == {}
    _rec(storage, "c1", 3.0)
    _rec(storage, "c7", 4.0)
    assert set(user_voices(storage)) == {"c1", "c7"}


# ─────────────────────── 官方预算自查 ───────────────────────
def test_budget_guard_rejects_over_limit(tmp_path):
    def wav(p: Path, sec: float) -> str:
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * int(16000 * sec))
        return str(p)

    ok = {f"c{i}": wav(tmp_path / f"ok{i}.wav", 2.0) for i in range(5)}
    assert within_budget(ok)
    over_total = {f"c{i}": wav(tmp_path / f"hi{i}.wav", 4.0) for i in range(5)}
    assert not within_budget(over_total), "5×4s=20s 必须被本地拦下（服务端只会说参数非法）"
    over_segs = dict(over_total, c6=wav(tmp_path / "c6.wav", 1.0))
    assert not within_budget(over_segs)


def test_per_person_length_tracks_the_headcount(storage):
    """人少用满预算、人多自动缩 —— 两端都不丢人（USER_SAMPLE_CAP_SEC 只是天花板）。"""
    for n, expect_min in ((2, 4.0), (5, 2.5)):
        for i in range(1, n + 1):
            _rec(storage, f"c{i}", 9.0)
        got, skipped = build_voice_refs(storage, tuple(f"c{i}" for i in range(1, n + 1)))
        assert skipped == [], (n, skipped)
        lens = [voiceref.sample_sec(p) for p in got.values()]
        assert min(lens) >= expect_min, (n, lens)
        assert max(lens) <= USER_SAMPLE_CAP_SEC + 0.05, (n, lens)
        assert within_budget(got), (n, lens)


def test_empty_inputs_are_harmless(storage):
    assert build_voice_refs(storage, ()) == ({}, [])
    assert voiceref.total_seconds({}) == 0.0
    assert json.loads(json.dumps({"ok": True}))["ok"] is True
