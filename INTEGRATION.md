# FastVideo4 系统联调报告（IT 验收）

> **2026-10-06 架构变更说明（本文历史记录的前置阅读）**
> 端到端（LangGraph 图）生成路径已**整体删除**：`graph/builder.py`/`nodes.py`/`state.py`、
> `interrupt()` 人工审片门、`SqliteSaver` 检查点、`POST /continue`、`POST /resume`、
> CLI `run` / `resume` 命令、`review_mode` 配置位都不再存在。现在只有一条路径：
> `fastvideo4 new`（建任务）→ 六次 `fastvideo4 step`（Web 面板的「开始生成」）。
> 因此本文中所有关于 **resume / 检查点续跑 / 审片门 / 端到端整图跑** 的条目都是**历史记录**，
> 保留是为了可追溯当时的问题与结论，不代表现在的行为；其能力对应物是：
> 续跑 = 再点一次「开始生成」（按盘上产物 + 血缘只补缺口）、人工把关 = 每一步之间的介入。
> 下面的「用法 / 日常使用」两节已按新命令改写，其余带日期的段落不改写。

日期：2026-08-22 ~ 08-23 · 环境：Windows + conda env `fastvideo3`（Python 3.11.15）· FFmpeg：imageio-ffmpeg 7.1 兜底 · 文本模型：qwen3.7-plus（百炼模型市场专属端点）

## CI 自检结果（全绿）

| 门禁 | 结果 |
|---|---|
| `ruff check .` | ✔ All checks passed |
| `mypy fastvideo4` | ✔ Success: no issues found in 40 source files |
| `pytest -m "not api"` | ✔ **73 passed**（含 3 次完整图冒烟 + 降级路径回归） |

## 真实 API 联调结果（用户 KEY 实测）

### 首次打通（run_20260822_224936）

- **成片**：29.0s（目标 30s）/ 11.5 MB / 含音轨 / `final.srt` 字幕旁挂
- **成本**：**¥5.32**（text 0.03 + t2i 1.98 + i2v 3.30 + vlm 0.01，TTS 走免费 edge-tts）——远低于 ¥15 验收线
- **qwen3.7-plus 剧本**：结构化 JSON 一次通过 Schema 校验（无围栏/解释文字污染）
- **降级链实战验证**：`wan2.2-s2v` 拒绝 base64 音频（400 url error）→ m6 自动降级 I2V+音频直叠，3 个对话镜头全部保交付

### 真实环境暴露并已修复的问题（7 项，全部有回归测试）

| # | 问题 | 根因 | 修复 |
|---|---|---|---|
| 1 | TTS 全灭 | LLM 生成的 voice_id 是"甜美女声"类自由文本 | `sanitize_voice` 白名单清洗，按角色 md5 确定性分配 |
| 2 | 特定角色台词必失败 | `zh-CN-XiaochenNeural` 已被微软下线 | 白名单只保留 5 个实测可用音色 |
| 3 | 音频拼接崩溃 | edge-tts 实际输出 MP3 却命名 .wav | Provider 侧统一转 16k 单声道 WAV |
| 4 | 一句台词丢失 | LLM 给 action 镜头配了台词，m5 只认 dialogue 标签 | 音画链路改为**"有无台词"驱动** |
| 5 | 降级成片无对白 | m7 仅 audio_overlay 模式叠音轨 | 凡用 I2V 片段且有台词即叠音轨 |
| 6 | TTS 重试全失败 | 无退避连打触发限流 | 重试间 1.5s×n 退避 |
| 7 | 进程崩溃 | （首次运行 audio 节点异常退出） | `resume` 支持崩溃续跑：检查点无 interrupt 时直接 `ainvoke(None)` |
| 8 | 二次运行成片静音（-91dB） | m6 降级 I2V 片段被误装进 talks 返回，m7 当"口型成品"直用、不叠音轨 | `make_talk_clips` 返回 `(talks, fallbacks)` 分离，降级片段并入 clips 通道强制叠对白 |
| 9 | 成片时长缩水 30s→24.8s | `mux_audio` 的 `-shortest` 把视频截成台词长度 | 去掉 `-shortest`（MP4 允许流不等长）；另验证 `apad` 无限流会挂死编码，列入禁用 |
| 10 | 转场/拼接解码报错（-22 EINVAL） | 对白轨 16k 单声道与静音轨 44.1k 立体声参数不一致，concat 流中途换参数 | `normalize_clip` 统一 `-ar 44100 -ac 2` |
| 11 | 多句台词镜头音频溢出/时长失控 | 合并音轨长于镜头时行为未定义 | `mux_audio` 按 `tpad` 克隆末帧补静帧（m5 补静帧策略落地）；编剧 prompt 增加"每镜头最多一句台词"源头约束 |
| 12 | 成片在用户播放器"不完整"（卡死/半截） | libass 字幕合成把输出转成 **yuv444p** H.264，WMP/手机/浏览器无法正确解码 | 交付级 `safe_encode`：yuv420p + High profile + faststart，成片必过此道 |
| 13 | "不是完整电影" | 30 秒样片缺片头片尾、叙事体量不足 | m7 增加**片头标题卡+片尾"完"卡**；编剧 prompt 强制片名+收尾镜头；交付 90 秒三幕完整短剧 |
| 14 | 音频提速步骤崩溃（WinError 183） | Windows 下 `Path.rename()` 不能覆盖已存在文件（POSIX 可以） | 全部改用跨平台的 `Path.replace()` |

### 已知边界（如实记录）

1. **wan2.2-s2v 口型**：当前拒绝 base64 音频输入，需公网 URL（OSS 托管）——已自动降级为 I2V+直叠，口型完整版列为扩展课题（上传素材到 OSS 后把 `DashScopeTalkProvider` 的 data URI 换成 URL 即可）。
2. **CosyVoice**：该账号未开通（引擎 418）——代码已按官方 dashscope SDK 正确实现，开通后把 `configs/default.yaml` 的 tts 路由对调即可；当前默认走免费 edge-tts。
3. **字幕烧录**依赖 ffmpeg libass；兜底二进制若缺该滤镜自动降级为 `final.srt` 旁挂（不阻塞成片）。
4. **双人同屏**在未安装 `fastvideo4[full]` 时降级为左右拼接。

## 最终验收（run_20260823_155417，单进程一次跑通）

| 验收项 | 标准 | 实测 | 结果 |
|---|---|---|---|
| 成片时长 | 30s ±15% | 29.4s（偏差 2%） | ✅ |
| 对白可闻 | 非静音 | mean -29.5dB / 4 句台词全在 | ✅ |
| 音频格式 | 真 WAV | 4/4 RIFF 头 | ✅ |
| 台词约束 | ≤1 句/镜头、≤30 字 | 全部满足 | ✅ |
| 字幕 | SRT 与台词一致 | 4 条 | ✅ |
| 成本 | ≤¥15（IT-2 线） | **¥4.70** | ✅ |
| 全流程 | 单进程无人工干预 | 剧本→资产→分镜→I2V/TTS 并行→S2V(降级)→合成 | ✅ |

## 交付画质优化（2026-08-30，对标主流微短剧观感）

### 粗糙根因诊断（对照 run_20260823_165659 成片与参考微短剧）

| # | 根因 | 表现 | 对策（high 档默认开启） |
|---|---|---|---|
| 1 | I2V 源仅 464×832（flash-480P），成片 540×960@1.3Mbps | 糊、肉、细节全无 | i2v 升 `wan2.2-i2v-plus@1080P`，成片 1080×1920，CRF20 |
| 2 | 无全局风格锚 | 一格动漫一格真人，像拼贴画 | `style_suffix` 真人电影锚 + `negative_prompt` 禁卡通/插画，全 T2I 链路注入 |
| 3 | 角色跨镜头变脸 | 同一角色每镜一张脸 | 场景+角色组合**稳定种子** + 外貌逐字注入 + 立绘锚定 |
| 4 | normalize 用 contain+pad | 画幅毫厘之差 → 上下黑边 | cover 裁切（scale increase + crop，lanczos）满屏 |
| 5 | 无包装 | 无声、无调色、字幕默认小字、片头简陋 | 程序化免版权 BGM、eq+unsharp 调色、短剧样式烧录字幕（大号白字黑描边）、渐变片头尾卡+淡入淡出、-16 LUFS 响度归一 |

实现落点：`configs/profile_high.yaml`（overlay 合并）、`m2/m3`（风格锚/种子）、`utils/ffmpeg.py`（cover/调色/编码参数/响度）、`m7`（字幕样式/BGM/包装）、`utils/image.py`（渐变卡）、`scripts/make_bgm.py`（内置 BGM 生成，零版权风险）。

### high 档实测验收（run_20260830_003834，《除夕最后一单》类主题，90s 目标）

| 验收项 | 标准 | 实测 | 结果 |
|---|---|---|---|
| 分辨率/编码 | 1080×1920 可播 | 1080×1920 yuv420p High @4.6Mbps，48.7MB | ✅ |
| 时长 | 90s ±15% | 81.8s | ✅ |
| 响度 | 竖屏平台标准 | -15.97 LUFS / 44.1kHz 立体声 | ✅ |
| 画风一致 | 无卡通/真人混搭 | 全片真人电影感（中英双语风格锚 + 负向提示词 + 稳定种子） | ✅ |
| 角色一致 | 服装/造型跨镜头稳定 | 骑手蓝盔蓝夹克全片一致 | ✅ |
| 字幕 | 短剧样式烧录 | 9 条，SimHei 大号白字黑描边底部安全区 | ✅ |
| 包装 | BGM + 片头尾 + 调色 | 程序化 BGM 循环混音、渐变片头尾卡、eq+unsharp 调色 | ✅ |
| 成本 | ≤¥150 熔断线 | **¥11.10**（t2i-plus + i2v-plus 1080P 实测远低于估算） | ✅ |
| CI | 全绿 | ruff ✔ / mypy ✔ / pytest 82 passed | ✅ |

### 本轮新发现并修复的问题（续表）

| # | 问题 | 根因 | 修复 |
|---|---|---|---|
| 15 | 字幕烧录静默跳过/渲染失败 | Windows 盘符冒号在 filtergraph 转义地狱；`Microsoft YaHei` 带空格静默不渲染；force_style 字号是 libass 脚本单位（PlayResY≈288）非像素 | 字幕用相对文件名 + `cwd` 运行 ffmpeg；`SimHei` + 脚本单位字号（12/Outline1/MarginV14，随分辨率自缩放） |
| 16 | 交付音轨 96/192kHz 非标准 | loudnorm 默认重采样到 192kHz | `safe_encode` 加 `-ar 44100` 拉回 |
| 17 | 主进程在 m6 静默死亡（无 traceback） | 环境级偶发kill | `resume <run_id>` 检查点续跑成功；m4 台账复用已完成片段，**零重复计费** |

## 商业级 cinema 档实测（2026-08-30，run_20260830_211509）

**为什么之前不如商业级（根因复盘）**：① 交付片没有口型（s2v/retalk 账号门控）→ 对话镜头"哑巴"；
② wan2.2 运动模型代差（商业片用 wan2.7/Kling/Seedance 级）；③ 无角色一致性引擎（商业管线用
参考生视频/LoRA/IP-Adapter 固脸）；④ 无"抽卡选优"（商业团队每镜多次生成取最佳）；⑤ TTS/配乐/调音薄。

**cinema 档模型栈（`--quality cinema`，全百炼单 KEY）**：

| 环节 | 模型 | 作用 |
|---|---|---|
| 首帧硬锁脸 | `wan2.7-image` 参考图条件生成 | 角色立绘作参考图生成首帧，脸在源头锁住（修复"衣服一致脸漂移"）；`use_reference_keyframes` 开关。**2026-10-17 起三档出厂全开**（本表写的是当年只有这一档开的状态）：一致性不是画质项，480P 也要用同一张角色图出同一个角色；只有"不达标自动重拍"仍留在 720P/1080P |
| 角色动作镜头 | `wan2.7-r2v` 参考生视频 | 角色参考图→像素级形象一致（本次 4 镜×2 候选） |
| 空镜/动作 | `wan2.7-i2v` | 商业级运动+画质 |
| 对话口型 | `wan2.7-i2v` + `driving_audio` | **原生口型同步**，绕开 s2v 账号门控（9 镜全中） |
| 抽卡选优 | best-of-2 + `qwen-vl-plus` 打分 | 8 次选优触发 |
| 其余 | 同 high 档（风格锚/调色/响度/字幕/BGM） | |

**实测验收**：1080×1920 @5.2Mbps · 79.8s · -15.97 LUFS · 成本 **¥113.35**
（i2v 64 + talk 45 + t2i 4.3）· CI 82/82 · 画面观感：teal&orange 电影调色、自然皮肤、
浅景深——对齐主流商业 AI 短剧观感。

附注：剧本模型工作空间端点 2026-08-30 起 403 失效，实测同 KEY 标准端点可调用
qwen3.7-plus，.env 已注释回落标准端点。

## 云端对口型（2026-08-30，对标参考项目 FastVideo 的本地对口型阶段）

参考项目 FastVideo 用本地 GPU 对口型模型（MultiTalk 类）；本项目按"全 API 化"原则改为
**百炼云端对口型**，双通道：

| 通道 | 模型 | 输入 | 模式 | 说明 |
|---|---|---|---|---|
| S2V 直出 | `wan2.2-s2v` | 首帧图+人声 | `s2v_direct`（默认） | 数字人口型/表情/动作同步 |
| 口型替换 | `videoretalk`（声动人像，更先进档） | I2V 运动片段+人声 | `v2v_overlay` | 对已有运动视频重对口型，≈ 原项目 v2v 口型阶段 |

关键工程（`utils/dashscope_upload.py` + `providers/dashscope.py`）：
- 两模型**拒收 base64** → 走官方临时 OSS 直传：`GET /api/v1/uploads?action=getPolicy` →
  OSS 表单直传 → `oss://` URL → 提交时带 `X-DashScope-OssResourceResolve: enable`（已实测上传链路通）。
- 账号门控错误（未开通/欠费）分类为 `AccountGateError`：不重试、events 落 `account_gate`
  提示，m6 自动降级 I2V+音频直叠，成片不阻塞。

**当前账号状态（如实记录）**：`wan2.2-s2v` 与 `videoretalk` 均返回 400 Access denied
（overdue-payment 类）—— 需到百炼控制台「模型广场」开通这两个模型并确认余额。
开通后无需改代码：直接重跑即出口型；真实冒烟测试 `pytest -m api`。
切换更先进档：`configs/default.yaml` 的 `providers.talk.default: dashscope_videoretalk`
+ `--talk_mode v2v_overlay`。

### 用法（2026-10-06 起：建任务 + 一步一步生成）

```bash
fastvideo4 new --topic "你的主题" --duration 90 --quality high   # 交付档；只建任务，不花钱
fastvideo4 step <run_id>                                          # 点一次补一步，共六步
# 教学档(默认, 低成本)：fastvideo4 new --topic "你的主题" --duration 30
```

## 日常使用

```bash
conda activate fastvideo3
cd FastVideo4             # 进入项目根目录（以实际克隆目录名为准）
copy .env.example .env     # 填入 DASHSCOPE_API_KEY（.env 已就绪则跳过）
fastvideo4 doctor
fastvideo4 serve           # 推荐：Web 面板里点「开始生成」，每步之间能改剧本/换图/删图
# 或纯命令行：fastvideo4 new --topic "你的主题" --duration 60  →  fastvideo4 step <run_id> ×6
```

## 一致性链路审计与修复（2026-10-01）

**结论：本文档 2026-08-30 那节"cinema 档实测"里的两条核心质量结论不成立，已修正实现并重写文档。**

审计方法：逐条比对 `output/*/cost.json`（60 个 run 的计费台账）、`events.jsonl`、
`final_review.json` 与实际产物图像。三条硬证据：

| 声称 | 台账实际 | 根因 |
|---|---|---|
| "首帧硬锁脸（wan2.7-image 参考图条件生成），修复衣服一致脸漂移" | 该 run 24 次 t2i **全是 `wanx2.1-t2i-plus`，`wan2.7-image` 0 次**（全 60 run 合计亦 0 次），且无 `fallback_used` 事件 | `DashScopeT2IProvider.generate` 收 `ref_image` 形参但 body 从不引用（死参数）；当时根本没路由到支持参考图的 provider |
| "抽卡选优 best-of-2 + qwen-vl 打分，8 次选优触发" | 该 run **`vlm` 计费 0 条**；全项目 15 条 `best_of_n` 事件 **pick 恒为第一个候选**、无 scores 字段 | 评审因账号欠费（`Arrearage`）失败，`except → score=0.5` 兜底把"没评上"伪装成"评过了" |
| "对齐商业级观感" | 真跑的 6 个 `final_review.json` 全是 `score:0.7 / feedback:""` —— 是 `dashscope.py` 解析失败的**默认值**，不是模型给的分；cinema run 连 `final_review.json` 都没有（欠费），分数只以 0.6 兜底值残留在 checkpoint | 评审异常被写成"通过" |

目视证据：主角 C1 定妆照本身是**动漫插画**（违反 cinema 的 photoreal 风格锚），跨镜头至少 4 张
不同的脸、头盔 4 种颜色（固化文本写"黄色头盔"）；即"衣服一致、脸漂移"并未被修复。

**已修（P0+P1，全部离线可验证，145 测试 / ruff / mypy 全绿）**：

1. 死参数变硬约束：新增 `CapabilityMismatchError` + `supports_seed`/`supports_reference_image` 能力位，
   不支持参考图的 provider 收到 `ref_image` 直接抛错；cinema 加 `require_reference_keyframes`
   在花钱前校验路由。
2. 降级变响亮：`fallback_used{dropped:[seed,ref_image]}`、`ref_condition_dropped{reason}`、
   `degradations.json`、`run_summary.review_unavailable`；台账新增 `CostEntry.meta`
   （`seed/ref_count/ref_ids/route/verified`），只看盘即可重建请求内容。
3. 分数不可伪造：删除 0.7/0.5 兜底，评审异常记 `verified=False` 且排序恒判负；
   `best_of_n`/`char_best_of_n` 事件带 `scores`，无真实分时改记 `best_of_n_unscored`。
4. 覆盖面扩大：参考图条件从"仅 cinema、仅 `characters[0]`"扩展到 **high 档 + 双人镜头多图**
   （`ref_max_chars`，默认 1，待 `scripts/probe_multi_ref.py` 探单通过后放开 2）；对白镜头经首帧
   继承锁脸并新增 `talk_identity_drift` 校验。
5. 源头与种子：立绘加确定性种子 + 写实风格闸门（`asset_style_gate`）；种子作用域
   `scene_cast → cast`（旧实现把场景编进种子，角色换场景即换脸）。
6. 可度量：新增 m9 `consistency_report.json`（VLM 结构化属性位 + 自校准锚 + 顺序互换 +
   纯 PIL 色相证伪）、`fastvideo4 consistency` / `compare-consistency`、
   `configs/ablations/` 四臂与 `scripts/run_ablation.py`（兑现 TDD 第 2 讲的消融承诺）。
7. 顺带修掉两个真实缺陷：`FakeI2VProvider.submit` 强制要 `image` 导致 fake cinema 的 r2v 分支
   必崩（`run_20260925_222322/_223246` 事件原文可查）；参考图锁定语料曾被写进
   `shot.visual_prompt` 并被 m6 原样传给口型模型（无效指令）。

**待办（需充值后执行）**：`scripts/probe_multi_ref.py` 探单多图协议 → 通过后设
`ref_max_chars: 2`；跑 `scripts/run_ablation.py --with-shots` 出真实四臂对比表；
重跑一次真实 cinema 并按新判据核对 `wan2.7-image` 计费 > 0。

## image2video / 对口型链路审计与优化（2026-10-03）

对照参考项目（本地 GPU 单体，口型用 [MultiTalk](https://github.com/MeiGen-AI/MultiTalk)：
Wan2.1-I2V-14B + wav2vec2，**每人一条音轨 + 人脸 bbox 绑定**，最多 3 人同屏各自对口型），
本项目当前链路与结论：

| 镜头类型 | 本项目实现 | 合理性结论 |
|---|---|---|
| 动作/空镜 | 首帧 → i2v（wan2.2/2.7/3.0，media 数组协议），motion-only 提示词 | 合理，与参考项目同构（参考用 Wan2.2-TI2V-5B 本地） |
| 单人对白 | 首帧 + 该角色台词音轨 → 口型模型（cinema/high: `driving_audio` 原生口型；economy: wan2.2-s2v 数字人） | 合理；音轨时长驱动视频时长，不硬截 |
| 多人对白 | **默认运动片段 + 音轨叠加，不模拟口型**（`two_person_talk: overlay`） | 有意取舍：API 口型模型只有"单音轨驱动整幅画面"，没有 MultiTalk 的音轨-人脸绑定；单音轨喂双人画面会让**没说话的人也跟着动嘴**，比无口型更糟。要真多人口型只能上 MultiTalk 级本地模型，与"全 API、无 GPU"定位冲突 |

本轮修掉的三个真实缺陷：

1. **`.env` 模型覆盖污染兜底通道**：`FV3_TALK_MODEL=wan3.0-video` 同时作用于主通道与
   fallback，而 wan3.0 的 media 枚举不含 `driving_audio`（实测 400：`input.media.1.type`）
   → 主备同一个坏模型，"换道重试"等于原地重试，对白镜头全部降级成无口型片段。
   现 `make_fallback` 一律 `overrides={}`（兜底只用 yaml 里它自己平台的模型），且 m6
   识别协议错误后**立即止损**换备用通道（`s2v_protocol_mismatch` / `talk_fallback_used` 事件）。
2. **TTS 单句失败 abort 整个视频步**：edge-tts 限流（`No audio was received`）曾让与配音
   无关的动作镜头也白等一轮。videos 步内顺序改为 片段(m4) → 配音(m5) → 口型(m6)。
3. **语音平直/抢话/响度漂移**（对口型输入质量的三处损伤）：edge-tts 此前**完全丢弃
   emotion** → 现映射为 rate/pitch 韵律偏移；多句拼接零间隔 → 现句间 0.25s 换气；
   合并音轨响度不一 → 现归一到 -16 LUFS（`shot_{id}_mix.wav`，母带不动）再喂口型模型。

仍待办（需真实额度探单）：wan3.0-video 的口型参数形态（是否改收 `reference_audio`）未知，
`scripts/probe_multi_ref.py` 探通前 cinema 的口型主通道建议保持 `wan2.7-i2v`（留空
`FV3_TALK_MODEL` 即可）。

## 口型度量证伪与重建 · s2v 通道定性与探单工具（2026-10-03 续）

起因是一个必须澄清的问题：**"目前最优的对口型方案是不是 wan2.7-i2v + driving_audio"**。
回答它需要两样东西：各通道的真实能力证据，以及一把**可信的尺子**。本轮的结论是
——两样此前都没有，而且旧尺子一直在产出看起来像结论的噪声。

### 1. 旧尺子被自己的对照实验证伪

对 8 月 run（唯一真跑过 `wan2.7-i2v + driving_audio` 的一轮，9 条口型片段、按 ¥1/s 计费）
测得的"嘴部运动 × 音频包络"相关系数为 -0.474 / -0.387 / 0.007 / 0.243 / -0.061 / 0.198 /
0.120 / -0.398 / 0.072（均值 ≈ -0.05），当时读作"这个通道不做口型"。

加对照区复测同素材：

| 片段 | 嘴区 corr | 整脸 corr | 背景 corr | 三区运动幅度（嘴/脸/背景） |
|---|---|---|---|---|
| shot_S2_08 | 0.243 | -0.181 | -0.576 | **0.8** / 4.4 / 4.2 |
| shot_S1_03 | -0.474 | 0.186 | -0.203 | 23.1 / 15.1 / 18.5 |

写死的比例框（画面下缘中心）在特写/过肩/全身混排的真实分镜下**根本不落在嘴上**：
S2_08 的"嘴区"运动幅度 0.8（一块几乎静止的区域），而脸和背景都在 4 以上；背景对照
相关 -0.576（本应≈0）说明数字里混的是镜头运动。→ "wan2.7 没有口型"这个结论作废。

### 2. 新尺子：先定位、再对照、量不准就明说无结论

- `RegionBoxes`（core/schema.py）+ `prompts/lipsync_boxes.v1.md`：视觉模型在首帧上定位
  **嘴唇框与双眼框**（归一化，容忍 0~1 / 0~100 / 0~1000 三种坐标制与反序），`sane()`
  拒绝退化框、占满全画面、以及"眼框=嘴框"这类对照失效。
- `lipsync_diag()`：嘴 / 眼（同脸对照）/ 背景（画面外对照）三区一起测；
  **嘴区运动幅度须 ≥ 1.5× 眼区**才算"量到了嘴"，否则 `verdict=inconclusive`。
- `scan_lipsync()`（免模型兜底）：上百个候选框滑窗取最大相关，并用 **8 个"打乱顺序"的
  音频包络**跑同一套扫描当零分布 —— 只报 max(corr) 而不报零分布，就是把噪声当口型。
  两个非显然的实现约束（都踩过）：
  ① 对照**不能用循环移位**：对白节律近似周期（4 帧说/4 帧停），整周期移位＝原序列本身，
     实测把对照抬到 0.769 vs 真实 0.729，检验当场失效；
  ② 候选必须先按**运动幅度**筛（≥ 全场最大的一半）再比相关：h.264 压缩噪声会随说话帧
     整幅起伏，只看相关会把"嘴"定到离真嘴半个画面之外。
- **接线纪律**：`inconclusive` **绝不**进自动重做回路（m9 `gate_failures` 要求
  `located is True and verdict == "unsynced"`），看板徽标也新增第四态"未测准"（warn，
  不是 err）—— 拿量不准的尺子标红，用户会去重做一个其实没问题的镜头，那是真花钱。

### 3. 用新尺子重测那 9 条 wan2.7-i2v 片段（免费，本地）

1 条 `synced`（corr 0.823 vs 乱序对照 0.344，确有随语音运动的区域），
8 条 `inconclusive`（画面运动本身就能造出 0.25~0.63 的最大相关，超不过对照就不算证据）。
→ 现有盘上证据**既不能证明也不能否证** "wan2.7-i2v 做口型"。

### 4. `wan2.2-s2v` 的定性：它没被证伪过，因为从没跑到它

- 官方规格（百炼 wan2.2-s2v 模型页/API 参考）：**它就是音频驱动对口型专用模型**，
  480P ¥0.5/秒、720P ¥0.9/秒，音频 <15MB 且 <20s，输出上限 720P。
- run_20261002_235904 那三次 `s2v_attempt_failed` 的原文是
  `Input should be 'first_frame'|'reference_image'|'reference_audio'|...: input.media.1.type`
  —— 服务端在校验 **`input.media[]` 数组**，即 wan2.7/3.0 新协议；而 s2v 发的是
  `input.image_url + input.audio_url`，**没有 media 数组**。那次 run 的 cost.json 里
  **talk 计费 0 条**：请求压根没到 s2v。真凶是当时生效的 `FV3_TALK_MODEL=wan3.0-video`
  把主通道与兜底同时改道（已修，见上一节第 1 条）。
- 但本轮默认测试套件意外真实提交了一次 s2v，返回 **400 `url error, please check url`**
  → s2v 今天**仍然**没接通，且卡在**我们的输入 URL 形态**上（临时 `oss://` +
  `X-DashScope-OssResourceResolve` 这条流程对 s2v 端点是否成立，尚未证实）。
  所以准确表述是：**"s2v 不能对口型"从未被证明；被证明的是"我们还没提交成功"。**

### 5. 本轮顺带修掉的两处"会伪装成模型能力问题"的配置越界

- m6 曾把 `cfg.i2v_resolution`（cinema = 1080P）原样透传给所有口型通道，而 s2v 上限 720P
  → 提交即 400，极易误诊成"s2v 不行"。现按 provider 官方规格钳位（`Provider.max_resolution`
  + `clamp_resolution()`），钳位时落 `resolution_clamped` 事件；主通道与兜底通道各自钳。
- s2v 的音频 <20s 硬上限此前无守卫 → 现抛 `CapabilityMismatchError` 立即止损（不再空转
  3 次重试），并把"规格外"与"瞬时失败"分开上报，事件里看得出是哪种。

### 6. 事故与加固：默认 `pytest` 会真花钱

`tests/test_talk_lipsync_api.py` 带 `pytest.mark.api`，但 `pyproject.toml` 只**声明**了
marker、没有 deselect 规则 → 一次普通 `pytest` 真向百炼提交了 s2v 任务（400 未建任务，
未产生计费）。现加 `addopts = "-m 'not api'"`，真冒烟必须显式 `pytest -m api`。
**教训**：任何"读真实 .env、打真实端点"的测试都必须默认排除，否则回归套件就是隐性付费入口。

### 7. 定档与探单工具

`scripts/probe_lipsync.py`：
```
python scripts/probe_lipsync.py -v scan output/run_20260830_211509      # 免费，测已有片段
python scripts/probe_lipsync.py scan <run> --with-vlm                   # 加视觉模型精确定位
python scripts/probe_lipsync.py probe --frame 首帧.png --wav 混音.wav \
    --channels wan2.2-s2v,wan2.7-i2v --cap 5 --spend                    # 花钱，逐通道各 1 条
```
`probe` 会先按 `pricing.yaml` 把单价 > `--cap`（默认 ¥5/秒，用户红线）的通道直接跳过。
**建议顺序**：先解决 s2v 的 `url error`（400 不花钱，可用 `pytest -m api` 迭代）→
再用同一首帧+同一段混音各出 1 条 5 秒短片（s2v ≈¥2.5 + i2v ≈¥5）→ 用 `scan`/`--with-vlm`
测 → 三条以上素材一致才定档。在此之前，cinema 的 talk 主通道保持 `wan2.7-i2v`
（留空 `FV3_TALK_MODEL`），**不要**把"当前最优"当成已证事实。

### 定档（2026-10-04）：口型主通道换 **videoretalk**，s2v 降为兜底

人工审核 `run_20261002_235904/final/final.mp4` 判定"没有对口型"。核对盘上事实：

- `talk/` 目录 0 个 mp4，`cost.json` 里 **talk 计费 0 条**（只有 i2v ¥32）→ 那三个对白镜头
  是"i2v 运动片段 + 音轨硬叠"，成片里**一个口型镜头都没有**。所以这条片子否证的不是
  某个口型模型，而是**我们的降级路径**：主通道被 `.env` 的 `FV3_TALK_MODEL=wan3.0-video`
  改道到拒绝 `driving_audio` 的模型，兜底又被同一个覆盖污染 → 全部失败 → 静默叠音。
  两处污染上一轮已修，本轮补的是"修好之后该用谁"。

选 videoretalk 作主通道的三条理由（按分量排序，**便宜不是理由**）：

1. **它不重画画面**：输入是 m4 已经生成的运动片段，只重绘嘴部区域。s2v 是"首帧 + 音频
   重新发明一个镜头"——运镜、构图、身体动作全部重来，等于把 m3+m4 辛苦锁住的身份
   再洗一遍牌；对"前后人物一致是致命项"这个项目定位来说，这是决定性差异。
2. **输出分辨率/帧率与输入一致**：cinema 的 1080×1920 原样保住。wan2.2-s2v 官方上限
   720P，混进 1080P 成片必然上采样发糊（正是此前"对白镜头按 480P 出片"那类缺陷的根源）。
3. ¥0.08/秒 + 新账号 1800 秒免费额度：口型这一步事实上可以按 ¥0 试、按 ¥0 跑。

顺带修掉的三处：

- **`pricing.yaml` 把 videoretalk 记成 ¥0.50/秒（官方 ¥0.08，高估 6 倍）** —— 这个错误
  直接扭曲过通道选型：让"i2v 之后再 retalk 一遍"看起来和 s2v 直出一样贵，于是被跳过。
  同时 `wan2.2-s2v` 按我们**实际发送的 720P 档**记 ¥0.9/秒（熔断宁可早触发不能晚触发）。
- **wan2.2-s2v 的端点是错的**：官方创建任务地址是 `services/aigc/image2video/video-synthesis`，
  我们打在 `services/aigc/video-generation/video-synthesis` 上，服务端回 `400 url error,
  please check url`。报文说"url"，于是被读成"s2v 不接受我们的输入"，差点把整条便宜的
  专用口型通道判死。**原先的 respx 用例 mock 的就是那个错端点，所以它一直绿**——
  自证式测试抓不到路由错误；现在用例同时 mock 两个端点并断言只走对的那个。
- retalk 缺运动片段时抛 `CapabilityMismatchError`（一次止损、换 s2v），不再空转 3 次
  然后静默降级成叠音——那正是这次人工审核看到的缺陷形态。

配置落地：`configs/default.yaml`、`profile_high/cinema.yaml` 的
`talk: {default: dashscope_videoretalk, fallback: dashscope_wan22_s2v}`，
`talk_mode: v2v_overlay`（`.env` 的 `FV3_TALK_MODE` 同步改掉，否则环境变量压过 yaml，
配置改动会静默不生效）。

**零成本验证路径（待授权执行）**：对白镜头的运动片段用 `wan3.0-video` 的**免费额度**出
（该账号 i2v 已验证可用），再喂 videoretalk 的 1800 秒免费额度 → 1 个镜头约 ¥0.55-1.0
甚至 ¥0，产出的片段用 `scripts/probe_lipsync.py scan` 度量 + 人工看片。
两条通道的实测表一旦出来，本节的"押注"部分才算落地。

### 实测结论（2026-10-04，一条镜头的真实 A/B）：videoretalk **确实**在做口型，而我的度量不能信

`scripts/verify_lipsync_channel.py` 在 run_20261002_235904 的 `shot_1_2` 上真跑了一条
（该脚本已于 2026-11-04 随 A/B 链删除，下面是一次性的历史实测，照不了跑）：
首帧 → `wan3.0-video` i2v 运动片段（试用额度，¥0）→ `videoretalk` 重对口型（¥0.08/秒，
1800 秒免费额度）→ 两段产物都落盘在 `output/run_20261002_235904/_lipsync_verify/`。

- **videoretalk 通道可用**，输出 1080×1920 / 30fps（与输入同规格，兑现"不降级"）；
  时长 3.40s 与驱动音频 3.41s 对齐。
- **人眼判定为"确有口型"**：`probe_lipsync.py sheet` 出的嘴部接片上，每格顶部橙条是该帧
  响度 —— 响度 0.96 / 0.99 / 0.93 的帧嘴张开露齿，响度 0.00 的帧嘴闭合；
  而**改动前**的同源片段嘴与响度无关（0.00 时张着、0.61 时闭着）。这是一真一负对照组。
- **但自动度量判错了它**：同一条人眼确认同步的片段，原始 corr 0.163、扣眼区对照的
  偏相关 0.113，都低于 0.25 阈值 → 会被判"不同步"。原因不是框错位（背景运动幅度 3.4
  远低于嘴 17.5，说明框在脸上），而是"相邻帧灰度差"这个特征本身：说话时嘴**保持张开**
  的时段帧间差反而接近 0。
- 处理：**把口型从自动重做回路里摘出来**（m6 不再标 stale、m9 闸门不再据此 reshoot、
  看板由红色"不同步"改为琥珀"待人工"），并留下 `probe_lipsync.py sheet` 作为人眼定案工具。
  理由写进代码注释：度量假阴性比假阳性贵得多 —— 它会让我们反复重抽本来合格的镜头。

顺带修掉的度量自身缺陷（都有回归用例）：
- 取样先缩帧再裁框 → 中远景的嘴只剩 3×3 像素，量的是锯齿；改为**原始分辨率上先裁后缩**。
- 幅度门槛 1.5× 眼区是按"眼区完全静止"的合成素材校的，真人整脸一起动（实测 嘴18.1/眼18.2）
  → 把好片段误判成"量不准"；降到 0.5× 只用来挡严重错位，判同步与否交给偏相关。
- 零分布对照不能用循环移位（周期性节律下移整周期＝原序列），必须打乱顺序。

## 底层逻辑修正（2026-10-04）：让"无口型成片"在结构上不可能静默出现

用户裁定："修正某个任务的视频毫无意义，要修正整个项目的底层生成对口型视频的逻辑。"
复盘发现"全片没有对口型"不是某次运行的事故，而是**五层逻辑共同允许**的结果，逐层修：

1. **通道层**：口型主通道换成 videoretalk（见上节定档），s2v 端点修正、单价修正。
   旧主通道（s2v 直出 / wan2.7+driving_audio）一个端点错、一个口型不可证。
2. **模式层**：`talk_mode` 默认 `v2v_overlay`，且**四处默认值一起改**（yaml、.env、
   `api.RunCreate`、CLI `--talk-mode`、前端表单）。只改 yaml 的话，从网页新建的 run
   仍会拿到 `s2v_direct` —— 默认值散落多处是本项目反复出现的静默失效模式。
3. **完成度层（根因）**：旧判据"clips 在盘即视为该镜头有视频"，于是 m6 降级出的叠音
   片段让对白镜头**算完成** → 逐步生成不再提供修复、成片照常合成、判定照常通过。
   现改为：`talk_mode != audio_overlay` 时，对白镜头完成 = `talk/shot_x.mp4` 存在。
   降级产物从此是**缺口**，逐步生成会继续提供"补口型"。
4. **交付层**：新增 `lipsync_coverage()`（progress.py，进度/判定/看板共用一个函数），
   合成时写入 `run_summary.lipsync_coverage`；high/cinema 有缺口即
   `quality_verdict.passed=False` + 看板红幅"本片部分没有对口型"。economy 只报告不判死。
   判定并入逻辑抽成 `apply_lipsync_verdict()` 单份实现，图路径与逐步路径共用
   （"同一逻辑两份实现"是本项目所有静默退化的共同根因，不再新增第二份）。
5. **豁免层**：双人镜头按 `two_person_talk=overlay` 策略**显式放弃**口型（API 单音轨
   驱动整幅画面，会让没说话的人动嘴）。没有台账时它会永远 gap、把逐步生成困在死循环；
   现 m6 落 `lipsync_waived.json`，coverage 单列 `waived`（看板琥珀提示），
   既不冒充有口型、也不冒充缺口。

度量层的自我否定（同轮）：自动口型度量在人眼确认同步的 videoretalk 产物上只给
0.163/0.113（假阴性），因此**从自动重做回路中摘除**（m6 不标 stale、m9 闸门不据此
reshoot、看板改琥珀"待人工"），人眼定案工具为 `probe_lipsync.py sheet`。

## 口型通道换档（2026-10-04 二次定档）：fal.ai 托管 MeiGen **InfiniteTalk**

> **⚠ 本节是历史记录，2026-11-04 起该通道已从代码中整体移除，不可照本节操作。**
> 移除的直接依据：2026-10-11 实测该 fal 账户 403「User is locked. Reason: Exhausted balance」，
> 而口型主通道此后已定档为 **wan3.0 场景生成自带口型**（C 链 `scripted_talk`，见本文件后面的定档记录），
> fal 从"主通道"退成"兜底"、再退成"等于没有兜底"。
> 删掉的东西：`providers/fal.py`、`scripts/probe_fal_infinitalk.py`、`tests/test_fal_talk.py` 三个文件；
> `providers/protocols.py` 的 `TALK_FAL_I2V`/`TALK_FAL_V2V` 两种协议；`core/talkmode.py` 的
> `_MODE_ALLOWED_PROVIDERS` 中的 `fal_infinitalk`；`providers/factory.py` 的 `fal_infinitalk` 分支；
> `core/config.py` 的 `fal_api_key`/`fal_acceleration`；`core/runtime.py` 与 CLI/API `doctor` 的
> `FAL_KEY` 行和「FAL 账户探活(¥0)」；`configs/*.yaml` 里 `talk` 路由的 `fallback: fal_infinitalk`
> （**现在三档的 talk 路由都没有 fallback**）；`pyproject.toml` 定价表的两条 fal 单价与 `worst_case` 行；
> `.env` / `.env.example` 的 `FAL_KEY` 配置项。
> 本节保留的是**当时的选型理由与实测数据**（规格、帧数换算、踩过的坑），作为背景资料与决策依据备查。

### 为什么换

上一档定的是百炼 videoretalk，依据是**架构与规格**（不重画画面、输出分辨率=输入、
¥0.08/秒）。用户人工看片后的裁定是：对口型效果不合格 —— 嘴部动作幅度小、同步感平。
"便宜且不降级"不能替代"像真的在说话"，所以主通道换成 InfiniteTalk。

InfiniteTalk（MeiGen-AI，arXiv 2508.12946）是**稀疏帧视频配音**模型：给"视频 + 音频"
重画口型，并**同步对齐头部运动、身姿与表情**；也支持"图像 + 音频"直出。底座
Wan2.1-I2V-14B-480P + `chinese-wav2vec2-base`（中文语音原生）。本地推理需 24GB 级显存
（官方低显存目标是单张 4090），本机 RTX 5070 Laptop 8GB 且其 torch 2.4.1+cu121 栈与
50 系不兼容 → 当时**按 fal.ai serverless API KEY 调用**，KEY 手写在 `.env` 的 `FAL_KEY`
（该配置项与整条通道已在 2026-11-04 移除，本地推理路线也从未启用）。

### 官方规格（2026-10-04 从 `fal.ai/api/openapi/queue/openapi.json?endpoint_id=…` 实取）

| 端点 | 必填 | 可选（枚举/默认/上下限） | 单价 |
|---|---|---|---|
| `fal-ai/infinitalk` | `image_url` `audio_url` `prompt` | `resolution` 480p\|720p（默认480p）、`num_frames` 41–721（默认145）、`acceleration` none\|regular\|high（默认regular）、`seed` 0–4294967295（默认42） | **$0.20/秒**，720p 翻倍 |
| `fal-ai/infinitalk/video-to-video` | `video_url` `audio_url` `prompt` | 同上，但 `num_frames` 41–**241** | **$0.30/秒**，720p 翻倍 |
| `fal-ai/infinitalk/single-text` | `image_url` `text_input` `voice` `prompt` | 自带 TTS（20 个英文音色） | $0.20/秒 |
| `fal-ai/infinitalk/multi-text` | `image_url` `first_text_input` `second_text_input` `prompt` | 双说话人 | endpointBilling 仍 price=0 / `enterprise_status: pending` → **未 GA，不接** |

当时的协议要点（实现文件 `providers/fal.py` 已于 2026-11-04 删除，仅作接入历史备查）：
提交 `POST https://queue.fal.run/{endpoint}`（头 `Authorization: Key <FAL_KEY>`，
请求体就是模型输入本身，没有 DashScope 的 input/parameters 包装）→ `request_id`；
`GET .../requests/{id}/status`（`IN_QUEUE|IN_PROGRESS|COMPLETED`）→ `GET .../requests/{id}`
→ `{"video":{"url":…},"seed":…}`。输入必须是公网 URL：先
`POST https://rest.fal.ai/storage/upload/initiate?storage_type=gcs` 拿 `upload_url`/`file_url`
再 `PUT` 字节（与百炼临时 OSS 同构，实现在 `providers/fal.py`，失败**直接抛错不偷偷改走
base64** —— 静默兜底是本项目反复踩的病）。

帧数换算：底座 `shared_config.sample_fps = 16`、VAE 时间步长 `(4,8,8)` → 帧数必须 `4n+1`。
所以 `num_frames = ceil((时长×16 − 1)/4)×4 + 1`，向上取整（帧数少了音频会被截，口型停在
半句上）。据此 v2v 实际上限 ≈15.06s、i2v ≈45s → 类属性 `max_audio_sec = 15.0`（取严的那档，
因为默认模式是 v2v_overlay）；`max_resolution = "720p"`。

### 与既有链路的接缝（谁改了什么）

| 层 | 改动 | 为什么必须改在这里 |
|---|---|---|
| 通道 | 新增 `providers/fal.py`（上传 + 队列 + 分档计价 + `probe_key` 零成本探活） | 外部平台不该污染 dashscope.py |
| 端点选择 | 同一 provider 内按输入形态自动选：有运动片段→`/video-to-video`，只有首帧→i2v 端点 | `talk_mode` 的两种语义都覆盖，m6 不用加分支 |
| 规格 | `clamp_resolution` 把档位 1080P 钳到 720p 并记 `resolution_clamped`；>15s 音频抛 `CapabilityMismatchError` 立刻换通道 | 枚举外值 422 的重试价值为 0（s2v 的 `400 url error` 教训） |
| 计价 | `Provider.price_key()/worst_case_price_key()` + 当时登记的四个 fal `端点@档位` 键（汇率 ¥7.15/USD 向上取整；fal 的两条单价与 `worst_case` 行已于 2026-11-04 从价目表删除，**这套按最坏档取价的机制保留**） | 同模型 480p/720p 差 2 倍、i2v/v2v 差 1.5 倍；笼统模型价会让熔断失真 |
| 红线 | 装配期 `_video_cost_cap(cfg, provider)` 改用 `worst_case_price_key()` | 用户 ¥5/秒红线必须按**最坏档**校验（¥4.34/秒 刚好在内） |
| 预估 | `estimate_run_cost_cny()` + `GET /api/cost-estimate`；cli 预飞、新建表单、看板都用它 | 口型涨 25–50 倍后，"熔断够用"不能再靠旧量级直觉；前端不再手抄单价表 |
| 完成度/交付 | 沿用上一轮的 `lipsync_coverage` + 红幅 + `quality_verdict` 并入（未改） | 通道换了，"没口型就是缺口"的结构约束不变 |
| 自检 | `doctor`（CLI 与 API）加 `FAL_KEY` 行与 `FAL 账户探活(¥0)`（两者已在 2026-11-04 随通道一并删除） | KEY 缺失要在花钱前说出来，不是等 run 失败 |

### 成本量级（30s 成片，口型按对白约 18s 估；**下表是当时 fal 主通道口径，已失效**）

| 档 | 口型单价 | 全片预估 | 说明 |
|---|---|---|---|
| economy | ¥2.17/秒（480p v2v） | ≈¥44–50 | 熔断 ¥120 够用 |
| high | ¥4.34/秒（钳到 720p） | ≈¥90–102 | 熔断 ¥120 勉强，建议 ¥150 |
| cinema | ¥4.34/秒 | ≈¥114–144 | **¥120 熔断会被口型步骤吃穿** → 提到 ≥¥190 |

⚠ 熔断低于预估时的表现是**静默降级成无口型叠音**（正是用户投诉的形态），所以现在
`RunDetail` 有红幅、`fastvideo4 new` 预飞会打印"熔断低于预估下限"、`fal_infinitalk` 的
`budget_skip` 仍进 `events.jsonl`。**看片前先确认 talk/ 目录有产物**（当时还用
`scripts/probe_fal_infinitalk.py check` 核对，该脚本已随通道删除；现在看 `fastvideo4 doctor --probe`
与看板口型步骤的产物计数）。

### 未证实项（下一条该跑的实测）

> 以下 4 条都属于**已移除的 fal 通道**（2026-11-04），不再执行，只作当时决策边界的记录。

1. **竖屏承接**：i2v 端点的 `image_url` 说明写"不符合所选画幅会 resize+center crop"，
   但 schema 里没有 `aspect_ratio` 参数 → 9:16 首帧到底是被裁还是保持竖幅，必须真出一条才知道；
   v2v 端点理论上承接输入片段的画幅。（当时用 `scripts/probe_fal_infinitalk.py shot --clip … --wav …`
   打印产物 WxH/fps/时长，该脚本已删除。）
2. **720p 上限对 cinema 的代价**：1080P 交付档的对白镜头现在按 720p 出片再由 m7 cover 上去。
   这是"口型准"换"分辨率高"的显式取舍（用户裁定取口型），但画质影响未量化。
3. **多镜头稳定性**：InfiniteTalk README 自陈 v2v "会模仿原片运镜但不完全一致"，长视频有
   色偏倾向（FusionX LoRA 更明显）；单镜头效果 ≠ 全片稳定。身份漂移由
   `_identity_drift_check`（服装主色 hue 距离）与 m9 一致性度量继续盯着。
4. **双人镜头**：本地 InfiniteTalk 有多人模式（需 `multi/` 权重 + 多路音轨），fal 的
   `multi-text` 端点未 GA 且只带英文音色 → 本期仍按策略显式豁免（`lipsync_waived.json`），
   看板显示"⚠ N 个对白镜头按策略无口型"。

## 口型通道三次定档（2026-10-05）：百炼 `wan2.2-s2v` 数字人为主，fal InfiniteTalk 降为兜底

用户裁定：按官方 API 参考（`help.aliyun.com/zh/model-studio/wan-s2v-api`，文档更新
2026-09-22）把对口型视频改由 **阿里云百炼 wan2.2-s2v** 生成，并回答 KEY 问题。

### 官方规格（照抄进代码注释与类属性，不靠记忆）

| 项 | 值 |
|---|---|
| 能力 | **单张图片 + 音频** → 说话/唱歌/表演视频（口型、表情、动作随音频）；真人与卡通皆可 |
| 创建任务 | `POST {base}/services/aigc/image2video/video-synthesis`，头 `X-DashScope-Async: enable`、`Authorization: Bearer <KEY>` |
| 查询 | `GET {base}/tasks/{task_id}`（默认 QPS 20；结果 URL 保留 24h） |
| 图像 | jpg/jpeg/png/bmp/webp，**宽高均在 [400, 7000] px**；只接受公网 HTTP(S) URL |
| 音频 | wav/mp3，**<15MB 且时长 <20s**；要清晰响亮人声、去噪去 BGM |
| `parameters.resolution` | **480P / 720P**（默认 480P）；官方明写"尽量保持与输入图像相同的宽高比" → **竖屏 9:16 不被裁** |
| 时长 | 输出视频时长 = 输入音频时长；**音频 >20s 任务报错**，官方解决办法是"切成 <20s 多段分别生成再拼接" |
| 单价 | 480P **¥0.5/秒**、720P **¥0.9/秒**，按**输出秒**计费；**调用失败不计费也不消耗免费额度** |
| 额度/限流 | 新账号 **100 秒**免费额度；提交 RPS 5、**同时处理中任务 1**（m6 逐镜头串行提交天然满足） |
| 地域 | 文档要求**华北2（北京）**与该地域 KEY；默认公共端点 `dashscope.aliyuncs.com/api/v1`，换端点改 `.env` 的 `DASHSCOPE_BASE_URL`（整条换）或 `DASHSCOPE_TASK_BASE_URL`（只换任务端点，旧名 `FV3_S2V_BASE_URL` 仍生效） |

### 本轮改的东西

| 层 | 改动 | 实测/官方依据 |
|---|---|---|
| 路由 | 当时三档 `talk: {default: dashscope_wan22_s2v, fallback: fal_infinitalk}`（**2026-11-04 起 fal 已从代码移除，三档 talk 路由不再有 fallback**） | 兜底必须与主通道**同输入形态**（图片+音频）；videoretalk 只吃视频，在 s2v_direct 下等于没有兜底 |
| 模式配对 | `talk_mode` 五处默认统一到 **s2v_direct**（schema / AppConfig / load_config 回落 / api.RunCreate / cli）+ 三份 yaml + 前端 | s2v 不接受视频；`DashScopeTalkProvider.submit` 收到 `video=` 现在抛 `CapabilityMismatchError`，**不再静默丢掉 m4 花钱生成的运动片段** |
| 出参 bug | `_first_media_url` 同时支持 `output.results` 为**对象**（s2v/retalk）与**数组**（t2i） | 官方成功响应示例是 `"results": {"video_url": …}`；旧实现写死数组 → **任务成功那一刻 KeyError(0)**：钱已花、产物就在响应里却被判失败 |
| 分辨率 | provider 内再钳一次：超上限档名**靠上取 720P**，完全认不出才用官方默认 480P | 旧行为是"1080P 原样透传"（每次必 400）；静默降到 480P 等于悄悄丢画质不记账 |
| 输入硬规格 | 提交**前**检查：图片宽高 [400,7000]、音频 <15MB（超限 `CapabilityMismatchError`） | 先传几 MB 到临时 OSS 再吃 400 = 白跑一趟且看不出是谁的错 |
| 超长对白 | 新增 `plan_talk_groups`（**句子边界**分组）+ `talk_for_shot`（多段 → 各段一次提交 → `concat_demux(-c copy)` 拼回一个镜头片段）+ `_stitch_groups` | 官方唯一推荐做法；上限取**主/兜底里更严的那个**（fal 15s < s2v 19.5s）；段号进 `job_id` 与台账 `note`，否则续跑会把后段判成"已完成"；事件 `s2v_split{shot,groups,cap_sec}` |
| 计价 | `wan2.2-s2v@480p`=0.50、`@720p`=0.90 两档键 + `worst_case` 表；`price_key()` 先按模型上限钳位再取档 | 同模型两档差 80%；不存在的档名会让 `price_of` 静默回落默认价 → 熔断失真 |
| 预估/红线 | `estimate_run_cost_cny` 走 `price_of_route(路由名, 分辨率档)`；装配期红线走 `worst_case_price_key()` | 预估要贴账单、红线要宁紧勿松，两个方向不能反 |
| 账号探测 | 新增 `probe_model_activation()` 并接进 `doctor --probe`（CLI 与 API 两处） | **实测**：本账号 `wan2.2-s2v` 探针返回 400 `InvalidParameter.DataInspection`（媒体不可达，未建任务）→ 模型可路由；而 `Model not exist` 会被分类成 `arrears`。**同时纠正探针写法**：只发 `{"model":…}` 会被接受并真的建任务（实测该任务 0.2s 后自己 FAILED，按官方规则不计费，但白占任务号与并发位） |
| 前端 | 新建表单默认 `s2v_direct`、通道说明、预估改问后端 `GET /api/cost-estimate`；看板红幅文案与"熔断低于预估"提示跟随实际路由 | 单价表只存在 pricing.yaml，JS 里那份只作离线兜底 |

### 成本量级（30 秒成片，口型按对白约 18s 计）

| 档 | 口型单价 | 全片预估 | 结论 |
|---|---|---|---|
| economy | ¥0.50/秒（480P） | ≈¥14-20 | 熔断 ¥120 绰绰有余 |
| high | ¥0.90/秒（钳到 720P） | ≈¥28-40 | 同上 |
| cinema | ¥0.90/秒 | ≈¥52-82 | 同上；**上一档 fal 主通道时的 ¥114-144 不再适用** |

`GET /api/cost-estimate` 按当前路由实时取价（当时还配一条 `scripts/probe_fal_infinitalk.py check`，
该脚本与 fal 通道已在 2026-11-04 一起删除，实时核对改用 `fastvideo4 doctor --probe`）。

### KEY 问题的回答（用户问的原话）

**不需要新申请 KEY**：现有 `DASHSCOPE_API_KEY` 就够 —— 实测它对 `wan2.2-s2v` 的提交请求
返回"媒体不可达"而不是"模型不存在/未开通/欠费"，说明这把 KEY（华北2/北京公共端点）
可以路由到该模型。两个前提：① 该 KEY 必须是**北京地域**创建的（`dashscope.cn-beijing`
系；跨地域 KEY 会 401/403）；② 若哪天报 `Model not exist`/`未开通`，去百炼控制台
「模型广场 → 万相-数字人」开通即可（`doctor --probe` 会把这条直接说出来）。
`.env` 新增可选项 `DASHSCOPE_TASK_BASE_URL`（默认公共端点，业务空间隔离时才需要填；
旧名 `FV3_S2V_BASE_URL` 继续生效）。

### 换套餐 / 换端点：只改 `.env` 里的两行（2026-11-04）

端点默认值过去写死在四处（`config.py` 字段默认值、`load_config` 的兜底字符串、
`providers/dashscope.py` 的 `API_BASE`、`utils/dashscope_upload.py` 又抄一份），
症状不是报错而是**半换**：改了 `.env` 只有 s2v/万相视频跟着走，t2i 立绘与临时文件上传
仍打公共端点，报出来的错是 `url error` / `access denied`，看着像 KEY 或模型没开通。

现在默认值与派生规则只有 `fastvideo4/core/endpoints.py` 一份，`.env` 是唯一的覆盖入口：

| `.env` 变量 | 管什么 | 备注 |
| --- | --- | --- |
| `DASHSCOPE_BASE_URL` | **共用根**，两条通道都从它派生 | 换套餐/换地域改这一行 |
| `DASHSCOPE_TASK_BASE_URL` | 原生异步任务 = 根 + `/api/v1`：t2i、i2v、s2v、videoretalk、r2v、临时文件上传、轮询、探活 | 优先级高于共用根；旧名 `FV3_S2V_BASE_URL` |
| `DASHSCOPE_COMPAT_BASE_URL` | OpenAI 兼容 = 根 + `/compatible-mode/v1`：text（编剧/评审）、VLM | 旧名 `DASHSCOPE_TEXT_BASE_URL` |

派生规则容忍四种写法：只填根、填完整端点、把另一条通道的完整端点误填进来（主机保留、
路径换成本通道那段）、带尾斜杠 —— 格式错误不该表现为"改了没生效"。

**换 token-plan 这类套餐 KEY 时要成对改**：`DASHSCOPE_API_KEY` + `DASHSCOPE_BASE_URL`。
只改 KEY 会把请求打到公共端点（401/403），只改端点同理。改完 `fastvideo4 doctor --probe`
会打印当前生效的两条端点，并**按那条端点**做账户探活（此前探活写死公共端点，会探出
一个与真实生成路径无关的 ✔）。

⚠ 一个例外：**配音 `cosyvoice` 走官方 SDK 的 WebSocket，不吃这些端点** —— 换套餐后它仍打
公共云，拿不到就按既有逻辑降级 `edge-tts`（免费、离线、音色不同），不会卡住成片。

**2026-11-04 无 KEY 实测（只看路由存不存在，不建任务、不计费）** —— 以
`token-plan.cn-beijing.maas.aliyuncs.com` 为例：

| 探测 | 套餐主机 | 公共主机 | 读法 |
| --- | --- | --- | --- |
| `POST /compatible-mode/v1/chat/completions` | 401 No API-key | — | 路由在 |
| `POST /api/v1/services/aigc/…video-synthesis` | 401 InvalidApiKey | 401 | 路由在 |
| `GET /api/v1/tasks/<id>` | 401 InvalidApiKey | 401 | 轮询路由在 |
| `GET /api/v1/uploads` | **404** | 401 | **套餐主机没有上传这条路** |

404 与 401 的区别就是要害：401 说明请求打到了鉴权层（路存在，只是没给 KEY），404 说明这个
主机**不路由**该接口。`/api/v1/uploads` 是"本地文件 → `oss://` 临时 URL"的策略接口，
立绘参考图（wan2.7-image）、首尾帧/参考素材（wan3.0 media 数组）、口型音频（s2v/videoretalk）
**全都依赖它**（这些模型不吃 base64 data URI）。所以把 `DASHSCOPE_BASE_URL` 整条指向没有
uploads 的主机会让视频链在 m2/m6 断掉，而且断在"钱已经花半程"的地方，报的是
`getPolicy 失败 HTTP 404`。

**结论修正（2026-11-04 追加实测）**：这道门槛是**主机路由**，不是"KEY 是套餐还是通用"。
业务空间专属端点
`https://llm-ghc70s1m85njz2ai.cn-beijing.maas.aliyuncs.com` 的 `/compatible-mode/v1`、
`/api/v1/services/aigc/{video-generation,text2image,multimodal-generation}`、`/api/v1/tasks`、
`/api/v1/uploads` **全部返回 401（路由齐）**，同一套探测在
`token-plan.cn-beijing.maas.aliyuncs.com` 上只有 uploads 是 404。也就是说：
**齐的主机上一条 `DASHSCOPE_BASE_URL` 就能把整条流水线（含口型与参考图上传）搬过去；
不齐的主机只能分通道，把任务端点留在公共百炼。** 换之前先跑那三个不带 KEY 的探测，或改完看
`doctor --probe` 的「百炼临时上传端点(¥0)」是否变绿 —— 这一行就是为这个判断加的。

**推荐配法（只把文本挪进套餐）**：

```bash
DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com                                  # 任务留在公共
DASHSCOPE_COMPAT_BASE_URL=https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
DASHSCOPE_API_KEY=<套餐 KEY>          # 文本/评审用
DASHSCOPE_TASK_API_KEY=<通用 KEY>     # 图片/视频/上传/配音用；留空＝与上面同一把
```

**端点与 KEY 是成对的**，所以分通道端点必须配分通道 KEY：套餐 KEY 打公共 `/api/v1` 是
`401 Incorrect API key`，通用 KEY 打套餐端点同理。回落逻辑只有一份
（`AppConfig.dashscope_task_key`：`DASHSCOPE_TASK_API_KEY` 为空就用 `DASHSCOPE_API_KEY`），
`providers/factory.py` 里 10 个走原生 API 的 provider（t2i/i2v/s2v/videoretalk/wan3.0/r2v/
cosyvoice…）取任务那把，`dashscope_qwen` 与 `dashscope_vlm` 取文本那把。
`doctor --probe` 也按对探活：账户探活用套餐 KEY+套餐端点，口型激活与临时上传探活用通用
KEY+公共端点 —— 哪一对没配对，红的那一行就写着缺的是 KEY 还是端点。

如果套餐 KEY 恰好也能在公共 `/api/v1` 上用（同一个百炼账号的通用 KEY 形态），那就只用填
`DASHSCOPE_API_KEY` 一把，`DASHSCOPE_TASK_API_KEY` 留空即可 —— 但 `/api/v1/uploads` 在套餐
主机仍是 404，任务端点还是得留在公共。

`fastvideo4 doctor --probe` 现在有一行 **「百炼临时上传端点(¥0)」** 专门探这件事：404 就判红并
直接把上面那句"把 `DASHSCOPE_TASK_BASE_URL` 指回公共端点"说出来。若哪天套餐主机补上了
`/api/v1` 全家桶（这行变绿），改成只填 `DASHSCOPE_BASE_URL` 一行即可。

顺带记录：`.env` 里那把 `FAL_KEY` 曾探测为 **403 invalid_key**（无效或过期），只影响兜底、
不影响主链路。**2026-11-04 处理结果**：整条 fal 通道连同 `FAL_KEY` 配置项、`FAL 账户探活(¥0)`
自检行一起从项目移除，不再有"重新生成 KEY 让兜底生效"这条路（见上方"口型通道换档"节首的移除说明）。

### 已证实 / 未证实

- ✔ 已证实：官方端点与请求体形态、出参 `results` 为对象、图片/音频硬规格、两档单价与
  100 秒免费额度、账号可路由（¥0 探测）、286 条回归全绿 + mypy/ruff 干净 + 前端构建通过。
- ✘ **尚未证实**：**真实出一条口型片段**（需要一次 `--spend` 探单：5s@480P ≈ ¥2.5，
  其中口型 ¥2.5；或直接用 `fastvideo4 step <run>` 跑 videos 步骤）。s2v 的中文嘴型
  自然度、以及"从首帧重画整段画面"会不会漂身份（`_identity_drift_check` 会记事件），
  都要看产物。
- ✘ 未证实：`usage.fps` 官方示例给 16（另有文档写 30）；m7 统一 normalize 到
  `output_fps` 所以不影响交付，但 s2v 片段与 i2v 片段的帧率是否一致值得一并看。
- 双人镜头仍按策略**显式豁免**（`two_person_talk=overlay`）：s2v 是单音轨驱动整幅画面，
  多人各自口型需要每人一条音轨 + 人脸绑定，API 侧没有该能力。

## 人物音频修复（2026-10-05）：为什么"配音听起来很奇怪"

用户反馈成片人物音频奇怪。查下来**不是模型选错，而是四件事叠在一起**，全部有盘上证据
（`output/run_20261005_130208`，cinema 档、talk_mode=s2v_direct）：

| # | 病灶 | 证据 | 修法 |
|---|---|---|---|
| 1 | 配置写 cosyvoice，**实际每句都出自免费 edge-tts** | `cost.json` 三条 `('tts','edge_tts','edge-tts','line:xxx(fallback)')`；而 `degradations.json` 里**一条都没有** | ①`m5` 音色池改成按模型版本给名（`COSY_V2_VOICES` 全带 `_v2`）；②永久错误（418/未开通）**不空转重试**直接止损；③降级必须写 `log_degradation("m5_audio","tts_provider_failed")` + 事件 `tts_fallback_used` |
| 2 | 音色是 **md5 抽签**，不看性别 | `script.json` 里 5 个角色 `voice_id` 全为空 → `md5(cid)%5` 在 5 个 edge 音色里任选 | `plan_voices()`：按角色性别分桶、桶内轮流取（同性别不撞嗓子）；`Character` 新增 `gender`/`age_band`，编剧提示词把这两项写成硬要求；老剧本缺字段时从 `appearance`/`name` 关键词兜底推断（两边同时命中判"未知"，不押 50% 的性别） |
| 3 | **情绪 100% 丢失** | 剧本写「焦急」「震惊转羞涩」「戏谑」，而 `edge_tts` 的韵律表键是英文 `angry/happy` → 查不到 → rate/pitch 恒 `+0%` | 新增 `utils/emotion.py`：中文自由文本→归一档→(语速,音调)乘子；edge 换算成 `+12%/+2Hz`，cosyvoice 换算成 SDK 真实存在的 `speech_rate`/`pitch_rate`（`inspect` 核实过签名里**没有** `emotion` 参数，此前那条透传分支永远不会命中） |
| 4 | 成片对白听的是**模型回传的音轨**，不是我们的母带 | `ffprobe talk/shot_s3_shot_1.mp4` → `aac 44100Hz stereo 101kbps`，而驱动它的是 `shot_s3_shot_1_mix_16k.wav`（16k 单声道）；且**片段 4.30s < 音频 4.51s**（句尾被吃 0.21s）。`m7` 旧逻辑 `if not from_talk` 才挂我们的音轨 | m6 用 `_record_driver_audio()` 落 `audio/shot_{id}_driver.wav`（**真实驱动音频**：单段=那份混音；分段=各段混音零间隔拼接，与拼接出的视频时间轴严格对齐）；m7 对 `from_talk` 也换轨，音频更长时 `mux_audio` 克隆末帧补足而不是截句 |

### 实测过的音色（不是抄文档）

同一把 KEY、同一句台词逐个合成：`cosyvoice-v2 + longwan` → **418 InvalidParameter**；
`cosyvoice-v2 + longxiaochun_v2 / longshu_v2 / longcheng_v2 / longwan_v2 / longxiaoxia_v2 /
loongbella_v2 / longshuo_v2 / longlaotie_v2 / longmiao_v2 / longjielidou_v2 / longxian_v2 /
longling_v2` → 全部 ✔；`cosyvoice-v1 + longwan` → ✔；`cosyvoice-v3` → AccessDenied（未开通）。
所以自动池只收**性别确定**的 8 个 v2 音色（4 女 4 男），童声/老年音色不进自动池，
只能在剧本里显式写 `voice_id`。

### 口径变化

- 三档配音统一 `dashscope_cosyvoice` 主、`edge_tts` 兜底（economy 不再是"零成本 TTS"，
  但 ¥2/万字符 → 30s 短片全部对白约 **¥0.02-0.05**，相对口型/运镜开销可忽略）。
- 台账按**字符数**计（`quantity=len(text)`）：此前每句恒记 `quantity=1` → 配音成本被记成
  ¥0.0002/句，比真实值低约两个数量级（台账失真的老毛病）。
- `AudioLine`/`Character` 新增字段都是带默认值的可选项，老 `script.json` 照常反序列化续跑。

### 复现与验证

- `fastvideo4 doctor --probe`：一条命令分别探「百炼口型通道(¥0)」「DASHSCOPE 文本」「FAL」；
  配音是否被降级改看 `degradations.json` 的 `tts_provider_failed`。
- 回归：新增 4 条音频用例（性别分桶/版本配套/中文情绪/降级留痕+按字计费）与
  2 条音轨用例（m6 落 driver、m7 换轨后片段必须装得下整条对白）。

## 字幕修复（2026-10-05）：两层字幕 → 单层、单一字体、零 AI 参与

用户反馈成片"出现了两层字幕"。取证（`output/run_20261005_130208`，抽帧 + 读 `final.srt`）：

```
1  00:00:08,320 --> 00:00:10,240  色即是空...哎？
2  00:00:09,519 --> 00:00:14,032  师傅！观音菩萨还在天上看着呢！   ← 与上一条重叠 0.72s
```

**不是模型画了字幕**（逐帧检查过口型片段：画面里没有文字），而是我们自己的 SRT 时间轴
重叠：口型模型回传的片段**比它的驱动音频短**（s2v 片段 1.70s vs 音频 1.92s、4.30s vs
4.51s），旧 `build_srt` 又把"字幕时长 = 音频时长、下一条起点 = 下一镜头起点 + 偏移"直接
拼接，上一条于是溢出进下一个镜头的时间窗 —— 两条同时挂在画面上。

### 改了什么

| 项 | 改动 |
|---|---|
| 时间轴 | `build_srt` 重写：每条字幕只在自己的镜头窗口 `[t+0.3, t+dur-0.15]` 内排布；窗口不够时**后一条被推迟**到前一条结束之后（重叠是观感事故，轻微滞后不是）；同镜头内相邻句再留 0.12s 间隔。实测同一批数据：修复前重叠 0.72s/0.74s，修复后间隔 0.45s/0.12s |
| 音轨（根因之一） | m7 对口型片段换回我们的 TTS 母带（见上一节），片段被补足到音频长度 → 字幕窗口不再被"短片段"挤破 |
| 字体 | 全片唯一中文字体：`utils/image.cjk_font()` 返回 (libass 家族名, 字体文件)，**字幕与标题卡共用同一行配置**（2026-11-23 起第一位是 `SimSun` 宋体，用户指定；旧第一位是 SimHei 黑体）。旧配置曾是两份各写各的（标题卡 msyh.ttc 微软雅黑、字幕写死 SimHei）。家族名必须不带空格（带空格的在 libass 里静默渲染失败） |
| 样式唯一来源 | `m7.subtitle_style()`：终审母版与母版失败的回退链共用同一份 force_style，杜绝"两条路径各写一份 → 一深一浅像两层" |
| 禁止 AI 画字 | `core/prompts.NO_ONSCREEN_TEXT` 钉进运动提示词与口型提示词；`default.yaml` 的 negative_prompt 从空串改为含「字幕/文字/水印/text/caption」（此前 economy 档对文字**零防线**） |
| 零成本重看效果 | 新脚本 `scripts/recompose_final.py`：只重跑 m7（纯本地 ffmpeg），改字幕/音轨后**不必重花口型与运镜的钱**；覆盖前自动备份旧成片 |

### 验证

- 新增 4 条用例：音频溢出镜头时字幕不重叠、同镜头两句不重叠、字幕字体与标题卡同源、
  三条生成路径都禁止画面文字。
- 对旧 run 实跑 `recompose_final.py --write`：新 `final.srt` 三条字幕互不重叠
  （8.320→9.949 / 10.069→14.119 / 14.239→20.250），抽帧确认 9.0s 与 10.2s 处画面
  各只有一层字幕；旧成片备份为 `final_prev_195552.mp4`。
- 顺带修掉一个潜伏 bug：`concat_demux` 把**相对路径**写进 concat 列表，而列表按自身
  目录解析 → 从仓库根用相对 run 目录重合成时拼出双重路径报 "Impossible to open"；
  现在列表一律写绝对路径。

---

## 双层字幕第二次（2026-10-07）：旁挂 srt 与成片同基名，播放器自动再挂一层

**结论：片内字幕只有一层；多出来的一层是播放器自动挂载的旁挂 `final.srt`。**

用户报告 `output/run_20261007_130730/final` 的成片"双层字幕"。取证：

- 抽帧 2.5s / 5.0s / 8.0s / 13.0s / 4.60s / 9.35s / 16.5s：任意时刻画面里**至多一条**字幕，
  且与 `final.srt` 的时间轴逐条对齐（1.76-4.56 / 4.68-6.849 / …），SRT 自身零重叠；
- `final/_norm/merged_all.mp4`（烧录前的合并母带）同位置抽帧**没有任何字幕** → 烧录只发生一次；
- `final_master` 只 `-map 0:v` + 音频，**没有内嵌字幕流** → 容器里也没有第二层；
- 事件流只有 `final_master_ok`，没有 `final_master_fallback` → 不存在"烧两次"。

于是只剩一个来源：`final/final.srt` 与 `final/final.mp4` **同基名**，而 VLC / PotPlayer /
MPC-HC 的默认行为就是自动挂载同名 srt。烧录层 + 旁挂层叠在一起 = 用户看到的两层。
这与 2026-10-05 那次（SRT 时间轴重叠）是**完全不同的机制**，所以那次的所有回归用例都绿着。

### 改了什么

| 项 | 改动 |
|---|---|
| 旁挂文件名 | `final/final.srt` → `final/subtitles.srt`（`m7.SUBTITLE_SIDECAR_NAME`），与成片不同基名，播放器不再自动挂载；想单独要字幕轨仍可从看板「下载字幕」拿到 |
| 读取兼容 | `m7.subtitle_sidecar_path()`：新名优先、旧 run 回退 `final.srt`；看板 `board.subtitle` 与 `scripts/recompose_final.py` 都走它 |
| 回归锁 | `test_m7_edit` 断言 `subtitles.srt` 存在**且** `final.srt` 不存在（同名即复发） |

### 验证

- `tests/test_m7_edit.py` / `test_board_api.py` 更新后全绿；全量 `pytest -q` 332 passed。
- 对 `run_20261007_130730` 抽帧确认片内单层（见上），问题定位不依赖猜测。

## 分镜人物溯源核查（2026-10-08）：声明在场的镜头锁脸成立，漏标在场的镜头人物是自由发挥

**结论：机制成立，失效面是剧本的"在场"（`characters`）漏标。**

用户问"分镜图中的人物，是否来源于角色图中对应人物"。对 `run_20261007_130730`
（cinema 档，`use_reference_keyframes=true`）四重取证：

- **事件**：4 个带角色镜头的 `keyframe_gen` 均 `ref_count=1` 且 `ref_ids` 与 `characters` 对应；
- **血缘**：`storyboard/shot_*.png` 的 `inputs` 里确有 `assets/char_*.png`；
- **度量**：`consistency_report.json` `ref_attached_ratio=1.0`、4 镜 `face=true`
  （0.75 / 0.98 / 0.60 / 0.95，judge 自校准通过）；
- **目视逐帧**：猪八戒（猪耳/发髻/蓝色敞怀袍）、孙悟空（金箍/红金甲/金箍棒）、
  沙僧（络腮胡/灰袍/大佛珠）的首帧与各自定妆照**同人**；qwen-image-3.0（免费额度）与
  wan2.7-image（兜底）两种模型都真消费了参考图。

反例同样确凿：开场镜头 `characters=[]`，可 action 写着"女王在台阶上回眸一笑"、台词说话人
就是女王；收尾全景 `characters=[]` 而 action 点名四人。m3 只按 `characters` 取参考图，
于是这些镜头**没有任何人物参考图** —— 画出的女王（橙色曳地礼服+凤冠）与定妆照
（米色短裙+玉坠）根本不是同一形象，四人全景里每个人也都漂了。

### 改了什么

| 项 | 改动 |
|---|---|
| 有效在场 | `schema.effective_cast()`：`characters` + 台词说话人（结构化，精确）+ action/camera 点名（别名只在**全片唯一**时认，如"八戒"←"猪八戒"；两角色共享同一别名则整个放弃）。声明的永远排在前面，漏标的不会挤掉已锁脸的槽位 |
| m3 按有效在场装配 | 参考图、外貌文本、蒸馏校验词表、种子分组、血缘上游全部改用有效在场：漏标的人也拿到定妆照槽位，换掉他的定妆照会作废消费过它的首帧 |
| 图与名字成对 | `_char_refs` 返回 `(图片, character_id)` 两个等长列表。旧实现按 `characters[:len(refs)]` 反推"图1是谁"：某角色资产缺失被跳过后，refs[0] 是第二个人的立绘，锁定语料与血缘却标成第一个人 |
| 抽查重画用本镜头的参考图 | 旧实现复用生成循环结束后的循环变量 → 被驳回镜头的重画拿的是"最后一个镜头"的参考图与种子（把别人的脸塞进来）。现在生成时把每镜头上下文存进 `gen_ctx` |
| 抽查与锁脸开关解耦 | 抽查的对照对象 = 有效在场里第一个有立绘的人，**不看** `ref_cids`：锁脸关着的档（economy）抽查照做。中途一度把 anchor 取自 `ref_cids` 导致抽查静默消失，`test_m2_m3` 三个用例当场抓出 |
| 漏标可见 | 新事件 `cast_implied`：`declared / implied / anchored / unanchored`（槽位不够时谁没锚上也说清） |

### 验证与未做

- 回归锁：`tests/test_implied_cast.py` 8 例（说话人补在场、别名唯一性、参考图=定妆照、
  资产缺失时图名不错配、多图图序=语料名字顺序、抽查重画用本镜头参考图、场景图不与人物同框）。
  全量 `pytest -q` 343 passed。
- **未做（有意）**：`ref_max_chars=1` 未放开 → 双人/多人镜头第二个人仍只有文字外貌可依，
  放开需 `scripts/probe_multi_ref.py` 探单通过（账号欠费中）；m4 的 r2v 参考与 m9 的度量仍按
  **声明**的 `characters` 取 —— i2v 从首帧继承脸、风险有限，而让推断出的在场进 m9 闸门会
  触发付费重拍，先把"补在场"做对、把闸门口径留给人工确认。

## 口型通道四次定档（2026-10-11）：分档位两条链 —— A 链 `wan2.2-s2v` / B 链 `运动片段 + videoretalk`

### 起因：用户报"卡在生成镜头视频，进不到拼接成片"

`run_20261011_164152`（cinema，`talk_mode=v2v_overlay`）盘上事实，四条全部指向同一个根因：

- `events.jsonl`：`s2v_capability_mismatch`（主通道 `wan2.2-s2v` 只吃「图片+音频」，拒收 m4 的
  运动片段）→ 换兜底 → `fal.ai HTTP 403「User is locked. Reason: Exhausted balance」`
  → `failed_fallback` ×4 → `m6_talk done clips=0, fallbacks=4`
  （这把锁此后再未解开，是 2026-11-04 移除 fal 通道的直接依据之一）；
- `cost.json`：**talk 计费 0 条** —— 用户以为在跑的 `videoretalk` **从未被调用过**，
  因为三档的 `providers.talk.default` 一直写着 `dashscope_wan22_s2v`；
- `compute_progress`：`videos = gap（missing = 4 个对白镜头）`、`compose = pending`。
  **这不是 bug 而是判据**：`talk_mode != audio_overlay` 时对白镜头的"完成"= `talk/shot_x.mp4`
  在盘（`progress.py:198-214`），而第一个 gap 之后的步骤一律 `pending`（`progress.py:241-244`）
  —— 这条规则正是 2026-10-04 为消灭"全片无口型却标 done"而立的（见上文"底层逻辑修正"）；
- i2v 侧确实在用 `wan3.0-video`（14 条），但 `pricing.yaml` 把它记 **¥0（免费额度期）**
  → 看板"累计成本 ¥30"里看不见这份运动费。

### 为什么定成"两条链"而不是继续押一条

| | A 链 `wan2.2-s2v`（economy/high） | B 链 `videoretalk`（cinema） |
|---|---|---|
| 输入 | 首帧图 + 音频 | m4 运动片段 + 音频 |
| 身份 | 从一张静帧**重发明整个镜头**（要 `_identity_drift_check` 盯着） | **只重绘嘴部**，画面不重画 → m3 参考图锁脸一路继承 |
| 分辨率 | 上限 720P → 1080P 成片的每个对白镜头都吃 `resolution_clamped`，再由 m7 cover 上去 | 官方规格「输出分辨率与帧率=输入」→ 1080×1920 原样保住 |
| 长对白 | 音频 <20s → 按句分段生成再拼（拼接点嘴型跳变风险） | 120s → 不需要分段 |
| 钱 | ¥0.5–0.9/秒，但对白镜头**不过 i2v**（省一份运动费） | ¥0.08/秒 + 1800 秒免费额度，但多一个 i2v 步骤 |
| 门槛 | 三档通用 | **要求运动片段边长 ≥640** → economy 的 480P（480×854）会被服务端拒，所以 B 链只给 high 以上 |

**`wan3.0-video` 不能当口型通道**（这条被反复误解， hence 记录）：官方 media 枚举是
`text/first_frame/last_frame/reference_image/reference_video/reference_audio/file/link`，
**没有 `driving_audio`**；`reference_audio` 的定位是"参考风格/节奏，不支持音频驱动生成"。
项目里存着真实报错原文（`tests/test_talk_fallback.py`）。它的"原生音画同步"是模型**自己**生成
配音/音效，与我们"用 m5 的 TTS 母带驱动嘴型"是反方向的需求。B 链因此是
`wan3.0-video 出运动 + videoretalk 对口型`**两段**，而不是一段。

### 改了什么

| 层 | 改动 |
|---|---|
| 定档 | `configs/profile_cinema.yaml`：`talk.default → dashscope_videoretalk` + `talk_mode → v2v_overlay`（**成对**，两行一起改）；economy/high 保持 A 链不动 |
| 底座说明 | `configs/default.yaml` 的口型段与 `talk_mode` 段重写为"两条链 + 配对判据 + 三条不成对代价" |
| 环境变量陷阱 | `.env` / `.env.example` 的 `FV3_TALK_MODE` **改为留空**（原先写死 `s2v_direct`，env > yaml 会静默盖掉档位差异 —— 本次故障的直接成因之一） |
| 前端 | `NewRunForm.vue`：新增 `TIER_TALK_PAIR` 配对表，换档自动换模式（表单默认曾是 `s2v_direct` + `cinema` = **一打开就不成对**）；不成对时红字当场说破"会先烧 i2v 再没口型"；`web/dist` 已重新构建 |
| 模块文档 | `m6_talk.py` 文档头此前仍写"二次定档：主 = fal InfiniteTalk"、"v2v_overlay（默认）"，与配置矛盾 → 改为四次定档口径 |
| 回归 | `tests/test_model_config.py`、`tests/test_fal_talk.py`（后者已随 fal 通道于 2026-11-04 删除）的 4 处"三档都是 s2v_direct"断言改为**档位感知**，并新增 cinema 侧装配断言（`DashScopeRetalkProvider` / `supports_video_input=True` / 与 `v2v_overlay` 成对）；用例改吃 `dotenv_path=none.env`，不再被开发者 .env 影响 |

### 未做（下一步）

1. **首尾帧（`last_frame`）尚未接入**：官方支持且约束已核实（提示词**必填**、首帧边长
   [240,8000]、尾帧 ≤20MB、**首尾帧宽高比必须一致**、duration 2–30 或 -1、输出 24/30fps）。
   `_submit_media` 本就按 `(type, url)` 拼装，缺的是"尾帧从哪来"：计划由 m3 每镜头额外生成
   一张「动作结束态」图（约 +¥0.25/镜）并接血缘/`is_stale`。注意首尾帧与 `reference_image`
   **互斥** → cinema 走 `wan2.7-r2v` 的角色动作镜头拿不到这项收益。
2. **B 链的嘴型质量仍需人眼定案**：`videoretalk` 在 2026-10-04 的单帧 A/B 里"确实在对口型"
   但被判"幅度小、同步感平"。本次换了素材来源（1080P、起止构图受控、脸更大），
   **有可能翻案** —— 请用 `python scripts/probe_lipsync.py sheet <run> --shot <id>` 看接片。
   自动度量仍只作记录（假阴性已被实测证伪，见"口型度量证伪与重建"）。
3. **fal 兜底等于没有**：账户 403 余额耗尽被锁。要么充值，要么把 `fallback` 摘掉，
   否则主通道每次失败都多一次无谓 403 往返。
4. **`pricing.yaml` 里 `wan3.0-video: 0.0`**：额度耗尽后真实账单会记进台账但**预估与熔断
   看不见**（`price_of` 命中 0 价键）。B 链把运动费纳入了对白镜头的成本，这个失真必须补。

## 口型五次定档（2026-10-11）：模式的名字就是通道 —— 三条链 + 一个音轨开关

用户实测结论（本轮前提）：`wan2.2-s2v` **可用**，优点是输入语音、保证语音一致，缺点是只能单人
同屏、不出动作视频；`wan3.0-video 出动作 → videoretalk 加口型`**可用**，缺点是链路太长太慢；
`wan3.0-video 直接由图片+提示词出口型+动作`**待验证**。本轮把这三条做成 UI 上的三个选项，
并实现 C 链。

### 结构改动：`core/talkmode.py` 取代"两处各写一份"

`talk_mode` 与 `providers.talk` 曾经是两份事实（一份决定语义、一份决定装配），漂一次就是
"钱花了但成片没口型"。现在映射表只有一份，且**在唯一装配口 `factory._talk_route` 里生效**：

| 模式（UI 名） | 通道 provider | 输入形态 | 对白镜头是否过 m4 | 成片音轨 |
|---|---|---|---|---|
| `s2v_direct`（wan2.2-s2v） | `dashscope_wan22_s2v` | 图片+音频 | 否 | 我们的母带 |
| `v2v_overlay`（videoretalk） | `dashscope_videoretalk` | 片段+音频 | **是** | 我们的母带 |
| `scripted_talk`（wan3.0-video） | `dashscope_wan30_talk`（新） | 图片+提示词 | 否 | **由 `voice_source` 决定** |
| `audio_overlay`（不做口型） | 无 | — | 是 | 我们的母带 |

yaml 路由降级为"形态相容时才生效的供应商覆盖"；`.env` 的 `FV3_TALK_MODEL` 仍是最高优先级的
专家级覆盖（通道自己会响亮拒绝错误输入，不是静默降级）。前端选项、单价、档位冲突全部问后端
（`GET /api/talk-modes`；`/api/cost-estimate` 新增 `talk_channel/talk_eats/tier_warning`）。

### C 链的官方规格（照抄进 `DashScopeWan30TalkProvider` 类文档，不靠记忆）

media type 枚举 `first_frame/last_frame/reference_image/reference_video/reference_audio/file/link`
——**没有 `driving_audio`**（真实 400 原文存在 `tests/test_talk_fallback.py`；这也是"wan3.0 能不能
直接对口型"曾经被误判的根源）。口型来自**提示词里的台词**，指南原文："提示词重点描述动态过程、
剧情、**台词**与运镜"，写法「角色 + 说话动词 + 冒号 + 引号内容」。
`resolution` 到 **1080P**、`ratio` 可显式 `9:16`、`duration` [2,30] 或 `-1` 智能时长、
`audio` 默认 true（"开关声音价格相同"）、`prompt_extend` 默认 true（我们显式传 false，否则服务端
改写会吞字改字）、**没有 `negative_prompt` 参数** → 负向必须写进提示词的「负向清单」段，当参数发
会被静默丢弃。

### 人物一致性与语音一致性（用户点名的两项，怎么落地）

- **人物一致性**：C 链的输入仍是 m3 的**参考图锁脸首帧**（`use_reference_keyframes` 不变），
  `_scripted_prompt` 再把 `Character.appearance` **逐字**写进提示词（与 m3/m4 同一来源）作为文本侧
  锚，并声明"全程保持与首帧相同的人物长相、服装配色与场景"。`seed` **不作为**一致性手段 ——
  官方明写"即使使用相同 seed，也不能保证每次生成结果完全一致"。产物照旧过
  `_identity_drift_check`（服装主色色相距离）与 m9 度量。
- **语音一致性**：这是 C 链唯一的真取舍，所以做成开关而不是替用户赌。
  `voice_source=master`（**当时默认，2026-10-12 已翻案为 `model`，见下一节**）：m6 落 `audio/shot_{id}_driver.wav` → m7 把成片音轨换回 m5 按
  性别分桶的 cosyvoice 母带 → 全片音色统一（"唐僧拿女声"那条红线不破），代价是嘴型对着模型自己
  的音长、贴母带后可能有零点几秒节奏偏差。
  `voice_source=model`：什么都不写（m7 的 `if driver.exists()` 自然放行）→ 嘴型与声音严格同轨，
  代价是同一角色跨镜头（每镜一次独立请求）可能换嗓子。**探单时两条各出一条对听再定默认**。
- **音字一致**：台词逐字取剧本 `DialogueLine.text`（与 m7 字幕同一来源），说话动词按
  `utils/emotion` 归一后的情绪档**确定性**映射（不搞随机修饰 —— 随机会让同一句每次表演都不同）。
- **多人同屏**：C 链**不走 `two_person_talk=overlay` 的豁免** —— 台词逐条点名后模型自己分配嘴型，
  这是三条链里唯一能做多人各自对口型的（A/B 受"单音轨驱动整幅画面"限制）。

### 改动清单

`core/talkmode.py`（新，唯一映射表）· `providers/dashscope.py`（`DashScopeWan30TalkProvider`：
`first_frame`/`last_frame`、图片硬规格检查、对 audio/video 的响亮拒绝）·
`providers/protocols.py`（新协议 `wan30_scripted_talk`，并**纠正**了原先
`wan3.0-video*→i2v_driving_audio` 这条错误映射）· `providers/factory.py`（`_talk_route`
模式解析 + 注册新通道）· `modules/m6_talk.py`（C 链分支 + `_scripted_prompt` /
`_scripted_duration` / `_apply_voice_source`；`_s2v_one` 的 `wav` 改为可选，让三条链共用同一条
重试/止损/兜底/计价实现）· `modules/m4_shots.py`（是否为对白镜头出运动片段改问映射表）·
`core/cost.py` + `pricing.yaml`（预估按**模式解析出的通道**取价，新增 `dashscope_wan30_talk` 映射）·
`core/schema.py` / `core/config.py` / `app/api.py` / `app/cli.py`（新枚举值 + `voice_source` 贯穿 +
`GET /api/talk-modes` + CLI 预飞打印通道与档位冲突）· `web`（选项由后端映射表生成、C 链音轨开关与
取舍说明、档位冲突红字；`dist` 已重建）· `tests/test_wan30_talk.py`（新增 17 例）·
`tests/test_model_config.py` / `tests/test_fal_talk.py`（把"三档都是 s2v"的策略断言改为模式感知，
并钉住"形态不相容的路由与兜底会被忽略"；后者连同 fal 通道已于 2026-11-04 删除，这条契约现由
`tests/test_model_config.py` 与 `tests/test_talk_fallback.py` 继续守着）。

回归：`360 passed`（原 343 + 新 17）· ruff · mypy · `npm run build`。

### 未做（下一步）

1. **C 链尚未真跑过一条**：需要一次探单（免费额度期内 ≈¥0），验三件事 —— 嘴型是否与它自己发的
   音同步、台词是否**逐字**没被吞改、音色性别对不对。自动度量只作记录（假阴性已被实测证伪），
   定案仍用 `scripts/probe_lipsync.py sheet`；`voice_source=model` 时对照音轨由 m6 从产物里抽。
2. **尾帧（`last_frame`）通道已支持、上游还没接**：m3 目前每镜头只产首帧。接上"动作结束态"尾帧
   即可锁定起止（官方约束：提示词必填、首尾帧宽高比必须一致、尾帧 ≤20MB）。
3. **首帧/首尾帧 与 `reference_audio` 互斥**是官方硬规定 → C 链拿不到音色克隆。想要"锁脸 +
   钉音色"只能改用参考生视频模式（`reference_image` + `reference_audio`），但那会失去"以这张图
   作第一帧"的起止锁定，属于另一条链路，需要单独定档。
4. **C 链没有兜底通道**（fal 要音频、videoretalk/kling 要视频，都不吃"纯提示词自发声"）→
   主通道失败即降级为无口型叠音，看板红幅会说出来。

## 模型选择进前端（2026-10-11）：面板点名 → 落 run_meta + 写回 .env

### 起因

`.env` 的 `FV3_TEXT_MODEL/FV3_T2I_MODEL/FV3_I2V_MODEL` 是**全局**开关，而且优先级高于
`configs/*.yaml`。本轮排查撞到的实况：三份档位表写着 wanx2.1-t2i-turbo / wan2.2-i2v-plus /
wan2.7-i2v，实际跑出来的是 qwen-image-3.0(-pro) 与 wan3.0-video —— 看 10-06、10-07 两条 run 的
`cost.json` 就能对上。用户提的要求很明确：**多数用户只用 Web 面板，不会动 `.env`**，所以面板
选的模型必须优先级最高，并且**写回 `.env`** 成为之后的默认（否则下一个任务又读回旧值）。

### 两道落地（缺一道都会"看着没生效"）

1. **落 `run_meta.json`**：`ProjectConfig.model_overrides`（能力→模型名，空＝跟随档位），
   恢复入口只有一个 —— `config.apply_run_overrides(cfg, meta)`，CLI 的 `_cfg_from_meta`
   与 API 的 `_cfg_for_run` 都调它（两条路径各写一遍就会出现"网页和命令行用不同模型"）。
   优先级：**本 run 点名 > `.env` > yaml**，所以续跑永不受后续 `.env` 变化影响。
2. **写回 `.env`**：`core/envfile.py`，非 Fake 建任务时执行（`fastvideo4 new --*-model` 同样写，
   两条路径不能各有各的默认）。

| 能力 | 可选项（目录见 `core/model_catalog.py`） | 对应环境变量 |
|---|---|---|
| text | qwen3.7-flash（**新出厂默认**）、qwen3.7-flash-2026-07-15、qwen3.7-plus、qwen3.7-plus-2026-05-26、qwen3.7-max、qwen3.7-max-2026-06-08、qwen-plus、qwen3.8-flash、qwen3.8-max、qwen3.8-max-0902、qwen3.8-27b | `FV3_TEXT_MODEL` |
| t2i | qwen-image-2.0(-pro)、qwen-image-3.0(-pro)、wan2.7-image(-pro) | `FV3_T2I_MODEL` |
| i2v | wan3.0-video、wan3.0-video-prime、wan2.7-i2v | `FV3_I2V_MODEL` |

**口型不在这里选**：通道由「口型模式」决定（`core/talkmode.py`，模式即通道）。让面板写
`FV3_TALK_MODEL` 会把模式与通道重新拆成两份事实 —— 正是本项目反复出问题的形状。

### 2026-10-17 补的三处缺口（"面板选了 A、实际跑 B"的另一种形状）

上面那套优先级本身是对的，但**显示侧各自另算了一遍**，于是显示与装配分家：

1. `api.model_choices` / `cli doctor` / `model_catalog.configured_models` 三处都硬写
   `cfg.model_for("t2i", "dashscope_t2i", …)`，而 t2i 路由早已是 `dashscope_wan27_image`
   （它读 `dashscope_t2i27` 那个键）。实测三档面板"默认"都显示 `wanx2.1-t2i-turbo/plus`
   —— 那两个只是**兜底路由**的模型，这次 run 根本不会调用它们。现在唯一来源是
   `providers.factory.model_in_effect`（与 `mm()` 同一条判据，且**不需要 API KEY**，
   没配 KEY 也显示得出来），并由 `tests/test_text2image_choice_is_one_knob.py` 逐档、
   逐个可选项与真实装配比对。
2. 档位文件不再各写一份文生图（`profile_720P/1080P` 删掉 `providers.t2i` 与
   `dashscope_t2i*`）：三档共用 `default.yaml` 那一份，差别只可能来自面板点名。
   这条有结构判据守着（直接读 yaml 正文），因为留一份在档位里，下次有人只改那一档，
   三档一致性就又变成看运气。
3. `stage --run-id` 以前只吃命令行参数 → 同一个 run 网页用 A 模型、命令行用 B 模型。
   现在复用已有 run 时按 `run_meta` 恢复（分辨率档与 fake 也一样，不一致会打印说明）。

顺带：文生图可选项**只列支持参考图的那一族**（wan2.7-image / qwen-image 系）。三档出厂都
要求「参考图锁脸」，把收不了参考图的 `wanx2.1-t2i-*` 留在下拉里就是"选得出来、后端必然
拒绝"的自相矛盾界面；它们仍会作为 `.env`/configs 的生效值显示出来，并标出"不支持参考图
→ 锁脸会失效"（`choices[].locks_face` 一位来自 `model_catalog.locks_face_capable`，
判据是协议而不是模型名清单，JS 里没有第二份）。

### `.env` 写入的安全边界（为什么单开一个模块）

`.env` 里躺着 API 密钥，所以：
- **只改这几行的值**，其余每一行（密钥、注释、空行、排版）原样保留；行尾注释连前面的空白一起
  保留；文件里没有这个变量时追加一行；**注释掉的行不替用户打开**；
- **按字节读写**（`read_text()` 会把 CRLF 归一化成 LF —— 那会让"只改一行"变成全文件 diff，
  而这个文件的 diff 恰恰最需要人眼审）；
- 临时文件 + `os.replace` 原子落盘，失败清理，不留半截；
- 返回值只含**变量名**，绝不含值或原文（不写日志、不进 HTTP 响应）；
- **写失败不阻断建任务**：run_meta 里已有精确选择，`model_env_error` 落进 meta、详情页红条提醒。

### 校验（在建任务时，不在提交 API 时）

`model_catalog.validate/protocol_error/ref_image_warning` 三道：能力是否允许、名字是否在目录内、
**t2i/i2v 的名字能否解析出协议**（provider 键同时决定端点与请求体，解析不出来就是打错端点、
必然 400 —— 这是 `.env` 换模型时代偿过的坑）。非法就 400/`BadParameter` 并列出可选清单。
另外 high/cinema 强制「参考图锁脸」，选了不支持参考图的 t2i 会在 m3 花钱前报错 → 这里先说。

### 改动清单与验证

新增 `core/model_catalog.py`、`core/envfile.py`、`tests/test_model_catalog.py`、
`tests/test_envfile.py`；`schema.ProjectConfig`（4 个新字段：model_overrides /
model_env_written / model_env_error + 已有 voice_source）、`config.apply_run_overrides`、
`api`（`GET /api/model-choices`、create_run 校验与写回）、`cli new`（`--text-model` /
`--t2i-model` / `--i2v-model`）、前端 `NewRunForm.vue`（高级折叠区，选项与"当前生效值"全问后端）、
`RunDetail.vue`（模型溯源与写回失败红条）、`configs/default.yaml`（text 出厂默认改 flash，
与 `.env` 一致，免得换台机器默认又变）、`.env.example`。

验证：`393 passed` · ruff · mypy 全绿 · `npm run build`；测试一律指向 tmp 的假 `.env`，
真实 `.env` 未被改动（已核对）。

### 未做

1. **面板选择的模型不在 `pricing.yaml` 表内时**，台账会回落到"能力默认价"（面板已用
   ⚠ 标出 `priced=false`，如 qwen-image-2.0、qwen3.7-max 等），需要回填真实单价。
2. **文本模型不做协议校验**（`dashscope_qwen` 走 OpenAI 兼容端点，名字只是路由参数）：
   选了账号未开通的名字会在调用时 `AccountGateError` 并回落 deepseek，面板无法预先知道。
3. 写回是"最后一个任务赢"：多标签页同时建任务会互相覆盖 `.env`（单机自用场景可接受），
   真要并发应当把默认值挪进数据库。

## C 链首条成片复盘（2026-10-12）：语音领先口型 0～2.2 秒 → 默认音轨改为模型原声

`run_20261011_231024`（cinema + `scripted_talk`）用户看片反馈：**口型与语音不一致，语音早于口型；
但口型与字幕一致**。三句话就把病灶锁死了：字幕与语音同源（都来自我们的 TTS 时间轴），
而嘴是模型对着**它自己**的发声画的 —— 说明成片音轨被换过，而口型没跟着换。

### 逐镜测量（嘴部运动能量 × 音频包络，取相关最大时的平移量）

| 镜头 | clip | 我们的母带 | 语音领先口型（换母带后） |
|---|---|---|---|
| shot_1_2 | 4.04s | 2.53s | +0.83s |
| shot_2_1 | 3.02s | 1.65s | +2.17s |
| shot_2_2 | 3.02s | 1.65s | +1.50s |
| shot_3_1 | 4.04s | 2.19s | +0.00s |
| shot_3_2 | 4.04s | 2.72s | +0.00s |

两个结论，都不容忍"再等等看"：

1. 偏差最大 2.2 秒，观众一定看得出来；
2. **偏移不是常数**（0 / 0.83 / 1.5 / 2.17）→ "给母带加一个固定 delay"这条路**修不好**。
   而想按镜头测出偏移再各自对齐也不可靠：这把尺子在人眼确认过同步的素材上本就会假阴性
   （见"口型度量证伪与重建"），拿它做自动对齐等于把猜测写进交付链路。

根因是**结构性的**：C 链的口型与声音都是模型生成的，二者同源；把音轨换成 TTS 母带就必然
分家。`_scripted_duration` 里那 1 秒"呼吸余量"是放大器（clip 4.04s vs 母带 2.53s，模型可以把
台词安排在窗口内的任意位置）。

### 改了什么

| 处 | 改动 |
|---|---|
| 默认值 | `DEFAULT_VOICE_SOURCE`：`master` → **`model`**（测量表就写在它上方的注释里）。同时 `AppConfig` 字段、`schema.ProjectConfig`、`api.RunCreate`、`configs/default.yaml`、`profile_cinema.yaml`、前端表单初始值一起翻，避免"五处默认值各说各话"这个老毛病 |
| 事件与提示 | `master` 分支的 `talk_audio_source_master` 事件写明实测代价；`tier_conflict(scripted_talk, …, voice_source=master)` 直接说"嘴不上，要音色统一请改用 videoretalk"，前端建任务时就看得见 |
| 字幕时间轴 | `m7.build_srt` 新增 `model_audio_shots`：模型原声的镜头**不再按 TTS 时长排字幕**（那是另一条音轨的节奏），改为把镜头窗口按**台词字数比例**分配 —— 否则修好声画又留下"字幕跟着旧节奏"的第二层错位。判据用 `cfg.talk_mode/cfg.voice_source`，不用"driver.wav 不存在"猜（A/B 链偶发混音失败时也会没文件，那时音轨仍是母带） |
| 音色缓解 | `_timbre_anchor`：按 `Character.gender/age_band` 给每个角色一句**固定**音色描述写进提示词（确定性，不随机修饰）。是缓解不是保证 —— 官方 `first_frame/last_frame` 与 `reference_audio` 互斥，锁脸就不能克隆音色 |
| 零成本补救 | `scripts/recompose_final.py`：C 链 + model 时**跳过 driver.wav 补建**（它原来会为任何缺 driver 的口型镜头补一份，正好把补救动作抵消）；同时按 meta 恢复 `voice_source` 与 run 级模型选择 |

### 已验证

在临时副本上按"改 `run_meta.voice_source=model` → 删 5 个 `shot_*_driver.wav` →
`recompose_final.py --write`"跑通：这一次合成**没有** `talk_audio_replaced` 事件（= 保留模型原声），
字幕从"1.0+1.2 秒串排"变成铺满 4.04s 窗口（例：`05,299 --> 08,890`）。**零 API 调用**，
旧成片自动备份为 `final_prev_<时间戳>.mp4`。

回归：`400 passed`（新增 4 例：默认必须是 model、master 口径要在冲突提示里说破、
音色锚确定性、字幕两种时间轴口径不同）· ruff · mypy · `npm run build`。

### 口径定档

- 要「嘴 = 听到的声音」→ C 链（模型原声）。这是 C 链唯一结构正确的配对。
- 要「全片音色统一」**且**「嘴型对着这条音色」→ **B 链 `videoretalk`**：它先出运动片段、
  再对着我们的母带重画嘴，声/嘴/字幕三者同源。代价是链路长、慢。
- C 链 + `master` 只留作对比试验：音色统一了，但嘴必然不上。

## wan3.0 提示词对账（2026-11-14）：编号本来就对，问题全在编号之外

对着官方《万相3.0视频生成Prompt指南》逐条盘了一遍**实际发出去**的提示词（取证对象
`output/run_20261105_105642`：一场 7 人的戏被预算线拆成 5 段）。结论：`图N / 音频N`
的写法与编号锁步是合规的（`plan_inputs` 先解析盘上实况、再由存活名单现算编号，预览与
实发同一份实现，`test_wan30_reference_contract` 逐位钉死），要改的是另外五件事。

### 改了什么

| 项 | 改动 |
|---|---|
| 外貌栏只取描述 | 新判据 `core.prompts.visual_anchor()`：按分句剔除祈使句。`外貌` 一栏同时是 m2 定妆照的**重绘指令**（"去掉右下角水印，纯白色背景"在那里是对的），而照抄进 wan3.0 就是命令它给角色配一块白布景 —— 实测每段重复 2-4 遍。四条链路（m3 首帧 / m4_scene 场景 / m4_shots r2v / m6 口型）**共用这一处判据**，各剥各的必然分叉 |
| 描述被剥空要说出来 | 新事件 `look_anchor_empty`（带角色清单 + "请到角色页改成真正的外貌描述"），并落进 `clips/scene_*.json` 的 `look_instruction_only`。脸有 `图N` 兜着，但静默少一句描述只能让人猜 |
| 立绘名单按**本段**算 | `scenegroup._split_oversized` 改为用 `effective_cast` 逐段重算名单（判据与 m3 首帧同一份，只入画不说话的人照样拿到参考图）。以前各段继承整场名单：5 段全发 7 张脸，而各段真正出画的是 2/5/4/4/5 人 —— 发一张没在任何分镜里指派过位置的脸，模型就自己安排他走进画面（官方把"不要多余人物"列进常见负向正是为此） |
| 布景在 10 张里有名额 | `plan_inputs` 先给场景图留 1 席再排立绘。旧裁法是立绘先占满、场景图拿余数，于是 ≥10 人的那场戏布景参考整张被挤掉：模型按地名现画一间屋子，与同场其它段落必然换布景。被裁的角色进 `dropped_images` 留痕 |
| 分镜不许截断点名 | `画面中人物` 去掉 `[:4]` / `[:3]` 的截断：第 5 个人的立绘照样发在 `图N` 里，却没在任何地方说过他在哪 |
| 长镜头显式声明 | 一组只有一个镜头 → 官方原话「生成单镜头（一镜到底）」；单镜时长 > 官方建议的 5 秒（语音预算会把台词长的镜头抬到 8-11 秒）→ 该分镜尾部补「同一个连续镜头，不要在中途换机位或插入新镜头」。不写这句的后果直接打到字幕：模型自插剪辑点，而 m7 是按 `windows` 的时间窗烧字幕的 |
| 官方关键词落地 | `口型同步 / Lip sync.`、`无台词 / No dialogue.` 用指南给的原话（散文描述语义没错，但埋在长段落里等于没说；不提"无台词"，模型会给空镜配一句我们字幕里没有的旁白） |
| 音色锚只写说话人 | 【音色】文字锚从"全组人物"收窄到"本段开口的人"。实测 scene_1p3 只发了 3 段 `音频N`，文字却描述了 4 个人的嗓子 |
| 两条结构级负向 | `NO_UNSPECITED_PEOPLE` / `NO_EXTRA_CUTS` 由代码固定追加，**不依赖** 可被用户清空的 `cfg.negative_prompt`；前者只在参考形态说（首尾帧形态收不到参考素材，提它等于让模型找一张不存在的图 —— 那条不变量由 `test_first_last_mode_never_mentions_reference_assets` 守着） |

### 验证

- 752 passed（新增 9 例：拆段名单按段算、布景占席、指令绝迹于四条链路、单镜头/长镜头
  声明、口型与无台词关键词、音色锚只覆盖说话人、点名不截断、结构级负向不随配置清空）。
- 拿那次出问题的 run 重新预览核对：5 段的名单从"每段 7 张"变成 2/5/4/4/5 张，
  `纯白色背景 / 去掉图片中右下方 / 保持角色外貌和服饰不变` 在三份提示词里全部为 0，
  `生成单镜头` 只出现在那唯一一个 11 秒单镜头组（scene_1p5），形态判定**一段都没翻转**
  （都有对白 → 规则1 参考生成），`look_anchor_empty` 对 7 个角色全部触发。

### 没做

- **角色卡仍是"一栏两用"**：面板里 `外貌` 既给定妆照重画当指令、又给视频当描述，
  `visual_anchor` 只是在消费侧兜住。真正的解法是拆成两个字段（"外貌描述" + "重绘要求"），
  那要动 schema / `script_text` 文本协议 / 角色页 UI 三处，属产品决定，不在本轮。
- **面板上"从这一段参考里去掉"对自动名单仍然无效**：`_ordered_refs` 把 `group.characters`
  追加在人工名单之后（那是"加了没反应"那次事故的修法），所以删掉一个自动选中的人会被
  补回来。收窄名单让它更显眼，但没有改变这个语义 —— 要能删，得给 ov 加"排除名单"。
- `视频N` 一类能力（运镜/动作/风格参考、把上一段当参考视频来接续）仍未接入。

## 场景图重画改走 image2image（2026-11-14）：和定妆照同一条语义

第 4 步复盘时的现象：把场景图的提示词改掉，界面点「▶ 生成」什么也没发生（API 直接 409
`已有场景图`），而角色图早就改成"以现有图为参考重画"了。两条路从此分叉，且分叉的方向
对场景图**更不利**：

- 场景图不是独立产物，它是场景片段 `reference_image` 里的**布景依据**，`m4_scene` 在
  提示词里明写"场景的空间结构、陈设与光线以背景参考图为准"；
- 旧逻辑每次重画都 text2image = 每次凭空换一间屋子。一场戏超过预算线被拆成
  `scene_1p1…p5` 时，各段共用同一个 `scene_ids`（"一场戏一张景"），却可能拿到
  五间互不相同的屋子 —— 这个分裂在下游没有任何一处能补救；
- 而"点了没反应"正是最需要重画的场合：用户改提示词的目的通常是"同一个地方，换个
  时辰/换种光线"。

### 改了什么

| 项 | 改动 |
|---|---|
| m2 场景分支 | `_scene_anchor()` + `_space_identity_clause()`（对齐 `_portrait_anchor`/`_identity_clause`）：盘上有图 → `ref_image` 走 image2image，条件语料只进本次请求、不进 meta、不进界面可编辑的那段提示词；没图 → 照旧 text2image |
| 点名 = 重画 | 场景循环补上 `explicit = only is not None and sid in only` → `_reuse(force=explicit)`。整批「开始生成」不受影响（`only` 只含缺失/标脏项，未动的照旧复用，人工上传的绝不覆盖）；`cli asset-gen --id` 与面板「▶」现在真起活 |
| 上限/预算 | **本次不新增任何配置项**。m2 侧的闸门只有预算那条（`pause.stop_for_budget(node="m2_assets", unit=sid)`，到线停下问人）；`MAX_REF_IMAGES=10` 是 wan3.0 每次场景片段请求的素材上限、由 `m4_scene` 给场景图留名额，与"这张背景图怎么画"无关。（第一版文档在这里写过一句不存在的关系，别照着它找键名） |
| 留痕 | 新事件 `scene_image_redraw`（触发条件与角色侧 `portrait_redraw` **逐字对齐**：`explicit and anchor is not None`，带 `mode`/`anchor=uploaded|generated`；降级不吃参考图时也记这条，mode=text2image，否则"点名重画过哪些格子"在事件流里没痕迹）、`ref_condition_dropped`（带 `scene=` 字段）、台账 meta 加 `gen_mode`/`provider`/`model`/`seed` |
| API | `POST /scenes/{id}/generate` 去掉 409；docstring 里那句"理由同角色图"本来就过期了 |
| 面板 | 场景卡片按钮随状态显示「▶ 生成 / ▶ 重画（参考现有图）」+ 花钱与可恢复的 title；保存提示词后的提示指向这张卡自己的按钮；`genAsset` 里"场景图故意不重画"那段注释换成这条决定的来龙去脉 |

一条实现细节写进注释：`ref_image` 与 `dest` 是同一个路径。不冲突的原因是
`_gen_with_retry` 先把旧图复制成 `.orig`，而 provider 在**提交前**就 `upload_local_file`
把参考图读走（`DashScopeWan27ImageProvider.generate:973`），落盘在 `_download`（:1003）
里发生在最后。定妆照那条同理，只是此前没人写下来。

### 与旧决定的冲突，和处理方式

前端注释里留着一条**反面决定**："背景重画要的就是换构图，拿旧背景当参考等于把构图钉死"。
这句在它自己的前提下没错，但它把"换构图"和"换布景"混成一件事：条件语料里明确把
**光线、时段、氛围、构图与绘画风格**划给"按描述重画"，锁的只是空间结构/陈设/材质/透视。
真想要一间全新的屋子有明确出口 —— 先删这张图再点生成（删除后盘上无图 → text2image）。
界面 title 里就把这个出口写给用户。

### 验证

`757 passed`（新增 5 例：首画 text2image、脏图以旧图为空间参考、供应商不吃参考图时
记可见事件、上传的背景只在点名时重画且 `.orig` 留底、API 已有图时返回 202）· ruff ·
mypy · `npm run build`。

### 没做

- **背景图的"改了提示词但未重画"标记**：角色卡有 `dirtyChar`（描述 ≠ 生成时记录的
  `meta.appearance` 就亮黄字），场景侧要等价需要把生成时用的那段提示词存进 meta
  并在看板 payload 里比一次。本轮只把 `gen_mode/provider/model/seed` 记进 meta，
  比对没做 —— 不影响正确性，但少了个提醒。
- 场景图 best-of-N：`m2_scene_best_of_n` 在 config 里有定义，但全项目无人读取，
  场景侧仍是单张直出（角色侧 `asset_candidates`>1 会走 `_gen_best_char` 并同样吃参考图，
  那条路场景没有）。
- **场景图没有确定性种子**：角色侧靠 `_char_seed(…, take)` 让续跑不跳变、并靠
  `takes.json` 保证"删除→重生成"不是同一张脸。场景侧 `meta["seed"]` 恒为 None（如实记的）。
  想补必须**两件一起补**：只加种子不加 take，会让用户删掉一间屋子后重画又拿回同一间
  —— 表现就是"删除没生效"，正是角色侧当年建 take 计数要避开的那个坑。
- 一致性闸门目前**不对场景图打分**。

## 场景视频面板的场景图不刷新（2026-11-15）：不是血缘，是 URL

用户报：场景图更新之后，场景视频单元里那张背景还是老的。先把两半分开查：

- **血缘那一半本来就是好的**：m2 场景图重画后调 `record_regeneration("assets/scene_{sid}.png", …)`
  → `mark_stale(dependents_of(...))`（`core/storage.py:252-261`）。在 run_20261105_105642 的
  `lineage.json` 里核对过：5 个片段条目全部把 `assets/scene_scene_1.png` 列为上游，
  换图后它们确实会被标脏、进"待重做"。所以"要不要重出"的信号没问题。
- **坏在显示**：看板走 `_artifact()`（URL 带 `?v=` → 强制重新拉取，docstring 里就写着
  "换定妆照后路径不变，浏览器会拿缓存的旧图"），而 `_scene_groups_payload` 里 **6 处**
  走的是裸 `_url()`：角色立绘、落选候选、**场景图**、片段本身、首帧、尾帧。文件被覆盖后
  路径一字不变 → 浏览器直接端出缓存里那张旧背景，看上去就是"没有自动更新"。
  面板与看板读的是同一批文件，只是一个带戳一个不带 —— 于是同一个 run 里"场景图页是新的、
  场景视频页是旧的"。

### 改了什么

| 项 | 改动 |
|---|---|
| 版本戳 | 场景视频 payload 的 6 处、`生成首尾帧` 的返回值、看板的候选列表、上传响应的 `url`，全部改走 `_artifact()`（存在才给 URL，顺带吃掉几处重复的 `is_file()` 判断） |
| 戳的精度 | `_artifact` 的 `v` 从**秒级 mtime** 换成 `st_mtime_ns`。一秒内替换两次是真实序：重画完立刻「↩ 恢复」、连续 ✔ 改选 —— 秒级戳会算出同一个 `v`，浏览器照旧端出旧图，而这正是最难复现也最不会想到去查缓存的那类故障 |
| 顺手修一个既有 bug | 候选立绘的键解析。生成端写 `_cand_char_{cid}_t{take}_{cand}.png`，而 **cid 自己就带下划线**（真实 run 是 `char_1`）；以前 `rsplit("_", 1)` 只切末段 → `char_1_t0_0` 解析成 `char_1_t0`，对不上任何角色，**场景视频面板的候选图列表恒空**（"✔ 设为定妆照"那一格根本出不来）。改成按生成端的格式用正则锚定尾部两段数字 |

前端不需要改：`SceneClips` 是 `onMounted(load)`，而它的容器是 `v-if="tab === 'shots'"`
（切页即重挂载重拉）；`RunDetail:183` 在任务在跑时每 3 秒轮询。以前切回来拿到新 payload
也没用 —— 里面的图片 URL 和上次一模一样，浏览器不会再去要。

### 验证

`763 passed`（新增 2 例：payload 六格都带 `?v=` 且**换图后戳必然前进、路径不许变**；
候选按角色归组且 id 含下划线时不切错）· ruff · mypy · `npm run build`。
在 run_20261105_105642 的**副本**上实跑一次换图：5 个场景单元的 `scene_options` URL
全部由 `?v=1794671785126997400` 变成 `?v=1794672904364204900`，路径不变。

### 没做

- `/api/files` 仍不设 `Cache-Control`：带版本戳的 URL 本来就该被长期缓存，加了反而每次
  渲染都重拉。若以后出现"URL 变了还是旧图"，再来看这一层。
- 面板内**主动**刷新（场景图在别的页换掉、当前页不动）依旧靠切页/⟳ 刷新；没有做跨组件
  事件总线。

## 两层划分的判据定档（2026-11-15）：场景 = 一个时空，分镜 = 场景内每段 ≤25s

用户裁定两条规则，本项目的划分逻辑从此只有这一份判据（`core/scenegroup.py`）：

1. **场景 = 一段场景视频 = 一个时空**：同一个地方发生的连续剧情就是同一个场景；
2. **分镜 = 场景内每个不超过 25 秒的视频**：场景超过 25s 才切，**切段唯一的触发是时长**。

三个名字从此固定（官方文档把中间那层也叫"分镜"，混过）：

| 叫法 | 是什么 | 数据里是谁 |
|---|---|---|
| 场景 | 一个时空（同一地点 + 同一时段） | `time_space_runs()` 归并出来的一个 `scene_root` |
| 分镜 | 一段 ≤25s 的视频 = 一次 wan3.0 调用 | `SceneGroup` / `clips/scene_1p2.mp4` |
| 镜头 | 分镜内 2–5 秒的画面单元（`第N个镜头[..]`） | `Shot` |

### 改了什么

| 项 | 改动 |
|---|---|
| 场景归并 | 新增 `scenegroup.time_space_runs()`：相邻且 `(location, time_of_day)` 相同的剧本 scene 合成一个场景。**只合并相邻的**（隔着别的时空回到同一地点是叙事回访，合并等于重排时间线）；**时段也必须相同**（街道·日 与 街道·夜 是两次布光） |
| 切段触发 | `_split_oversized` 删掉 `shot_count > MAX_SHOTS_PER_CLIP` 这条触发：镜头再多，25 秒以内就仍是一段。那条线只留在 `note` 里提醒（官方综合示例是 15 秒 4 个镜头）。理由：按镜数切会把一段还没说完的对话从中间劈开 |
| 预估同源 | `voice_budget.budget()` 改为按 `time_space_runs` 走：分镜数归因到**场景**（同一地点被写成两个 10s 的 scene 时报 1 段而不是 2 段），"场景末镜留白"也按场景而不是剧本 scene 判；逐镜的 `ShotBudget.scene_id` 仍记各自的剧本 scene（告警归因不许糊） |
| 一张景 | `m4_scene._ordered_refs`：归并场景的 `scene_ids` 有多个 id 时**只发一张**布景参考（人工点名要哪几张除外）。塞两张是同时踩两个坑：占满官方 10 张名额（挤掉人物立绘），又给模型两份互不完全一致的"同一间屋子"证据 |
| 归属可见 | `SceneGroup.segment_no/segment_total/scene_root` + payload 的 `scene_no` + 面板卡片「场景1 · 分镜 2/4」与 `sceneLabel("scene_1p2") → 场景1 · 分镜2`。**这是归并的前置条件**：当初撤掉合并的理由就是"scene_2 的镜头挂在 scene_1 下面，用户以为数据错了"，那个顾虑现在由标签承担，而不是靠顺着剧本的错误分场 |
| 规则①的执行 | 新增 `time_space_problems()`：一个 scene 的镜头写了位移动词 + 新空间名词（"走进…市场"）→ 判"这一镜已离开本场"。挂进 m1 已有的**结构违规退回回路**（与"单句台词超长"同一条路）；重试用尽仍违规 → 登记降级 `scene_leaves_location`。**只报警、不自动改场** |
| 编剧契约 | `screenwriter.v1.md` 规则 2 重写：删掉"场景内镜头数 2-6 个 / 场景总时长 ≤28 秒 / 超过就改成两个假时空"这三条（那是为了迁就单次生成上限而扭曲剧情，现在系统自己切分镜）；补上"人物走动换地方算换地点，必须开新 scene，因为一个场景只有一张布景参考图"与"一场戏长就写**更多镜头**，不是把镜头写长" |

### 为什么报警而不自动改场

`scene.location` 是那张布景参考图的**唯一来源**。run_20261105_105642 那份标着"凌霄宝殿
（现代办公室风）"的 scene 里写着"被一脚踹出南天门，摔在繁华的都市街头"和"走进人才市场"
—— 5 个分镜于是全部拿办公室的空景当布景参考去画街头，提示词里还同时写着两个地点，
而这件事在盘上、看板上、事件流里当时**一处都没有说出来**。

自动改场的代价：误判一次 = 多画一张布景图 + 多一次生成调用（¥6–36）+ 剧情被劈开。
误报一句提示的代价是零。所以先退回让模型自己改，改不动就登记降级交人工。

判据第一版只查空间名词，立刻误报"小红坐在窗边"（人还在咖啡馆里），并把 m1 的退回重试
白白触发一轮 —— 现在要求**位移动词与新空间名词同时命中**，且名词已在本场地点里就不算
离场（"都市街头"这场戏里写"街头"是正常的）。回归写在
`test_sitting_by_a_window_is_not_changing_scenes`。

### 验证

`765 passed`（+6 例：相邻同时空归并 / 换地点换时段不合并 / 不相邻不合并 / 归并场景只发
一张景 / 镜数不再参与切段 / 预估与切段判据同源 / 离场报警与误报回归 / m1 报警→降级）·
ruff · mypy · `npm run build`。真实 run 核对：run_20261105_105642 → 1 个场景切成 5 个分镜
（17/21/25/24/11s，每个 ≤25s，时间窗各自从 0 起算），`scene_leaves_location` 命中
shot_1_4「踹出…街头」与 shot_1_13「走进…市场」两条，假剧本 0 命中。

### 没做

- **镜头级地点字段 `Shot.location`**：规则①现在只能靠"位移动词×名词"的文本线索，
  因为数据结构上"这一镜发生在哪"只能等于"它所在 scene 的 location"。真正的解法是给
  镜头一个可选地点字段（schema + 草稿协议 `地点：` 行 + `time_space_runs` 按它切场景 +
  m1 输出契约）。那是**改 m1 与剧本编辑器协议**的独立一步，本轮没做。
- **m2 仍按剧本 scene 各画一张布景图**：一个时空被 LLM 写成 N 个 scene 时会多画 N-1 张
  ≈¥0.2 而只有一张被用上（发送侧已经只取一张）。要省就在 m2 里按 `time_space_runs`
  跳过被归并的 scene —— 那是花钱路径的行为改变，且会让「场景图」页少一张卡，留给下一步。
- 跨分镜的连续性仍只有"同一张布景参考 + 同一条风格锚"，官方两条串联路（首尾帧续接 /
  视频延长）没接入。

## 片头/片尾标题卡自适应排版（2026-11-15）：字距 → 换行 → 字号，顺序是定的

用户报：成片里的视频 title 字号过大、不随窗口调整，完整标题显示不出来。

根因不在"字号算大了"，而在**根本没量过文字宽度**：`make_title_card` 的字号是
`int(画布高 × 0.07)` 写死的，首行还额外加 `字号 × 0.18` 的字距，全链路没有一处和画布宽度
比过。实测 run_20261105_105642 的片名「西游牛马记-第1集」在 720×1280 上排出来是
**841px 宽**（画布只有 720）→ 居中绘制后左右各被切掉约 61px，正是"显示不完整"。

### 自动缩字号还是自动换行？—— 两个都要，但让步顺序固定

`utils/image.fit_text_block()` 按 **字距 → 行数 → 字号** 三级让步，只有前一级让完才轮到下一级：

1. **字距第一个牺牲**（0.18 → 0.09 → 0）：它对可读性影响最小，而 9 个字的光字距就多占
   1.5 个字宽 —— 溢出有一半责任在它。
2. **换行第二**：行数由**像素宽度**决定（上限 3 行 / 副标题 2 行），换行能保住大字号的观感。
3. **缩字号最后**，且有下限（主标题 3.8% 画布高）：一路缩字号会把 20 字的片名缩成看不清的小字。
4. 到下限仍塞不进理想行数 → **不裁字**，把行数放开并如实报 `overflow=True`，由 m7 落
   `title_card_overflow` 事件说清楚。旧版这时候是直接画出界，谁也不知道。

只做其中一件事都不成立：只缩字号 → 长片名看不清；只换行又不量宽度 → 一行三字换七行，
整块冲出画面中线，比出界还难看。判据全部是**画布比例**，所以 480P/720P/1080P、竖屏 9:16
与横屏 16:9 用的是同一套（不是各写一份常量）。

### 断行按排版事实，不按字数等分

第一版按"总字数 ÷ 行数"等分切行，产出三个肉眼可见的错版，现在由 `_units()` +
`_wrap_units()`（浏览器 word-wrap 的做法：按像素宽度贪心断行 + 断点回退到最近可断处 +
优先落在标点之后）一起堵住：

| 错版 | 规则 |
|---|---|
| `西游牛马 / 记-第1集` | 收尾标点与连接号不许开局（`_NO_LINE_HEAD`） |
| `加班风波（ / 上）` | 开括号/开引号不许收尾（`_NO_LINE_TAIL`，与上一条成对才管用） |
| `API / 密钥泄漏排查 / …`、`师徒四人法 / 力尽失` | 英文数字连续串是不可分单元；断点先在标点/空格上找，等长让位给语义 |

### 另一条兜底：梗概不是片名

旧写法 `script.title or script.base_info.topic` —— 剧本没填片名时，那 130 字的剧情
**梗概**会被整段画上片头卡（自适应也救不了这种输入，它该被挡在门口）。新增
`m7_edit.card_title()`：片名 → 梗概第一句（≤24 字）→ 空（空就干脆不出标题卡）。

### 验证

`844 passed`（新增 `tests/test_title_card_fit.py` 79 例：5 种画幅 × 7 种片名 **不出界**、
**一个字符都不许多/少**、断行两条禁令、短标题保住大字号、`card_title` 三级兜底）。
另外做了**像素级**端到端核对：真正渲染出的 PNG 上量墨迹的最左/最右列，
720×1280 / 480×854 / 1280×720 三档左右留白都 ≥ 6% 画布宽（旧版是负的）。

## 角色语音（设置角色语音：录一段 → 该角色的 音频N）（2026-11-16）

用户裁定：`角色图` 单元里每个角色一颗「🎙 按住说话」，录下的声音就是**这个角色在成片里的嗓子**；
录了的人按录音生成语音，没录的人仍由模型自动生成。官方抓手是 wan3.0 的
`reference_audio` + 提示词「音色参考音频N」（指南原文：*"音色克隆：追加 音色参考 音频N，
只需写一次即对该角色的全部台词生效"*）。

### 为什么原来"锁不住我要的那副嗓子"

`core/voiceref.py` 早就会发 `音频N`，但样本**只能从 m5 的 TTS 母带里切** ——
那锁住的是"机造音色跨场景不变"，锁不住"这人就该是这个声音"（用户想给主角配自己
朋友/自己/CV 的嗓子，界面上一个入口都没有）。

### 三处一致才叫"录了音"（断了任何一处都是"录了但没生效"）

| 层 | 落点 | 判据 |
|---|---|---|
| 录入 | `PUT /api/runs/{id}/characters/{cid}/voice`（裸二进制，与图片上传同形状）：按钮「🎙 按住说话」长按录、松手发；旁边「⬆ 语音文件」是同一条端点的兜底（桌面没麦克风 / 手机录的更好那段） | 转 **16k 单声道 wav**、截 ≤15s，落 `audio/voice_{cid}.wav` + 写 `uploads.json` 台账 |
| 取材 | `core/voiceref.build_voice_refs` | **用户录音 > TTS 母带**；官方 5 段预算不够时先保住录过音的人（`sorted` 稳定排序，两组内部仍按台词顺序） |
| 发送 | `m4_scene.scene_prompt` | 有样本 → 「X 的音色参考音频N」；没样本 → 新增一句「Y 没有音色参考样本，声音由模型自动生成…不要套用上面任何一段 音频N 的音色」 |

两处不是顺手的决定，是各自的坑：

- **为什么不回落到 TTS 母带**（录音存在但转样本失败 / 短于 0.8s）：那等于静默把用户指定的
  嗓子换成机造的，表现是"我明明录了，成片里却不是这个声音"，比这一段干脆没有音色参考更难归因。
  现在这条路进 `skipped` 台账，原话带上下一步（"请到角色页重录一段更长的语音"）。
- **为什么提示词要写"由模型自动生成"那一半**：官方向导"写不到的板块直接跳过"在音色上不安全 ——
  同一段里既给了 A 的真人录音、又对 B 一字不提，模型常把 B 也往那段样本上靠（两个人一个嗓子）。

### 花钱的边界（照本项目既有口径，不新造规则）

换/删语音 = 换/删这个角色的嗓子来源 → 沿血缘作废**消费过旧音色样本**的场景片段
（`audio/voice_{cid}.wav → audio/_voiceref_{cid}.wav → clips/scene_*.mp4 → final`），
与换定妆照同一条规则；界面在覆盖/删除前确认并写明"重做要花钱，不点「开始生成」就不重做"。
`uploads.json` 里留了台账，所以改剧本触发的全量 stale **不会**把人工录音标成待重做（与人工上传的图同保护）。

### 已知边界（如实说明）

- 角色语音作用于**场景级生成**（`reference_audio`，本项目主干；`talk_mode` 恒为
  `scripted_talk`，见 `configs/default.yaml`）。逐镜头口型兜底链路本来就不发音色样本，
  不受本次改动影响 —— 也就是说它不会出现"录了却没生效"的第三种状态：那条路上根本没有 `音频N`。
- 官方硬预算没变：`reference_audio` **≤5 段且总 ≤15 秒**。所以 6 个以上角色**都**录音时，
  仍然只有 5 个人拿到名额（被挤掉的一律是"没录音"的那批；若全都录了，则按台词顺序截尾并落台账）。
- 录音只定**音色**，不定内容：成片里角色说的仍是剧本台词（官方"音色参考"就是这个语义）。
- 麦克风是强能力：只在 `http://127.0.0.1` / `https` 下可用，前端在这两种上下文之外直接说清楚，
  不等浏览器报一个含糊的 `NotAllowedError`。

### 验证

新增 `tests/test_character_voice.py` 16 例：容器统一（44.1k 立体声 → 16k 单声道）、超预算截断、
过短拒收且不留半截文件、录音优先于母带、5 段预算先给录过音的人、短录音"说明原因 + 下一步"、
提示词两类角色各有说法（含"全员有样本时不多写一句"与"首尾帧形态不提音色来源"两条对照）、
API 三条实况（board 的 `voice` 字段、换语音作废下游、删语音连派生样本一起删并 404）。
外加 `tests/test_wan30_reference_contract.py` 一条**端到端**用例：真正发出去的 body 里
`reference_audio` 只有那段来自录音的样本、`audio/_voiceref_c1.wav` 的血缘上游是
`audio/voice_c1.wav`、提示词同时出现「八戒的音色参考音频1」与「女王没有音色参考样本…由模型自动生成」。

CI（2026-11-17）：`ruff check .` ✔ All checks passed · `mypy fastvideo4` ✔（87 个源文件）·
`pytest -m "not api"` ✔ **867 passed, 2 skipped**（含本轮新增 17 例）· `npm run build` ✔（`web/dist` 已重建）。

## 角色语音的第二轮：后台自动按 wan3.0 的输入要求加工录音（2026-11-17）

用户报：`run_20261117_174928` 录了两个角色的语音，成片里两人音色却都不像录的那段。
先证明链路是通的（盘上记录逐环对得上），再把"能自动做的"全部挪进后台。

### 链路证据（不是"没生效"，是"生效得不够好"）

```
lineage  audio/_voiceref_char_1.wav <= audio/voice_char_1.wav     ← 样本确实从录音切的
         audio/_voiceref_char_7.wav <= audio/voice_char_7.wav
clips/scene_1p1.json  ref_audios: 音频1=char_1(录音) 音频2=char_2(配音派生)
clips/scene_1p5.json  ref_audios: 音频1=char_3(配音派生) 音频2=char_7(录音)
```

基频对照（本地 ffmpeg 量的，不花钱）：

| 角色 | 样本来源 | 样本 F0 | 成片该段 F0 |
|---|---|---|---|
| 玉帝 | 用户录音 | 157 Hz | 203 Hz |
| 嫦娥 | 用户录音 | 195 Hz | 222 Hz |
| 太白金星 | edge-tts 母带 | 136 Hz | 168 Hz |
| 唐僧 | edge-tts 母带 | 163 Hz | 115 Hz |

**没录音、用机器母带锁的两位偏得一样多**（唐僧 -48Hz）。所以这不是"人耳与模型感知不同"，
也不是录音本身没用 —— `reference_audio` 在 wan3.0 里是**条件信号而非声纹克隆**，
而我们当时把那个条件给弱了。

### 后台自动加工（v2，`VOICE_PREP_VERSION`）

| 以前 | 现在（全自动，前端只管录） |
|---|---|
| 每人硬顶 4 秒（官方允许 ≤5 段总 ≤15 秒 → 两人时每人可到 7 秒） | `per = min(7s, 14.5/说话人数)`：人少用满预算，人多自动缩（4 人 3.6s、5 人 2.9s） |
| 一律**从头截**（真人开头是点麦咔哒+吸气） | `pick_voiced_window()` 按 20ms 帧能量取**语音最密**的那段；嫦娥那段头 4 秒只有 67 个有声帧、整段 212 个 |
| 原样收（实测两段录音峰值都是 **0 dBFS 削波**） | `clean_voice()`：16k 单声道 + `highpass=f=70` 去隆隆 + `loudnorm TP=-2.5` 限幅归一 |
| 提示词里"音色参考音频N"只在【参考素材】说一次 | 台词上逐句绑 **`X 按音频N的音色说：“…”`**（官方 音色克隆 原话），一次性的绑定在多镜头长提示词里会被稀释 |
| 有样本的人**还**照剧本性别年龄补一句"成年男声，中低音" | 有真人录音的人**不再写文字音色锚**（两条指令会打架，而文字那条模型更容易服从）；改说"严格以上面对应的 音频N（真人录音）为准" |
| 无 | 录音体检（秒数/峰值/有效语音占比/是否削波）进台账 → 界面在角色卡上直接提示"这段录爆了，离麦远点重录"；对照表标出**实际发出去的秒数** |

### 复用判据为什么必须带制备版本

`build_voice_refs` 的复用条件是"上游没变 + 长度不超预算"。规则升到 v2 后，
盘上那批 4 秒旧样本按旧判据**完全够用**（4 ≤ 7），于是新规则永远轮不到执行 ——
表现为"改了没生效"。现在多加两道：`_voiceref_meta.json` 里记 `prep` 版本，
且长度要落在"预算份额 ±0.15s"内（只管上限的话，预算变宽时不会重切加长）。
用户录音与配音派生两条路**共用同一个 `cut_sample()`**，两份实现迟早分叉。

### 仍然存在的天花板（如实写）

`reference_audio` 的遵循度有限：样本给足、指令绑定到每句台词之后，音色会**明显靠拢**，
但仍不是"同一个人"级别的克隆。要那个级别只有第二条路：CosyVoice 语音克隆先合成台词母带，
再走"台词参考音频"或 m7 叠音 —— 每句一次 TTS 费用，且口型与声画对齐要用 `voice_source` 权衡。
逐镜头口型兜底链路（首帧驱动）官方与 `reference_audio` 互斥，那条路上根本没有 `音频N`。

### 验证

`tests/test_character_voice.py` 23 例（新增 7：削波限幅与体检上报、静音开头被跳过、
预算份额给到 7s、v1 旧样本被强制重切且第二次复用不再作废、台词逐句绑定 `按音频N的音色说`、
无录音时提示词与改造前逐字一致、`plan_inputs` 的 `recorded` 名单）；
`tests/test_voice_ref_budget.py` 两条口径随本决定改写（"3 人按 4s 切"→"按预算份额切"）。
`ruff check .` ✔ · `pytest -m "not api"` ✔ 874 passed, 2 skipped · 前端 `npm run build` ✔。
`mypy fastvideo4` 报 1 处**既有**问题（`app/api.py:2506` 把 `make_provider()` 的
`Provider` 直接传给 `fill_appearances()` 的 `text: TextProvider`），与本轮改动无关，未一并改。

## CosyVoice 音色克隆（d+e）：默认关闭的一条新链路（2026-11-20）

用户裁定的优先级是硬的：**① 口型必须与对话语音对齐；② 在满足 ① 的前提下角色音色一致。**
这条排序直接把"克隆 + 叠音"判了死刑 —— 换成我们的 TTS 音轨，实测语音领先口型 0～2.2 秒
**且每镜偏移不同**（`core/talkmode.py` 的测量表），固定延迟修不齐；能修它的 B 链
（videoretalk 对着母带重画嘴）已于 2026-11-04 移除。所以本链路一个字都不碰成片音轨。

### 它做了什么（`clone_voice.enabled`，默认 false）

```
① 角色页录的语音 → 注册成 CosyVoice 音色（voice_id，run 级台账 voice_clone.json）
② m5 用该 voice_id 合成**剧本台词本身**（文本仍逐字取剧本 → 与 m7 字幕同一来源）
③ 这段"台词音频"作为 reference_audio 发给 wan3.0
   官方语义：「音频参考：提示词 + 音乐/台词/音色参考音频 → **音轨对齐参考音频**的视频」
```

优先级 1 为什么不被破坏：听到的仍是模型自己发的那条音轨，嘴也正是对着它画的。
优先级 2 拿到什么升级：从"求模型模仿一段 4 秒音色样本"变成"把这个人该怎么说这句话
直接给他听"（内容 + 音色 + 节奏都在里面）。

### 三档取材，一份预算判据（`core/voiceref.build_voice_refs`）

| 档 | 发出去的是 | 提示词写法 |
|---|---|---|
| **e** | 整段台词音频（复刻嗓子念的） | 「X 的台词与音色参考音频N（按音频N的台词内容与节奏，音轨对齐）」 |
| **d** | 用户录音的音色样本 | 「X 的音色参考音频N」+ 台词上「X 按音频N的音色说」 |
| 兜底 | 配音母带派生样本 | 同 d，来源标注不同 |

**e 装不下就退回 d，不截断台词**：官方 ≤5 段且总 ≤15 秒，一句台词 5～7 秒，5 个说话人时
每人份额只剩 2.9 秒 —— 把台词音频砍成半句正好毁掉"音轨对齐"的意义，那还不如只给音色。
三种来源共用 `audio/_voiceref_{cid}.wav` 一个落盘名，所以复用判据显式比 `kind`
（否则拿上一轮的 4 秒样本冒充这一轮的整段台词，是无声的语义错误）。

### voice_id 为什么不写进 `Character.voice_id`

那个字段是**剧本**的一部分：`m5.plan_voices` 的合法音色白名单会把复刻 id 判成非法
（不在预设池里 → 静默掉回性别分桶，表现为"开了克隆却仍是机造嗓"）、LLM 重写剧本会改掉它、
它还会随剧本版本进血缘。注册结果是运行时产物，不是创作内容，所以待在 `voice_clone.json` 里。

### 开关为什么做成三层且默认关

`configs/*.yaml` 的 `generation.clone_voice` → `.env` 的 `FV3_CLONE_VOICE_ENABLED` →
run 级勾选（面板"模型选择"里那一格，落 `run_meta.json`）。恢复只有一份实现
（`apply_run_overrides`），CLI 与 API 共用 —— 抄第二份就会出现"网页开着克隆、命令行没开"
而两者交替写同一个 run。关掉它改一行 `false` 即可，不需要回滚代码。

### 实测到的账号事实（只读探测，零成本）

`scripts/probe_voice_clone.py` 跑通：`list_voices` **成功返回 0 条** → 这把 KEY 有音色注册
权限、接口可达（此前担心的"套餐 KEY 打公共云 401"没有发生）。
真实注册（`--enroll`）需要在本机确认后才执行——它会在账号里建资源，且要回答两个仍未证实的
问题：`oss://` 临时 URL 能不能被注册接口吃下（SDK 的 VoiceEnrollmentService **不发**
`X-DashScope-OssResourceResolve` 头，inspect 实测）、以及参考音频时长下限
（文档摘要说 10～20 秒，而现有录音是 5.2 / 8.9 秒、落盘上限 15 秒）。
这两条任何一条被服务端拒，链路都会**响亮失败**：台账 `status=failed` +
`degradations.json` + 事件流三处留痕，绝不静默冒充已克隆。

### 本轮被自家测试抓住的三个真实缺陷（都不是事后复盘）

1. **脱敏漏了 `oss://`**：第一版只处理 `https?://` 查询串，而实际泄漏形态恰恰是
   `oss://…?Signature=`（百炼临时上传返回的就是它）。由新加的台账断言逼出。
2. **`bool("false") is True`**：`.env` 里写 `FV3_CLONE_VOICE_ENABLED=false` 的人以为关了
   开关，实际开着 —— 判据统一走 `config._flag`。
3. **`label` 套 `label`**：外层会抢走 checkbox 的激活目标，表现是"点了下面那行说明文字，
   开关就被拨了"，而这个开关一拨会重合成台词并作废下游片段（要花钱）。

### 验证

`tests/test_clone_voice_switch.py` 8 例：三层默认关、关着零影响（不产生台账、嗓子仍是预设池）、
**开启后必须重合成**（守住"开关拨了成片没变"）、注册幂等（同一段录音只注册 1 次；重录/换模型
才重注册）、失败三处留痕且不泄漏签名、e 被选中并记 kind、e 装不下退回 d、面板 round-trip。
`ruff` ✔ · `pytest -m "not api"` ✔ **882 passed, 2 skipped** · `npm run build` ✔。
`mypy` 仅剩 1 条既有报错（`app/api.py` 的 `fill_appearances` Provider vs TextProvider）。

### 没做（如实）

- 真实注册未跑（会在账号建资源，需用户确认）→ 所以 d+e 端到端**尚未在真机上验证过**，
  离线端到端脚本是 `output/_demo_clone_chain.py`（Fake，证明接对了、不证明模型听得懂）。
- 复刻音色目前只在 m5 的台词合成里用；`voice_source=master` 那条换轨路**没有**因此开放
  （它违反优先级 ①，仍然只作为对比试验存在）。
- 一句台词只发一条参考音频（选信息量最大的那句）；多人长场景的"每句都对齐"要更多名额，
  官方上限摆在那儿，不是实现选择。

### 修掉"开了克隆却没注册"这个真 bug + 场景视频改成左口播/右画面（2026-11-22）

**用户实测到的现象**：面板开了 CosyVoice 克隆、也删片段重生成过两次，但
`events.jsonl` 里 `voiceclone` 一条都没有、`voice_clone.json` 根本不存在。

**根因不在克隆逻辑里，而在它根本没被执行**：`m5_audio` 全程只有 11-17 那一条 `done` 事件 ——
「配音」产物在盘且不 stale ⇒ `progress` 判这一步 done ⇒ m5 整步被跳过 ⇒ 注册与克隆合成
**一次都没跑**。上一轮我在 m5 里写的"音色变了就重合成"是对的，但它得先有机会被执行。
所以**改配置必须同时让受影响的产物失效**，否则"开关"只是个装饰：

- `PATCH /models` 里开关一变化 ⇒ 把 `audio/line_*.wav` 全部标 stale
  （`mark_stale` 是传递闭包 ⇒ 下游场景片段与成片一起进入待重做 ⇒ 那一步回到 gap）
- 响应里把代价说清：重合成走 TTS（按字计费，很便宜），**重出场景片段要花钱**
  （¥0.3/0.6/1.2 每秒 × 档位）

**新格「左口播 / 右画面」**（`SceneClips`）：左边按时间序列出本段用到的每条口播
（`说话人 · 时间点 · 音频条 · 台词文本 · 复刻/预设徽章`），右边是原来的视频预览。
列表由后端 `_voice_track()` 按**镜头时间窗 + 台词在镜内次序**算 —— 前端自己排一次就会
出现"列表顺序和片子里听到的顺序不一样"，那这张对照就变成误导。
存在的理由：核对"成片里这个人是不是他录音那把嗓子"必须**同屏**听两边，
分开在两页之间来回，量的就是短期记忆而不是声音。

离线端到端已串通（`output/_demo_clone_chain.py`，Fake 全链路）：
注册出 `cosyvoice-v2-fv4-…` → 台词用它合成（`voice_cloned=True`）→
**那句台词本身**作为 `reference_audio` 发出（来源种类 `line`）→
提示词出现「X 的台词与音色参考音频N（…音轨对齐）」与「不要套用上面任何一段 音频N 的音色」。

CI：`887 passed, 2 skipped`（本套件 13 例，新增"拨开关后母带必须进待重做清单"
与"voice_track 顺序/URL/两种状态如实"两条回归）· `ruff` ✔ · `npm run build` ✔。

仍未证实的（不假装）：真实账号能否完成音色注册 —— `list_voices` 通（有权限），
但 `--enroll` 需要放行一次；以及 wan3.0 对 `reference_audio` 的**遵循度**本身有多强
（上一轮量到的同输入跨调用漂移 72Hz 说明它是弱条件）。

## 产品规则确立：只有用户输入过音频，才发 `reference_audio`（2026-11-22）

用户裁定的规则：**只有用户输入了音频，才把参考音频发给 wan3.0；用户没输入任何音频，
就不要发参考音频。** 这条推翻了此前"没录音就从 m5 配音母带切一段当音色参考"的设计。

那条设计当初的理由站得住（每次 wan3.0 调用独立采样，同一角色跨场景可能换嗓子），
但代价与收益现在不对等，代价是实测到的，收益是想象出来的：

| | 实测/依据 |
|---|---|
| 名不副实 | 提示词写「X 的音色参考音频N」，参考的却是 cosyvoice 预设池里用户从没要过的一把嗓 |
| 污染实验 | `run_20261117_174928` 那两次"开/关克隆"生成**都发了 2 段** `音频N` → 根本不是"有参考 vs 无参考"的对照，前面所有关于克隆的推断都建立在被污染的样本上 |
| 白花钱 | 母带与样本进血缘后，改一句台词就会作废本来不必重做的场景片段（¥0.3–1.2/秒）|
| 收益不成立 | 同一份参考样本两次生成给出 216Hz 与 144Hz 两个音高（差约一个八度）——它想锁的那个东西本身就锁不住 |

代码位置 `core/voiceref.SEND_MASTER_DERIVED_REF = False`。这是**开发用逃生阀，面板与
`.env`/yaml 都看不见它**：一条产品规则不该做成用户可点的开关，否则等于允许用户
把自己的项目调回一个已判定不合理的状态。要复现旧行为（例如比对老 run 的音色参考效果）
改这一行即可，回归测试 `test_voice_ref_budget.py` / `test_voice_refs.py` 整模块显式
打开该路径，一条断言都没删 —— 删掉的话退回那天就没有任何东西守着它了。

四种组合实测（`output/_verify_ref_policy.py`，离线 Fake，零 API 花费）：

| 录音 | 克隆 | 发出去的 `reference_audio` | 提示词 |
|---|---|---|---|
| 无 | 关 | **一个都不发** | 只有 图N + 台词逐字 |
| 无 | 开 | **一个都不发**（没素材可克隆，与上一行等价）| 同上 |
| 有 | 关 | `_voiceref_{cid}.wav`（种类 `record`）| 「X 的音色参考音频N」|
| 有 | 开 | `_voiceref_{cid}.wav`（种类 `line` = 克隆嗓子念的**这句台词**）| 再加「音轨对齐参考音频」|

注意 m5「配音」这一步**照旧无条件执行** —— 母带仍是 m7 叠音兜底（`m7_edit.py:334`）与
m6 口型度量的对照音轨，撤掉的只是"把机造嗓当参考音频发给 wan3.0"这一步。

### CosyVoice 音色克隆：整体移除（2026-11-22）

用户实测结论：开与不开 CosyVoice 音色克隆，成片里角色的音色都不照输入的那段录音走，
功能没有实际作用 → **整条功能删除**（前端、配置、provider 注册接口、台账、探测脚本）。
同时把产品规则钉死为一条：

> **只有用户输入过角色音频，才发 `reference_audio`；没输入就一个都不发。**
> 超过 5 段沿用原有"保留 5 段"的截尾逻辑，不改。

删掉的东西（历史都在 tag `pre-voice-clone` 之后的提交里，可逐笔 revert）：
`core/voiceclone.py`、`utils/secrets.py`、`scripts/probe_voice_clone.py`、
`AppConfig.clone_voice_enabled/clone_voice_model`、`ProjectConfig.clone_voice`、
`TTSProvider.supports_voice_cloning/enroll_voice/delete_voice`、
`AudioLine.voice_cloned`、`RefPlan.line_refs`、上一轮刚加的 `SEND_MASTER_DERIVED_REF`
逃生阀（连同"母带派生"这条路径一起删——它是同一条错误决定的另一半）、
面板上两处「CosyVoice 音色克隆」勾选框、`configs/default.yaml` 与 `.env.example` 的开关。

顺带清掉的死码：`plan_inputs/generate_scene_clips/stage_scene_clips` 的 `lines` 参数
（它唯一的用途就是"从配音母带切参考音频"，那条路没了它就是死参数）；
单组重拍前那句"先跑一遍配音"（旧理由是为 音频N 备料，现在与配音无关，
留着反而会让单组重拍顺手花一次 TTS 并把别人的母带标成待重做）。

**m5「配音」这一步本身没删**：母带仍是 m7 叠音兜底与 m6 口型度量的输入。
规则只是不再让它冒充角色嗓子。

顺带修掉一个由本轮删除引出的真故障（见下）与一个测试层的假故障：

| 症状 | 根因 | 性质 |
|---|---|---|
| 「场景视频」单元整页空白 | 模板调用 `refCount(g)/lineCount(g)`，而这两个函数的替换**没匹配上**，script 里只有旧的 `clonedCount` → Vue 渲染时抛错 → 组件不画任何东西 | 真 bug。数据、接口、产物全都正常，只有前端坏 —— 排查时最容易找错方向 |
| 我重写测试时把两条原本通过的 `clip_error` 测试改坏了 | 顺手重写了与本主题无关的测试 | 教训：删功能时只动与该功能有关的东西，无关测试**原样取回** |

新增守卫 `tests/test_webui_templates.py`：静态扫描每个 `.vue`，模板里被调用的标识符必须在
`<script setup>` 里定义（无 JS 测试框架，一次正则即可）。已用反例验证它会失败：
把 `refCount` 的缺失塞回去，它立刻报出 `['lineCount','refCount']`。
选它而不是"以后小心点"的理由：这类故障构建不报错、后端 200、症状出现在**别的页面**上。

CI：`877 passed, 2 skipped` · `ruff` 干净 · `mypy` 仍只有那条既有报错
（`app/api.py` 的 `fill_appearances`：`Provider` vs `TextProvider`，与本轮无关）·
`npm run build` ✔ `index-0w3iTYcM.js`。

### 「场景视频」单元撤掉左栏参考语音，恢复单栏左对齐（2026-11-22）

用户裁定：那栏"参考语音 · 按时间顺序"不要了。删干净的范围包括前端模板、
`refCount/lineCount` 两个辅助函数、`.clipSplit/.clipLines/.vbar/...` 全部样式、
后端 `_voice_track()` 与 payload 的 `voice_track` 字段（连带只为它服务的 `_lines_cache`）、
以及克隆开关那一格遗留的 `.cloneField/.cloneSwitch/.cloneRow` 样式。

为什么连后端字段一起删而不是"前端不用了就留着"：`voice_track` 唯一的用途就是喂那栏列表；
留着它就留着一条"看着像公共数据、其实没人消费"的接口面 —— 下一次有人改 `_audio_lines`
的字段时会以为这里有消费者，从而不敢删/不敢改。规则是这轮自己定下的：**没有消费者的
代码不保留**，历史交给 git。

验证除全量测试外还跑了 `tests/test_webui_templates.py`（模板调用的标识符必须在
`<script setup>` 里定义）—— 上一轮正是这类残留把「场景视频」整页弄空白，
而它构建不报错、接口 200、数据全好，只有画面没了。

## 「按 prompt 重新生成」看不见场景改动：语义指纹漏了场景级字段（2026-11-22）

用户报：`run_20261117_174928` 只有 1 个场景，输入「优化剧本，改为多个场景：天庭办公室，
都市街头，人才市场」选了「改写已有剧本」，结果还是一个场景。

事件流给出的真相不是"模型没改"，而是**改也被判成没改**：

```
22:49:39 m1_scripting revise_check  landed=False
         reasons=['剧本内容一处都没变（只有版本号在动）—— 模型把改写当成了重新解析']
22:50:16 cli script_regen_failed    mode=revise
```

根因在 `core/script_text.script_signature`：它把镜头**拍平**比较，字段里没有
`scene_id`、`location`、`time_of_day`。所以"同样 14 个镜头、台词逐字不动、从 1 个场景
拆成 3 个不同地点的场景"在指纹上**与原文完全相等** → `revise_landed` 判空转 → 整份改写丢弃。
（已在 `tests/test_script_revise.py::test_signature_sees_scene_split_...` 里钉住：
该用例第一版我还写错了构造，只搬 `scenes[0]` 的镜头会丢掉别的场景的镜头，红得有道理。）

讽刺的地方在于：`script_signature` 自己的 docstring 写着"只含**改动会花钱**的字段"，
而场景恰恰是最贵的一层 —— 它决定 m2 画几张布景图、`group_scenes` 切几段视频、
哪些已付费片段要重做。按这条定义，场景本来就该在指纹里，是旧版漏了。

修两处（缺一不可，只修判据的话模型仍可能不改结构）：

1. `script_signature` 加 `scenes`（id/标题/地点/时段/所属镜头）与镜头的 `scene_id`；
2. `_rewrite_text_prompt` 原来只说"意见点名的必须体现"+"没点名的逐字照搬镜头顺序"，
   **从没告诉模型场景结构是可以改的**，也没给场景行的真实语法。
   现补上：格式严格 `## scene_2 · 都市街头 · 日`（与解析器 `_SCENE_RE`/渲染端一致），
   以及本项目的硬规则「一个场景 = 一个时空；镜头级没有地点字段，换地方必须新开场景行」。
   提示词里我第一版写的是 `## 场景s3：人才市场 · 日`，那是**错的格式** ——
   照它写会解析失败，用户看到的仍是"改写没落地"，所以先读了正则与渲染端再改。

用户这条 run 的即时解法（零 LLM、零花费、可验证）：改用「✎ 编辑剧本稿」，
在 14 个镜头之间插两行场景行并把镜头挪过去。已用他的真实稿子在内存里试过两种写法：

```
A 保留原镜头 id      → 3 场景 (5/6/3 镜)，解析问题：无，台词逐字未变：True
B 按场景重编号 shot_2_1 → 同上
```
（推荐 B：人好读；`m9_metrics.py:361` 按 `shot_id` 首段分组，与场景号无关，两种都安全。）

CI：`tests/test_script_revise.py` 11 passed；全量见本节末。

## 「只补缺口」：点开始生成时不重买已有片段（2026-11-23，**同日已改成默认行为，见下一节**）

用户要求：点「▶ 开始生成 · 场景视频」只生成还没有的分组，已有片段不变。

先分清两件事（原实现其实已经做到了第一件）：
- **已存在且没被标记** → 早就不会重买（`m4_scene.py:643` 的复用闸）；
- **已存在但被血缘标记待重做** → 会重买。用户要省的是这一笔。

而 stale 的含义是"上游变了，这段画面已不匹配当前剧本"。默认忽略它 = 把旧剧本的画面
剪进新成片，正是本项目反复记账的那类静默失效。所以**没有把默认行为改掉**，
而是做成一条用户主动勾选的开关 `videos_missing_only`（默认 false）：

| 层 | 位置 |
|---|---|
| 配置 | `configs/default.yaml` `generation.videos_missing_only` / `.env` `FV3_VIDEOS_MISSING_ONLY` / run_meta（面板勾选，优先级最高）|
| 恢复 | `apply_run_overrides` 一份实现，CLI 子进程与 API 同读（抄第二份就会出现"网页勾了、子进程没勾"）|
| 生成侧 | `m4_scene`：已有片段直接沿用，**每次沿用写 `scene_stale_kept` 事件 + `scene_clip_kept_stale` 降级台账，并带上"为什么被标记"** |
| 进度侧 | `progress`：这条 stale 不再把本步算作 gap —— 否则按钮永远亮着、每次点都空跑 |
| 界面 | 场景视频页首一个勾选框（含 `N 段将沿用旧片段` 计数与开启前的确认），徽章从「已作废·待重出」改成**「沿用旧片段·与当前剧本不符」** |

徽章为什么要改词：同一个 `clip_stale` 在两种模式下后果完全相反（重做 / 沿用），
写同一句话就等于在骗人。开启方向要确认、失败与取消都要回弹勾选框 ——
"界面显示开着而实跑是关"比不勾更糟。

### 用户这条 run 的实际核算（只读，未花钱）

单价取项目自己的表 `core/pricing.sheet()`：`wan3.0-video@720p` = **¥0.6/成片秒**
（该 run `run_meta.resolution_tier=720P`）。当前剧本要求 6 段、共 101s：

| 分组 | 秒 | 盘上状态 | 默认（关） | 勾选「只补缺口」 |
|---|---|---|---|---|
| `1p1` | 17 | 已有·**被标记** | 重买 | 沿用 |
| `1p2` | 12 | 已有·**被标记** | 重买 | 沿用 |
| `2p1` | 25 | 已有·有效 | **本来就不重买** | 不重买 |
| `2p2` | 24 | 缺失 | 买 | 买 |
| `2p3` | 6 | 缺失 | 买 | 买 |
| `3` | 17 | 缺失 | 买 | 买 |
| 计费合计 | | | **76s ≈ ¥45.6** | **47s ≈ ¥28.2** → 省 **¥17.4** |

对照基线必须是"今天点一次按钮实际会花多少"，不是"假设全重做"：m4 的复用闸早就
在复用没被标记的片段，`2p1` 那 25s/¥15 无论勾不勾都省不掉。第一版这里写的是
「全重做 ¥60.6 → 省 ¥32.4」，虚高近一倍 —— 省的钱只能从"当前行为"起算，
从"最坏假设"起算就是把开关推销成它做不到的事。

两段被标记的原因不同，沿用的代价也不同，这正是"要让人看见"的理由：

| 片段 | 为什么 stale | 沿用的后果 |
|---|---|---|
| `scene_1p1` | 音色参考来源变更，重切样本 | 画面与镜头集都对，只是**声音**仍是旧的 |
| `scene_1p2` | `script_edited` | 这段画面**不匹配当前剧本**，沿用等于混入旧镜头 |

（盘上的 `scene_1p5` 也带着「角色语音已更换」的标记，但它已不被当前任何分组引用，
就是个遗留文件，不参与取舍。文件名是 `clips/scene_<group_id>.mp4`，而 group_id 本身
以 `scene_` 开头，所以盘上真名是 `scene_scene_1p1.mp4` —— 核算脚本按 `scene_1p1` 去找
会一段都找不到，误报"全部缺失"。）

验证：`885 passed, 2 skipped`（新增 `tests/test_videos_missing_only.py` 7 例：默认关时行为
逐字不变、开启后 0 次提交、缺口照补、不吊 gap、三处留痕、`_flag("false")` 不当真、
面板 round-trip）· `ruff` 干净 · 模板守卫通过 · `dist` 重建。

写这批测试时我自己踩了两个坑，都是同一类："替身实现只做了差不多"——
`poll()` 返回 dict 而 `poll_until_done` 读 `.status`（要 `VideoJobStatus`），
以及手搓任务台账替身漏了 `.status/output_uri`（改用真实 `JobStore`）。
替身抄漏接口契约会让测试红成"产品 bug"，比没有测试更费时间。

## 按钮为什么是灰的：`running_info`（2026-11-23 上午）

用户报「▶ 开始生成 · 生成场景视频 是灰色的无法点击，是哪个任务在进行」。查下来
**不是故障**：`fastvideo4 step` 子进程正在跑（心跳 48 秒前刷过），全局单任务锁按要求
把按钮置灰 —— 但面板上**一个字都没说**：`/steps` 只有一个 `running: bool`。
"按钮点不动而没人告诉我为什么"和用户说的"按钮坏了"是无法区分的，这就是缺陷本身。

| 改动 | 位置 |
|---|---|
| 锁里写"是哪件事在跑" + 真正干活的 pid | `tasklock.acquire(label=…)` / 新增 `set_label()`（沿用 `heartbeat` 的判据：锁已易主就拒写） |
| 谁在跑、跑了多久、上次心跳 | `api._running_info()` → `/steps` 新增 `running_info` |
| 按钮下面一行「正在进行【X】任务」 | `StepBar.vue` |

三处是同一件事的形状问题：
- **`kind` 只有 `"step"`**，是路由粒度不是人话。而锁是 API 在 spawn **之前**建的
  （堵住连点两下烧双份钱的空窗），那一刻还算不出是哪一步 —— 所以先建锁、算出步骤后
  `set_label` 补写，子进程起来再确认一次。
- **锁里的 `pid` 是 API 进程**，不是干活的子进程（子进程走 `adopt_same_run` 只刷心跳、
  不覆写 pid）。事后查"谁把锁占了 40 分钟"原本查不到人头，故另存 `worker_pid`。
- 标签三级回落：锁里的 `label` → 本 run 进度中 `active` 那一步 → `_KIND_LABEL` 中文表。
  老锁文件（升级前的残留）没有 `label`，必须有兜底，否则渲染成【】。

前端把原来那条「任务 xxx 正在生成中（step）」**删掉了**：它和新行读同一把锁，
留着就是同一状态说两遍（`otherBusy` 仍参与按钮 `disabled` 判据，只是不再单独出文案）。
用 `--run`（生成中那个蓝）而不是 `--warn`：任务在跑不是故障。

守卫补了一条 `test_running_note_bindings_exist`。为什么原扫描不够：`_scan` 查的是
模板里的**函数调用**，漏一个会抛错、整页空白，看得见；而 `v-if="running"` 里 `running`
若不存在**不报错**，整个分支永远不画 —— 页面看着完全正常，只是少了这行解释。
（先试了通用的"根标识符"扫描，`@keyup.enter`、`v-for="v in xs"`、`v-model.number`
大量误报，只能靠白名单糊 —— 那正是本项目一直在删的"看起来在工作"的死码，故退回定向断言，
并用反证验证：临时把 `const running` 改名 → 测试变红。）

测试里也栽了一次：`test_kind_table_covers_every_kind_the_code_writes` 第一版让**本 run**
持锁去遍历 5 个 kind，结果五次全回落到同一个 active 步骤名，断言 `len(seen) == 5` 直接红。
这张表只在"别的 run 占锁"时才轮到 —— 回落顺序是被测行为，不是实现细节。

### 顺带量到的一件事

这一步 09:19:21 跑完（`step_done scene_videos`，6 段齐全、无缺口）。`1p1` / `1p2`
这次**被重做了**（旧片段留在 `clips/scene_scene_1p{1,2}.orig.mp4`），因为它们带着
「音色参考来源变更」「script_edited」的标记而开关没勾 —— 实付 29s ≈ **¥17.4**，
正是上一条里算的那笔。累计 ¥151.13 / 上限 ¥161。

`web/src/api.js` 里的 `unlockTask()` **没有任何组件调用**：人工解锁有后端端点、
有前端封装、没有入口。进程被外部杀死时锁要等心跳超时 300s 才自动判僵尸，
这段时间用户只能干等 —— 要么补一个入口（仅在心跳明显过期时出现），要么按"无消费者"删掉。

## 「只补缺口」取消开关，改成唯一行为（2026-11-23 下午）

用户裁定：**后台固定只生成盘上没有的片段，前端不许改**。于是 `videos_missing_only`
整条删掉（config 字段 / env / yaml / run_meta 恢复 / PATCH 端点 / 页首勾选框 / CSS），
`_flag()` 也跟着删——它只有这一个消费者。理由与本项目一贯一致：留一个没人能从界面
操作的旋钮，就是留第二套事实。

删完剩下的形状：

| 判据 | 现在 |
|---|---|
| `m4_scene` | `dest.exists() and skip_existing` → 沿用；**唯一例外**是 `only` 点名**且**这段被标记（卡片「↻ 重出」） |
| `progress` | `clips/scene_*` 的 stale 一律不再把本步吊成 gap（既然不会去重做，报缺口=按钮永远亮着） |
| `m7_edit` | 被标记的旧片段**照旧进成片**，并新记一条 `final_uses_stale_clips` 降级 |
| 留痕 | `scene_stale_kept` 事件 + `scene_clip_kept_stale` 台账不变；徽章从「已作废·待重做」改成 `旧片段·与剧本不符`（≤20 字） |

三处是删开关时**必须跟着改**的连带，都是同一类"两个入口对不上"：

1. **单组「生成」按钮会被无条件的跳过吞掉**。它传 `only={gid}`，卡片旁边写的就是
   "点生成重出"。所以点名 + 已标记 = 真重买；点名但**没**标记仍不重买（手滑多点一次
   不该付两次钱，后端兜底，前端的提示也还在）。
2. **compose 原来会跳过被标记的片段** —— 那是给"stale 一定会被重做"配套的。现在旧片段
   一路活到合成，跳过它等于那一整组从成片消失（用户看到的是"少了 20 秒"，比"这段是
   旧画面"糟得多）。改成照用 + 在成片这一层再记一次账，且**记在 try/except 外面**：
   写在 try 里就等于单 pass 失败走回退路径时不留痕，恰好漏在最需要它的分支。
3. **图路径的人审门彻底哑了**：它靠"标 stale → 本步变 gap → 重跑该步"实现重出。
   上面第 2 条把 gap 取消了，`_run_step_ids` 的 `state != "done"` 筛选就让节点整个跳过，
   人点的"重出这组"凭空消失（`test_gate_resume_finish_ends_and_redo_marks_group_stale`
   抓到的正是这个）。现在门里的决定显式走 `_run_step(..., redo_groups=…)` →
   `stage_scene_clips(only=…)`，并且 `force_groups` 可以越过"没有缺口"这道筛选。

> 默认值从 False 翻成 True 的代价我此前算过、也写在上一个字节的章节里：这条 run 上午
> 就是因为没勾而重做了 `1p1`/`1p2`（29s ≈ ¥17.4）。翻过来之后，同样的钱不再花，
> 换来的是"改了剧本但成片里那两段仍是旧画面"——它现在由徽章 + 两条台账 + 一句
> 「↻ 重出」的动作来兜，不再由一个默认关闭的开关来兜。

### 提示文案整体收紧（同批）

用户第二次提"太啰嗦"，并给出硬规矩：**提示 ≤20 字，没必要就别显示**。清掉 15 处
超线正文（模板可见文本，去掉注释与 `title=` 后统计），长细节一律挪进悬停：
最典型的是剧本页那条四行「上次按 prompt 重新生成没有落地…怎么办…例如…」压成
「上次改写没生效，剧本未变 / 台词加引号并点名角色与镜头号再试」，`why` 进 `title`。
另外删掉两处重复：剧本页的「已有稿子就用这个…」（与「📥 导入剧本」按钮同一状态）、
新建任务页 `<summary>` 里的"百炼 API KEY"（旁边就是ApiKey字段）。

规矩装成了守卫 `test_visible_hints_are_short`（`tests/test_webui_templates.py`）：
不靠 review 是因为这类文案**每次都想多写一句**，一旦有人超线就没人再当回事。
反证验过：塞一条 33 字正文进去被抓，同样长度写在 `title="…"` 里被放过。
豁免口 `_LONG_OK = {}`，要加必须写理由。

顺带修掉两条因删除开关而变成**假承诺**的文案：角色语音覆盖/删除的 confirm 原来写
"会被标记待重做（不点开始生成就不重做）" —— 现在点了也不重做，改成
「已有片段不会自动重做，需点「重出」」。这种"界面教用户走一条已经不通的路"的文案，
比少写一句严重得多，所以按钮文案也一起改了：有片段且被标记时那颗按钮叫 **「↻ 重出」**，
不再叫"生成"骗人来点。

测试：`tests/test_videos_missing_only.py` → `tests/test_scene_clip_reuse.py`（11 例，
含"开关确实不存在"的三处反查：config 字段、`.env`、面板与样式）·
`901 passed, 2 skipped` · ruff 干净 · `dist index-BR_TcpG8.js`。

写这批测试时 `test_named_fresh_group_is_not_silently_duplicated` 一开始是红的——
我原本以为任务台账会拦住"点名重出一段没被标记的片段"，实际替身里没有 job 行，
于是真提交了。这条红把我逼去确认了正确语义（不该重买），比直接改断言值钱。

## cosyvoice 收缩到只剩两件真起作用的事（2026-11-25）

用户核"现有后台逻辑到底有没有真用 cosyvoice"之后裁定：**只保留真起作用的用途
（没被场景片段覆盖的镜头的对白语音 + 完成判据），其余无用逻辑删除**。

先说结论性事实（都不是从旧 run 台账推的，是当场跑的）：
`make_provider(Capability.TTS, cfg)` 在 `fake=False` 下实测返回
`dashscope_cosyvoice / cosyvoice-v2`，三档都继承；调用点 `cli.py` 的 scene_videos
分支里无条件。所以"真调用"成立。但它的**产物在主路径上没有听众**——成片声音来自
wan3.0 自己（`m4_scene` 里已无任何 `line_*.wav` 引用）。

删掉的三段，每段都是"进不去 / 没人读"：

| 删的东西 | 为什么它已经无用 |
|---|---|
| `voice_source` 配置位 + m6 `_apply_voice_source` 的 master 分支 + m7 `elif driver.exists()` 换轨 | `load_config` 早把 `talk_mode/voice_source` 钉死，PATCH 把 `voice_source` 归进"收下并忽略"清单 → `scripted_model_track` 恒真、那条换轨**永不进**。而它想解决的问题无解：母带领先口型 0～2.2s、每镜偏移不同（`run_20261011_231024` 逐镜测量表留在 `core/talkmode.py`） |
| `tier_conflict()` + `tier_warning` + 新建页那条红幅 | 判据只剩"选了 master 会声画错位"，前提没了 → 函数恒返回空串、`v-if` 永假。它历史上已经背过两句同类死文案（"480P 不锁脸"、"音色由模型定跨镜头可能换嗓子"），教训就是判据改了文案没改 |
| `_shot_wav` / `_record_driver_audio` / `utils.audio.normalize_wav` / `AudioLine.padded` | 全是 A/B 链"驱动音频"时代的零件；全仓 grep 只剩自己的定义与测试。`padded` 有写无读（真正的补足是 `mux_audio` 现算音视频长度） |

字幕换来源（这一条不是删死码，是**拆一个会静默少东西的依赖**）：`build_srt` 以前
`by_shot` 建自 `audio_lines`，于是配音一失败或被预算熔断打断（m5 是逐句 `break` 的），
那几句字幕**整条消失**——画面正常、声音正常、只有字幕少了，而看板一句不说。现在文本与
条数取 `shot.dialogues`，配音清单只按 `line_id = f"{shot_id}_{句序}"` 提供时长（只在
"这支镜头的音轨就是我们的 TTS"时用）。语速口径由调用方把 `cfg.voice_cps` 传进来，
不在函数里另写一个数。

顺带修一条血缘：m6 的 `record_regeneration(talk_rel, [首帧] + [line_*.wav])` 里那些
wav 边只为 master 换轨存在。留着它，"重切一条 TTS 母带"就会白白作废一段**已付费**的口型
片段；台词文本变化的作废判据本来就在 `progress.diff_invalidation`（`shot_rels` 含
`talk/shot_*.mp4`），删边不丢保护。

**改测试时暴露的真问题**：`test_m7_edit` 三个字幕用例与 `test_wan30_talk` 的比例用例
全红，因为它们喂的 `AudioLine` 文本与 `line_id`（`_line("s1_0","s1_0",…)`、`l1/l2`）
**根本对不上 fake 剧本的镜头号与台词** —— 旧实现照单全收，所以从未被发现。改判据后
cue 数为 0 才显形。这不是测试写错，是"测试数据形状不与生产一致"的老账：现在统一用
`_script_with` + `_dub`（按 m5 真实口径造行），并新增 `test_srt_survives_missing_dubbing`
把这次的收益钉住（配音为空时字幕一条不少）。

验证：全量 `901 passed, 2 skipped` · ruff 干净 · **假模式端到端冒烟**跑完五步，
`final/subtitles.srt` 出 3 条 cue 且文本等于剧本台词、`final.mp4` 生成、`m5_audio=done`。
`dist index-BVCsn5UW.js`。

文档同步：`.env.example`（删 `FV3_VOICE_SOURCE`）、`configs/default.yaml`（音轨段重写）、
`web/src/api.js`（payload 注释不再列 voice_source）、TDD（m5/m7 两行）、
讲义 day02 §1.1（cosyvoice 那段按用户要求改成"没有场景片段的镜头，对白由它念"）。

## 成片字幕：宋体 + 缩小（2026-11-23）

用户要求"适当缩小字幕字号，字体改为宋体"。改动集中在两处，**必须一起改**：

| 位置 | 现在 |
|---|---|
| `utils/image.CJK_FONT_CANDIDATES[0]` | `SimSun` + `simsun.ttc`（旧第一位是 `SimHei` 黑体；黑体降为 Linux/macOS 的替补） |
| `m7_edit.subtitle_style()` | `Fontsize` 12 → **10**、`Bold` 1 → **0**、`Outline` 1 → **1.5**，三个数各有一条常量并写明换算 |

为什么不能只改字号那一行：**`simsun.ttc` 没有粗体字面**。`Bold=1` 时 libass 只会合成
假粗，而假粗在缩小的宋体上表现为笔画互相糊在一起 —— 旧配置里 SimHei 本身就是重字，
假粗无害，所以那套参数不能原样搬到宋体上。掉出来的视觉重量用描边补
（`Outline` 加粗），白字压亮背景靠的是那圈边，不是笔画。

### 实测（真渲染，不是估）

烧 6 字中文到 1080×1920 竖屏、取一帧数字画：

```
旧 SimHei/12/Bold=1 ：字面高 76px（4.0% 画面高）· 每字约 79px 宽 · 白字墨点 12624
新 SimSun/10/Bold=0 ：字面高 61px（3.2% 画面高）· 每字约 65px 宽 · 白字墨点  4177
```

缩小 20%，墨点只剩三分之一（细笔画 + 关假粗）。墨点掉这么多必须证明"没变得看不清"，
所以又在亮底（0xE8E8E8 / 纯白）上各渲一遍，数字幕那条带子里的**描边像素**：

```
新样式 18868 · 旧样式 12324      → 黑边反而更厚，白字与亮背景分得更开
```

字号没做成配置项：这是 taste 参数，改一个常量重跑成片就看得见，而多一个界面操作不到的
旋钮就多一套事实（同「只补缺口」那条的处置）。`PlayResY=288` 的换算写成了具名常量，
下一个人调字号时看到的是"最终约 67px"，不是一个要猜的数字。

标题卡跟着一起变宋体——这是刻意的：`cjk_font()` 是全片唯一来源，
"片名黑体、对白宋体"那种不一致正是这张表当初合并两份配置要防的事
（`test_subtitle_and_title_card_use_the_same_font` 仍绿）。

踩到的渲染坑（写下来是因为它们只会静默失败）：`force_style` 里字号是 libass 脚本单位不是
像素；SRT 传**绝对 Windows 路径**会被 filtergraph 当选项分隔符咬碎（`D:` 的冒号）并且
`\` 被当转义 —— 项目原本就靠"相对文件名 + cwd"绕开，探针脚本重蹈了两次才想起来。

测试：新增 `test_subtitle_is_songserif_smaller_and_not_fake_bold`（钉住候选表第一位、
字号确实变小、`Bold=0`、描边不许一起缩）。`902 passed, 2 skipped` · ruff 干净 ·
前端无改动（不重建 dist）。

## 文档与讲义对齐「角色语音」（2026-11-23 晚）

用户要求按现在的角色语音功能最小化更新 `README/PRD/TDD` 与 `02-笔记` 的 day01–03。
改的时候查到三处**文档在教用户走一条已经不通的路**，一并修掉：

| 出处 | 原来写的 | 现在 |
|---|---|---|
| `core/voiceref.py` 模块 docstring | 「两个来源，优先级是定的：用户录音 → **m5 TTS 母带兜底**」「每人取 ≤4 秒」 | 唯一来源=用户录音；长度 `min(7, 14.5/n)`；兜底那条已删（附实测理由与 `pre-voice-clone` tag） |
| `api._redo_hint` 之前：4 个端点各写一句 | 「已生成的片段被标记待重做，**点「开始生成」才会花钱重出**」 | 一份实现 `_redo_hint(invalidated)`：掺进场景片段就点名「↻ 重出」，只有便宜产物才说"会补齐" |
| `README` 流程图 | 「音色样本（角色页录的语音**优先**）」 | 「只来自角色页录的语音」—— "优先"意味着还有第二来源，那个来源已经不存在 |

第二条是今天下午把「只补缺口」改成默认行为时**漏掉**的：那批 hint 的假承诺不在界面上，
是在录音/挑立绘/恢复产物之后弹出来的那句话。代价很具体 —— 用户白点一次按钮，
然后以为功能坏了，而不是以为自己要手动重出。测试 `test_redo_hint_only_promises_auto_fix_when_no_clip_is_involved`
把"什么时候允许承诺自动补齐"钉住（措辞只能有一份，四个端点共用）。

讲义落点（各一处，没动别的段落）：

- **day01** 功能清单加一条「角色语音可选」；工作流表的 ② 产出补 `audio/voice_*.wav`、
  动作补「按住说话」，④ 的动作补"录过的按 `音色参考音频N`，没录的由模型生成"。
- **day02** §1.3 输入合同加一段：参考音频只有一个来源，装不进预算时**先切短再丢名额**
  （2 人 7 秒 / 5 人 2.9 秒），两种"没给到"都留痕；§1.4 的「语音」bullet 原来写的是
  "配音母带切出每人几秒样本" —— 那是被删掉的机制，改成用户录音 + 真实文件名 + 数字。
- **day03** 主要职责加一条「实现角色语音指定」；§1.5 那句面试话术原来写
  "官方锁脸与**克隆音色**互斥 → 用参考音频兜音色一致性"，克隆音色那条链路已经整条删除，
  面试时被追问会当场没东西可答 —— 换成现在真成立的取舍（互斥怎么分流形态、
  以及为什么机造嗓兜底被实测判死：同一份样本两次生成 216Hz vs 144Hz）。

三份 `.ipynb` 改后 `nbformat 4.5` 解析正常、cell 数不变（19/24/15）。
`903 passed, 2 skipped` · ruff 干净 · dist `index-DPr6MbM6.js`。
