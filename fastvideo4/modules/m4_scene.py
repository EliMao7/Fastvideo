"""场景级提示词构造：一次 wan3.0 调用生成"一个场景的连贯多镜头片段"。

严格照官方多镜头模板写（`wan3-video-generation-prompt-guide`）：

    提示词 = 总体描述 + 镜头序号 + 时间戳 + 分镜内容
    各镜头首尾相接、不跳段不重叠，每段 2–5 秒
    素材按上传顺序编号：第 1 张图是图1、第 1 段音频是音频1

官方综合示例正是"参考生视频 + 多镜头 + 台词 + 音色参考 + 风格控制"写在同一次调用里，
所以这里把四件事拼成一段：

1. **总体描述**：题材/风格 + 场景（地点、时段）+ 总时长 + 画幅 —— 模型据此定基调；
2. **参考素材编号引用**：`图1` = 角色立绘（锁脸）、`音频1` = 角色音色样本（锁声）。
   编号必须与 media 数组顺序一致（`scenegroup.RefPlan` 负责排），错位不会报错，
   只会让模型锁错脸/错音色；
3. **逐镜头分镜**：`第N个镜头[起-止秒]` + 转场词 + 景别机位 + 外貌锚 + 动作 + 台词。
   台词逐字取剧本 `DialogueLine.text`（与 m7 烧字幕同源），说话动词按情绪档确定性映射；
4. **一致性要求**：同一角色全片长相/服装/音色不变，且**场景空间连续、走位衔接** ——
   最后这句是场景级生成相对逐镜头拼接的全部意义所在，漏了它就退化成"一次画多个镜头"。

台词块与音色锚**复用 m6 的实现**（`_scripted_lines_block` / `_timbre_anchor` /
`_speech_verb`）：这两条路径（单镜头 C 链、场景级）必须逐字同源，否则同一个角色在
两种模式下会拿到不同的说话动词或音色描述，跨模式的一致性就没了。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastvideo4.core import pause, voiceref
from fastvideo4.core.config import AppConfig
from fastvideo4.core.cost import CostLedger
from fastvideo4.core.jobs import JobStore
from fastvideo4.core.prompts import (
    NO_EXTRA_CUTS,
    NO_ONSCREEN_TEXT,
    NO_UNSPECITED_PEOPLE,
    visual_anchor,
)
from fastvideo4.core.scenegroup import (
    MAX_CLIP_SEC,
    MAX_REF_AUDIO_TOTAL_SEC,
    MAX_REF_AUDIOS,
    MAX_REF_IMAGES,
    MIN_CLIP_SEC,
    MODE_NONE,
    MODE_REFERENCE,
    SHOT_MAX_SEC,
    RefPlan,
    SceneGroup,
    choose_input_mode,
    group_scenes,
)
from fastvideo4.core.schema import (
    JobStatus,
    RunJob,
    Script,
    TransitionType,
    effective_cast,
)
from fastvideo4.core.storage import RunStorage, preserve_original
from fastvideo4.modules.m6_talk import _scripted_lines_block, _timbre_anchor
from fastvideo4.providers.base import (
    AccountGateError,
    CapabilityMismatchError,
    ProviderError,
    is_protocol_error,
    poll_until_done,
    price_key_for,
)

#: 剧本的 transition_out → 提示词里的转场词。官方示例就是在分镜开头写"硬切转场，固定机位"，
#: 模型据此决定切法；不写的话它会自己挑，同一段里可能忽而叠化忽而硬切。
_TRANSITION_WORD = {
    TransitionType.CUT: "硬切转场",
    TransitionType.DISSOLVE: "叠化转场",
    TransitionType.FADE: "淡出转场",
    TransitionType.SCENERY: "以空镜过渡",
}

#: 镜头类型 → 默认景别（剧本 camera 为空时兜底，避免"没有景别"让模型自己乱选）
_TYPE_FRAMING = {
    "dialogue": "中近景",
    "action": "中景",
    "scenery": "大远景空镜",
}


#: 提示词的板块分隔符：一个板块一行。这段提示词同时是**界面上给人读、给人改的东西**
#: （900+ 字挤成一行时，"只想改第 2 个镜头"要横向拖很久），换行对模型没有影响
#: （prompt 是自由文本，官方示例本身也是按板块分句写的）。
NL = chr(10)


def _ts(sec: float) -> str:
    """时间戳：整秒写整数，否则留一位小数（官方示例两种都出现过，混着写更易读错）。"""
    return str(int(sec)) if abs(sec - round(sec)) < 1e-6 else f"{sec:.1f}"


def _name_look(ch: Any) -> tuple[str, str]:
    """角色名与外貌锚。立绘卡缺失/字段为空时返回空串（调用方据此跳过），
    绝不写出 "None（None）" —— 那种垃圾进提示词，模型会照着画一个"叫 None 的人"。

    外貌走 `visual_anchor`：角色卡那一栏同时是 m2 的**重绘指令**（"去掉右下角水印，
    纯白色背景"在那里是对的），而视频侧照抄就会给角色配一块白布景。指令分句在这里
    被剔掉，只留描述；整栏都是指令时返回空串，调用方退化成"只写名字"（脸有 `图N` 兜着）。
    """
    if ch is None:
        return "", ""
    return (
        str(getattr(ch, "name", "") or ""),
        visual_anchor(str(getattr(ch, "appearance", "") or "")),
    )


def _end_punct(text: str) -> str:
    """补句号，但**不重复补**：剧本里的 action 常常已经带"。"，直接 + "。" 会写出
    "不肯移动。。"。提示词里出现双句号不会报错，只会白白吃掉 token 权重。"""
    t = (text or "").strip()
    if not t:
        return ""
    return t if t[-1] in "。！？；.!?" else t + "。"


def transition_word(shot: Any) -> str:
    t = shot.transition_out
    key = t if isinstance(t, TransitionType) else TransitionType(str(t or "cut"))
    return _TRANSITION_WORD.get(key, "硬切转场")


def scene_duration_sec(group: SceneGroup) -> int:
    """本次调用的 `duration`：官方要求整数且 ∈ [2,30]。

    向上取整而不是四舍五入：少给一秒会把最后一个镜头的尾巴切掉（听感是"话没说完"），
    多给半秒只是画面末尾多一点点静止，两害相权取其轻。
    """
    import math

    return int(min(MAX_CLIP_SEC, max(MIN_CLIP_SEC, math.ceil(group.duration - 1e-6))))


def reference_line(plan: RefPlan | None, char_map: dict, scene_names: dict | None = None) -> str:
    """参考素材的编号引用段。首尾帧形态（plan=None）不发参考素材 → 返回空串。

    `first_frame`/`last_frame` 与 `reference_image`/`reference_audio` 官方明写互斥，
    所以首尾帧形态的提示词里不能出现任何 图N/音频N。
    """
    scene_names = scene_names or {}
    if plan is None:
        return ""
    imgs = []
    for label, cid in plan.images:
        ch = char_map.get(cid)
        name = (getattr(ch, "name", "") if ch else "") or cid
        imgs.append(f"{name}的形象参考{label}")
    # 场景图接在立绘后继续编号：官方多主体示例就是"人物图N + 场景图M"混排指名，
    # 用途在提示词里切清楚，避免特征串位（把场景的配色串到人物衣服上）。
    # **场景图是空景背景（m2 产的场景概念图里没有人）**，必须明说"图中无人"：
    # 不说的话模型可能把空景理解成"画面里就该没有人"，或反过来把背景里
    # 不存在的路人脑补出来；人物长相一律以角色参考图为准。
    for label, sid in plan.scene_images:
        imgs.append(f"{scene_names.get(sid, sid)}的空景背景参考{label}（图中无人）")
    auds = []
    for label, cid in plan.audios:
        ch = char_map.get(cid)
        name = (getattr(ch, "name", "") if ch else "") or cid
        # 能出现在这里的**只有用户自己录的音**（`build_voice_refs` 已经只认录音）。
        # 所以这句「X 的音色参考音频N」现在是名实相符的 —— 旧版它可能指向一把机造嗓。
        auds.append(f"{name}的音色参考{label}（用户录制的真人音色）")
    parts = [p for p in ("，".join(imgs), "，".join(auds)) if p]
    if not parts:
        return ""
    # 板块标签已经是【参考素材】，正文里不再重复这四个字（否则读起来是
    # "【参考素材】参考素材：…"）。措辞其余部分保持官方指南的写法。
    return (
        "；".join(parts)
        + "。严格保持参考人物的长相、服装与音色；场景的空间结构、陈设与光线以背景参考图为准，"
        + "画面中的人物以角色参考图为准，不要照搬背景图里的人数（背景图是空景）。"
    )


def scene_prompt(
    cfg: Any,
    group: SceneGroup,
    script: Any,
    char_map: dict,
    ref_plan: RefPlan | None = None,
) -> str:
    """把一个场景组写成官方多镜头模板的提示词。

    `ref_plan=None`（首尾帧形态）时提示词里不出现任何"图N/音频N"引用：那种形态发不了
    参考素材（官方类型互斥），写了模型会去找不存在的素材。
    """
    shots = {sh.shot_id: sh for sh in script.all_shots()}
    ordered = [shots[sid] for sid in group.shot_ids if sid in shots]
    if not ordered:
        raise ValueError(f"场景组 {group.group_id} 的镜头在剧本里找不到")

    total = scene_duration_sec(group)
    # 风格取自**剧本的 base_info**（建任务时用户选的那个），不是 cfg —— cfg 上只有
    # 全局画风锚 style_suffix，没有 style 字段（写成 cfg.style 会直接 AttributeError）
    style = str(getattr(getattr(script, "base_info", None), "style", "") or "").strip()
    ratio = str(getattr(cfg, "aspect_ratio", "") or "9:16")
    screen = {"9:16": "竖屏 9:16", "16:9": "横屏 16:9", "1:1": "方形 1:1"}.get(ratio, ratio)
    # 板块前缀（【总体】【参考素材】…）是给**人**看的锚点：改哪一段一眼能找到，
    # 也让人核对"官方公式的每个板块都在"。板块内部的措辞仍按官方指南的原话写。
    head = [
        f"【总体】{style}短剧片段，共 {total} 秒，{screen}；"
        f"场景：{group.location or '室内'}，{group.time_of_day or '日'}。",
    ]
    if len(ordered) == 1:
        # 官方"单镜头不切分"给的原话就是 `生成单镜头 / 一镜到底`。不写这句，模型会
        # 自己决定要不要切 —— 一个 11 秒的镜头被它切成三段，而 m7 的字幕是按
        # `windows` 里那一个镜头的时间窗烧的，画与字必然错位。
        head.append(
            "【镜头】生成单镜头（一镜到底）：全片只有一个连续镜头，"
            "机位连续运动，不切镜、不加额外剪辑点。"
        )
    else:
        head.append(
            "【连贯】由下列分镜首尾相接构成一段连贯叙事，镜头之间空间连续、人物走位与上一镜头衔接，"
            "不要跳戏、不要重新布景。"
        )
    if ref_plan is None:
        # 首尾帧形态：发不了参考素材（官方互斥），提示词里也不能出现 图N/音频N
        head.append("【起止】画面严格从首帧开始、到尾帧结束（首尾帧已锁定起止构图）。")
    else:
        scene_names_map = {
            sc.scene_id: (sc.title or sc.location or sc.scene_id)
            for sc in getattr(script, "scenes", [])
        }
        ref = reference_line(ref_plan, char_map, scene_names_map)
        if ref:
            head.append(f"【参考素材】{ref}")

    # 人物外貌锚在**总体描述里写一次**，分镜里只点名 —— 官方综合示例就是这个形状。
    # 每个分镜都重抄一遍外貌会把提示词撑长一倍（5 镜 3 人 = 15 段重复），
    # 而重复描述对一致性没有额外帮助，反而挤占了动作与台词的权重。
    #
    # 名单必须走 `effective_cast`（与 `SceneGroup.characters` → 发几张立绘**同一份判据**）：
    # 只看 `shot.characters` 时，"八戒张大嘴巴、沙僧险些跪倒"里被画面点名却没被声明的人
    # 会拿到一张 `图N`，却在提示词里没有任何一处说他在哪 —— 那正是刚加进负向清单的
    # "未被点名的角色不许出现在画面里"要拦的形状，自己却先制造它。
    cast_ids = list(dict.fromkeys(cid for sh in ordered for cid in effective_cast(script, sh)[0]))
    people_desc = []
    for cid in cast_ids:
        nm, look = _name_look(char_map.get(cid))
        if not nm:
            continue
        people_desc.append(f"{nm}（{look}）" if look else nm)
    if people_desc:
        head.append(f"【人物】{'；'.join(people_desc)}。")

    # 台词上要绑定"按音频N的音色说"的角色：**只限用户真人录音的那些**。
    # 机造母带派生的样本仍配一句文字音色描述（下面 timbre 那条）—— 两者在同一段里并存时
    # 各管各的人，不会互相抵消。（`ref_plan=None` 的首尾帧形态发不了参考素材 → 空表）
    audio_of: dict[str, str] = {
        cid: label
        for label, cid in (ref_plan.audios if ref_plan is not None else ())
        if cid in (ref_plan.recorded if ref_plan is not None else ())
    }

    body: list[str] = []
    for i, sh in enumerate(ordered):
        start, end = group.windows.get(sh.shot_id, (0.0, 0.0))
        names = []
        # 同上：本镜画面里有谁按 `effective_cast` 数，声明的排在前面
        for cid in dict.fromkeys(effective_cast(script, sh)[0]):
            nm, _look = _name_look(char_map.get(cid))
            if nm:
                names.append(nm)
        stype = str(getattr(sh.type, "value", "") or sh.type or "")
        framing = (sh.camera or "").strip() or _TYPE_FRAMING.get(stype, "中景")
        lines = _scripted_lines_block(sh, char_map, audio_of)
        seg = [f"第{i + 1}个镜头[{_ts(start)}-{_ts(end)}秒]"]
        if i > 0:
            # 转场词取自**上一个镜头**的 transition_out（它描述的是"怎么切到下一镜"）
            seg.append(transition_word(ordered[i - 1]) + "，")
        seg.append(f"{framing}。")
        if names:
            # 不截断：以前只写前 4 个人，而第 5 个人的立绘照样发在 `图N` 里 —— 模型
            # 拿到一张没有指派过位置的脸，官方把它列进"不要多余人物"正是因为这样。
            seg.append(f"画面中人物：{'、'.join(names)}。")
        action = _end_punct((sh.action or "").strip())
        seg.append(action)
        if lines:
            seg.append(f"台词：{_end_punct(lines)}")
        # 官方分镜指南：每段 2–5 秒。台词长的镜头会超（语音预算按字数抬时长，实测 11 秒），
        # 超出的一律显式声明"这是同一个连续镜头"，否则模型会在这一镜里自己加机位。
        if end - start > SHOT_MAX_SEC + 1e-6:
            seg.append(
                f"（本镜头 {end - start:g} 秒是同一个连续镜头，动作与说话在里面连着演完，"
                "不要在中途换机位或插入新镜头）"
            )
        body.append("".join(p for p in seg if p))

    # 音色锚按**整组**给一次（不是每镜头重复）：同一角色在整段里必须是同一副嗓子。
    # 只覆盖说话人：不发 音频N 也不开口的人写一句音色没有用，反而让模型以为
    # 这里有第四副嗓子要对（实测 run_20261105_105642 scene_1p3：只发了 3 段音色参考，
    # 文字锚却写了 4 个人的声音）。
    speaking = list(
        dict.fromkeys(
            d.character_id for sh in ordered for d in sh.dialogues if (d.text or "").strip()
        )
    )
    locked = {cid for _label, cid in (ref_plan.audios if ref_plan is not None else ())}
    # **有真人录音的人不再写文字音色锚**。这条以前是写的（"玉帝的声音：成年男声，中低音"），
    # 于是同一份提示词里同时存在两条对同一个嗓子的指令：样本 + 按剧本性别年龄猜出来的描述。
    # 剧本与录音不一致时（用女声配男角色、小孩声配大人）两者直接打架，而文字那条是
    # 模型更容易服从的一种 —— 实测 run_20261117_174928 里录音 157Hz、成片 203Hz，
    # 与"成年男声，中低音"这句的描述方向一致。有样本就以样本为准，别再补一句猜测。
    recorded_ids = set(ref_plan.recorded if ref_plan is not None else ())
    timbre = _timbre_anchor(char_map, [c for c in speaking if c not in recorded_ids])
    # 拿到 `音频N` 的人，嗓子已被音色样本（用户录音或 TTS 派生）锁住；**没拿到的人必须
    # 在提示词里明说交给模型**：同一段里既给了 A 的真人录音、又对 B 一字不提时，模型常把
    # B 也往那段样本上靠（两个人一个嗓子）。官方向导"写不到的板块直接跳过"在音色这一项
    # 上并不安全 —— 这里"写不到"的是"别套用别人的样本"，而它只能显式写出来。
    free_names = [
        str(getattr(char_map.get(cid), "name", "") or cid) for cid in speaking if cid not in locked
    ]
    timbre_parts: list[str] = []
    if timbre:
        timbre_parts.append(f"{timbre}，同一角色在整段视频中音色不变。")
    # 有真人录音的人**不写文字音色锚**（上面 `timbre` 已经把他们排除），改说这一句：
    # 两条指令并存时文字那条更容易被服从，会把模型从样本上拉走（实测 run_20261117_174928：
    # 录音 157Hz、剧本写"成年男声，中低音"、成片 203Hz）。
    # 另外全员有录音时 `timbre` 会整条为空，"同一角色同一副嗓子"这条不变量也就没了，
    # 所以这里必须自己补一句，而不是让【音色】栏空着。
    locked_recorded = [
        str(getattr(char_map.get(cid), "name", "") or cid)
        for cid in speaking
        if cid in recorded_ids
    ]
    if locked_recorded:
        timbre_parts.append(
            f"{'、'.join(locked_recorded)}的声音严格以上面对应的 音频N（用户录制的真人语音）为准，"
            "不要按性别/年龄自行改造音色，同一角色在整段视频中保持这副嗓子。"
        )
    if ref_plan is not None and free_names:
        timbre_parts.append(
            f"{'、'.join(free_names)}没有音色参考样本，声音由模型自动生成，"
            "但该角色在全片保持同一副嗓子，不要套用上面任何一段 音频N 的音色。"
        )
    timbre_line = ("【音色】" + "".join(timbre_parts)) if timbre_parts else ""
    any_lines = bool(speaking)
    tail = [
        (
            # 官方向导给的是可命中的关键词 `口型同步 / Lip sync.`，光用中文散文描述
            # 等于把这句话埋在长段落里；两种写法都保留。
            "【口型】开口说话的人物口型与台词严格同步（口型同步 / Lip sync.），"
            "表情自然、头部有轻微动作；没有台词的人物保持闭口，不要给不出台词的人对口型。"
            if any_lines
            # 官方："不要台词：显式写 无台词 或 No dialogue.，否则模型会自行决定是否加入台词。"
            # 不写这句的后果很具体：它会给空镜配一句旁白，而 m7 烧的字幕里没有那句。
            else "【口型】无台词（No dialogue.）：全片无人说话，画面无口型动作，也不要加旁白。"
        ),
        timbre_line,
        "【一致性】全片保持同一角色的长相、发型、服装配色一致，不换脸、不换衣服、不改画幅。",
        # **显式关掉模型自带 BGM**。官方提示词指南把 BGM 分成三档，"什么都不写 = 由模型自选"
        # —— 而我们的成片是在 m7 统一混 BGM 的（bgm_volume + sidechain ducking，让对白压得住）。
        # 不写这句的后果很具体：三个场景各自配一套音乐，拼起来是双层音乐、且每切一次场景
        # 换一次配乐风格，正是"AI 短剧像拼接"的听感来源。指南给的原话是
        # 「无 bgm，只生成环境音和动作音」/「No background music.」，照抄。
        "【音乐】无背景音乐（BGM 由后期统一混入）：只保留台词、环境音与动作音。"
        "No background music.",
        f"【风格】{(cfg.style_suffix or '').strip()}" if (cfg.style_suffix or "").strip() else "",
        f"【禁止】{NO_ONSCREEN_TEXT}",
    ]
    # wan3.0 的 parameters 里**没有** negative_prompt，按参数发会被静默丢弃 → 折进提示词。
    # 用户那条清单排在最前（他的措辞优先），但两条**结构级**负向必须跟在后面且不受配置影响：
    # 它们防的是本管线自己的形状会带来的失真（一次调用多个镜头 → 模型自插剪辑点，把 m7
    # 的字幕时间轴顶歪；多发的脸参考 → 凭空走进画面的人）。清空配置也不能失效。
    # "未被点名的角色不要出现"只在**参考形态**说：首尾帧形态根本收不到参考素材，
    # 提它等于让模型去找一张不存在的图（`test_first_last_mode_never_mentions_reference_assets`
    # 钉的就是这条不变量），而那条链路上"画面里有谁"由首帧本身锁死。
    neg = "，".join(
        p
        for p in (
            (cfg.negative_prompt or "").strip(),
            NO_UNSPECITED_PEOPLE if ref_plan is not None else "",
            NO_EXTRA_CUTS,
        )
        if p
    )
    if neg:
        tail.append(f"【负向】{neg}。")
    # **按板块换行**，不是一整坨挤在一行：这段提示词是界面上给人读、给人改的（900+ 字），
    # 挤成一行时"改第 2 个镜头"要横向拖动才能找到位置。换行对模型无影响（prompt 是自由文本），
    # 官方示例也是按板块分句写的。
    return NL.join(p for p in (head + body + tail) if p).strip()


def _ref_path(assets: dict, storage: RunStorage | None, ov: dict, cid: str) -> Path | None:
    """某角色的参考图路径：覆盖选择（界面里换用某张候选立绘）优先，默认 char_{cid}.png。

    覆盖值必须是**盘上已存在的资产相对路径**（endpoint 校验过），这里只做解析：
    界面只允许"选已有的图"，不允许上传新图或改图 —— 改图是角色页的职责，
    在这里开放编辑会出现"这条片段锁的脸和角色页显示的脸不是同一张"的分裂。

    盘上没有就返回 None（调用方据此裁掉这张参考、并如实落进降级台账），
    绝不返回一个不存在的路径让 OSS 上传或本地守卫在半路炸掉。
    """
    from fastvideo4.core.assets import resolve_path

    rel = str((ov.get("char_images") or {}).get(cid) or "")
    if rel:
        p = resolve_path(storage, rel) if storage is not None else Path(rel)
        if p.is_file():
            return p
    if storage is None:
        return None
    return asset_image(assets, storage, f"char_{cid}")


def asset_image(assets: dict, storage: RunStorage, key: str) -> Path | None:
    """资产对应的盘上文件：登记表 uri 优先，登记表为空/uri 失效时回落到规范落盘位置。

    为什么要回落：`asset_registry.json` 只由 m2 写。用户在角色页/场景页**手动上传**
    图片时走的是 `PUT /artifacts`（只写文件 + uploads.json），于是盘上有图、登记表为空，
    本函数若只信登记表就会返回 None —— 参考形态拿着 0 张图去发 wan3.0，被本地规格守卫
    拦下，表现就是"点了生成毫无反应"（实测事故）。
    """
    from fastvideo4.core.assets import resolve_path

    a = assets.get(key)
    uri = str(getattr(a, "uri", "") or (a.get("uri", "") if isinstance(a, dict) else ""))
    p = resolve_path(storage, uri, fallback_rel=f"assets/{key}.png")
    return p if p.is_file() else None


def _ordered_refs(
    group: SceneGroup, assets: dict, ov: dict | None = None, storage: RunStorage | None = None
) -> tuple[list[str], list[str]]:
    """本组实际要发的立绘角色 id 与场景图 id（顺序 = 上传顺序 = 提示词编号顺序）。

    覆盖（界面选择）决定**子集与顺序**；不在覆盖里的按出场顺序。只保留盘上真有文件的。
    `storage` 给了才能做"登记表为空但盘上有图"的回落（手动上传场景的必用路径）。
    """
    ov = ov or {}
    # 人工增删过的名单是**权威**：以前这里与自动名单求交，界面刚加进去的角色会被
    # 静默丢掉（表现就是「加了没反应」）。真不能用的（盘上没图）由下面那关滤掉，
    # 编号仍由存活名单现算，不会出现"提示词说图3、media 里只有两张"。
    want_chars = [str(c) for c in (ov.get("char_refs") or [])]
    want_chars += [c for c in group.characters if c not in want_chars]
    # 先按**出场顺序**定出"谁该有参考图"，再只保留盘上有文件的。编号由**存活名单**现算
    # （调用方拿同一份列表同时生成提示词与 media 数组），所以缺一张只会少一个 图N，
    # 不会出现"提示词说图3、media 里只有两张"的错位。
    looks = [
        cid for cid in dict.fromkeys(want_chars) if _ref_path(assets, storage, ov, cid) is not None
    ]
    want_scenes = [s for s in (ov.get("scene_refs") or []) if s in group.scene_ids]
    want_scenes += [s for s in group.scene_ids if s not in want_scenes]
    scenes = [
        sid
        for sid in dict.fromkeys(want_scenes)
        if storage is None or asset_image(assets, storage, f"scene_{sid}") is not None
    ]
    # **一个场景一张布景参考**：`group.scene_ids` 现在是"同一个时空归并而来的多个剧本
    # 场景"（`_time_space_runs`），它们地点与时段完全相同，把每张都塞进 `reference_image`
    # 既占满官方 10 张的名额、又给模型几份互相不完全一致的同一间屋子的证据。
    # 人工在界面上点名要带哪几张时照旧全听人的。
    if not (ov.get("scene_refs") or []) and len(group.scene_ids) > 1 and scenes:
        scenes = scenes[:1]
    return looks, scenes


def scene_image_path(assets: dict, storage: RunStorage, sid: str) -> Path | None:
    """场景图（空景背景）的盘上路径 —— 与立绘同一套回落规则，别只信登记表。"""
    return asset_image(assets, storage, f"scene_{sid}")


@dataclass
class InputPlan:
    """一次场景级生成的**素材清单与形态决定**（生成与预览共用同一份，见下）。"""

    mode: str
    why: str
    speakers: tuple[str, ...]
    img_cids: list[str]
    scene_sids: list[str]
    audio_cids: list[str]
    ref_files: list[Path]
    plan: RefPlan
    got_voice: dict
    first_frame: Path | None
    last_frame_path: Path | None
    #: 外貌栏只有重绘指令、剥完之后什么都不剩的角色 id。
    #: 这些人在视频侧拿不到文字外观锚（脸靠 `图N` 立绘），必须说出来而不是静默降级。
    look_instruction_only: tuple[str, ...] = ()


def plan_inputs(
    cfg: AppConfig,
    storage: RunStorage,
    assets: dict,
    script: Script,
    group: SceneGroup,
    ov: dict | None = None,
    *,
    frames: dict[str, str] | None = None,
) -> InputPlan:
    """决定这一组发什么素材、走哪种形态、以及提示词里的 图N/音频N 编号。

    **必须是唯一一份实现**：面板上的提示词预览与真正提交给 wan3.0 的那份，只要各自算一遍，
    编号就必然分叉 —— 2026-10-14 实测过：预览写着"唐僧的音色参考音频1、猪八戒的音色参考音频2"，
    而盘上根本没有配音母带，实际请求里音频为空（提示词指向了不存在的素材编号，模型只会把
    锁声意图错配到别的素材上）。所以预览与生成都调这里，谁也不许另算一遍。

    顺序是刻意的：**先解析盘上真的有什么，再编号**。反过来（先写提示词再裁素材）就会
    出现"提示词说图3、media 里只有两张"，模型不报错，只把第三张的锁脸意图套到别的图上。
    """
    from fastvideo4.modules.m4_shots import _last_frame_path

    ov = ov or {}
    frames = frames or {}
    look_cids, scene_sids = _ordered_refs(group, assets, ov, storage)
    gshots = {sh.shot_id: sh for sh in script.all_shots() if sh.shot_id in set(group.shot_ids)}
    speakers = tuple(
        dict.fromkeys(
            d.character_id
            for sid in group.shot_ids
            for d in (gshots[sid].dialogues if sid in gshots else [])
        )
    )
    # 音色参考**只给本组真说话的人**：官方预算是 ≤5 段且总 ≤15 秒，发给一个在本段里
    # 不开口的人，等于挤掉一个真说话的人的锁声名额；而且提示词的【音色】块只描述说话人，
    # 多发的样本没有任何一处引用它（实测 run_20261016_185252：scene_2p2 只有 2 个说话人，
    # 却发了 4 段音色，总量顶到 16s 被服务端拒 → 整组不出片）。
    # 以前这里会把"其余角色按出场顺序补上"——那是角色名单还只有说话人时写的，
    # 名单放宽到"只入画的人"之后，这条补位就变成了纯浪费。
    voice_cids = [c for c in speakers if c in group.characters]
    got_voice, voice_skipped = voiceref.build_voice_refs(storage, voice_cids)

    # 官方 `reference_image` ≤10 张是**图+场景合起来**算的。以前先按 10 张塞立绘、
    # 剩下的位置才给场景图，于是 10 个角色的那场戏布景参考被整张挤掉：模型失去
    # "这个空间长什么样"的唯一依据，改按提示词里的地名现画一间 —— 与同场其它段落
    # 必然换布景（`scene_ids` 继承的初衷正是"一场戏一张景"）。
    # 现在**先给场景图留一个名额**，立绘用余下的位置：多一个没脸的角色比换一间屋子
    # 更容易被发现（m9 量的就是脸），而这里被裁掉的角色会进 dropped_images 落台账。
    scene_room = min(len(scene_sids), 1) if scene_sids else 0
    capped = list(look_cids[: MAX_REF_IMAGES - scene_room])
    scene_capped = scene_sids[: max(0, MAX_REF_IMAGES - len(capped))]
    char_files = [(c, _ref_path(assets, storage, ov, c)) for c in capped]
    scene_files = [(s, scene_image_path(assets, storage, s)) for s in scene_capped]
    img_cids = [c for c, pa in char_files if pa is not None]
    img_paths = [pa for _, pa in char_files if pa is not None]
    scene_sids = [s for s, pa in scene_files if pa is not None]
    scene_paths = [pa for _, pa in scene_files if pa is not None]
    audio_cids = [c for c in voice_cids if c in got_voice]
    # 发送前最后一道自查：官方 `reference_audio` ≤5 段且总 ≤15 秒。
    # `build_voice_refs` 已经按预算切过，这里只兜"样本比请求值长"这类意外 ——
    # 与其让请求发出去被服务端 400（整组不出片、用户只看到"点了没反应"），
    # 不如从尾部丢一段并留下台账。实测 run_20261016_185252 就是这么卡住 5 个场景组的。
    while audio_cids and not voiceref.within_budget({c: got_voice[c] for c in audio_cids}):
        dropped = audio_cids.pop()
        voice_skipped.append(
            f"{dropped}: 音色参考超官方预算（≤{MAX_REF_AUDIOS} 段且总 ≤{MAX_REF_AUDIO_TOTAL_SEC:g}s），未发"
        )
    plan = RefPlan(
        images=tuple((f"图{i + 1}", c) for i, c in enumerate(img_cids)),
        scene_images=tuple((f"图{len(img_cids) + i + 1}", s) for i, s in enumerate(scene_sids)),
        audios=tuple((f"音频{i + 1}", c) for i, c in enumerate(audio_cids)),
        # 哪些人的样本来自真人录音：提示词据此分叉（真人录音 → 台词上直接"按音频N的音色说"，
        # 并且不再补一句按性别年龄猜出来的文字音色，两条指令会互相打架）
        recorded=tuple(c for c in audio_cids if voiceref.user_voice_path(storage, c)),
        dropped_images=tuple(
            [c for c, pa in char_files if pa is None]
            + look_cids[len(capped) :]
            + [s for s, pa in scene_files if pa is None]
        ),
        dropped_audios=tuple(voice_skipped),
    )

    first_shot, last_shot = group.shot_ids[0], group.shot_ids[-1]
    first_frame = Path(frames[first_shot]) if frames.get(first_shot) else None
    last_frame_path = _last_frame_path(storage, last_shot) if cfg.use_last_frames else None
    mode, why = choose_input_mode(
        group,
        has_dialogue=bool(speakers),
        has_first_frames=first_frame is not None,
        has_references=bool(img_paths or scene_paths),
        forced=str(ov.get("mode") or cfg.scene_clip_mode or "auto"),
    )
    # 外貌栏整段都是重绘指令的角色（剥完什么都不剩）：视频侧对他就只剩名字 + 立绘。
    # 这件事必须说出来 —— 静默去掉一句"描述"，用户看到的却是"这个人怎么画得不像"。
    char_map = script.character_map()
    look_lost = tuple(
        cid
        for cid in dict.fromkeys(img_cids)
        if (
            str(getattr(char_map.get(cid), "appearance", "") or "").strip()
            and not visual_anchor(str(char_map[cid].appearance))
        )
    )

    return InputPlan(
        mode=mode,
        why=why,
        speakers=speakers,
        img_cids=img_cids,
        scene_sids=scene_sids,
        audio_cids=audio_cids,
        ref_files=img_paths + scene_paths,
        plan=plan,
        got_voice=got_voice,
        first_frame=first_frame,
        last_frame_path=last_frame_path,
        look_instruction_only=look_lost,
    )


async def generate_scene_clips(
    cfg: AppConfig,
    provider: Any,
    script: Script,
    assets: dict,
    storage: RunStorage,
    ledger: CostLedger,
    jobs: JobStore,
    *,
    frames: dict[str, str] | None = None,
    groups: list[SceneGroup] | None = None,
    only: set[str] | None = None,
    skip_existing: bool = True,
    overrides: dict[str, dict] | None = None,
) -> dict[str, str]:
    """每个场景组**一次调用**生成连贯多镜头片段 → `clips/scene_{gid}.mp4`。

    输入形态二选一（官方互斥，`choose_input_mode` 决定）：
    - `reference`：立绘 + 场景图（`reference_image`，编号即提示词里的 图N）+ 音色样本
      （`reference_audio`，音频N）+ 多镜头提示词。主干路径 —— 组内镜头由模型自己切，
      空间/服装/光线在组内天然连续；
    - `first_last`：首帧（+尾帧）+ 提示词。用于跨场景串联、单镜头组、以及没有立绘时。

    产物除视频外还落一份 `clips/scene_{gid}.json`：组内每个镜头的时间窗、实际发送的
    素材编号、模式与理由。m7 的字幕、m9 的逐镜头 QC/身份度量、以及"只重拍一个镜头"
    的降级路径全靠它 —— 没有这份映射，场景片段就是一块不可拆的黑箱。
    """
    from fastvideo4.providers.dashscope import actual_resolution_tier, billable_seconds

    frames = frames or {}
    groups = (
        groups
        if groups is not None
        else group_scenes(script)  # 预算线取 scenegroup.CLIP_CAP_SEC，与看板/进度同一套切法
    )
    char_map = script.character_map()
    out: dict[str, str] = {}

    for idx, group in enumerate(groups):
        gid = group.group_id
        dest = storage.path("clips", f"scene_{gid}.mp4")
        meta_path = storage.path("clips", f"scene_{gid}.json")
        rel = f"clips/scene_{gid}.mp4"
        if only is not None and gid not in only:
            if dest.exists():
                out[gid] = str(dest)
            continue
        # 盘上有片段就**不重买**，被血缘标记待重做也不例外 —— 这一步只补缺口。
        # 但"不重买"不等于"当没事发生"：stale 的含义是这段画面已不匹配当前剧本，
        # 所以每一次沿用都留下可查的证据（事件流 + 降级台账），否则用户是在不知情的
        # 情况下把旧剧本的画面剪进成片（本项目反复踩过的那类静默失效）。
        #
        # 唯一的例外是用户在卡片上点名重出**且这段确实被标记**（「↻ 重出」按钮）：
        # 不放过它，"点了什么都没发生"就贴在写着"点重出"的那张卡旁边。
        # 没被标记的片段即便点名也不重买 —— 手滑多点一次不该付两次钱（前端也会先拦，
        # 这里是后端兜底，CLI `scene-gen --group` 同样吃这条）。不另设全局开关：
        # 一个状态两个入口（删文件 / 拨开关）迟早互相说谎。
        named_redo = gid in (only or set()) and storage.is_stale(rel)
        if dest.exists() and skip_existing and not named_redo:
            out[gid] = str(dest)
            if not storage.is_stale(rel):
                storage.log_event("m4_scene", "scene_reuse", group=gid)
                continue
            storage.log_event(
                "m4_scene",
                "scene_stale_kept",
                group=gid,
                reason=storage.stale_reason(rel)[:160],
                hint="这段旧片段没有重新花钱，但它对应的那次上游改动不会出现在成片里",
            )
            storage.log_degradation(
                "scene",
                "scene_clip_kept_stale",
                f"场景 {gid} 的片段被血缘标记待重做，仍按原样沿用",
                impact=(
                    "成片这一段用的仍是**改动前**的画面/台词/布景；"
                    "要匹配当前剧本，点这段卡片上的「重出」"
                ),
            )
            continue

        ov = (overrides or {}).get(gid) or {}
        planned = plan_inputs(cfg, storage, assets, script, group, ov, frames=frames)
        img_cids = planned.img_cids
        scene_sids = planned.scene_sids
        audio_cids = planned.audio_cids
        plan = planned.plan
        speakers = planned.speakers
        first_frame = planned.first_frame
        last_frame_path = planned.last_frame_path
        mode, why = planned.mode, planned.why
        ref_files = planned.ref_files
        got_voice = planned.got_voice
        if mode == MODE_NONE:
            storage.log_event("m4_scene", "scene_no_input", group=gid, error=why[:200])
            storage.log_degradation(
                "scene",
                "scene_clip_no_input",
                why[:200],
                impact=f"场景 {gid} 未生成：盘上既没有可用的角色图/场景图，也没有本组首帧",
            )
            continue
        if planned.look_instruction_only:
            # 说清楚，别让用户只能猜"这个人怎么画得不像"：他的外貌栏整段都是
            # 给定妆照的重绘指令，视频侧剥掉指令后只剩名字，脸完全由 `图N` 立绘决定。
            storage.log_event(
                "m4_scene",
                "look_anchor_empty",
                group=gid,
                chars=list(planned.look_instruction_only),
                hint="这些角色的「外貌」一栏只写了重绘指令（如「去掉水印，纯白色背景」），"
                "视频提示词里没有可用的外观描述 → 请到角色页把它们改成真正的外貌描述",
            )
        # 界面里人工编辑过的提示词**逐字生效**（两种形态都允许编辑）：机器拼的模板是
        # 默认值，不是上限。编辑版落盘在 run_meta.scene_overrides，重跑可复现。
        prompt = str(ov.get("prompt") or "").strip() or scene_prompt(
            cfg,
            group,
            script,
            char_map,
            plan if mode == MODE_REFERENCE else None,
        )
        duration = scene_duration_sec(group)
        params: dict[str, Any] = {
            "prompt": prompt,
            "duration": duration,
            "resolution": cfg.i2v_resolution,
        }
        submit_image: Path | None = None
        if mode == MODE_REFERENCE:
            # 用**已经解析成功**的那批路径，且与 plan 的编号顺序同源（图N ↔ 数组第 N 项）。
            # 这里绝不再去 assets 里现查：查不到就会发出 references=[]，
            # 被本地规格守卫拦下（官方：参考形态必须至少一个素材），等于点了没反应。
            params["references"] = list(ref_files)
            params["voice_refs"] = [Path(got_voice[c]) for c in audio_cids]
        else:
            submit_image = first_frame
            params["last_frame"] = last_frame_path

        job_id = f"scene_{gid}"
        existing = jobs.get(job_id)
        # 复用条件必须带"不作废"：台账记的是"曾经成功"，而上游（角色图/剧本/人审决定）一变，
        # 盘上那段就已经是旧素材拍出来的了。只看"成功+文件在"会让重做请求被台账一句话吞掉
        # —— 表现是"点了重出，什么都没发生"。
        if (
            existing is not None
            and existing.status == JobStatus.SUCCEEDED
            and dest.exists()
            and not storage.is_stale(rel)
        ):
            out[gid] = str(dest)
            continue
        # **已提交但在途的任务：接着轮询，绝不重新提交。**
        # 服务重启、图恢复、或人工再点一次「生成」都会走到这里；重新提交等于为同一秒
        # 画面付第二次钱（场景片段一次 ¥5–17，这是本项目最贵的一类误操作）。
        resumed = (
            str(existing.output_uri or "")
            if (existing is not None and existing.status == JobStatus.RUNNING)
            else ""
        )

        # 成本到线 → **停下来问人**，而不是静默少出几段（实现见 core/pause.py）。
        # 注意 `resumed`：在途任务的**钱已经花出去了**，必须继续轮询把那段拿回来，
        # 只有"新的付费提交"要停 —— 所以守卫放在 resumed 之后、submit 之前。
        if not resumed and pause.stop_for_budget(storage, ledger, node="m4_scene", unit=gid):
            storage.log_degradation(
                "scene",
                "budget_pause",
                f"实时费用已达上限 ¥{pause.current_limit(storage):.2f}，"
                f"从场景 {gid} 起停止提交新的片段",
                impact="已完成的片段一个不动；确认继续后点「开始生成」从这里接着跑，不重复花钱",
            )
            break
        preserve_original(dest)  # 重出会覆盖那段已付费的画面：先留一份「最原始」给「恢复」
        if existing is None:
            # **先把任务行插进台账**：`jobs.update()` 只会 UPDATE 已存在的行，之前只调 update
            # 的写法让台账一直是空的 —— 于是 `jobs.get()` 永远返回 None，"跳过已提交任务"与
            # "在途任务续跑"两条保护全是死代码，服务重启后必然重新提交（同一秒画面付两次钱）。
            jobs.submit(
                RunJob(
                    job_id=job_id,
                    run_id=storage.run_id,
                    capability="talk" if speakers else "i2v",
                    provider=str(getattr(provider, "name", "")),
                    params={"group": gid, "mode": mode, "duration": duration},
                )
            )
        try:
            ext_id = resumed or await provider.submit(
                dest=dest, image=submit_image, audio=None, video=None, **params
            )
            if resumed:
                storage.log_event(
                    "m4_scene",
                    "scene_job_resume",
                    group=gid,
                    ext_id=resumed[:40],
                    hint="续跑：轮询已提交的任务，不重复提交",
                )
            jobs.update(job_id, status=JobStatus.RUNNING, output_uri=ext_id)
            status = await poll_until_done(
                provider.poll,
                ext_id,
                timeout_sec=cfg.i2v_poll_timeout_min * 60,
                fast_interval=2 if cfg.fake else 5,
                slow_interval=5 if cfg.fake else 15,
            )
        except AccountGateError:
            jobs.update(job_id, status=JobStatus.FAILED, error="account gate")
            raise  # 欠费/未开通：重试无意义，交上层处理（与 m6 同一口径）
        except CapabilityMismatchError as e:
            # 撞官方硬规格（素材超上限/互斥混发）：重试结果相同，立即止损并留痕
            jobs.update(job_id, status=JobStatus.FAILED, error=str(e)[:200])
            storage.log_event(
                "m4_scene",
                "scene_capability_mismatch",
                group=gid,
                mode=mode,
                error=str(e)[:200],
                hint="参考素材与首尾帧官方互斥；超上限应在 plan_references 里裁掉",
            )
            storage.log_degradation(
                "scene",
                "scene_clip_capability",
                str(e)[:200],
                impact=f"场景 {gid} 未生成（素材形态不被接受），该组镜头退回逐镜头路径",
            )
            continue
        except ProviderError as e:
            jobs.update(job_id, status=JobStatus.FAILED, error=str(e)[:200])
            if is_protocol_error(str(e)):
                storage.log_event(
                    "m4_scene", "scene_protocol_mismatch", group=gid, error=str(e)[:200]
                )
                storage.log_degradation(
                    "scene",
                    "scene_clip_protocol",
                    str(e)[:200],
                    impact=f"场景 {gid} 的 media 协议被拒，退回逐镜头路径",
                )
                continue
            raise
        if status.status != "succeeded" or not dest.exists():
            jobs.update(job_id, status=JobStatus.FAILED, error=str(status.error or "")[:200])
            storage.log_event(
                "m4_scene",
                "scene_failed",
                group=gid,
                mode=mode,
                error=str(status.error or "poll failed")[:200],
            )
            storage.log_degradation(
                "scene",
                "scene_clip_failed",
                str(status.error or "poll failed")[:200],
                impact=f"场景 {gid} 未出片，该组镜头退回逐镜头路径",
            )
            continue

        secs, qsrc = billable_seconds(status.usage, float(duration))
        billed_res = actual_resolution_tier(status.usage) or str(cfg.i2v_resolution)
        has_dialogue = bool(speakers)
        ledger.record(
            "talk" if has_dialogue else "i2v",
            provider.name,
            price_key_for(provider, billed_res),
            quantity=secs,
            note=f"scene:{gid}",
            meta={
                "quantity_source": qsrc,
                "billed_seconds": round(secs, 3),
                "requested_duration": duration,
                "resolution_requested": cfg.i2v_resolution,
                "resolution_billed": billed_res,
                "usage": dict(status.usage or {}),
                "mode": mode,
                "shots": len(group.shot_ids),
                "n_ref_images": len(img_cids) + len(scene_sids),
                "n_ref_audios": len(audio_cids),
            },
        )
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(
            json.dumps(
                {
                    "group_id": gid,
                    "scene_ids": list(group.scene_ids),
                    "shot_ids": list(group.shot_ids),
                    "windows": {k: list(v) for k, v in group.windows.items()},
                    "mode": mode,
                    "mode_reason": why,
                    "duration_sec": duration,
                    "billed_seconds": round(secs, 3),
                    "resolution_billed": billed_res,
                    "ref_images": [f"图{i + 1}={c}" for i, c in enumerate(img_cids)]
                    + [f"图{len(img_cids) + i + 1}=scene:{s}" for i, s in enumerate(scene_sids)],
                    "ref_audios": [f"音频{i + 1}={c}" for i, c in enumerate(audio_cids)],
                    "dropped": {
                        "images": list(plan.dropped_images),
                        "audios": list(plan.dropped_audios),
                    },
                    # 外貌栏只写了重绘指令、剥完没剩描述的角色：这段里他们的脸全靠立绘
                    "look_instruction_only": list(planned.look_instruction_only),
                    "prompt_chars": len(prompt),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        jobs.update(job_id, status=JobStatus.SUCCEEDED, output_uri=str(dest))
        storage.record_regeneration(
            rel,
            [f"assets/char_{c}.png" for c in img_cids]
            + [f"assets/scene_{s}.png" for s in scene_sids]
            + [f"audio/_voiceref_{c}.wav" for c in audio_cids]
            + ["script.json"],
            reason="场景片段重生成",
        )
        storage.log_event(
            "m4_scene",
            "scene_clip_gen",
            group=gid,
            mode=mode,
            why=why,
            shots=len(group.shot_ids),
            duration=duration,
            billed=round(secs, 3),
            res=billed_res,
            refs=len(img_cids) + len(scene_sids),
            voices=len(audio_cids),
        )
        out[gid] = str(dest)
        # 一组一次付费调用，整步可能连跑十几组：每组之后续一次心跳，
        # 否则长 run 会被僵尸锁回收逻辑误判成"进程死了"（锁超时=别人能插进来烧双份钱）
        try:
            from fastvideo4.core import tasklock

            tasklock.heartbeat(storage.root.parent)
        except Exception:  # noqa: BLE001  # 心跳失败不该中断已经付费的生成链
            pass
    return out


def _compose_frame_prompt(cfg: AppConfig, shot: Any, char_map: dict) -> str:
    """没有蒸馏稿时的首帧提示词兜底：外貌锚 + 动作 + 场景 + 风格，纯画面文本。"""
    people = []
    for cid in dict.fromkeys(list(shot.characters) + [d.character_id for d in shot.dialogues]):
        nm, look = _name_look(char_map.get(cid))
        if nm:
            people.append(f"{nm}（{look}）" if look else nm)
    parts = [
        (shot.action or "").strip(),
        f"画面中人物：{'；'.join(people[:4])}。" if people else "",
        f"镜头语言：{(shot.camera or '').strip() or '中景固定镜头'}。",
        (cfg.style_suffix or "").strip(),
        NO_ONSCREEN_TEXT,
    ]
    return " ".join(p for p in parts if p).strip()


def _first_last_prompts(cfg: AppConfig, group: SceneGroup, script: Any) -> tuple[str, str]:
    """首尾帧形态的**自动生成**提示词（界面可再编辑）。

    首帧取 m3 已蒸馏的 `visual_prompt`（没有就按外貌锚+动作兜底拼）；尾帧复用 m3 的
    `_last_frame_prompt` —— 它以同一份蒸馏稿为底、只把动作推进到结束状态。两份提示词
    同源是刻意的：首尾帧若不是"同一个人、同一个场景"，i2v 会在两张不相干的图之间硬插值。
    """
    from fastvideo4.modules.m3_storyboard import _last_frame_prompt

    shots = {sh.shot_id: sh for sh in script.all_shots()}
    first_sh = shots.get(group.shot_ids[0])
    last_sh = shots.get(group.shot_ids[-1])
    if first_sh is None or last_sh is None:
        return "", ""
    char_map = script.character_map()
    p_first = (first_sh.visual_prompt or "").strip() or _compose_frame_prompt(
        cfg, first_sh, char_map
    )
    return p_first, _last_frame_prompt(cfg, last_sh)


async def generate_group_frames(
    cfg: AppConfig,
    t2i: Any,
    group: SceneGroup,
    script: Any,
    storage: RunStorage,
    ledger: CostLedger,
    prompt_first: str,
    prompt_last: str,
) -> list[str]:
    """按提示词生成一组的首帧/尾帧图，落到 m3 的既有约定位置并登记血缘。

    与 m3 同位同血缘是刻意的：换立绘会连带作废它们、重跑 frames 步会补它们、
    界面删了它们进度会报缺口 —— 一套机制管所有来源的首尾帧，不分"谁画的"。
    """
    from fastvideo4.modules.m2_assets import size_for_aspect
    from fastvideo4.modules.m3_storyboard import _retry_gen, _stable_seed

    size = size_for_aspect(cfg.aspect_ratio, hi_res=cfg.resolution[0] >= 1080)
    shots = {sh.shot_id: sh for sh in script.all_shots()}
    made: list[str] = []
    for shot_id, prompt, suffix in (
        (group.shot_ids[0], prompt_first, ""),
        (group.shot_ids[-1], prompt_last, "_last"),
    ):
        shot = shots.get(shot_id)
        if shot is None:
            continue
        dest = storage.path("storyboard", f"shot_{shot_id}{suffix}.png")
        rel = f"storyboard/shot_{shot_id}{suffix}.png"
        cast = list(group.characters)
        seed = _stable_seed(shot, cfg.keyframe_seed_scope, cast)
        used_name, used_model, meta = await _retry_gen(
            t2i,
            prompt,
            dest,
            ledger,
            f"scene_frame:{group.group_id}{suffix}",
            size=size,
            negative_prompt=cfg.negative_prompt,
            seed=seed,
            ref_image=None,
            fallback=None,
            storage=storage,
        )
        if not dest.exists():
            continue
        made.append(rel)
        storage.record_regeneration(
            rel,
            [f"assets/char_{c}.png" for c in cast] + ["script.json"],
            reason="首尾帧重生成（界面）",
        )
        storage.log_event(
            "m4_scene",
            "scene_frame_gen",
            group=group.group_id,
            shot=shot_id,
            kind="first" if not suffix else "last",
            provider=used_name,
            model=used_model,
            prompt_chars=len(prompt),
        )
    return made
