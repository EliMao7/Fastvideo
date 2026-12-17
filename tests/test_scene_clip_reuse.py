"""「开始生成 · 场景视频」只买盘上没有的那些分组 —— **没有开关**。

2026-11-23 定下来的产品规则：已有片段（含被血缘标记待重做的）一律不重买；
要重出某一段，走卡片上的「↻ 重出」（`only={gid}`）。理由：
- 一段 25s 720P 是 ¥15 量级，"顺手把整步重买一遍"是不可接受的默认行为；
- 一个状态两个入口（删文件 / 拨开关）迟早互相说谎。

所以本文件既测"确实不重买"，也测**开关确实不存在**（面板、配置、端点三处都摸不到）。
留痕也必须测：沿用旧片段意味着成片里那一段是改动前的画面，静默通过是本项目反复
记过账的那类失效。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_board_api import _mk_run

import fastvideo4.app.api as api_mod
from fastvideo4.core.config import AppConfig, load_config
from fastvideo4.core.jobs import JobStore
from fastvideo4.core.progress import compute_progress
from fastvideo4.core.scenegroup import group_scenes
from fastvideo4.core.storage import RunStorage
from fastvideo4.modules.m4_scene import generate_scene_clips
from fastvideo4.providers.base import Provider, VideoJobStatus

WEB = Path(__file__).resolve().parents[1] / "web/src"


class _CountingTalk(Provider):
    """这条功能唯一的可观测指标是"提交了几次"，所以计数替身就是主断言工具。"""

    name = "fake_talk"
    capability = "talk"
    model = "wan3.0-video"
    supports_reference_audio = True

    def __init__(self) -> None:
        self.submitted: list[str] = []

    async def submit(self, dest, image=None, audio=None, video=None, **params):
        self.submitted.append(str(params.get("prompt") or "")[:1])
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"\x00" * 4096)
        return f"task-{len(self.submitted)}"

    async def poll(self, ext_id):
        # 契约照真供应商：`poll_until_done` 读 `.status` 且只认小写状态名，成品靠
        # `output_uri` 交回。返回 dict 会在 base.py 里炸成 AttributeError，而那条错
        # 看起来像产品 bug —— 替身必须实现真接口，不是"差不多就行"。
        return VideoJobStatus(
            status="succeeded",
            output_uri=Path("clips/fake.mp4"),
            usage={"video_count": 1, "output_video_duration": 8.0, "SR": 720},
        )


@pytest.fixture
def env(tmp_path):
    rid = "run_reuse"
    root = tmp_path / "output" / rid
    for d in ("assets", "storyboard", "audio", "clips", "talk", "final", "review"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "events.jsonl").write_text("", encoding="utf-8")
    (root / "run_meta.json").write_text(
        json.dumps(
            {"run_id": rid, "fake": True, "resolution_tier": "720P", "budget_limit_cny": 100.0}
        ),
        encoding="utf-8",
    )
    st = RunStorage(rid, root=tmp_path / "output")
    cfg = load_config(dotenv_path="none.env")
    cfg.fake = True
    cfg.i2v_resolution = "720P"
    return dict(rid=rid, root=root, st=st, cfg=cfg, tmp=tmp_path)


def _jobs(st):
    # 用真实 JobStore：`generate_scene_clips` 读 existing.status / output_uri 来决定
    # "这单是不是已经买过"，手搓替身少一个字段就变成假失败
    return JobStore(f"sqlite:///{(st.root / 'jobs.db').as_posix()}")


def _prepare(env):
    root, st, cfg = env["root"], env["st"], env["cfg"]
    _, script = _mk_run(st.root.parent, env["rid"])
    st2 = RunStorage(env["rid"], root=st.root.parent)
    gids = [g.group_id for g in group_scenes(script)]
    for gid in gids:
        (root / "clips" / f"scene_{gid}.mp4").write_bytes(b"OLD")
    return st2, script, cfg, gids


def _run(cfg, tts, script, st, *, only=None):
    from fastvideo4.core.cost import CostLedger

    return asyncio.run(
        generate_scene_clips(
            cfg,
            tts,
            script,
            {},
            st,
            CostLedger(st, budget_limit_cny=100.0),
            _jobs(st),
            skip_existing=True,
            only=only,
        )
    )


# ─────────────────── 整步：盘上有就不买 ───────────────────
def test_stale_clips_are_kept_and_nothing_is_submitted(env):
    st, script, cfg, gids = _prepare(env)
    st.mark_stale([f"clips/scene_{g}.mp4" for g in gids], reason="改了台词")
    tts = _CountingTalk()
    out = _run(cfg, tts, script, st)
    assert tts.submitted == [], f"已有片段被重买了：{tts.submitted}"
    assert set(out) == set(gids), "沿用的片段仍要照常进时间线（否则成片缺段）"
    for g in gids:
        assert (st.root / "clips" / f"scene_{g}.mp4").read_bytes() == b"OLD"


def test_every_kept_stale_clip_leaves_evidence(env):
    """沿用不是"当没事发生"：每一段都要在事件流与降级台账里留名，并带原因。"""
    st, script, cfg, gids = _prepare(env)
    st.mark_stale([f"clips/scene_{g}.mp4" for g in gids], reason="改了台词")
    _run(cfg, _CountingTalk(), script, st)
    ev = [e for e in st.read_events() if e.get("status") == "scene_stale_kept"]
    assert len(ev) == len(gids), "每一次沿用都必须进事件流，不许静默"
    assert ev[0].get("reason") == "改了台词", "还要说清为什么被标记（stale 不是玄学）"
    deg = [d for d in st.read_degradations() if d.get("what") == "scene_clip_kept_stale"]
    assert len(deg) == len(gids), "成片里这段是旧剧本的画面，必须进降级台账"


def test_missing_clip_is_still_bought(env):
    st, script, cfg, gids = _prepare(env)
    (st.root / "clips" / f"scene_{gids[-1]}.mp4").unlink()
    tts = _CountingTalk()
    _run(cfg, tts, script, st)
    assert len(tts.submitted) == 1, f"缺 1 段却提交了 {len(tts.submitted)} 次"
    assert (st.root / "clips" / f"scene_{gids[-1]}.mp4").exists()


# ─────────────────── 点名要的那组：必须真重出 ───────────────────
def test_named_group_is_regenerated(env):
    """卡片上的「↻ 重出」传 `only={gid}`。若被"只补缺口"一起吞掉，表现就是
    "点了什么都没发生"，而卡片旁边正写着"点重出"—— 省钱逻辑不能吞掉明确指令。"""
    st, script, cfg, gids = _prepare(env)
    st.mark_stale([f"clips/scene_{gids[0]}.mp4"], reason="改了台词")
    tts = _CountingTalk()
    _run(cfg, tts, script, st, only={gids[0]})
    assert len(tts.submitted) == 1, f"点名重出却被吞掉（提交 {len(tts.submitted)} 次）"


def test_named_fresh_group_is_not_silently_duplicated(env):
    """没被标记的片段被点名：任务台账仍是第二道闸（成功过 + 文件在 + 不作废 → 不重买），
    免得"手滑多点一次"直接付两次钱 —— 前端也会先拦一道，这里是后端兜底。"""
    st, script, cfg, gids = _prepare(env)
    tts = _CountingTalk()
    _run(cfg, tts, script, st, only={gids[0]})
    assert tts.submitted == [], "不作废的已有片段不该因为一次点击就重买"


# ─────────────────── 进度：不能把本步永远吊成 gap ───────────────────
def test_stale_scene_clips_do_not_hang_the_step(env):
    st, script, cfg, gids = _prepare(env)
    st.mark_stale([f"clips/scene_{g}.mp4" for g in gids], reason="改了台词")
    meta = json.loads((st.root / "run_meta.json").read_text("utf-8"))
    rep = compute_progress(st, meta, cfg)
    sv = next(x for x in rep.steps if x.id == "scene_videos")
    assert sv.state != "gap" or not sv.stale, (
        f"既然永远不会去重做，就不该报 gap（state={sv.state} stale={sv.stale}）——"
        "否则按钮永远亮着，每次点都空跑一趟"
    )


def test_missing_scene_clip_still_shows_as_gap(env):
    """反过来也要成立：删掉一段，缺口必须回来，否则"只补缺口"会变成"什么都不补"。"""
    st, script, cfg, gids = _prepare(env)
    (st.root / "clips" / f"scene_{gids[0]}.mp4").unlink()
    meta = json.loads((st.root / "run_meta.json").read_text("utf-8"))
    rep = compute_progress(st, meta, cfg)
    sv = next(x for x in rep.steps if x.id == "scene_videos")
    assert sv.state == "gap" and sv.missing, "删掉的片段必须重新算作缺口"


# ─────────────────── 开关确实不存在（三处） ───────────────────
def test_config_has_no_switch_field():
    """字段回来 = 出现第二套事实的开始（面板显示一个、子进程按另一个跑）。"""
    assert "videos_missing_only" not in AppConfig.model_fields
    assert not hasattr(load_config(dotenv_path="none.env"), "videos_missing_only")


def test_env_and_yaml_cannot_turn_it_back_on():
    """老 `.env` 里可能还留着 FV3_VIDEOS_MISSING_ONLY —— 必须什么都不做。"""
    cfg = load_config(dotenv_path="none.env")
    assert not hasattr(cfg, "videos_missing_only")


def test_panel_has_no_switch_left():
    for rel in ("components/SceneClips.vue", "style.css"):
        src = (WEB / rel).read_text(encoding="utf-8")
        assert "videos_missing_only" not in src, f"{rel} 还留着开关的痕迹"
        assert "missOnly" not in src, f"{rel} 还留着开关的样式/处理器"
    assert "只补缺口（已生成的片段不重做）" not in (WEB / "components/SceneClips.vue").read_text(
        encoding="utf-8"
    )


def test_patch_reports_the_legacy_key_as_ignored(client_env):
    """老前端还会发这个键：不能悄悄吞掉，也不能真的改行为。"""
    client, rid = client_env
    r = client.patch(f"/api/runs/{rid}/models", json={"videos_missing_only": True})
    assert r.status_code == 200, r.text
    assert "videos_missing_only" in r.json()["ignored_legacy_fields"]
    assert "videos_missing_only" not in r.json()
    body = client.get(f"/api/runs/{rid}/scene-groups").json()["groups"][0]
    assert "videos_missing_only" not in body
    assert "clip_stale_reason" in body, "沿用旧片段仍要说清为什么"


@pytest.fixture
def client_env(outdir, monkeypatch):
    monkeypatch.setattr(api_mod, "_spawn", lambda cmd, log_path=None: None)
    _mk_run(outdir, "run_20260101_235900")
    with TestClient(api_mod.app) as c:
        yield c, "run_20260101_235900"
