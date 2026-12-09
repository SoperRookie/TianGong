<script setup>
/* 调整文档模块归属的项目模块：POST /api/v1/tasks/{id}/module-links { module, module_id }（'' = 不归属，null = 恢复自动对应）。
   只改归属，测试点 / 用例上的模块名不变。 */
import { ref, computed, watch } from 'vue'
import { api, seg } from '@/api/client'
import { useScopeStore } from '@/stores/scope'
import { useUiStore } from '@/stores/ui'
import { TgDialog } from '@/components/ui'
import { MATCH_TEXT } from './moduleLinks'
const props = defineProps({ modelValue: Boolean, taskId: { type: String, default: '' }, module: { type: String, default: '' }, project: { type: String, default: '' }, link: { type: Object, default: null }, count: { type: Number, default: 0 }, unit: { type: String, default: '条' } })
const emit = defineEmits(['update:modelValue', 'saved'])
const scope = useScopeStore(), ui = useUiStore()
const AUTO = '__auto__'
const pick = ref(''), kw = ref(''), busy = ref(false)
/* 任务所属项目和左上角当前项目不是同一个时，单独取任务所属项目的模块树 */
const other = ref(null)
const flatten = (tree, out = []) => { (tree || []).forEach(n => { out.push(n); flatten(n.children, out) }); return out }
watch(() => props.modelValue, async v => {
  if (!v) return
  kw.value = ''; pick.value = props.link?.match === 'manual' ? (props.link.module_id || '') : AUTO
  other.value = null
  if (props.project && props.project !== scope.project) { try { other.value = flatten((await api.get(`/api/v1/projects/${seg(props.project)}/modules`)).tree) } catch (e) { other.value = []; ui.error(e) } }
})
const nodes = computed(() => (other.value || scope.flatModules).filter(n => n.kind !== 'terminal'))
const shown = computed(() => { const k = kw.value.trim().toLowerCase(); return k ? nodes.value.filter(n => n.path.toLowerCase().includes(k)) : nodes.value })
async function save() {
  busy.value = true
  try {
    await api.post(`/api/v1/tasks/${props.taskId}/module-links`, { module: props.module, module_id: pick.value === AUTO ? null : pick.value })
    emit('update:modelValue', false); emit('saved')
  } catch (e) { ui.error(e) } finally { busy.value = false }
}
</script>
<template>
  <TgDialog :model-value="modelValue" title="归属的项目模块" ok="保存" :busy="busy" @update:model-value="v => emit('update:modelValue', v)" @ok="save">
    <div class="ml-head">
      <div><span class="muted">文档里的模块：</span><strong>{{ module }}</strong><span v-if="count" class="muted">（{{ count }} {{ unit }}）</span></div>
      <div class="tiny muted">现在：{{ link?.path || '未归属' }}<template v-if="link && (link.path || link.match === 'manual')"> · {{ MATCH_TEXT[link.match] }}</template></div>
    </div>
    <input v-model="kw" class="field small" placeholder="搜索项目模块" style="width:100%;margin:10px 0 6px" />
    <div class="ml-list">
      <label class="ml-opt"><input v-model="pick" type="radio" :value="AUTO" /> 自动对应<span class="muted tiny">按名称对到模块树，模块树改了跟着变</span></label>
      <label class="ml-opt"><input v-model="pick" type="radio" value="" /> 不归属任何模块</label>
      <label v-for="n in shown" :key="n.module_id" class="ml-opt"><input v-model="pick" type="radio" :value="n.module_id" /> <span :title="n.path">{{ n.path }}</span></label>
      <div v-if="!nodes.length" class="muted tiny" style="padding:8px 4px">项目「{{ project || scope.project }}」还没有模块，先到「项目 › 模块与端」添加。</div>
      <div v-else-if="!shown.length" class="muted tiny" style="padding:8px 4px">没有名称包含「{{ kw }}」的模块</div>
    </div>
    <div class="tiny muted" style="margin-top:8px">只改归属：测试点 / 用例上的模块名、版本和审核状态都不变。同一任务里这个模块的测试点与用例一起生效。</div>
  </TgDialog>
</template>
<style scoped>
.ml-head { display: flex; flex-direction: column; gap: 4px; }
.ml-list { max-height: 300px; overflow: auto; border: 1px solid #e3e8f0; border-radius: 4px; padding: 4px 0; }
.ml-opt { display: flex; align-items: center; gap: 8px; padding: 6px 10px; font-size: 12.5px; cursor: pointer; }
.ml-opt:hover { background: #f3f6fb; }
.ml-opt span:not(.muted) { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
