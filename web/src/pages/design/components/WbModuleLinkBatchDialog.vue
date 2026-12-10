<script setup>
/* 批量指定文档模块归属的项目模块：POST /api/v1/tasks/{id}/module-links/batch { links, create, create_under }。
   导入的用例常带十几个模块名，这里一次看全、一次指定：可以把未归属的（或全部）统一指到一个模块，也可以逐行选，
   或按文档模块名在某个端 / 模块下新建同名模块并归过去。只改归属，测试点 / 用例上的模块名不变。 */
import { ref, computed, watch } from 'vue'
import { api, seg } from '@/api/client'
import { useScopeStore } from '@/stores/scope'
import { useUiStore } from '@/stores/ui'
import { TgDialog } from '@/components/ui'
import { MATCH_TEXT, looseMatch } from './moduleLinks'
const props = defineProps({ modelValue: Boolean, taskId: { type: String, default: '' }, project: { type: String, default: '' }, links: { type: Object, default: () => ({}) }, counts: { type: Object, default: () => ({}) }, unit: { type: String, default: '条' }, canCreate: Boolean })
const emit = defineEmits(['update:modelValue', 'saved'])
const scope = useScopeStore(), ui = useUiStore()
const KEEP = '__keep__', AUTO = '__auto__', NEW = '__new__'
const picks = ref({}), busy = ref(false), only = ref('none'), all = ref(''), parent = ref(''), other = ref(null)
const flatten = (tree, out = []) => { (tree || []).forEach(n => { out.push(n); flatten(n.children, out) }); return out }
const names = computed(() => Object.keys(props.links))
const unlinked = computed(() => names.value.filter(m => !props.links[m].module_id))
watch(() => props.modelValue, async v => {
  if (!v) return
  picks.value = Object.fromEntries(names.value.map(m => [m, KEEP])); all.value = ''; parent.value = ''
  only.value = unlinked.value.length ? 'none' : 'all'
  other.value = null
  if (props.project && props.project !== scope.project) { try { other.value = flatten((await api.get(`/api/v1/projects/${seg(props.project)}/modules`)).tree) } catch (e) { other.value = []; ui.error(e) } }
})
const tree = computed(() => other.value || scope.flatModules)
const nodes = computed(() => tree.value.filter(n => n.kind !== 'terminal'))
const rows = computed(() => only.value === 'none' ? names.value.filter(m => !props.links[m].module_id) : names.value)
function applyAll() { if (all.value === '') return; const v = all.value === 'none' ? '' : all.value; rows.value.forEach(m => { picks.value[m] = v }) }
const changed = computed(() => names.value.filter(m => picks.value[m] !== KEEP && picks.value[m] !== undefined))
const creating = computed(() => changed.value.filter(m => picks.value[m] === NEW))
const ready = computed(() => changed.value.length && (!creating.value.length || parent.value))
async function save() {
  busy.value = true
  try {
    const links = {}
    changed.value.filter(m => picks.value[m] !== NEW).forEach(m => { links[m] = picks.value[m] === AUTO ? null : picks.value[m] })
    const r = await api.post(`/api/v1/tasks/${props.taskId}/module-links/batch`, { links, create: creating.value, create_under: parent.value })
    ui.toast(`已调整 ${r.changed} 个模块的归属${r.created?.length ? `，新建模块 ${r.created.length} 个` : ''}`, 'ok')
    if (r.created?.length && (!props.project || props.project === scope.project)) await scope.loadModules(true)
    emit('update:modelValue', false); emit('saved')
  } catch (e) { ui.error(e) } finally { busy.value = false }
}
</script>
<template>
  <TgDialog :model-value="modelValue" title="批量指定归属的项目模块" :ok="changed.length ? `保存 ${changed.length} 个` : '保存'" :busy="busy" :ok-disabled="!ready" wide @update:model-value="v => emit('update:modelValue', v)" @ok="save">
    <div class="mb-bar">
      <select v-model="only" class="select small mb-only"><option value="none">未归属的 {{ unlinked.length }} 个</option><option value="all">全部 {{ names.length }} 个</option></select>
      <span class="muted">统一指定为</span>
      <select v-model="all" class="select small mb-sel">
        <option value="" disabled>选择项目模块</option>
        <option :value="AUTO">自动对应</option><option value="none">不归属任何模块</option>
        <option v-if="canCreate" :value="NEW">按文档模块名新建同名模块</option>
        <option v-for="n in nodes" :key="n.module_id" :value="n.module_id">{{ n.path }}</option>
      </select>
      <button type="button" class="btn small primary" :disabled="all === '' || !rows.length" @click="applyAll">应用到下面 {{ rows.length }} 个</button>
    </div>
    <div v-if="creating.length" class="mb-bar">
      <span class="muted">{{ creating.length }} 个新建的模块建在</span>
      <select v-model="parent" class="select small mb-sel"><option value="" disabled>选择端或上级模块</option><option v-for="n in tree" :key="n.module_id" :value="n.module_id">{{ n.path || n.name }}{{ n.kind === 'terminal' ? '（端）' : '' }}</option></select>
      <span class="tiny muted">名称去掉章节序号，下面已有同名模块的直接用</span>
    </div>
    <div class="mb-list">
      <div v-for="m in rows" :key="m" class="mb-row">
        <div class="mb-name"><span :title="m">{{ m }}</span><span v-if="counts[m]" class="muted tiny">{{ counts[m] }} {{ unit }}</span></div>
        <div class="mb-now tiny" :class="{ none: !links[m].module_id, loose: looseMatch(links[m]) }" :title="MATCH_TEXT[links[m].match]">现在：{{ links[m].path || '未归属' }}{{ looseMatch(links[m]) ? ' ?' : '' }}</div>
        <select v-model="picks[m]" class="select small mb-sel" :class="{ on: picks[m] !== KEEP }">
          <option :value="KEEP">不改</option><option :value="AUTO">自动对应</option><option value="">不归属任何模块</option>
          <option v-if="canCreate" :value="NEW">新建同名模块</option>
          <option v-for="n in nodes" :key="n.module_id" :value="n.module_id">{{ n.path }}</option>
        </select>
      </div>
      <div v-if="!rows.length" class="muted tiny" style="padding:12px">{{ names.length ? '没有未归属的模块了，切到「全部」可以调整已归属的。' : '这个任务里还没有模块。' }}</div>
    </div>
    <div class="tiny muted" style="margin-top:8px">只改归属：测试点 / 用例上的模块名、版本和审核状态都不变，同一任务里的测试点与用例一起生效。<template v-if="!nodes.length">项目「{{ project || scope.project }}」还没有模块，{{ canCreate ? '可以选「按文档模块名新建同名模块」。' : '先到「项目 › 模块与端」添加。' }}</template></div>
  </TgDialog>
</template>
<style scoped>
.mb-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; font-size: 12.5px; }
.mb-only { flex: none; width: auto; }
.mb-sel { flex: 1 1 220px; min-width: 0; max-width: 100%; }
.mb-list { max-height: 46vh; overflow: auto; border: 1px solid #e3e8f0; border-radius: 4px; }
.mb-row { display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr) minmax(0, 1.2fr); gap: 10px; align-items: center; padding: 6px 10px; border-bottom: 1px solid #eef1f5; font-size: 12.5px; }
.mb-row:last-child { border-bottom: 0; }
.mb-name { display: flex; gap: 6px; align-items: baseline; min-width: 0; }
.mb-name span:first-child, .mb-now { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mb-name .tiny { flex: none; }
.mb-now { color: #5b7bb0; } .mb-now.loose { color: #a8741a; } .mb-now.none { color: #c0562b; }
.mb-row .mb-sel { flex: none; width: 100%; }
.mb-sel.on { border-color: #1a73d9; }
</style>
