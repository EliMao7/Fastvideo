"""端点（base_url）：`.env` 是唯一默认值来源，且**每一条通道**都跟着换。

**这一组测试守的是什么**：默认端点曾写在四个地方（config 字段默认值、load_config 的
兜底字符串、providers/dashscope.py 的 `API_BASE`、utils/dashscope_upload.py 又抄一份），
于是出现过两类真实事故，都在这里钉住：

1. **半换**：`.env` 改了任务端点，只有 s2v/万相视频跟着走，t2i 立绘与临时文件上传仍打
   公共端点 → 报错是 url/access 或 400 url error，看起来像"KEY 没权限/图坏了"；
2. **提交与轮询不同端点**：只会得到"任务不存在"，看起来像模型不稳（s2v 实测踩过）。

所以断言的不是"某个 provider 的字段等于某个值"，而是"换一个根地址，**全部**请求都换"。
"""

from __future__ import annotations

import json

import pytest
import respx
from httpx import Response

from fastvideo4.core import endpoints
from fastvideo4.core.config import AppConfig, load_config
from fastvideo4.providers import factory
from fastvideo4.providers.base import Capability
from fastvideo4.utils.dashscope_upload import upload_local_file

#: 假想的套餐/业务空间端点（形状与 `token-plan.cn-beijing.maas.aliyuncs.com` 一致）
_ROOT = "https://ws-example.cn-beijing.maas.aliyuncs.com"
_TASK = f"{_ROOT}/api/v1"
_COMPAT = f"{_ROOT}/compatible-mode/v1"
_PUBLIC_TASK = "https://dashscope.aliyuncs.com/api/v1"
_PUBLIC_COMPAT = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def look(**kv):
    """造一个"变量名→值"的查找函数（空串=没设），把 endpoints 的派生逻辑与真 .env 解耦。"""

    def _l(name: str) -> str:
        return kv.get(name, "")

    return _l


# ─────────────────────────── 派生规则 ───────────────────────────
def test_nothing_set_keeps_public_endpoints():
    """没配就是公共端点：改默认值逻辑绝不能顺手改掉别人现网的行为。"""
    assert endpoints.task_base_url(look()) == _PUBLIC_TASK
    assert endpoints.compat_base_url(look()) == _PUBLIC_COMPAT
    assert endpoints.dashscope_root_url(look()) == endpoints.DEFAULT_DASHSCOPE_ROOT
    assert endpoints.deepseek_base_url(look()) == "https://api.deepseek.com"


def test_shared_root_drives_both_channels():
    """一行 `DASHSCOPE_BASE_URL` 换掉两条通道 —— 这就是"改一个变量换套餐"的根据。"""
    kv = look(DASHSCOPE_BASE_URL=_ROOT)
    assert endpoints.task_base_url(kv) == _TASK
    assert endpoints.compat_base_url(kv) == _COMPAT


def test_per_channel_override_beats_shared_root():
    """套餐只覆盖文本、图片视频仍走公共百炼：分通道那两条必须压得住共用根。"""
    kv = look(DASHSCOPE_BASE_URL=_ROOT, DASHSCOPE_TASK_BASE_URL=_PUBLIC_TASK)
    assert endpoints.compat_base_url(kv) == _COMPAT
    assert endpoints.task_base_url(kv) == _PUBLIC_TASK


@pytest.mark.parametrize(
    "name,expected",
    [
        ("FV3_S2V_BASE_URL", _TASK),  # 历史名
        ("DASHSCOPE_TASK_BASE_URL", _TASK),
    ],
)
def test_task_channel_legacy_and_new_names(name, expected):
    assert endpoints.task_base_url(look(**{name: _ROOT})) == expected


@pytest.mark.parametrize("name", ["DASHSCOPE_TEXT_BASE_URL", "DASHSCOPE_COMPAT_BASE_URL"])
def test_compat_channel_legacy_and_new_names(name):
    assert endpoints.compat_base_url(look(**{name: _ROOT})) == _COMPAT


def test_value_shape_is_forgiving():
    """填根、填完整端点、填**另一条通道**的完整端点、带尾斜杠 —— 四种写法都得对。

    写错格式如果只表现为"改了没生效"，用户没有任何线索（dotenv 不报错、请求照发）。
    """
    assert endpoints.task_base_url(look(DASHSCOPE_BASE_URL=f"{_ROOT}/")) == _TASK
    assert endpoints.task_base_url(look(DASHSCOPE_TASK_BASE_URL=_TASK)) == _TASK
    # 把兼容端点误填进任务变量：主机保留，路径换成本通道那段
    assert endpoints.task_base_url(look(DASHSCOPE_TASK_BASE_URL=_COMPAT)) == _TASK
    assert endpoints.compat_base_url(look(DASHSCOPE_COMPAT_BASE_URL=_TASK)) == _COMPAT


def test_deepseek_override():
    assert endpoints.deepseek_base_url(look(DEEPSEEK_BASE_URL="https://ds.example/")) == (
        "https://ds.example"
    )


# ─────────────────────────── 与 .env / 环境变量接通 ───────────────────────────
def test_load_config_reads_root_from_dotenv(tmp_path):
    envf = tmp_path / ".env"
    envf.write_text(f"DASHSCOPE_API_KEY=sk-x\nDASHSCOPE_BASE_URL={_ROOT}\n", encoding="utf-8")
    cfg = load_config(dotenv_path=envf)
    assert cfg.dashscope_base_url == _ROOT
    assert cfg.dashscope_task_base_url == _TASK
    assert cfg.dashscope_text_base_url == _COMPAT


def test_load_config_dotenv_override_and_precedence(tmp_path, monkeypatch):
    """进程环境变量 > `.env`：CI/容器里临时覆盖不该被文件里的值顶掉。"""
    envf = tmp_path / ".env"
    envf.write_text(
        f"DASHSCOPE_BASE_URL={_ROOT}\nDASHSCOPE_TASK_BASE_URL={_PUBLIC_TASK}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DASHSCOPE_TASK_BASE_URL", "https://proc.example/api/v1")
    cfg = load_config(dotenv_path=envf)
    assert cfg.dashscope_task_base_url == "https://proc.example/api/v1"
    # 分通道覆盖生效时，共用根继续管另一条
    assert cfg.dashscope_text_base_url == _COMPAT


def test_field_default_matches_endpoints_module():
    """字段默认值与 endpoints 常量同源（曾经两处各写一遍字符串，改一处忘另一处）。"""
    cfg = AppConfig()
    assert cfg.dashscope_task_base_url == endpoints.DEFAULT_TASK_BASE_URL
    assert cfg.dashscope_text_base_url == endpoints.DEFAULT_COMPAT_BASE_URL
    assert cfg.dashscope_base_url == endpoints.DEFAULT_DASHSCOPE_ROOT
    assert not hasattr(cfg, "dashscope_video_base_url"), (
        "旧字段名应已改名：它管的从来不止 video（t2i/上传也走这条）"
    )


# ─────────────────────────── 端点与 KEY 必须成对 ───────────────────────────
def test_task_key_falls_back_to_the_general_key(tmp_path):
    """没单独配任务 KEY = 两条通道同一把（改造前的行为，一个字节都不该变）。"""
    envf = tmp_path / ".env"
    envf.write_text("DASHSCOPE_API_KEY=sk-general\n", encoding="utf-8")
    cfg = load_config(dotenv_path=envf)
    assert cfg.dashscope_task_api_key == ""
    assert cfg.dashscope_task_key == "sk-general"


def test_task_key_pairs_with_the_task_endpoint(tmp_path):
    """套餐文本 KEY + 通用任务 KEY 并存时，各通道取各自那把。

    这是 token-plan 这类套餐的真实用法：套餐只覆盖文本，图片/视频仍按量走公共百炼；
    拿套餐 KEY 去打公共 `/api/v1` 就是 401 Incorrect API key（反过来也一样）。
    """
    envf = tmp_path / ".env"
    envf.write_text("DASHSCOPE_API_KEY=sk-plan\nDASHSCOPE_TASK_API_KEY=sk-payg\n", encoding="utf-8")
    cfg = load_config(dotenv_path=envf)
    assert cfg.dashscope_api_key == "sk-plan"
    assert cfg.dashscope_task_key == "sk-payg"


@pytest.mark.parametrize(
    "provider_name,cap,expected",
    [
        ("dashscope_qwen", Capability.TEXT, "sk-plan"),  # 兼容端点 → 文本那把
        ("dashscope_vlm", Capability.VLM, "sk-plan"),  # 评审也走兼容端点
        ("dashscope_t2i", Capability.T2I, "sk-payg"),  # 原生任务端点 → 任务那把
        ("dashscope_wan30_talk", Capability.TALK, "sk-payg"),
        ("dashscope_cosyvoice", Capability.TTS, "sk-payg"),  # SDK 打公共云，同属任务侧
    ],
)
def test_factory_splits_keys_by_channel(provider_name, cap, expected):
    cfg = AppConfig(
        dashscope_api_key="sk-plan",
        dashscope_task_api_key="sk-payg",
        dashscope_task_base_url=_TASK,
        dashscope_text_base_url=_COMPAT,
    )
    p = factory._build_real(provider_name, cap, cfg)
    assert p.api_key == expected, provider_name


def test_factory_uses_one_key_when_task_key_unset():
    cfg = AppConfig(dashscope_api_key="sk-only", dashscope_task_base_url=_TASK)
    for name, cap in (
        ("dashscope_qwen", Capability.TEXT),
        ("dashscope_t2i", Capability.T2I),
        ("dashscope_wan30_talk", Capability.TALK),
    ):
        assert factory._build_real(name, cap, cfg).api_key == "sk-only", name


# ─────────────────────────── factory：每一路都带上端点 ───────────────────────────
def _cfg() -> AppConfig:
    return AppConfig(
        dashscope_api_key="sk-x",
        dashscope_base_url=_ROOT,
        dashscope_task_base_url=_TASK,
        dashscope_text_base_url=_COMPAT,
    )


@pytest.mark.parametrize(
    "provider_name,cap",
    [
        ("dashscope_t2i", Capability.T2I),
        ("dashscope_wan27_image", Capability.T2I),
        ("dashscope_wan22_i2v", Capability.I2V),
        ("dashscope_wan27_i2v", Capability.I2V),
        ("dashscope_wan27_r2v", Capability.I2V),
        ("dashscope_wan30_talk", Capability.TALK),
    ],
)
def test_task_providers_get_configured_endpoint(provider_name, cap):
    p = factory._build_real(provider_name, cap, _cfg())
    assert p.api_base == _TASK, provider_name


@pytest.mark.parametrize(
    "provider_name,cap,expected",
    [
        ("dashscope_qwen", Capability.TEXT, _COMPAT),
        ("dashscope_vlm", Capability.VLM, _COMPAT),
    ],
)
def test_compat_providers_get_configured_endpoint(provider_name, cap, expected):
    p = factory._build_real(provider_name, cap, _cfg())
    base = getattr(p, "base_url", None) or getattr(p, "api_base", None)
    assert base.rstrip("/") == expected, provider_name


# ─────────────────────────── 真发请求：URL 用的是配置里的端点 ───────────────────────────
async def test_t2i_submits_and_polls_on_configured_endpoint(tmp_path):
    """回归：t2i 曾写死公共端点，换端点后"立绘打公共地址、视频打新地址"。"""
    png = tmp_path / "o.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    # 路由必须注册在 `with respx.mock:` **里面**：外面注册的是全局路由，
    # 一旦 with 块里的 mock 没生效，请求会真的发向网络（这个项目里"没断言到"
    # 不等于"没发出去"，计费端点尤其）。
    with respx.mock:
        route = respx.post(f"{_TASK}/services/aigc/text2image/image-synthesis").mock(
            return_value=Response(200, json={"output": {"task_id": "t-1"}})
        )
        respx.get(f"{_TASK}/tasks/t-1").mock(
            return_value=Response(
                200,
                json={
                    "output": {
                        "task_status": "SUCCEEDED",
                        "results": [{"url": "https://cdn/1.png"}],
                    }
                },
            )
        )
        respx.get("https://cdn/1.png").mock(return_value=Response(200, content=png.read_bytes()))
        public = respx.post(f"{_PUBLIC_TASK}/services/aigc/text2image/image-synthesis").mock(
            return_value=Response(200, json={"output": {"task_id": "nope"}})
        )
        p = factory._build_real("dashscope_t2i", Capability.T2I, _cfg())
        await p.generate("猫", dest=tmp_path / "out.png")
        assert route.called and not public.called


async def test_media_array_submit_follows_instance_endpoint(tmp_path):
    """`_submit_media` 不显式传 base 时必须落回 `self.api_base`（曾落回模块常量）。"""
    img = tmp_path / "f.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    with respx.mock:
        _mock_oss()
        route = respx.post(f"{_TASK}/services/aigc/video-generation/video-synthesis").mock(
            return_value=Response(200, json={"output": {"task_id": "t-2"}})
        )
        p = factory._build_real("dashscope_wan27_i2v", Capability.I2V, _cfg())
        tid = await p.submit(dest=tmp_path / "o.mp4", image=img, prompt="跑", duration=5)
        assert tid == "t-2" and route.called


async def test_upload_policy_uses_same_endpoint_as_submit(tmp_path):
    """临时文件上传与提交必须同端点：公共端点拿到的 oss:// URL，专属端点不认。"""
    f = tmp_path / "a.wav"
    f.write_bytes(b"RIFF" + b"0" * 32)
    with respx.mock:
        route = respx.get(f"{_TASK}/uploads").mock(
            return_value=Response(200, json={"data": _POLICY})
        )
        respx.post("https://oss-test.aliyuncs.com").mock(return_value=Response(200, text=""))
        url = await upload_local_file("sk-x", "wan3.0-video", f, base_url=_TASK)
        assert url.startswith("oss://") and route.called


def _mock_oss() -> None:
    """百炼临时 OSS 两步（getPolicy + 表单直传），两步都挂在 `_TASK` 那个端点下。"""
    respx.get(f"{_TASK}/uploads").mock(return_value=Response(200, json={"data": _POLICY}))
    respx.post("https://oss-test.aliyuncs.com").mock(return_value=Response(200, text=""))


_POLICY = {
    "upload_host": "https://oss-test.aliyuncs.com",
    "upload_dir": "tmp/x",
    "oss_access_key_id": "ak",
    "signature": "sig",
    "policy": "pol",
    "x_oss_object_acl": "private",
    "x_oss_forbid_overwrite": "true",
}


async def test_probe_account_hits_configured_compat_endpoint():
    """探活打的就是配置里那条端点 —— 否则"✔ KEY 有效"探的是另一个账户。"""
    with respx.mock:
        route = respx.post(f"{_COMPAT}/chat/completions").mock(return_value=Response(200, json={}))
        public = respx.post(f"{_PUBLIC_COMPAT}/chat/completions").mock(
            return_value=Response(200, json={})
        )
        from fastvideo4.providers.dashscope import probe_account

        status, _ = await probe_account("sk-x", "qwen3.7-flash", base_url=_COMPAT)
        assert status == "ok" and route.called and not public.called


def test_poll_uses_submit_endpoint_for_all_task_providers():
    """轮询打提交时那个端点（写死公共端点 → "任务不存在"，看起来像模型不稳）。"""
    import inspect

    from fastvideo4.providers import dashscope as ds

    src = inspect.getsource(ds.DashScopeBase._query_task)
    assert "self.api_base" in src and "API_BASE" not in src


def test_provider_module_has_no_hardcoded_url_left():
    """f"{API_BASE}…" 这类硬编码 URL 拼写在 provider 里应已清零（只剩构造函数的兜底）。"""
    import pathlib
    import re

    p = pathlib.Path("fastvideo4/providers/dashscope.py")
    hits = [
        ln
        for ln in p.read_text(encoding="utf-8").splitlines()
        if re.search(r'f"\{API_BASE\}|f"\{COMPAT_BASE\}|f"\{base or API_BASE\}', ln)
    ]
    assert not hits, hits


@pytest.mark.parametrize(
    "code,body,want",
    [
        # 2026-11-04 实测：套餐/业务空间主机不带 /api/v1/uploads（公共端点同路径是 401）
        (404, "", "not_supported"),
        (401, '{"code":"InvalidApiKey"}', "invalid_key"),
        (200, '{"data":{"upload_host":"https://oss-test.aliyuncs.com"}}', "ok"),
        (503, "busy", "transient"),
    ],
)
async def test_upload_endpoint_probe(code, body, want):
    """doctor --probe 必须能分辨"端点不带上传能力"与"KEY 不对"。

    参考图/首尾帧/口型音频都要先换 oss:// URL，`/uploads` 不在就等于视频链整条不通；
    不前置探出来，它会以"getPolicy 失败 HTTP 404"出现在已经花了钱的 m2/m6 里。
    """
    from fastvideo4.providers.dashscope import probe_upload_endpoint

    with respx.mock:
        respx.get(f"{_TASK}/uploads").mock(return_value=Response(code, text=body))
        status, detail = await probe_upload_endpoint("sk-x", "wan3.0-video", base_url=_TASK)
        assert status == want, detail
        if want == "not_supported":
            assert "DASHSCOPE_TASK_BASE_URL" in detail, detail


def test_dotenv_default_lookup_sees_project_env_file():
    """没有 cfg 的角落（独立脚本）也走同一份 `.env`：默认查找读项目根的 .env。"""
    vals = endpoints._dotenv_vals(endpoints.PROJECT_ROOT / ".env")
    assert "DASHSCOPE_API_KEY" in vals, ".env 里应有该键（不打印值）"
    root = endpoints.dashscope_root_url()
    assert root.startswith("https://") and "api/v1" not in root
    assert json.dumps(endpoints.describe()).count("sk-") == 0, "describe() 不得带出 KEY"
