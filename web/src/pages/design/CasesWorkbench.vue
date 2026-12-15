<script setup>
/* 用例审核工作台（路由 cases，tid 可选）：与测试点审核同一套壳，详情换成用例卡；按端页签在工作台上方；
   键盘流 j / k / a / r / e / d / space / u；驳回后 AI 定点修改 → 提案逐项接受；⋯ 收纳新增 / 复制 / 导入 / 查重 / 导出；页签：用例 / 重复对 / 修改提案 / 评审记录。 */
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '@/api/client'
import { useLoad } from '@/utils/useLoad'
import { useKeys } from '@/utils/useKeys'
import { usePager, groupRows, makeSetQ } from '@/utils/usePager'
import { useScopeStore } from '@/stores/scope'
import { useAuthStore } from '@/stores/auth'
import { useUiStore } from '@/stores/ui'
import { useBadgeStore } from '@/stores/badge'
import { terminalLabel } from '@/utils/terminals'
import { PRIORITIES } from '@/utils/status'
import { fmtTime } from '@/utils/format'
import { TgSeg, TgTabs, TgEmpty, TgDropdown, TgDialog, TgField, TgBadge, TgPrio, TgPager } from '@/components/ui'
import WbShell from './components/WbShell.vue'
import WbTaskPicker from './components/WbTaskPicker.vue'
import WbRejectForm from './components/WbRejectForm.vue'
import WbFixProposals from './components/WbFixProposals.vue'
import WbDupPairs from './components/WbDupPairs.vue'
import WbImportDialog from './components/WbImportDialog.vue'
import WbMinder from './components/WbMinder.vue'
import PointChat from './components/PointChat.vue'
import CaseDetail from './components/CaseDetail.vue'
import CaseNewDialog from './components/CaseNewDialog.vue'
import { useReviewSession, nextPendingId, sourceText } from './components/WbSession'
import WbModuleLinkDialog from './components/WbModuleLinkDialog.vue'
import WbModuleLinkBatchDialog from './components/WbModuleLinkBatchDialog.vue'
import { useModuleLinks, looseMatch, MATCH_TEXT } from './components/moduleLinks'

const route = useRoute(), router = useRouter(), scope = useScopeStore(), auth = useAuthStore(), ui = useUiStore(), badge = useBadgeStore()
const tid = computed(() => route.params.tid || '')
const session = useReviewSession()

/* ---------- 数据 ---------- */
const { data: task, loading, error, reload } = useLoad(() => api.get(`/api/v1/tasks/${tid.value}`), { deps: [tid], immediate: false })
watch(tid, v => { if (v) reload() }, { immediate: true })
const project = computed(() => task.value?.context?.project || scope.project)
const can = a => auth.can(project.value, a)
const completed = computed(() => task.value?.status === 'completed')
const canReview = computed(() => can('case.review') && completed.value), canEdit = computed(() => can('case.edit') && completed.value), canAi = computed(() => can('case.ai') && completed.value), canExport = computed(() => can('case.export'))
const canDelete = computed(() => canEdit.value && auth.has('data.delete'))
const me = computed(() => auth.me)
const taskTitle = computed(() => task.value?.context?.requirement_title || (task.value?.sources || []).join('、') || tid.value)
const DEFAULT_RV = { status: 'pending', comment: '', reject_count: 0, locked: false }
const cases = computed(() => (task.value?.result?.cases || []).map(c => ({ ...c, rv: task.value.case_reviews?.[c.uid] || DEFAULT_RV, st: (task.value.case_reviews?.[c.uid] || DEFAULT_RV).status || 'pending', terminal: task.value.case_terminals?.[c.uid] || 'other' })))
const modules = computed(() => [...new Set(cases.value.map(c => c.module))])
const pointMap = computed(() => { const m = {}; for (const e of task.value?.analysis?.test_points || []) for (const p of e.points || []) if (p?.tp_id) m[p.tp_id] = p.point; return m })
const pointText = id => pointMap.value[id] || ''

/* ---------- URL 状态 ---------- */
const setQ = makeSetQ(route, router)
const tab = computed({ get: () => route.query.tab || 'cases', set: v => setQ({ tab: v === 'cases' ? '' : v, sel: '', page: '' }) })
const filter = computed({ get: () => route.query.filter || 'pending', set: v => setQ({ filter: v === 'pending' ? '' : v, page: '' }) })
const terminal = computed({ get: () => route.query.terminal ?? scope.terminal ?? '', set: v => { setQ({ terminal: v, page: '' }); if (scope.terminal !== v) scope.setTerminal(v) } })
watch(() => scope.terminal, v => { if ((route.query.terminal || '') !== (v || '')) setQ({ terminal: v, page: '' }) })
const sel = computed({ get: () => route.query.sel || '', set: v => setQ({ sel: v }) })
const page = computed({ get: () => Math.max(1, +route.query.page || 1), set: v => setQ({ page: v > 1 ? String(v) : '' }) })
const q = ref(''), prio = ref('')

/* ---------- 筛选 ---------- */
/* 模块筛选：按文档模块归属的项目模块比（选上级模块连下级一起算；「未归属」= 没对上模块树的） */
const { links, linkOf, inModule, writeCounts } = useModuleLinks(task, scope)
const linkDlg = ref({ open: false, module: '' })
const batchLink = ref(false)
const linkCounts = computed(() => { const o = {}; cases.value.forEach(x => { o[x.module] = (o[x.module] || 0) + 1 }); return o })
const unlinkedN = computed(() => Object.values(links.value).filter(l => !l.module_id).length)
const inScope = computed(() => cases.value.filter(c => inModule(c.module) && (!terminal.value || c.terminal === terminal.value)))
const stat = computed(() => ({ total: inScope.value.length, pending: inScope.value.filter(c => c.st === 'pending').length, approved: inScope.value.filter(c => c.st === 'approved').length, rejected: inScope.value.filter(c => c.st === 'rejected').length, draft: inScope.value.filter(c => c.st === 'draft').length }))
const shown = computed(() => {
  const kw = q.value.trim().toLowerCase()
  return inScope.value.filter(c => (filter.value === 'all' || c.st === filter.value) && (!prio.value || c.priority === prio.value)
    && (!kw || `${c.case_id} ${c.title} ${c.module} ${c.keywords || ''} ${c.precondition || ''} ${(c.point_ids || []).join(' ')} ${(c.steps || []).map(s => `${s.action} ${s.expected}`).join(' ')}`.toLowerCase().includes(kw)))
})
/* 左列表分页：按筛选结果切片再按模块分组；选中项变化时翻到它所在页，翻页时选中新页第一条；搜索 / 优先级 / 模块筛选变化回第 1 页 */
const { size: pageSize, total: pageTotal, cur: curPage, rows: pageCases, pageOf } = usePager(shown, { page })
watch([q, prio, () => scope.moduleId], () => { if (page.value !== 1 && tab.value === 'cases') page.value = 1 })
const groups = computed(() => groupRows(pageCases.value, c => c.module))
/* 脑图视图：需求 → 模块 → 用例（优先级 / 状态）→ 前置条件、步骤 → 预期；画的是当前筛选的全部（不分页），点节点在右侧审核 */
const view = computed({ get: () => (route.query.view === 'mind' ? 'mind' : 'list'), set: v => setQ({ view: v === 'mind' ? 'mind' : '' }) })
const ST_TEXT = { pending: '待审核', approved: '已通过', rejected: '已驳回', draft: '草稿' }
const mindRoot = computed(() => {
  if (view.value !== 'mind' || !shown.value.length) return null
  const light = shown.value.length > 150   // 超过 150 条只画到用例标题，不展开前置 / 步骤，否则布局会卡几十秒
  return { data: { text: `${taskTitle.value}（${shown.value.length} 条）` }, children: groupRows(shown.value, c => c.module).map(([m, list]) => ({
    data: { text: `${m || '（未分模块）'}（${list.length}）` },
    children: list.map(c => ({
      data: { text: c.title || c.case_id, key: c.uid, resource: [c.priority || 'P?', ST_TEXT[c.st] || '待审核'], expandState: 'collapse' },
      children: light ? [] : [
        ...(c.precondition ? [{ data: { text: c.precondition, resource: ['前置条件'] } }] : []),
        ...(c.steps || []).map(x => ({ data: { text: x.action }, children: x.expected ? [{ data: { text: x.expected, resource: ['预期'] } }] : [] })),
      ],
    })),
  })) }
})
const cur = computed(() => cases.value.find(c => c.uid === sel.value) || null)
let located = false
watch([pageCases, loading, tab], () => {   // 带上 tab：从别的页签切回来时重新选中第一条
  if (loading.value || tab.value !== 'cases') return
  const onPage = pageCases.value.some(c => c.uid === sel.value)
  if (!located) { located = true; if (sel.value && !onPage && shown.value.some(c => c.uid === sel.value)) { page.value = pageOf(c => c.uid === sel.value); return } }
  if (!cur.value || !onPage) { const first = pageCases.value[0]; if (first && first.uid !== sel.value) sel.value = first.uid }
})
function goPage(p) { setQ({ page: p > 1 ? String(p) : '', sel: '' }) }
watch([cases, () => task.value?.module_links], () => { if (task.value) writeCounts(cases.value) }, { immediate: true })
onBeforeUnmount(() => { stopEditing() })
const terminalTabs = computed(() => {
  const cnt = {}; cases.value.forEach(c => { cnt[c.terminal] = (cnt[c.terminal] || 0) + 1 })
  return [{ key: '', label: '全部端', count: cases.value.length }, ...(task.value?.terminals || []).filter(t => cnt[t.key]).map(t => ({ key: t.key, label: t.label, count: cnt[t.key] }))]
})
const curLog = computed(() => (task.value?.review_log || []).filter(l => l.uid === cur.value?.uid))
const holder = computed(() => (task.value?.editing || []).find(e => e.kind === 'case' && e.entity_id === cur.value?.uid && e.by !== me.value) || null)

/* ---------- 审核动作 ---------- */
const mode = ref(''), busy = ref(false), hints = ref([]), conflict = ref('')
const checked = ref(new Set())
const scrollTo = id => setTimeout(() => document.querySelector(`[data-uid="${id}"]`)?.scrollIntoView({ block: 'nearest' }), 30)
function select(id) { const p = pageOf(x => x.uid === id); setQ({ sel: id, page: p > 1 ? String(p) : '' }); mode.value = ''; scrollTo(id) }
function move(d) { const list = shown.value; if (!list.length) return; const i = list.findIndex(c => c.uid === sel.value); select(list[(i + d + list.length) % list.length].uid) }
function fail(e, prefix = '') { if (e.status === 409) { conflict.value = e.message; session.note(`${prefix}冲突：${e.message}`, 'err') } else session.note(`${prefix}失败：${e.message}`, 'err') }
/* 只改了审核状态的评审（通过 / 驳回 / 解锁 / 提交）：接口带回变化的部分，就地更新；改了内容或删了用例的仍整份重拉 */
function applyPatch(patch) {
  if (!patch || !task.value) return false
  task.value = { ...task.value, case_reviews: { ...(task.value.case_reviews || {}), ...(patch.case_reviews || {}) }, review_log: [...(task.value.review_log || []), ...(patch.review_log || [])] }
  return true
}
async function review(items) {
  busy.value = true
  try { const r = await api.post(`/api/v1/tasks/${tid.value}/review`, { items }); hints.value = r.review?.hints || []; conflict.value = ''; if (!applyPatch(r.patch)) await reload(true); badge.refresh?.(true); return r } finally { busy.value = false }
}
const nextOf = c => nextPendingId(shown.value, c.uid, 'uid', x => x.st === 'pending' && x.uid !== c.uid)
const byId = id => cases.value.find(c => c.case_id === id)
async function approve(c = cur.value) {
  if (!c || !canReview.value || c.st === 'approved') return
  if (c.st === 'draft') return submitDraft(c)
  const nx = nextOf(c)
  try { await review([{ case_id: c.case_id, action: 'approve' }]); session.done(`通过 ${c.case_id}`, async () => { await review([{ case_id: c.case_id, action: 'unlock' }]); select(c.uid) }, c.uid); session.note(`已通过并锁定 ${c.case_id}`); mode.value = ''; if (nx) select(nx) } catch (e) { fail(e, '通过') }
}
async function submitDraft(c = cur.value) {
  if (!c || c.st !== 'draft') return
  try { await review([{ case_id: c.case_id, action: 'submit' }]); session.done(`提交评审 ${c.case_id}`); session.note(`${c.case_id} 已提交评审（草稿 → 待审核）`) } catch (e) { fail(e, '提交') }
}
async function saveHours(hours, c = cur.value) {
  if (!c) return
  try { await api.post(`/api/v1/tasks/${tid.value}/cases/hours`, { items: { [c.uid]: hours } }); await reload(true); session.note(`${c.case_id} 预计工时 ${hours || '已清空'}${hours ? ' 小时' : ''}`) } catch (e) { fail(e, '保存工时') }
}
async function reject(payload, c = cur.value) {
  if (!c) return
  const nx = nextOf(c)
  try {
    const r = await review([{ case_id: c.case_id, action: 'reject', ...payload }])
    session.done(`驳回 ${c.case_id}`, async () => { await review([{ case_id: c.case_id, action: 'unlock' }]); select(c.uid) }, c.uid)
    const h = r.review?.hints || []
    session.note(`已驳回 ${c.case_id}${h.length ? ' · 已连续多次驳回，建议人工介入' : ''}`, h.length ? 'warn' : ''); mode.value = ''; if (nx) select(nx)
  } catch (e) { fail(e, '驳回') }
}
async function unlock(c = cur.value) {
  if (!c) return
  try { await review([{ case_id: c.case_id, action: 'unlock' }]); session.done(`解锁 ${c.case_id}`, async () => { await review([{ case_id: c.case_id, action: 'approve' }]); select(c.uid) }, c.uid); session.note(`已解锁 ${c.case_id}，回到待审核`) } catch (e) { fail(e, '解锁') }
}
async function remove(c = cur.value) {
  if (!c || !canDelete.value) return
  if (!await ui.confirm('删除用例', `删除 ${c.case_id}「${c.title}」？将移入回收站（可恢复），删除后重排编号。`, { ok: '删除', danger: true })) return
  const nx = nextPendingId(shown.value, c.uid, 'uid', x => x.uid !== c.uid)
  try {
    await review([{ case_id: c.case_id, action: 'delete' }])
    session.done(`删除 ${c.case_id}`, async () => {
      const bin = await api.get(`/api/v1/tasks/${tid.value}/recycle-bin`)
      const item = (bin.items || []).find(x => x.kind === 'case' && x.entity_id === c.uid)
      if (!item) throw new Error('回收站里找不到该用例')
      await api.post(`/api/v1/tasks/${tid.value}/recycle-bin/restore`, { item_id: item.id }); await reload(true); select(c.uid)
    }, c.uid)
    session.note(`已删除 ${c.case_id}（入回收站）`); if (nx) select(nx)
  } catch (e) { fail(e, '删除') }
}
let editingId = ''
async function startEdit() {
  if (!cur.value || !canEdit.value) return
  mode.value = 'edit'; editingId = cur.value.uid
  try { const d = await api.post(`/api/v1/tasks/${tid.value}/editing`, { kind: 'case', entity_id: editingId, action: 'start' }); if (d.holder) session.note(`${d.holder.by} 正在编辑此用例，注意保存冲突`, 'warn') } catch { /* 占用提示失败不影响编辑 */ }
}
function stopEditing() { if (editingId) { api.post(`/api/v1/tasks/${tid.value}/editing`, { kind: 'case', entity_id: editingId, action: 'stop' }).catch(() => {}); editingId = '' } }
function cancelEdit() { mode.value = ''; stopEditing() }
async function saveEdit({ case: edited, feedback, base_version }) {
  const c = cur.value; if (!c) return
  const { rv, st, terminal: _t, ...before } = c
  const body = { ...edited }; delete body.rv; delete body.st; delete body.terminal
  try {
    await review([{ case_id: c.case_id, action: 'modify', case: body, feedback, base_version }])
    session.done(`修改 ${c.case_id}`, async () => { const now = byId(c.case_id) || cases.value.find(x => x.uid === c.uid); await review([{ case_id: now?.case_id || c.case_id, action: 'modify', case: before, feedback: '撤销修改', base_version: now?.version }]); select(c.uid) }, c.uid)
    session.note(`已保存 ${c.case_id}，版本 v${(c.version || 1) + 1}，人工定稿即通过并锁定`); cancelEdit()
  } catch (e) { fail(e, '保存') }
}
async function copyCase(c = cur.value) {
  if (!c || !canEdit.value) return
  try { busy.value = true; const r = await api.post(`/api/v1/tasks/${tid.value}/cases/${c.uid}/copy`, {}); await reload(true); session.note(`已复制为 ${r.case.case_id}（草稿）`); filter.value = 'draft'; select(r.case.uid) } catch (e) { fail(e, '复制') } finally { busy.value = false }
}
function toggleCheck(id = sel.value) { if (!id) return; const s = new Set(checked.value); s.has(id) ? s.delete(id) : s.add(id); checked.value = s }
function toggleModule(m) { const ids = (groups.value.find(([k]) => k === m) || [, []])[1].map(c => c.uid); const s = new Set(checked.value); const all = ids.every(i => s.has(i)); ids.forEach(i => all ? s.delete(i) : s.add(i)); checked.value = s }
/* 一键全选：勾选当前筛选结果的全部条目（含其他页）；已全选时再点取消。只选本页另给入口。 */
const allChecked = computed(() => shown.value.length > 0 && shown.value.every(x => checked.value.has(x.uid)))
const someChecked = computed(() => shown.value.some(x => checked.value.has(x.uid)))
function toggleAll() { const s = new Set(checked.value), all = allChecked.value; shown.value.forEach(x => all ? s.delete(x.uid) : s.add(x.uid)); checked.value = s }
function checkPage() { const s = new Set(checked.value); pageCases.value.forEach(x => s.add(x.uid)); checked.value = s }
const checkedCases = computed(() => [...checked.value].map(id => cases.value.find(c => c.uid === id)).filter(Boolean))
async function batchReview(action, payload = {}) {
  const list = checkedCases.value.filter(c => action === 'approve' ? c.st !== 'approved' && c.st !== 'draft' : action === 'reject' ? c.st !== 'draft' : true); if (!list.length) { session.note('没有可操作的选中项', 'warn'); return }
  try {
    await review(list.map(c => ({ case_id: c.case_id, action, ...payload })))
    const label = { approve: '通过', reject: '驳回' }[action] || action
    session.done(`批量${label} ${list.length} 条`, async () => { await review(list.map(c => ({ case_id: c.case_id, action: 'unlock' }))) })
    session.note(`已批量${label} ${list.length} 条（批量原子）`); checked.value = new Set(); mode.value = ''
  } catch (e) { fail(e, '批量') }
}
/* 批量解锁：只动勾选里已通过锁定的，回到待评审；其余状态的不受影响 */
const checkedLocked = computed(() => checkedCases.value.filter(c => c.st === 'approved'))
async function batchUnlock() {
  const list = checkedLocked.value, total = checkedCases.value.length; if (!list.length) { session.note('勾选的用例里没有已通过的', 'warn'); return }
  try {
    await review(list.map(c => ({ case_id: c.case_id, action: 'unlock' })))
    session.done(`批量解锁 ${list.length} 条`, async () => { await review(list.map(c => ({ case_id: c.case_id, action: 'approve' }))) })
    session.note(`已解锁 ${list.length} 条，回到待评审${list.length < total ? `（其余 ${total - list.length} 条不是已通过，未动）` : ''}`); checked.value = new Set(); mode.value = ''
  } catch (e) { fail(e, '批量解锁') }
}
const batchOpen = ref(false), batch = ref({ action: 'set_priority', value: 'P1' })
async function batchMaintain(action, value = '') {
  const list = checkedCases.value; if (!list.length) return
  if (action === 'delete' && !await ui.confirm('批量删除', `删除选中的 ${list.length} 条用例？将移入回收站，可恢复。`, { ok: '删除', danger: true })) return
  const base = {}; list.forEach(c => { base[c.uid] = c.version || 1 })
  busy.value = true
  try {
    const r = await api.post(`/api/v1/tasks/${tid.value}/cases/batch`, { uids: list.map(c => c.uid), action, value, base_versions: base })
    await reload(true)
    let msg = `已处理 ${r.applied.length} 条`
    if (r.conflicts.length) msg += `，${r.conflicts.length} 条被他人修改过已跳过（请刷新后重试）`
    if (r.skipped.length) msg += `，${r.skipped.length} 条跳过：${[...new Set(r.skipped.map(x => x.reason))].join('；')}`
    session.done(`批量维护 ${r.applied.length} 条`); session.note(msg, r.conflicts.length || r.skipped.length ? 'warn' : ''); checked.value = new Set(); batchOpen.value = false
  } catch (e) { fail(e, '批量维护') } finally { busy.value = false }
}
async function undo() { const h = await session.undoLast(); if (h?.id) select(h.id) }

/* ---------- 键盘流 ---------- */
const newOpen = ref(false), importOpen = ref(false)
const chatOpen = ref(false)   // AI 对话窗口（浮动，不挡列表）
async function chatChanged() { await reload(true); badge.refresh?.(true) }
const dialogOpen = computed(() => newOpen.value || importOpen.value || batchOpen.value || !!ui.dialog || ui.search)
useKeys({
  j: () => move(1), k: () => move(-1),
  a: () => approve(), r: () => { if (!cur.value || !canReview.value || ['approved', 'draft'].includes(cur.value.st)) return; mode.value = mode.value === 'reject' ? '' : 'reject' },
  e: () => startEdit(), d: () => remove(), space: () => toggleCheck(), u: undo,
  escape: () => { if (mode.value && mode.value !== 'edit') mode.value = '' },
}, { enabled: () => tab.value === 'cases' && !dialogOpen.value && mode.value !== 'edit' })

/* ---------- AI 定点修改 / 查重 / 工具 ---------- */
async function tool(label, fn, after) {
  busy.value = true; session.note(`${label}执行中…`)
  try { const r = await fn(); await reload(true); session.note(after ? after(r) : `${label}完成`) } catch (e) { session.note(`${label}失败：${e.message}`, 'err'); ui.error(e) } finally { busy.value = false }
}
const post = (path, body) => api.post(`/api/v1/tasks/${tid.value}${path}`, body ?? {})
const fixCases = () => tool('AI 定点修改', () => post('/cases/fix'), r => { if (r.pending_fix) tab.value = 'fix'; return r.pending_fix ? `AI 产出 ${r.pending_fix.proposals.length} 条修改提案，请逐项确认` : (r.message || '无提案') })
const confirmFix = decisions => tool('提案确认', () => post('/fix/confirm', { decisions }), r => `提案确认完成：应用 ${r.applied || 0} 条 / 拒绝 ${r.rejected || 0} 条`)
const dupCheck = () => tool('用例查重', () => post('/cases/dup-check'), r => { const n = (r.case_dup_pairs || []).filter(x => x.status === 'open').length; if (n) tab.value = 'dup'; return `查重完成：候选 ${r.candidates} 对，${n} 组待处置` })
const dupAct = ({ key, action, note }) => tool(action === 'ignore' ? '忽略重复对' : '重开重复对', () => post(`/cases/dup-pairs/${encodeURIComponent(key)}`, { action, note }))
const dupDelete = async id => { const c = byId(id); if (c) await remove(c) }
const addCase = body => tool('新增用例', () => post('/cases', body), r => { newOpen.value = false; filter.value = 'draft'; select(r.case.uid); return `已新增 ${r.case.case_id}（草稿，提交评审后进入待审核）` })
const importNote = r => [`已导入 ${r.imported} 条草稿`, r.points_imported ? `${r.points_imported} 条没有步骤的作为测试点导入` + (r.ai_filling ? `（${r.ai_filling} 条 AI 正在补齐，完成后进入待审）` : '（在测试点审核页待审核）') : '', r.duplicates ? `${r.duplicates} 条标题重复需人工处理` : '', r.skipped ? `跳过 ${r.skipped} 行` : ''].filter(Boolean).join('，')
const imported = r => { if (r.points_imported && !r.imported && !r.ai_filling) { ui.toast(importNote(r)); router.push({ name: 'points', params: { tid: tid.value } }); return } reload(true); filter.value = r.imported ? 'draft' : 'all'; session.note(importNote(r), r.duplicates ? 'warn' : '') }
/* 后台生成中（导入的测试点交 AI 补齐 / 新通过的测试点增量生成）：轮询到任务回到已完成 */
const generating = computed(() => ['running', 'queued'].includes(task.value?.status))
let pollTimer = null
watch(() => [task.value?.status, task.value?.progress], () => { clearTimeout(pollTimer); if (generating.value) pollTimer = setTimeout(() => reload(true), 4000) }, { immediate: true })
watch(generating, (now, was) => { if (was && !now && task.value?.status === 'completed') session.note(task.value.error ? `AI 生成没有完成：${task.value.error}` : 'AI 生成完成，新用例已进入待审', task.value.error ? 'err' : '') })
onBeforeUnmount(() => clearTimeout(pollTimer))
/* 需人工处理：在待处置的疑似重复对里的用例（导入时标题重复的会直接进来） */
const dupUids = computed(() => { const s = new Set(); for (const d of task.value?.case_dup_pairs || []) if (d.status === 'open') { if (d.a_uid) s.add(d.a_uid); if (d.b_uid) s.add(d.b_uid) } return s })
function openDupOf(uid) { const d = (task.value?.case_dup_pairs || []).find(x => x.status === 'open' && (x.a_uid === uid || x.b_uid === uid)); if (d) setQ({ tab: 'dup', sel: d.key, page: '' }) }
async function exportCases(fmt, scopeArg, layout = '') {
  try { const name = await api.download(`/api/v1/tasks/${tid.value}/files/${fmt}`, '', { scope: scopeArg, terminal: terminal.value, layout }); session.note(`已导出 ${name}`) } catch (e) { ui.error(e) }
}
const moreItems = computed(() => [
  { label: '新增用例…', hint: '草稿', action: () => { newOpen.value = true }, disabled: !canEdit.value },
  { label: '复制当前用例', action: () => copyCase(), disabled: !canEdit.value || !cur.value },
  { label: '表格导入…', hint: 'Excel / CSV / XMind', action: () => { importOpen.value = true }, disabled: !canEdit.value },
  { label: '下载导入模板', action: () => api.download('/api/v1/cases/import-template', '用例导入模板.xlsx').catch(ui.error) },
  { divider: true },
  { label: '用例查重', hint: '文字初筛 + 语义裁判', action: dupCheck, disabled: !canAi.value || busy.value },
  { label: 'AI 定点修改驳回用例', action: fixCases, disabled: !canAi.value || busy.value || !stat.rejected || !!pf.value },
  { divider: true },
  { label: '导出 xlsx', hint: terminal.value ? terminalLabel(terminal.value) : '全部端', action: () => exportCases('xlsx', 'all'), disabled: !canExport.value },
  { label: '导出 csv', action: () => exportCases('csv', 'all'), disabled: !canExport.value },
  { label: '导出 xmind', action: () => exportCases('xmind', 'all'), disabled: !canExport.value },
  { label: '导出 xmind（紧凑）', action: () => exportCases('xmind', 'all', 'compact'), disabled: !canExport.value },
  { label: '只导正式用例 xlsx', action: () => exportCases('xlsx', 'approved'), disabled: !canExport.value },
])
const pf = computed(() => task.value?.pending_fix?.kind === 'cases' ? task.value.pending_fix : null)
const lastFix = computed(() => [...(task.value?.fix_log || [])].reverse().find(f => f.kind === 'cases') || null)
const openDup = computed(() => (task.value?.case_dup_pairs || []).filter(d => d.status === 'open').length)
const logs = computed(() => [...(task.value?.review_log || [])].reverse())
const logSel = computed(() => logs.value[Number(route.query.sel) || 0] || null)
const logIdx = computed(() => logs.value.map((l, i) => ({ l, i })))
const { size: logSize, total: logTotal, cur: logPage, rows: pageLogs, pageOf: logPageOf } = usePager(logIdx, { page })
function goLogPage(p) { setQ({ page: p > 1 ? String(p) : '', sel: String((p - 1) * logSize.value) }) }
watch([pageLogs, loading], () => { if (loading.value || tab.value !== 'log' || !logs.value.length) return; const i = Number(route.query.sel) || 0; if (!pageLogs.value.some(x => x.i === i)) page.value = logPageOf(x => x.i === i) || 1 })
const ACTS = { approve: '通过', reject: '驳回', modify: '修改', delete: '删除', unlock: '解锁', submit: '提交评审', restore: '恢复版本', restore_bin: '回收站恢复', final: '终稿覆盖' }
const tabs = computed(() => [
  { key: 'cases', label: '用例', count: cases.value.length }, { key: 'dup', label: '疑似重复', count: openDup.value },
  { key: 'fix', label: '修改提案', count: pf.value ? pf.value.proposals.length : undefined }, { key: 'log', label: '评审记录', count: (task.value?.review_log || []).length },
])
const offline = computed(() => task.value?.offline_review || null)
const KEYS = [['j', ''], ['k', '移动'], ['a', '通过'], ['r', '驳回'], ['e', '修改'], ['d', '删除'], ['space', '勾选'], ['?', '说明']]
</script>
<template>
  <WbTaskPicker v-if="!tid" kind="case" />
  <template v-else>
    <div v-if="error" class="err-box">{{ error.message }}</div>
    <div v-else-if="!task" class="page-loading"><span class="spinner" /> 加载任务…</div>
    <WbShell v-else title="用例审核" badge="审核用例" :mind="tab === 'cases' && view === 'mind'" :back-to="{ name: 'design-detail', params: { id: tid } }" :back-label="taskTitle" :task-status="task.status"
      :stats="[['用例', stat.total], ['待审', stat.pending], ['正式', stat.approved], ['驳回', stat.rejected], ...(stat.draft ? [['草稿', stat.draft]] : [])]"
      :processed="session.processed.value" :elapsed="session.elapsed.value" :msg="session.msg.value" :msg-kind="session.msgKind.value" :keys="KEYS" :can-undo="session.history.value.length > 0"
      :checked="tab === 'cases' ? checked.size : 0" @undo="undo" @clear="checked = new Set()">
      <template #actions>
        <span v-if="stat.pending" class="warn">还有 {{ stat.pending }} 条待审</span>
        <span v-else-if="stat.total" class="badge green">待审已清零</span>
        <button v-if="stat.rejected && canAi && !pf" type="button" class="btn" :disabled="busy" @click="fixCases">AI 定点修改（{{ stat.rejected }}）</button>
        <button v-else-if="pf" type="button" class="btn" @click="tab = 'fix'">确认 AI 提案（{{ pf.proposals.length }}）</button>
        <button v-if="completed && cases.length" type="button" class="btn" :class="{ primary: chatOpen }" title="用一句话提要求，AI 给出修改 / 新增 / 删除提案，确认后才生效" @click="chatOpen = !chatOpen">AI 对话</button>
        <router-link class="btn primary lg" :to="{ name: 'caselib', query: { project: project } }" title="已通过的正式用例进入用例库，可加入测试计划">用例库 / 加入计划</router-link>
        <TgDropdown label="⋯" :items="moreItems" />
      </template>
      <template #banner>
        <div v-if="generating" class="information mb"><span class="spinner" /><span>AI 正在为测试点生成用例（导入时没有步骤的行由 AI 补齐步骤与预期），完成后自动刷新，新用例进入待审；生成期间不能编辑和审核。<router-link :to="{ name: 'points', params: { tid } }">看测试点 →</router-link></span></div>
        <div v-else-if="!completed" class="information mb">任务状态「{{ task.status }}」，用例评审只在任务完成后可用。<router-link :to="{ name: 'points', params: { tid } }">去测试点审核 →</router-link></div>
        <div v-if="offline" class="information mb">离线终稿已回传{{ offline.applied ? '并以终稿为准' : '（仅留痕）' }}：{{ offline.filename }} · {{ offline.by }} {{ fmtTime(offline.at) }}<template v-if="offline.stats"> · 采纳率 {{ ((offline.stats.adoption_rate || 0) * 100).toFixed(1) }}%（改 {{ offline.stats.modified }} / 增 {{ offline.stats.added }} / 删 {{ offline.stats.deleted }}）</template></div>
        <div v-if="conflict" class="attention mb">{{ conflict }}<button type="button" class="btn small" @click="reload(); conflict = ''">重新加载</button></div>
        <div v-for="(h, i) in hints" :key="i" class="attention mb">{{ h }}<button type="button" class="btn small" @click="hints.splice(i, 1)">知道了</button></div>
        <div v-if="holder && tab === 'cases'" class="attention mb">{{ holder.by }} 正在编辑当前用例 {{ cur?.case_id }}，注意保存冲突</div>
        <TgTabs v-model="tab" :items="tabs" />
        <TgTabs v-if="tab === 'cases'" v-model="terminal" :items="terminalTabs" />
      </template>

      <template v-if="tab === 'cases'" #list>
        <div class="list-tools">
          <div class="row">
            <TgSeg v-model="filter" :items="[['pending', '待审', stat.pending], ['approved', '通过', stat.approved], ['rejected', '驳回', stat.rejected], ...(stat.draft ? [['draft', '草稿', stat.draft]] : []), ['all', '全部', stat.total]]" />
            <input v-model="q" class="field small cw-search" placeholder="搜索编号 / 标题 / 步骤 / 来源测试点" />
            <TgSeg v-model="view" :items="[['list', '列表'], ['mind', '脑图']]" />
          </div>
          <div class="row">
            <select v-model="prio" class="select small"><option value="">全部优先级</option><option v-for="p in PRIORITIES" :key="p" :value="p">{{ p }}</option></select>
            <span class="tiny muted">{{ scope.module ? `模块：${scope.module}` : '模块树可筛选' }}</span>
            <button v-if="canEdit && Object.keys(links).length" type="button" class="btn small ghost" title="一次指定多个文档模块归属的项目模块" @click="batchLink = true">批量指定归属<template v-if="unlinkedN">（{{ unlinkedN }} 个未归属）</template></button>
          </div>
          <div class="row wb-all">
            <label class="row"><input type="checkbox" :checked="allChecked" :indeterminate.prop="someChecked && !allChecked" :disabled="!shown.length" @change="toggleAll" /> 全选当前筛选的 {{ shown.length }} 条<span v-if="shown.length > pageCases.length" class="muted">（含其他页）</span></label>
            <span v-if="shown.length > pageCases.length" class="link" @click="checkPage">只选本页 {{ pageCases.length }} 条</span>
            <span v-if="someChecked" class="link" @click="checked = new Set()">取消勾选</span>
          </div>
        </div>
        <WbMinder v-if="view === 'mind' && mindRoot" :root="mindRoot" :sel="sel" :hint="shown.length > 150 ? `共 ${shown.length} 条，只画到用例标题；筛选到 150 条以内可展开步骤` : ''" @select="select" />
        <TgEmpty v-else-if="view === 'mind'" title="这一类为空" hint="切到「全部」或调整筛选" />
        <template v-else>
        <div class="list-scroll">
          <template v-for="([m, list]) in groups" :key="m">
            <div class="grp"><span class="wb-grp-l"><span :title="m" class="cw-grp" @click="toggleModule(m)">{{ m }}</span><span class="wb-link" :class="{ none: !linkOf(m).module_id, loose: looseMatch(linkOf(m)) }" :title="`归属的项目模块：${linkOf(m).path || '未归属'}（${MATCH_TEXT[linkOf(m).match]}）${canEdit ? '，点击调整' : ''}`" @click.stop="canEdit && (linkDlg = { open: true, module: m })">→ {{ linkOf(m).path || '未归属' }}<template v-if="looseMatch(linkOf(m))"> ?</template></span></span><span>{{ list.length }}</span></div>
            <div v-for="c in list" :key="c.uid" :data-uid="c.uid" class="item" :class="{ ok: c.st === 'approved', rej: c.st === 'rejected', sel: c.uid === sel }" @click="select(c.uid)">
              <input type="checkbox" :checked="checked.has(c.uid)" @click.stop @change="toggleCheck(c.uid)" />
              <TgPrio :p="c.priority" /><span class="ttl" :title="c.title">{{ c.title }}</span>
              <span v-if="dupUids.has(c.uid)" class="badge orange" title="与另一条用例重复（导入时标题相同或查重判定），点击去「疑似重复」处置：删掉一条或确认都保留" @click.stop="openDupOf(c.uid)">需人工处理</span>
              <span v-if="c.st === 'draft'" class="badge gray">草稿</span>
              <span v-else-if="(c.source || 'ai') !== 'ai'" class="badge" :class="['manual', 'import'].includes(c.source) ? 'green' : 'purple'">{{ sourceText(c.source) }}</span>
              <span class="st"></span>
            </div>
          </template>
          <TgEmpty v-if="!groups.length" :title="filter === 'pending' ? '待审已清空' : '这一类为空'" hint="切到「全部」或调整端 / 模块筛选" />
        </div>
        <TgPager compact auto :page="curPage" :size="pageSize" :total="pageTotal" @update:page="goPage" @update:size="v => { pageSize = v; goPage(1) }" />
        </template>
      </template>
      <template v-if="tab === 'cases'" #detail>
        <template v-if="cur">
          <CaseDetail v-if="mode !== 'batchReject'" :c="cur" :log="curLog" :holder="holder" :point-text="pointText" :mode="mode" :can-review="canReview" :can-edit="canEdit" :can-delete="canDelete" :can-ai="canAi" :busy="busy"
            @approve="approve()" @submit="submitDraft()" @reject="v => v ? reject(v) : (mode = 'reject')" @hours="saveHours" @edit="startEdit" @save="saveEdit" @cancel="mode === 'edit' ? cancelEdit() : (mode = '')" @delete="remove()" @unlock="unlock()" @copy="copyCase()" @fix="fixCases" />
          <template v-else>
            <div class="detail-title">批量驳回 {{ checked.size }} 条用例</div>
            <div class="inline-list mb"><span v-for="c in checkedCases" :key="c.uid" class="tag mono">{{ c.case_id }}</span></div>
            <WbRejectForm kind="case" :label="`${checked.size} 条 · 统一驳回意见`" :step-max="0" scope="选中项" :busy="busy" @submit="v => batchReview('reject', v)" @cancel="mode = ''" />
          </template>
        </template>
        <TgEmpty v-else title="没有可审核的用例" hint="调整筛选，或通过「⋯」新增 / 导入用例" />
      </template>

      <template v-if="tab !== 'cases'" #workbench>
        <WbDupPairs v-if="tab === 'dup'" :pairs="task.case_dup_pairs || []" kind="cases" :tid="tid" :sel="sel" :cases="cases" :can-review="canReview" :can-delete="canDelete" :can-ai="canAi" :busy="busy" @act="dupAct" @delete="dupDelete" @recheck="dupCheck" @select="v => sel = v" />
        <div v-else-if="tab === 'fix'" class="panel panel-pad"><WbFixProposals :pf="pf" :last-fix="lastFix" :busy="busy" :can-confirm="can('case.edit')" @confirm="confirmFix" /><div v-if="!pf && stat.rejected && canAi" class="row mt"><button type="button" class="btn primary" :disabled="busy" @click="fixCases">AI 定点修改驳回用例（{{ stat.rejected }}）</button></div></div>
        <div v-else-if="tab === 'log'" class="workbench">
          <div class="panel list-pane"><div class="list-scroll">
            <div v-for="{ l, i } in pageLogs" :key="i" class="item" :class="{ sel: i === (Number(route.query.sel) || 0) }" @click="sel = String(i)"><TgBadge :status="l.action === 'approve' ? 'approved' : l.action === 'reject' ? 'rejected' : l.action === 'modify' ? 'modified' : ''" :text="ACTS[l.action] || l.action" /><span class="ttl">{{ l.case_id }} · {{ l.by }}</span><span class="tiny muted">{{ fmtTime(l.at) }}</span></div>
            <TgEmpty v-if="!logs.length" title="还没有评审记录" />
          </div><TgPager compact auto :page="logPage" :size="logSize" :total="logTotal" @update:page="goLogPage" @update:size="v => { logSize = v; goLogPage(1) }" /></div>
          <div class="panel panel-pad detail-pane">
            <template v-if="logSel">
              <div class="detail-top"><span class="id">{{ logSel.case_id }}</span><TgBadge :text="ACTS[logSel.action] || logSel.action" color="blue" /><span class="meta">{{ logSel.by }} · {{ fmtTime(logSel.at) }}</span></div>
              <dl class="kv mt">
                <dt v-if="logSel.comment">意见</dt><dd v-if="logSel.comment">{{ logSel.comment }}</dd>
                <dt v-if="logSel.feedback">反馈</dt><dd v-if="logSel.feedback">{{ logSel.feedback }}</dd>
                <dt v-if="(logSel.reject_types || []).length">驳回类型</dt><dd v-if="(logSel.reject_types || []).length">{{ logSel.reject_types.join('、') }}<span v-if="logSel.fix_request"> · 要求：{{ logSel.fix_request }}</span><span v-if="logSel.fix_scope"> · 范围：{{ logSel.fix_scope }}</span></dd>
                <template v-if="logSel.before && logSel.after"><dt>修改前</dt><dd class="diff-del">{{ logSel.before.title }}<div class="tiny">{{ (logSel.before.steps || []).map(s => `${s.action} ⇒ ${s.expected}`).join('\n') }}</div></dd><dt>修改后</dt><dd class="diff-add">{{ logSel.after.title }}<div class="tiny">{{ (logSel.after.steps || []).map(s => `${s.action} ⇒ ${s.expected}`).join('\n') }}</div></dd></template>
                <template v-else-if="logSel.before"><dt>删除前</dt><dd>{{ logSel.before.title }}</dd></template>
              </dl>
              <div class="row mt"><button v-if="cases.some(c => c.uid === logSel.uid)" type="button" class="btn small" @click="tab = 'cases'; filter = 'all'; select(logSel.uid)">在工作台打开</button></div>
            </template>
            <TgEmpty v-else title="选择左侧一条记录" />
          </div>
        </div>
      </template>

      <template #batch>
        <button type="button" class="btn" :disabled="busy || !canReview" @click="batchReview('approve')">通过</button>
        <button v-if="checkedLocked.length" type="button" class="btn" :disabled="busy || !canReview" title="把勾选里已通过的用例撤回到待评审，可重新评审或修改" @click="batchUnlock">解锁 {{ checkedLocked.length }}</button>
        <button type="button" class="btn" :disabled="busy || !canReview" @click="mode = 'batchReject'">驳回</button>
        <button type="button" class="btn" :disabled="busy || !canEdit" @click="batchMaintain('submit')">提交评审</button>
        <button type="button" class="btn" :disabled="busy || !canEdit" @click="batchOpen = true">改优先级 / 模块 / 标签</button>
        <button type="button" class="btn" :disabled="busy || !canDelete" @click="batchMaintain('delete')">删除</button>
      </template>
    </WbShell>

    <CaseNewDialog v-model="newOpen" :modules="modules" :busy="busy" @save="addCase" />
    <WbImportDialog v-model="importOpen" :tid="tid" @imported="imported" />
    <WbModuleLinkDialog v-model="linkDlg.open" :task-id="tid" :project="project" :module="linkDlg.module" :link="linkOf(linkDlg.module)" :count="cases.filter(c => c.module === linkDlg.module).length" unit="条用例" @saved="reload(true)" />
    <WbModuleLinkBatchDialog v-model="batchLink" :task-id="tid" :project="project" :links="links" :counts="linkCounts" unit="条用例" :can-create="can('version.manage')" @saved="reload(true)" />
    <TgDialog v-model="batchOpen" title="批量维护" :ok="`应用到 ${checked.size} 条`" :busy="busy" :ok-disabled="!batch.value.trim()" @ok="batchMaintain(batch.action, batch.value.trim())">
      <TgField label="操作"><select v-model="batch.action" class="select" @change="batch.value = batch.action === 'set_priority' ? 'P1' : ''"><option value="set_priority">改优先级</option><option value="set_module">改模块</option><option value="set_keywords">替换标签</option><option value="add_keywords">追加标签</option></select></TgField>
      <TgField :label="batch.action === 'set_priority' ? '优先级' : batch.action === 'set_module' ? '模块名' : '标签（逗号或顿号分隔）'" required>
        <select v-if="batch.action === 'set_priority'" v-model="batch.value" class="select"><option v-for="p in PRIORITIES" :key="p" :value="p">{{ p }}</option></select>
        <input v-else v-model="batch.value" class="field" :list="batch.action === 'set_module' ? 'cw-modules' : null" /><datalist id="cw-modules"><option v-for="m in modules" :key="m" :value="m" /></datalist>
      </TgField>
      <div class="tiny muted">逐行乐观锁：被他人改过的行跳过；已通过锁定的用例须先解锁。</div>
    </TgDialog>
  </template>
  <PointChat v-if="task" v-model="chatOpen" kind="cases" :tid="tid" :checked-ids="[...checked]" :current-id="tab === 'cases' ? sel : ''" :can-ai="canAi" :can-apply="canEdit" :can-delete="canDelete" @changed="chatChanged" @locate="id => { filter = 'all'; tab = 'cases'; select(id) }" />
</template>
<style scoped>
.wb-all { gap: 10px; font-size: 12px; }
.wb-all label { gap: 5px; cursor: pointer; }
.wb-all .link { cursor: pointer; }
.cw-search { flex: 1; min-width: 120px; }
.cw-grp { cursor: pointer; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.list-tools .seg { flex-wrap: wrap; }
.kv .tiny { white-space: pre-line; }
</style>
