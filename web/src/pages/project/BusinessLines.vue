<script setup>
/* 产品线管理（3.12）：GET/POST /business-lines；PUT/DELETE /business-lines/{name}（改名联动项目；有项目时 detach=true 解除归属后删）；
   成员 PUT/DELETE /business-lines/{name}/members/{username}（角色 line_admin / member / viewer，按产品线模式生效）。 */
import { ref, computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, seg } from '@/api/client'
import { useLoad } from '@/utils/useLoad'
import { usePager } from '@/utils/usePager'
import { useScopeStore } from '@/stores/scope'
import { useAuthStore } from '@/stores/auth'
import { useUiStore } from '@/stores/ui'
import { fmtAgo } from '@/utils/format'
import { useProjectActions } from './components/useProjectActions'
import ProjectDialog from './components/ProjectDialog.vue'
import { PageHeading, TgPanel, TgTable, TgDialog, TgDrawer, TgField, TgDropdown, TgEmpty, TgIcon, TgPager } from '@/components/ui'
const route = useRoute(), router = useRouter(), scope = useScopeStore(), auth = useAuthStore(), ui = useUiStore()
const { canManageLine } = useProjectActions()
const { data, loading, error, reload } = useLoad(() => api.get('/api/v1/business-lines'))
const lines = computed(() => data.value?.business_lines || [])
const kw = ref('')
const shown = computed(() => { const k = kw.value.trim().toLowerCase(); return k ? lines.value.filter(l => [l.name, l.code, l.description, l.owner, ...(l.project_names || [])].some(x => (x || '').toLowerCase().includes(k))) : lines.value })
const { page, size, total, rows: pageLines } = usePager(shown, { resetOn: [kw] })
const cols = [{ key: 'name', title: '名称', w: '180px' }, { key: 'code', title: '编码', w: '80px' }, { key: 'description', title: '说明' }, { key: 'owner', title: '负责人', w: '90px' }, { key: 'projects', title: '所含项目' }, { key: 'members', title: '成员', w: '70px' }, { key: 'created', title: '创建', w: '120px' }, { key: 'ops', title: '', w: '60px' }]
const canCreate = computed(() => auth.has('line.manage'))
const modeLabel = computed(() => ({ open: '开放（全员可见）', line: '按产品线成员', member: '按项目成员' }[auth.accessMode] || auth.accessMode))
/* 新建 / 编辑 */
const dlg = ref(false), editing = ref(null), form = ref({}), saving = ref(false)
function openDlg(l) { editing.value = l || null; form.value = { name: l?.name || '', code: l?.code || '', owner: l?.owner || '', description: l?.description || '' }; dlg.value = true }
async function save() {
  const f = form.value, name = f.name.trim()
  if (!name) return ui.toast('产品线名称不能为空', 'warn')
  saving.value = true
  try {
    if (editing.value) {
      const r = await api.put(`/api/v1/business-lines/${seg(editing.value.name)}`, { new_name: name, code: f.code.trim(), owner: f.owner.trim(), description: f.description.trim() })
      ui.toast(r.moved_projects ? `已保存，${r.moved_projects} 个项目已更新归属` : '产品线已保存')
      if (scope.line === editing.value.name && name !== editing.value.name) scope.setLine(name)
    } else { await api.post('/api/v1/business-lines', { name, code: f.code.trim(), owner: f.owner.trim(), description: f.description.trim() }); ui.toast(`产品线「${name}」已创建`) }
    dlg.value = false; await Promise.all([reload(true), scope.load(true)])
  } catch (e) { ui.error(e) } finally { saving.value = false }
}
async function remove(l) {
  const msg = l.projects ? `该产品线下有 ${l.projects} 个项目（${(l.project_names || []).slice(0, 3).join('、')}）。删除后这些项目将不再归属任何产品线（项目本身保留）。` : '删除后可重新创建。'
  if (!await ui.confirm(`删除产品线「${l.name}」？`, msg, { ok: l.projects ? '解除归属并删除' : '删除', danger: true })) return
  try { await api.del(`/api/v1/business-lines/${seg(l.name)}`, undefined, l.projects ? { query: { detach: true } } : undefined); ui.toast('产品线已删除'); if (scope.line === l.name) scope.setLine(''); await Promise.all([reload(true), scope.load(true), auth.fetchMe()]) } catch (e) { ui.error(e) }
}
/* 成员抽屉 */
const drawer = ref(false), cur = ref(null), mUser = ref(''), users = ref([]), mBusy = ref(false)
const curLine = computed(() => lines.value.find(l => l.name === cur.value) || null)
const members = computed(() => Object.keys(curLine.value?.members || {}).map(u => [u]))
async function openMembers(l) { cur.value = l.name; drawer.value = true; mUser.value = ''; if (!users.value.length) { try { users.value = (await api.get('/api/v1/auth/users/lookup')).users || [] } catch { /* 无联想 */ } } }
async function memberReq(method, username, body) {
  mBusy.value = true
  try {
    const l = method === 'PUT' ? await api.put(`/api/v1/business-lines/${seg(cur.value)}/members/${seg(username)}`, body) : await api.del(`/api/v1/business-lines/${seg(cur.value)}/members/${seg(username)}`)
    const i = lines.value.findIndex(x => x.name === l.name); if (i >= 0) data.value.business_lines[i] = l
    auth.fetchMe()
  } catch (e) { ui.error(e); throw e } finally { mBusy.value = false }
}
async function addMember() { const u = mUser.value.trim(); if (!u) return ui.toast('请输入用户名', 'warn'); try { await memberReq('PUT', u, {}); mUser.value = ''; ui.toast(`已添加 ${u}`) } catch { /* 已提示 */ } }
async function removeMember(u) { if (!await ui.confirm('移除成员？', `把 ${u} 从产品线「${cur.value}」移除？该用户将看不到此产品线的项目（另有项目成员身份的除外）。`, { ok: '移除', danger: true })) return; try { await memberReq('DELETE', u); ui.toast('已移除') } catch { /* 已提示 */ } }
/* 从项目列表「编辑产品线」带 edit=名 进来 */
watch([lines, () => route.query.edit], ([ls, e]) => { if (e && ls.length && !dlg.value) { const l = ls.find(x => x.name === e); if (l) { openDlg(l); router.replace({ query: {} }) } } }, { immediate: true })
const newProjDlg = ref(false), presetLine = ref('')
function menu(l) {
  const items = []
  if (canManageLine(l.name)) items.push({ label: '编辑', action: () => openDlg(l) }, { label: '成员与角色', action: () => openMembers(l) })
  else items.push({ label: '查看成员', action: () => openMembers(l) })
  if (canManageLine(l.name)) items.push({ label: '＋ 在此产品线新建项目', action: () => { presetLine.value = l.name; newProjDlg.value = true } })
  if (scope.line !== l.name) items.push({ label: '设为工作范围（该产品线全部项目）', action: () => { scope.setLine(l.name); ui.toast(`工作范围已切换到「${l.name} / 全部项目」`) } })
  if (auth.has('line.delete')) items.push({ divider: true }, { label: '删除…', danger: true, action: () => remove(l) })
  return items
}
</script>
<template>
  <PageHeading title="产品线" :sub="`${lines.length} 条 · 项目通过 business_line 归属；同产品线项目共享历史用例复用提示；产品线成员可见线内全部项目，未加入的普通用户看不到该产品线（开放模式除外）。当前可见范围：${modeLabel}。`">
    <template #actions><button v-if="canCreate" type="button" class="btn primary" @click="openDlg(null)"><TgIcon name="plus" :size="14" /> 新建产品线</button></template>
  </PageHeading>
  <div v-if="error" class="err-box mb">{{ error.message }}</div>
  <div class="grid-2">
    <TgPanel :pad="false">
      <div class="filters panel-pad" style="padding-bottom:10px"><input v-model="kw" class="field" style="width:240px" placeholder="搜索名称 / 编码 / 项目" /><span class="grow" /><span class="muted tiny">项目字段上出现过但未登记的产品线会自动登记</span></div>
      <TgTable :cols="cols" :rows="pageLines" row-key="name" :loading="loading" empty="还没有产品线" :empty-hint="canCreate ? '点击右上角「新建产品线」' : ''">
        <template #cell-name="{ row }"><b>{{ row.name }}</b><span v-if="row.name === scope.line" class="badge blue" style="margin-left:6px">当前范围</span></template>
        <template #cell-code="{ row }"><span class="mono">{{ row.code || '—' }}</span></template>
        <template #cell-description="{ row }"><span class="muted">{{ row.description || '—' }}</span></template>
        <template #cell-owner="{ row }">{{ row.owner || '—' }}</template>
        <template #cell-projects="{ row }"><span class="inline-list"><router-link v-for="p in row.project_names || []" :key="p" class="tag" :to="{ name: 'project-detail', params: { name: p } }">{{ p }}</router-link><span v-if="!(row.project_names || []).length" class="muted">—</span></span></template>
        <template #cell-members="{ row }"><span class="link" :title="Object.keys(row.members || {}).join('、')" @click="openMembers(row)">{{ Object.keys(row.members || {}).length }} 人</span></template>
        <template #cell-created="{ row }"><span class="muted">{{ row.created_by || '—' }} · {{ fmtAgo(row.created_at) }}</span></template>
        <template #cell-ops="{ row }"><TgDropdown icon small :items="menu(row)" /></template>
      </TgTable>
      <TgPager v-model:page="page" v-model:size="size" :total="total" unit="条" auto />
    </TgPanel>
    <TgPanel title="成员与权限" hint="成员管能看什么，角色管能做什么">
      <div class="list">
        <div><b>产品线成员</b><div class="tiny muted">能看到线内全部项目（含之后新建的）；未加入的普通用户看不到该产品线</div></div>
        <div><b>能做什么</b><div class="tiny muted">由每个人的角色决定：设置 › 用户与安全里给人选角色，设置 › 角色权限里勾选功能</div></div>
        <div><b>维护产品线</b><div class="tiny muted">角色勾选了「产品线维护」的成员可以编辑本产品线、管理成员；勾选「新建项目」的可在线内建项目</div></div>
        <div><b>跨项目知识</b><div class="tiny muted">同产品线其他未归档项目的历史正式用例可作复用提示（相似度 ≥ 0.78）</div></div>
        <div><b>删除</b><div class="tiny muted">删除产品线需要角色勾选「删除产品线」（平台级）；有项目归属时解除归属后删，项目保留</div></div>
      </div>
    </TgPanel>
  </div>
  <TgDialog v-model="dlg" :title="editing ? `编辑产品线 · ${editing.name}` : '新建产品线'" :ok="editing ? '保存' : '创建'" :busy="saving" @ok="save">
    <div v-if="editing?.projects" class="information mb"><TgIcon name="info" :size="14" /><span>改名会同步更新其下 {{ editing.projects }} 个项目的归属。</span></div>
    <div class="form-grid">
      <TgField label="名称" required hint="≤ 100 字，不含尖括号、引号与反斜杠"><input v-model="form.name" class="field" maxlength="100" autofocus /></TgField>
      <TgField label="编码" hint="≤ 50 字"><input v-model="form.code" class="field" maxlength="50" /></TgField>
    </div>
    <TgField label="负责人" hint="纯文本，不校验用户"><input v-model="form.owner" class="field" /></TgField>
    <TgField label="说明"><textarea v-model="form.description" class="field" rows="2" /></TgField>
  </TgDialog>
  <TgDrawer v-model="drawer" :title="`产品线成员 · ${cur || ''}`" :sub="auth.accessMode === 'open' ? '当前为「开放」模式：所有登录用户都能看到全部项目，成员设置不起限制作用；要按成员控制，请系统管理员在「设置 › 访问控制」把数据可见范围改为按产品线成员或按项目成员' : '成员能看到该产品线下的全部项目；能做什么由各自的角色决定（设置 › 用户与安全里给人选角色）。未加入的普通用户看不到该产品线'">
    <div v-if="curLine && canManageLine(curLine.name)" class="row mb">
      <input v-model="mUser" class="field" style="width:180px" list="tg-line-users" placeholder="用户名" @keydown.enter="addMember" />
      <datalist id="tg-line-users"><option v-for="u in users" :key="u.username" :value="u.username">{{ u.name || u.username }}</option></datalist>
      <button type="button" class="btn small primary" :disabled="mBusy" @click="addMember">添加</button>
    </div>
    <table v-if="members.length" class="table dense">
      <thead><tr><th>用户名</th><th style="width:170px">角色</th><th style="width:60px"></th></tr></thead>
      <tbody><tr v-for="[u, r] in members" :key="u"><td><b>{{ u }}</b><span v-if="u === auth.me" class="tag" style="margin-left:6px">我</span></td>
        <td><span v-if="curLine.member_roles?.[u]" class="tag">{{ curLine.member_roles[u] }}</span><span v-else class="muted">—</span></td>
        <td><button v-if="canManageLine(curLine.name)" type="button" class="btn ghost small" style="color:var(--red)" :disabled="mBusy" @click="removeMember(u)">移除</button></td></tr></tbody>
    </table>
    <TgEmpty v-else title="还没有成员" hint="未加入的普通用户看不到该产品线的项目（开放模式除外）" />
    <div v-if="curLine" class="mt"><div class="panel-title mb">所含项目（{{ curLine.projects }}）</div><span class="inline-list"><router-link v-for="p in curLine.project_names || []" :key="p" class="tag" :to="{ name: 'project-detail', params: { name: p } }">{{ p }}</router-link><span v-if="!(curLine.project_names || []).length" class="muted">—</span></span></div>
  </TgDrawer>
  <ProjectDialog v-model="newProjDlg" :preset-line="presetLine" @saved="reload(true)" />
</template>
