<script setup>
/* 项目成员：GET/PUT /projects/{name}/members、DELETE .../members/{username}。成员只决定能看到这个项目；能做什么由各自的全局角色（设置 › 用户与安全）决定。 */
import { ref, computed } from 'vue'
import { api, seg } from '@/api/client'
import { useLoad } from '@/utils/useLoad'
import { useAuthStore } from '@/stores/auth'
import { useScopeStore } from '@/stores/scope'
import { useUiStore } from '@/stores/ui'
import { TgPanel, TgTable, TgBadge, TgDialog, TgField, TgIcon, TgPager } from '@/components/ui'
import { usePager } from '@/utils/usePager'
const props = defineProps({ project: { type: String, required: true } })
const emit = defineEmits(['changed'])
const auth = useAuthStore(), scope = useScopeStore(), ui = useUiStore()
const { data, loading, error, reload } = useLoad(() => api.get(`/api/v1/projects/${seg(props.project)}/members`), { deps: [() => props.project] })
const manage = computed(() => auth.can(props.project, 'project.members'))
const { page, size, total, rows: pageRows } = usePager(() => data.value?.members || [])
const cols = [{ key: 'username', title: '用户名', w: '150px' }, { key: 'name', title: '姓名', w: '110px' }, { key: 'role', title: '角色', w: '160px' }, { key: 'status', title: '状态', w: '80px' }, { key: 'ops', title: '', w: '80px' }]
const dlg = ref(false), form = ref({ username: '' }), users = ref([]), saving = ref(false)
async function open() {
  form.value = { username: '' }
  dlg.value = true
  if (!users.value.length) { try { users.value = (await api.get('/api/v1/auth/users/lookup')).users || [] } catch { /* 非项目管理员无联想 */ } }
}
async function save() {
  const username = form.value.username.trim()
  if (!username) return ui.toast('请输入用户名', 'warn')
  saving.value = true
  try {
    await api.put(`/api/v1/projects/${seg(props.project)}/members`, { username })
    dlg.value = false; ui.toast(`已添加 ${username}`)
    await Promise.all([reload(true), scope.load(true), auth.fetchMe()]); emit('changed')
  } catch (e) { ui.error(e) } finally { saving.value = false }
}
async function remove(m) {
  if (!await ui.confirm('移出成员？', `将「${m.username}」移出项目「${props.project}」后，其将无法再访问本项目数据。`, { ok: '移出', danger: true })) return
  try {
    await api.del(`/api/v1/projects/${seg(props.project)}/members/${seg(m.username)}`)
    ui.toast(`已移出 ${m.username}`)
    await Promise.all([reload(true), scope.load(true), auth.fetchMe()]); emit('changed')
  } catch (e) { ui.error(e) }
}
</script>
<template>
  <div v-if="error" class="err-box mb">{{ error.message }}</div>
  <TgPanel title="项目成员" :hint="`${(data?.members || []).length} 人 · 成员只决定能看到这个项目；能做什么由各自的角色决定（设置 › 用户与安全里给人选角色）。所属产品线的成员也能看到本项目，不必重复添加`" :pad="false">
    <template #actions><button v-if="manage" type="button" class="btn small primary" @click="open()"><TgIcon name="plus" :size="13" /> 添加成员</button></template>
    <TgTable :cols="cols" :rows="pageRows" row-key="username" :loading="loading" empty="暂无成员">
      <template #cell-username="{ row }"><b>{{ row.username }}</b><span v-if="row.username === auth.me" class="tag" style="margin-left:6px">我</span></template>
      <template #cell-name="{ row }">{{ row.name || '—' }}</template>
      <template #cell-role="{ row }"><span v-if="row.role_label || row.role" class="tag">{{ row.role_label || row.role }}</span><span v-else class="muted">—</span></template>
      <template #cell-status="{ row }"><TgBadge v-if="row.status === 'disabled'" status="disabled" text="已禁用" /><span v-else-if="row.status === 'unknown'" class="muted">账号不存在</span><TgBadge v-else status="enabled" text="正常" /></template>
      <template #cell-ops="{ row }">
        <span v-if="manage" class="row nowrap" style="gap:2px;flex-wrap:nowrap">
          <button type="button" class="btn ghost small" style="color:var(--red)" @click="remove(row)">移出</button>
        </span>
      </template>
    </TgTable>
    <TgPager v-model:page="page" v-model:size="size" :total="total" auto />
  </TgPanel>
  <TgDialog v-model="dlg" title="添加成员" ok="添加" :busy="saving" @ok="save">
    <TgField label="用户名" required hint="须是已存在且未禁用的用户">
      <input v-model="form.username" class="field" list="tg-member-users" autofocus />
      <datalist id="tg-member-users"><option v-for="u in users" :key="u.username" :value="u.username">{{ u.name || u.username }}</option></datalist>
    </TgField>
  </TgDialog>
</template>
