<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api } from '../api'
import { sceneLabel } from '../format'
import SceneClips from './SceneClips.vue'

const props = defineProps({
  runId: { type: String, required: true },
  board: { type: Object, default: null },
})
const emit = defineEmits(['changed'])

const tab = ref('script')
const busy = ref('')
const notice = ref('')
const error = ref('')
const uploading = ref('')

async function onUpload(stage, name, ev) {
  const file = ev.target.files?.[0]
  if (!file) return
  uploading.value = name
  error.value = ''; notice.value = ''
  try {
    const r = await api.putArtifact(props.runId, stage, name, file)
    notice.value = `✔ 已替换 ${name}（归一化到 ${r.normalized_to}${r.backed_up ? '，旧图已备份' : ''}），`
      + `作废下游 ${(r.invalidated || []).length} 个产物`
    emit('changed')
  } catch (e) {
    error.value = `上传失败：${e.message}`
  } finally {
    uploading.value = ''
    ev.target.value = ''
  }
}

const b = computed(() => props.board || {})
const scenes = computed(() => b.value.scenes || [])
const chars = computed(() => b.value.characters || [])
const allShots = computed(() => scenes.value.flatMap((s) => s.shots.map((sh) => ({ ...sh, scene: s }))))
const counts = computed(() => ({
  script: allShots.value.length,
  cast: chars.value.length,
  scenes: scenes.value.length,
  shots: allShots.value.length,
  frames: allShots.value.filter((s) => s.frame).length,
  clips: allShots.value.filter((s) => s.clip || s.talk).length,
  final: b.value.final_video ? 1 : 0,
}))

const tabs = computed(() => [
  { id: 'script', label: '剧本', n: counts.value.script },
  { id: 'cast', label: '角色图', n: counts.value.cast },
  { id: 'scenes', label: '场景图', n: counts.value.scenes },
  { id: 'shots', label: '场景视频', n: counts.value.shots },
  { id: 'final', label: '成片', n: counts.value.final },
])

const capacity = computed(() => props.board?.capacity || null)
const capWarn = computed(() => {
  const c = capacity.value
  if (!c) return ''
  const dev = Number(c.deviation_pct || 0)
  if (Math.abs(dev) > 15) {
    return `语音预算：这份稿子的内容约 ${c.need_sec}s（光念台词 ${c.speech_sec}s），`
      + `目标 ${c.target_sec}s —— ${dev > 0 ? `超出 ${dev}%，钱用完前出不完` : `只用上 ${100 + dev}%`}。`
      + (c.unsayable ? `${c.unsayable} 个镜头原先装不下自己的台词，已按预算抬到最小可行时长。` : '')
      + `预估 ${c.clips} 段（单段 ≤25s）。`
  }
  return ''
})

const typeLabel = { dialogue: '对白', action: '动作', scenery: '空镜' }
const transLabel = { cut: '硬切', dissolve: '叠化', fade: '淡入淡出', scenery: '空镜转场' }

function metricBadges(m) {
  if (!m) return []
  const out = []
  const mark = (k, v) => out.push({ k, v, ok: v === true, bad: v === false })
  mark('脸', m.face); mark('发', m.hair); mark('衣', m.outfit); mark('头饰', m.headwear)
  if (m.hue_dist != null) out.push({ k: '色距', v: m.hue_dist, bad: m.metric_conflict || m.hue_dist > 45 })
  // 口型三态：无口型(叠音) / 不同步 / **未测准**。
  // "未测准"必须与"不合格"分开显示：尺子量不到嘴时（没定位成功或对照不显著），
  // 把镜头标红会误导你去重做一个其实没问题的片段 —— 而重做是要花钱的。
  if (m.lipsync) {
    const ls = m.lipsync
    if (ls.method === 'overlay') out.push({ k: '口型', v: '无(叠音)', bad: true })
    else if (ls.verdict === 'synced') out.push({ k: '口型', v: `同步 ${ls.corr}`, ok: true })
    // 度量在真人素材上会假阴性（人眼确认同步的片段只给 0.11-0.16），所以"不同步"
    // 一律是**待人工**而不是错误标红：标红会诱导去重抽一个其实合格的镜头，那是真花钱。
    else if (ls.verdict === 'unsynced') out.push({ k: '口型', v: `待人工(${ls.corr})`, warn: true })
    else out.push({ k: '口型', v: '未测准', warn: true })
  }
  return out
}

const saving = ref(false)

// 看板只回 join 后的字段；编辑需要完整原文 → 直接拉 script.json 原始内容
// 删除剧本 → script.json 没了 → 后端下一步回到「生成剧本」，主按钮文案随之变化
const deletingScript = ref(false)

async function delScript() {
  const n = allShots.value.length
  if (!window.confirm(
    `删除剧本「${b.value.title || '(未命名)'}」？\n\n`
    + `全部 ${n} 个镜头消失，角色图/场景图/首帧/视频/成片都标记待重做。\n`
    + '旧剧本会归档（不是直接抹掉），你上传过的图不受牵连。',
  )) return
  deletingScript.value = true
  error.value = ''
  notice.value = ''
  try {
    const r = await api.delScript(props.runId)
    notice.value = `✔ 已删除剧本，作废 ${r.count} 个下游产物（归档为 ${r.archived}）`
    emit('changed')
  } catch (e) {
    error.value = e.message
  } finally {
    deletingScript.value = false
  }
}

// 删成片：只删 final.mp4 + 旁挂字幕 + QC 报告，**素材一个都不动** →
// 「拼接成片」回到缺口，再点一次开始生成就能零 API 费用重合成。
const deletingFinal = ref(false)

async function delFinal() {
  if (!window.confirm('确定删除成片？\n\n素材（角色图/首帧/镜头片段/口型片段）都保留，\n删除后点「开始生成」可零 API 费用重新合成。')) return
  deletingFinal.value = true
  error.value = ''
  notice.value = ''
  try {
    const r = await api.deleteFinal(props.runId)
    notice.value = `✔ 已删除成片（${(r.removed || []).join('、') || 'final.mp4'}）`
    emit('changed')
  } catch (e) {
    error.value = e.message
  } finally {
    deletingFinal.value = false
  }
}

// ── 剧本稿：人改的是"剧本"，不是 JSON ──────────────────────────
// 保存走后端本地确定性解析（不调模型、不改你写的字），失败按行号点名。
const draftEditing = ref(false)
const draftText = ref('')
const draftSaving = ref(false)
const draftMsg = ref(null) // { ok, text, warnings[], notes[] }
const flash = ref(null) // 提示条：出现时滚到眼前
const draftLoaded = ref('') // 载入时的原文，用来判断"用户到底改过没有"
const draftStale = ref(false) // 后台把剧本改了，编辑器里还是旧内容
const draftVersion = ref(props.board?.script_version ?? null)

async function startDraft() {
  draftMsg.value = null
  draftStale.value = false
  error.value = ''
  try {
    const r = await api.scriptText(props.runId)
    draftText.value = r.text
    draftLoaded.value = r.text
    draftVersion.value = r.version
    draftEditing.value = true
  } catch (e) {
    error.value = `读取剧本稿失败：${e.message}`
  }
}

async function saveDraft() {
  draftSaving.value = true
  draftMsg.value = null
  try {
    const r = await api.putScriptText(props.runId, draftText.value)
    const items = (r.items || []).slice(0, 6).join('、')
    draftMsg.value = {
      ok: true,
      text: `✔ 已保存剧本（v${r.version}），作废 ${r.invalidated} 个下游产物`
        + `${items ? `：${items}${(r.items || []).length > 6 ? '…' : ''}` : ''}`,
      warnings: r.warnings || [],
      notes: r.notes || [],
    }
    draftEditing.value = false
    draftStale.value = false
    draftVersion.value = r.version
    emit('changed')
  } catch (e) {
    // 422 的 detail 是问题数组（带行号），api.js 已按换行拼好
    draftMsg.value = { ok: false, text: `保存被拒：${e.message}`, warnings: [], notes: [] }
  } finally {
    draftSaving.value = false
  }
}

// ── 导入剧本：把现成的剧本文本落成原始剧本（不调模型写新剧情）──────────
// 复用后端「保存剧本稿」那一份实现（`_apply_draft_text`），所以整理规则、台词逐字校验、
// 血缘作废口径与手工改稿完全一致；区别只有一条：**允许这条 run 还没有剧本**。
const importOpen = ref(false)
const importText = ref('')
const importBusy = ref(false)
const importMsg = ref(null) // 失败才留在这里（成功走顶部 notice：卡片会随剧本出现而消失）

function startImport() {
  importMsg.value = null
  error.value = ''
  importOpen.value = true
}

function cancelImport() {
  importOpen.value = false
  importText.value = ''
  importMsg.value = null
}

async function submitImport() {
  importBusy.value = true
  importMsg.value = null
  try {
    const r = await api.importScript(props.runId, importText.value)
    // 成功提示放顶部：导入后面板就切到剧本页了，卡片里的消息会跟着卡片一起消失。
    // 字段只用后端真回的那些（version / invalidated / notes / hint），不编"几个角色几镜"——
    // 那些数字要等 board 重载才有，写在这里就会和实际对不上。
    notice.value = `✔ 已导入剧本（v${r.version}）`
      + `${(r.notes || []).length ? ` · 自动整理 ${r.notes.length} 处` : ''}`
      + ` · ${r.hint || '点「开始生成」跑后续步骤'}`
    importOpen.value = false
    importText.value = ''
    emit('changed')
  } catch (e) {
    // 422 的 detail 是问题数组（带行号），api.js 已按换行拼好。
    // 失败时后端不会给 notes/warnings（还没落盘就谈什么整理说明），所以这里只放文本。
    importMsg.value = { ok: false, text: `导入被拒：${e.message}` }
  } finally {
    importBusy.value = false
  }
}

const regenOpen = ref(false)
const regenPrompt = ref('')
const regenMode = ref('revise')
const regenBusy = ref(false)

function openRegen() {
  error.value = ''
  notice.value = ''
  regenOpen.value = true
}

async function submitRegen() {
  const p = regenPrompt.value.trim()
  if (!p) {
    error.value = '请输入 Prompt'
    return
  }
  regenBusy.value = true
  error.value = ''
  try {
    const r = await api.regenerateScript(props.runId, p, regenMode.value)
    notice.value = r.mode === 'revise'
      ? '✔ 已开始改写这份剧本（每 3 秒自动刷新）'
      : '✔ 已开始重写新剧本（旧剧本已归档，下游全部作废）'
    regenOpen.value = false
    regenPrompt.value = ''
    emit('changed')
  } catch (e) {
    error.value = e.message
  } finally {
    regenBusy.value = false
  }
}

async function delArtifact(stage, name, what) {
  if (!window.confirm(`删除${what}「${name}」？\n它自己与下游产物都会被标记待重做。`)) return
  uploading.value = name
  error.value = ''
  notice.value = ''
  try {
    const r = await api.delArtifact(props.runId, stage, name)
    notice.value = `✔ 已删除 ${name}，作废下游 ${r.invalidated?.length || 0} 个产物`
    emit('changed')
  } catch (e) {
    error.value = e.message
  } finally {
    uploading.value = ''
  }
}

// ── 点文字即改：外貌 / 场景 / 镜头描述 ─────────────────────────
// 单击文本进入编辑；点别处（blur）或 Ctrl+Enter 提交，Esc 取消。
// 提交走 PUT /script：服务端校验 + 血缘作废。改完**不删图也会重画**（描述变了产物即 stale），
// 删图再点「开始生成」同样按新描述出图 —— 两条路都通。
const inline = ref(null) // { kind: 'char'|'scene'|'shot', id, field, text, original }

function editKey(kind, id, field) {
  const e = inline.value
  return !!e && e.kind === kind && e.id === id && e.field === field
}

function startInline(kind, id, field, current) {
  inline.value = { kind, id, field, text: current || '', original: current || '' }
}

function cancelInline() {
  inline.value = null
}

// 2 秒自动消失的告警条（时长写短了用）：不打断操作，也不允许被当成错误
const warn = ref('')
let warnTimer = 0
function flashWarn(msg) {
  warn.value = msg
  clearTimeout(warnTimer)
  warnTimer = setTimeout(() => { warn.value = '' }, 2000)
}

function commitInline() {
  const e = inline.value
  inline.value = null
  if (!e) return
  const isNum = e.field === 'duration_sec'
  const text = isNum ? e.text : String(e.text).trim()
  if (String(text).trim() === String(e.original ?? '').trim()) return // 没改：不打扰后端
  if (isNum) {
    const n = Number(text)
    if (!Number.isFinite(n) || n <= 0 || n > 300) {
      error.value = '时长要写 0 到 300 之间的秒数（官方单次生成上限 30s，这里放宽到 300 便于排节奏）'
      return
    }
    saveDescription(e, n)
    return
  }
  saveDescription(e, text)
}

async function saveDescription(e, text) {
  busy.value = `${e.kind}:${e.id}`
  error.value = ''; notice.value = ''
  try {
    const res = await fetch(`/api/runs/${encodeURIComponent(props.runId)}/script`)
    if (!res.ok) throw new Error(`读取剧本失败 HTTP ${res.status}`)
    const script = await res.json()
    const shots = (script.scenes || []).flatMap((s) => s.shots)
    const target =
      e.kind === 'script' ? script  // 剧本自身字段（片名）：改它不作废任何产物
      : e.kind === 'char' ? (script.characters || []).find((c) => c.character_id === e.id)
      : e.kind === 'scene' ? (script.scenes || []).find((s) => s.scene_id === e.id)
      : shots.find((sh) => sh.shot_id === e.id)
    if (!target) throw new Error(`剧本里找不到 ${e.id}`)
    target[e.field] = text
    const r = await api.putScript(props.runId, script)
    if (e.field === 'duration_sec') {
      const need = Number((props.board?.capacity?.per_shot || {})[e.id]?.need_sec || 0)
      const now = Number(text)
      notice.value = `✔ 时长已保存为 ${now}s（剧本 v${r.version}）`
        + (r.invalidated ? `，作废 ${r.invalidated} 个产物` : '')
      if (need > 0 && now + 0.05 < need) {
        const ps = (props.board?.capacity?.per_shot || {})[e.id] || {}
        flashWarn(
          `⚠ 「${e.id}」时长 ${now}s 小于最小预估 ${need}s（${ps.lines || 0} 句 `
          + `${ps.chars || 0} 字≈念 ${ps.speech_sec}s + 呼吸/演出余量）—— `
          + `建议 ≥ ${need}s：这个数会直接成为提交给 wan3.0 的片段时长，`
          + `写短了台词会被吞句尾`,
        )
      }
    } else if (e.field === 'transition_out') {
      notice.value = `✔ 「${e.id}」转场已保存（剧本 v${r.version}）`
        + (r.invalidated ? `，作废 ${r.invalidated} 个产物` : '')
        + '；转场决定片段之间的衔接，片段重出后才会看到效果'
    } else {
      const what = e.kind === 'script' ? '片名' : `「${e.id}」的描述`
      notice.value = e.kind === 'script'
        ? `✔ 片名已保存（剧本 v${r.version}）—— 片名不参与生成，不作废任何产物`
        : `✔ 已保存${what}（剧本 v${r.version}），作废 ${r.invalidated} 个产物；`
          // 「开始生成」只补缺口，不会覆盖已经在盘上的这张脸（人工上传的更不会）——
          // 想按新描述重画就点这张卡自己的按钮，那句话以前写成「开始生成也会重画」，是错的。
          + `点这张卡上的「${(chars.value.find((c) => c.id === e.id) || {}).portrait
              ? '▶ 重画（参考现有图）' : '▶ 生成'}」才会按新描述重画`
    }
    emit('changed')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = ''
  }
}

// 转场是**枚举**，所以用下拉而不是"点文字即改"：手打的中文（淡出/黑场/特效转场）
// 得靠保存时的别称映射才认，直接给后端那份取值列表最省事也最不会错。
const transitionOptions = computed(() => props.board?.transition_options || [])

function setTransition(sh, value) {
  saveDescription({ kind: 'shot', id: sh.shot_id, field: 'transition_out' }, value)
}

// ── 单张资产：没图就画一张（text2image）；已有图就以它为参考重画（image2image）──
// 角色与场景现在走同一条语义。场景这条**翻转过一次**：旧决定是"故意只提示不重画"，
// 理由是"背景重画要的就是换构图，拿旧背景当参考等于把构图钉死"。它漏了一件事 ——
// 场景图不是独立产物，它是场景片段 reference_image 里的**布景依据**，提示词里写着
// "空间结构、陈设与光线以背景参考图为准"：每次凭空重画就是每次换一间屋子，一场戏
// 被拆成多段时各段布景必然对不上，而下游没有任何一处能补救。构图/光线/时段仍在条件语料里
// 明确划给"按描述重画"，真要换一间屋子就先删这张图（删除后再点 = 凭空画新的）。
// 「无原始版本」这类是**正常状态**不是错误：2 秒提示后自己消失，留在页面上的红字会让人以为坏了什么。
async function genAsset(kind, id, label, has) {
  busy.value = `gen:${id}`
  error.value = ''
  try {
    const fn = kind === 'char' ? api.genChar : api.genScene
    await fn(props.runId, id)
    notice.value = has
      ? (kind === 'char'
          ? `✔ 已开始以现有定妆照为参考重画 ${id}（脸保持一致，服装/构图按描述重来）：`
          : `✔ 已开始以现有场景图为参考重画 ${id}（同一间屋子，光线/时段/构图按描述重来）：`)
        + '完成后这里会自动更新，点 ⟳ 刷新；原图已留底，「↩ 恢复」随时退回'
      : `✔ 已开始生成${label}（${id}）：完成后这里会自动出现，点 ⟳ 刷新`
    emit('changed')
  } catch (e) {
    if (/已有/.test(e.message)) flashWarn(e.message)
    else error.value = e.message
  } finally {
    busy.value = ''
  }
}

async function restoreArtifact(stage, name, label) {
  busy.value = `restore:${name}`
  error.value = ''
  try {
    const r = await api.restoreArtifact(props.runId, stage, name)
    notice.value = `✔ ${label} 已恢复成最原始版本，作废 ${r.invalidated || 0} 个下游产物；`
      + '点「开始生成」按它重做受影响的部分'
    emit('changed')
  } catch (e) {
    // 没被改过 → 根本没有"更原始"的版本，这是正常回答不是故障
    if (/没有更早的原始版本|还没被改动过/.test(e.message)) flashWarn(`无原始${label}`)
    else error.value = e.message
  } finally {
    busy.value = ''
  }
}

// ── 场景图的「文生图提示词」：默认展开、单击即改、点别处自动保存 ─────────
// 与场景片段的提示词同一套语义：所见即所发，机器拼的只是默认值。
const promptEdit = ref('')
const promptText = ref('')

function startPrompt(sc) {
  promptEdit.value = sc.id
  promptText.value = sc.bg_prompt || ''
}

async function savePrompt(sc) {
  const text = (promptText.value || '').trim()
  promptEdit.value = ''
  if (!text || text === (sc.bg_prompt || '').trim()) return
  busy.value = `prompt:${sc.id}`
  error.value = ''
  try {
    await api.putScenePrompt(props.runId, sc.id, text)
    // 「开始生成」只补缺口，绝不覆盖盘上已有的那张（人工上传的更不会）—— 想按新描述
    // 重画就点这张卡自己的按钮。这句文案以前写成「开始生成也会重画」，是错的。
    notice.value = `✔ ${sc.id} 的文生图提示词已保存；`
      + `点这张卡上的「${sc.concept ? '▶ 重画（参考现有图）' : '▶ 生成'}」才会按它画`
      + (sc.concept ? '（同一间屋子，光线/构图按新描述重来）' : '')
    emit('changed')
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = ''
  }
}

async function resetPrompt(sc) {
  promptEdit.value = ''
  busy.value = `prompt:${sc.id}`
  error.value = ''
  try {
    await api.putScenePrompt(props.runId, sc.id, '')
    notice.value = `✔ ${sc.id} 已回到机器拼的提示词`
    emit('changed')
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = ''
  }
}

async function pickPortrait(ch, candidateUrl) {
  const name = candidateUrl.split('/').pop().split('?')[0]
  busy.value = `${ch.id}:${name}`
  error.value = ''; notice.value = ''
  try {
    const r = await api.pickPortrait(props.runId, ch.id, name)
    notice.value = `✔ ${ch.name} 的定妆照已换（旧图已备份），`
      + `作废下游 ${(r.invalidated || []).length} 个产物`
    emit('changed')
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = ''
  }
}

// ── 角色语音：按住说话 ─────────────────────────────────────────
// 录下的这一段就是**这个角色在成片里的嗓子**：后端切成 ≤4 秒音色样本，按官方 wan3.0 的
// 「音色参考音频N」（指南原文「音色克隆：追加 音色参考 音频N，只需写一次即对该角色的
// 全部台词生效」）发过去。没录的角色**不给样本** → 模型自动生成他的语音。
// 于是"部分角色指定嗓子、部分角色交给模型"这件事在盘上、提示词里、成片里是同一个判据。
const VOICE_MAX_SEC = 15   // 与后端 USER_VOICE_MAX_SEC 一致：官方给**全部**说话人的总预算才 15s
const rec = ref(null)      // { cid, sec } | null —— 同一时刻只允许录一个角色
const voiceBusy = ref('')  // 正在上传的角色 id
let recStream = null
let recRecorder = null
let recTimer = 0
let recChunks = []
let recMime = ''
let recDropped = false

function voiceSupport() {
  return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder)
}

// Chrome/Firefox 认 webm/opus，Safari 认 mp4；挑一个真支持的报给 MediaRecorder，
// 全都不认时让它用自己的默认（后端 ffmpeg 按内容探测格式，不看后缀）。
function pickMime() {
  if (!window.MediaRecorder?.isTypeSupported) return ''
  const c = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4']
  return c.find((t) => MediaRecorder.isTypeSupported(t)) || ''
}

async function startTalk(ch) {
  if (rec.value || voiceBusy.value) return          // 已在录/正在传：不重复开
  if (!voiceSupport()) {
    error.value = '这个浏览器不支持网页录音（缺 getUserMedia 或 MediaRecorder）。'
      + '请用 Chrome / Edge / Firefox 打开面板，或用旁边的「⬆ 语音文件」选一段现成的录音。'
    return
  }
  if (typeof window.isSecureContext === 'boolean' && !window.isSecureContext) {
    // 麦克风属于强能力：非 https 且非 localhost 时浏览器直接拒绝，且错误名很含糊
    error.value = '录音需要安全上下文：请用 http://127.0.0.1:8000 或 https 地址打开面板'
    return
  }
  if (ch.voice && !window.confirm(
    `覆盖「${ch.name || ch.id}」已有的角色语音？\n\n`
    + '新语音只影响之后生成的片段；已有片段不会自动重做，需点「重出」。',
  )) return
  error.value = ''; notice.value = ''
  try {
    recStream = await navigator.mediaDevices.getUserMedia({ audio: true })
  } catch (e) {
    error.value = e && e.name === 'NotAllowedError'
      ? '麦克风权限被拒绝：请在浏览器地址栏把「麦克风」改成允许，再按住说话'
      : `打不开麦克风：${(e && (e.message || e.name)) || e}`
    return
  }
  recChunks = []; recDropped = false; recMime = pickMime()
  try {
    recRecorder = new MediaRecorder(recStream, recMime ? { mimeType: recMime } : {})
  } catch (e) {
    error.value = `这个浏览器建不了录音器：${e.message || e.name}`
    releaseStream()
    return
  }
  recMime = recRecorder.mimeType || recMime || 'audio/webm'
  recRecorder.ondataavailable = (ev) => { if (ev.data && ev.data.size) recChunks.push(ev.data) }
  recRecorder.onstop = finishTalk.bind(null, ch.id)
  rec.value = { cid: ch.id, sec: 0 }
  try {
    recRecorder.start()
  } catch (e) {
    error.value = `开始录音失败：${e.message || e.name}`
    rec.value = null; recRecorder = null; releaseStream()
    return
  }
  // 松手常常发生在按钮之外（手指滑开了、鼠标移到别处），所以监听挂在 window 上：
  // 只绑 @pointerup 的话会卡在"录制中"，指示灯一直闪，用户只能刷新页面。
  window.addEventListener('pointerup', stopTalk)
  window.addEventListener('pointercancel', cancelTalk)
  const t0 = Date.now()
  recTimer = setInterval(() => {
    if (!rec.value) return stopTalk()
    const sec = (Date.now() - t0) / 1000
    rec.value = { cid: rec.value.cid, sec }
    if (sec >= VOICE_MAX_SEC) {           // 官方预算上限：到点自动收尾，不让人无声地超
      flashWarn(`已录到 ${VOICE_MAX_SEC}s 上限，自动结束`)
      stopTalk()
    }
  }, 100)
}

function releaseStream() {
  try { recStream?.getTracks().forEach((t) => t.stop()) } catch { /* 已经停了 */ }
  recStream = null
}

function detachWindow() {
  window.removeEventListener('pointerup', stopTalk)
  window.removeEventListener('pointercancel', cancelTalk)
  clearInterval(recTimer); recTimer = 0
}

function stopTalk() {
  detachWindow()
  if (!recRecorder) return
  try { recRecorder.stop() } catch { /* 已停：onstop 不会再跑，下面自己收尾 */ }
  recRecorder = null
  if (!rec.value) { releaseStream(); return }
  rec.value = null
}

// 松手以外的那条路：Esc / 手指滑出按钮 = **丢弃**这一段，不覆盖已有语音
function cancelTalk() {
  if (!recRecorder && !rec.value) return     // 本来就没在录：别给一个没来由的"已取消"
  detachWindow()
  recDropped = true
  if (recRecorder) { try { recRecorder.stop() } catch { /* ignore */ } }
  recRecorder = null
  rec.value = null
  releaseStream()
  recChunks = []
  flashWarn('已取消本次录音（原有语音没被覆盖）')
}

async function finishTalk(cid) {
  releaseStream()
  const blob = new Blob(recChunks, { type: recMime || 'audio/webm' })
  recChunks = []
  if (recDropped) return
  if (!blob.size) {
    error.value = '没录到任何内容：请按住按钮，一边说话一边保持按住，说完再松手'
    return
  }
  await sendVoice(cid, blob)
}

// 录音与"上传音频文件"共用这一段：裸二进制 PUT，后端负责转码、截预算与血缘作废。
// 录音体检告警（录爆表/几乎没在说话）：根因在"怎么录"，后台修不掉，只能还给用户。
// 带 cid：角色卡是一张张循环渲染的，不带就会给所有人挂上同一条警告。
const voiceWarn = ref(null)   // { cid, text } | null

async function sendVoice(cid, blob) {
  voiceBusy.value = cid
  voiceWarn.value = null
  error.value = ''; notice.value = ''
  try {
    const r = await api.putCharVoice(props.runId, cid, blob)
    notice.value = `✔ 已收到角色语音（${Number(r.sec || 0).toFixed(1)}s）：`
      + '该角色之后说台词就用这副嗓子（提示词里的 音色参考音频N）'
      + (r.trimmed ? `；超过 ${VOICE_MAX_SEC}s 的部分已截掉` : '')
      // 权威措辞在后端 `_redo_hint`（四个端点共用一份）；这里只短说一句"片段不会自动重买"，
      // 因为「开始生成」只补缺口之后，"点它才会重做"对场景片段是假承诺。
      + ((r.invalidated || []).length
        ? `；作废 ${r.invalidated.length} 个产物，场景片段要在那段卡片点「↻ 重出」`
        : '')
    // 体检结论放本地告警条而不是顶部提示里：顶部提示会随下一次刷新消失，
    // 而"这段录爆了/没怎么说话"是他**这一条**语音长期带着的问题，重录前应该一直看得见。
    const hint = String(r.hint || '')
    const warn = hint.includes('⚠') ? hint.slice(hint.indexOf('⚠')) : ''
    if (warn) {
      voiceWarn.value = { cid, text: warn.replace(/^⚠\s*/, '') }
    }
    emit('changed')
  } catch (e) {
    error.value = `语音保存失败：${e.message}`
  } finally {
    voiceBusy.value = ''
  }
}

// 没有麦克风/别处录好的文件：同一条端点，同一份转码与预算规则。
// 留着它还有一个实际用途 —— 用户的手机录了一段更好的，桌面没麦克风。
async function onVoiceFile(ch, ev) {
  const file = ev.target.files?.[0]
  ev.target.value = ''            // 先清掉：同一个人连着选同一个文件也要能再触发 change
  if (!file) return
  if (file.size > 20 * 1024 * 1024) {
    error.value = `这个文件 ${Math.round(file.size / 1048576)}MB，超过 20MB：先截短或压缩`
    return
  }
  if (ch.voice && !window.confirm(
    `用「${file.name}」覆盖「${ch.name || ch.id}」已有的角色语音？\n\n`
    + '新语音只影响之后生成的片段；已有片段不会自动重做，需点「重出」。',
  )) return
  await sendVoice(ch.id, file)
}

async function delVoice(ch) {
  // 「开始生成」已固定只补缺口，被标记的片段**不会**自己重做 —— 旧文案写着"标记待重做"
  // 会让人以为再点一次按钮就换嗓子了，那是假承诺（要换得去场景视频页点那一段的「重出」）。
  if (!window.confirm(
    `删除「${ch.name || ch.id}」的角色语音？\n\n`
    + '删除后他的语音由模型自配；已有片段不会自动重做，需点「重出」。',
  )) return
  voiceBusy.value = ch.id
  error.value = ''; notice.value = ''
  try {
    const r = await api.delCharVoice(props.runId, ch.id)
    notice.value = `✔ 已删除该角色语音（${(r.removed || []).length} 个文件）`
      + ((r.invalidated || []).length ? `，作废 ${r.invalidated.length} 个下游产物` : '')
    emit('changed')
  } catch (e) {
    error.value = e.message
  } finally {
    voiceBusy.value = ''
  }
}

// 离开页面/换 run 时把麦克风放掉：不放的代价是浏览器标签页顶上的红点一直亮着，
// 用户会以为录音还在进行（而且设备被占着，别的页面就打不开麦克风）。
onBeforeUnmount(() => { detachWindow(); if (recRecorder) { try { recRecorder.stop() } catch { /* ignore */ } } releaseStream() })

watch(() => props.runId, () => {
  tab.value = 'script'; notice.value = ''; error.value = ''
  // 换 run 时剧本稿/JSON 编辑器不能带着上一个 run 的内容留在打开状态
  draftEditing.value = false; draftStale.value = false
  draftVersion.value = props.board?.script_version ?? null
  cancelTalk(); rec.value = null; voiceBusy.value = ''
})

// 提示条在页面最上方，而操作按钮（剧本三动作/上传/删除）大多在下方 ——
// 不滚过去用户就以为"点了没反应"（2026-10-07 实测：剧本重写成功但看不见提示）。
watch([notice, error], () => flash.value?.scrollIntoView({ block: 'nearest', behavior: 'smooth' }))

// 剧本被后台改写（按 prompt 重写完成）→ script_version 变。正开着的剧本稿编辑器
// 若不重新载入，显示的还是旧内容；没动过就直接换掉，动过则给一个"重新载入"入口。
watch(() => props.board?.script_version, (v, old) => {
  if (v == null || old == null || v === old) return
  draftVersion.value = v
  if (!draftEditing.value) return
  draftStale.value = draftText.value !== draftLoaded.value
  if (!draftStale.value) return startDraft()
})
</script>

<template>
  <div>
    <div v-if="error" ref="flash" class="alert err">{{ error }}</div>
    <div v-if="notice" ref="flash" class="alert ok">{{ notice }}</div>

    <div v-if="!b.available" class="card">
      <h2>剧本尚未生成</h2>
      <p class="muted">
        点「▶ 开始生成」让模型写（花钱），或粘贴现成剧本
      </p>

      <div class="toolbar" style="margin-top: 10px">
        <button v-if="!importOpen" class="btn primary sm" @click="startImport">📥 导入剧本</button>
      </div>

      <template v-if="importOpen">
        <textarea
          v-model="importText" class="script-editor" rows="20" spellcheck="false" autofocus
          placeholder="把剧本全文粘在这里。任意排版都能读：场/镜号、画面、台词、在场、转场…&#10;台词写成「角色：内容」，说话人用中文名也会自动对上角色 id。"
        ></textarea>
        <p class="muted small"
           title="与「💾 保存剧本稿」同一份后端实现：先本地整理成标准格式（用词一个字不改，改了什么会列出来），实在读不出才调一次模型只改排版，并逐字校验台词；校验不过就拒绝导入并列出行号">
          只整理格式，不改用词
        </p>
        <div class="toolbar">
          <button class="btn primary sm" :disabled="!importText.trim() || importBusy" @click="submitImport">
            {{ importBusy ? '解析中…' : '导入' }}
          </button>
          <button class="btn sm" :disabled="importBusy" @click="cancelImport">取消</button>
        </div>
      </template>

      <!-- 静态 class 与 :class 会合并成 "alert err warn"，样式就打架了：颜色全交给 :class -->
      <div v-if="importMsg" class="alert" :class="importMsg.ok ? 'ok' : 'err'"
           style="white-space: pre-line">{{ importMsg.text }}</div>
    </div>

    <template v-else>
      <div class="tabs">
        <button v-for="t in tabs" :key="t.id" :class="{ active: tab === t.id }" @click="tab = t.id">
          {{ t.label }}<span class="cnt">{{ t.n }}</span>
        </button>
      </div>

      <!-- ── 剧本 ────────────────────────────────────────────── -->
      <div v-if="tab === 'script'" class="card">
        <h2
          v-if="!editKey('script', 'title', 'title')"
          class="editable" title="点击修改片名"
          @click="startInline('script', 'title', 'title', b.title)"
        >{{ b.title || '(未命名，点击填写)' }}</h2>
        <input
          v-else class="inline-edit one" autofocus v-model="inline.text"
          @blur="commitInline"
          @keydown.esc.prevent="cancelInline"
          @keydown.enter="commitInline"
        />
        <p class="muted">
          风格 {{ b.meta?.base_info?.style }} · 目标 {{ b.meta?.base_info?.target_duration_sec }}s ·
          画幅 {{ b.meta?.base_info?.aspect_ratio }} · 共 {{ counts.script }} 镜 /
          {{ scenes.length }} 场
        </p>
        <p v-if="capWarn" class="alert warn">{{ capWarn }}</p>
        <p v-if="warn" class="alert warn">{{ warn }}</p>

        <section v-for="s in scenes" :key="s.id" class="scene-block">
          <h3>
            <span class="tag">{{ sceneLabel(s.id) }}</span> {{ s.title }}
            <span class="muted">· {{ s.location }} · {{ s.time_of_day }}</span>
          </h3>
          <p v-if="s.summary" class="summary">{{ s.summary }}</p>
          <table class="tbl shot-table">
            <thead>
              <tr><th>镜号</th><th>类型</th><th>角色</th><th>画面 / 台词</th><th class="num">时长</th><th>转场</th></tr>
            </thead>
            <tbody>
              <tr v-for="sh in s.shots" :key="sh.shot_id">
                <td class="mono">{{ sh.shot_id }}</td>
                <td><span class="tag">{{ typeLabel[sh.type] || sh.type }}</span></td>
                <td>{{ sh.characters.join('、') || '—' }}</td>
                <td>
                  <!-- 画面描述/镜头语言是**场景提示词的原料**，就地改在这里（场景视频页只留
                       将要发出去的那段提示词，不再复述一遍分镜，免得两份文字分不清哪份算数） -->
                  <div
                    v-if="!editKey('shot', sh.shot_id, 'action')"
                    class="action editable" title="点击修改画面描述（会重算该场景的提示词并作废其片段）"
                    @click="startInline('shot', sh.shot_id, 'action', sh.action)"
                  >{{ sh.action || '（点击写画面描述）' }}</div>
                  <textarea
                    v-else class="inline-edit" rows="2" autofocus spellcheck="false"
                    v-model="inline.text"
                    @blur="commitInline"
                    @keydown.esc.prevent="cancelInline"
                    @keydown.ctrl.enter="commitInline"
                  ></textarea>
                  <div v-if="!editKey('shot', sh.shot_id, 'camera')" class="muted small">
                    镜头语言：<span class="editable" title="点击修改镜头语言"
                      @click="startInline('shot', sh.shot_id, 'camera', sh.camera)"
                    >{{ sh.camera || '（点击写）' }}</span>
                  </div>
                  <input
                    v-else class="inline-edit one" autofocus v-model="inline.text"
                    @blur="commitInline"
                    @keydown.esc.prevent="cancelInline"
                    @keydown.enter="commitInline"
                  />
                  <div v-for="(d, i) in sh.dialogues" :key="i" class="line">
                    <b>{{ d.who }}</b>：{{ d.text }}<span class="muted">（{{ d.emotion }}）</span>
                  </div>
                </td>
                <td class="num">
                  <span
                    v-if="!editKey('shot', sh.shot_id, 'duration_sec')"
                    class="editable"
                    title="单击修改时长（秒）；可以写得比最小预估短，会给出告警"
                    @click="startInline('shot', sh.shot_id, 'duration_sec', sh.duration_sec)"
                  >{{ sh.duration_sec }}s</span>
                  <span v-else class="dur-edit">
                    <input
                      class="inline-edit one" type="number" min="0" step="0.5" autofocus
                      v-model="inline.text"
                      @blur="commitInline"
                      @keydown.esc.prevent="cancelInline"
                      @keydown.enter="commitInline"
                    /><span class="muted">s</span>
                  </span>
                </td>
                <td>
                  <select
                    class="sm" :value="sh.transition_out"
                    :disabled="busy === `shot:${sh.shot_id}`"
                    title="转场：这一段与下一段怎么接"
                    @change="setTransition(sh, $event.target.value)"
                  >
                    <option v-for="t in transitionOptions" :key="t.value" :value="t.value">
                      {{ t.label }}
                    </option>
                    <!-- 后端枚举里没有的旧值也要显示出来，否则界面会"静默改"用户的数据 -->
                    <option v-if="sh.transition_out && !transitionOptions.some((t) => t.value === sh.transition_out)"
                            :value="sh.transition_out">{{ sh.transition_out }}</option>
                  </select>
                </td>
              </tr>
            </tbody>
          </table>
        </section>

        <!-- 人工三动作：改稿 / 按 prompt 重写 / 删除 -->
        <div class="toolbar" style="margin-top: 12px">
          <template v-if="!draftEditing">
            <button class="btn primary sm" @click="startDraft">✎ 编辑剧本稿</button>
            <button class="btn sm" @click="openRegen">🎲 按 prompt 重新生成</button>
            <button class="btn sm del" :disabled="deletingScript" @click="delScript">
              {{ deletingScript ? '删除中…' : '🗑 删除剧本' }}
            </button>
          </template>
          <template v-else>
            <button class="btn primary sm" :disabled="draftSaving" @click="saveDraft">
              {{ draftSaving ? '解析保存中…' : '💾 保存剧本稿' }}
            </button>
            <button class="btn sm" @click="draftEditing = false">取消</button>
            <button v-if="draftStale" class="btn sm" @click="startDraft">↻ 载入最新剧本</button>
            <span v-if="draftStale" class="muted">后台已重写剧本（v{{ draftVersion }}），这里是旧内容</span>
            <span v-else class="muted">
              随便写：粘 markdown、散文、别人给的稿子都能存 —— 保存时自动整理成标准格式，
              改了哪里会列出来（台词一字不改）
            </span>
          </template>
        </div>

        <textarea
          v-if="draftEditing"
          v-model="draftText"
          class="script-editor"
          rows="26"
          spellcheck="false"
        ></textarea>
        <div v-if="draftMsg" class="alert" :class="draftMsg.ok ? 'ok' : 'err'" style="white-space: pre-line">
          {{ draftMsg.text }}
        </div>
        <div v-if="draftMsg?.notes?.length" class="alert ok">
          <div v-for="(n, i) in draftMsg.notes" :key="i">{{ n }}</div>
        </div>
        <div v-if="draftMsg?.warnings?.length" class="alert warn">
          <b>⚠ 已保存，但这些软规则没达标：</b>
          <div v-for="(w, i) in draftMsg.warnings" :key="i">{{ w }}</div>
        </div>

        <Teleport to="body">
          <div v-if="regenOpen" class="modal-mask" @click.self="regenOpen = false">
            <div class="modal" role="dialog" aria-modal="true" aria-labelledby="regen-title">
              <h3 id="regen-title">按 prompt 重新生成</h3>
              <textarea
                v-model="regenPrompt"
                class="script-editor"
                rows="4"
                spellcheck="false"
                placeholder="输入 Prompt，例如：第三幕节奏太慢"
              ></textarea>
              <label class="check">
                <input v-model="regenMode" type="radio" value="revise" name="regen-mode" />
                改写已有剧本
              </label>
              <label class="check">
                <input v-model="regenMode" type="radio" value="rewrite" name="regen-mode" />
                重写新剧本
              </label>
              <!-- 弹窗盖在页面上方，错误必须落在弹窗里，否则就是"点了没反应" -->
              <div v-if="error" class="alert err">{{ error }}</div>
              <div class="modal-actions">
                <button class="btn primary sm" :disabled="regenBusy || !regenPrompt.trim()" @click="submitRegen">
                  {{ regenBusy ? '启动中…' : '开始生成' }}
                </button>
                <button class="btn sm" @click="regenOpen = false">取消</button>
              </div>
            </div>
          </div>
        </Teleport>

      </div>

      <!-- ── 角色图 ──────────────────────────────────────────── -->
      <div v-if="tab === 'cast'" class="card">
        <h2>角色定妆照</h2>
        <div v-for="ch in chars" :key="ch.id" class="char-card">
          <div class="char-main">
            <img v-if="ch.portrait" :src="ch.portrait" :alt="ch.name" loading="lazy" />
            <div v-else class="missing">缺 char_{{ ch.id }}.png</div>
            <p v-if="ch.uploaded" class="badge ok small">用户上传</p>
            <label class="upl">
              <input type="file" accept="image/png,image/jpeg,image/webp" hidden
                     @change="onUpload('assets', `char_${ch.id}.png`, $event)" />
              {{ uploading === `char_${ch.id}.png` ? '上传中…' : '⬆ 上传' }}
            </label>
            <button v-if="ch.portrait" class="upl del"
                    @click="delArtifact('assets', `char_${ch.id}.png`, '角色定妆照')">🗑 删除</button>
            <button class="upl" title="回到最初生成的那张（不是上一版）"
                    :disabled="busy === `restore:char_${ch.id}.png`"
                    @click="restoreArtifact('assets', `char_${ch.id}.png`, '角色图')">↩ 恢复</button>
          </div>
          <div class="char-body">
            <h3>{{ ch.name }} <span class="tag mono">{{ ch.id }}</span>
              <span v-if="ch.metrics?.face_rate != null" class="badge" :class="ch.metrics.face_rate >= 0.8 ? 'ok' : 'warn'">
                脸一致 {{ ch.metrics.face_rate }}
              </span>
              <span v-if="ch.metrics?.outfit_rate != null" class="badge" :class="ch.metrics.outfit_rate >= 0.8 ? 'ok' : 'warn'">
                服装一致 {{ ch.metrics.outfit_rate }}
              </span>
            </h3>
            <!-- 外貌描述 = 立绘提示词的原料：点文字即改，点别处保存 -->
            <p
              v-if="!editKey('char', ch.id, 'appearance')"
              class="appearance editable" title="点击修改外貌描述"
              @click="startInline('char', ch.id, 'appearance', ch.appearance)"
            >{{ ch.appearance || '（点击写外貌描述）' }}</p>
            <textarea
              v-else class="inline-edit" rows="3" autofocus spellcheck="false"
              v-model="inline.text"
              @blur="commitInline"
              @keydown.esc.prevent="cancelInline"
              @keydown.ctrl.enter="commitInline"
            ></textarea>
            <p v-if="ch.canonical_tokens?.length" class="tokens">
              必留词：<span v-for="t in ch.canonical_tokens" :key="t" class="chip">{{ t }}</span>
            </p>
            <p v-if="ch.look" class="muted mono small">
              外貌卡：{{ Object.entries(ch.look).filter(([k, v]) => v && (Array.isArray(v) ? v.length : true)).map(([k, v]) => `${k}=${Array.isArray(v) ? v.join('/') : v}`).join(' · ') }}
            </p>
            <p class="muted small">音色 {{ ch.voice_id || '—' }}</p>
            <!-- 角色语音（按住说话）：这一段就是这个角色在成片里的嗓子。
                 没录的角色不给音色样本 → 由模型自动生成他的语音（官方：写不到的板块自由发挥）。 -->
            <div class="voice">
              <button
                class="mic" :class="{ rec: rec && rec.cid === ch.id }"
                :disabled="(!!rec && rec.cid !== ch.id) || voiceBusy === ch.id"
                :title="ch.voice
                  ? '按住不放，对着麦克风说几句（1 秒以上、15 秒以内）；松手即覆盖现在这段语音。\n'
                    + '录的这段只用来定「这副嗓子长什么样」，成片里说的内容仍是剧本台词。'
                  : '按住不放，对着麦克风说几句（1 秒以上、15 秒以内）；松手即成为该角色的语音。\n'
                    + '只定音色，不定内容：成片里他说的还是剧本里的台词。'"
                @pointerdown.prevent="startTalk(ch)"
                @contextmenu.prevent
                @keydown.space.prevent="startTalk(ch)"
                @keyup.space="stopTalk"
                @keydown.esc="cancelTalk"
              >
                <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor"
                     stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M12 2a3 3 0 0 1 3 3v6a3 3 0 0 1-6 0V5a3 3 0 0 1 3-3z" />
                  <path d="M19 10v1a7 7 0 0 1-14 0v-1" />
                  <line x1="12" y1="19" x2="12" y2="22" />
                  <line x1="8" y1="22" x2="16" y2="22" />
                </svg>
                <span>{{ rec && rec.cid === ch.id
                  ? `松开结束 ${rec.sec.toFixed(1)}s`
                  : (voiceBusy === ch.id ? '保存中…' : '按住说话') }}</span>
              </button>
              <!-- 没麦克风 / 在别处录好了：同一条端点、同一份转码与预算规则 -->
              <label class="upl" title="用现成的音频文件当这个角色语音（wav/mp3/m4a/ogg/webm…）">
                <input type="file" accept="audio/*,.wav,.mp3,.m4a,.aac,.ogg,.opus,.webm" hidden
                       :disabled="voiceBusy === ch.id"
                       @change="onVoiceFile(ch, $event)" />
                ⬆ 语音文件
              </label>
              <template v-if="ch.voice">
                <audio class="voice-play" controls preload="metadata" :src="ch.voice.url"></audio>
                <span class="badge ok small">
                  {{ ch.voice.sec != null ? `已录 ${Number(ch.voice.sec).toFixed(1)}s` : '已录制' }}
                </span>
                <button class="upl del" :disabled="voiceBusy === ch.id"
                        @click="delVoice(ch)">🗑 删除语音</button>
              </template>
              <!-- 录音体检结论（录爆表 / 几乎没在说话）。后台已经自动限幅、自动挑语音最密的
                   一段、自动按官方预算分配长度，但这两条的根因在"怎么录"，只有重录能修 ——
                   不说清楚，用户就只会怀疑模型，或者反复去改台词。 -->
              <p v-if="voiceWarn && voiceWarn.cid === ch.id" class="voiceWarn">
                ⚠ {{ voiceWarn.text }}
              </p>
            </div>
            <div class="toolbar genRow">
              <button class="btn sm primary" :disabled="busy === `gen:${ch.id}`"
                      :title="ch.portrait
                        ? '以现有定妆照为参考重画这一张：脸/发型保持一致，服装与构图按上面的描述重来。'
                          + '花一张图的钱（≈¥0.2），原图会留底，可用「↩ 恢复」退回。'
                        : '按外貌描述生成这一张（还没有图，纯文字生图）。花一张图的钱。'"
                      @click="genAsset('char', ch.id, '角色图', !!ch.portrait)">
                {{ busy === `gen:${ch.id}` ? '排队中…' : (ch.portrait ? '▶ 重画（参考现有图）' : '▶ 生成') }}
              </button>
            </div>
            <div v-if="ch.candidates?.length" class="cands">
              <div v-for="u in ch.candidates" :key="u" class="cand">
                <img :src="u" loading="lazy" :alt="u" />
                <button class="btn sm" :disabled="busy === `${ch.id}:${u.split('/').pop()}`"
                        @click="pickPortrait(ch, u)">
                  {{ busy === `${ch.id}:${u.split('/').pop()}` ? '切换中…' : '✔ 设为定妆照' }}
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- ── 场景图 ──────────────────────────────────────────── -->
      <div v-if="tab === 'scenes'" class="card">
        <h2>场景图</h2>
        <!-- 布局与角色图一致：左边图 + 按钮，右边文字与提示词。两张页面两种排版的话，
             同一个动作（生成/上传/删除/恢复）在两边长得不一样，人就得多想一遍。 -->
        <div v-for="sc in scenes" :key="sc.id" class="char-card">
          <div class="char-main">
            <img v-if="sc.concept" :src="sc.concept" :alt="sc.title" loading="lazy" />
            <div v-else class="missing">缺 scene_{{ sc.id }}.png</div>
            <p v-if="sc.uploaded" class="badge ok small">用户上传</p>
            <label class="upl">
              <input type="file" accept="image/png,image/jpeg,image/webp" hidden
                     @change="onUpload('assets', `scene_${sc.id}.png`, $event)" />
              {{ uploading === `scene_${sc.id}.png` ? '上传中…' : '⬆ 上传' }}
            </label>
            <button v-if="sc.concept" class="upl del"
                    @click="delArtifact('assets', `scene_${sc.id}.png`, '场景图')">🗑 删除</button>
            <button class="upl" title="回到最初生成的那张（不是上一版）"
                    :disabled="busy === `restore:scene_${sc.id}.png`"
                    @click="restoreArtifact('assets', `scene_${sc.id}.png`, '场景图')">↩ 恢复</button>
          </div>
          <div class="char-body">
            <h3>
              <span class="tag">{{ sceneLabel(sc.id) }}</span>
              <span class="editable" title="点击修改标题"
                    v-if="!editKey('scene', sc.id, 'title')"
                    @click="startInline('scene', sc.id, 'title', sc.title)">{{ sc.title }}</span>
              <input v-else class="inline-edit one" autofocus v-model="inline.text"
                     @blur="commitInline" @keydown.esc.prevent="cancelInline"
                     @keydown.enter="commitInline" />
              <span class="muted">·
                <span v-if="!editKey('scene', sc.id, 'location')" class="editable"
                      title="点击修改地点"
                      @click="startInline('scene', sc.id, 'location', sc.location)">{{ sc.location }}</span>
                <input v-else class="inline-edit one" autofocus v-model="inline.text"
                       @blur="commitInline" @keydown.esc.prevent="cancelInline"
                       @keydown.enter="commitInline" />
                · {{ sc.time_of_day }} · {{ sc.shots.length }} 镜</span>
            </h3>
            <p v-if="!editKey('scene', sc.id, 'summary')" class="summary editable"
               title="点击修改剧情梗概"
               @click="startInline('scene', sc.id, 'summary', sc.summary)">{{ sc.summary || '（点击写场景氛围描述）' }}</p>
            <textarea v-else class="inline-edit" rows="2" autofocus spellcheck="false"
                      v-model="inline.text" @blur="commitInline"
                      @keydown.esc.prevent="cancelInline"
                      @keydown.ctrl.enter="commitInline"></textarea>

            <p class="muted small">
              文生图提示词
              <span v-if="sc.bg_prompt_edited" class="badge ok small">已改写</span>
            </p>
            <div v-if="promptEdit !== sc.id" class="bgprompt editable" title="点击修改提示词"
                 @click="startPrompt(sc)">{{ sc.bg_prompt || '（点击写提示词）' }}</div>
            <div v-else>
              <textarea v-model="promptText" class="inline-edit" rows="6" autofocus
                        spellcheck="false" @keydown.esc.prevent="promptEdit = ''"></textarea>
              <div class="toolbar">
                <button class="btn sm primary" @click="savePrompt(sc)">保存</button>
                <button class="btn sm" @click="promptEdit = ''">取消</button>
                <button v-if="sc.bg_prompt_edited" class="btn sm" @click="resetPrompt(sc)">恢复默认</button>
              </div>
            </div>
            <div class="toolbar genRow">
              <button class="btn sm primary" :disabled="busy === `gen:${sc.id}`"
                      :title="sc.concept
                        ? '以现有场景图为参考重画这一张：同一间屋子的结构、陈设与透视保持一致，'
                          + '光线/时段/构图按上面的描述重来。花一张图的钱（≈¥0.2），原图会留底，'
                          + '可用「↩ 恢复」退回。想彻底换一间屋子：先删除这张图，再点生成。'
                        : '按提示词生成这一张（还没有图，纯文字生图）。花一张图的钱。'"
                      @click="genAsset('scene', sc.id, '场景图', !!sc.concept)">
                {{ busy === `gen:${sc.id}` ? '排队中…' : (sc.concept ? '▶ 重画（参考现有图）' : '▶ 生成') }}
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- ── 场景视频：一个场景 = 一段 wan3.0 视频 ───────────────────
           逐镜头片段面板已删除：它展示的是"首帧图 → 单镜头短片"那条老路，
           本项目只保留场景级生成（组内多镜头由模型自己切，口型也是 wan3.0 自带）。
           镜头的画面描述/镜头语言改在场景卡片里点改（同一套 PUT /script 语义）。 -->
      <div v-if="tab === 'shots'">
        <SceneClips :run-id="props.runId" @changed="$emit('changed')" />
      </div>

      <!-- ── 成片 ────────────────────────────────────────────── -->
      <div v-if="tab === 'final'" class="card">
        <div class="cardHead">
          <h2>最终成片</h2>
          <button
            v-if="b.final_video"
            class="btn danger"
            :disabled="deletingFinal"
            @click="delFinal"
          >{{ deletingFinal ? '删除中…' : '🗑 删除成片' }}</button>
        </div>
        <video v-if="b.final_video" class="final" :src="b.final_video" controls></video>
        <p v-else class="muted">尚未合成成片（final/final.mp4）</p>

        <!-- 技术 QC：确定性数值判据（不靠 VLM），量不到的一律单列，不混进"通过" -->
        <template v-if="b.tech_qc">
          <h3>技术 QC</h3>
          <p class="muted">
            <b :class="b.tech_qc.passed ? 'ok' : 'err'">
              {{ b.tech_qc.passed ? '✔ 合格' : '✘ 不合格' }}
            </b>
            · 检查 {{ b.tech_qc.items }} 项素材
          </p>
          <ul v-if="b.tech_qc.failed?.length" class="degs">
            <li v-for="(f, i) in b.tech_qc.failed" :key="'f' + i" class="err">
              <b>{{ f.item }}</b> — {{ f.problem }}
            </li>
          </ul>
          <ul v-if="b.tech_qc.warnings?.length" class="degs">
            <li v-for="(w, i) in b.tech_qc.warnings" :key="'w' + i">
              <b>{{ w.item }}</b> — {{ w.problem }}
            </li>
          </ul>
          <p v-if="b.tech_qc.not_checked?.length" class="muted small">
            未检测：{{ b.tech_qc.not_checked.join('；') }}
          </p>
        </template>
        <p v-if="b.subtitle">
          <a :href="b.subtitle" download>下载字幕 .srt</a>
        </p>
        <h3>一致性度量</h3>
        <p v-if="b.consistency?.summary" class="muted">
          脸 {{ b.consistency.summary.face_consistency }} ·
          服装 {{ b.consistency.summary.outfit_consistency }} ·
          写实 {{ b.consistency.summary.style_photoreal_rate }} ·
          平均色距 {{ b.consistency.summary.mean_hue_dist }} ·
          已测 {{ b.consistency.summary.shots_measured }} 镜 ·
          评审可信 {{ b.consistency.judge_trusted }}
        </p>
        <!-- 三档出厂都度量（consistency_metric 与分辨率无关，2026-10-12 裁定；锁脸也无关，2026-10-17），
             所以"没有报告"只剩两个原因，都不该被写成"480P 天生没有" -->
        <p v-else class="muted">无一致性报告（本档未开度量，或还没跑到度量这一步）</p>
        <template v-if="b.degradations?.length">
          <h3>本次降级记录（{{ b.degradations.length }} 条）</h3>
          <ul class="degs">
            <li v-for="(d, i) in b.degradations" :key="i">
              <b>{{ d.node }} · {{ d.what }}</b> — {{ d.why }}
              <span class="muted">（影响：{{ d.impact }}）</span>
            </li>
          </ul>
        </template>
      </div>
    </template>
  </div>
</template>
