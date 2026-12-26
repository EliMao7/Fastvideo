"""图像工具：占位图与片头/片尾标题卡生成。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# 全片**唯一**中文字体。候选按 (libass 家族名, 字体文件) 成对给出，第一个真实存在的
# 就是全片用的那一款 —— 字幕（libass 只认家族名）与标题卡（PIL 只认文件路径）必须来自
# 同一行配置，否则会出现"片名是微软雅黑、对白字幕是黑体"这种一眼可见的不一致
# （实测正是如此：旧标题卡优先 msyh.ttc，而字幕写死 SimHei）。
# ⚠ 家族名一律**不带空格**：libass 的 force_style 用逗号分隔键值，带空格的名字
#   （"Microsoft YaHei"）会静默渲染失败 → 字幕变成系统默认字体，没人发现。
#: 2026-11-23 用户点名要**宋体**，所以 SimSun 排第一（旧顺序是 SimHei 黑体）。
#: 换字体的连带后果记在这儿，免得下次只改这一行就以为完事了：simsun.ttc **没有粗体字面**，
#: libass 的 `Bold=1` 只会合成假粗，缩小字号后宋体的细笔画会糊成一团 —— 所以
#: `subtitle_style()` 同时把 Bold 关掉、描边加厚（见那个函数的注释）。
CJK_FONT_CANDIDATES: list[tuple[str, str]] = [
    ("SimSun", "C:/Windows/Fonts/simsun.ttc"),  # 宋体：用户指定
    ("SimHei", "C:/Windows/Fonts/simhei.ttf"),  # 黑体：宋体缺失时（Linux/macOS）
    ("KaiTi", "C:/Windows/Fonts/simkai.ttf"),
    ("WenQuanYiMicroHei", "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
    ("ArialUnicodeMS", "/Library/Fonts/Arial Unicode.ttf"),
]


def cjk_font() -> tuple[str, str]:
    """返回 (libass 家族名, 字体文件路径)；一个都没有时返回 ("", "")。"""
    for family, fp in CJK_FONT_CANDIDATES:
        if Path(fp).exists():
            return family, fp
    return "", ""


def _load_font(size: int):
    from PIL import ImageFont

    _family, fp = cjk_font()
    if fp:
        try:
            return ImageFont.truetype(fp, size)
        except Exception:  # noqa: BLE001  # 文件损坏/无权限时继续往下兜底
            pass
    for _family, alt in CJK_FONT_CANDIDATES:  # 首选读不动就逐个再试
        if Path(alt).exists():
            try:
                return ImageFont.truetype(alt, size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()  # pragma: no cover


def _draw_spaced(draw, text: str, cx: float, y: float, font, fill, spacing: float) -> float:
    """逐字绘制实现字距（PIL 无原生 letter-spacing），返回文本高度。"""
    widths = [draw.textlength(ch, font=font) for ch in text]
    total = sum(widths) + spacing * max(0, len(text) - 1)
    x = cx - total / 2
    for ch, wd in zip(text, widths):
        draw.text((x, y), ch, fill=fill, font=font)
        x += wd + spacing
    box = draw.textbbox((0, 0), text or "测", font=font)
    return box[3] - box[1]


#: 排版常量都是**画布比例**，所以 480P 与 1080P、竖屏与横屏用的是同一套判据。
_TITLE_MAX_W = 0.84  #: 一行文字允许占的最大宽度（留 8% 的左右安全边距，电视/手机都可能裁掉边缘）
_LINE_H = 1.30  #: 行高 = 字号 × 这个系数
_MAIN_SIZE_MAX = 0.055  #: 主标题首选字号。原来是 0.070 —— 1080×1920 上就是 134px，
#  「西游牛马记-第1集」这种十字片名直接顶满画面，片头/片尾都嫌压人；
#  片尾的「- 完 -」走的是同一档主标题字号，一起跟着降下来。
_MAIN_SIZE_MIN = 0.034  #: 主标题字号下限：再小就看不清了 —— 到下限仍放不下才考虑截断
#  （随首选字号等比下调，长片名可让步的区间不变）
_MAIN_LINES = 3
_SUB_SIZE_MAX = 0.032
_SUB_SIZE_MIN = 0.022
_SUB_LINES = 2
#: 断行优先级：这些标点**后面**是天然的断点（中文没有空格，只能靠语义边界）
_BREAK_AFTER = "，。！？；：、,.!?;:·—- "
#: 这些字符绝不能出现在**行首**（中文排版的硬规则：收尾标点、连接号被甩到下一行
#: 行首，就是明显的错版 —— 「西游牛马 / 记-第1集」里那个 `-` 就是这种）
_NO_LINE_HEAD = "，。！？；：、,.!?;:…—-·/％%、”’》）)】"
#: 这些字符绝不能出现在**行尾**（它的另一半在后面，把配对拆开同样是错版：
#: 「加班风波（ / 上）」就是这么来的 —— 开括号留在上一行末尾，闭括号孤零零一行）
_NO_LINE_TAIL = "（《“‘【“‘([{〈《「『"


def _glyph_width(draw, text: str, font, spacing: float) -> float:
    """逐字宽度之和 + 字距（与 `_draw_spaced` 的排版方式**完全一致**，否则量算会失配）。"""
    return sum(draw.textlength(ch, font=font) for ch in text) + spacing * max(0, len(text) - 1)


_UNIT_RE = re.compile(r"[A-Za-z0-9]+(?:[.'\-_/][A-Za-z0-9]+)*|\s+|.")


def _units(text: str) -> list[tuple[str, bool]]:
    """切成"最小不可分段 + 能不能在它前面断行"。

    为什么必须按段而不是按字数切行：按字数等分把 `API` 单独甩成一行、把"法力"切开，
    都是肉眼可见的错版。这里编码的是排版的基本事实：

    - 英文/数字连续串是**一个整体**（`API`、`2026`、`v1.2` 不许切开），只在词边界断行；
    - 中日韩每个字各自一段，天然可断；
    - 收尾标点（，。！？…）**必须黏住前一个字**，否则它会跑到下一行行首；
    - 空格只作为词间空隙保留在行内，行尾的空格由 `strip()` 去掉。
    """
    out: list[tuple[str, bool]] = []
    prev_tail = ""  # 上一段的最后一个非空格字符
    for m in _UNIT_RE.finditer(text):
        tok = m.group()
        if tok.isspace():
            out.append((tok, True))  # 空格自己可以在它前面断，但它永远是可断标记
            continue
        # 断行两条禁令：① 收尾标点/连接号不许开局 ② 上一段以开括号收尾时也不许在那儿断
        can_break = tok[0] not in _NO_LINE_HEAD and prev_tail not in _NO_LINE_TAIL
        out.append((tok, can_break))
        if tok.strip():
            prev_tail = tok.rstrip()[-1]
    if out:
        out[0] = (out[0][0], True)  # 第一段前面没有行可断，但它就是行首
    return out


def _wrap_units(draw, font, text: str, max_w: float, spacing: float, max_lines: int):
    """按**像素宽度**贪心断行（浏览器 word-wrap 的做法）。放不进 max_lines 行 → None。

    断点选择有三层：先退到最近的**可断位置**（不许切开英文词、不许让标点开行），
    再在这个位置往前的 6 段里找**标点之后**下刀 —— 语义边界优先于塞满一行；最后把
    只剩一个字的末行救回两个字（孤字不成行）。
    """
    units = _units(text)
    n = len(units)
    lines: list[str] = []
    i = 0
    while i < n:
        j = i
        while j < n:
            cand = "".join(u for u, _ in units[i : j + 1]).rstrip()
            if j > i and _glyph_width(draw, cand, font, spacing) > max_w:
                break
            j += 1
        end = min(j, n)  # n = 一路放得下，本行吃掉剩下的全部
        # 断点必须落在可断处：退到最近的一个
        while i + 1 < end < n and not units[end][1]:
            end -= 1
        # 语义优先：往回找最近的"标点之后"下刀（宁可行短一点，也不切开词）
        for probe in range(end, max(i + 1, end - 6), -1):
            prev_char = units[probe - 1][0].rstrip()[-1:]
            if probe < n and units[probe][1] and prev_char in _BREAK_AFTER and prev_char:
                end = probe
                break
        # 孤字不成行：贪心断行把末行塞得只剩一个字时（「一分钟看完女儿 / 国」），从上一行
        # 借一个字过去。字号调小之后每行装得更多，这种断法就更容易撞上 —— 和"标点开行"
        # 是同一条禁忌，只在**还能往回退**且退到的位置允许开局时才退（否则宁可留孤字）。
        if (
            end < n
            and end > i + 1
            and sum(len(u[0].strip()) for u in units[end:]) == 1
            and units[end - 1][1]
        ):
            end -= 1
        line = "".join(u for u, _ in units[i:end]).strip()
        if not line:  # 单个词就超宽（极长的英文串）：硬切一段，不许死循环
            end = i + 1
            line = units[i][0].strip()
        lines.append(line)
        i = end
        if len(lines) > max_lines:
            return None
    return lines or [text.strip()]


@dataclass(frozen=True)
class FittedText:
    """一段标题的排版结果：行、字号、字距、最宽行的像素宽。

    `overflow=True` 表示**降到字号下限、切到最多行数之后仍然放不下** —— 调用方必须
    说出来，不许悄悄把用户的片名裁掉（真正该改的是喂进来的文字太长，见 m7 的片名兜底）。
    """

    lines: list[str]
    size: int
    spacing: float
    width: float
    overflow: bool = False

    @property
    def height(self) -> float:
        return len(self.lines) * self.size * _LINE_H


def fit_text_block(
    text: str,
    canvas: tuple[int, int],
    *,
    size_max: float = _MAIN_SIZE_MAX,
    size_min: float = _MAIN_SIZE_MIN,
    max_lines: int = _MAIN_LINES,
    ratio: float = 0.18,
) -> FittedText:
    """**让文字自己适应画布**。让步顺序是固定的：字距 → 行数 → 字号。

    这就是"该缩字号还是该换行"的答案：**两个都要，但谁先牺牲是定死的。**

    1. **字距先让位**（0.18 → 0.09 → 0）：它对可读性影响最小。旧版写死"字号 × 0.18"，
       9 个字的片名光字距就多占 1.5 个字宽，溢出有一半责任在它。
    2. **行数由宽度自然决定**（上限 `max_lines`，断点按 `_wrap_units` 的语义规则挑）。
       换行保住了大字号的观感 —— 片头卡本来就该字大。
    3. **最后才降字号**，且有下限 `size_min`：一路缩字号会把 20 字的片名缩成看不清的小字。
    4. 到下限还塞不进 `max_lines` 行 → **不裁字**，把行数放开、如实报 `overflow=True`，
       由调用方说出来（旧版这时候是直接画出界，谁也不知道）。

    只做其中一件事都不成立：只缩字号 → 长片名看不清；只换行、不量宽度 → 一行三字换七行，
    整块冲出画面中线，比出界还难看。
    """
    from PIL import Image, ImageDraw

    text = " ".join(str(text or "").split())  # 折行与连续空格压平（不然断行会被骗）
    w, h = canvas
    max_w = w * _TITLE_MAX_W
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    start = max(8, int(h * size_max))
    floor = max(8, int(h * size_min))
    size = start
    while True:
        font = _load_font(size)
        for spacing in (size * ratio, size * ratio * 0.5, 0.0):
            lines = _wrap_units(probe, font, text, max_w, spacing, max_lines)
            if lines:
                width = max((_glyph_width(probe, ln, font, spacing) for ln in lines), default=0.0)
                return FittedText(lines=lines, size=size, spacing=spacing, width=width)
        if size <= floor:
            break
        size = max(floor, int(size * 0.92))
    # 下限字号 + 字距归零仍然超过 max_lines 行：宁可多几行也不丢字，并如实报出去
    font = _load_font(floor)
    lines = _wrap_units(probe, font, text, max_w, 0.0, 99) or [text]
    width = max((_glyph_width(probe, ln, font, 0.0) for ln in lines), default=0.0)
    return FittedText(
        lines=lines, size=floor, spacing=0.0, width=width, overflow=len(lines) > max_lines
    )


def make_title_card(
    path: Path,
    lines: list[str],
    size: tuple[int, int] = (540, 960),
    bg: str = "#0a0a0a",
    fg: str = "#f5f0e6",
) -> Path:
    """片头/片尾标题卡：暗色渐变 + 金色分隔线 + 字距排版（对齐院线片头观感）。

    每一行都过 `fit_text_block` 自适应（旧版只按画布高度定字号、从不量文字宽度，
    结果 9 个字的片名在 9:16 上就两头出界被切掉）。主标题最多 3 行、副标题 2 行。
    """
    from PIL import Image, ImageDraw

    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = size
    img = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(img)
    # 竖向暗色渐变（暖黑 → 纯黑），比纯黑底更有"电影感"
    top, bottom = (24, 19, 15), (4, 4, 5)
    for row in range(h):
        t = row / max(1, h - 1)
        draw.line(
            [(0, row), (w, row)],
            fill=tuple(int(a + (b - a) * t) for a, b in zip(top, bottom)),
        )
    blocks = [
        fit_text_block(
            text,
            (w, h),
            size_max=_MAIN_SIZE_MAX if i == 0 else _SUB_SIZE_MAX,
            size_min=_MAIN_SIZE_MIN if i == 0 else _SUB_SIZE_MIN,
            max_lines=_MAIN_LINES if i == 0 else _SUB_LINES,
            ratio=0.18 if i == 0 else 0.12,
        )
        for i, text in enumerate(lines)
    ]
    block_h = sum(b.height for b in blocks) + h * 0.03
    y = float(h / 2 - block_h / 2)
    gold = (201, 162, 39)
    for i, (block, _text) in enumerate(zip(blocks, lines)):
        fs = block.size
        font = _load_font(fs)
        colour = fg if i == 0 else (170, 160, 145)
        for ln in block.lines:
            _draw_spaced(draw, ln, w / 2, y, font, colour, spacing=block.spacing)
            y += fs * _LINE_H
        if i == 0:
            # 金色细分隔线只画在主标题下面
            y += h * 0.012
            lw = int(w * 0.3)
            draw.rectangle([w / 2 - lw / 2, y, w / 2 + lw / 2, y + max(2, h // 480)], fill=gold)
            y += h * 0.045
        else:
            y += h * 0.02
    img.save(path)
    return path


def make_placeholder_image(
    path: Path, label: str = "", color: str = "#355070", size=(540, 960)
) -> Path:
    """生成带文字标签的纯色占位图。"""
    from PIL import Image, ImageDraw

    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    if label:
        # 简单居中；中文用默认字体画不出时退化为色块，不影响流程
        try:
            text = label.encode("ascii", "ignore").decode() or "FAKE"
            box = draw.textbbox((0, 0), text)
            tw, th = box[2] - box[0], box[3] - box[1]
            draw.text(((size[0] - tw) / 2, (size[1] - th) / 2), text, fill="white")
        except Exception:
            pass
    # 加个边框便于肉眼分辨
    draw.rectangle([4, 4, size[0] - 5, size[1] - 5], outline="white", width=3)
    img.save(path)
    return path
