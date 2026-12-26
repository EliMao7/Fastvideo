"""全局单任务锁：同一时刻整个系统只允许一个生成任务在跑。

为什么是全局而不是 per-run：AI 短剧生成很贵（cinema 一档一次几十到上百元），
用户明确要求"一次只能进行一个任务"。连点两次「开始生成」、或一边生成一边改剧本
重生成，都会让同一批镜头付两次钱 —— 而所有会 spawn 子进程的端点此前**完全没有锁**。

实现选择：
- 锁文件 `output/.task.lock`，用 `O_CREAT|O_EXCL` 原子创建，避免"检查后再创建"的竞态窗口；
- 心跳 = 锁内 `heartbeat` 时间戳；**不用 `os.kill(pid,0)` 探活**（Windows 上语义不安全，
  可能误伤无关进程）；
- 心跳由**持锁子进程自己的后台线程**每 60s 刷一次（`start_heartbeat`），阶段边界上的
  显式 `heartbeat()` 调用只是补充：单次视频轮询最长 `i2v_poll_timeout_min`=30 分钟，
  只靠阶段边界刷心跳会让活着的任务被误判成僵尸；
- 心跳过期（>300s）视为僵尸锁，抢占 = 先删残留文件、再用 O_EXCL 原子重建，并把被抢占者
  写进新锁的 `took_over_from`（锁文件是唯一的事后发现场，事件流可能还没落盘）；
- 提供 `release()` 与人工 `force_release()`（进程被外部杀死后的解锁通道）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

HEARTBEAT_INTERVAL_SEC = 60.0  # 持锁进程自证活着的间隔（后台线程）
HEARTBEAT_TIMEOUT_SEC = 300.0  # 连续 5 拍没心跳即视为僵死
# 兜底：锁记录里连一个可用时间戳都没有（手写/损坏）时，按"很久以前"判僵死，防永久死锁。
# 正常记录走不到这里 —— 心跳年龄超 300s 就先被判僵死了。
HARD_TTL_SEC = 2 * 3600.0
LOCK_NAME = ".task.lock"

#: 本进程已起的心跳线程：已解析的 output_dir → 停止信号。release/force_release 据此
#: 顺手停掉，避免"锁已交出去、线程还在替别人续命"。
_tickers: dict[str, threading.Event] = {}


def lock_path(output_dir: Path) -> Path:
    return output_dir / LOCK_NAME


def _read(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def status(output_dir: Path) -> dict[str, Any]:
    """当前任务占用情况。`busy=False` 时其余字段为空。"""
    path = lock_path(output_dir)
    data = _read(path)
    if not data:
        return {"busy": False}
    age = time.time() - float(data.get("heartbeat") or data.get("started") or 0)
    if age > HARD_TTL_SEC:
        return {"busy": False, "stale_lock": data, "stale_reason": "ttl"}
    if age > HEARTBEAT_TIMEOUT_SEC:
        return {"busy": False, "stale_lock": data, "stale_reason": "heartbeat"}
    return {"busy": True, **data}


def acquire(
    output_dir: Path,
    run_id: str,
    kind: str,
    *,
    adopt_same_run: bool = False,
    label: str = "",
) -> tuple[bool, dict[str, Any]]:
    """抢锁。返回 (是否抢到, 当前状态)。僵尸锁会被抢占。

    `adopt_same_run=True` 供**子进程**使用：Web API 在 spawn 前先持锁（否则 spawn
    到子进程建锁之间有约 1 秒空窗，第二次点击会再 spawn 一个子进程 → 同阶段跑两遍
    烧双份钱）。子进程发现锁属于自己这个 run 时认领它并刷新心跳，结束时释放。

    `label` 是给人看的那句话（"生成场景视频"），比 `kind`（"step"）具体；不知道就先留空，
    真正开跑的进程随后用 `set_label` 补上 —— 见那个函数的注释，为什么必须它来补。
    """
    path = lock_path(output_dir)
    st = status(output_dir)
    if st.get("busy"):
        if adopt_same_run and st.get("run_id") == run_id:
            heartbeat(output_dir)
            return True, st
        return False, st
    took_over_from: dict[str, Any] | None = None
    if st.get("stale_lock"):
        # 抢占僵尸锁：**必须先删残留文件、再 O_EXCL 重建**。
        # 此前这里是"先 _write 覆写锁文件、再 O_EXCL 创建"—— 覆写之后文件必然存在，
        # 创建必然 FileExistsError → 永远返回 False：注释承诺的抢占是死代码，任何一次
        # 子进程被杀都会把系统永久锁死（而日志上看着像"有人抢占过"）。
        stale = dict(st["stale_lock"])
        # 只在"盘上还是刚才那条僵尸记录"时才删：万一原进程此刻刷了心跳（它还活着），
        # 删掉就等于放两个进程并发跑同一批镜头 —— 那是双份钱。比对不过就不删，
        # 让下面的 O_EXCL 认输。
        if _read(path) == stale:
            try:
                path.unlink()
            except OSError:
                pass
            took_over_from = {
                "run_id": stale.get("run_id"),
                "kind": stale.get("kind"),
                "pid": stale.get("pid"),
                "reason": st.get("stale_reason"),
                "last_heartbeat": stale.get("heartbeat"),
            }
    now = time.time()
    data = {
        "run_id": run_id,
        "kind": kind,
        "label": label,
        "pid": os.getpid(),
        "started": now,
        "heartbeat": now,
    }
    if not label:
        data.pop("label")  # 没话可说就不写空串：面板会把空标签渲染成【】
    if took_over_from is not None:
        data["took_over_from"] = took_over_from  # 抢占必须留痕，便于事后追责
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        # 文件在 status 与 open 之间被别人创建（真竞态，或僵尸锁刚被救活）：认输，不覆盖
        return False, _read(path) or {"busy": True}
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2))
    return True, data


def heartbeat(output_dir: Path, run_id: str | None = None) -> bool:
    """刷心跳，返回是否真的刷了。给了 run_id 就只在锁仍属于自己时刷。

    锁易主（人工解锁后别人抢到）还继续刷，等于替别人续命 —— 那两个进程就会同时跑
    同一批镜头，正是本模块要防的事。
    """
    path = lock_path(output_dir)
    data = _read(path)
    if not data:
        return False
    if run_id is not None and data.get("run_id") != run_id:
        return False
    data["heartbeat"] = time.time()
    _write(path, data)
    return True


def set_label(
    output_dir: Path, run_id: str, label: str, *, step_id: str = "", worker_pid: int | None = None
) -> bool:
    """把"此刻在跑的是哪件事"写进锁，并补上真正干活的进程号。返回是否真的写了。

    为什么非得由干活的人来写：
    - `kind` 只有 `"step"` 这种粒度，而按钮置灰时用户唯一想知道的就是"到底哪一步在占着"；
      进度视图只算得出**本 run** 的这一步，换成别的 run 持锁时无从推断。
    - 锁是 API 在 spawn **之前**建的（防双份钱的空窗），所以锁里的 `pid` 是 API 进程，
      子进程走 `adopt_same_run` 只刷心跳、不覆写 pid —— 事后查"谁把锁占了 40 分钟"根本查不到人头。

    只在锁仍属于 `run_id` 时写：锁已易主还改标签，等于在别人脸上贴自己的名字
    （和 `heartbeat` 同一个道理）。
    """
    path = lock_path(output_dir)
    data = _read(path)
    if not data or data.get("run_id") != run_id:
        return False
    data["label"] = label
    if step_id:
        data["step_id"] = step_id
    data["worker_pid"] = int(worker_pid if worker_pid is not None else os.getpid())
    _write(path, data)
    return True


def _stop_ticker(output_dir: Path) -> None:
    evt = _tickers.pop(str(Path(output_dir).resolve()), None)
    if evt is not None:
        evt.set()


def start_heartbeat(
    output_dir: Path, run_id: str, *, interval: float = HEARTBEAT_INTERVAL_SEC
) -> Callable[[], None]:
    """起后台守护线程每 `interval` 秒自证活着，返回停止函数（`release` 也会顺手停）。

    为什么必须有它：**只有持锁的那个进程知道自己还活着**。此前心跳只在阶段/场景组之间
    刷，而单次视频轮询最长 `i2v_poll_timeout_min`=30 分钟 —— 长轮询期间心跳年龄超过
    HEARTBEAT_TIMEOUT_SEC，`status()` 就报 busy=False：面板说空闲、`_require_idle`
    全部放行、按钮不置灰，用户在任务真跑着真花钱的时候被告知"没人在跑"。有了自证线程，
    HEARTBEAT_TIMEOUT_SEC 就不必去猜任何一次厂商调用能有多久。

    ⚠ 只在**抢到锁的子进程**里调用。常驻的 API 进程绝不能起它：API 一旦自证活着，
    子进程死了锁也永远不会僵死，系统就永久卡死了。
    """
    key = str(Path(output_dir).resolve())
    _stop_ticker(output_dir)  # 同进程重复起：先停旧的，别留两个线程互相刷
    stop_evt = threading.Event()
    _tickers[key] = stop_evt
    path = lock_path(output_dir)

    def _beat() -> None:
        while not stop_evt.wait(interval):  # wait 返回 True = 被叫停，立刻退出
            try:
                cur = _read(path)
                if cur is not None and cur.get("run_id") != run_id:
                    break  # 锁已易主：停手，别替别人续命
                heartbeat(output_dir, run_id)
            except Exception:  # noqa: BLE001  心跳写失败不该拖垮已经付费的生成链
                pass

    threading.Thread(target=_beat, name="tasklock-heartbeat", daemon=True).start()
    return lambda: _stop_ticker(output_dir)


def release(output_dir: Path, run_id: str | None = None) -> bool:
    """释放锁。run_id 给定且与锁不符时不删（防止误删别人的锁）。"""
    _stop_ticker(output_dir)  # 交锁就停心跳，别留着线程替下一位续命
    path = lock_path(output_dir)
    data = _read(path)
    if data is None:
        return True
    if run_id and data.get("run_id") != run_id:
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


def force_release(output_dir: Path) -> dict[str, Any] | None:
    """人工解锁（进程被外部杀死后）。返回被删掉的锁内容供记事件。"""
    _stop_ticker(output_dir)
    path = lock_path(output_dir)
    data = _read(path)
    try:
        path.unlink()
    except OSError:
        pass
    return data
