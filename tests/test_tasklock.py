"""全局任务锁：抢占僵尸锁、持锁期间自证活着、交锁即停心跳。

三条是同一个机制的三面，任何一面坏了"一次只跑一个任务"这个承诺就失真：
- 抢占失效 → 任何一次子进程被杀就把系统永久锁死（而面板还报"空闲"）；
- 长轮询期间不刷心跳 → 活着的任务被判僵尸，守卫全部放行，用户在真花钱时被告知"没人在跑"；
- 交锁后线程还在刷 → 替别人的锁续命，两个进程并发跑同一批镜头。
"""

from __future__ import annotations

import json
import time

import pytest

from fastvideo4.core import tasklock


@pytest.fixture(autouse=True)
def _no_lingering_tickers():
    """心跳线程是守护线程，但跨用例留着会替别人的锁续命 —— 每个用例结束都清干净。"""
    yield
    for evt in list(tasklock._tickers.values()):
        evt.set()
    tasklock._tickers.clear()


def _write_lock(outdir, *, run_id="run_a", kind="step", age_sec=0.0):
    now = time.time() - age_sec
    data = {"run_id": run_id, "kind": kind, "pid": 4242, "started": now, "heartbeat": now}
    tasklock.lock_path(outdir).write_text(json.dumps(data), encoding="utf-8")
    return data


def _read_lock(outdir) -> dict:
    return json.loads(tasklock.lock_path(outdir).read_text(encoding="utf-8"))


# ─────────────────── 抢占僵尸锁（此前是永远失败的死代码） ───────────────────
def test_stale_lock_is_taken_over(outdir):
    _write_lock(outdir, run_id="run_dead", age_sec=tasklock.HEARTBEAT_TIMEOUT_SEC + 1)
    assert tasklock.status(outdir)["busy"] is False  # 前置：确实被判成僵尸

    ok, data = tasklock.acquire(outdir, "run_new", "step")
    assert ok is True, "僵尸锁必须抢得到，否则崩溃一次就把系统永久锁死"
    assert data["run_id"] == "run_new"
    # 抢占要留痕：谁被抢、为什么被抢 —— 锁文件是唯一的事后发现场
    assert data["took_over_from"]["run_id"] == "run_dead"
    assert data["took_over_from"]["reason"] == "heartbeat"
    assert _read_lock(outdir)["run_id"] == "run_new"
    assert tasklock.status(outdir)["busy"] is True


def test_live_lock_is_not_taken_over(outdir):
    _write_lock(outdir, run_id="run_live", age_sec=1.0)

    ok, st = tasklock.acquire(outdir, "run_new", "step")
    assert ok is False
    assert st["run_id"] == "run_live"
    # 活锁一个字都不许改：旧实现会往里塞 taken_over_by，日志上看着像"抢占过了"其实没抢成
    assert "taken_over_by" not in _read_lock(outdir)


def test_takeover_backs_off_if_the_lock_just_came_alive(outdir, monkeypatch):
    """status() 判它僵死、但盘上那条记录已经变了 → 不许删，认输。

    删掉一个刚刷过心跳的锁，等于放两个进程并发跑同一批镜头 —— 那是双份钱。
    """
    _write_lock(outdir, run_id="run_live", age_sec=0.0)  # 盘上其实是新鲜的
    monkeypatch.setattr(
        tasklock,
        "status",
        lambda _d: {
            "busy": False,
            "stale_lock": {"run_id": "run_gone", "kind": "step", "heartbeat": 1.0},
            "stale_reason": "heartbeat",
        },
    )

    ok, _ = tasklock.acquire(outdir, "run_new", "step")
    assert ok is False
    assert _read_lock(outdir)["run_id"] == "run_live", "比对不过就不许动盘上那条锁"


# ─────────────────── 持锁期间自证活着（长轮询不再假死） ───────────────────
def test_heartbeat_thread_keeps_lock_busy_across_a_long_poll(outdir, monkeypatch):
    """单次视频轮询最长 30 分钟，期间没有阶段边界可刷心跳 —— 靠后台线程自证活着。

    没有它，长轮询期间 status() 会报 busy=False：面板说空闲、_require_idle 全放行、
    按钮不置灰，用户在任务真跑着真花钱的时候被告知"没人在跑"。
    """
    monkeypatch.setattr(tasklock, "HEARTBEAT_TIMEOUT_SEC", 0.2)
    assert tasklock.acquire(outdir, "run_a", "step")[0] is True
    tasklock.start_heartbeat(outdir, "run_a", interval=0.05)

    time.sleep(0.6)  # 3 倍超时：没有心跳线程的话这里必然已被判成僵尸
    st = tasklock.status(outdir)
    assert st["busy"] is True, "长轮询期间锁必须一直 busy"
    assert st["run_id"] == "run_a"


def test_release_stops_the_heartbeat_thread(outdir):
    assert tasklock.acquire(outdir, "run_a", "step")[0] is True
    tasklock.start_heartbeat(outdir, "run_a", interval=0.05)

    assert tasklock.release(outdir, "run_a") is True
    assert not tasklock._tickers, "交锁必须停心跳"
    time.sleep(0.2)
    assert not tasklock.lock_path(outdir).exists(), "已停的线程不许把锁文件写回来"


def test_heartbeat_refuses_to_revive_a_lock_that_changed_owner(outdir):
    """人工解锁后别人抢到锁：旧进程的线程不许再替新主人续命。"""
    assert tasklock.acquire(outdir, "run_a", "step")[0] is True
    tasklock.start_heartbeat(outdir, "run_a", interval=0.05)

    tasklock.force_release(outdir)  # 人工解锁（顺带停掉本进程的线程）
    assert tasklock.acquire(outdir, "run_b", "step")[0] is True

    # 模拟"旧进程的心跳线程还在跑"：按 run_a 的身份去刷
    assert tasklock.heartbeat(outdir, "run_a") is False
    time.sleep(0.15)
    assert tasklock.status(outdir)["run_id"] == "run_b"


# ─────────────────── 锁里得写着"是哪件事在跑"（按钮置灰的理由） ───────────────────
def test_acquire_stores_label_but_omits_it_when_unknown(outdir):
    assert tasklock.acquire(outdir, "run_a", "step", label="生成场景视频")[0] is True
    assert tasklock.status(outdir)["label"] == "生成场景视频"
    tasklock.release(outdir, "run_a")
    assert tasklock.acquire(outdir, "run_a", "step")[0] is True
    # 建锁时还算不出是哪一步 —— 那就干脆不写，不能留空串：面板会渲染成【】
    assert "label" not in _read_lock(outdir)


def test_set_label_records_the_worker_pid(outdir):
    """锁里的 `pid` 是建锁的 API 进程；干活ing 的子进程必须自己补一条，否则查不到人头。"""
    tasklock.acquire(outdir, "run_a", "step", label="生成步骤")
    ok = tasklock.set_label(
        outdir, "run_a", "生成场景视频", step_id="scene_videos", worker_pid=30496
    )
    assert ok is True
    d = _read_lock(outdir)
    assert d["label"] == "生成场景视频" and d["step_id"] == "scene_videos"
    assert d["worker_pid"] == 30496 and d["pid"] != 30496, "两个 pid 混成一个就没法追责了"


def test_set_label_refuses_to_relabel_another_runs_lock(outdir):
    """和 heartbeat 同一个道理：锁已易主还改标签 = 在别人脸上贴自己的名字。"""
    assert tasklock.acquire(outdir, "run_a", "step", label="生成剧本")[0] is True
    assert tasklock.set_label(outdir, "run_b", "生成场景视频") is False
    assert _read_lock(outdir)["label"] == "生成剧本"
    assert tasklock.lock_path(outdir).parent.exists()
    # 没有锁时也拒绝（不能凭空造一把）
    tasklock.release(outdir, "run_a")
    assert tasklock.set_label(outdir, "run_a", "生成剧本") is False
    assert not tasklock.lock_path(outdir).exists()
