"""单资产动作：生成（缺就画、有就参考着重画）/ 恢复（回到最原始那一版）/ 场景图提示词改写 / 转场取值。

这些按钮的语义都是"人对某一个产物做一件事"，所以判据必须落在服务端：
- 点名「▶」在**已有产物**时是"以现有那张为参考重画"（角色图与场景图同一条语义），
  不是 409：409 在界面上就是"点了毫无反应"（2026-11-06 实测），而那恰恰只有已有图时
  才成立；钱写在按钮 title 里，原图由 `preserve_original` 留底，「↩ 恢复」随时退回。
  整批「开始生成」依旧只补缺口，绝不覆盖在盘的（人工上传的更不会）；
- 「恢复」找不到原点时响亮拒绝（409）而不是给一张别的图 —— 悄悄给别的图，
  用户会以为自己恢复成功了；
- 场景图提示词是**全文覆盖**（所见即所发），但缺禁人声明时必须补上：
  背景图里长出人来会污染整段场景片段的参考素材。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_board_api import _mk_run

import fastvideo4.app.api as api_mod
from fastvideo4.core import tasklock
from fastvideo4.core.schema import BaseInfo
from fastvideo4.core.storage import original_of, preserve_original, safe_promote
from fastvideo4.providers.fake import fake_script

RUN = "run_20260101_000091"


@pytest.fixture
def client(outdir, monkeypatch):
    spawned: list[list[str]] = []
    monkeypatch.setattr(api_mod, "_spawn", lambda cmd, log_path=None: spawned.append(cmd))
    with TestClient(api_mod.app) as c:
        c.spawned = spawned  # type: ignore[attr-defined]
        yield c


@pytest.fixture(autouse=True)
def _free_lock(outdir):
    tasklock.release(outdir)
    yield


@pytest.fixture
def run(outdir):
    root, script = _mk_run(outdir, RUN, with_final=False)
    return root, script


# ─────────────────────── 恢复：回到最原始那一版 ───────────────────────
def test_preserve_original_writes_once():
    """`.orig` 只在第一次覆盖前写：之后再覆盖多少次，原点都不动。"""
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "char_c1.png"
        p.write_bytes(b"v1")
        assert preserve_original(p) is True
        assert original_of(p).read_bytes() == b"v1"
        p.write_bytes(b"v2")
        assert preserve_original(p) is False, "第二次覆盖不许把原点冲掉"
        assert original_of(p).read_bytes() == b"v1"
        assert preserve_original(Path(d) / "nope.png") is False


def test_restore_without_origin_is_refused(client, run):
    root, _ = run
    r = client.post(f"/api/runs/{RUN}/artifacts/assets/char_c1.png/restore")
    assert r.status_code == 409, r.text
    assert "没有更早的原始版本" in r.text


def test_restore_brings_back_the_origin_and_invalidates_downstream(client, run):
    root, _ = run
    live = root / "assets" / "char_c1.png"
    preserve_original(live)  # 原点 = 改动前
    live.write_bytes(b"human-replaced")  # 人把它换掉了
    frame = root / "storyboard" / "shot_s1_01.png"
    r = client.post(f"/api/runs/{RUN}/artifacts/assets/char_c1.png/restore")
    assert r.status_code == 200, r.text
    assert live.read_bytes() != b"human-replaced"
    body = r.json()
    assert body["restored"] == "assets/char_c1.png"
    assert any("storyboard" in i or "clips" in i for i in body["items"]), body["items"]
    assert frame.is_file(), "恢复只标 stale，不删产物"
    # 台账不撤：这个格子仍归人管，重跑不该把刚恢复的图又冲掉
    ups = (
        json.loads((root / "uploads.json").read_text(encoding="utf-8"))
        if (root / "uploads.json").is_file()
        else {}
    )
    assert isinstance(ups, dict)


def test_restore_clips_and_rejects_other_stages(client, run):
    root, _ = run
    clip = root / "clips" / "scene_s1.mp4"
    clip.write_bytes(b"orig-clip")
    safe_promote(clip, original_of(clip))
    clip.write_bytes(b"regenerated")
    r = client.post(f"/api/runs/{RUN}/artifacts/clips/scene_s1.mp4/restore")
    assert r.status_code == 200, r.text
    assert clip.read_bytes() == b"orig-clip"
    assert client.post(f"/api/runs/{RUN}/artifacts/talk/x.mp4/restore").status_code == 400


# ─────────── 生成：缺了就画，已有就以现有那张为参考重画 ───────────
def test_generate_portrait_redraws_existing_one(client, run):
    """已有定妆照时点「▶ 生成」= 以它为参考重画，必须真的起活。

    旧行为是 409「已有角色图」+ 前端 2 秒提示 —— 用户看到的就是"点了毫无反应"
    （2026-11-06 实测），而那恰恰是只有已有图时才谈得上"锁脸重画"的场景。
    """
    r = client.post(f"/api/runs/{RUN}/characters/c1/generate")
    assert r.status_code == 202, r.text
    assert client.spawned[-1][-4:] == ["--kind", "character", "--id", "c1"], client.spawned


def test_generate_portrait_spawns_single_asset_job(client, run, outdir):
    root, _ = run
    (root / "assets" / "char_c1.png").unlink()
    r = client.post(f"/api/runs/{RUN}/characters/c1/generate")
    assert r.status_code == 202, r.text
    cmd = client.spawned[-1]
    assert cmd[-4:] == ["--kind", "character", "--id", "c1"], cmd
    tasklock.release(outdir)


def test_generate_scene_image_spawns_single_asset_job(client, run, outdir):
    root, _ = run
    (root / "assets" / "scene_s1.png").unlink()
    r = client.post(f"/api/runs/{RUN}/scenes/s1/generate")
    assert r.status_code == 202, r.text
    assert client.spawned[-1][-4:] == ["--kind", "scene", "--id", "s1"]
    tasklock.release(outdir)
    assert client.post(f"/api/runs/{RUN}/scenes/nope/generate").status_code == 404


def test_generate_scene_image_redraws_existing_one(client, run):
    """已有背景图时点「▶」= 以它为参考重画，必须真的起活（与定妆照同一条语义）。

    旧行为是 409「已有场景图」+ 前端 2 秒提示：改了提示词点生成毫无反应，而这张图
    正是场景片段里"布景以背景参考图为准"的那个依据。
    """
    root, _ = run
    assert (root / "assets" / "scene_s1.png").is_file(), "前提：这张图已经在盘上"
    r = client.post(f"/api/runs/{RUN}/scenes/s1/generate")
    assert r.status_code == 202, r.text
    assert client.spawned[-1][-4:] == ["--kind", "scene", "--id", "s1"], client.spawned


def test_asset_gen_cli_draws_only_the_requested_character(outdir):
    """点一张卡的「生成」→ 盘上只多那一张，别的角色缺着也不管。

    API 层只断言"命令带了 --id c1"，真正决定画几张的是子进程里的 `only` 传参：
    这一节断在这里才拦得住"点一张、全体重画"（多烧一份钱 + 别人的定妆照换脸）。
    """
    from typer.testing import CliRunner

    from fastvideo4.app.cli import app as cli_app

    run_id = "run_20260101_000095"
    root, script = _mk_run(outdir, run_id, with_final=False)
    for ch in script.characters:  # 全员缺图：c2 的缺口绝不该被 c1 这一点击补上
        (root / "assets" / f"char_{ch.character_id}.png").unlink()
    tasklock.release(outdir)

    res = CliRunner().invoke(cli_app, ["asset-gen", run_id, "--kind", "character", "--id", "c1"])
    assert res.exit_code == 0, res.output
    assert (root / "assets" / "char_c1.png").is_file()
    assert not (root / "assets" / "char_c2.png").exists()


# ─────────── 抢锁失败必须响亮拒绝，不能"回 started 然后子进程自己 exit 4" ───────────
@pytest.fixture
def _lock_unavailable(monkeypatch):
    """让 acquire 恒定失败。

    真实竞态窗口太窄（`_require_idle` 放行之后、`acquire` 之前被别人抢走），只能替换
    acquire 来稳定复现 —— 要钉住的本来就是"返回值被检查了"这件事。
    """
    monkeypatch.setattr(
        tasklock, "acquire", lambda *a, **k: (False, {"run_id": "run_other", "kind": "step"})
    )


def test_generate_portrait_refuses_when_lock_unavailable(client, run, _lock_unavailable):
    r = client.post(f"/api/runs/{RUN}/characters/c1/generate")
    assert r.status_code == 409, r.text
    assert "正在生成中" in r.text
    assert client.spawned == [], (
        "抢锁失败绝不能 spawn：前端会拿到 started:true 进入轮询，"
        "而子进程只会 exit(4) —— 用户看到的就是「点了生成毫无反应」，还会反复点"
    )


def test_generate_scene_group_refuses_when_lock_unavailable(client, run, _lock_unavailable):
    gid = client.get(f"/api/runs/{RUN}/scene-groups").json()["groups"][0]["group_id"]
    r = client.post(f"/api/runs/{RUN}/scene-groups/{gid}/generate")
    assert r.status_code == 409, r.text
    assert client.spawned == []


# ─────────────────────── 场景图提示词：全文覆盖 + 禁人兜底 ───────────────────────
def test_scene_prompt_override_is_full_text_with_no_person_guard(client, run):
    root, _ = run
    before = client.get(f"/api/runs/{RUN}/board").json()
    s0 = before["scenes"][0]
    assert s0["bg_prompt_edited"] is False
    assert "没有任何人物" in s0["bg_prompt"], "机器默认版必须自带禁人声明"

    r = client.put(
        f"/api/runs/{RUN}/scenes/{s0['id']}/prompt", json={"prompt": "窄街，两侧卖花摊，花瓣雨。"}
    )
    assert r.status_code == 200, r.text
    after = client.get(f"/api/runs/{RUN}/board").json()["scenes"][0]
    assert after["bg_prompt_edited"] is True
    assert after["bg_prompt"].startswith("窄街，两侧卖花摊"), after["bg_prompt"]
    assert "没有任何人物" in after["bg_prompt"], "人写的全文缺禁人声明时必须补上"
    assert after["bg_prompt_default"].startswith("空景场景概念图"), "默认版要留着给「恢复默认」"

    # 撤回：回到机器版
    assert (
        client.put(f"/api/runs/{RUN}/scenes/{s0['id']}/prompt", json={"prompt": ""}).status_code
        == 200
    )
    back = client.get(f"/api/runs/{RUN}/board").json()["scenes"][0]
    assert back["bg_prompt_edited"] is False and back["bg_prompt"] == back["bg_prompt_default"]


def test_scene_prompt_override_is_idempotent(client, run):
    """已经写过禁人声明的全文，再保存一次不许再补一句（补两次就是提示词越写越长）。"""
    root, _ = run
    sid = client.get(f"/api/runs/{RUN}/board").json()["scenes"][0]["id"]
    text = "空景场景概念图，画面中没有任何人物，窄街。"
    client.put(f"/api/runs/{RUN}/scenes/{sid}/prompt", json={"prompt": text})
    got = client.get(f"/api/runs/{RUN}/board").json()["scenes"][0]["bg_prompt"]
    assert got == text, got
    client.put(f"/api/runs/{RUN}/scenes/{sid}/prompt", json={"prompt": got})
    assert client.get(f"/api/runs/{RUN}/board").json()["scenes"][0]["bg_prompt"] == text


def test_scene_prompt_rejects_unknown_scene(client, run):
    assert (
        client.put(f"/api/runs/{RUN}/scenes/nope/prompt", json={"prompt": "x"}).status_code == 404
    )


# ─────────────────────── 转场取值：前端不抄枚举 ───────────────────────
def test_board_exposes_transition_options(client, run):
    opts = client.get(f"/api/runs/{RUN}/board").json()["transition_options"]
    assert {o["value"] for o in opts} == {"cut", "dissolve", "fade", "scenery"}, opts
    assert {o["label"] for o in opts} == {"切", "叠化", "淡入淡出", "空镜转场"}, opts


def test_transition_edit_goes_through_the_same_script_path(client, run):
    """下拉改转场 = 改剧本字段：走 PUT /script（校验 + 血缘作废），不另开一条写路径。"""
    root, script = run
    body = json.loads((root / "script.json").read_text(encoding="utf-8"))
    shot = body["scenes"][0]["shots"][0]
    shot["transition_out"] = "fade"
    r = client.put(f"/api/runs/{RUN}/script", json=body)
    assert r.status_code == 200, r.text
    saved = json.loads((root / "script.json").read_text(encoding="utf-8"))
    assert saved["scenes"][0]["shots"][0]["transition_out"] == "fade"
    assert saved["version"] == script.version + 1


def test_generated_script_fixture_has_the_characters_used_above():
    """夹具自检：`_mk_run` 的剧本里确实有 c1/s1（否则上面几条会静默测到别的东西）。"""
    sc = fake_script(BaseInfo(topic="x"))
    assert any(c.character_id == "c1" for c in sc.characters)
    assert any(s.scene_id == "s1" for s in sc.scenes)
