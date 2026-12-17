"""片头/片尾标题卡的自适应排版：字不出界、字不丢、断行不错版。

旧实现只按画布高度定字号（`h × 0.07`）并额外加 18% 字距，**从头到尾没量过文字宽度**，
所以 9 个字的片名在 9:16（720×1280）上就已经两头出界被切掉。这里的每一条都对应一个
实测到的错版，而不是凭审美写的。
"""

from __future__ import annotations

import pytest

from fastvideo4.utils.image import (
    _NO_LINE_HEAD,
    _NO_LINE_TAIL,
    _TITLE_MAX_W,
    fit_text_block,
    make_title_card,
)

# 竖屏 / 更小的竖屏 / 横屏：判据是画布比例，三种都必须自适应
CANVASES = [(720, 1280), (480, 854), (1080, 1920), (1280, 720), (1920, 1080)]
TITLES = [
    "西游牛马记-第1集",  # 真实 run_20261105_105642 的片名（旧版就它出界）
    "一分钟看完女儿国",
    "《女儿国》加班风波（上）",
    "API 密钥泄漏排查指南 第二集",
    "取经结束一千年后，天庭裁员，师徒四人法力尽失，被迫下凡再就业",  # 极端：把梗概当片名
    "FastVideo4 生成",
    "- 完 -",
]


@pytest.mark.parametrize("canvas", CANVASES)
@pytest.mark.parametrize("title", TITLES)
def test_title_never_runs_off_the_canvas(canvas, title):
    """任何画幅、任何长度的片名，最宽一行都不许越过安全宽度（旧版这里直接画出界）。"""
    w, h = canvas
    fit = fit_text_block(title, (w, h))
    assert fit.width <= w * _TITLE_MAX_W + 0.5, (
        f"{w}x{h} 上 {title!r} 排到 {fit.width:.0f}px，超出安全宽 {w * _TITLE_MAX_W:.0f}px："
        f"{fit.lines}"
    )


@pytest.mark.parametrize("canvas", CANVASES)
@pytest.mark.parametrize("title", TITLES)
def test_fitting_never_drops_a_single_character(canvas, title):
    """**宁可多一行、字号小一点，也绝不裁掉用户的片名**（旧版是裁掉还不吭声）。"""
    w, h = canvas
    fit = fit_text_block(title, (w, h))
    assert "".join(fit.lines).replace(" ", "") == title.replace(" ", "")


@pytest.mark.parametrize("canvas", CANVASES)
def test_line_breaks_respect_cjk_typography(canvas):
    """断行不许产出错版：**折下去的行**行首不能是收尾标点/连接号；任何行尾不能是开括号。

    首行不受"行首禁令"约束 —— 片尾卡那行本来就写着「- 完 -」，以破折号开头是原文，
    不是断行断出来的。
    """
    for title in TITLES:
        lines = fit_text_block(title, canvas).lines
        assert lines, title
        for line in lines[1:]:
            assert line[0] not in _NO_LINE_HEAD, (title, lines)
        for line in lines:
            assert line[-1] not in _NO_LINE_TAIL, (title, lines)


@pytest.mark.parametrize("canvas", CANVASES)
def test_wrapping_never_leaves_a_single_orphan_character(canvas):
    """孤字不成行：末行只剩一个字（「一分钟看完女儿 / 国」）和标点开行是同一种错版。

    字号调小之后每行装得下更多字，这种断法反而更容易撞上，所以断行规则得自己兜住。
    """
    for title in [
        "一分钟看完女儿国",
        "西游牛马记第",
        "女儿国加班风波（上）",
        "西游牛马记-第1集",
        "取经结束一千年后，天庭裁员，师徒四人法力尽失，被迫下凡再就业",
    ]:
        lines = fit_text_block(title, canvas).lines
        if len(lines) > 1:
            assert len(lines[-1].strip()) >= 2, (canvas, title, lines)


def test_card_copy_is_generated_and_short_dash():
    """片头署名「生成」不是「出品」，片尾是「- 完 -」不是「—— 完 ——」—— 文案由用户定。"""
    from fastvideo4.modules.m7_edit import CARD_BRAND_LINE, CARD_END_LINE

    assert CARD_BRAND_LINE == "FastVideo4 生成"
    assert CARD_END_LINE == "- 完 -"


def test_short_title_keeps_the_big_font():
    """短片名不该被无谓地缩小：字号仍是首选的 5.5% 画布高（`_MAIN_SIZE_MAX`）。

    让步顺序是"字距 → 换行 → 字号"，所以只有前两级都让完才轮到缩字号。
    首选字号从 7% 调到 5.5%：1080×1920 上 134px 的片名（以及同样按主标题排的「- 完 -」）
    大到压住整张卡，实测反馈"字太大"。
    """
    w, h = 1080, 1920
    fit = fit_text_block("一分钟看完女儿国", (w, h))
    assert fit.size == int(h * 0.055), fit.size
    assert fit.spacing > 0, "字距是第一个让步的量，但短标题用不着让步"
    # 长片名：保住大字号，代价是分行 + 字距先归零
    long_fit = fit_text_block(
        "取经结束一千年后，天庭裁员，师徒四人法力尽失，被迫下凡再就业", (w, h)
    )
    assert len(long_fit.lines) >= 2
    assert long_fit.size < fit.size


def test_horizontal_and_vertical_share_one_rule():
    """同一句片名在竖屏与横屏上的字号都按画布高度取，观感一致（不是各写一套常量）。"""
    v = fit_text_block("西游牛马记-第1集", (1080, 1920))
    h = fit_text_block("西游牛马记-第1集", (1920, 1080))
    assert v.size == int(1920 * 0.055) or len(v.lines) > 1
    assert h.size == int(1080 * 0.055) or len(h.lines) > 1


def test_card_renders_and_reports_overflow(tmp_path):
    """真出一张图（走 PIL 全流程不报错），且放不下时要**报** overflow 而不是静默出界。"""
    png = make_title_card(
        tmp_path / "open.png", ["西游牛马记-第1集", "FastVideo4 生成"], size=(720, 1280)
    )
    assert png.is_file() and png.stat().st_size > 1000
    ok = fit_text_block("西游牛马记-第1集", (720, 1280))
    assert ok.overflow is False
    # 12 个字的短副标题在 480P 上会挤爆理想行数 → 必须如实报出来
    monster = "，".join(["超长片名兜底测试"] * 12)
    bad = fit_text_block(monster, (480, 854))
    assert bad.overflow is True and len(bad.lines) > 3


def test_card_title_never_uses_the_whole_synopsis():
    """片名兜底：剧本没填片名时取梗概**第一句**，而不是把 130 字的剧情简介画上屏幕。"""
    from fastvideo4.core.schema import BaseInfo, Script
    from fastvideo4.modules.m7_edit import TITLE_MAX_CHARS, card_title

    def s(title: str, topic: str) -> Script:
        return Script(
            base_info=BaseInfo(topic=topic, target_duration_sec=10),
            title=title,
            characters=[],
            scenes=[],
        )

    assert card_title(s("西游牛马记", "一千年后天庭裁员，师徒下凡再就业")) == "西游牛马记"
    fallback = card_title(s("", "一千年后天庭裁员，师徒四人法力尽失，被迫下凡再就业"))
    assert fallback == "一千年后天庭裁员", fallback  # 第一句，不是整段
    assert len(card_title(s("", "取" * 200))) <= TITLE_MAX_CHARS + 1
    assert card_title(s("", "")) == ""
