"""口型通道的协议错误止损（回归 run_20261002_235904 的卡死）。

现场：`.env` 的 FV3_TALK_MODEL=wan3.0-video，而当时的口型通道发的是
media=[first_frame, driving_audio]；wan3.0 的 media 枚举里**没有** driving_audio
→ 每个对白镜头重试 3 次全 400，再降级成**无口型**片段，对白镜头等于白做。
现在：识别出协议错误就**立即止损**，不空转重试（`is_protocol_error`）。

A/B 链与备用口型通道（换一套协议再试一次）已于 2026-11-04 删除，所以这里只测
"止损 + 响亮失败 + 事件留痕"这三件事 —— 上层拿到异常后走 I2V+叠音降级（见
`tests/test_m6_talk.py::test_talk_failure_falls_back_to_overlay`）。
"""

from __future__ import annotations

import pytest
from PIL import Image

from fastvideo4.modules.m6_talk import _s2v_one
from fastvideo4.providers.base import ProviderError, is_protocol_error
from fastvideo4.providers.dashscope import DashScopeVLMProvider
from fastvideo4.providers.fake import FakeTalkProvider

PROTO_MSG = (
    "HTTP 400: Input should be 'first_frame', 'last_frame', 'reference_image', "
    "'reference_video', 'reference_audio', 'file' or 'link': input.media.1.type"
)


def test_is_protocol_error_recognizes_media_enum_rejection():
    assert is_protocol_error(PROTO_MSG) is True
    assert is_protocol_error("HTTP 429: rate limited") is False
    assert is_protocol_error("connection reset by peer") is False


def test_vlm_unwraps_nested_chinese_json():
    """qwen-vl 实测返回 {"评审结论": {...}}：不解包则终审/自校准锚全废。"""
    parsed = DashScopeVLMProvider._parse('{"评审结论": {"passed": true, "score": 0.8}}')
    assert parsed["passed"] is True and parsed["score"] == 0.8
    # 平铺结构不受影响
    flat = DashScopeVLMProvider._parse('{"passed": false, "score": 0.2}')
    assert flat["passed"] is False
    # 真的缺字段仍然报错（不伪造默认值）
    with pytest.raises(Exception):
        DashScopeVLMProvider._parse('{"别的": 1}')


class ProtocolRejectingTalk(FakeTalkProvider):
    """模拟"模型不接受这套 media 协议"：每次 submit 都回同一条 400。"""

    name = "fake_wan30_protocol_reject"

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def submit(self, dest, image=None, audio=None, **params):
        self.calls += 1
        raise ProviderError(PROTO_MSG)


async def test_protocol_error_stops_retrying_and_raises_loudly(
    cfg, storage, ledger, jobs, tmp_path
):
    """协议错误只试一次就止损，并留下 `s2v_protocol_mismatch` 事件供看板/复盘。

    两个断言各有其痛处：
    - 重试次数：协议不匹配重试 N 次结果相同，那 N 次往返就是"卡住不动"的观感来源；
    - 事件留痕：上层降级只看得到"这镜失败了"，没有这条事件就分不清"通道规格不满足"
      与"暂时性失败"，排查方向完全不同。
    """
    image = tmp_path / "frame.png"
    Image.new("RGB", (16, 28), (30, 30, 30)).save(image)
    dest = storage.path("talk", "shot_s1_01.mp4")

    primary = ProtocolRejectingTalk()
    with pytest.raises(ProviderError):
        await _s2v_one(
            cfg,
            primary,
            image,
            dest,
            ledger,
            jobs,
            storage,
            "s1_01",
            prompt="她低语道：“来了”",
            duration_sec=5,
        )
    assert primary.calls == 1, "协议错误不该原地重试（本应 retry_per_shot+1 次）"
    evs = storage.read_events()
    assert any(e.get("status") == "s2v_protocol_mismatch" for e in evs), evs
    assert not dest.exists()  # 没产出就别冒充口型片段（降级由上层走 clips 通道）


async def test_transient_failure_does_retry(cfg, storage, ledger, jobs, tmp_path):
    """与上一条成对：瞬时错误（429/5xx/网络）**要**重试，否则一次抖动就整镜降级。"""
    image = tmp_path / "frame.png"
    Image.new("RGB", (16, 28), (30, 30, 30)).save(image)
    dest = storage.path("talk", "shot_s1_02.mp4")
    await _s2v_one(
        cfg,
        FakeTalkProvider(fail_first=1),
        image,
        dest,
        ledger,
        jobs,
        storage,
        "s1_02",
        prompt="他说道：“没事”",
        duration_sec=5,
    )
    assert dest.exists()
    evs = storage.read_events()
    assert any(e.get("status") == "s2v_attempt_failed" for e in evs), evs
