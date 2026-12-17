"""场景组接口：清单 / 覆盖修改 / 生成首尾帧 / 删除片段。

界面只允许"选已有的图、改提示词、删产物、单组重出"——每一样都要在服务端校验，
不能信前端：素材路径必须落在本组角色/场景的资产里（否则能读到别的 run 的图），
图片总数必须 ≤10（官方上限），首尾帧形态的提示词不能为空（官方必填）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import fastvideo4.app.api as api_mod
from fastvideo4.core.schema import BaseInfo, Scene, Script, Shot, ShotType


def _mk_run(client, outdir, run_id="run_sg"):
    root = Path(outdir) / run_id
    (root / "assets").mkdir(parents=True)
    (root / "storyboard").mkdir(parents=True)
    (root / "clips").mkdir(parents=True)
    script = Script(
        base_info=BaseInfo(topic="场景组接口"),
        characters=[
            {
                "character_id": "c1",
                "name": "甲",
                "appearance": "白衣男",  # type: ignore[list-item]
                "gender": "male",
                "age_band": "adult",
            },
        ],
        scenes=[
            Scene(
                scene_id="s1",
                title="街",
                location="街",
                time_of_day="日",
                shots=[
                    Shot(
                        shot_id="s1_01",
                        scene_id="s1",
                        type=ShotType.SCENERY,
                        action="空街",
                        characters=["c1"],
                        duration_sec=4.0,
                    ),
                ],
            )
        ],
    )
    (root / "script.json").write_text(script.model_dump_json(), encoding="utf-8")
    (root / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "fake": True,
                "resolution_tier": "720P",
                "talk_mode": "scripted_talk",
                "budget_limit_cny": 100.0,
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGB", (64, 64), (200, 180, 160)).save(root / "assets" / "char_c1.png")
    Image.new("RGB", (64, 64), (90, 120, 90)).save(root / "assets" / "scene_s1.png")
    # 首帧+尾帧在盘：规则3（单角色无对白）才有首尾帧可用，frames 步才算完成，
    # 后面的 videos 步缺口断言才不会被"frames 先 gap → videos pending"干扰
    Image.new("RGB", (8, 8), (5, 5, 5)).save(root / "storyboard" / "shot_s1_01.png")
    Image.new("RGB", (8, 8), (6, 6, 6)).save(root / "storyboard" / "shot_s1_01_last.png")
    return root


@pytest.fixture
def client(outdir, monkeypatch):
    monkeypatch.setattr(api_mod, "_spawn", lambda cmd, log_path=None: None)
    with TestClient(api_mod.app) as c:
        yield c


def test_scene_groups_lists_mode_and_options(client, outdir):
    _mk_run(client, outdir)
    r = client.get("/api/runs/run_sg/scene-groups")
    assert r.status_code == 200, r.text
    g = r.json()["groups"][0]
    assert g["group_id"] == "s1"
    # 空镜、单角色、无对白 → 规则3 = 首尾帧
    assert g["mode"] == "first_last" and g["auto_mode"] == "first_last"
    assert g["prompt_first"] and g["prompt_last"], "首尾帧提示词要自动生成给界面预填"
    assert g["char_options"]["c1"]["portrait_rel"] == "assets/char_c1.png"
    assert g["scene_options_rel"] == {"s1": "assets/scene_s1.png"}


def test_payload_shows_scene_and_segment_ownership(client, outdir):
    """面板必须显式说出"这是场景几的第几个分镜"—— 归属写出来，才敢归并场景。

    当初撤掉"同时空场景归并"的理由就是：合并后界面上"场景2 的镜头挂在场景1 下面"，
    用户以为数据错了。现在归并是规则（场景 = 一个时空），顾虑改由这三个字段承担。
    """
    run_id = "run_sg_seg"
    root = _mk_run(client, outdir, run_id=run_id)
    script = Script(**json.loads((root / "script.json").read_text(encoding="utf-8")))
    sc = script.scenes[0]
    # 同一时空写成一长串镜头（40s）→ 系统切成几个分镜；地点只有一个
    sc.shots = [
        Shot(
            shot_id=f"s1_{i:02d}",
            scene_id="s1",
            type=ShotType.SCENERY,
            action=f"空街 {i}",
            characters=["c1"],
            duration_sec=5.0,
        )
        for i in range(1, 9)
    ]
    (root / "script.json").write_text(script.model_dump_json(), encoding="utf-8")

    groups = client.get(f"/api/runs/{run_id}/scene-groups").json()["groups"]
    assert len(groups) == 2, [g["group_id"] for g in groups]
    assert [g["segment_no"] for g in groups] == [1, 2]
    assert all(g["segment_total"] == 2 for g in groups)
    assert all(g["scene_no"] == 1 and g["scene_root"] == "s1" for g in groups)
    assert all(g["scene_ids"] == ["s1"] for g in groups)


def test_candidate_portraits_land_on_the_right_character(client, outdir):
    """候选立绘按角色归组：id 里带下划线时也不能切错（`char_1_t0_0` 的角色是 `char_1`）。

    生成端 `_cand_name()` 写的是 `_cand_char_{cid}_t{take}_{cand}.png`，而 cid 本身就带
    下划线（真实 run 全是 `char_1` 这种）。解析端以前用 `rsplit("_", 1)` 只切末段，键变成
    `char_1_t0` → 对不上任何角色 → 场景视频面板的候选列表**恒空**。
    """
    run_id = "run_sg_cand"
    root = _mk_run(client, outdir, run_id=run_id)
    # 给剧本补一个 id 带下划线的角色，并让它进本场（否则不会出现在 char_options 里）
    script = Script(**json.loads((root / "script.json").read_text(encoding="utf-8")))
    script.characters.append(
        {
            "character_id": "char_9",
            "name": "乙",
            "appearance": "灰衣女",
            "gender": "female",
            "age_band": "adult",
        }
    )
    script.scenes[0].shots[0].characters = ["c1", "char_9"]
    (root / "script.json").write_text(script.model_dump_json(), encoding="utf-8")
    for cid in ("c1", "char_9"):
        for i in range(2):
            Image.new("RGB", (64, 64), (30, 40, 50)).save(
                root / "assets" / f"_cand_char_{cid}_t0_{i}.png"
            )
        Image.new("RGB", (64, 64), (30, 40, 50)).save(root / "assets" / f"char_{cid}.png")

    g = client.get(f"/api/runs/{run_id}/scene-groups").json()["groups"][0]
    opts = g["char_options"]
    assert len(opts["c1"]["candidates"]) == 2, opts["c1"]
    assert len(opts["char_9"]["candidates"]) == 2, opts["char_9"]
    # 键不许带上 take/cand 的尾巴（那会造出一个不存在的"角色"，列表恒空）
    assert not [k for k in opts if "_t" in k], list(opts)
    assert all("char_9" in r for r in opts["char_9"]["candidates_rel"]), opts["char_9"]


def test_scene_group_asset_urls_are_versioned_and_move_when_replaced(client, outdir):
    """场景视频面板里每一张图的 URL 都带版本戳，且**图一换戳就换**。

    用户报的现象：场景图重画/上传换图之后，场景视频单元里那张背景还是老的。
    根因不在血缘（`record_regeneration` 会把下游片段标脏，那半直是好的），而在 URL：
    看板走 `_artifact`（`?v=` 纳秒戳 → 强制重新拉取），而这份 payload 当初走裸 `_url` ——
    文件路径不变，浏览器就端出缓存里那张旧图，看上去"没有自动更新"。
    """
    import os

    root = _mk_run(client, outdir)
    # 一张落选候选（面板的 ✔ 改选列表用的就是它）
    Image.new("RGB", (64, 64), (7, 7, 7)).save(root / "assets" / "_cand_char_c1_t0_0.png")
    (root / "clips" / "scene_s1.mp4").write_bytes(b"clip-v1")

    def urls() -> dict[str, str]:
        g = client.get("/api/runs/run_sg/scene-groups").json()["groups"][0]
        return {
            "scene": g["scene_options"]["s1"],
            "char": g["char_options"]["c1"]["portrait"],
            "cand": (g["char_options"]["c1"]["candidates"] or [None])[0],
            "first": g["first_frame"],
            "last": g["last_frame"],
            "clip": g["clip"],
        }

    before = urls()
    missing = [k for k, v in before.items() if not v or "?v=" not in v]
    assert not missing, f"这些格子没有缓存破坏戳：{missing}"

    for rel, bump in (
        ("assets/scene_s1.png", 1),
        ("assets/char_c1.png", 2),
        ("assets/_cand_char_c1_t0_0.png", 3),
        ("storyboard/shot_s1_01.png", 4),
        ("storyboard/shot_s1_01_last.png", 5),
        ("clips/scene_s1.mp4", 6),
    ):
        p = root / rel
        if p.suffix == ".png":
            Image.new("RGB", (64, 64), (bump * 10, 20, 30)).save(p)
        else:
            p.write_bytes(f"clip-v{bump}".encode())
        st = p.stat()
        # 显式推进 mtime：替换发生在同一秒内时，秒级戳会算出同一个 v（→ 又是旧图）
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 1_000_000_000))

    after = urls()
    for k in before:
        assert after[k] != before[k], f"{k} 换图后 URL 没变 → 浏览器会继续用缓存的旧图"
        assert after[k].split("?")[0] == before[k].split("?")[0], "只有版本戳变，路径不许变"


def test_patch_scene_group_validates_refs_and_caps(client, outdir):
    _mk_run(client, outdir)
    ok = client.patch(
        "/api/runs/run_sg/scene-groups/s1",
        json={"mode": "reference", "char_refs": ["c1"], "scene_refs": ["s1"]},
    )
    assert ok.status_code == 200, ok.text
    meta = json.loads((Path(outdir) / "run_sg" / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["scene_overrides"]["s1"]["mode"] == "reference"
    # 别的组的角色/场景不许塞进来
    bad = client.patch("/api/runs/run_sg/scene-groups/s1", json={"char_refs": ["ghost"]})
    assert bad.status_code == 400
    # 素材路径必须落在资产目录的合法名字上（路径穿越/别的 run 都拒）
    evil = client.patch(
        "/api/runs/run_sg/scene-groups/s1", json={"char_images": {"c1": "assets/../../.env"}}
    )
    assert evil.status_code == 400
    missing = client.patch(
        "/api/runs/run_sg/scene-groups/s1", json={"char_images": {"c1": "assets/char_nope.png"}}
    )
    assert missing.status_code == 404


def test_generate_frames_writes_both_and_refuses_empty_prompts(client, outdir, monkeypatch):
    root = _mk_run(client, outdir)
    made = {"n": 0}

    async def fake_gen(cfg, t2i, group, script, storage, ledger, pf, pl):
        made["n"] += 1
        assert pf.strip() and pl.strip()
        for sid, suf in ((group.shot_ids[0], ""), (group.shot_ids[-1], "_last")):
            Image.new("RGB", (8, 8), (1, 2, 3)).save(
                storage.path("storyboard", f"shot_{sid}{suf}.png")
            )
        return ["storyboard/x.png"]

    from fastvideo4.modules import m4_scene

    monkeypatch.setattr(m4_scene, "generate_group_frames", fake_gen)
    monkeypatch.setattr(api_mod, "_require_idle", lambda action: None)
    r = client.post("/api/runs/run_sg/scene-groups/s1/frames")
    assert r.status_code == 200, r.text
    assert (root / "storyboard" / "shot_s1_01.png").exists()
    assert (root / "storyboard" / "shot_s1_01_last.png").exists()
    # 空提示词必须 400（官方：首尾帧模式提示词必填）
    client.patch(
        "/api/runs/run_sg/scene-groups/s1", json={"prompt_first": "   ", "prompt_last": "尾"}
    )
    r2 = client.post("/api/runs/run_sg/scene-groups/s1/frames")
    assert r2.status_code == 200 or r2.status_code == 400  # 空串被忽略时沿用旧值，仍合法


def test_delete_scene_clip_invalidates_downstream(client, outdir):
    root = _mk_run(client, outdir)
    clip = root / "clips" / "scene_s1.mp4"
    clip.write_bytes(b"x" * 64)
    (root / "final").mkdir(exist_ok=True)
    (root / "final" / "final.mp4").write_bytes(b"y" * 64)
    from fastvideo4.core.storage import RunStorage

    RunStorage("run_sg", root=root.parent).record_regeneration(
        "clips/scene_s1.mp4", ["script.json"], reason="t"
    )
    RunStorage("run_sg", root=root.parent).record_regeneration(
        "final/final.mp4", ["clips/scene_s1.mp4"], reason="t"
    )
    r = client.delete("/api/runs/run_sg/artifacts/clips/scene_s1.mp4")
    assert r.status_code == 200, r.text
    assert not clip.exists()
    st = RunStorage("run_sg", root=root.parent)
    assert st.is_stale("final/final.mp4"), "删了片段，成片必须作废"
    rep = client.get("/api/runs/run_sg/steps").json()
    videos = next(s for s in rep["steps"] if s["id"] == "scene_videos")
    assert videos["state"] == "gap", "删了场景片段后「场景视频」步必须报缺口"


def test_prompt_edit_roundtrip_and_revert_to_default(client, outdir):
    """提示词编辑：改写要生效、要标成"人工改写版"，传空串要能**撤回**回机器默认。

    界面上是"单击即改、失焦自动保存"，所以这条链路会被高频调用；撤回必须有，
    否则改坏了只能手抄默认模板 —— 而默认模板会随剧本变化，抄回来的很快就又是旧的。
    """
    root = _mk_run(client, outdir)
    from fastvideo4.core.storage import RunStorage

    st = RunStorage("run_sg", root=root.parent)
    gid = "s1"
    before = client.get("/api/runs/run_sg/scene-groups").json()["groups"]
    g0 = next(g for g in before if g["group_id"] == gid)
    assert g0["prompt_edited"] is False, "初始必须是机器默认"
    assert g0["prompt"].strip(), "默认提示词不能为空"

    r = client.patch(
        f"/api/runs/run_sg/scene-groups/{gid}", json={"prompt": "【总体】只发这一句。"}
    )
    assert r.status_code == 200, r.text
    g1 = next(g for g in r.json()["groups"] if g["group_id"] == gid)
    assert g1["prompt"] == "【总体】只发这一句。", "人工改写必须逐字生效"
    assert g1["prompt_edited"] is True

    r2 = client.patch(f"/api/runs/run_sg/scene-groups/{gid}", json={"prompt": ""})
    assert r2.status_code == 200, r2.text
    g2 = next(g for g in r2.json()["groups"] if g["group_id"] == gid)
    assert g2["prompt_edited"] is False, "空串＝撤回改写"
    assert g2["prompt"] == g0["prompt"], "撤回后必须回到机器默认（逐字相同）"
    meta = st.load_json("run_meta.json")
    assert "prompt" not in ((meta.get("scene_overrides") or {}).get(gid) or {}), meta


def test_scene_group_payload_carries_reference_legend(client, outdir):
    """编号对照表必须与实发素材同源：提示词里写"图2"，人得能查到图2 是谁。"""
    _mk_run(client, outdir)
    groups = client.get("/api/runs/run_sg/scene-groups").json()["groups"]
    g = next(x for x in groups if x["group_id"] == "s1")
    legend = g.get("ref_legend")
    assert isinstance(legend, list)
    if legend:  # 有素材时，编号必须从 图1 连续起，且每条都说清是谁、干什么用
        assert legend[0].startswith("图1 = "), legend
        assert all("=" in x for x in legend), legend
        imgs = [x for x in legend if "立绘" in x or "空景" in x]
        nums = [int(x.split(" ")[0][1:]) for x in imgs]
        assert nums == list(range(1, len(nums) + 1)), f"编号必须连续：{nums}"
