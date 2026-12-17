"""两层划分的唯一判据：**场景 = 一个时空**，**分镜 = 场景内每段 ≤25s 的视频**。

三层名字必须先对齐，否则"分镜"这个词在本项目里同时指过两种东西：

| 本项目的叫法 | 是什么 | 谁生成它 |
|---|---|---|
| **场景** | 一个时空：同一个地方（同一时段）发生的连续剧情 | 剧本里的 scene（相邻同时空的多个 scene 在这里归并成一个场景） |
| **分镜** | 场景内**一段 ≤25s 的视频** = 一次 wan3.0 调用（`SceneGroup`、`clips/scene_*.mp4`） | 本模块按 25s 切出来 |
| **镜头** | 分镜内部 2–5 秒的画面单元（提示词里的 `第N个镜头[起-止秒]`） | 剧本里的 shot；官方文档把这一层也叫"分镜" |

为什么要中间这一层：一个场景被拆成一堆独立镜头各自生成时，镜头之间没有任何共享的运动
状态 —— 上一镜人站在左边、下一镜凭空出现在右边，硬切看起来就是瞬移。wan3.0 的原生解法
是**一次调用内多镜头叙事**（官方："在镜头间保持主体、场景、氛围一致"），所以生成单位从
"镜头"上移到"一个时空里的一段"。

划分规则（用户裁定，确定性、可测试，不依赖模型自觉）：

1. **场景 = 一段场景视频 = 一个时空**：同一个地方发生的就是同一个场景 →
   `time_space_runs` 把**相邻**且 `(location, time_of_day)` 相同的剧本 scene 归并成一个
   场景。LLM 常按"事件"而不是按"时空"分场，这一层就是把口径掰回时空。
2. **分镜 = 场景内每个 ≤25s 的视频**：场景总时长超过 `CLIP_CAP_SEC`(25s) 时按**镜头边界**
   切成多个分镜，**切段唯一的触发是时长**（镜头数超过 `MAX_SHOTS_PER_CLIP` 只在 note 里
   提醒，不再拆 —— 把一段没说完的对话从中间劈开更糟）。绝不切断单个镜头：那会切掉半句台词。
3. 分镜的 `windows` 给出每个镜头在本段内的起止秒 —— 字幕排布、逐镜头 QC、身份度量、
   "只重拍某一个镜头"的降级路径全靠它。

官方硬约束（不是实现偏好）：
- 单次时长 `duration ∈ [2, 30]` 秒（无视频输入时）；25s 是留给语音时长漂移与
  "拆段只能落在镜头边界上"的余量；
- 每个**镜头** 2–5 秒，各镜头首尾相接、不跳段不重叠；
- `reference_image` ≤10 张、`reference_audio` ≤5 段且总时长 ≤15 秒；
- `first_frame`/`last_frame` 与 `reference_*` **互斥** —— 所以"逐人锁脸的参考形态"与
  "拿上一段尾帧当首帧的串联形态"二选一（选哪条由 `choose_input_mode` 决定）。
  跨分镜的连续性目前**只靠同一张布景参考图 + 同一条风格锚**，官方给的两条串联路
  （首尾帧续接 / 视频延长 `duration=-1`）都还没接入。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastvideo4.core.schema import effective_cast

#: 官方 duration 上限（无视频输入时取值范围 [2,30] 的整数）——**物理约束**，超过服务端直接拒
MAX_CLIP_SEC = 30
#: 单次调用的**预算线**（用户裁定：单个视频片段的预估时长不超过 25s）。
#: 与 `AppConfig.clip_soft_cap_sec`（语音预算里那条软顶）**取同一个数**：改配置只改告警措辞，
#: 不改这里的分组结果 —— 分组是"产物文件名"级的决定，绝不能依赖某个调用点恰好读了配置。
#: 要调这条线就改本常量（所有调用点一起变），这也是上面那条"必须同一套切法"的实现方式。
#: 比物理上限低 5 秒不是保守，而是给两件事留余量：① 语音时长只是估算（有 ±15% 漂移）；
#: ② 拆分只能落在镜头边界上，凑不满上限是常态。
#: 这条线改了必须**所有** `group_scenes()` 调用点一起改：看板的场景卡、进度缺口、台账键
#: (`clips/scene_{gid}.mp4`) 与真正提交给 wan3.0 的分组的**必须是同一套切法**，
#: 否则界面列 3 段、实际出 2 段，缺口永远算不对（本项目反复出现的分歧根因）。
CLIP_CAP_SEC = 25.0
MIN_CLIP_SEC = 2
#: 官方分镜指南：每段 2–5 秒
SHOT_MIN_SEC = 2.0
SHOT_MAX_SEC = 5.0
#: **只是提醒线，不再决定切段**（用户裁定的第 2 条：切段唯一触发是时长超 25s）。
#: 官方综合示例是 15 秒 4 个分镜，一个分镜里塞太多镜头确实更难控，所以超过就在
#: `SceneGroup.note` 里说出来；但它不是拆分的理由 —— 把一段还没说完的对话从中间
#: 劈开，比"这一镜多了一点"糟得多。
MAX_SHOTS_PER_CLIP = 6
#: 参考素材预算（官方上限）：`reference_image` ≤10 张；`reference_audio` ≤5 段且总时长 ≤15 秒
MAX_REF_IMAGES = 10
MAX_REF_AUDIOS = 5
MAX_REF_AUDIO_TOTAL_SEC = 15.0
#: 每个角色的音色样本长度上限。取 4 秒是"够模型抓到音色、又能在 5 段/15 秒预算里
#: 塞下 3 个角色"的折中：短剧一个场景通常 2-3 人说话，超出的角色按出场顺序截断并留痕。
VOICE_REF_SEC = 4.0


@dataclass(frozen=True)
class SceneGroup:
    """一个**分镜** = 场景（一个时空）里的一段 ≤25s 视频 = 一次 wan3.0 调用。

    命名沿用 `SceneGroup`/`group_id`（产物文件名 `clips/scene_{gid}.mp4`、台账键、
    看板卡片都以它为键，改名的代价远大于收益），语义上它就是用户说的"分镜"：
    同一个场景切出来的各分镜共享 `scene_ids`（一张布景参考）与 `location`（同一时空）。
    """

    group_id: str
    scene_ids: tuple[str, ...]
    shot_ids: tuple[str, ...]
    duration: float
    location: str
    time_of_day: str
    characters: tuple[str, ...]
    #: shot_id → (片段内起点秒, 终点秒)。字幕/QC/身份度量/单镜头重拍都按它定位。
    windows: dict[str, tuple[float, float]] = field(default_factory=dict)
    #: 本分镜在**所属场景**里的序号（1 起）与场景的分镜总数。场景 ≤25s 时就是 1/1。
    #: 界面靠它把"scene_1p2"这种产物名翻回"场景1 · 分镜 2/4"。
    segment_no: int = 1
    segment_total: int = 1
    #: 被截断/拆分的说明（进事件与看板，别让用户猜为什么这里断开了）
    note: str = ""

    @property
    def shot_count(self) -> int:
        return len(self.shot_ids)

    @property
    def scene_root(self) -> str:
        """所属场景的 id。分镜名是 `{场景id}p{n}`（见 `_split_oversized`），按后缀剥。

        不用 `split("p")`：场景 id 自己就可能带 p（`spot_1` 会被切成 `spot`）。
        """
        suffix = f"p{self.segment_no}"
        gid = str(self.group_id)
        if self.segment_total > 1 and gid.endswith(suffix):
            return gid[: -len(suffix)]
        return gid


def _scene_key(scene: Any) -> tuple[str, str]:
    """判定"同一时空"的键：地点 + 时段。

    只用 location 会把"街道·日"和"街道·夜"并成一组 —— 那是两次布光，模型接不上。
    """
    return (str(scene.location or "").strip(), str(getattr(scene, "time_of_day", "") or "").strip())


#: "镜头已经离开本场"的判据：**位移动词 × 新空间名词 两个都必须命中**。
#: 只匹配名词会大面积误报 —— 第一版就是只查名词，于是"小红坐在窗边"（人还在咖啡馆里）
#: 被报成离场；只匹配动词也一样，"抬头看向窗外"不是换场。
#: **只用于报警，不用于自动改场**（见 `time_space_problems`）：误判一次改场的代价是
#: 多画一张布景图 + 多一次生成调用 + 剧情被劈开，而误报一句提示的代价是零。
_MOVE_VERBS = (
    "走进",
    "走入",
    "赶往",
    "赶到",
    "来到",
    "到达",
    "抵达",
    "回到",
    "离开",
    "冲出",
    "跑出",
    "走出",
    "奔入",
    "跑向",
    "飞向",
    "进门",
    "推门",
    "跨进",
    "踹出",
    "摔在",
    "落在",
    "驻足",
    "登上",
    "闯进",
    "闯入",
    "溜出",
)
_NEW_SPACE_WORDS = (
    "街头",
    "街边",
    "街上",
    "大街",
    "马路",
    "市场",
    "广场",
    "门口",
    "门外",
    "店内",
    "店里",
    "大堂",
    "大厅",
    "走廊",
    "电梯",
    "楼下",
    "楼上",
    "屋顶",
    "天台",
    "城外",
    "山脚",
    "河边",
    "湖边",
    "岸边",
    "车站",
    "机场",
    "码头",
    "巷口",
    "胡同",
    "荒原",
)


def time_space_problems(script: Any) -> list[str]:
    """规则①的执行缺口：**剧本里有一个 scene 装了不止一个地点**时说出来。

    为什么必须有这一条：`scene.location` 是这张布景参考图的唯一来源，而一个场景只有
    一张景。实测 run_20261105_105642 的一个 scene（标着"凌霄宝殿（现代办公室风）"）里
    写了南天门、都市街头、人才市场 —— 于是那 5 个分镜全部拿着办公室的空景当参考去画街头，
    提示词里还同时写着"场景：凌霄宝殿"和"摔在繁华的都市街头"。

    为什么只报警不自动改场：判据是文本线索，误判会把一场戏劈成两场（多画一张布景图、
    多一次生成调用、剧情被切开）；而报警是免费的。真正能自动改的形态是给**镜头**一个
    地点字段（`Shot.location`），那需要 m1 的输出契约与草稿协议同步改，是下一步。

    只报"这一镜提到了别的空间"，不猜那个空间叫什么：`location` 已经含该名词时不报
    （"都市街头"这场戏里写"街头"是正常的）。
    """
    problems: list[str] = []
    for scene in script.scenes:
        loc = str(scene.location or "")
        for shot in scene.shots or []:
            text = f"{shot.action or ''} {shot.camera or ''}"
            verbs = [v for v in _MOVE_VERBS if v in text]
            # 名词已经在这场的地点里 = 说的就是本场（"都市街头"这场戏里写"街头"不是离场）
            places = [w for w in _NEW_SPACE_WORDS if w in text and w not in loc]
            if verbs and places:
                problems.append(
                    f"{scene.scene_id}「{loc}」里的 {shot.shot_id} 写了"
                    f"「{verbs[0]}…{places[0]}」—— 人物已经离开本场。"
                    f"一个场景只有一张布景参考图，换地方请开新 scene（改 location 为新的地点）。"
                )
    return problems


def time_space_runs(script: Any) -> list[tuple[tuple[str, str], list[Any], list[Any]]]:
    """按用户裁定的场景定义把剧本归成"场景"：**场景 = 一个时空 = 同一个地方发生的连续剧情**。

    两条限制是刻意的：

    - **只合并相邻的**：同地点但中间隔了别的时空（街道·日 → 店内 → 街道·日）本来就是
      两段戏，跨段合并等于把时间线重排给模型看；
    - **只认 (地点, 时段) 完全相同**：`_scene_key` 少了时段就会把"街道·日"和"街道·夜"
      并成一场 —— 那是两次布光，模型接不上。

    LLM 把同一时空写成两个 scene（很常见：它按"事件"分场而不是按"时空"分场）在这里被
    纠正回来；反过来它把一个时空塞进多个 scene 也在这里合上。
    """
    runs: list[tuple[tuple[str, str], list[Any], list[Any]]] = []
    for scene in script.scenes:
        shots = list(scene.shots or [])
        if not shots:
            continue
        key = _scene_key(scene)
        if runs and runs[-1][0] == key:
            runs[-1][1].append(scene)
            runs[-1][2].extend(shots)
        else:
            runs.append((key, [scene], shots))
    return runs


def group_scenes(script: Any, *, max_clip_sec: float = CLIP_CAP_SEC) -> list[SceneGroup]:
    """两层划分（用户裁定的两条规则，代码里只此一份判据）：

    1. **场景 = 一段场景视频 = 一个时空**：同一个地方（同时段）发生的就是同一个场景，
       由 `time_space_runs` 把剧本里相邻同时空的 scene 归并成一个场景；
    2. **分镜 = 场景内每个 ≤25 秒的视频**：场景总时长超过 `CLIP_CAP_SEC`（25s，物理上限
       30s）时按镜头边界切成多个分镜（`scene_2p1`/`scene_2p2`…），**切段唯一的触发是时长**
       —— 不再因为"镜头数到了 6 个"就切（那是把一段完整的对话从中间劈开的借口）。

    合并场景不会把两个时空塞进一次调用（这正是当初撤掉合并的理由）：合并只决定"这些镜头
    属于同一场戏"，生成单位仍然是第 2 条切出来的分镜，每段照样 ≤25 秒。界面上因此是
    "场景 1 → 它的分镜 1/2/3"，而不是"场景2 的镜头挂在场景1 下面"那种无主状态。

    同一个场景切出来的各分镜共用**同一张布景参考图**（`scene_ids` 继承 + `plan_inputs`
    只取一张）—— 给每段另画一张场景图等于给同一场戏换布景。
    """
    groups: list[SceneGroup] = []
    for key, scenes, shots in time_space_runs(script):
        groups.append(_new_group(script, scenes, shots, key, groups, max_clip_sec=max_clip_sec))
    out: list[SceneGroup] = []
    for g in groups:
        out.extend(_split_oversized(g, max_clip_sec, script=script))
    return out


def _windows(shots: list[Any], start: float = 0.0) -> tuple[dict[str, tuple[float, float]], float]:
    win: dict[str, tuple[float, float]] = {}
    t = start
    for sh in shots:
        d = float(sh.duration_sec or 0)
        win[sh.shot_id] = (round(t, 3), round(t + d, 3))
        t += d
    return win, t


def _shots_of(script: Any, shot_ids: list[str]) -> list[Any]:
    """按镜头 id 取回镜头对象（保持传入顺序；剧本里查不到的直接跳过）。"""
    by_id = {sh.shot_id: sh for sh in script.all_shots()}
    return [by_id[sid] for sid in shot_ids if sid in by_id]


def _cast(script: Any, scene: Any, shots: list[Any]) -> tuple[str, ...]:
    """本组出场角色（**有序去重**）：决定发几张立绘参考。

    判据与 m3 首帧**同一份**（`schema.effective_cast`）：声明的在场 + 台词说话人 +
    画面/镜头文字里点名的人。以前这里只看前两项，于是"八戒张大嘴巴，沙僧险些跪倒，
    悟空默默后退一步"这种**只入画不说话**的人根本拿不到参考图 —— 同一张脸在首帧里是
    锁住的，在场景片段里却交给模型自由发挥，一致性从源头就分成两套口径
    （实测 run_20261015_220939 场景4：画面点名 5 人，只发了 2 张立绘）。

    音色样本不走这条放宽的路：**只给说话人**（`plan_inputs` 按 dialogues 取），
    不会说话的人发了音色样本也是白占官方 5 段 / 总 15 秒的预算。

    传进来的是**本组**的镜头（一场戏拆成多段时每段各算一次），所以"这一段画面里有谁"
    与"发几张立绘"永远同源；见 `_split_oversized`。
    """
    seen: list[str] = []
    for sh in shots:
        for cid in effective_cast(script, sh)[0]:  # type: ignore[arg-type]
            if cid and cid not in seen:
                seen.append(cid)
    return tuple(seen)


def _new_group(
    script: Any,
    scenes: list[Any],
    shots: list[Any],
    key: tuple[str, str],
    prev: list[SceneGroup],
    *,
    max_clip_sec: float = CLIP_CAP_SEC,
) -> SceneGroup:
    """一个场景（= 一个时空）的初始分组；超过预算线交给 `_split_oversized` 切成分镜。

    `scenes` 是 `time_space_runs` 归并后同属这一个时空的剧本场景（通常就一个，
    LLM 按事件分场时会得到多个）。`group_id` 取**第一个**剧本场景的 id：产物文件名
    (`clips/scene_{gid}.mp4`)、台账键、看板卡片都靠它，必须稳定可复现。
    """
    win, total = _windows(shots)
    gid = str(scenes[0].scene_id)
    if any(g.group_id == gid for g in prev):
        gid = f"{gid}#{len(prev) + 1}"  # 剧本里 scene_id 撞了：加序号，否则产物互相覆盖
    merged = tuple(str(s.scene_id) for s in scenes)
    return SceneGroup(
        group_id=gid,
        scene_ids=merged,
        shot_ids=tuple(sh.shot_id for sh in shots),
        duration=round(total, 3),
        location=key[0],
        time_of_day=key[1],
        characters=_cast(script, scenes[0], shots),
        windows=win,
        note=""
        if total <= max_clip_sec
        else f"本场景 {total:.0f}s 超过单段预算 {max_clip_sec:.0f}s，按镜头边界切成多个分镜"
        + (f"（归并自 {'、'.join(merged)}）" if len(merged) > 1 else ""),
    )


def _split_oversized(g: SceneGroup, max_clip_sec: float, script: Any = None) -> list[SceneGroup]:
    """场景超过 25 秒时按**镜头边界**切成多个分镜（每个分镜 = 一段 ≤25s 的视频）。

    **切段唯一的触发是时长**（用户裁定的第 2 条）。以前这里还有一条
    `shot_count > MAX_SHOTS_PER_CLIP` 也会切，后果是"一段还没说完的对话"被镜头数
    从中劈开 —— 镜头数多本身不是问题（25 秒里塞 5 个 2-5 秒的镜头才正常），超时长才是。
    那条线现在只用来在 `note` 里说一声（官方综合示例是 15 秒 4 个分镜，超过确实更难控），
    不再决定切不切。

    时间轴按镜头时长重排；`scene_ids` 原样继承（一个场景一张布景参考）。

    **演员表按段重算**（给了 `script` 时）：以前各段直接继承整场的名单，理由是
    "省不下钱，反而可能把这一段没台词但入画的人漏掉"——那个理由由 `effective_cast`
    现在同样成立（它数的是"这一段画面里有谁"，含只入画不说话的人），但继承把**只在
    别段出画的人**也一起发了。实测 run_20261105_105642：一场 7 人的戏拆成 5 段，
    每段都发 7 张立绘，而各段真正出画的是 2/5/4/4/5 人。官方把"不要多余人物"列进
    常见负向就是因为这个：发了没人指派位置的参考图，模型就让人自己走进画面。
    `scene_ids` 继承不变（同一场戏只该有一张布景参考），只有人按段收。
    """
    if g.duration <= max_clip_sec:
        return [g]  # 唯一的切段触发：时长
    durs = {sid: round(e - s, 3) for sid, (s, e) in g.windows.items()}
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_dur = 0.0
    for sid in g.shot_ids:
        d = durs.get(sid, 0.0)
        if cur and cur_dur + d > max_clip_sec:
            chunks.append(cur)
            cur, cur_dur = [], 0.0
        cur.append(sid)
        cur_dur += d
    if cur:
        chunks.append(cur)
    if len(chunks) == 1:
        return [g]
    out: list[SceneGroup] = []
    for i, chunk in enumerate(chunks):
        win, total = _windows_from_durs(chunk, durs)
        out.append(
            SceneGroup(
                group_id=f"{g.group_id}p{i + 1}",
                scene_ids=g.scene_ids,
                shot_ids=tuple(chunk),
                duration=round(total, 3),
                location=g.location,
                time_of_day=g.time_of_day,
                # 只入画不说话的人照样拿到参考图（`effective_cast` 的判据），
                # 但**不在本段画面里的人不再发** —— 见函数 docstring。
                # 拿不到 script 的老调用方保持原行为（整场继承），不静默改语义。
                characters=_cast(script, None, _shots_of(script, chunk))
                if script is not None
                else g.characters,
                windows=win,
                segment_no=i + 1,
                segment_total=len(chunks),
                note=f"本场景 {g.duration:.0f}s 超过单段预算 {max_clip_sec:.0f}s，"
                f"按镜头边界切成 {len(chunks)} 个分镜（这是第 {i + 1} 个，"
                f"{total:.0f}s"
                + (f"，含 {len(chunk)} 个镜头" if len(chunk) > MAX_SHOTS_PER_CLIP else "")
                + "）",
            )
        )
    return out


def _windows_from_durs(
    shot_ids: list[str], durs: dict[str, float]
) -> tuple[dict[str, tuple[float, float]], float]:
    win: dict[str, tuple[float, float]] = {}
    t = 0.0
    for sid in shot_ids:
        d = durs.get(sid, 0.0)
        win[sid] = (round(t, 3), round(t + d, 3))
        t += d
    return win, t


@dataclass(frozen=True)
class RefPlan:
    """一次场景调用要发的参考素材，以及**编号**（提示词里按编号引用：图1/图2、音频1）。

    编号必须与 media 数组顺序一致：官方规定"素材按上传顺序编号，图片、视频、音频
    分别计数"，提示词写"唐僧的形象参考图2"就必须真的把唐僧立绘放在第 2 张。
    错位不会报错，只会让模型锁错脸 —— 那是最难查的一类失真。
    """

    images: tuple[tuple[str, Any], ...]  # (编号名 图1/图2…, 角色 id)
    #: 场景图参考，编号**接在角色立绘之后**（图N 连续）：官方示例就是
    # "人物参考图 + 场景参考"混在同一个 media 数组里按上传顺序编号
    scene_images: tuple[tuple[str, Any], ...] = ()
    audios: tuple[tuple[str, str], ...] = ()  # (编号名 音频1…, 角色 id)
    dropped_images: tuple[str, ...] = ()
    dropped_audios: tuple[str, ...] = ()
    #: `audios` 里**来自用户真人录音**的那些角色 id（其余是 m5 配音母带派生的）。
    #: 提示词要按这个分叉：真人录音该被当成音色的**权威**（"按音频N的音色说"），
    #: 而机造母带派生的样本旁边仍该留一句文字音色描述帮模型对齐。
    #: 不分开写就会出现"剧本说这是成年男声、录音却是女声"时两条指令互相打架。
    recorded: tuple[str, ...] = ()
    #: 有角色拿不到参考素材时必须说出来：少一张立绘 = 那个人的脸靠模型自由发挥
    note: str = ""

    def all_images(self) -> tuple[tuple[str, Any], ...]:
        """media 数组的真实顺序 = 提示词里 图N 的顺序。两者错位不会报错，只会锁错脸。"""
        return self.images + self.scene_images


def plan_references(
    group: SceneGroup,
    *,
    speakers: tuple[str, ...] | None = None,
    per_voice_sec: float = VOICE_REF_SEC,
    scene_ids: tuple[str, ...] | list[str] = (),
) -> RefPlan:
    """按官方预算分配参考素材：立绘 ≤10 张、音色 ≤5 段且总时长 ≤15 秒。

    取舍顺序是刻意的：
    - **立绘按出场顺序**取前 10 个（脸是最贵的失真项，m9 客观层就是量它）；
    - **音色按"本组有台词的角色"优先**，再按出场顺序补，最多 5 段；
      段数用完后再看总时长预算（5 段 × 4 秒 = 20 秒 > 15 秒 → 实际最多 3 段满长）。
    超预算的角色进 `dropped_*` 并写进 `note`，由调用方落事件/降级台账：
    静默丢参考素材 = 那个角色开始漂脸/漂音色，而台账和看板都看不出来。
    """
    cast = list(group.characters)
    images = tuple((f"图{i + 1}", cid) for i, cid in enumerate(cast[:MAX_REF_IMAGES]))
    dropped_images = tuple(cast[MAX_REF_IMAGES:])
    # 场景图接在立绘后面继续编号（官方：media 按上传顺序编号，图/视频/音频分别计数）。
    # 预算是**合起来** ≤10 张：立绘已经占满时场景图只能让位（脸比布景更贵）。
    scene_images: list[tuple[str, Any]] = []
    for sid in scene_ids:
        if len(images) + len(scene_images) >= MAX_REF_IMAGES:
            break
        scene_images.append((f"图{len(images) + len(scene_images) + 1}", sid))

    want_voices = [c for c in (speakers or ()) if c in cast]
    want_voices += [c for c in cast if c not in want_voices]
    audios: list[tuple[str, str]] = []
    dropped_audios: list[str] = []
    budget = MAX_REF_AUDIO_TOTAL_SEC
    for cid in want_voices:
        if len(audios) >= MAX_REF_AUDIOS or budget - per_voice_sec < 0:
            dropped_audios.append(cid)
            continue
        audios.append((f"音频{len(audios) + 1}", cid))
        budget -= per_voice_sec
    note = ""
    if dropped_images:
        note += f"立绘参考超 {MAX_REF_IMAGES} 张，未发：{'、'.join(dropped_images)}；"
    if dropped_audios:
        note += f"音色参考超预算（≤{MAX_REF_AUDIOS} 段且总 ≤{MAX_REF_AUDIO_TOTAL_SEC:g}s），未发：{'、'.join(dropped_audios)}；"
    if note:
        note += "这些角色的脸/音色由模型自由发挥，跨场景可能漂"
    # 全用关键字：RefPlan 字段顺序变过（加了 scene_images），位置参数会静默错位
    return RefPlan(
        images=images,
        scene_images=tuple(scene_images),
        audios=tuple(audios),
        dropped_images=dropped_images,
        dropped_audios=tuple(dropped_audios),
        note=note,
    )


#: 两种互斥的输入形态（官方：reference_* 与 first/last_frame 不能同发）
MODE_REFERENCE = "reference"  # 立绘+场景图+音色样本 + 多镜头提示词（主干，≈90%）
MODE_FIRST_LAST = "first_last"  # 首帧(+尾帧) + 提示词（串联/单镜头/无立绘，≈10%）


MODE_NONE = "none"


def choose_input_mode(
    group: SceneGroup,
    *,
    has_dialogue: bool = False,
    has_first_frames: bool = False,
    has_references: bool = True,
    forced: str = "auto",
) -> tuple[str, str]:
    """自动选这次调用走哪种输入形态，返回 (模式, 理由)。三条规则，按顺序判：

    1. **组内有对白 → 参考生视频**（角色图+场景图+音色样本）。有台词就需要音色参考，
       而 `reference_audio` 只有参考形态能发（与首尾帧官方互斥）；脸和声一起锁。
    2. **角色数 ≥2 → 参考生视频**。多角色同框时首尾帧只能锁两个瞬间的构图，
       锁不住"每个人是谁"；参考形态按编号逐人锁脸，避免特征串位。
    3. **其余（≤1 个角色且无对白）→ 首尾帧**。空镜/单人动作镜头没有身份与音色要锁，
       像素级锁起止构图最直接，也更便宜（少传一堆素材）。

    规则是确定性的（同一剧本同一配置永远选同一条路，结果才可复现、才可对账），
    不靠 LLM 判断：判据全是剧本里数得出来的事实（有无台词、几个角色）。

    `forced` 是人工覆盖（分镜视频界面里每组可改），覆盖时仍受**物理前提**约束：
    - 要首尾帧却没有首帧 → 退回参考；
    - 要参考却一张参考素材都没有（角色图/场景图在盘上都找不到）→ 退回首尾帧；
      两边都没有 → 返回 `MODE_NONE`，调用方必须降级并说清原因，**不能**带着空
      `references` 去撞 wan3.0 的规格守卫（实测那样只会得到"点了生成毫无反应"）。
    """
    char_count = len(group.characters)
    if forced == MODE_FIRST_LAST:
        if has_first_frames:
            return MODE_FIRST_LAST, "人工指定：首尾帧生成"
        if has_references:
            return (
                MODE_REFERENCE,
                "人工指定首尾帧，但本组还没有首帧 → 退回参考生视频（场景图当参考）",
            )
        return MODE_NONE, "人工指定首尾帧，但既没有首帧也没有参考素材 → 本组无法生成"
    if forced == MODE_REFERENCE:
        if has_references:
            return MODE_REFERENCE, "人工指定：角色图+场景图参考生成"
        if has_first_frames:
            return MODE_FIRST_LAST, "人工指定参考生成，但盘上没有可用的角色图/场景图 → 改走首尾帧"
        return MODE_NONE, "人工指定参考生成，但盘上没有参考素材也没有首帧 → 本组无法生成"
    if has_dialogue:
        if has_references:
            return (
                MODE_REFERENCE,
                "规则1：组内有对白 → 参考生成（音色参考只有这条路能发，脸与声一起锁）",
            )
        if has_first_frames:
            return (
                MODE_FIRST_LAST,
                "规则1 命中但盘上没有参考素材 → 退回首尾帧（口型仍由 wan3.0 自带）",
            )
        return MODE_NONE, "组内有对白，但既没有参考素材也没有首帧 → 本组无法生成"
    if char_count >= 2 and has_references:
        return MODE_REFERENCE, f"规则2：{char_count} 个角色同框 → 参考生成逐人锁脸"
    if has_first_frames:
        return MODE_FIRST_LAST, "规则3：单角色/无角色且无对白 → 首尾帧锁起止构图"
    if has_references:
        return MODE_REFERENCE, "规则3 命中但本组还没有首帧 → 退回参考生视频（场景图当参考）"
    return MODE_NONE, "规则3 命中，但既没有首帧也没有参考素材 → 本组无法生成"


def group_has_dialogue(script: Any, group: SceneGroup) -> bool:
    ids = set(group.shot_ids)
    return any(bool(sh.dialogues) for sh in script.all_shots() if sh.shot_id in ids)


def servable_groups(
    script: Any,
    groups: list[SceneGroup],
    *,
    talk_mode: str,
    i2v_model: str,
    scene_mode: str = "auto",
    force_scene: bool = True,
) -> list[SceneGroup]:
    """哪些组交给"wan3.0 一次调用直出一段场景视频"。

    **默认全部服务**（`force_scene=True`）：本项目的图生视频只有 wan3.0 系列，
    成片的每一段都应当是场景级产物 —— 组内多镜头由模型自己切，空间/服装/光线天然连续，
    口型也是 wan3.0 自带的。"首帧图 → 逐镜头片段"那条老路不再作为正常路径：
    它把一段戏切成若干互不连贯的短片，正是"镜头之间像瞬移"的根源。

    仍保留两个例外（判据来自 run_meta，老 run 要能续跑）：
    1. `scene_mode="off"`：一组都不服务（逐镜头兜底，仅历史 run 用）；
    2. `audio_overlay`（不做口型、对白镜头的画面由 m4 出运动片段、m7 叠音）：只服务
       **整组无对白**的组，否则场景路径与 m4/m6 会抢同一秒画面（重复付费或跳过口型）。
       旧 A/B 链的模式串已于 2026-11-04 随通道删除，`channel()` 会把它们规范成 C 链。

    ⚠ 这份判据**必须**与 `progress.scene_covered_shots` 同源 —— 后者直接调用本函数，
      两处各写一份就会出现"含对白的组算不算已被场景覆盖"的分叉：算 → m6 被跳过 →
      成片没口型；不算 → 场景路径与逐镜头路径双重付费。都是本项目实测踩过的形状。
    """
    from fastvideo4.core.talkmode import channel

    if scene_mode == "off":
        return []
    # 先规范化：历史串（s2v_direct/v2v_overlay）按现行默认（C 链）处理，不再有特殊分支
    c_chain = channel(talk_mode).mode == "scripted_talk"
    if not c_chain and not str(i2v_model or "").startswith("wan3.0"):
        return []  # 环里没有 wan3.0：画面不归场景路径
    if force_scene and c_chain:
        return list(groups)
    # 含对白的组**不能**算覆盖，否则 m6/叠音路径被跳过 → 成片没有口型。
    return [g for g in groups if not group_has_dialogue(script, g)]


def describe(groups: list[SceneGroup]) -> str:
    """一行人类可读的分组结论（CLI/看板用，避免用户对着 scene_id 猜）。"""
    return "、".join(
        f"{g.group_id}[{g.shot_count}镜/{g.duration:.0f}s/{'+'.join(g.scene_ids)}]" for g in groups
    )
