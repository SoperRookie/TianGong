/* 文档模块 → 项目模块（后端 app/module_links.py）：任务详情的 module_links = { 文档模块名: { module_id, path, match } }。
   测试点 / 用例上的模块名是按需求文档章节起的，左侧模块树的筛选与计数按它归属的项目模块算（选上级模块连下级一起算）。 */
import { computed, onBeforeUnmount } from 'vue'

export const MATCH_TEXT = { manual: '人工指定', exact: '自动对应 · 名称一致', name: '自动对应 · 名称一致', parent: '自动对应 · 只对上了上级模块', fuzzy: '自动对应 · 名称相近', none: '未归属' }
/** 自动对应里把握不大的（建议人工看一眼） */
export const looseMatch = link => !!link && ['parent', 'fuzzy'].includes(link.match)

/** 选中的树节点 id → 它和全部下级的 id 集合；'none' 原样返回；没选返回 null */
export function wantedIds(scope) {
  const id = scope.moduleId
  if (!id) return null
  if (id === 'none') return 'none'
  const ids = new Set([id])
  const walk = n => (n.children || []).forEach(c => { ids.add(c.module_id); walk(c) })
  const node = scope.flatModules.find(n => n.module_id === id)
  if (node) walk(node)
  return ids
}
/** 模块所在的端的 key（一路往上找到端节点）；不在任何端下面返回空串 */
export function terminalOfModule(scope, id) {
  const map = new Map(scope.flatModules.map(n => [n.module_id, n]))
  const seen = new Set()
  for (let cur = map.get(id); cur && !seen.has(cur.module_id); cur = map.get(cur.parent_id)) {
    if (cur.kind === 'terminal') return cur.terminal_key || cur.name
    seen.add(cur.module_id)
  }
  return ''
}
export function idMatch(moduleId, wanted) { return !wanted || (wanted === 'none' ? !moduleId : wanted.has(moduleId)) }

/* ---- 任务列表（设计任务页、审核页的任务选择列表）：任务列表接口每个任务带 module_ids / unlinked / terminals ---- */
/** 任务在不在左侧选中的端 / 模块里 */
export function taskInScope(t, scope) {
  if (scope.terminal && !(t.terminals || []).includes(scope.terminal)) return false
  const wanted = wantedIds(scope)
  return !wanted || (wanted === 'none' ? !!t.unlinked : (t.module_ids || []).some(id => wanted.has(id)))
}
/** 按任务数给模块树计数：一个任务落在哪些模块上，这些模块和它们的各级上级（含端）各记一次——上级的数量是「它下面有几个任务」，
    不是下级数量相加（一个任务常常跨几个模块）。写进 scope.moduleNodeCounts。 */
export function taskNodeCounts(list, scope) {
  const parent = new Map(scope.flatModules.map(n => [n.module_id, n.parent_id]))
  const byNode = {}
  let total = 0, unlinked = 0
  for (const t of list) {
    if (scope.terminal && !(t.terminals || []).includes(scope.terminal)) continue
    total++
    if (t.unlinked) unlinked++
    const hit = new Set()
    for (const id of t.module_ids || []) for (let cur = id; cur && !hit.has(cur); cur = parent.get(cur)) hit.add(cur)
    for (const id of hit) byNode[id] = (byNode[id] || 0) + 1
  }
  return { byNode, total, unlinked }
}

/** 审核工作台用：task 为任务详情的 ref。离开页面时清掉树上的计数，「未归属」这个只在本类页面有意义的筛选也一并清掉。 */
export function useModuleLinks(task, scope) {
  const links = computed(() => task.value?.module_links || {})
  const linkOf = m => links.value[String(m || '').trim()] || { module_id: '', path: '', match: 'none' }
  const wanted = computed(() => wantedIds(scope))
  const inModule = m => idMatch(linkOf(m).module_id, wanted.value)
  /** 把一批条目（各带 module）按归属写到树上的计数 */
  function writeCounts(rows) {
    const counts = {}
    for (const r of rows) { const id = linkOf(r.module).module_id; counts[id] = (counts[id] || 0) + 1 }
    scope.moduleIdCounts = counts
  }
  onBeforeUnmount(() => { scope.moduleIdCounts = null; if (scope.moduleId === 'none') scope.setModule('') })
  return { links, linkOf, inModule, writeCounts }
}
