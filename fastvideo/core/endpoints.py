"""供应商端点（base_url）的**唯一**来源：内置默认 + `.env` 覆盖。

**为什么单独一个模块**：百炼的默认端点此前写在四处 —— `core/config.py` 的字段默认值、
`load_config` 里 `env(...)` 的兜底字符串、`providers/dashscope.py` 的 `API_BASE`/`COMPAT_BASE`
常量、`utils/dashscope_upload.py` 又抄了一份 `API_BASE`。四处各漂一次的后果不是报错，而是
**"`.env` 里换了端点、一部分请求仍打公共端点"**：业务空间隔离时提交走专属端点、轮询走公共
端点，只会得到"任务不存在"，看起来像模型不稳定（s2v 踩过，教训写在 providers 的注释里）。
本模块把"默认值 + 端点派生规则"收成一份，其余地方只引用、不再自己写字面量。

**`.env` 里的三个旋钮**（优先级：分通道 > 共用根 > 内置默认）：

    DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com       # 共用根，两条通道都从它派生
    DASHSCOPE_TASK_BASE_URL=                                 # 只换原生异步任务那条
    DASHSCOPE_COMPAT_BASE_URL=                               # 只换 OpenAI 兼容那条

为什么要留**分通道**覆盖：业务空间专属端点连主机名都不一样
（`https://<WorkspaceId>.cn-beijing.maas.aliyuncs.com/...`），而"剧本模型在一个空间、
视频模型在另一个空间"是真实存在的账号形态，一个根地址盖不住。

填值可以是根（`https://x.com`，自动补上本通道那段路径），也可以是完整端点
（`https://x.com/api/v1`，原样用）—— 两种写法都认，是为了不让一个格式问题变成
"改了没生效"的黑盒排查。

历史变量名继续生效（旧 `.env` 不该因为改名而静默失效）：
`FV3_S2V_BASE_URL` = task 那条，`DASHSCOPE_TEXT_BASE_URL` = compat 那条。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path

from dotenv import dotenv_values

#: 与 `core/config.py` 的 PROJECT_ROOT 同一算法。这里**不 import config**：config 要引用
#: 本模块的默认值，反过来 import 就是循环导入；而且"端点是什么"本来就不该依赖"整个配置"。
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# ── 内置默认（= 百炼公共云、华北2/北京入口）──
DEFAULT_DASHSCOPE_ROOT = "https://dashscope.aliyuncs.com"
#: 原生异步任务 API 的那段路径：t2i / i2v / s2v / videoretalk / r2v / 临时文件上传 / 探活
TASK_PATH = "/api/v1"
#: OpenAI 兼容 API 的那段路径：text（qwen 系）/ vlm 评审
COMPAT_PATH = "/compatible-mode/v1"
DEFAULT_TASK_BASE_URL = DEFAULT_DASHSCOPE_ROOT + TASK_PATH
DEFAULT_COMPAT_BASE_URL = DEFAULT_DASHSCOPE_ROOT + COMPAT_PATH
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"

# ── `.env` 变量名 ──
ENV_ROOT = "DASHSCOPE_BASE_URL"
ENV_TASK = ("DASHSCOPE_TASK_BASE_URL", "FV3_S2V_BASE_URL")  # 后者是历史名
ENV_COMPAT = ("DASHSCOPE_COMPAT_BASE_URL", "DASHSCOPE_TEXT_BASE_URL")  # 同上
ENV_DEEPSEEK = ("DEEPSEEK_BASE_URL",)

_KNOWN_PATHS = (TASK_PATH, COMPAT_PATH)

#: 取一个变量名的值；返回空串表示"没设"。`load_config` 传它自己的 `env()` 闭包
#: （显式参数 > 进程环境变量 > 指定的 .env），不传就用下面的默认查找。
Lookup = Callable[[str], str]


def _dotenv_vals(path: Path | None = None) -> dict[str, str]:
    """读 `.env`（只读不注入进程环境），按 mtime 缓存。

    为什么要带 mtime 而不是 `lru_cache`：面板保存 KEY / 选定模型都会**原地改写** `.env`
    （`core/envfile.py`），缓存到进程结束就会读到旧端点；而每次请求都重读一遍这个文件
    又没有必要 —— 它通常还躺着密钥，读得越频繁、被误打日志的机会越多。
    """
    p = path or PROJECT_ROOT / ".env"
    try:
        stamp = p.stat().st_mtime_ns
    except OSError:
        return {}
    key = (str(p), stamp)
    hit = _DOTENV_CACHE.get(key)
    if hit is None:
        _DOTENV_CACHE.clear()
        hit = {k: (v or "").strip() for k, v in dotenv_values(p).items()}
        _DOTENV_CACHE[key] = hit
    return hit


_DOTENV_CACHE: dict[tuple[str, int], dict[str, str]] = {}


def default_lookup(name: str) -> str:
    """进程环境变量 > 项目根 `.env` > 空串。

    与 `load_config` 的差别只在"没有显式参数、也没有指定 .env 路径"时用：给那些
    拿不到 `AppConfig` 的角落（独立脚本）兜底，让"端点由 `.env` 说了算"这句话
    在没有 cfg 的地方同样成立。
    """
    v = (os.getenv(name) or "").strip()
    return v or _dotenv_vals().get(name, "")


def _first(look: Lookup, names: Sequence[str]) -> str:
    for n in names:
        v = (look(n) or "").strip()
        if v:
            return v
    return ""


def _as_base(value: str, path: str) -> str:
    """把配置值归一成"`<某根>` + 本通道那段路径"。

    三种写法都认，是为了不让格式问题变成静默失效：
    - 完整端点（已带本通道路径）→ 原样；
    - 只给根地址 → 补上本通道路径；
    - 填成了**另一条通道**的完整端点（把 compat 地址写进 task 变量里很常见）→
      换成本通道的路径，主机部分保留。
    """
    v = (value or "").strip().rstrip("/")
    if not v:
        return ""
    if v.endswith(path):
        return v
    for p in _KNOWN_PATHS:
        if v.endswith(p):
            return v[: -len(p)] + path
    return v + path


def _root(look: Lookup) -> str:
    """共用根：`DASHSCOPE_BASE_URL` 填根或填完整端点都行（完整端点会削回根）。"""
    v = _first(look, (ENV_ROOT,))
    if not v:
        return DEFAULT_DASHSCOPE_ROOT
    root = v.strip().rstrip("/")
    for p in _KNOWN_PATHS:
        if root.endswith(p):
            root = root[: -len(p)]
            break
    return root or DEFAULT_DASHSCOPE_ROOT


def dashscope_root_url(lookup: Lookup | None = None) -> str:
    look = lookup or default_lookup
    return _root(look)


def task_base_url(lookup: Lookup | None = None) -> str:
    """原生异步任务端点（t2i/i2v/s2v/videoretalk/r2v/上传/探活）。"""
    look = lookup or default_lookup
    ov = _first(look, ENV_TASK)
    return _as_base(ov, TASK_PATH) if ov else _as_base(_root(look), TASK_PATH)


def compat_base_url(lookup: Lookup | None = None) -> str:
    """OpenAI 兼容端点（text/vlm）。"""
    look = lookup or default_lookup
    ov = _first(look, ENV_COMPAT)
    return _as_base(ov, COMPAT_PATH) if ov else _as_base(_root(look), COMPAT_PATH)


def deepseek_base_url(lookup: Lookup | None = None) -> str:
    look = lookup or default_lookup
    ov = _first(look, ENV_DEEPSEEK)
    return (ov or DEFAULT_DEEPSEEK_BASE_URL).strip().rstrip("/")


def describe() -> dict[str, str]:
    """当前生效的三个端点（给 `doctor` / 面板显示"我现在打的是哪儿"）。

    只出端点，不出 KEY —— 这个字典会被打印，`.env` 里躺着密钥。
    """
    return {
        "dashscope_root": dashscope_root_url(),
        "dashscope_task": task_base_url(),
        "dashscope_compat": compat_base_url(),
        "deepseek": deepseek_base_url(),
    }
