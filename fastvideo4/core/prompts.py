"""提示词模板加载器：prompts/<name>.md + {占位符} 渲染。

除模板渲染外，这里还放**跨模块共用的提示词片段**（`NO_ONSCREEN_TEXT` 一类）：
首帧、场景片段、口型三条链路对同一件事必须说同一句话，各写一份就一定会分叉。
"""

from __future__ import annotations

import re

from fastvideo4.core.config import PROMPTS_DIR

# 画面内禁止出现任何文字：字幕的唯一来源是 m7 用**剧本台词**烧录（字体、位置、时间轴
# 全部确定）。模型自己"画"字幕的代价是实测过的：错字、漏句、字体不受控，还会与我们
# 烧的那条叠成两层。所以每一条生成请求（首帧/运动/口型）都显式禁止画面文字。
NO_ONSCREEN_TEXT = "画面内不得出现任何字幕、文字、水印、台词或标题"

#: 结构级负向：这两条不来自用户配置，而是本管线的形状决定的（所以绝不能只写在可被用户
#: 改空的 `cfg.negative_prompt` 里）。判据来自官方《万相3.0视频生成Prompt指南》负向清单
#: 的"人物/画面"与"运镜"两档。
#: - 少发一张不该出现的人脸参考，代价是那个人凭空走进画面（实测：一场戏拆成 5 段，
#:   每段都发全部 7 个角色的立绘，只有 2-4 人真正出画）；
#: - 分镜之外的自插剪辑点，代价是 m7 按 `windows` 烧的字幕与画面错位。
NO_UNSPECITED_PEOPLE = "不要让未被上述分镜或【参考素材】点名的角色出现在画面里；背景群众按分镜描述"
NO_EXTRA_CUTS = "不要在上述分镜之外自行增加、删除或调换剪辑点，也不要中途插入额外镜头"

#: 角色卡 `外貌` 一栏的祈使句标记。**视频侧只吃描述，不吃指令**（见 `visual_anchor`）。
_EDIT_MARKERS: tuple[str, ...] = (
    "去掉",
    "去除",
    "除去",
    "删除",
    "移除",
    "擦掉",
    "擦除",
    "消除",
    "替换",
    "换成",
    "改成",
    "改为",
    "调整",
    "不变",
    "保持一致",
    "重新生成",
    "重绘",
    "再生成",
    "补画",
    "水印",
    "字幕",
    "logo",
    "角标",
    "白色背景",
    "纯白背景",
    "白底",
    "背景不变",
    "其他部分",
    "其余部分",
)


def visual_anchor(text: str) -> str:
    """从角色卡的 `外貌` 里只取出**能画进视频画面**的那部分描述。

    为什么必须有这一步：同一栏文字被两条链路消费，而它们的正确含义相反 ——

    - m2 把它当定妆照的**重绘指令**（`gen_mode=image2image`）："去掉图片中右下方的文字水印，
      保持角色外貌和服饰不变，纯白色背景"在这里完全正确，那正是人对一张已有图说的话；
    - m3/m4/m6 把它当视频画面的**外观锚**：同一句话进 wan3.0 就是事故 —— 它照着
      "纯白色背景"给角色配一块白布景（实测 run_20261105_105642：5 个场景组的提示词里
      各重复了 2-4 次这句话）。

    做法是按分句剔除祈使句，剩多少描述用多少（"红衣少女，去掉耳环" → "红衣少女"）；
    整栏都是指令时返回空串 —— 调用方据此只写角色名，那张脸本来就有 `图N` 立绘兜着，
    **宁可少写一句描述，也不能写一句反着指导画面的指令**。
    """
    text = (text or "").strip()
    if not text:
        return ""
    kept = [
        part.strip()
        for part in re.split(r"[，,、；;]", text)
        if part.strip() and not any(m in part for m in _EDIT_MARKERS)
    ]
    return "，".join(kept)


def render(name: str, **variables: object) -> str:
    """渲染提示词模板；缺失变量以空串填充（宽容模式，便于教学迭代）。"""
    path = PROMPTS_DIR / f"{name}.md"
    template = path.read_text(encoding="utf-8")
    try:
        return template.format(**variables)
    except KeyError:
        # 宽容模式: 逐变量替换, 未提供的占位符留空
        out = template
        import re

        for key in set(re.findall(r"\{(\w+)\}", template)):
            out = out.replace("{" + key + "}", str(variables.get(key, "")))
        return out


def render_strict(name: str, **variables: object) -> str:
    """严格渲染：有未替换占位符即抛错。

    度量/抽取类模板必须用它 —— render() 的宽容模式会把缺失字段静默渲染成空串，
    rubric 里出现"角色外貌文字描述："后面是空的这种致命残缺而无人察觉。
    """
    import re

    path = PROMPTS_DIR / f"{name}.md"
    template = path.read_text(encoding="utf-8")
    # 不用 str.format：度量模板里带 JSON 示例（{"face": bool, ...}），format 会把
    # 字面花括号当占位符。只替换 {标识符} 形态的真占位符。
    missing = sorted({k for k in re.findall(r"\{(\w+)\}", template) if k not in variables})
    if missing:
        raise KeyError(f"模板 {name} 缺变量: {missing}（传入: {sorted(variables)}）")
    out = template
    for k, v in variables.items():
        out = out.replace("{" + k + "}", str(v))
    leftover = sorted(set(re.findall(r"\{(\w+)\}", out)))
    if leftover:
        raise KeyError(f"模板 {name} 存在未替换占位符: {leftover}")
    return out
