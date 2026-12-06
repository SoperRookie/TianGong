<script setup>
/* 角色权限：GET/POST /roles、PUT/DELETE /roles/{key}。角色 = 名称 + 级别 + 勾选的功能权限；
   级别（平台 / 产品线 / 项目 / 普通）决定能勾到哪一层；系统管理员角色全选且不可改。用户在「用户与安全」里选角色。 */
import { ref, computed, reactive } from 'vue'
import { api } from '@/api/client'
import { useLoad } from '@/utils/useLoad'
import { useAuthStore } from '@/stores/auth'
import { useUiStore } from '@/stores/ui'
import { PageHeading, TgPanel, TgBadge, TgDialog, TgField, TgEmpty, TgIcon } from '@/components/ui'

const auth = useAuthStore(), ui = useUiStore()
const canView = computed(() => auth.has('sys.roles') || auth.has('sys.users')), canEdit = computed(() => auth.has('sys.roles'))
const { data, loading, error, reload } = useLoad(() => canView.value ? api.get('/api/v1/roles') : Promise.resolve(null))
const roles = computed(() => data.value?.roles || []), groups = computed(() => data.value?.groups || []), LEVELS = computed(() => data.value?.levels || {})
const RANK = { normal: 0, project: 1, line: 2, platform: 3 }
const LEVEL_DESC = {
  platform: '可勾选全部权限（含系统管理）；不是成员也能看到全部产品线和项目',
  line: '可勾选产品线维护、新建 / 删除项目及以下；能看到所在产品线的全部项目',
  project: '可勾选项目编辑、成员管理、删除项目内数据及以下；能看到所在产品线 / 项目',
  normal: '只有业务功能（需求、测试点、用例、计划、执行、知识）；能看到所在产品线 / 项目',
}
const LEVEL_COLOR = { platform: 'purple', line: 'blue', project: 'green', normal: 'gray' }
const curKey = ref('')
const cur = computed(() => roles.value.find(r => r.key === curKey.value) || roles.value[0] || null)

/* 编辑中的勾选：选中角色后拷一份，保存时提交 */
const draft = reactive({ key: '', level: 'normal', perms: new Set() }), saving = ref(false)
function load(r) { draft.key = r?.key || ''; draft.level = r?.level || 'normal'; draft.perms = new Set(r?.permissions || []) }
function pick(r) { curKey.value = r.key; load(r) }
const synced = computed(() => { if (cur.value && draft.key !== cur.value.key) load(cur.value); return true })
const allowed = it => RANK[draft.level] >= RANK[it.level] && (auth.isAdmin || auth.perms.has(it.key))
const editable = computed(() => canEdit.value && cur.value && !cur.value.locked)
const dirty = computed(() => {
  if (!cur.value) return false
  const a = [...draft.perms].sort().join(','), b = [...cur.value.permissions].sort().join(',')
  return a !== b || draft.level !== cur.value.level
})
// 自带权限：勾了来源（如「产品线维护」）就自动拥有，不能单独取消
const implied = it => !!it.implied_by && draft.perms.has(it.implied_by)
const allItems = computed(() => (data.value?.groups || []).flatMap(g => g.items))
function sync() { for (const it of allItems.value) if (implied(it)) draft.perms.add(it.key); draft.perms = new Set(draft.perms) }
function toggle(it) { if (!editable.value || !allowed(it) || implied(it)) return; draft.perms.has(it.key) ? draft.perms.delete(it.key) : draft.perms.add(it.key); sync() }
function groupState(g) { const ok = g.items.filter(allowed); const n = ok.filter(i => draft.perms.has(i.key)).length; return { n, total: ok.length, all: ok.length > 0 && n === ok.length } }
function toggleGroup(g) { if (!editable.value) return; const st = groupState(g); g.items.filter(allowed).forEach(i => st.all ? draft.perms.delete(i.key) : draft.perms.add(i.key)); sync() }
function setLevel(l) {
  if (!editable.value) return
  draft.level = l
  // 降级时把超出这一层的勾选去掉
  const lv = Object.fromEntries(groups.value.flatMap(g => g.items.map(i => [i.key, i.level])))
  draft.perms = new Set([...draft.perms].filter(k => RANK[l] >= RANK[lv[k] || 'normal']))
}
async function save() {
  saving.value = true
  try { await api.put(`/api/v1/roles/${encodeURIComponent(cur.value.key)}`, { level: draft.level, permissions: [...draft.perms] }); ui.toast('已保存，立即生效'); await reload(true); load(cur.value); auth.fetchMe() } catch (e) { ui.error(e) } finally { saving.value = false }
}

/* 新建 / 改名 */
const dlg = ref(false), editing = ref(null), form = reactive({ name: '', level: 'normal', description: '', copy: '' })
function openNew() { editing.value = null; Object.assign(form, { name: '', level: 'normal', description: '', copy: '' }); dlg.value = true }
function openEdit(r) { editing.value = r; Object.assign(form, { name: r.name, level: r.level, description: r.description || '', copy: '' }); dlg.value = true }
async function saveDlg() {
  if (!form.name.trim()) return ui.toast('请输入角色名称', 'warn')
  try {
    if (editing.value) {
      await api.put(`/api/v1/roles/${encodeURIComponent(editing.value.key)}`, { name: form.name.trim(), description: form.description })
      ui.toast('已保存'); await reload(true)
    } else {
      const lv = Object.fromEntries(groups.value.flatMap(g => g.items.map(i => [i.key, i.level])))
      const base = roles.value.find(r => r.key === form.copy)
      const permissions = (base?.permissions || []).filter(k => RANK[form.level] >= RANK[lv[k] || 'normal'])
      const r = await api.post('/api/v1/roles', { name: form.name.trim(), level: form.level, description: form.description, permissions })
      ui.toast(`角色「${r.name}」已创建，请勾选功能权限`); await reload(true); pick(roles.value.find(x => x.key === r.key) || r)
    }
    dlg.value = false
  } catch (e) { ui.error(e) }
}
async function remove(r) {
  if (!await ui.confirm(`删除角色「${r.name}」？`, r.users ? `还有 ${r.users} 个用户在用这个角色，需要先在「用户与安全」里给他们换角色。` : '删除后不可恢复。', { ok: '删除', danger: true })) return
  try { await api.del(`/api/v1/roles/${encodeURIComponent(r.key)}`); ui.toast('已删除'); curKey.value = ''; await reload(true) } catch (e) { ui.error(e) }
}
</script>
<template>
  <PageHeading title="角色权限" sub="角色决定能做什么：新建角色后逐项勾选功能权限，再到「用户与安全」里给人选角色。能看到哪些产品线和项目，由产品线成员 / 项目成员决定（平台级角色可见全部）。">
    <template #actions><button v-if="canEdit" type="button" class="btn primary" @click="openNew"><TgIcon name="plus" :size="14" /> 新建角色</button><router-link class="btn" :to="{ name: 'users' }">用户与安全</router-link></template>
  </PageHeading>
  <TgPanel v-if="!canView"><TgEmpty title="当前角色没有「角色与权限」权限" /></TgPanel>
  <template v-else>
    <div v-if="error" class="err-box">{{ error.message }}</div>
    <div v-if="synced" class="roles-grid">
      <TgPanel title="角色" :hint="`${roles.length} 个`" :pad="false">
        <div :class="{ loading }">
          <button v-for="r in roles" :key="r.key" type="button" class="role-item" :class="{ sel: cur && cur.key === r.key }" @click="pick(r)">
            <div class="row" style="justify-content:space-between"><b>{{ r.name }}</b><TgBadge :color="LEVEL_COLOR[r.level]" :text="r.level_label" /></div>
            <div class="tiny muted">{{ r.users }} 人在用 · {{ r.locked ? '全部权限' : `${r.permissions.length} 项权限` }}{{ r.builtin && !r.locked ? ' · 预置' : '' }}</div>
          </button>
          <TgEmpty v-if="!roles.length" :title="loading ? '加载中…' : '还没有角色'" />
        </div>
      </TgPanel>
      <TgPanel v-if="cur" :pad="false">
        <template #title>{{ cur.name }} <span class="tiny muted" style="font-weight:400">{{ cur.description }}</span></template>
        <template #actions>
          <span v-if="dirty" class="tiny" style="color:var(--amber)">有未保存的改动</span>
          <button v-if="editable" type="button" class="btn small" @click="openEdit(cur)">改名</button>
          <button v-if="editable" type="button" class="btn small" style="color:var(--red)" @click="remove(cur)">删除</button>
          <button v-if="editable" type="button" class="btn small" :disabled="!dirty" @click="load(cur)">还原</button>
          <button v-if="editable" type="button" class="btn small primary" :disabled="!dirty || saving" @click="save">保存</button>
        </template>
        <div class="panel-pad" style="padding-top:0">
          <div v-if="cur.locked" class="information mb"><span>系统管理员拥有全部权限，不可修改、不可删除。</span></div>
          <div class="level-row mb">
            <span class="tiny muted" style="width:64px;flex-shrink:0">角色级别</span>
            <button v-for="(n, k) in LEVELS" :key="k" type="button" class="level-opt" :class="{ on: draft.level === k }" :disabled="!editable" :title="LEVEL_DESC[k]" @click="setLevel(k)">{{ n }}</button>
            <span class="tiny muted">{{ LEVEL_DESC[draft.level] }}</span>
          </div>
          <div v-for="g in groups" :key="g.key" class="perm-group">
            <label class="perm-head" :class="{ off: !groupState(g).total }">
              <input type="checkbox" :checked="groupState(g).all" :indeterminate.prop="groupState(g).n > 0 && !groupState(g).all" :disabled="!editable || !groupState(g).total" @change="toggleGroup(g)" />
              <b>{{ g.label }}</b><span class="tiny muted">{{ groupState(g).n }} / {{ g.items.length }}</span>
            </label>
            <div class="perm-items">
              <label v-for="it in g.items" :key="it.key" class="perm" :class="{ off: !allowed(it) }" :title="implied(it) ? '勾了「产品线维护」就自带这一项，不能单独取消' : allowed(it) ? it.key : `需要${LEVELS[it.level]}及以上的角色才能勾选`">
                <input type="checkbox" :checked="draft.perms.has(it.key)" :disabled="!editable || !allowed(it) || implied(it)" @change="toggle(it)" />
                <span>{{ it.label }}</span><span v-if="it.level !== 'normal'" class="lv" :class="it.level">{{ LEVELS[it.level] }}</span><span v-if="implied(it)" class="tiny muted">自带</span>
              </label>
            </div>
          </div>
        </div>
      </TgPanel>
    </div>
  </template>
  <TgDialog v-model="dlg" :title="editing ? `修改角色 · ${editing.name}` : '新建角色'" :ok="editing ? '保存' : '创建'" @ok="saveDlg">
    <TgField label="角色名称" required hint="≤ 30 字"><input v-model="form.name" class="field" maxlength="30" autofocus /></TgField>
    <TgField v-if="!editing" label="角色级别" required :hint="LEVEL_DESC[form.level]"><select v-model="form.level" class="select"><option v-for="(n, k) in LEVELS" :key="k" :value="k">{{ n }}</option></select></TgField>
    <TgField v-if="!editing" label="从已有角色复制权限" hint="可选；创建后再逐项调整，超出所选级别的权限不会带过来"><select v-model="form.copy" class="select"><option value="">不复制（空白角色）</option><option v-for="r in roles" :key="r.key" :value="r.key">{{ r.name }}</option></select></TgField>
    <TgField label="说明"><input v-model="form.description" class="field" maxlength="200" /></TgField>
  </TgDialog>
</template>
<style scoped>
.roles-grid :deep(.panel-head) { padding: 14px 16px 10px; margin-bottom: 0; }
.roles-grid { display: grid; grid-template-columns: 280px 1fr; gap: 14px; align-items: start; }
.role-item { display: block; width: 100%; text-align: left; padding: 10px 14px; border: 0; border-top: 1px solid #edf0f3; background: none; cursor: pointer; }
.role-item:hover { background: #f8fafd; }
.role-item.sel { background: #eef4ff; box-shadow: inset 3px 0 0 var(--blue, #2f6fed); }
.level-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.level-opt { padding: 4px 12px; border: 1px solid #d8dee6; border-radius: 6px; background: #fff; cursor: pointer; font-size: 13px; }
.level-opt.on { border-color: var(--blue, #2f6fed); background: #eef4ff; color: var(--blue, #2f6fed); font-weight: 600; }
.level-opt:disabled { cursor: default; opacity: .75; }
.perm-group { border-top: 1px solid #edf0f3; padding: 10px 0; display: grid; grid-template-columns: 150px 1fr; gap: 8px; }
.perm-head { display: flex; align-items: center; gap: 6px; cursor: pointer; align-self: start; }
.perm-items { display: flex; flex-wrap: wrap; gap: 6px 18px; }
.perm { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; min-width: 220px; }
.perm.off, .perm-head.off { color: #a3acb9; cursor: not-allowed; }
.lv { font-size: 11px; padding: 0 5px; border-radius: 4px; background: #f1f3f6; color: #6b7686; }
.lv.platform { background: #f1eafd; color: #6b3fc4; }
.lv.line { background: #e8f0ff; color: #2f5fd0; }
.lv.project { background: #e6f6ec; color: #1f8a4c; }
@media (max-width: 900px) { .roles-grid { grid-template-columns: 1fr; } .perm-group { grid-template-columns: 1fr; } }
</style>
