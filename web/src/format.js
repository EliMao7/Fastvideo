// 展示层的名字改写：**后端 id 一律不动**（scene_1 仍是 scene_1，血缘/文件名/接口都靠它），
// 只在界面上说人话。改这里不会影响任何落盘路径或 API 契约。

/** scene_1 → 场景1；scene_1p2 → 场景1 · 分镜2；s2 → 场景2；认不出的原样返回（宁可不改，不可改错）。
 *
 *  分镜后缀来自 `scenegroup._split_oversized`：一个场景（= 一个时空）超过 25 秒就按镜头
 *  边界切成多个分镜，产物名是 `scene_1p1.mp4`…。以前这里只认 `scene_1`，于是卡片上
 *  直接印着 "scene_1p2" —— 看不出它属于场景1，也看不出它是第几段。
 */
export function sceneLabel(id) {
  const s = String(id || '')
  const m = s.match(/^(?:scene_|s)(\d+)(?:p(\d+))?$/i)
  if (!m) return s
  return m[2] ? `场景${m[1]} · 分镜${m[2]}` : `场景${m[1]}`
}

/** 一批 id 的展示串（步骤条的"缺/待重做"清单用）。 */
export function sceneLabels(ids) {
  return (ids || []).map((x) => sceneLabel(x)).join(', ')
}
