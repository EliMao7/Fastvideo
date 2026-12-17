"""m7 剪辑合成：规格统一 + 转场 + 字幕。"""

from pathlib import Path

from fastvideo4.core.schema import BaseInfo
from fastvideo4.modules.m2_assets import build_assets
from fastvideo4.modules.m3_storyboard import build_storyboard
from fastvideo4.modules.m4_shots import generate_shots
from fastvideo4.modules.m5_audio import synthesize_dialogues
from fastvideo4.modules.m6_talk import make_talk_clips
from fastvideo4.modules.m7_edit import build_srt, compose_final
from fastvideo4.providers.fake import (
    FakeI2VProvider,
    FakeT2IProvider,
    FakeTalkProvider,
    FakeTTSProvider,
    fake_script,
)
from fastvideo4.utils.ffmpeg import probe_duration


async def test_compose_final_end_to_end(cfg, storage, ledger, jobs):
    script = fake_script(BaseInfo(topic="成片测试"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    frames = await build_storyboard(cfg, t2i, script, assets, storage, ledger)
    clips = await generate_shots(cfg, FakeI2VProvider(), script, frames, storage, ledger, jobs)
    lines = await synthesize_dialogues(cfg, FakeTTSProvider(), script, storage, ledger)
    talks, fb = await make_talk_clips(
        cfg,
        FakeTalkProvider(),
        FakeI2VProvider(),
        script,
        frames,
        assets,
        lines,
        storage,
        ledger,
        jobs,
    )

    final = await compose_final(cfg, script, {**clips, **fb}, talks, lines, storage)
    assert final.exists()
    assert probe_duration(final) > 5  # 6 镜头 × 2s - 转场重叠
    # 旁挂字幕必须与成片**不同基名**：同名的话播放器会自动再挂一层 → 两层字幕
    assert (storage.root / "final" / "subtitles.srt").exists()
    assert not (storage.root / "final" / "final.srt").exists()


async def test_compose_muxes_dialogue_when_talk_missing(cfg, storage, ledger, jobs):
    """S2V 降级路径：对话镜头只有 I2V 片段时，对白音轨必须直叠进成片。"""
    from fastvideo4.utils.audio import wav_duration
    from fastvideo4.utils.ffmpeg import extract_audio, probe_duration

    script = fake_script(BaseInfo(topic="降级混音测试"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    frames = await build_storyboard(cfg, t2i, script, assets, storage, ledger)
    # 全部 6 镜头走 I2V（模拟 audio_overlay / S2V 全降级）
    cfg.talk_mode = "audio_overlay"
    clips = await generate_shots(cfg, FakeI2VProvider(), script, frames, storage, ledger, jobs)
    lines = await synthesize_dialogues(cfg, FakeTTSProvider(), script, storage, ledger)
    assert len(clips) == 6

    final = await compose_final(cfg, script, clips, {}, lines, storage)
    assert final.exists()
    audio = extract_audio(final, storage.root / "probe_audio.m4a")
    assert audio is not None and wav_duration(audio) > 0
    # 关键：台词短于镜头时不得截断视频 —— 成片时长应接近全部片段之和
    total_clip = sum(probe_duration(Path(c)) for c in clips.values())
    assert probe_duration(final) >= total_clip * 0.8


def test_build_srt_timing(cfg, storage):
    """字幕落在自己镜头的时间窗里：第二镜头的台词不迟于它的起点 + lead_in。"""
    script = _script_with([("s1_01", [], 2.0), ("s1_02", ["你好"], 2.0)])
    srt = build_srt(
        script,
        _dub(script, {"s1_02": 1.5}),
        clips_order=["s1_01", "s1_02"],
        clip_durations={"s1_01": 2.0, "s1_02": 2.0},
        transition_out={"s1_01": "cut", "s1_02": "cut"},
        fade_dur=0.5,
    )
    assert "你好" in srt
    assert "00:00:02" in srt  # 第二镜头起点附近


# ───────────────── P2 编码链回归（真实 ffmpeg，小规格） ─────────────────


def _clip(tmp_path: Path, name: str, dur: float = 2.0, color: str = "red") -> Path:
    """造一条带静音音轨的规格统一小片段（merge_all 输入等价于 normalize 产物）。"""
    from fastvideo4.utils import ffmpeg as ff

    img = tmp_path / f"{name}.png"
    from PIL import Image

    Image.new("RGB", (160, 288), color).save(img)
    wav = tmp_path / f"{name}.wav"
    import struct
    import wave

    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(struct.pack("<h", 0) * int(dur * 44100))
    out = tmp_path / f"{name}.mp4"
    ff.image_to_video(img, out, duration=dur, audio=wav, size=(160, 288))
    return ff.normalize_clip(out, tmp_path / f"{name}_n.mp4", (160, 288))


def test_merge_all_single_pass_duration_and_streams(tmp_path):
    """4 片段 [cut, dissolve, fade]：总时长 = Σdur − 2×fade；音视频轨齐全。"""
    from fastvideo4.utils import ffmpeg as ff

    clips = [
        _clip(tmp_path, f"c{i}", dur=2.0, color=c)
        for i, c in enumerate(["red", "green", "blue", "orange"])
    ]
    out = tmp_path / "merged.mp4"
    ff.merge_all(
        [(clips[0], "cut"), (clips[1], "dissolve"), (clips[2], "fade"), (clips[3], "cut")],
        out,
        fade_dur=0.5,
    )
    dur = ff.probe_duration(out)
    assert abs(dur - (8.0 - 2 * 0.5)) < 0.5  # 7.0s ±0.5
    assert ff.probe_size(out) == (160, 288)
    assert ff.has_audio(out)


def test_merge_all_all_cuts_is_lossless_copy(tmp_path):
    """全 cut 序列：concat -c copy 零重编码（时长精确、无转码损伤路径）。"""
    from fastvideo4.utils import ffmpeg as ff

    clips = [_clip(tmp_path, f"k{i}", dur=1.5) for i in range(3)]
    out = tmp_path / "straight.mp4"
    ff.merge_all([(c, "cut") for c in clips], out, fade_dur=0.5)
    assert abs(ff.probe_duration(out) - 4.5) < 0.3


def test_concat_demux_copy_mode(tmp_path):
    from fastvideo4.utils import ffmpeg as ff

    clips = [_clip(tmp_path, f"d{i}", dur=1.0) for i in range(2)]
    out = tmp_path / "cat.mp4"
    ff.concat_demux(clips, out, copy=True)
    assert abs(ff.probe_duration(out) - 2.0) < 0.3


def test_final_master_subtitle_grade_bgm_loudnorm(tmp_path):
    """终审母版单 pass：字幕+调色+BGM ducking+两 pass loudnorm 一次成型。"""
    from fastvideo4.utils import ffmpeg as ff

    src = _clip(tmp_path, "src", dur=3.0)
    srt = tmp_path / "t.srt"
    srt.write_text("1\n00:00:00,300 --> 00:00:02,500\n测试字幕\n", encoding="utf-8")
    bgm = tmp_path / "bgm.wav"
    import struct
    import wave

    with wave.open(str(bgm), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(struct.pack("<h", 1000) * int(2 * 44100))
    out = tmp_path / "master.mp4"
    ff.final_master(
        src,
        out,
        srt=srt,
        srt_style="Fontname=SimHei,Fontsize=12",
        grade=True,
        bgm=bgm,
        bgm_volume=0.12,
        loudnorm=True,
        crf=23,
        preset="veryfast",
    )
    assert out.exists() and out.stat().st_size > 0
    assert abs(ff.probe_duration(out) - 3.0) < 0.5
    assert ff.probe_size(out) == (160, 288)
    assert ff.has_audio(out)


def test_loudnorm_measure_parses_or_none(tmp_path):
    from fastvideo4.utils import ffmpeg as ff

    src = _clip(tmp_path, "ln", dur=2.0)
    m = ff.loudnorm_measure(src)
    assert m is None or "input_i" in m  # 静音源可能测不出，但不得抛异常
    f = ff.loudnorm_filter(m)
    assert f.startswith("loudnorm=I=-16")


async def test_talk_clip_keeps_the_model_audio_track(cfg, storage, ledger, jobs):
    """口型片段用的音轨就是**模型自己那条** —— 不换回我们的 TTS 母带。

    这里原来测的是反向契约（`voice_source=master` → m6 落 `shot_{id}_driver.wav`，
    m7 据此换轨）。那条链 2026-11-25 删除，理由是它想解决的问题无解：母带领先口型
    0～2.2 秒且每镜偏移不同（run_20261011_231024 逐镜实测），固定延迟修不齐；
    能修齐的旧 B 链 videoretalk 已于 2026-11-04 移除。现在统一音色只有一个抓手 ——
    角色页「按住说话」录的语音走 `reference_audio`。
    所以本测试钉住的是新契约：**不产 driver.wav、不记 talk_audio_replaced、成片照样出**。
    """
    script = fake_script(BaseInfo(topic="口型音轨保留"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    frames = await build_storyboard(cfg, t2i, script, assets, storage, ledger)
    cfg.talk_mode = "scripted_talk"
    lines = await synthesize_dialogues(cfg, FakeTTSProvider(), script, storage, ledger)
    talks, _fb = await make_talk_clips(
        cfg,
        FakeTalkProvider(),
        FakeI2VProvider(),
        script,
        frames,
        assets,
        lines,
        storage,
        ledger,
        jobs,
    )
    assert talks, "用例前提：要有口型产物"
    assert not list(storage.dir("audio").glob("shot_*_driver.wav")), "换轨链已删，不该再产驱动音频"
    clips = await generate_shots(cfg, FakeI2VProvider(), script, frames, storage, ledger, jobs)
    final = await compose_final(cfg, script, clips, talks, lines, storage)
    assert final.exists()
    assert not [e for e in storage.read_events() if e.get("status") == "talk_audio_replaced"]


# ─────────────────────── 字幕：不重叠 / 单一字体 ───────────────────────
def _parse_srt(text: str) -> list[tuple[float, float, str]]:
    import re

    NL, NL2 = chr(10), chr(10) * 2

    out = []
    for block in text.strip().split(NL2):
        lines = block.strip().splitlines()
        if len(lines) < 3:
            continue
        m = re.match(r"(\d\d):(\d\d):(\d\d),(\d\d\d) --> (\d\d):(\d\d):(\d\d),(\d\d\d)", lines[1])
        assert m, lines
        g = [int(x) for x in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        out.append((start, end, NL.join(lines[2:])))
    return out


def _script_with(specs: list[tuple[str, list[str], float]]):
    """[(镜头号, [台词…], 秒数)] → 最小可用剧本。字幕测试要精确控制句数与文本。"""
    from fastvideo4.core.schema import DialogueLine, Scene, Script, Shot, ShotType

    shots = [
        Shot(
            shot_id=sid,
            scene_id="s1",
            type=ShotType.DIALOGUE if texts else ShotType.ACTION,
            characters=["c1"] if texts else [],
            action=f"{sid} 动作",
            duration_sec=dur,
            dialogues=[DialogueLine(character_id="c1", text=t) for t in texts],
        )
        for sid, texts, dur in specs
    ]
    return Script(
        base_info=BaseInfo(topic="字幕"),
        characters=[
            {
                "character_id": "c1",
                "name": "甲",
                "appearance": "白衣男",  # type: ignore[list-item]
                "gender": "male",
                "age_band": "adult",
            }
        ],
        scenes=[Scene(scene_id="s1", title="s1", location="室内", time_of_day="日", shots=shots)],
    )


def _dub(script, dur_by_shot: dict[str, float]) -> list:
    """按 m5 的口径造配音行：`line_id = f"{shot_id}_{句序}"`，文本取剧本原文。

    字幕条目 2026-11-25 起来自剧本，配音清单只提供时长。测试要是喂一组 `line_id`
    对不上号的行，测的就不是真实数据形状 —— 旧测试正是这样写的，所以判据一改就整条
    测不到东西（cue 数为 0）。
    """
    from fastvideo4.core.schema import AudioLine

    out = []
    for sh in script.all_shots():
        for i, d in enumerate(sh.dialogues):
            lid = f"{sh.shot_id}_{i}"
            out.append(
                AudioLine(
                    line_id=lid,
                    shot_id=sh.shot_id,
                    character_id=d.character_id,
                    text=d.text,
                    wav_uri=f"audio/line_{lid}.wav",
                    duration_sec=dur_by_shot.get(sh.shot_id, 1.5),
                )
            )
    return out


def test_srt_cues_never_overlap_even_when_audio_overflows_the_shot():
    """回归"两层字幕"：音频比镜头片段长时，字幕也必须一条压不住另一条。

    实测病灶（run_20261005_130208/final.srt）：
        1 08.320→10.240 色即是空...哎？   2 09.519→14.032 师傅！…   ← 重叠 0.72s
    根因是口型模型回传的片段比它的驱动音频短（1.70s vs 1.92s），旧 build_srt 又把
    "字幕时长=音频时长、下一条起点=下一镜头起点"直接拼起来。
    """
    script = _script_with(
        [
            ("s1_0", ["色即是空...哎？"], 1.70),
            ("s2_0", ["师傅！观音菩萨还在天上看着呢！"], 4.30),
            ("s3_0", ["管她呢！俺老孙大闹天宫都没怕过。"], 5.04),
        ]
    )
    lines = _dub(script, {"s1_0": 1.92, "s2_0": 4.51, "s3_0": 6.46})
    order = ["s1_0", "s2_0", "s3_0"]
    # 片段比音频短 —— 正是口型模型回传产物的真实形态
    durations = {"s1_0": 1.70, "s2_0": 4.30, "s3_0": 5.04}
    trans = {"s1_0": "dissolve", "s2_0": "cut", "s3_0": "cut"}
    cues = _parse_srt(build_srt(script, lines, order, durations, trans, 0.5))
    assert len(cues) == 3
    for (a_start, a_end, _), (b_start, _b_end, _) in zip(cues, cues[1:]):
        assert b_start >= a_end, f"两条字幕重叠：{a_end:.3f} > {b_start:.3f}"
    assert cues[0][2] == "色即是空...哎？"  # 文本逐字来自剧本，不是模型生成
    assert all(end > start for start, end, _ in cues)


def test_srt_multiple_lines_in_one_shot_do_not_collide():
    """一个镜头两句台词：第二句必须排在第一句之后（同镜头内也要不重叠）。"""
    script = _script_with([("s1_0", ["第一句", "第二句"], 8.0)])
    cues = _parse_srt(
        build_srt(
            script, _dub(script, {"s1_0": 3.0}), ["s1_0"], {"s1_0": 8.0}, {"s1_0": "cut"}, 0.5
        )
    )
    assert len(cues) == 2
    assert cues[1][0] >= cues[0][1]
    assert cues[0][0] == 0.3  # 首条相对镜头起点留 lead_in


def test_srt_survives_missing_dubbing():
    """配音没跑成（失败或被预算熔断打断）时，字幕必须**一条不少**。

    这就是把字幕条目来源从配音清单换成剧本的原因。旧实现是 `for ln in audio_lines`：
    m5 一 break，剩下的句子就从成片字幕里消失 —— 画面正常、声音正常、只有字幕少了，
    而看板上没有任何一条记录会说"这几句字幕没了"（本项目反复记过"静默少东西"那类账）。
    """
    script = _script_with([("s1_0", ["第一句"], 3.0), ("s2_0", ["第二句"], 3.0)])
    order, durs = ["s1_0", "s2_0"], {"s1_0": 3.0, "s2_0": 3.0}
    with_dub = _parse_srt(build_srt(script, _dub(script, {}), order, durs, {}, 0.0))
    no_dub = _parse_srt(build_srt(script, [], order, durs, {}, 0.0))
    assert [c[2] for c in no_dub] == ["第一句", "第二句"] == [c[2] for c in with_dub]
    assert no_dub[0][1] - no_dub[0][0] >= 0.35, "没配音也要按字数估出可读时长，不能闪现"
    assert no_dub[1][0] >= no_dub[0][1], "没有配音时长也不能重叠"


def test_subtitle_and_title_card_use_the_same_font():
    """全片一种中文字体：字幕的 libass 家族名与标题卡的字体文件必须来自同一行配置。

    旧配置是两份各写各的：标题卡优先 msyh.ttc（微软雅黑）、字幕写死 SimHei（黑体）
    → 片名与对白字体不一致，观众一眼看得出。
    """
    from fastvideo4.modules.m7_edit import subtitle_style
    from fastvideo4.utils.image import CJK_FONT_CANDIDATES, cjk_font

    family, path = cjk_font()
    assert (family, path) == CJK_FONT_CANDIDATES[0] or (family, path) in CJK_FONT_CANDIDATES
    style = subtitle_style()
    assert f"Fontname={family}" in style, (style, family)
    # libass 的 force_style 用逗号分隔：家族名带空格会静默渲染失败（退回系统默认字体）
    assert " " not in family, f"字体家族名不能含空格：{family!r}"
    assert "PrimaryColour=&H00FFFFFF" in style and "Alignment=2" in style


def test_subtitle_is_songserif_smaller_and_not_fake_bold():
    """用户点名的三件事必须一起钉住：宋体、字号缩小、**不许**给宋体合成假粗。

    最后一条是换字体的连带，不是风格偏好：`simsun.ttc` 没有粗体字面，`Bold=1`
    只会让 libass 拉出一条假粗，缩小字号后宋体的细笔画就糊了。旧配置是
    SimHei（黑体）+ Bold=1 + Fontsize=12，那套里假粗无害，所以这三条必须同时成立。
    """
    from fastvideo4.modules.m7_edit import (
        SUBTITLE_FONT_SIZE,
        subtitle_font_family,
        subtitle_style,
    )
    from fastvideo4.utils.image import CJK_FONT_CANDIDATES

    assert CJK_FONT_CANDIDATES[0][0] == "SimSun", "候选表第一位就是全片那一款"
    assert "simsun" in CJK_FONT_CANDIDATES[0][1].lower()
    assert subtitle_font_family() == "SimSun", "本机没有 simsun.ttc 时这条 run 的观感与文档不符"
    assert SUBTITLE_FONT_SIZE < 12, f"用户要求缩小，字号却还停在 {SUBTITLE_FONT_SIZE}"
    style = subtitle_style()
    assert f"Fontsize={SUBTITLE_FONT_SIZE}" in style
    assert "Bold=0" in style, f"宋体不能开假粗：{style}"
    assert float(dict(p.split("=", 1) for p in style.split(","))["Outline"]) >= 1.5, (
        "关掉粗体后要靠描边撑可读性，描边不能一起缩"
    )


def test_generated_prompts_forbid_onscreen_text():
    """三条生成路径（首帧/运动/口型）都必须禁止画面文字 —— 字幕只有一个来源。"""
    from fastvideo4.core.config import load_config
    from fastvideo4.core.prompts import NO_ONSCREEN_TEXT
    from fastvideo4.modules.m4_shots import _motion_prompt
    from fastvideo4.modules.m6_talk import _scripted_prompt

    cfg = load_config(resolution="480P")
    assert "字幕" in cfg.negative_prompt and "text" in cfg.negative_prompt
    script = fake_script(BaseInfo(topic="文字"))
    shot = script.all_shots()[0]
    assert NO_ONSCREEN_TEXT in _motion_prompt(cfg, script, shot)
    # 口型/场景这一路：台词写进提示词的 C 链构造器（A 链的 `_no_text_prompt` 已随通道删除）
    char_map = {c.character_id: c for c in script.characters}
    assert NO_ONSCREEN_TEXT in _scripted_prompt(cfg, shot, char_map)
