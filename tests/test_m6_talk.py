"""m6 口型（C 链）的三条结果路径：出片 / 缺首帧回退立绘 / 失败降级叠音。

A 链（wan2.2-s2v「图片+音频」）、B 链（videoretalk「运动片段+音频」）、wan2.7 的
driving_audio 以及双人镜头的 overlay 豁免分支，都随那些链路于 2026-11-04 删除；
`talk_mode` 现在只剩 `scripted_talk`（唯一出口型的链）与 `audio_overlay`（整步跳过）。

⚠ 断言里的 job_id 仍带 `s2v_` 前缀：那是 m6 的历史产物名，C 链现在就在生产它，
改名会让已有 run 的续跑判据失配 → 重复提交口型 = 重复花钱（见 m6 的注释）。
"""

from pathlib import Path

from fastvideo4.core.schema import BaseInfo, JobStatus
from fastvideo4.modules.m2_assets import build_assets
from fastvideo4.modules.m3_storyboard import build_storyboard
from fastvideo4.modules.m5_audio import synthesize_dialogues
from fastvideo4.modules.m6_talk import make_talk_clips
from fastvideo4.providers.fake import (
    FakeI2VProvider,
    FakeT2IProvider,
    FakeTalkProvider,
    FakeTTSProvider,
    fake_script,
)


async def _prep(cfg, storage, ledger, script=None):
    script = script or fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    frames = await build_storyboard(cfg, t2i, script, assets, storage, ledger)
    lines = await synthesize_dialogues(cfg, FakeTTSProvider(), script, storage, ledger)
    return script, assets, frames, lines


async def test_scripted_talk_generates_talk_clips(cfg, storage, ledger, jobs):
    """C 链主路径：每个有台词的镜头出一条自带音轨的口型片段，且不产生降级片段。

    `talks` 与 `fallbacks` 绝不能混装：fallbacks 走 clips 通道由 m7 叠对白音轨，
    装进 talks 就等于把无口型片段当成口型产物交付。
    """
    script, assets, frames, lines = await _prep(cfg, storage, ledger)
    cfg.talk_mode = "scripted_talk"
    talks, fallbacks = await make_talk_clips(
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
    assert len(talks) == 3  # 3 个对话镜头
    assert fallbacks == {}
    for p in talks.values():
        assert Path(p).exists()
    # 台词写在提示词里、模型自己发声 → 这条链**不该**有驱动音频输入
    assert not list(storage.dir("audio").glob("shot_*_driver.wav"))


async def test_legacy_ab_mode_string_runs_c_chain_not_silent(cfg, storage, ledger, jobs):
    """旧 run_meta 里的 A/B 模式串：按 C 链继续出片，绝不静默变成"没口型"。

    `talkmode.channel()` 对认不出的模式串回落到 scripted_talk（回落到 audio_overlay 就是
    把"要口型"悄悄改成"不做口型"，那正是这条链历史上烧过两次钱的形状）。这条用例钉住
    回落方向，也顺带保住"旧 run 的看板打得开、续跑不空转"。
    """
    script, assets, frames, lines = await _prep(cfg, storage, ledger)
    for legacy in ("s2v_direct", "v2v_overlay"):
        cfg.talk_mode = legacy
        talks, fallbacks = await make_talk_clips(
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
        assert len(talks) == 3, f"{legacy} 应经 C 链出片：{talks} / {fallbacks}"
        assert not [e for e in storage.read_events() if e.get("status") == "failed_fallback"]


async def test_talk_uses_character_asset_when_no_keyframe(cfg, storage, ledger, jobs):
    """无首帧时必须回退到角色立绘。

    这条分支的回归价值：一次 Edit 把 `_char_image` 的函数头替换成了另一个函数，
    残留在 `return` 之后的旧函数体语法合法（只是永远不可达），我的分支因此变成
    NameError —— 而**全套测试当时全绿**，因为只有缺首帧的镜头才会走这条路。
    所以这条分支必须有自己的一条用例，不能只靠"整体跑通"。
    """
    script, assets, _frames, lines = await _prep(cfg, storage, ledger)
    cfg.talk_mode = "scripted_talk"
    talks, fallbacks = await make_talk_clips(
        cfg,
        FakeTalkProvider(),
        FakeI2VProvider(),
        script,
        {},  # 首帧全缺 → 必须走 _char_image(assets_registry, shot.characters)
        assets,
        lines,
        storage,
        ledger,
        jobs,
    )
    assert len(talks) == 3, f"缺首帧不该让对白镜头整体降级：{fallbacks}"
    assert fallbacks == {}
    assert not [e for e in storage.read_events() if e.get("status") == "failed_fallback"]


async def test_audio_overlay_mode_skips(cfg, storage, ledger, jobs):
    """audio_overlay：整步跳过，连 provider 都不需要（教学零成本演示与消融用它）。"""
    script, assets, frames, lines = await _prep(cfg, storage, ledger)
    cfg.talk_mode = "audio_overlay"
    talks, fallbacks = await make_talk_clips(
        cfg, None, FakeI2VProvider(), script, frames, assets, lines, storage, ledger, jobs
    )
    assert talks == {} and fallbacks == {}


async def test_talk_failure_falls_back_to_overlay(cfg, storage, ledger, jobs):
    """口型全部失败 → 降级 I2V 片段进 clips 通道，由 m7 叠对白音轨（看板红标可见）。

    这是 C 链**唯一**的失败出口：第三方/跨形态的备用口型通道都已删除，所以
    "主通道挂了怎么办"只剩这一条路，必须有测试盯着（没有它，对白镜头会静默缺口型）。
    """
    script, assets, frames, lines = await _prep(cfg, storage, ledger)
    cfg.talk_mode = "scripted_talk"
    talks, fallbacks = await make_talk_clips(
        cfg,
        FakeTalkProvider(fail_first=999),
        FakeI2VProvider(),
        script,
        frames,
        assets,
        lines,
        storage,
        ledger,
        jobs,
    )
    # 降级片段走 clips 通道（无口型、无音轨）→ 由 m7 叠对白，绝不误装进 talks
    assert talks == {}
    assert len(fallbacks) == 3
    for p in fallbacks.values():
        assert Path(p).exists()
    assert [e for e in storage.read_events() if e.get("status") == "failed_fallback"]


async def test_transient_failure_retries_then_succeeds(cfg, storage, ledger, jobs):
    """瞬时失败重试一次即成功（此前无重试，一次失败整镜降级无口型）。"""
    script, assets, frames, lines = await _prep(cfg, storage, ledger)
    cfg.talk_mode = "scripted_talk"
    talks, fallbacks = await make_talk_clips(
        cfg,
        FakeTalkProvider(fail_first=1),
        FakeI2VProvider(),
        script,
        frames,
        assets,
        lines,
        storage,
        ledger,
        jobs,
    )
    assert fallbacks == {}
    assert len(talks) == 3
    # 首个镜头 attempt0 失败、attempt1 成功；台账各留痕
    assert jobs.get("s2v_s1_02_0").status is JobStatus.FAILED
    assert jobs.get("s2v_s1_02_1").status is JobStatus.SUCCEEDED
