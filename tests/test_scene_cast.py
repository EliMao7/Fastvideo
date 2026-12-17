"""场景片段的参考角色：自动选全 + 手动加减（只能选已有角色图的人）。

钉住两件事：
1. **只入画不说话的人也要有参考图**。以前 `group_scenes` 的出场名单只看"声明的在场 +
   台词说话人"，而 m3 首帧用的是 `effective_cast`（还会从画面文字里认人）—— 同一张脸
   两处口径不同：首帧锁了，场景片段里却交给模型自由发挥。
   实测 run_20261015_220939 场景4：画面点名 5 人（八戒张大嘴巴、沙僧险些跪倒、悟空后退），
   只发了 2 张立绘。
2. **音色样本只给说话人**：官方 `reference_audio` ≤5 段、总时长 ≤15 秒，
   给不会说话的人留音色就是白占预算。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import fastvideo4.app.api as api_mod
from fastvideo4.core.scenegroup import group_scenes
from fastvideo4.core.schema import BaseInfo, DialogueLine, Scene, Script, Shot, ShotType

RUN = "run_cast"


def _script() -> Script:
    return Script(
        base_info=BaseInfo(topic="参考角色", target_duration_sec=30),
        characters=[
            {
                "character_id": "c1",
                "name": "甲",
                "appearance": "白衣男",
                "gender": "male",
                "age_band": "adult",
            },
            {
                "character_id": "c2",
                "name": "小乙",
                "appearance": "灰衣男",
                "gender": "male",
                "age_band": "adult",
            },
            {
                "character_id": "c3",
                "name": "小丙",
                "appearance": "红衣女",
                "gender": "female",
                "age_band": "adult",
            },
            {
                "character_id": "c4",
                "name": "小丁",
                "appearance": "黑衣女",
                "gender": "female",
                "age_band": "adult",
            },
        ],
        scenes=[
            Scene(
                scene_id="s1",
                title="门口",
                location="门口",
                time_of_day="日",
                shots=[
                    Shot(
                        shot_id="s1_01",
                        scene_id="s1",
                        type=ShotType.DIALOGUE,
                        action="甲在说话，小乙站在门口一句话也不说。",
                        characters=["c1"],
                        duration_sec=5.0,
                        dialogues=[
                            DialogueLine(character_id="c1", text="你先坐着。", emotion="calm")
                        ],
                    )
                ],
            )
        ],
    )


def _mk(outdir) -> Path:
    root = Path(outdir) / RUN
    for d in ("assets", "storyboard", "clips"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "script.json").write_text(_script().model_dump_json(), encoding="utf-8")
    (root / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": RUN,
                "fake": True,
                "resolution_tier": "720P",
                "talk_mode": "scripted_talk",
                "budget_limit_cny": 100.0,
            }
        ),
        encoding="utf-8",
    )
    # c3 故意没有角色图（测"只能加有图的人"）；c4 有图但本场根本没出现
    for cid in ("c1", "c2", "c4"):
        Image.new("RGB", (64, 64), (200, 180, 160)).save(root / "assets" / f"char_{cid}.png")
    Image.new("RGB", (64, 64), (90, 120, 90)).save(root / "assets" / "scene_s1.png")
    return root


@pytest.fixture
def client(outdir, monkeypatch):
    monkeypatch.setattr(api_mod, "_spawn", lambda cmd, log_path=None: None)
    with TestClient(api_mod.app) as c:
        yield c


# ─────────────────────── ① 自动选择 ───────────────────────
def test_group_cast_includes_bystander_but_voices_stay_with_speakers():
    g = group_scenes(_script())[0]
    assert "c1" in g.characters and "c2" in g.characters, (
        "画面里点名的人（只入画不说话）也必须拿到参考图，否则那张脸没人锁"
    )
    assert "c3" not in g.characters and "c4" not in g.characters, "没出现的人不该蹭参考图槽位"


def test_panel_shows_bystander_as_reference_without_voice(client, outdir):
    _mk(outdir)
    body = client.get(f"/api/runs/{RUN}/scene-groups").json()
    g = body["groups"][0]
    assert "c2" in g["characters"], g["characters"]
    prompt = g["prompt"]
    assert "小乙的形象参考图" in prompt, prompt
    assert "小乙的音色参考" not in prompt, "不会说话的人不该占官方 5 段/15 秒的音色预算"
    # 名单与点名必须同源：只在画面文字里被提到的人拿到了 `图N`，却在分镜里没有任何一处
    # 说他在哪，等于亲手制造"未被点名的角色走进画面"（负向清单刚拦的就是这个）
    assert "画面中人物：甲、小乙" in prompt, prompt
    assert "小乙（灰衣男）" in prompt, "【人物】块也要带上他（外貌锚与名单同一判据）"
    opt = {o["id"]: o for o in g["cast_options"]}
    assert opt["c2"]["in_cast"] is True and opt["c2"]["speaking"] is False
    assert opt["c1"]["speaking"] is True
    assert opt["c3"]["portrait"] is None, "没图的必须标出来（前端据此不让选）"


# ─────────────────────── ②′ 官方 10 张上限里的名额 ───────────────────────
def test_scene_image_keeps_a_slot_when_the_cast_is_over_budget(tmp_path):
    """人多到超过 `reference_image` 上限时，**布景参考不许被整张挤掉**。

    官方那 10 张是"人物 + 场景合起来"算的。以前的裁法是立绘先占满 10 张、剩下的位置
    才给场景图，于是 ≥10 人的那场戏布景参考一张都发不出去：模型只能按提示词里的地名
    现画一间屋子，与同场其它段落必然换布景（拆段共用同一张场景图正是为了避免这个）。
    裁掉的角色必须进 `dropped_images` 留痕，不能静默。
    """
    from fastvideo4.core.assets import load_assets
    from fastvideo4.core.config import load_config
    from fastvideo4.core.scenegroup import MAX_REF_IMAGES
    from fastvideo4.core.storage import RunStorage
    from fastvideo4.modules.m4_scene import plan_inputs

    cast = [f"c{i}" for i in range(1, 12)]  # 11 个人 > 10 张上限
    script = Script(
        base_info=BaseInfo(topic="名额", target_duration_sec=20),
        characters=[
            {
                "character_id": c,
                "name": f"人{c[-1]}",
                "appearance": "灰衣",
                "gender": "male",
                "age_band": "adult",
            }
            for c in cast
        ],  # type: ignore[list-item]
        scenes=[
            Scene(
                scene_id="s1",
                title="大厅",
                location="大厅",
                time_of_day="日",
                shots=[
                    Shot(
                        shot_id="s1_01",
                        scene_id="s1",
                        type=ShotType.ACTION,
                        action="所有人同框",
                        characters=list(cast),
                        duration_sec=6.0,
                    ),
                ],
            )
        ],
    )
    rid, root = "run_ref_slots", tmp_path / "run_ref_slots"
    (root / "assets").mkdir(parents=True)
    (root / "script.json").write_text(script.model_dump_json(), encoding="utf-8")
    for c in cast:
        Image.new("RGB", (64, 64), (10, 10, 10)).save(root / "assets" / f"char_{c}.png")
    Image.new("RGB", (64, 64), (20, 20, 20)).save(root / "assets" / "scene_s1.png")

    storage = RunStorage(rid, root=tmp_path)
    g = group_scenes(script)[0]
    planned = plan_inputs(
        load_config(dotenv_path="none.env"), storage, load_assets(storage), script, g, {}
    )
    labels = [n for n, _ in planned.plan.all_images()]
    assert len(labels) == MAX_REF_IMAGES, labels
    assert planned.scene_sids == ["s1"], "布景必须还在"
    assert labels[-1] == f"图{MAX_REF_IMAGES}" and planned.plan.all_images()[-1][1] == "s1", (
        "场景图仍接在人物之后连续编号（图N ↔ media 数组顺序）"
    )
    assert len(planned.img_cids) == MAX_REF_IMAGES - 1, planned.img_cids
    # 按出场顺序从尾部裁，且裁掉的必须进 dropped（不能静默）
    assert list(planned.plan.dropped_images) == cast[MAX_REF_IMAGES - 1 :], (
        planned.plan.dropped_images
    )


# ─────────────────────── ②‴ 一个场景只发一张布景参考 ───────────────────────
def test_merged_scene_sends_one_background_reference(tmp_path):
    """归并成一个场景的多个剧本 scene，只发**一张**布景参考图。

    它们的 (地点, 时段) 完全相同，`scene_ids` 因此有多个 id；把每张都塞进
    `reference_image` 会同时踩两件事：占满官方 10 张名额（人物立绘被挤掉），
    以及给模型几份"同一间屋子"的互不完全一致的证据（它只能挑一份，另一份就成了噪声）。
    人工在界面上点名要带哪几张时照旧全听人的。
    """
    from fastvideo4.core.assets import load_assets
    from fastvideo4.core.config import load_config
    from fastvideo4.core.storage import RunStorage
    from fastvideo4.modules.m4_scene import plan_inputs

    script = Script(
        base_info=BaseInfo(topic="一张景", target_duration_sec=20),
        characters=[
            {
                "character_id": "c1",
                "name": "甲",
                "appearance": "白衣男",
                "gender": "male",
                "age_band": "adult",
            }
        ],  # type: ignore[list-item]
        scenes=[
            Scene(
                scene_id="s1",
                title="街东",
                location="女儿国街道",
                time_of_day="日",
                shots=[
                    Shot(
                        shot_id="s1_01",
                        scene_id="s1",
                        type=ShotType.DIALOGUE,
                        characters=["c1"],
                        action="甲在街上说话",
                        duration_sec=6.0,
                        dialogues=[DialogueLine(character_id="c1", text="你先坐着。")],
                    )
                ],
            ),
            Scene(
                scene_id="s2",
                title="街西",
                location="女儿国街道",
                time_of_day="日",
                shots=[
                    Shot(
                        shot_id="s2_01",
                        scene_id="s2",
                        type=ShotType.DIALOGUE,
                        characters=["c1"],
                        action="甲继续走继续说",
                        duration_sec=6.0,
                        dialogues=[DialogueLine(character_id="c1", text="前面带路。")],
                    )
                ],
            ),
        ],
    )
    rid, root = "run_one_bg", tmp_path / "run_one_bg"
    (root / "assets").mkdir(parents=True)
    (root / "script.json").write_text(script.model_dump_json(), encoding="utf-8")
    for name in ("char_c1", "scene_s1", "scene_s2"):
        Image.new("RGB", (64, 64), (40, 60, 80)).save(root / "assets" / f"{name}.png")
    storage = RunStorage(rid, root=tmp_path)
    g = group_scenes(script)[0]
    assert g.scene_ids == ("s1", "s2"), "前提：两个剧本 scene 已归并成一个场景"

    planned = plan_inputs(
        load_config(dotenv_path="none.env"), storage, load_assets(storage), script, g, {}
    )
    assert planned.scene_sids == ["s1"], planned.scene_sids
    labels = [n for n, _ in planned.plan.all_images()]
    assert labels == ["图1", "图2"], labels  # 立绘 + 一张景，第二张景不占名额
    assert planned.plan.all_images()[1][1] == "s1"

    # 人工点名两张 → 照办（不静默违背人的选择）
    forced = plan_inputs(
        load_config(dotenv_path="none.env"),
        storage,
        load_assets(storage),
        script,
        g,
        {"scene_refs": ["s1", "s2"]},
    )
    assert forced.scene_sids == ["s1", "s2"], forced.scene_sids


# ─────────────────────── ② 手动加 / 删 ───────────────────────
def _refs(client, refs):
    return client.patch(f"/api/runs/{RUN}/scene-groups/s1", json={"char_refs": refs})


def test_can_add_a_character_not_in_this_scene(client, outdir):
    """小丁本场没出现，但角色图已经有了 —— 允许手动加进来当参考。"""
    _mk(outdir)
    r = _refs(client, ["c1", "c2", "c4"])
    assert r.status_code == 200, r.text
    g = r.json()["groups"][0]
    assert g["char_refs"] == ["c1", "c2", "c4"]
    assert "小丁的形象参考图" in g["prompt"], g["prompt"]


def test_cannot_add_a_character_without_portrait(client, outdir):
    _mk(outdir)
    r = _refs(client, ["c1", "c3"])
    assert r.status_code == 400, r.text
    assert "还没有角色图" in r.text, r.text


def test_cannot_add_someone_not_in_the_script(client, outdir):
    _mk(outdir)
    r = _refs(client, ["c1", "nobody"])
    assert r.status_code == 400, r.text
    assert "剧本里没有" in r.text, r.text


def test_empty_list_means_back_to_auto(client, outdir):
    _mk(outdir)
    assert _refs(client, ["c1"]).json()["groups"][0]["char_refs"] == ["c1"]
    r = _refs(client, [])
    assert r.status_code == 200, r.text
    assert r.json()["groups"][0]["char_refs"] == list(
        client.get(f"/api/runs/{RUN}/scene-groups").json()["groups"][0]["characters"]
    ), "撤回手动选择后必须回到自动名单（含只入画的人）"


def test_manual_refs_are_not_silently_intersected_with_auto(client, outdir):
    """以前 `char_refs` 会与自动名单求交 → 手动加的场外角色被悄悄丢掉（点了没反应）。"""
    _mk(outdir)
    g = _refs(client, ["c4", "c1"]).json()["groups"][0]
    assert g["char_refs"] == ["c4", "c1"], g["char_refs"]
    # 顺序也照人给的来（图N 的编号就是它）
    assert g["prompt"].index("小丁的形象参考图") < g["prompt"].index("甲的形象参考图")
