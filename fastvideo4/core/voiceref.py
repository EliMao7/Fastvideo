"""音色参考取样：把用户为每个角色录的语音弄成合规的音色样本，喂给 wan3.0。

**唯一来源是用户录音**（`audio/voice_{cid}.wav`，WebUI 角色页「按住说话」）——
人明确指定过这副嗓子，它就是该角色在成片里的声音。没录音的角色**一个样本都不发**，
提示词与请求里都不出现他的 `音频N`，音色由 wan3.0 自己决定（官方指南：写不到的板块
自由发挥）。

> 这里曾经有第二个来源（没录音就从 m5 的 TTS 母带切一段"机造嗓"兜底，保证跨场景一致），
> 已于 2026-11-22 整条删除：那是给用户没要过的角色发明一把嗓子，还会把"有参考 vs
> 无参考"的对照污染成"两边都有参考"，而它换来的 grip 很弱（同一份样本两次生成给出
> 216Hz 与 144Hz）。历史行为在 git tag `pre-voice-clone`。

为什么需要它：场景级生成把整段画面交给模型自己发声（C 链语义），于是**跨场景的音色
一致性**成了新问题 —— 每次调用都是独立采样，同一个角色在场景 1 和场景 3 可能换嗓子。
官方给的抓手是 `reference_audio`（"提示词 + 音乐/台词/音色参考音频 → 音轨对齐参考音频"）。

硬预算（官方 API 限制，不是实现偏好）：`reference_audio` **≤5 段且总时长 ≤15 秒**，
超了服务端直接 400。所以每人 `min(USER_SAMPLE_CAP_SEC, (15-0.5)/人数)`：2 人各 7 秒、
5 人 2.9 秒（**先分长度，后丢名额** —— 固定长度、装不下就丢人，会让后面的说话人完全没有
参考，表现为"这两个角色跨场景换了嗓子"，比样本短一点难查得多）。超过 5 人时多出来的人
不发，进 `skipped` → 降级台账与卡片，不静默。

取材规则（确定性、可复现）：
- 录音短于 `MIN_USER_VOICE_SEC` 的不发（多半是老版本落下的），并说清为什么没生效；
- 清洗成 16k 单声道 + `highpass=f=70` + 峰值受限响度归一（见 `clean_voice` 的三条实测理由）；
- 取**语音最密的窗口**（`pick_voiced_window`），不从头截 —— 真人按住说话开头是点麦的
  咔哒与吸气。

产物落在 `audio/_voiceref_{character_id}.wav`（下划线前缀 = 中间产物，与
`_cand_char_*` 同一套约定），并登记血缘：来源变了样本就该重切，且**作废**已生成片段；
只是窗口/预算规则变了（`VOICE_PREP_VERSION`）则重切样本而不作废片段。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastvideo4.core.scenegroup import MAX_REF_AUDIO_TOTAL_SEC, MAX_REF_AUDIOS
from fastvideo4.utils.audio import wav_duration

#: 样本最短可用长度：再短就抓不住音色，不如不发（发了等于给模型一段噪声参考）
MIN_VOICE_REF_SEC = 1.5
#: 用户录音的门槛比 TTS 派生的低：真人对着麦克风说一句"我今天不去上班"就够模型抓音色，
#: 而按 1.5s 卡会把大量有效录音判成"没录"——那等于用户录了却没生效，比样本短一点更难查。
MIN_USER_VOICE_SEC = 0.8
#: 单条录音落盘上限。官方给**全部**说话人的总预算才 15 秒，一个人占 60 秒既挤掉别人，
#: 也让一次上传白跑（下游迟早还要按 per_sec 重切），所以在门口就截掉。
USER_VOICE_MAX_SEC = 15.0
#: 每人样本的**上限**（不是固定值）：官方是"≤5 段且总 ≤15 秒"，两个人分 14.5 秒时
#: 每人给到 7 秒比死守 4 秒强得多 —— 实测 run_20261117_174928：嫦娥录了 8.94 秒、
#: 头 4 秒里只有 67 个有声帧（整段 212 个），等于把一大半有效语音切掉了，
#: 模型拿到的样本本身就弱，成片音色自然漂。
USER_SAMPLE_CAP_SEC = 7.0
#: 判静音的电平（dBFS）：按住说话必然带开头一个click、句间有气口，按能量分帧剔掉
SILENCE_DBFS = -45.0
#: 音色样本的目标峰值：录音爆表（峰值顶到 0 dBFS）时谐波会污染音色特征，
#: 所以落盘前用 loudnorm 的峰值上限压一次；-2.5 dBFS 留一点余量给后续编码
TARGET_PEAK_DB = -2.5
#: 音色样本的制备规则版本。**改任何切/修规则都要 +1**：复用判据靠它，
#: 否则改了取材逻辑后，盘上那批旧样本仍被"上游没变 + 长度够用"判成可复用，
#: 新规则等于没上（v1=从头截 4s；v2=按预算给长度 + 取语音最密的窗口 + 去削波）
VOICE_PREP_VERSION = 2
#: 制备元信息（哪个版本、按几秒切的）：与样本同目录，下划线前缀 = 中间产物
META_NAME = "audio/_voiceref_meta.json"
#: 用户录音的落盘名（不带下划线：它是用户资产，不是中间产物）
USER_VOICE_PREFIX = "voice_"


def _safe_dur(path: Path) -> float:
    """读不出时长就当 0（宁可复用，也不要因为一次探测失败就重切一段样本）。"""
    try:
        return float(wav_duration(path))
    except Exception:  # noqa: BLE001
        return 0.0


def ref_kind(storage: Any, cid: str) -> str:
    """这个角色的 `音频N` 到底发的是**什么**：`line`(整段台词) / `record`(用户录音) /
    `sample`(配音母带派生)。没切过给空串。

    公开入口（m4 与看板都读它）：提示词的"音轨对齐"与"音色参考"是两条不同指令，
    发错方向就是对着一个不含台词的样本要求模型对齐音轨 —— 而这个判断必须与
    `build_voice_refs` 当时**实际做了什么**同源，不能在外面再猜一遍。
    """
    return str(_read_meta(storage).get(cid, {}).get("kind") or "")


def sample_sec(path: Any) -> float:
    """给界面用的公开探针：某个音色样本实际多少秒（读不出/没有 → 0）。"""
    if not path:
        return 0.0
    return _safe_dur(Path(str(path)))


def _f(val: Any, default: float = 0.0) -> float:
    """体检字段取值：**0.0 是有效值不是"没有"**。

    音频体检里 0 是有物理含义的（峰值 0 dBFS = 顶满刻度、有效语音占比 0 = 全静音），
    所以到处都在用的 `float(d.get(k) or 兜底)` 这一句在 0 上必然取到兜底值。
    统一走这里，别再各写一份。
    """
    try:
        return default if val is None else float(val)
    except (TypeError, ValueError):
        return default


def source_fp(path: Path) -> str:
    """来源文件的指纹：大小 + mtime 秒。

    为什么需要它（实测缺口，2026-11-22）：血缘的上游记的是**路径**，重录写的是同一个路径，
    于是 `upstream_of(sample) == [voice_{cid}.wav]` 照样成立 → 判成"来源没变"→
    **已付费的场景片段不会被作废**，用户换了嗓子而片子还是旧嗓子念的。
    面板那条路（PUT 语音时显式 mark_stale）能兜住，但手工替换文件、或旧进程写入就漏。
    在取材这一层再比一次指纹，等于把这条保证收回到"发出去之前"，与谁写的文件无关。
    """
    try:
        st = os.stat(path)
        return f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return ""


def read_pcm16(path: Path) -> tuple[list[int], int] | None:
    """读 16-bit 单声道 wav 的采样（stdlib only：本项目的最小额外依赖原则）。

    非 16bit / 多声道 / 读不出来一律返回 None（调用方退回"从头截"，不抛错）：
    音色参考是增强项，任何探测失败都只能让样本朴素一点，不能让场景生成失败。
    """
    import array
    import wave

    try:
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2:
                return None
            sr = w.getframerate() or 16000
            buf = array.array("h")
            buf.frombytes(w.readframes(w.getnframes()))
            if w.getnchannels() > 1:  # 多声道取均值（正常路径不会走到：我们都转单声道）
                ch = w.getnchannels()
                buf = array.array(
                    "h", [sum(buf[i : i + ch]) // ch for i in range(0, len(buf) - ch + 1, ch)]
                )
            return list(buf), int(sr)
    except Exception:  # noqa: BLE001
        return None


def voice_stats(path: Path) -> dict[str, Any]:
    """一段录音的体检结果：`{sec, peak_db, voiced_ratio}`（读不出来给空 dict）。

    为什么要体检：**用户录的"听得出是人声"与模型能用的"有效语音占比"是两件事**。
    实测 run_20261117_174928 的两段录音峰值都顶到 0 dBFS（削波），而有效语音帧只占
    一半上下 —— 这两个事实都能量化成界面提示，而不是等成片出来才发现"不像我录的那段"。
    """
    pcm = read_pcm16(Path(path))
    if not pcm:
        return {}
    x, sr = pcm
    if not x:
        return {}
    peak = max(max(x), -min(x)) or 1
    floor = 10 ** (SILENCE_DBFS / 20) * 32768.0
    win = max(1, int(0.02 * sr))
    frames = [i for i in range(0, len(x) - win + 1, win)]
    voiced = 0
    for i in frames:
        s = 0
        for v in x[i : i + win]:
            s += v * v
        if (s / win) ** 0.5 >= floor:
            voiced += 1
    import math

    return {
        "sec": round(len(x) / sr, 3),
        "peak_db": round(20 * math.log10(peak / 32768.0), 1),
        "voiced_ratio": round(voiced / len(frames), 3) if frames else 0.0,
    }


def pick_voiced_window(path: Path, want_sec: float) -> float:
    """从一段音频里挑**语音最密**的 want_sec 秒，返回起点秒数（默认 0 = 从头截）。

    为什么不再一律从头截：旧规则的理由是"句首通常没有气口，音色最干净"，对 TTS 母带
    成立；对**真人按住说话**不成立 —— 开头是"点麦克风的咔哒 + 吸气 + 犹豫"，
    真正稳定的嗓子在中间。实测一条 8.94 秒的录音，头 4 秒只有 67 个有声帧、
    而后半段密得多：从头截等于把有效语音切掉一大半，模型自然锁不准音色。
    读不出 PCM 就退回 0.0（从头截），与旧行为一致。
    """
    pcm = read_pcm16(Path(path))
    if not pcm:
        return 0.0
    x, sr = pcm
    total = len(x) / sr
    if total <= want_sec + 0.05:
        return 0.0
    floor = 10 ** (SILENCE_DBFS / 20) * 32768.0
    win = max(1, int(0.02 * sr))  # 20ms 一帧
    energies: list[float] = []
    for i in range(0, len(x) - win + 1, win):
        s = 0
        for v in x[i : i + win]:
            s += v * v
        energies.append((s / win) ** 0.5)
    flags = [1 if e >= floor else 0 for e in energies]
    span = max(1, int(want_sec / 0.02))
    best_start, best_score = 0, -1
    cur = sum(flags[:span])
    for start in range(0, max(1, len(flags) - span + 1)):
        if start:
            cur += flags[start + span - 1] - flags[start - 1]
        if cur > best_score:  # 严格大于 → 平局取更早的那段
            best_score, best_start = cur, start
    return round(best_start * 0.02, 3)


def trim_wav(src: Path, dest: Path, max_sec: float, start_sec: float = 0.0) -> Path | None:
    """把 wav 截到 ≤max_sec（默认从头截，可指定起点），输出 16k 单声道 —— 参考音频只要音色。

    失败返回 None 而不是抛错：音色参考是**增强项**，切不出来就退回"不给音色参考"，
    绝不能因为一段样本让整个场景生成失败（那会把已经花掉的钱全废掉）。
    `-ss` 放在 `-i` **之后**（输出侧定位）：文件都 ≤15 秒，代价可以忽略，
    换来的是按采样精确落点，不受容器关键帧影响。
    """
    from fastvideo4.utils.ffmpeg import run_ffmpeg

    try:
        src = Path(src)
        if not src.is_file():
            return None
        dur = wav_duration(src)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        args = ["-i", str(src), "-vn", "-ac", "1", "-ar", "16000"]
        if start_sec > 0.01:
            args += ["-ss", f"{min(start_sec, max(0.0, dur - 0.1)):.3f}"]
            dur = max(0.0, dur - start_sec)
        if dur > max_sec:
            args += ["-t", f"{max_sec:.3f}"]
        run_ffmpeg(args + [str(dest)])
        return dest if dest.is_file() and dest.stat().st_size > 1024 else None
    except Exception:  # noqa: BLE001  # 见 docstring：增强项失败不阻断交付
        return None


def clean_voice(src: Path, dest: Path, *, max_sec: float = USER_VOICE_MAX_SEC) -> dict[str, Any]:
    """把录音统一成"模型好用"的形状：16k 单声道 + 高通去隆隆 + 峰值受限的响度归一。

    三件事各挡一类实测故障：
    - **16k 单声道**：预算与取材判据全靠 `wav_duration` 数 RIFF 帧（压缩容器读不出秒数），
      而 edge-tts 那条"实为 MP3 却命名 .wav"的事故就是同一形状；
    - **highpass=f=70**：按住说话时手与桌面的低频隆隆（人耳不敏感，模型当内容）；
    - **loudnorm 带 TP 上限**：实测 run_20261117_174928 两段录音峰值都顶到 0 dBFS（削波），
      削波产生的谐波会盖住真正的音色特征 —— 这里压到 -2.5 dBFS，顺带把不同人
      对着麦克风的远近差归一掉（远录的 -30dB 与凑着录的 -6dB 不该同等对待）。
    返回 `{"sec", "peak_db", "voiced_ratio", "clipped_src"}`（体检值来自**清洗前**的原始录音，
    界面要据此提醒用户"这段录爆表了/离麦太远"，那是重录的理由而不是后台能修的事）。
    """
    from fastvideo4.utils.ffmpeg import run_ffmpeg

    src = Path(src)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    before = voice_stats(src)  # 浏览器给的是 webm/ogg 时读不出 PCM → 空 dict，靠下面 probe 兜
    # 时长探测：wav 走标准库，其它容器由 `wav_duration` 内部回落 ffprobe。
    # 这里绝不能只用 `before["sec"]`：那样一段 30 秒的 webm 会躲过截断。
    src_sec = _safe_dur(src) or _f(before.get("sec"))
    af = f"highpass=f=70,loudnorm=I=-16:TP={TARGET_PEAK_DB}:LRA=11"
    args = ["-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-af", af]
    if src_sec > max_sec:
        args += ["-t", f"{max_sec:.3f}"]
    run_ffmpeg(args + [str(dest)])
    after = voice_stats(dest) or before
    return {
        "sec": _f(after.get("sec")),
        "peak_db": after.get("peak_db"),
        "voiced_ratio": after.get("voiced_ratio"),
        # **`peak_db == 0.0` 就是"顶满刻度"**（真人录爆表最常见的那个值），所以判空只能问
        # "是不是 None"，不能写 `or -99` —— 那样 0.0 被当假值，最需要提醒"这段录爆了"的
        # 那种录音反而报没削波（这个 bug 在加本行注释的同一轮里被自家测试抓到过）。
        "clipped_src": _f(before.get("peak_db"), -99.0) > -0.5,
    }


def user_voice_rel(cid: str) -> str:
    """用户为该角色录的音色样本在 run 目录里的相对路径（血缘要用仓库相对路径）。"""
    return f"audio/{USER_VOICE_PREFIX}{cid}.wav"


def user_voice_path(storage: Any, cid: str) -> Path | None:
    """该角色有没有用户录的语音：盘上有且不像空文件才算。

    只看盘上、不看任何登记表（与 `core/assets.py` 的"盘上存在就是资产"同一判据）：
    录音是 WebUI 直接落的文件，没有 m2 那种登记表可查，登记表缺失也不该让录好的音失效。
    """
    p = storage.root / user_voice_rel(cid)
    if p.is_file() and p.stat().st_size > 1024:
        return p
    return None


def user_voices(storage: Any) -> dict[str, Path]:
    """全部录过音的角色：`character_id → 路径`（按目录实况，不读登记表）。"""
    out: dict[str, Path] = {}
    d = storage.root / "audio"
    if not d.is_dir():
        return out
    for p in sorted(d.glob(f"{USER_VOICE_PREFIX}*.wav")):
        cid = p.stem[len(USER_VOICE_PREFIX) :]
        if cid and p.stat().st_size > 1024:
            out[cid] = p
    return out


def save_user_voice(
    storage: Any, cid: str, src: Path, *, max_sec: float = USER_VOICE_MAX_SEC
) -> dict[str, Any]:
    """把一段录音（webm/ogg/mp4/mp3/wav…任意容器）**自动加工成 wan3.0 好消化的形状**。

    落盘链路全在后台自动完成，前端只管录：
    `clean_voice()` → 16k 单声道 + 高通去隆隆 + 峰值受限响度归一 + 截 ≤max_sec，
    再体检（秒数/峰值/有效语音占比）写进台账给界面用。规格与"为什么这么转"见 `clean_voice`。

    返回 `{"sec", "trimmed", "bytes", "peak_db", "voiced_ratio", "clipped"}`；
    录得太短或转不出来抛 `ValueError`（调用方转 4xx，并把原因原话说给用户 ——
    "没听清"和"麦克风没权限"是两种完全不同的下一步）。
    """
    from fastvideo4.core.storage import safe_promote

    src = Path(src)
    if not src.is_file():
        raise ValueError("没收到录音（空请求）")
    tmp = storage.path("audio", f"_voice_tmp_{cid}.wav")
    dest = storage.path("audio", f"{USER_VOICE_PREFIX}{cid}.wav")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    try:
        try:
            info = clean_voice(src, tmp, max_sec=max_sec)
        except RuntimeError as e:
            # find_ffmpeg 缺失与"这个容器 ffmpeg 不认"都走这里（run_ffmpeg 抛 RuntimeError）：
            # 两种都要说清是**转码**这一步失败，否则用户只会看到一个莫名的 500。
            raise ValueError(f"录音转码失败（容器不受支持或缺少 ffmpeg）：{str(e)[:120]}") from e
        dur = float(info.get("sec") or 0.0)
        if dur <= 0:
            # 读不出时长：可能是容器不认、也可能是录进去的全是静音。宁可拒收，
            # 也不要落一个"看起来有语音"却发不出去的文件（表现会是"录了但没生效"）。
            raise ValueError("听不到这段录音的内容，请再按住说一次（1 秒以上）")
        if dur < MIN_USER_VOICE_SEC:
            raise ValueError(
                f"这段录音只有 {dur:.1f}s（<{MIN_USER_VOICE_SEC}s 抓不住音色），"
                "请按住按钮多说几个字"
            )
        if not safe_promote(tmp, dest):
            raise ValueError("目标语音文件正被占用（可能还在播放），请关掉预览后重试")
        return {
            "sec": round(dur, 3),
            "trimmed": dur >= max_sec - 0.05,
            "bytes": dest.stat().st_size if dest.is_file() else 0,
            "peak_db": info.get("peak_db"),
            "voiced_ratio": info.get("voiced_ratio"),
            "clipped": bool(info.get("clipped_src")),
        }
    except FileNotFoundError as e:  # ffmpeg 缺失：run_ffmpeg 抛的是它自己的异常，原样带出去
        raise ValueError(f"本机没有可用的 ffmpeg，无法转码录音：{e}") from e
    finally:
        try:
            if tmp.is_file():
                tmp.unlink()
        except OSError:
            pass


def _read_meta(storage: Any) -> dict[str, Any]:
    try:
        return dict(storage.load_json(META_NAME) or {})
    except Exception:  # noqa: BLE001  # 没有/坏了都当"没记过"，最坏结果是重切一次
        return {}


def _write_meta(storage: Any, meta: dict[str, Any]) -> None:
    try:
        storage.save_json(META_NAME, meta)
    except Exception:  # noqa: BLE001  # 制备台账坏了不能拖垮生成
        pass


def cut_sample(
    storage: Any,
    cid: str,
    src: Path,
    src_rels: list[str],
    per_sec: float,
    meta: dict[str, Any],
    *,
    kind: str = "sample",
) -> tuple[str | None, bool, str | None]:
    """把一个来源（用户录音或 TTS 母带）**自动**切成合规的音色样本。返回 `(路径, 复用, 说明)`。

    自动做三件以前没做的事（都对着 run_20261117_174928 那次"录了音却不像"）：

    1. **长度按官方预算给**（`per_sec` 已由调用方按人数分好 14.5/n，最多 `USER_SAMPLE_CAP_SEC`），
       两个人时给到 7 秒而不是死守 4 秒；
    2. **取语音最密的窗口**（`pick_voiced_window`），不再一律从头截 —— 真人按住说话
       开头是点麦的咔哒与吸气；
    3. **复用判据带上制备版本**（`VOICE_PREP_VERSION`）：改了上面任何一条规则，
       盘上那批旧样本必须重切一次才享受得到新规则。旧判据只看"上游没变 + 不太长"，
       会把 4 秒的旧样本当成"长度够用"直接复用 —— 那新规则等于没上。

    血缘口径不变（重要，别顺手改）：来源没换而只是窗口/预算变了 → `record_lineage`
    + `clear_stale`，**不作废**已付费片段；来源真变了 → `record_regeneration` 作废下游。
    """
    rel = f"audio/_voiceref_{cid}.wav"
    dest = storage.path("audio", f"_voiceref_{cid}.wav")
    src = Path(src)
    src_dur = _safe_dur(src)
    want = min(per_sec, src_dur) if src_dur > 0 else per_sec
    exists_reusable = dest.exists() and not storage.is_stale(rel)
    # 上游相同**还不够**：来源被原地替换（重录、手工换文件）时路径不变、内容已变，
    # 只比路径就会让旧片段继续顶着旧嗓子算"已完成"。见 `source_fp`。
    same_source = (
        exists_reusable
        and list(storage.upstream_of(rel)) == list(src_rels)
        and str(meta.get(cid, {}).get("fp") or "") == source_fp(src)
    )
    # 来源种类也要显式比一次：不同种类共用一个落盘名，复用错了就是无声的语义错误
    prepared = (
        same_source
        and int(meta.get(cid, {}).get("prep") or 0) == VOICE_PREP_VERSION
        and str(meta.get(cid, {}).get("kind") or "") == kind
    )
    have = _safe_dur(dest)
    fits = have <= per_sec + 0.2 and have >= want - 0.15
    if prepared and fits:
        return str(dest), True, None
    start = pick_voiced_window(src, per_sec)
    got = trim_wav(src, dest, per_sec, start_sec=start)
    if got is None:
        return None, False, f"{cid}: 切样失败（{src.name}）"
    meta[cid] = {
        "prep": VOICE_PREP_VERSION,
        "per_sec": round(per_sec, 3),
        "start_sec": start,
        "sec": round(have if fits else want, 3),
        "kind": kind,
        "fp": source_fp(src),
    }
    _write_meta(storage, meta)
    try:
        if same_source:
            # 来源没变，只是**预算窗口/取材规则**变了：不作废下游（重出一段要 ¥6–17，
            # 而画面与说话内容不会因此不同）—— 见本函数 docstring 与旧事故注释
            storage.record_lineage(rel, list(src_rels))
            storage.clear_stale(rel)
        else:
            storage.record_regeneration(rel, list(src_rels), reason="音色参考来源变更，重切样本")
    except Exception:  # noqa: BLE001  # 血缘登记失败不该影响生成
        pass
    return str(got), False, None


def build_voice_refs(
    storage: Any,
    wanted: tuple[str, ...] | list[str],
    *,
    per_sec: float = USER_SAMPLE_CAP_SEC,
    max_segments: int = MAX_REF_AUDIOS,
    max_total_sec: float = MAX_REF_AUDIO_TOTAL_SEC,
) -> tuple[dict[str, str], list[str]]:
    """按官方预算给每个**录过音**的角色切一段音色参考。返回 `(character_id → wav 路径, 跳过说明)`。

    产品规则（用户裁定，2026-11-22）：**只有用户输入过角色音频，才发 `reference_audio`**。
    没录音的角色一个都不发 —— 音色交给 wan3.0 自己决定。
    曾经的"没录音就从 m5 配音母带切一段机造嗓当参考"已经整条删除：
    那等于给角色发明一把用户没要过的嗓子，还会把"有参考 vs 无参考"的对照污染成
    "两边都有参考"（实测 run_20261117_174928），而它换来的跨场景一致性 grip 很弱
    （同一份样本两次生成给出 216Hz 与 144Hz）。历史行为在 git tag `pre-voice-clone` 里。

    官方硬上限（不是实现偏好）：`reference_audio` **≤5 段且总时长 ≤15 秒**，超了服务端直接 400。
    两件事，顺序是有意的：

    1. **先按人数分预算**：`per = min(每人上限, 预算/人数)` —— 2 人各 ~7s，
       4 人 3.6s，5 人 2.9s。反过来"固定长度、装不下就丢人"会让后面的说话人
       **完全没有音色参考**，表现是"这两个角色跨场景换了嗓子"，比样本短一点难查得多。
    2. **段数硬截到 max_segments**：录音超过 5 人时，多出来的人不发（进 `skipped`
       → `RefPlan.dropped_audios` → 降级台账与卡片），因为官方就是只收 5 段。
       排序保留"台词顺序"这一确定性判据：同一部剧本每次都是同一批人拿到名额，
       不会因集合顺序变化而轮流作废已付费片段。
    """
    out: dict[str, str] = {}
    skipped: list[str] = []
    changed: list[str] = []  # 本轮重切过样本的角色（来源没变时不作废已生成片段）
    recorded = user_voices(storage)
    names = list(dict.fromkeys(wanted))
    n = min(len(names), max_segments)
    if len(names) > max_segments:
        skipped.append(
            f"音色参考超官方段数上限（≤{max_segments} 段），未发：{'、'.join(names[max_segments:])}"
            f"（这些角色虽然录了音，但本次不给参考音频，音色由模型自由发挥）"
        )
    room = max(0.0, max_total_sec - 0.5)
    per_sec = min(per_sec, room / n) if n else per_sec
    meta = _read_meta(storage)
    for cid in names[:max_segments]:
        rec = recorded.get(cid)
        if rec is None:
            skipped.append(
                f"{cid}: 没有角色语音（用户没录）→ 本段不给这个角色的 音频N，"
                "音色由 wan3.0 自己决定；要指定嗓子请到角色页「按住说话」录一段"
            )
            continue
        src_rel = user_voice_rel(cid)
        dur = _safe_dur(rec)
        if 0 < dur < MIN_USER_VOICE_SEC:
            # 录音太短（多半是老版本落下的）：不发样本，但要说清**为什么没生效**+下一步，
            # 否则用户的观感就是"录了没用"，而他下一步会去改台词而不是重录。
            skipped.append(
                f"{cid}: 用户录音仅 {dur:.1f}s（<{MIN_USER_VOICE_SEC}s 抓不住音色），"
                f"请在角色页重录一段更长的语音；本次该角色的语音由模型自动生成"
            )
            continue
        path, reused, note = cut_sample(storage, cid, rec, [src_rel], per_sec, meta, kind="record")
        if note:
            # 不静默换成"没有参考"以外的东西：失败就老实说，让调用方落降级台账
            skipped.append(
                f"{cid}: 用户录音转样本失败（{rec.name}），本次该角色的语音由模型自动生成"
            )
            continue
        out[cid] = str(path)
        if not reused:
            changed.append(cid)
    if changed:
        try:
            storage.log_event(
                "voiceref",
                "voice_ref_recut",
                chars=changed,
                per_sec=round(per_sec, 2),
                hint="按官方预算与取材规则重切了音色样本；来源未变，已生成的片段不作废、不重买",
            )
        except Exception:  # noqa: BLE001
            pass
    return out, skipped


def total_seconds(paths: dict[str, str]) -> float:
    tot = 0.0
    for p in paths.values():
        try:
            tot += wav_duration(Path(p))
        except Exception:  # noqa: BLE001
            continue
    return round(tot, 3)


def within_budget(
    paths: dict[str, str], *, max_segments: int = 5, max_total_sec: float = 15.0
) -> bool:
    """发之前自查官方预算（≤5 段、总 ≤15 秒）：超了服务端会 400，而报文只说参数非法。"""
    return len(paths) <= max_segments and total_seconds(paths) <= max_total_sec
