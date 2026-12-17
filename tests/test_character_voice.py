"""角色语音（「按住说话」→ 音色参考音频N）的回归测试。

产品口径只有一句话：**录了的角色用他录的那副嗓子，没录的角色由模型自动生成语音。**
这件事要在三处一致，哪里断了都会变成"录了但没生效"这种最难归因的故障：

1. 落盘（`core/voiceref.save_user_voice`）：统一成 16k 单声道 wav —— 官方预算与取材
   判据全靠 `wav_duration` 数 RIFF 帧，压缩容器里读不出秒数；
2. 取材（`core/voiceref.build_voice_refs`）：用户录音**优先于** TTS 母带派生样本，
   并且官方 5 段预算不够时先保住录过音的人；
3. 发送（`m4_scene`）：拿到样本的人写 `音频N`，没拿到的人在提示词里**明说**交给模型。

API 那两条端点另外钉住"换/删语音要沿血缘作废下游"：这是要花钱的，静默不作废会让
旧片段带着上一副嗓子混进成片（与换定妆照同一条口径）。
"""

from __future__ import annotations

import json
import struct
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_board_api import _mk_run
from test_scene_groups import _scene, _script, _shot

import fastvideo4.app.api as api_mod
from fastvideo4.core import voiceref
from fastvideo4.core.scenegroup import MAX_REF_AUDIOS, RefPlan, group_scenes
from fastvideo4.core.schema import AudioLine, Character
from fastvideo4.core.storage import RunStorage
from fastvideo4.core.voiceref import (
    MIN_USER_VOICE_SEC,
    USER_SAMPLE_CAP_SEC,
    USER_VOICE_MAX_SEC,
    build_voice_refs,
    clean_voice,
    pick_voiced_window,
    save_user_voice,
    trim_wav,
    user_voice_path,
    user_voice_rel,
    user_voices,
    voice_stats,
)
from fastvideo4.modules.m4_scene import plan_inputs, scene_prompt
from fastvideo4.providers.fake import FakeTTSProvider


def _silence_wav(path: Path, sec: float, sr: int = 44100, ch: int = 2) -> Path:
    """造一段**真的** sec 秒的静音 wav（默认立体声 44.1k，用来验证会被转成 16k 单声道）。

    帧数 = 秒 × 采样率，一帧含 ch 个样本 → 要写 sec*sr*ch 个样本；按 sec*sr 写会得到
    一段只有一半长的素材，然后整个"预算/时长"用例测的就不是它自己写的数了。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(struct.pack("<h", 0) * int(sec * sr * ch))
    return path


# ─────────────────────── 落盘 ───────────────────────
async def test_save_user_voice_normalises_to_16k_mono_wav(storage):
    from fastvideo4.utils.audio import wav_duration

    src = _silence_wav(Path(storage.root) / "in.wav", 3.0, sr=44100, ch=2)
    info = save_user_voice(storage, "c1", src)
    dest = Path(user_voice_rel("c1"))
    assert dest.is_absolute() is False
    on_disk = storage.root / dest
    assert on_disk.is_file() and on_disk.stat().st_size > 1024
    with wave.open(str(on_disk)) as w:
        assert w.getnchannels() == 1, "必须单声道：参考音频只用来抓音色，立体声白占体积"
        assert w.getframerate() == 16000
    assert abs(info["sec"] - wav_duration(on_disk)) < 0.05
    assert info["trimmed"] is False


async def test_save_user_voice_caps_at_budget(storage):
    """超预算的录音在门口就截掉：一个人占 30 秒会把他人的锁声名额挤没。"""
    src = _silence_wav(Path(storage.root) / "in.wav", 24.0)
    info = save_user_voice(storage, "c1", src)
    assert info["trimmed"] is True
    assert info["sec"] <= USER_VOICE_MAX_SEC + 0.05


async def test_save_user_voice_rejects_too_short(storage):
    src = _silence_wav(Path(storage.root) / "in.wav", MIN_USER_VOICE_SEC / 2)
    with pytest.raises(ValueError) as e:
        save_user_voice(storage, "c1", src)
    assert "按住" in str(e.value), "错误消息要给出下一步（重录），而不是只说失败"
    assert user_voice_path(storage, "c1") is None, "拒收不能留下半截文件"


async def test_user_voice_discovery_reads_disk_not_registry(storage):
    """与 `core/assets.py` 同一条判据：盘上有就是资产，不看任何登记表。"""
    assert user_voices(storage) == {}
    save_user_voice(storage, "c1", _silence_wav(Path(storage.root) / "a.wav", 2.0))
    save_user_voice(storage, "c2", _silence_wav(Path(storage.root) / "b.wav", 2.0))
    assert set(user_voices(storage)) == {"c1", "c2"}


# ─────────────────────── 取材：优先级与预算 ───────────────────────
async def _line(tmp_path: Path, cid: str, sid: str, idx: int, text: str) -> AudioLine:
    dest = tmp_path / f"line_{sid}_{idx}.wav"
    await FakeTTSProvider().synthesize(text, voice="v", emotion="neutral", dest=dest)
    from fastvideo4.utils.audio import wav_duration

    return AudioLine(
        line_id=f"{sid}_{idx}",
        shot_id=sid,
        character_id=cid,
        text=text,
        wav_uri=str(dest),
        duration_sec=wav_duration(dest),
    )


def _wanted(*cids: str) -> tuple[str, ...]:
    return tuple(cids)


async def test_recording_is_the_only_source_of_reference_audio(storage, tmp_path):
    """样本来自那段录音本身，血缘上游也是它 —— 换录音时作废链靠这一条边走得通。

    （旧版本这里比的是"录音 vs 配音母带谁赢"。母带派生那条路已按产品规则整体删除，
    所以现在要守的是更简单的一件事：**除了用户录音，没有别的东西会变成 音频N**。）
    """
    from fastvideo4.utils.audio import wav_duration

    save_user_voice(storage, "c1", _silence_wav(tmp_path / "in.wav", 2.0))
    got, skipped = build_voice_refs(storage, _wanted("c1"))
    assert skipped == [], skipped
    assert Path(got["c1"]).name == "_voiceref_c1.wav", got["c1"]
    assert wav_duration(Path(got["c1"])) <= 2.05
    assert storage.upstream_of("audio/_voiceref_c1.wav") == [user_voice_rel("c1")], (
        "血缘上游必须是那段录音：否则换录音时作废不到它"
    )
    assert voiceref.ref_kind(storage, "c1") == "record"


async def test_no_recording_sends_no_audio_reference(storage, tmp_path):
    """**没录音就不发 音频N** —— 不许拿配音母带给角色发明一把用户没要过的嗓子。

    被删掉的旧行为及其代价（用户裁定，见 INTEGRATION 2026-11-22）：
    ① 提示词里那句「X 的音色参考音频N」名不副实；
    ② 污染 A/B 对照 —— run_20261117_174928 那两次"开/关克隆"其实都发了 2 段 音频N，
       根本不是"有参考 vs 无参考"；
    ③ 母带进血缘后，改台词会作废本来不必重做的场景片段。
    而它想换的收益不成立：同一份参考样本，两次生成给出 216Hz 与 144Hz 两个音高。
    """
    await _line(tmp_path, "c1", "s1_01", 0, "有母带但没有录音的角色，不该被塞机造嗓")
    got, skipped = build_voice_refs(storage, _wanted("c1"))
    assert got == {}, f"没录音却发出了音色参考：{got}"
    assert not (storage.root / "audio" / "_voiceref_c1.wav").exists()
    assert any("角色页" in s and "按住说话" in s for s in skipped), (
        "被跳过时必须给出下一步（去角色页录一段），而不是只说'没有素材'"
    )


async def test_more_than_five_recordings_drops_the_tail_with_a_note(storage, tmp_path):
    """官方一次最多 5 段：录音超过 5 人时截尾，并把"谁这次没被发出去"写清楚。

    截尾是**名额问题**，不是优先级问题 —— 既然只有录音会占名额，被挤掉的必然也是
    录过音的人，所以这条说明比旧版更重要：用户会发现自己录了音却没生效，
    而原因（官方 5 段上限）必须写在台账里，不能让他怀疑成"克隆没做好"。
    """
    cids = [f"c{i}" for i in range(1, 7)]
    for c in cids:
        save_user_voice(storage, c, _silence_wav(tmp_path / f"in_{c}.wav", 2.0))
    got, skipped = build_voice_refs(storage, _wanted(*cids))
    assert len(got) == MAX_REF_AUDIOS, sorted(got)
    assert voiceref.within_budget(got)
    assert any("段数上限" in s for s in skipped), skipped


async def test_short_recording_is_reported_not_silently_dropped(storage, tmp_path):
    """老版本落下的短录音：不给样本，但要把原因和下一步（重录）说出来。"""
    (storage.root / "audio").mkdir(parents=True, exist_ok=True)
    junk = storage.root / "audio" / "voice_c1.wav"
    _silence_wav(junk, 0.3, sr=16000)
    junk.write_bytes(junk.read_bytes() + b"\0" * 2048)  # 过体积门槛，让时长判据来拦
    got, skipped = build_voice_refs(storage, _wanted("c1"))
    # 不回落到任何东西：除了这段录音，没有别的东西能变成这个角色的 音频N
    assert got == {}, "短录音不该被发出去，也不该被别的来源顶替"
    assert "重录" in " ".join(skipped) and "模型自动生成" in " ".join(skipped)


# ─────────────────────── 提示词：两类角色都要有明确说法 ───────────────────────
def _two_char_map() -> dict:
    return {
        "queen": Character(
            character_id="queen",
            name="女儿国国王",
            appearance="凤冠霞帔中年女子",
            gender="female",
            age_band="adult",
        ),
        "sanzang": Character(
            character_id="sanzang",
            name="唐僧",
            appearance="白衣僧人青年",
            gender="male",
            age_band="adult",
        ),
    }


def _two_speaker_script():
    """两个**各自开口**的说话人（`_shot` 的 dialogue 只挂 chars[0]，所以要两镜）。"""
    return _script(
        [
            _scene(
                "scene_1",
                "女儿国街道",
                "日",
                [
                    _shot("shot_1_1", 4.0, dialogue="圣僧何不留下", chars=["queen"]),
                    _shot("shot_1_2", 4.0, dialogue="阿弥陀佛", chars=["sanzang"]),
                ],
            ),
        ]
    )


def test_prompt_names_who_gets_model_generated_voice(cfg):
    """国王有音色样本、唐僧没有 → 提示词必须把唐僧明确交给模型。

    只在样本侧"不给 音频N"是不够的：同一段里给了 A 的真人录音又对 B 一字不提，
    模型常把 B 也往那段样本上靠（两个人一个嗓子）。
    """
    script = _two_speaker_script()
    from fastvideo4.core.scenegroup import group_scenes

    plan = RefPlan(
        images=(("图1", "queen"), ("图2", "sanzang")),
        scene_images=(),
        audios=(("音频1", "queen"),),
    )
    p = scene_prompt(cfg, group_scenes(script)[0], script, _two_char_map(), plan)
    assert "女儿国国王的音色参考音频1" in p
    assert "唐僧没有音色参考样本" in p and "由模型自动生成" in p, p
    assert "不要套用上面任何一段 音频N 的音色" in p


def test_prompt_stays_unchanged_when_everyone_has_a_sample(cfg):
    from fastvideo4.core.scenegroup import group_scenes

    plan = RefPlan(
        images=(("图1", "queen"), ("图2", "sanzang")),
        scene_images=(),
        audios=(("音频1", "queen"), ("音频2", "sanzang")),
    )
    p = scene_prompt(
        cfg, group_scenes(_two_speaker_script())[0], _two_speaker_script(), _two_char_map(), plan
    )
    assert "由模型自动生成" not in p


def test_first_last_mode_prompt_does_not_mentive_voice_sources(cfg):
    """首尾帧形态（ref_plan=None）发不了参考素材 → 不提"没有音色样本"这件事。"""
    from fastvideo4.core.scenegroup import group_scenes

    p = scene_prompt(
        cfg, group_scenes(_two_speaker_script())[0], _two_speaker_script(), _two_char_map(), None
    )
    assert "音频1" not in p and "音色参考" not in p and "由模型自动生成" not in p


# ─────────────────────── API：录音、换音、删音 ───────────────────────
@pytest.fixture
def client(outdir, monkeypatch):
    monkeypatch.setattr(api_mod, "_spawn", lambda cmd, log_path=None: None)
    with TestClient(api_mod.app) as c:
        yield c


async def test_put_voice_writes_file_and_shows_on_board(client, outdir):
    root, _ = _mk_run(outdir, "run_20260101_100000")
    src = _silence_wav(outdir / "take.wav", 2.5, sr=44100, ch=2)
    r = client.put(
        "/api/runs/run_20260101_100000/characters/c1/voice",
        content=src.read_bytes(),
        headers={"Content-Type": "audio/webm"},
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert abs(d["sec"] - 2.5) < 0.1 and d["url"].startswith("/api/files/")
    assert (root / "audio" / "voice_c1.wav").is_file()
    led = json.loads((root / "uploads.json").read_text("utf-8"))
    assert led["audio/voice_c1.wav"]["sec"] == pytest.approx(2.5, abs=0.1)
    b = client.get("/api/runs/run_20260101_100000/board").json()
    c1 = next(x for x in b["characters"] if x["id"] == "c1")
    c2 = next(x for x in b["characters"] if x["id"] == "c2")
    assert c1["voice"] and c1["voice"]["url"], "录了音的角色看板上必须看得见"
    assert c2["voice"] is None, "没录的角色回 None，前端才会显示「由模型自动生成」"
    # 看板每 3 秒刷一次：时长取台账，不该每次都去 ffmpeg probe（这里验的是"没写死"）
    assert c1["voice"]["sec"] is not None


async def test_put_voice_rejects_unknown_character_and_empty_body(client, outdir):
    _mk_run(outdir, "run_20260101_100001")
    r = client.put("/api/runs/run_20260101_100001/characters/ghost/voice", content=b"x" * 4096)
    assert r.status_code == 400 and "这个角色" in r.text or "剧本" in r.text
    r2 = client.put("/api/runs/run_20260101_100001/characters/c1/voice", content=b"")
    assert r2.status_code == 400, "空 body 必须是 400，而不是半路 500"


async def test_replacing_voice_invalidates_consumers(client, outdir):
    """换语音 = 换嗓子：消费过旧音色样本的片段必须标 stale（与换定妆照同口径）。"""
    root, _ = _mk_run(outdir, "run_20260101_100002")
    st = RunStorage("run_20260101_100002", root=outdir)
    # 先把"样本←录音"和"片段←样本"两条边摆出来（正常由 build_voice_refs / m4 登记）
    save_user_voice(st, "c1", _silence_wav(outdir / "t1.wav", 2.0))
    sample = st.path("audio", "_voiceref_c1.wav")
    _silence_wav(sample, 2.0, sr=16000, ch=1)
    clip = st.path("clips", "scene_scene_1.mp4")
    clip.write_bytes(b"\0" * 4096)
    st.record_lineage("audio/_voiceref_c1.wav", [user_voice_rel("c1")])
    st.record_lineage("clips/scene_scene_1.mp4", ["audio/_voiceref_c1.wav"])

    r = client.put(
        "/api/runs/run_20260101_100002/characters/c1/voice",
        content=_silence_wav(outdir / "t2.wav", 3.0).read_bytes(),
    )
    assert r.status_code == 200, r.text
    inv = r.json()["invalidated"]
    assert "clips/scene_scene_1.mp4" in inv, inv
    assert st.is_stale("clips/scene_scene_1.mp4")
    # 「开始生成」只补缺口（2026-11-23）之后，"点它才会花钱重做"对场景片段是**假承诺**：
    # 用户会白点一次按钮，然后以为功能坏了（而不是以为自己要手动重出）。措辞一份实现。
    hint = r.json()["hint"]
    assert "只补缺口" in hint and "重出" in hint, hint
    assert "才会花钱重出" not in hint and "才会重做" not in hint, hint


def test_redo_hint_only_promises_auto_fix_when_no_clip_is_involved():
    """能承诺"点开始生成会补齐"的只有便宜产物；掺进场景片段就必须点名「↻ 重出」。"""
    from fastvideo4.app.api import _redo_hint

    assert _redo_hint([]) == "", "没作废任何东西就别写一句「作废」"
    assert "会补齐" in _redo_hint(["storyboard/shot_s1_01.png", "audio/line_s1_01_0.wav"])
    both = _redo_hint(["clips/scene_scene_1.mp4", "storyboard/shot_s1_01.png"])
    assert "会补齐" not in both and "重出" in both, both
    assert "1 段场景片段" in both, f"要点名有几段需要手动重出：{both}"


async def test_delete_voice_removes_files_and_reports_cost(client, outdir):
    root, _ = _mk_run(outdir, "run_20260101_100003")
    st = RunStorage("run_20260101_100003", root=outdir)
    save_user_voice(st, "c1", _silence_wav(outdir / "t.wav", 2.0))
    sample = st.path("audio", "_voiceref_c1.wav")
    _silence_wav(sample, 2.0, sr=16000, ch=1)
    clip = st.path("clips", "scene_scene_1.mp4")
    clip.write_bytes(b"\0" * 4096)
    st.record_lineage("audio/_voiceref_c1.wav", [user_voice_rel("c1")])
    st.record_lineage("clips/scene_scene_1.mp4", ["audio/_voiceref_c1.wav"])

    r = client.delete("/api/runs/run_20260101_100003/characters/c1/voice")
    assert r.status_code == 200, r.text
    assert not (root / "audio" / "voice_c1.wav").exists()
    assert not (root / "audio" / "_voiceref_c1.wav").exists(), (
        "样本不删，看板还会把这个角色当成「有音色参考」"
    )
    assert "clips/scene_scene_1.mp4" in r.json()["invalidated"]
    assert "模型自动生成" in r.json()["hint"]
    b = client.get("/api/runs/run_20260101_100003/board").json()
    assert next(x for x in b["characters"] if x["id"] == "c1")["voice"] is None
    # 没东西可删 → 404，而不是静默回 ok（用户会以为删过了）
    assert client.delete("/api/runs/run_20260101_100003/characters/c1/voice").status_code == 404


async def test_scene_groups_annotate_voice_source(client, outdir):
    """场景视频单元要说清：哪些人的 音频N 来自用户录音、哪些人交给模型。

    借用 fake 剧本的形状：s1 只有小明说话、s2/s3 只有小红说话 → 只给 c1 录音时，
    两组各自给出自己的答案（一组标"用户录音"，一组列进"由模型自动生成"）。
    """
    root, _ = _mk_run(outdir, "run_20260101_100004")
    st = RunStorage("run_20260101_100004", root=outdir)
    save_user_voice(st, "c1", _silence_wav(outdir / "t.wav", 2.0))
    groups = client.get("/api/runs/run_20260101_100004/scene-groups").json()["groups"]
    by_scene = {tuple(g["scene_ids"]): g for g in groups}
    mine = by_scene[("s1",)]
    assert "用户录音" in " ".join(mine["ref_legend"]), mine["ref_legend"]
    assert mine["voice_free"] == [], mine["voice_free"]
    hers = by_scene[("s2",)]
    assert "音频" not in " ".join(hers["ref_legend"]), "小红既没录音也没配音母带 → 不该有 音频N"
    assert hers["voice_free"] == ["小红"], hers


# ═══════════════════ 后台自动加工（对着 run_20261117_174928 那次"录了却不像"）═══════════════════
def _tone_wav(
    path: Path,
    sec: float,
    freq: float = 220.0,
    amp: float = 0.4,
    sr: int = 16000,
    lead_silence: float = 0.0,
) -> Path:
    """造一段"前导静音 + 正弦代替人声"的 wav：给取材/体检逻辑当可预测的素材。"""
    import math
    import struct as st

    path.parent.mkdir(parents=True, exist_ok=True)
    n = int((lead_silence + sec) * sr)
    head = int(lead_silence * sr)
    frames = bytearray()
    for i in range(n):
        v = 0.0 if i < head else amp * 32767 * math.sin(2 * math.pi * freq * (i - head) / sr)
        frames += st.pack("<h", int(v))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return path


async def test_clean_voice_tames_a_clipped_recording(storage):
    """录爆表（峰值顶满）的原始录音：落盘的样本必须被压回安全峰值，且体检报出 clipped。

    后台能做的是"别再放大失真"，不能凭空恢复被削掉的波形 —— 所以 `clipped` 要一路
    传到界面，让用户知道该重录（这才是根因），而不是让他在成片里找原因。
    实测 run_20261117_174928：两段录音峰值都是 0 dBFS。
    """
    src = storage.root / "loud.wav"
    data = b"".join(struct.pack("<h", 32767 if (i // 40) % 2 else -32767) for i in range(3 * 16000))
    with wave.open(str(src), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(data)
    assert voice_stats(src)["peak_db"] > -0.5, "用例前提：原始录音就是削波的"
    dest = storage.root / "clean.wav"
    info = clean_voice(src, dest)
    # 键名分得开是有意的：`clipped_src` 说的是**原始录音**削波（该重录），
    # 清洗后的样本本身不削波（下面 post 的峰值就是证据）
    assert info["clipped_src"] is True
    assert save_user_voice(storage, "c1", src)["clipped"] is True
    post = voice_stats(dest)
    assert post["peak_db"] < -1.0, f"限幅没生效：{post['peak_db']}dBFS"
    # TP 是**上限**不是目标：loudnorm 先把响度压到 -16 LUFS，峰值因此常常比 TP 更低
    # （方波这种极端素材实测落到 -12.9dBFS）。断言写成"等于 TARGET_PEAK_DB ±3"是
    # 把天花板当成了靶心，第一次跑就自己绊了自己一跤。
    assert post["peak_db"] <= voiceref.TARGET_PEAK_DB + 0.5, post
    assert post["sec"] > 2.5, "限幅不该把内容吃掉"


async def test_window_pick_avoids_the_silent_head(storage):
    """按住说话的开头是"点麦咔哒 + 吸气 + 犹豫"：取材要跳到真正在说话的那段。"""
    rec = _tone_wav(storage.root / "rec.wav", sec=5.0, lead_silence=4.0)
    start = pick_voiced_window(rec, 3.0)
    assert start >= 3.5, f"没跳到语音密集区，还是从头截：{start}"
    got = trim_wav(rec, storage.root / "s.wav", 3.0, start_sec=start)
    assert got is not None
    assert voice_stats(got)["voiced_ratio"] > 0.8, "切出来的样本几乎全是静音 = 白发给模型"
    # 对照：旧规则（从头截）拿到的正是那段静音 —— 这就是"录了却不像"的直接成因之一
    assert voice_stats(trim_wav(rec, storage.root / "h.wav", 3.0))["voiced_ratio"] < 0.2


async def test_sample_length_follows_the_official_budget(storage, tmp_path):
    """只有 1 个说话人时，样本该给到预算允许的 ~7 秒，而不是死守 4 秒。"""
    rec = _tone_wav(storage.root / "rec.wav", sec=9.0, lead_silence=0.5)
    (storage.root / "audio" / "voice_c1.wav").write_bytes(rec.read_bytes())
    got, skipped = build_voice_refs(storage, _wanted("c1"))
    assert skipped == [], skipped
    sec = voiceref.sample_sec(got["c1"])
    assert sec > 5.0, f"预算允许 {USER_SAMPLE_CAP_SEC}s，却只切了 {sec:.2f}s"
    assert sec <= USER_SAMPLE_CAP_SEC + 0.05
    assert voiceref.within_budget(got)


def test_prep_version_forces_one_recut(storage):
    """制备规则升版后，盘上那批旧样本必须重切一次 —— 否则新规则等于没上。"""
    cid = "c1"
    rec = _tone_wav(storage.root / "rec.wav", sec=6.0, lead_silence=0.2)
    (storage.root / "audio" / f"voice_{cid}.wav").write_bytes(rec.read_bytes())
    src_rel = user_voice_rel(cid)
    rel = f"audio/_voiceref_{cid}.wav"
    # 手工摆一份"旧规则切的"样本：短、从头截、且没登记过制备版本
    trim_wav(rec, storage.path("audio", f"_voiceref_{cid}.wav"), 2.0)
    storage.record_lineage(rel, [src_rel])

    got, _ = build_voice_refs(storage, _wanted(cid))
    v2 = voiceref.sample_sec(got[cid])
    assert v2 > 3.0, f"旧样本没被按新版本重切：{v2}s"
    assert storage.upstream_of(rel) == [src_rel]
    # 第二次调用应当直接复用（同源、同版本、长度合预算）→ 不反复作废、不反复花钱
    again, _ = build_voice_refs(storage, _wanted(cid))
    assert voiceref.sample_sec(again[cid]) == v2


def test_prompt_binds_recorded_voice_on_each_line(cfg):
    """真人录音要**绑在每一句台词上**（官方"按音频N的音色说"），并且不再补文字音色猜测。"""
    plan = RefPlan(
        images=(("图1", "queen"), ("图2", "sanzang")),
        scene_images=(),
        audios=(("音频1", "queen"), ("音频2", "sanzang")),
        recorded=("queen",),  # 国王是真人录音，唐僧是配音母带派生
    )
    p = scene_prompt(
        cfg, group_scenes(_two_speaker_script())[0], _two_speaker_script(), _two_char_map(), plan
    )
    assert "女儿国国王 按音频1的音色说：" in p, p
    assert "唐僧 说：" in p, "机器派生样本的人仍是普通说话动词（台词逐字不变）"
    # 有录音的人不再被文字描述（否则剧本的性别/年龄会把模型从样本上拉走）
    assert "女儿国国王的声音：" not in p, p
    assert "唐僧的声音：" in p
    # 措辞从"（真人录音）"改成"（用户录制的真人语音）"：现在能进这一栏的只有录音，
    # 这句话同时是在向模型强调"这是真人嗓子，不是你给这个角色设计的嗓"
    assert "以上面对应的 音频N（用户录制的真人语音）为准" in p


def test_prompt_without_recordings_keeps_the_old_wording(cfg):
    """没录音时提示词必须与改造前一致：不能凭空出现"按音频N的音色说"这种指不到东西的话。"""
    plan = RefPlan(
        images=(("图1", "queen"),),
        scene_images=(),
        audios=(("音频1", "queen"),),
        recorded=(),
    )
    p = scene_prompt(
        cfg, group_scenes(_two_speaker_script())[0], _two_speaker_script(), _two_char_map(), plan
    )
    assert "按音频1的音色说" not in p, p
    assert "女儿国国王的声音：" in p and "女儿国国王的音色参考音频1" in p


async def test_plan_inputs_is_the_single_source_of_numbering_and_provenance(storage, tmp_path):
    """`plan_inputs` 是编号与来源的唯一出处：预览、生成、看板三处据此一致。

    现在的形状很干净：**录过音的人才有 `音频N`，且都记进 `recorded`** —— 参考音频只有
    这一个来源。旧版本在这里还分"录音 / 母带派生"两档，母带那档已随产品规则一起删除。
    """
    from fastvideo4.core.assets import load_assets
    from fastvideo4.core.config import load_config

    script = _script(
        [
            _scene(
                "scene_1",
                "街道",
                "日",
                [
                    _shot("shot_1_1", 4.0, dialogue="师父别走", chars=["c1"]),
                    _shot("shot_1_2", 4.0, dialogue="悟能休得无礼", chars=["c2"]),
                ],
            ),
        ]
    )
    cfg = load_config(dotenv_path="none.env")
    g = group_scenes(script)[0]

    def plan_of():
        return plan_inputs(cfg, storage, load_assets(storage), script, g, {}, frames={})

    # 只有 c1 有录音 ⇒ c2 这次完全没有 音频N（音色交给模型），编号也只有一档
    rec = _tone_wav(tmp_path / "rec.wav", sec=3.0)
    (storage.root / "audio" / "voice_c1.wav").write_bytes(rec.read_bytes())
    one = plan_of()
    assert [c for _l, c in one.plan.audios] == ["c1"], one.plan.audios
    assert one.plan.recorded == ("c1",), one.plan.recorded

    # c2 也录了音 ⇒ 两人都进入，且编号顺序与实发素材顺序同源（错位不报错，只会锁错人）
    (storage.root / "audio" / "voice_c2.wav").write_bytes(rec.read_bytes())
    two = plan_of()
    assert [c for _l, c in two.plan.audios] == ["c1", "c2"], two.plan.audios
    assert two.plan.recorded == ("c1", "c2"), two.plan.recorded
    assert [Path(two.got_voice[c]).name for c in two.audio_cids] == [
        "_voiceref_c1.wav",
        "_voiceref_c2.wav",
    ]
