"""音色参考的**预算与作废**判据（`core/voiceref`）—— 来源只有一个：用户在角色页录的音。

规则的两端都是钱：
- 官方 `reference_audio` **≤5 段且总 ≤15 秒**，超了服务端直接 400，报文只说"参数非法"，
  用户看到的是"点了生成没反应"（run_20261016_185252 实测五个组全部被本地守卫拦下）；
- 但"为了合规把人丢掉"更糟：那个角色这次完全没有音色参考，表现是跨场景换嗓子，
  比样本短一点难归因得多。所以判据是**先按人数分预算，一段都不丢**，
  只有真超过 5 段名额才截尾并落台账。

另两条同样以"别花冤枉钱"为准：预算收紧导致的重切**不作废**已付费片段；
而来源（录音）真的变了则**必须**作废 —— 锁的嗓子变了，旧片段里的声音就对不上新样本。
"""

from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_board_api import _mk_run

import fastvideo4.app.api as api_mod
from fastvideo4.core import voiceref
from fastvideo4.core.config import load_config
from fastvideo4.core.scenegroup import MAX_REF_AUDIO_TOTAL_SEC, MAX_REF_AUDIOS, group_scenes
from fastvideo4.core.schema import BaseInfo, DialogueLine, Scene, Script, Shot, ShotType
from fastvideo4.core.storage import RunStorage
from fastvideo4.modules.m4_scene import plan_inputs

RUN = "run_20260101_000098"


def _rec(storage: RunStorage, cid: str, seconds: float) -> Path:
    """一条角色语音（`audio/voice_{cid}.wav`）—— 现在这是参考音频的唯一来源。"""
    p = storage.path("audio", f"voice_{cid}.wav")
    p.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    return p


def _script(n_speakers: int) -> Script:
    chars = [
        {
            "character_id": f"c{i}",
            "name": f"角{i}",
            "appearance": "白衣",  # type: ignore[list-item]
            "gender": "male",
            "age_band": "adult",
        }
        for i in range(1, n_speakers + 2)  # 多一个"只入画不说话"的人
    ]
    shot = Shot(
        shot_id="s1_01",
        scene_id="s1",
        type=ShotType.DIALOGUE,
        duration_sec=20.0,
        action="众人围坐",
        characters=[c["character_id"] for c in chars],
        dialogues=[
            DialogueLine(character_id=f"c{i}", text=f"第{i}句话", emotion="calm")
            for i in range(1, n_speakers + 1)
        ],
    )
    return Script(
        base_info=BaseInfo(topic="音色预算", target_duration_sec=30),
        characters=chars,
        scenes=[
            Scene(scene_id="s1", title="围坐", location="屋里", time_of_day="日", shots=[shot])
        ],
    )


def _recordings(storage: RunStorage, script: Script, seconds: float = 6.0) -> list[str]:
    """给所有说话人都录一段音，返回他们的 id。"""
    spk = [d.character_id for d in script.all_shots()[0].dialogues]
    for cid in spk:
        _rec(storage, cid, seconds)
    return spk


@pytest.fixture
def storage(outdir):
    root = outdir / RUN
    for d in ("assets", "storyboard", "clips", "audio", "talk", "final"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "events.jsonl").write_text("", encoding="utf-8")
    (root / "run_meta.json").write_text(
        json.dumps(
            {"run_id": RUN, "fake": True, "resolution_tier": "720P", "budget_limit_cny": 100.0}
        ),
        encoding="utf-8",
    )
    return RunStorage(RUN, root=outdir)


# ─────────────────────── ① 预算：先切短，别丢人 ───────────────────────
def test_five_speakers_all_get_a_voice_ref_within_budget(storage):
    """5 个说话人：官方最多 5 段、总 ≤15 秒 → 每人切短到 ~2.9s，一个都不丢。"""
    script = _script(5)
    spk = _recordings(storage, script)
    got, skipped = voiceref.build_voice_refs(storage, spk)
    assert len(got) == MAX_REF_AUDIOS == 5, (got, skipped)
    assert voiceref.total_seconds(got) <= MAX_REF_AUDIO_TOTAL_SEC
    assert voiceref.within_budget(got)
    assert skipped == [], skipped
    for p in got.values():
        assert voiceref.wav_duration(Path(p)) >= 1.5, "短到抓不住音色就没意义"


def test_stale_long_samples_are_recut_when_the_budget_shrinks(storage):
    """盘上已有长样本、但这一组说话人变多 → 必须**重切**，不能沿用它把总时长顶穿。

    沿用旧长度的话，兜底逻辑只能丢掉一个说话人的音色参考（白白少锁一个角色）。
    重切一次后长度达标，下一轮仍走复用，不会形成"每跑一次作废一次"的死循环。
    """
    script3 = _script(3)
    spk3 = _recordings(storage, script3, seconds=9.0)
    first, _ = voiceref.build_voice_refs(storage, spk3)
    share3 = min(voiceref.USER_SAMPLE_CAP_SEC, (MAX_REF_AUDIO_TOTAL_SEC - 0.5) / 3)
    assert all(abs(voiceref.wav_duration(Path(p)) - share3) < 0.2 for p in first.values())

    script5 = _script(5)
    spk5 = _recordings(storage, script5, seconds=9.0)  # 新来的 c4/c5 也得有录音
    got5, skipped5 = voiceref.build_voice_refs(storage, spk5)
    assert len(got5) == 5 and skipped5 == [], (got5, skipped5)
    lens = [voiceref.wav_duration(Path(p)) for p in got5.values()]
    assert max(lens) < 3.5, f"该重切的没重切：{lens}"
    assert voiceref.within_budget(got5)


def test_budget_retrim_does_not_invalidate_paid_clips(storage):
    """只是按预算切短（录音没变）→ 不作废已付费的场景片段。

    实测事故（run_20261016_185252）：一次重切把 3 段已付费片段全标 stale，
    用户点一次「开始生成」就把它们重买了一遍。
    """
    script = _script(5)
    spk = _recordings(storage, script, seconds=9.0)
    clip = storage.path("clips", "scene_s1.mp4")
    clip.write_bytes(b"paid")
    got, _ = voiceref.build_voice_refs(storage, spk)
    storage.record_lineage("clips/scene_s1.mp4", [f"audio/_voiceref_{c}.wav" for c in got])
    storage.clear_stale("clips/scene_s1.mp4")

    # 说话人变多 → 每段从 4.8s 压到 2.9s，但录音一个字节没变
    script5 = _script(5)
    spk5 = [d.character_id for d in script5.all_shots()[0].dialogues]
    got5, skipped5 = voiceref.build_voice_refs(storage, spk5)
    assert len(got5) == 5 and voiceref.within_budget(got5), (got5, skipped5)
    assert max(voiceref.wav_duration(Path(p)) for p in got5.values()) < 3.5, "确实重切了"
    assert not storage.is_stale("clips/scene_s1.mp4"), (
        "只是窗口变短就作废下游 ⇒ 用户点一次「开始生成」就把已买的片段重买一遍"
    )
    assert clip.read_bytes() == b"paid"


def test_source_change_still_invalidates_clips(storage):
    """录音真的换了 → 必须作废消费过旧样本的场景片段，否则成片里是旧嗓子。"""
    script = _script(3)
    spk = _recordings(storage, script, seconds=6.0)
    clip = storage.path("clips", "scene_s1.mp4")
    clip.write_bytes(b"paid")
    got, _ = voiceref.build_voice_refs(storage, spk)
    storage.record_lineage("clips/scene_s1.mp4", [f"audio/_voiceref_{c}.wav" for c in got])
    storage.clear_stale("clips/scene_s1.mp4")
    assert not storage.is_stale("clips/scene_s1.mp4")

    _rec(storage, spk[0], seconds=8.0)  # 重录：内容与大小都变
    voiceref.build_voice_refs(storage, spk)
    assert storage.is_stale("clips/scene_s1.mp4"), "换了录音却不作废，成片继续用旧嗓子"


def test_more_than_five_speakers_drops_the_tail_with_a_note(storage):
    """超过 5 段官方名额：截尾，并把"谁没被发出去"写进说明（调用方落降级台账）。"""
    script = _script(7)
    spk = _recordings(storage, script)
    got, skipped = voiceref.build_voice_refs(storage, spk)
    assert len(got) == MAX_REF_AUDIOS
    assert voiceref.within_budget(got)
    assert any("段数上限" in s for s in skipped), skipped
    assert any(f"c{i}" in s for s in skipped for i in (6, 7)), skipped


def test_few_speakers_use_the_full_budget_share(storage):
    """人少时**用满官方预算**，而不是死守 4 秒。"""
    script = _script(2)
    spk = _recordings(storage, script, seconds=9.0)
    got, skipped = voiceref.build_voice_refs(storage, spk)
    assert skipped == [] and len(got) == 2, skipped
    lens = [voiceref.wav_duration(Path(p)) for p in got.values()]
    assert min(lens) > 4.0, f"两人时预算允许 ~7s，却只切了 {lens}"
    assert all(sec <= voiceref.USER_SAMPLE_CAP_SEC + 0.05 for sec in lens), lens
    assert voiceref.within_budget(got)


# ─────────────────────── ② 只给说话人发音色 ───────────────────────
def _plan(storage, script):
    from fastvideo4.core.assets import load_assets

    cfg = load_config(dotenv_path="none.env")
    g = group_scenes(script)[0]
    return plan_inputs(cfg, storage, load_assets(storage), script, g, {}, frames={})


def test_plan_inputs_sends_voice_only_for_speakers(storage):
    """只给**本组真说话**的人发音色：发给不开口的人等于挤掉一个真说话人的名额。"""
    script = _script(3)  # c1..c3 说话，c4 只入画
    spk = _recordings(storage, script)
    planned = _plan(storage, script)
    assert set(planned.audio_cids) == set(spk), planned.audio_cids
    assert "c4" not in planned.audio_cids, "只入画不说话的人不该占参考音频名额"
    assert len(planned.plan.audios) == len(planned.audio_cids), "编号必须与实际发送的段数一致"


def test_plan_inputs_never_exceeds_the_audio_budget(storage):
    script = _script(6)
    _recordings(storage, script, seconds=9.0)
    planned = _plan(storage, script)
    sent = {c: planned.got_voice[c] for c in planned.audio_cids}
    assert voiceref.within_budget(sent), voiceref.total_seconds(sent)


# ─────────────────────── ③ 面板必须看得见失败原因 ───────────────────────
# 下面这个夹具与两条测试**原样取自改造前**：它们测的是"没出片时原因要写在卡片上"，
# 与参考音频来自哪里无关 —— 上一版我顺手重写了它们，结果是把两条本来通过的测试改坏了。


def _mk_script_run(outdir):
    root, script = _mk_run(outdir, RUN, with_final=False)
    (root / "script.json").write_text(script.model_dump_json(), encoding="utf-8")
    return root, script


@pytest.fixture
def client(outdir, monkeypatch):
    monkeypatch.setattr(api_mod, "_spawn", lambda cmd, log_path=None: None)
    with TestClient(api_mod.app) as c:
        yield c


def test_clip_error_is_surfaced_on_the_group(client, outdir):
    """没出片时必须把原因写在卡片上 —— 否则用户看到的是"点了生成没反应"。"""
    root, _ = _mk_script_run(outdir)
    with (root / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ts": "2026-10-16 20:37:11",
                    "node": "m4_scene",
                    "status": "scene_failed",
                    "group": "s1",
                    "mode": "reference",
                    "error": "reference_audio total duration 16.0s exceeds max 15s",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    body = client.get(f"/api/runs/{RUN}/scene-groups").json()
    g = next(x for x in body["groups"] if x["group_id"] == "s1")
    assert g["clip"] is None
    assert "exceeds max 15s" in g["clip_error"], g["clip_error"]


def test_clip_error_hidden_once_the_clip_is_fresh(client, outdir):
    """已经重出成功还把旧报错挂着，会让人以为这一段还是坏的。"""
    root, _ = _mk_script_run(outdir)
    with (root / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ts": "2026-10-16 20:37:11",
                    "node": "m4_scene",
                    "status": "scene_failed",
                    "group": "s1",
                    "error": "旧错误",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    (root / "clips" / "scene_s1.mp4").write_bytes(b"fresh")
    g = next(
        x
        for x in client.get(f"/api/runs/{RUN}/scene-groups").json()["groups"]
        if x["group_id"] == "s1"
    )
    assert g["clip"] is not None and g["clip_error"] == "", g["clip_error"]
