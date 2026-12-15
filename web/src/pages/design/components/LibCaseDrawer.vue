<script setup>
/* 用例库右侧抽屉：步骤表、最近执行、所在计划、版本；复制到本任务 / 其他任务。
   修改：正式（已通过锁定）用例可以直接在这里改，不用先解锁——走评审接口的 modify，保存即记新版本并保持已通过锁定；
   已加入测试计划的快照不跟着变（计划里会提示「源用例已更新」，由计划负责人决定是否同步）。 */
import { ref, computed, watch } from 'vue'
import { api } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { useUiStore } from '@/stores/ui'
import { fmtTime } from '@/utils/format'
import { terminalLabel } from '@/utils/terminals'
import { TgDrawer, TgBadge, TgPrio, TgKv, TgField, TgIcon } from '@/components/ui'
import { taskTitle } from './taskUtils'
const props = defineProps({ modelValue: Boolean, row: { type: Object, default: null }, terminal: { type: String, default: '' } })
const emit = defineEmits(['update:modelValue', 'copied', 'saved'])
const auth = useAuthStore(), ui = useUiStore()
const plans = ref(null), tasks = ref([])
const copyDlg = ref({ open: false, target: '', busy: false })
const SOURCE_KIND = { ai: ['AI 编写', 'purple'], manual: ['人工编写', 'green'], import: ['导入', 'blue'] }
const SOURCE_DETAIL = { ai: 'AI 生成', ai_fix: 'AI 修改后的版本', manual: '人工新增', copy: '人工复制', final: '离线终稿回传', import: '文件导入（Excel / CSV / XMind）' }
const canEdit = computed(() => props.row && auth.can(props.row.project, 'case.edit'))
// 修改走评审接口（modify），所以还要有评审权限
const canModify = computed(() => canEdit.value && auth.can(props.row.project, 'case.review'))
const edit = ref(null)   // { full, form, reason, busy }
watch(() => [props.row?.uid, props.modelValue], () => { edit.value = null })
async function openEdit() {
  const r = props.row
  try {
    let full
    try { full = (await api.get(`/api/v1/tasks/${r.task_id}/cases/${r.uid}`)).case } catch (e) {
      if (e.status === 404) return ui.toast('这条用例在所属任务里已经不存在（可能已被删除），请刷新列表', 'warn')
      throw e
    }
    copyDlg.value.open = false
    edit.value = { full, reason: '', busy: false, form: { title: full.title || '', module: full.module || '', priority: full.priority || 'P2', precondition: full.precondition || '', keywords: full.keywords || '', remark: full.remark || '',
      steps: (full.steps || []).map(s => ({ action: s.action || '', expected: s.expected || '' })) } }
    if (!edit.value.form.steps.length) edit.value.form.steps.push({ action: '', expected: '' })
  } catch (e) { ui.error(e) }
}
async function saveEdit() {
  const e = edit.value, f = e.form
  if (!f.title.trim() || !f.module.trim()) return ui.toast('标题和模块必填', 'warn')
  const steps = f.steps.map(s => ({ action: s.action.trim(), expected: s.expected.trim() })).filter(s => s.action)
  if (!steps.length) return ui.toast('至少要有一步操作', 'warn')
  e.busy = true
  try {
    const body = { ...e.full, title: f.title.trim(), module: f.module.trim(), priority: f.priority, precondition: f.precondition.trim(), keywords: f.keywords.trim(), remark: f.remark.trim(), steps }
    await api.post(`/api/v1/tasks/${props.row.task_id}/review`, { items: [{ case_id: e.full.case_id, action: 'modify', case: body, feedback: e.reason.trim(), base_version: e.full.version || 1 }] })
    ui.toast(`已保存 ${e.full.case_id}，版本 v${(e.full.version || 1) + 1}，仍为正式用例`)
    edit.value = null; emit('saved', props.row.uid)
  } catch (err) { ui.error(err) } finally { if (edit.value) edit.value.busy = false }
}
watch(() => props.row?.uid, async () => {
  plans.value = null
  if (!props.row) return
  try { plans.value = (await api.get('/api/v1/plans', { task_id: props.row.task_id })).plans || [] } catch { plans.value = [] }
}, { immediate: true })
async function openCopy() {
  copyDlg.value = { open: true, target: props.row.task_id, busy: false }
  try { tasks.value = ((await api.get('/api/v1/tasks', { project: props.row.project, limit: 500 })).tasks || []).filter(t => t.status === 'completed' && auth.can(t.project, 'case.edit')) } catch { tasks.value = [] }
}
async function doCopy() {
  const d = copyDlg.value, c = props.row
  d.busy = true
  try {
    let r
    if (d.target === c.task_id) r = await api.post(`/api/v1/tasks/${c.task_id}/cases/${c.uid}/copy`, {})
    else r = await api.post(`/api/v1/tasks/${d.target}/cases`, { module: c.module, title: `${c.title}（副本）`, priority: c.priority, precondition: c.precondition || '', steps: c.steps || [], keywords: c.keywords || '', remark: c.remark ? `${c.remark}\n复制自 ${c.case_id}` : `复制自 ${c.case_id}（${c.task_id}）` })
    ui.toast(`已复制为 ${r.case?.case_id}（草稿，在目标任务的用例审核页提交评审）`)
    d.open = false; emit('copied', { task_id: d.target, case: r.case })
  } catch (e) { ui.error(e) } finally { d.busy = false }
}
</script>
<template>
  <TgDrawer :model-value="modelValue" wide @update:modelValue="$emit('update:modelValue', $event)">
    <template #title><span class="mono">{{ row?.case_id }}</span> · {{ row?.title }}</template>
    <template #sub>{{ row?.project }} · {{ row?.module }} · v{{ row?.version || 1 }}<template v-if="terminal"> · {{ terminalLabel(terminal) }}</template></template>
    <template #head-actions>
      <button v-if="canModify && !edit" type="button" class="btn small primary" title="直接修改这条正式用例，不用先解锁；保存后记新版本，仍为已通过" @click="openEdit"><TgIcon name="edit" :size="13" /> 修改</button>
      <button v-if="canEdit" type="button" class="btn small" :class="{ primary: copyDlg.open }" @click="copyDlg.open ? (copyDlg.open = false) : openCopy()"><TgIcon name="copy" :size="13" /> 复制</button>
      <router-link class="btn small" :to="{ name: 'cases', params: { tid: row?.task_id }, query: { filter: 'approved', sel: row?.uid } }">去所属任务</router-link>
    </template>
    <div v-if="row && edit" class="lcd-edit">
      <div class="information"><TgIcon name="info" :size="13" /> <span>直接修改正式用例，不用先解锁：保存后版本 +1，仍为已通过并锁定；已加入测试计划的快照不变，计划里会提示「源用例已更新」。</span></div>
      <TgField label="标题" required><input v-model="edit.form.title" class="field" /></TgField>
      <div class="lcd-grid"><TgField label="模块" required><input v-model="edit.form.module" class="field" /></TgField><TgField label="优先级"><select v-model="edit.form.priority" class="select"><option v-for="p in ['P0', 'P1', 'P2', 'P3']" :key="p" :value="p">{{ p }}</option></select></TgField></div>
      <TgField label="关键词" hint="多个用顿号或空格隔开"><input v-model="edit.form.keywords" class="field" /></TgField>
      <TgField label="前置条件"><textarea v-model="edit.form.precondition" class="field" rows="2" /></TgField>
      <table class="case-table">
        <thead><tr><th class="n">#</th><th>操作步骤</th><th>预期结果</th><th style="width:56px"></th></tr></thead>
        <tbody><tr v-for="(s, i) in edit.form.steps" :key="i"><td class="n">{{ i + 1 }}</td><td><textarea v-model="s.action" class="field" rows="2" placeholder="操作（必填）" /></td><td><textarea v-model="s.expected" class="field" rows="2" placeholder="预期" /></td><td><span class="link tiny" @click="edit.form.steps.splice(i, 1)">删</span> <span class="link tiny" @click="edit.form.steps.splice(i + 1, 0, { action: '', expected: '' })">插</span></td></tr></tbody>
      </table>
      <div><span class="link tiny" @click="edit.form.steps.push({ action: '', expected: '' })">+ 加一步</span></div>
      <TgField label="备注"><textarea v-model="edit.form.remark" class="field" rows="2" /></TgField>
      <TgField label="修改说明" hint="记进版本记录，可不填"><input v-model="edit.reason" class="field" placeholder="如：补充锁定时长的预期" /></TgField>
      <div class="row"><span class="grow"></span><button type="button" class="btn small" :disabled="edit.busy" @click="edit = null">取消</button><button type="button" class="btn small primary" :disabled="edit.busy" @click="saveEdit">{{ edit.busy ? '保存中…' : '保存' }}</button></div>
    </div>
    <template v-else-if="row">
      <div v-if="copyDlg.open" class="source-block" style="margin-bottom:12px">
        <TgField label="复制到" hint="本任务：副本为草稿、来源 copy、标题加「（副本）」；其他任务：以人工新增用例进入目标任务（草稿），在其用例审核页提交评审" required>
          <select v-model="copyDlg.target" class="select">
            <option :value="row.task_id">本任务（{{ row.task_id }}）</option>
            <option v-for="t in tasks.filter(x => x.task_id !== row.task_id)" :key="t.task_id" :value="t.task_id">{{ taskTitle(t) }} · {{ t.task_id }}</option>
          </select>
        </TgField>
        <div class="row"><span class="grow"></span><button type="button" class="btn small" @click="copyDlg.open = false">取消</button><button type="button" class="btn small primary" :disabled="copyDlg.busy || !copyDlg.target" @click="doCopy">{{ copyDlg.busy ? '复制中…' : '复制' }}</button></div>
      </div>
      <div class="row" style="margin-bottom:12px"><TgPrio :p="row.priority" /><TgBadge :status="row.review" :text="row.review === 'approved' ? (row.locked ? '正式 · 锁定' : '已通过') : ''" /><span class="badge" :class="SOURCE_KIND[row.source_kind]?.[1] || 'green'">{{ SOURCE_KIND[row.source_kind]?.[0] || '人工编写' }}</span></div>
      <TgKv :pairs="[['关键词', (row.keywords || '').trim() || '—（未填）'], ['来源', SOURCE_DETAIL[row.source] || row.source || '—'], ['前置条件', row.precondition || '—'], ['备注', row.remark || '—'], ['来源测试点', (row.point_ids || []).join('、') || '—'], ['来源需求', row.requirement_title || '—'], ['创建', `${row.created_by || '—'} · ${fmtTime(row.created_at)}`]]" />
      <table class="case-table">
        <thead><tr><th class="n">#</th><th>操作步骤</th><th>预期结果</th></tr></thead>
        <tbody><tr v-for="(s, i) in row.steps || []" :key="i"><td class="n">{{ i + 1 }}</td><td>{{ s.action }}</td><td>{{ s.expected }}</td></tr></tbody>
      </table>
      <div class="panel-title" style="margin-top:16px">最近执行</div>
      <div v-if="row.exec" class="row small" style="margin-top:6px"><TgBadge :status="row.exec.status" /><span>{{ row.exec.plan_name || row.exec.run || '' }}</span><span class="tiny muted">{{ row.exec.by }} · {{ fmtTime(row.exec.at) }}</span><span v-if="row.exec.note" class="muted">· {{ row.exec.note }}</span><span class="tiny muted">· 共执行 {{ row.exec_count }} 次</span></div>
      <div v-else class="tiny muted" style="margin-top:6px">未执行</div>
      <div class="panel-title" style="margin-top:16px">所在计划</div>
      <div v-if="plans && plans.length" class="list"><div v-for="p in plans" :key="p.plan_id"><router-link :to="{ name: 'plan-detail', params: { id: p.plan_id } }">{{ p.name }}</router-link> <TgBadge :status="p.status" /> <span class="tiny muted">本任务 {{ p.task_cases }} 条快照</span></div></div>
      <div v-else class="tiny muted" style="margin-top:6px">{{ plans ? '所属任务的用例尚未加入任何计划' : '加载中…' }}</div>
      <div class="panel-title" style="margin-top:16px">版本</div>
      <div class="row small" style="margin-top:6px">当前 v{{ row.version || 1 }} <router-link class="btn small" :to="{ name: 'design-detail', params: { id: row.task_id, sub: 'versions' }, query: { kind: 'case', entity: row.uid } }">查看版本链</router-link></div>
      <div class="tiny muted" style="margin-top:14px">所属任务：<router-link :to="{ name: 'design-detail', params: { id: row.task_id } }">{{ row.task_id }}</router-link></div>
    </template>
  </TgDrawer>
</template>
<style scoped>
.lcd-edit { display: flex; flex-direction: column; gap: 8px; }
.lcd-edit .field, .lcd-edit .select { width: 100%; }
.lcd-grid { display: grid; grid-template-columns: 1fr 100px; gap: 8px; }
</style>
