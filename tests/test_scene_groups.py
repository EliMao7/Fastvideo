"""场景级生成单位（core/scenegroup）+ m1 的场景语义约束。

判据全部来自官方文档，不是实现偏好：
- 单次生成 `duration ∈ [2,30]` 秒；多镜头提示词要求"各镜头首尾相接、不跳段不重叠，
  **每段 2–5 秒**"；
- 场景切换的理由只能是换时空 —— 用户那条 run 的三个场景 `location` 全是
  "女儿国街道"，同一时空被拆成三次独立生成，连贯性在剧本阶段就碎了。
"""

from __future__ import annotations

from fastvideo4.core.config import AppConfig
from fastvideo4.core.scenegroup import (
    CLIP_CAP_SEC,
    MAX_CLIP_SEC,
    MAX_SHOTS_PER_CLIP,
    SHOT_MIN_SEC,
    describe,
    group_scenes,
)
from fastvideo4.core.schema import BaseInfo, DialogueLine, Scene, Script, Shot, ShotType


def _shot(sid: str, dur: float, *, dialogue: str = "", chars: list[str] | None = None) -> Shot:
    return Shot(
        shot_id=sid,
        scene_id=sid.split("_")[0],
        type=ShotType.DIALOGUE if dialogue else ShotType.ACTION,
        characters=chars or (["c1"] if dialogue else []),
        action=f"{sid} 动作",
        duration_sec=dur,
        dialogues=[DialogueLine(character_id=(chars or ["c1"])[0], text=dialogue)]
        if dialogue
        else [],
    )


def _scene(scene_id: str, location: str, tod: str, shots: list[Shot]) -> Scene:
    return Scene(scene_id=scene_id, title=scene_id, location=location, time_of_day=tod, shots=shots)


def _script(scenes: list[Scene]) -> Script:
    return Script(
        base_info=BaseInfo(topic="场景组"),
        characters=[
            {
                "character_id": "c1",
                "name": "甲",
                "appearance": "白衣男",  # type: ignore[list-item]
                "gender": "male",
                "age_band": "adult",
            }
        ],
        scenes=scenes,
    )


# ─────────────────── 规则①：场景 = 一个时空 = 同一个地方 ───────────────────
def test_same_time_space_scenes_merge_into_one_scene():
    """**同一个地方（同一时段）发生的连续剧情就是一个场景**（用户裁定的第 1 条）。

    LLM 按"事件"分场，同一间屋子里的三段对话常被写成 scene_1/2/3 —— 那是三个 scene，
    但只有一个时空。以前这里"绝不合并"，理由是界面上会出现"scene_2 的镜头挂在 scene_1
    下面"：那个顾虑由 `scene_ids` + `segment_no/segment_total` 承担（归属是写出来的，
    不是靠把一场戏切三次来假装），而不是靠顺着剧本的错误分场。

    合并也**不会**把两个时空塞进一次调用：生成单位仍然是规则②切出来的分镜（每段 ≤25s）。
    """
    script = _script(
        [
            _scene(
                "scene_1",
                "女儿国街道",
                "日",
                [_shot("shot_1_1", 4.0), _shot("shot_1_2", 5.0, dialogue="你听我说")],
            ),
            _scene(
                "scene_2",
                "女儿国街道",
                "日",
                [_shot("shot_2_1", 4.0, dialogue="师傅别走"), _shot("shot_2_2", 5.0)],
            ),
            _scene("scene_3", "女儿国街道", "日", [_shot("shot_3_1", 5.0, dialogue="菩萨看着呢")]),
        ]
    )
    groups = group_scenes(script)
    assert len(groups) == 1, describe(groups)  # 23s ≤ 25s → 一个场景就一个分镜
    g = groups[0]
    assert g.group_id == "scene_1" and g.scene_ids == ("scene_1", "scene_2", "scene_3")
    assert (g.segment_no, g.segment_total) == (1, 1)
    assert g.duration == 23.0 and g.scene_root == "scene_1"
    # 镜头按剧本顺序进同一个场景，一条不丢
    assert list(g.shot_ids) == ["shot_1_1", "shot_1_2", "shot_2_1", "shot_2_2", "shot_3_1"]
    # 时间窗从 0 起算、首尾相接（提示词里的 第N个镜头[起-止秒] 靠它）
    prev_end = 0.0
    for sid in g.shot_ids:
        s, e = g.windows[sid]
        assert s == prev_end, f"{sid} 起点 {s} 应接上一镜终点 {prev_end}"
        assert e > s
        prev_end = e
    assert prev_end == g.duration


def test_different_location_or_time_stays_separate():
    script = _script(
        [
            _scene("scene_1", "街道", "日", [_shot("shot_1_1", 4.0)]),
            _scene("scene_2", "宫殿", "日", [_shot("shot_2_1", 4.0)]),  # 换地点
            _scene("scene_3", "街道", "夜", [_shot("shot_3_1", 4.0)]),  # 同地点但换时段
        ]
    )
    groups = group_scenes(script)
    assert [g.scene_ids for g in groups] == [("scene_1",), ("scene_2",), ("scene_3",)]


def test_non_adjacent_same_location_does_not_merge():
    """隔着别的场景再回到同一地点 = 叙事上的回访，不能跟前面那组合并。"""
    script = _script(
        [
            _scene("scene_1", "街道", "日", [_shot("shot_1_1", 4.0)]),
            _scene("scene_2", "宫殿", "日", [_shot("shot_2_1", 4.0)]),
            _scene("scene_3", "街道", "日", [_shot("shot_3_1", 4.0)]),
        ]
    )
    groups = group_scenes(script)
    assert [g.scene_ids for g in groups] == [("scene_1",), ("scene_2",), ("scene_3",)]


# ─────────────────── 规则②：分镜 = 场景内每段 ≤25s 的视频 ───────────────────
def test_merged_scene_over_the_cap_splits_into_segments():
    """合并后的场景超过 25 秒 → 按镜头边界切成多个分镜，每个都 ≤25s。

    切段是"这个场景要几段视频"，不是"这是几场戏"：两段都还属于 scene_1
    （`scene_root`/`scene_ids` 一致），只是 25 秒是单次调用的预算线。
    """
    shots_a = [_shot(f"shot_1_{i}", 5.0) for i in range(1, 5)]  # 20s
    shots_b = [_shot(f"shot_2_{i}", 5.0) for i in range(1, 4)]  # 15s → 同一时空合计 35s
    script = _script(
        [
            _scene("scene_1", "街道", "日", shots_a),
            _scene("scene_2", "街道", "日", shots_b),
        ]
    )
    groups = group_scenes(script)
    assert [g.group_id for g in groups] == ["scene_1p1", "scene_1p2"], describe(groups)
    assert all(g.duration <= MAX_CLIP_SEC for g in groups)
    # 装满 25s 才切，不是"每个剧本 scene 一段"（旧写法会把 20/15 原样吐出来）
    assert [g.duration for g in groups] == [25.0, 10.0]
    for i, g in enumerate(groups, start=1):
        assert (g.segment_no, g.segment_total) == (i, 2)
        assert g.scene_root == "scene_1" and g.scene_ids == ("scene_1", "scene_2")
        assert g.note, "拆分必须留说明（进事件与看板，别让用户猜为什么这里断开了）"
    # 每个分镜的时间窗各自从 0 起算（它们是两次独立生成，字幕按段内时间烧）
    for g in groups:
        assert g.windows[g.shot_ids[0]][0] == 0.0


def test_single_oversized_scene_splits_on_shot_boundaries():
    """一个场景自己就超 30 秒 → 按**镜头边界**拆，绝不切断镜头（那会切掉半句台词）。"""
    shots = [_shot(f"shot_1_{i}", 5.0, dialogue=f"第{i}句台词") for i in range(1, 9)]  # 40s / 8 镜
    script = _script([_scene("scene_1", "街道", "日", shots)])
    groups = group_scenes(script)
    assert len(groups) == 2
    assert all(g.duration <= MAX_CLIP_SEC for g in groups)
    # 8 个镜头一个不少、顺序不变、不重复
    assert [sid for g in groups for sid in g.shot_ids] == [s.shot_id for s in shots]
    assert all(g.note for g in groups), "拆分必须留说明（进事件与看板）"


def test_shot_count_alone_never_splits_a_scene():
    """切段**只认时长**（用户裁定的第 2 条）：镜头多不是拆开的理由。

    旧逻辑里 `MAX_SHOTS_PER_CLIP=6` 也会切，于是 9 个 3 秒镜头（27s）被切成两段，
    而那段还没说完的对话就从中间被劈开了。镜头数超过提醒线现在只写进 `note`。
    """
    shots = [_shot(f"shot_1_{i}", 3.0) for i in range(1, 10)]  # 9 镜 / 27s > 25s
    script = _script([_scene("scene_1", "街道", "日", shots)])
    groups = group_scenes(script)
    assert [g.duration for g in groups] == [24.0, 3.0], describe(groups)
    # 第一段装了 8 个镜头（超过提醒线 6）却仍是一段：说明镜数没有参与切段
    assert groups[0].shot_count == 8 > MAX_SHOTS_PER_CLIP, [g.shot_count for g in groups]
    assert f"含 {groups[0].shot_count} 个镜头" in groups[0].note, "超过提醒线要说出来"
    # 25 秒以内的多镜头场景完全不切
    short = _script(
        [_scene("scene_1", "街道", "日", [_shot(f"shot_1_{i}", 2.5) for i in range(1, 10)])]
    )  # 9 镜 / 22.5s
    only = group_scenes(short)
    assert len(only) == 1 and only[0].shot_count == 9, describe(only)


def test_budget_estimate_walks_the_same_scenes_and_the_same_trigger():
    """预估分镜这一层必须与 `group_scenes` **走同一份判据**：按场景（时空）归因、只看时长。

    两处各自算一遍就会分叉，而分叉的代价是看板说"要 4 段"、实际出 3 段（预估成本跟着错）：

    - **归因**：以前预估按剧本里的 scene 逐场累计。规则①把相邻同时空的 scene 归并成一个
      场景之后，两个 10s 的同地点 scene 是**一个** 20s 场景 = 1 个分镜，按场归因会报 2 段。
    - **触发**：以前它还带 `MAX_SHOTS_PER_CLIP` 这条（与 `_split_oversized` 一起删的），
      25 秒以内、镜头再多也只该是 1 段。

    注意：预估按"内容需要多久"、切段按"剧本写了多久"，两者**不必相等**（作者写长了
    `apply_duration_floor` 只抬不压），所以这里钉的是判据同源，不是数字相等。
    """
    from fastvideo4.core.config import load_config
    from fastvideo4.core.voice_budget import budget

    cfg = load_config(dotenv_path="none.env")
    # ① 同一地点被写成两个 scene → 预估只认一个场景，归因不许按剧本 scene 双计
    merged = _script(
        [
            _scene(
                "scene_1",
                "街道",
                "日",
                [_shot(f"shot_1_{i}", 5.0, dialogue=f"甲{i}说一句话") for i in (1, 2)],
            ),
            _scene(
                "scene_2",
                "街道",
                "日",
                [_shot(f"shot_2_{i}", 5.0, dialogue=f"乙{i}说一句话") for i in (1, 2)],
            ),
        ]
    )
    fb = budget(merged, cfg)
    assert list(fb.scene_clips) == ["scene_1"], fb.scene_clips  # 键 = 场景，不是两个剧本 scene
    assert fb.clips_total == len(group_scenes(merged)) == 1, (fb.clips_total, group_scenes(merged))
    # 每一镜仍然记在自己原来的剧本 scene 上（逐镜告警与看板归因不许糊成一团）
    assert {s.scene_id for s in fb.shots} == {"scene_1", "scene_2"}, [s.scene_id for s in fb.shots]

    # ② 25 秒以内、镜头很多 → 只有一段（镜数不许参与切段，两边都不许）
    many = _script(
        [_scene("scene_1", "街道", "日", [_shot(f"shot_1_{i}", 2.5) for i in range(1, 10)])]
    )  # 9 镜 / 22.5s
    assert budget(many, cfg).clips_total == 1
    assert len(group_scenes(many)) == 1

    # ③ 换时空仍然是两件事：不许把两个场景估成一段
    two = _script(
        [
            _scene(
                "scene_1",
                "街道",
                "日",
                [_shot(f"shot_1_{i}", 5.0, dialogue=f"甲{i}说") for i in (1, 2)],
            ),
            _scene(
                "scene_2",
                "宫殿",
                "夜",
                [_shot(f"shot_2_{i}", 5.0, dialogue=f"乙{i}说") for i in (1, 2)],
            ),
        ]
    )
    assert sorted(budget(two, cfg).scene_clips) == ["scene_1", "scene_2"]
    assert len(group_scenes(two)) == 2


# ─────────────── 规则①的执行缺口：一个 scene 装了不止一个地点 ───────────────
def test_a_shot_that_leaves_the_place_is_flagged():
    """`scene.location` 是一张布景参考图的唯一来源，所以"本场里人物换了地方"必须被说出来。

    实测 run_20261105_105642：一个标着「凌霄宝殿（现代办公室风）」的 scene 里写了
    "被一脚踹出南天门，摔在繁华的都市街头"与"走进人才市场" —— 于是那 5 个分镜全部
    拿着办公室的空景当布景参考去画街头，提示词里同时写着两个地点。
    """
    from fastvideo4.core.scenegroup import time_space_problems

    script = _script(
        [
            _scene(
                "scene_1",
                "凌霄宝殿办公室",
                "日",
                [
                    _shot("shot_1_1", 4.0, dialogue="甲说"),
                    _shot("shot_1_2", 4.0),
                ],
            )
        ]
    )
    script.all_shots()[1].action = "师徒四人被一脚踹出南天门，摔在繁华的都市街头"
    problems = time_space_problems(script)
    assert len(problems) == 1, problems
    assert "shot_1_2" in problems[0] and "离开本场" in problems[0]
    assert "开新 scene" in problems[0], "报警要给出可执行的改法，不能只说有问题"


def test_sitting_by_a_window_is_not_changing_scenes():
    """**误报回归**：位移动词与新空间名词必须**同时**命中才算离场。

    第一版只查空间名词，于是"小红坐在窗边，抬头看向小明"（人还在咖啡馆里）被报成离场，
    还把 m1 的退回重试白白触发一轮。现在动词表与名词表要各自命中一条。
    """
    from fastvideo4.core.scenegroup import time_space_problems

    stay = _script([_scene("s2", "咖啡馆", "日", [_shot("s2_01", 4.0)])])
    stay.all_shots()[0].action = "小红坐在窗边，抬头看向窗外，手里端着咖啡"
    assert time_space_problems(stay) == []

    # 名词就在本场地点里 → 说的就是本场，不算离场
    same = _script([_scene("s3", "都市街头", "日", [_shot("s3_01", 4.0)])])
    same.all_shots()[0].action = "他走出门，来到街头，停下脚步"
    assert time_space_problems(same) == []


# ─────────────────────── 角色集合与参考素材预算 ───────────────────────
def test_group_cast_is_ordered_dedup_of_speakers_and_present_chars():
    """`characters` 决定发几张立绘参考、取谁的音色样本 → 必须有序去重、含说话人。"""
    script = _script(
        [
            _scene(
                "scene_1",
                "街道",
                "日",
                [
                    _shot("shot_1_1", 4.0, dialogue="甲说话", chars=["c1", "c2"]),
                    _shot("shot_1_2", 4.0, dialogue="乙说话", chars=["c2"]),
                ],
            ),
            _scene(
                "scene_2",
                "河岸边",
                "黄昏",
                [_shot("shot_2_1", 4.0, dialogue="丙说话", chars=["c3"])],
            ),
        ]
    )
    g = group_scenes(script)[0]
    assert g.characters == ("c1", "c2"), g.characters  # 换时空的 c3 归下一组，不混进来
    assert group_scenes(script)[1].characters == ("c3",)
    # reference_image 上限 10 张：超了要在生成前就说清楚，不能静默丢参考图（丢=脸漂）
    assert len(g.characters) <= 10


def test_duration_floor_only_raises_never_clamps():
    """旧的"钳进 2–5 秒"已删除：时长只在**装不下**时抬高，其余一律不动。

    为什么不再往下钳：镜头时长是人的节奏（6 秒的慢拍不是错误），而官方那句"每段 2–5 秒"
    管不住的实际问题只有一个 —— 一镜装不下自己的台词会被吞句尾。抬高就够了，压短是越权。
    """
    from fastvideo4.core import voice_budget
    from fastvideo4.core.config import load_config

    script = _script(
        [
            _scene(
                "scene_1",
                "街道",
                "日",
                [
                    _shot("shot_1_1", 6.0),
                    _shot("shot_1_2", 1.5),
                    _shot("shot_1_3", 4.0),
                ],
            )
        ]
    )
    out, notes = voice_budget.apply_duration_floor(script, load_config(dotenv_path="none.env"))
    durs = {sh.shot_id: sh.duration_sec for sh in out.all_shots()}
    assert durs["shot_1_1"] == 6.0, "写长了的不许压短"
    assert durs["shot_1_3"] == 4.0
    assert durs["shot_1_2"] >= SHOT_MIN_SEC, durs  # 1.5s 低于最小可行 → 抬
    assert len([n for n in notes if "→" in n]) == 1, notes


def test_grouping_splits_oversized_scene_without_touching_durations():
    """超过单段预算线是**拆段**，不是改时长（拆是物理约束，改是越权）。"""
    script = _script(
        [_scene("scene_1", "街道", "日", [_shot(f"shot_1_{i}", 6.0) for i in range(1, 7)])]
    )
    before = [sh.duration_sec for sh in script.all_shots()]
    groups = group_scenes(script)
    assert all(g.duration <= CLIP_CAP_SEC for g in groups), [g.duration for g in groups]
    assert sum(g.duration for g in groups) == sum(before), "分段不许吃掉或改动任何时长"
    assert [sh.duration_sec for sh in script.all_shots()] == before
    assert all(g.scene_ids == ("scene_1",) for g in groups), "拆段共用同一张场景图"


def test_split_segments_only_reference_who_is_actually_on_screen():
    """拆出来的每一段只发**本段画面里的人**的立绘，别段的人才不混进来。

    实测事故（run_20261105_105642）：一场 7 人的戏拆成 5 段，**每段都发 7 张立绘**，
    而各段真正出画的是 2/5/4/4/5 人。官方把"不要多余人物"列进常见负向清单就是因为
    这个：发一张没在任何分镜里指派过位置的脸，模型会自己安排他走进画面。
    收窄只按"本组镜头"算，判据仍是 `effective_cast`，所以只入画不说话的人照样有脸
    （那条由 `test_scene_cast.py` 钉住）；场景图仍是整场共用一张。
    """
    # 32 秒 > 预算线 25 秒 → 必须拆段；前半段只有甲，后半段是乙和"只入画不说话"的丙
    script = _script(
        [
            _scene(
                "scene_1",
                "街道",
                "日",
                [_shot(f"shot_1_{i}", 4.0, dialogue="甲说", chars=["c1"]) for i in range(1, 7)]
                + [
                    _shot("shot_1_7", 4.0, dialogue="乙说", chars=["c2"]),  # ← 甲不在这一段
                    _shot("shot_1_8", 4.0, chars=["c2", "c3"]),  # ← 丙只入画不说话
                ],
            )
        ]
    )
    groups = group_scenes(script)
    assert [g.group_id for g in groups] == ["scene_1p1", "scene_1p2"], [g.group_id for g in groups]
    assert groups[0].characters == ("c1",), groups[0].characters
    assert groups[1].characters == ("c2", "c3"), groups[1].characters
    assert all(g.scene_ids == ("scene_1",) for g in groups), "布景仍是那一张"
    assert [g.duration for g in groups] == [24.0, 8.0]
    # 拆段的名单收窄绝不许动时长与镜头归属（那是另一条不变量）
    assert [sid for g in groups for sid in g.shot_ids] == [f"shot_1_{i}" for i in range(1, 9)]


# ─────────────────────── 参考素材预算（官方硬上限）───────────────────────
# ─────────────────────── 输入形态自动选路 ───────────────────────
def test_rule1_dialogue_means_reference_mode():
    """规则1：组内有对白 → 参考生视频。音色参考只有这条路能发（与首尾帧官方互斥）。"""
    from fastvideo4.core.scenegroup import MODE_REFERENCE, choose_input_mode

    g = group_scenes(
        _script(
            [
                _scene(
                    "scene_1",
                    "街道",
                    "日",
                    [
                        _shot("shot_1_1", 4.0, dialogue="甲说"),
                        _shot("shot_1_2", 4.0, dialogue="乙说"),
                    ],
                )
            ]
        )
    )[0]
    mode, why = choose_input_mode(g, has_dialogue=True, has_first_frames=True)
    assert mode == MODE_REFERENCE and "规则1" in why
    # 单镜头但有台词也一样：丢嗓子比丢构图难发现得多
    g1 = group_scenes(
        _script(
            [
                _scene(
                    "scene_1",
                    "街道",
                    "日",
                    [
                        _shot("shot_1_1", 4.0, dialogue="甲说一句话"),
                    ],
                )
            ]
        )
    )[0]
    assert choose_input_mode(g1, has_dialogue=True, has_first_frames=True)[0] == MODE_REFERENCE


def test_rule2_multi_character_means_reference_mode():
    """规则2：≥2 个角色 → 参考生视频逐人锁脸（首尾帧只锁两个瞬间，锁不住"每个人是谁"）。"""
    from fastvideo4.core.scenegroup import MODE_REFERENCE, choose_input_mode

    g = group_scenes(
        _script(
            [
                _scene(
                    "scene_1",
                    "街道",
                    "日",
                    [
                        _shot("shot_1_1", 4.0, chars=["c1", "c2"]),
                    ],
                )
            ]
        )
    )[0]
    assert len(g.characters) == 2
    mode, why = choose_input_mode(g, has_dialogue=False, has_first_frames=True)
    assert mode == MODE_REFERENCE and "规则2" in why


def test_rule3_single_char_no_dialogue_means_first_last():
    """规则3：≤1 个角色且无对白 → 首尾帧锁起止构图（没有身份/音色要锁，且更便宜）。"""
    from fastvideo4.core.scenegroup import MODE_FIRST_LAST, MODE_REFERENCE, choose_input_mode

    g = group_scenes(
        _script(
            [
                _scene(
                    "scene_1",
                    "街道",
                    "日",
                    [
                        _shot("shot_1_1", 4.0, chars=["c1"]),
                    ],
                )
            ]
        )
    )[0]  # 单角色、无台词
    assert len(g.characters) == 1
    mode, why = choose_input_mode(g, has_dialogue=False, has_first_frames=True)
    assert mode == MODE_FIRST_LAST and "规则3" in why
    # 没有首帧时不能两条路都走不了：退回参考（场景图当参考素材）
    mode, why = choose_input_mode(g, has_dialogue=False, has_first_frames=False)
    assert mode == MODE_REFERENCE and "首帧" in why
    # 空镜（0 角色）同样落规则3
    g0 = group_scenes(
        _script(
            [
                _scene(
                    "scene_1",
                    "街道",
                    "日",
                    [
                        Shot(
                            shot_id="shot_1_1",
                            scene_id="scene_1",
                            type=ShotType.SCENERY,
                            action="空街",
                            duration_sec=4.0,
                        ),
                    ],
                )
            ]
        )
    )[0]
    assert len(g0.characters) == 0
    assert choose_input_mode(g0, has_first_frames=True)[0] == MODE_FIRST_LAST


def test_forced_override_still_respects_physics():
    """界面/配置可以覆盖，但物理前提不让步：要首尾帧却没有首帧 → 说明原因后退回参考。"""
    from fastvideo4.core.scenegroup import MODE_FIRST_LAST, MODE_REFERENCE, choose_input_mode

    g = _one_shot_group()
    assert choose_input_mode(g, has_first_frames=True, forced=MODE_FIRST_LAST)[0] == MODE_FIRST_LAST
    mode, why = choose_input_mode(g, has_first_frames=False, forced=MODE_FIRST_LAST)
    assert mode == MODE_REFERENCE and "首帧" in why
    assert choose_input_mode(g, has_dialogue=True, forced=MODE_REFERENCE)[0] == MODE_REFERENCE


def test_reference_plan_numbers_match_upload_order():
    """提示词按编号引用素材（图1/音频1），编号必须与 media 数组顺序一致。

    错位不会报错，只会让模型锁错脸/错音色 —— 最难查的一类失真。
    """
    from fastvideo4.core.scenegroup import plan_references

    g = group_scenes(
        _script(
            [
                _scene(
                    "scene_1",
                    "街道",
                    "日",
                    [
                        _shot("shot_1_1", 4.0, dialogue="甲说", chars=["c1", "c2"]),
                        _shot("shot_1_2", 4.0, dialogue="乙说", chars=["c2", "c3"]),
                    ],
                ),
            ]
        )
    )[0]
    plan = plan_references(g, speakers=("c2",))
    assert [cid for _n, cid in plan.images] == list(g.characters)
    assert [n for n, _c in plan.images] == ["图1", "图2", "图3"]
    # 有台词的角色优先拿音色参考，且编号从 1 开始连续
    assert plan.audios[0] == ("音频1", "c2"), plan.audios
    assert [n for n, _c in plan.audios] == [f"音频{i + 1}" for i in range(len(plan.audios))]
    assert plan.note == "" and not plan.dropped_images and not plan.dropped_audios


def test_reference_plan_respects_official_caps():
    """立绘 ≤10 张、音色 ≤5 段且总时长 ≤15 秒；超预算的角色必须**说出来**而不是静默丢。"""
    from fastvideo4.core.scenegroup import MAX_REF_IMAGES, plan_references

    cast = [f"c{i}" for i in range(1, 14)]  # 13 个角色
    # 13 人**同框**：名单要超过 10 张，只能让每个镜头都站着全部 13 个人。
    # （以前这里写的是"13 个镜头各 1 人、每镜 2 秒"，看着也像 13 人 —— 但那是 26 秒，
    # 会被 `MAX_SHOTS_PER_CLIP=6` 拆成多段，每段名单按本组镜头重算就只剩 6 人。
    # 分组现在必须与 `group.characters` 同源，所以夹具要按"一组之内"来构造。）
    shots = [
        _shot(f"shot_1_{i}", 4.0, dialogue=f"第{i}句", chars=list(cast)) for i in range(6)
    ]  # 6 镜 × 4 秒 = 24 秒 ≤ 预算线 25 秒 → 正好一组
    g = group_scenes(_script([_scene("scene_1", "街道", "日", shots)]))[0]
    assert len(g.characters) == 13, g.characters  # 前提：这一组里真的挤了 13 个人
    plan = plan_references(g, speakers=tuple(cast))
    assert len(plan.images) == MAX_REF_IMAGES
    assert len(plan.dropped_images) == 3
    # 5 段 × 4 秒 = 20 秒 > 15 秒上限 → 实际最多 3 段满长
    assert len(plan.audios) == 3, plan.audios
    assert len(plan.audios) * 4.0 <= 15.0
    assert plan.dropped_audios and "自由发挥" in plan.note


def _one_shot_group():
    return group_scenes(_script([_scene("scene_1", "街道", "日", [_shot("shot_1_1", 4.0)])]))[0]


# ─────────────────────── 哪些组能交给场景级生成 ───────────────────────
def _mixed_script():
    return _script(
        [
            _scene(
                "scene_1",
                "街道",
                "日",
                [
                    _shot("shot_1_1", 4.0),  # 空镜
                    _shot("shot_1_2", 4.0, dialogue="甲说", chars=["c1"]),  # 对白
                ],
            ),
            _scene("scene_2", "山顶", "日", [_shot("shot_2_1", 4.0)]),  # 纯空镜组
        ]
    )


def test_servable_groups_by_talk_mode_and_i2v_model():
    """环里得有 wan3.0，且不能和叠音链路抢活。"""
    from fastvideo4.core.scenegroup import group_scenes, servable_groups

    script = _mixed_script()
    groups = group_scenes(script)
    ids = lambda gs: [g.group_id for g in gs]  # noqa: E731
    # C 链：整组都归场景路径（片段自带台词口型）
    assert ids(
        servable_groups(script, groups, talk_mode="scripted_talk", i2v_model="wan3.0-video")
    ) == ids(groups)
    # audio_overlay（不做口型，对白镜头靠运动片段 + m7 叠音）：只服务整组无对白的
    got = ids(servable_groups(script, groups, talk_mode="audio_overlay", i2v_model="wan3.0-video"))
    assert got == ["scene_2"], got
    # audio_overlay + 非 wan3.0 i2v：一组都不服务（场景级生成对 wan2.2 没有意义）
    assert (
        servable_groups(script, groups, talk_mode="audio_overlay", i2v_model="wan2.2-i2v-flash")
        == []
    )
    # 旧 A/B 链的模式串（2026-11-04 已随通道删除）→ 由 talkmode.channel() 规范成 C 链，
    # 含对白的组照样归场景路径：读旧 run 不该因此少出片，也不该多花钱
    assert ids(
        servable_groups(script, groups, talk_mode="s2v_direct", i2v_model="wan3.0-video")
    ) == ids(groups)
    # 显式关掉
    assert (
        servable_groups(
            script, groups, talk_mode="scripted_talk", i2v_model="wan3.0-video", scene_mode="off"
        )
        == []
    )


def test_coverage_never_swallows_lipsync(storage):
    """`audio_overlay` 下即使盘上躺着一个含对白镜头的场景片段，也不能把对白镜头算成"已覆盖"。

    否则叠音路径被跳过 → 成片没有口型也没有配音 —— 本项目踩过多次的"静默交付坏片"形状。
    判据必须与 `servable_groups` 同一份（progress 就是直接调它，不抄第二份）。
    """
    import json as _json

    from fastvideo4.core.progress import scene_covered_shots

    script = _mixed_script()
    cfg = AppConfig(fake=True, talk_mode="audio_overlay")
    cfg.model_overrides = {"i2v": "wan3.0-video"}
    # 伪造一个覆盖整组（含对白镜头）的场景片段
    (storage.root / "clips").mkdir(parents=True, exist_ok=True)
    (storage.root / "clips" / "scene_scene_1.mp4").write_bytes(b"x")
    (storage.root / "clips" / "scene_scene_1.json").write_text(
        _json.dumps({"group_id": "scene_1", "shot_ids": ["shot_1_1", "shot_1_2"], "windows": {}}),
        encoding="utf-8",
    )
    covered = scene_covered_shots(storage, script, cfg)
    assert "shot_1_2" not in covered, "对白镜头的口型/配音不能被场景片段顶掉"
    # C 链下同一份产物就该算覆盖（片段自带口型）
    cfg2 = AppConfig(fake=True, talk_mode="scripted_talk")
    cfg2.model_overrides = {"i2v": "wan3.0-video"}
    assert scene_covered_shots(storage, script, cfg2) == {
        "shot_1_1": "scene_1",
        "shot_1_2": "scene_1",
    }


def test_editing_a_shot_invalidates_its_scene_clip():
    """改一镜的画面描述 → **它所属的那段场景片段必须作废**（别的组不受牵连）。

    场景级生成下，画面描述/镜头语言/台词都是那一段 `clips/scene_{gid}.mp4` 提示词的原料。
    漏掉这条的后果很具体：改完保存，提示词确实重算了，但已生成的片段仍被当成新鲜产物 →
    点「生成」只回一句"已有视频片段"，改动永远进不了视频（2026-10-14 实测：字段级作废
    清单里只有逐镜头产物，没有场景片段）。
    """
    from fastvideo4.core.progress import diff_invalidation

    old = _script(
        [
            _scene(
                "scene_1",
                "街道",
                "日",
                [_shot("shot_1_1", 4.0), _shot("shot_1_2", 5.0, dialogue="你听我说")],
            ),
            _scene("scene_2", "河岸", "黄昏", [_shot("shot_2_1", 4.0, dialogue="师傅别走")]),
        ]
    )
    new = old.model_copy(deep=True)
    new.scenes[0].shots[1].action = "改成新的画面描述"

    rels = diff_invalidation(old, new)
    assert "clips/scene_scene_1.mp4" in rels, rels
    assert "clips/scene_scene_2.mp4" not in rels, "别的场景不该被牵连"
    assert "storyboard/shot_shot_1_2.png" in rels, "首帧原料也变了，照旧作废"
    assert "final/final.mp4" in rels, "成片必须跟着作废"

    # 台词改动同样要牵连场景片段（台词逐字进提示词，且音色参考取自母带）
    new2 = old.model_copy(deep=True)
    new2.scenes[1].shots[0].dialogues[0].text = "换一句"
    rels2 = diff_invalidation(old, new2)
    assert "clips/scene_scene_2.mp4" in rels2, rels2
    assert "clips/scene_scene_1.mp4" not in rels2, rels2
