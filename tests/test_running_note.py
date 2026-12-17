"""按钮为什么是灰的 —— `/steps` 必须把"此刻在跑的是哪件事"一并交出来。

原来只有一个 `running: bool`：用户看着灰按钮，分不清是本 run 正在跑、还是别的 run
占着全局锁，也不知道跑了多久、是不是卡死了。这条数据同时喂面板上那一行
「正在进行【X】任务」，所以三个回落顺序也要钉住（锁里的 label → 本 run 的 active 步骤
→ kind 中文表）—— 老锁文件没有 label 字段，回落到哪儿是可测的行为，不是巧合。
"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient
from test_board_api import _mk_run

import fastvideo4.app.api as api_mod
from fastvideo4.core import tasklock

RID = "run_20260101_235900"
OTHER = "run_20260101_000008"


@pytest.fixture
def client_env(outdir, monkeypatch):
    monkeypatch.setattr(api_mod, "_spawn", lambda cmd, log_path=None: None)
    _mk_run(outdir, RID)
    _mk_run(outdir, OTHER)
    with TestClient(api_mod.app) as c:
        yield c, outdir


def _lock(outdir, **over):
    """直接写锁文件（比 acquire 更好控：能造出"老格式没 label"和"pid 是 API 进程"两种形状）。"""
    now = time.time()
    data = {
        "run_id": RID,
        "kind": "step",
        "pid": 17908,
        "started": now - 90,
        "heartbeat": now - 5,
    }
    data.update(over)
    if not data.get("label"):
        data.pop("label", None)
    tasklock.lock_path(outdir).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def test_idle_run_has_nothing_to_report(client_env):
    client, _ = client_env
    body = client.get(f"/api/runs/{RID}/steps").json()
    assert body["running"] is False
    assert body["running_info"] is None, "没人在跑时不许造一条空的『正在进行【】』"


def test_label_from_the_lock_wins_and_mine_is_true(client_env):
    client, outdir = client_env
    _lock(outdir, label="生成场景视频", worker_pid=30496)
    info = client.get(f"/api/runs/{RID}/steps").json()["running_info"]
    assert info["mine"] is True and info["run_id"] == RID
    assert info["label"] == "生成场景视频"
    assert info["pid"] == 30496 and info["api_pid"] == 17908
    assert info["worker_is_api"] is False, "干活的不是建锁的 API 进程，这个区别要能看出来"
    assert 85 <= info["since_sec"] <= 95 and 0 <= info["beat_age_sec"] <= 30


def test_old_lock_without_label_falls_back_to_the_active_step(client_env):
    """锁里没写 label（升级前的残留锁 / CLI 直接起的进程）：本 run 至少知道在跑哪一步。"""
    client, outdir = client_env
    _lock(outdir)  # kind="step"，无 label
    info = client.get(f"/api/runs/{RID}/steps").json()["running_info"]
    assert info["mine"] is True
    assert info["label"], "回落不到任何东西就会渲染成【】"
    steps = client.get(f"/api/runs/{RID}/steps").json()["steps"]
    active = [s["label"] for s in steps if s["state"] == "active"]
    assert info["label"] in active or active == []


def test_another_run_holding_the_lock_is_named(client_env):
    """别的 run 占着全局锁：这一行就是"按钮为什么灰"的唯一答案，必须点名是谁。"""
    client, outdir = client_env
    _lock(outdir, run_id=OTHER, kind="script_regen", label="剧本改写")
    body = client.get(f"/api/runs/{RID}/steps").json()
    info = body["running_info"]
    assert info["mine"] is False and info["run_id"] == OTHER
    assert info["label"] == "剧本改写"
    assert body["running"] is False, "本 run 没在跑，只是全局锁被别人占着"


def test_kind_table_covers_every_kind_the_code_writes(client_env):
    """回落表必须覆盖所有会写进锁的 kind：漏一个就显示英文原词，而 kind 是内部路由名。

    必须让**别的 run** 持锁才测得到这张表 —— 本 run 持锁时会先回落到进度视图里的
    active 步骤（那比 kind 表准），五个 kind 就会全被同一个步骤名吃掉（第一版就这么写错了）。
    """
    client, outdir = client_env
    seen = set()
    for kind in ("step", "script_regen", "asset-gen", "scene-gen", "graph"):
        _lock(outdir, run_id=OTHER, kind=kind)
        info = client.get(f"/api/runs/{RID}/steps").json()["running_info"]
        assert info["mine"] is False
        assert info["label"] != kind, f"kind={kind} 没进中文表"
        assert info["label"] not in ("", None)
        seen.add(info["label"])
    assert len(seen) == 5, f"表里有 kind 共用了同一个说法：{seen}"


def test_run_step_writes_the_step_label_before_spawning(client_env):
    """点「开始生成」后锁里就得有步骤名 —— 子进程还没起来的那 1 秒用户也在看面板。"""
    client, outdir = client_env
    r = client.post(f"/api/runs/{RID}/step")
    assert r.status_code == 202, r.text
    label = r.json()["label"]
    d = json.loads(tasklock.lock_path(outdir).read_text(encoding="utf-8"))
    assert d["label"] == label, f"锁里是 {d.get('label')!r}，接口说 {label!r}"
    assert d["step_id"] == r.json()["step"]


def test_client_sees_a_human_phrase_in_the_409(client_env):
    """抢不到锁时的报错也要说人话（原来只有 kind="step"）。"""
    client, outdir = client_env
    _lock(outdir, run_id=OTHER, label="生成角色图")
    r = client.post(f"/api/runs/{RID}/step")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "生成角色图" in detail and OTHER in detail
