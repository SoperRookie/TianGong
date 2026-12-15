<script setup>
/* 左侧筛选：端（本项目的端——模块树第一层里标成端的节点；项目还没建端时退回系统内置的端）+ 模块树；筛选写入 scope.module / scope.moduleId / scope.terminal。
   选了某个端时模块树只显示这个端下面的模块；树里点端节点等于切换端筛选。
   树默认只展开到第一层（端），下面的模块点了才展开；选中的模块所在分支自动展开。
   计数：页面写了 scope.moduleIdCounts（按归属的项目模块）时每个节点连下级一起算，并多出「未归属」一项；否则按 scope.moduleCounts（按模块名）；页面写了 scope.moduleNodeCounts 时直接用它（每个节点已含下级）。 */
import { computed, ref, watch } from 'vue'
import { useScopeStore } from '@/stores/scope'
import { TERMINALS } from '@/utils/terminals'
import { TgIcon } from '@/components/ui'
const scope = useScopeStore()
const expanded = ref(new Set())
const byId = computed(() => scope.moduleIdCounts)
const byNode = computed(() => scope.moduleNodeCounts)   // 每个节点的数量已含下级（按任务数）
const counts = computed(() => scope.moduleCounts || {})
const total = computed(() => byNode.value ? byNode.value.total : Object.values(byId.value || counts.value).reduce((s, n) => s + n, 0))
const hasCounts = computed(() => !!(byNode.value || byId.value || scope.moduleCounts))
const unlinked = computed(() => byNode.value ? (byNode.value.unlinked || 0) : ((byId.value && byId.value['']) || 0))
function toggle(id) { const s = new Set(expanded.value); s.has(id) ? s.delete(id) : s.add(id); expanded.value = s }
const deep = n => (byId.value[n.module_id] || 0) + (n.children || []).reduce((s, c) => s + deep(c), 0)
function cnt(n) { if (byNode.value) return byNode.value.byNode[n.module_id] || 0; if (byId.value) return deep(n); if (!scope.moduleCounts) return null; const c = counts.value; return c[n.name] ?? c[n.path] ?? 0 }
const flat = computed(() => {
  const out = []
  const walk = (nodes, depth, hiddenParent) => (nodes || []).forEach(n => {
    const path = n.path || n.name
    if (!hiddenParent) out.push({ ...n, depth, path, has: !!(n.children && n.children.length) })
    walk(n.children, depth + 1, hiddenParent || !expanded.value.has(n.module_id))
  })
  const own = ends.value.find(e => e.key === scope.terminal)
  walk(own ? own.node.children : scope.modules.tree, 0, false)
  return out
})
/* 本项目的端：模块树第一层里 kind=terminal 的节点；通用 / 端到端 / 其他固定跟在后面 */
const ends = computed(() => (scope.modules.tree || []).filter(n => n.kind === 'terminal').map(n => ({ key: n.terminal_key || n.name, label: n.name, node: n })))
const FIXED = TERMINALS.filter(t => ['common', 'e2e', 'other'].includes(t.key))
// 只列项目自己的端 + 通用 / 端到端 / 其他：系统内置的 H5 / 游戏后台管理 / 商户后台不再默认出现，项目里有才显示
// （需求里识别到的端会自动并入项目的端清单；不要的端在「模块与端」里删掉或取消即可）
const endButtons = computed(() => { const l = [...ends.value, ...FIXED]; const cur = scope.terminal; return cur && !l.some(t => t.key === cur) ? [...ends.value, { key: cur, label: (TERMINALS.find(t => t.key === cur) || {}).label || cur }, ...FIXED] : l })   // 正选着的端不在清单里时也列出来，才取消得掉
const isChosen = n => n.kind === 'terminal' ? scope.terminal === (n.terminal_key || n.name) : (scope.moduleId ? scope.moduleId === n.module_id : scope.module === n.name)
function pick(n) {
  if (n.kind === 'terminal') return scope.setTerminal(scope.terminal === (n.terminal_key || n.name) ? '' : (n.terminal_key || n.name))
  isChosen(n) ? scope.setModule('') : scope.setModule(n.name, n.module_id)
}
/* 选中的模块所在分支展开到能看见它 */
watch([() => scope.moduleId, () => scope.flatModules], ([id, list]) => {
  if (!id || id === 'none') return
  const map = new Map(list.map(n => [n.module_id, n]))
  const s = new Set(expanded.value)
  for (let cur = map.get(map.get(id)?.parent_id); cur; cur = map.get(cur.parent_id)) s.add(cur.module_id)
  if (s.size !== expanded.value.size) expanded.value = s
}, { immediate: true })
</script>
<template>
  <aside class="scoped-sidebar">
    <div class="side-topline"><TgIcon name="layers" :size="15" /> 业务模块筛选 <span class="badge blue">按端</span></div>
    <div class="side-hint side-hint-name" :title="scope.project">{{ scope.project || '未选择项目' }}</div>
    <div class="side-hint"><span class="side-hint-text">{{ ends.length }} 个端 · {{ scope.flatModules.length - ends.length }} 个模块</span><router-link :to="{ name: 'modules' }">管理端与模块</router-link></div>
    <div class="tree-group">端</div>
    <div class="seg side-seg">
      <button type="button" :class="{ on: !scope.terminal }" @click="scope.setTerminal('')">全部端</button>
      <button v-for="t in endButtons" :key="t.key" type="button" :class="{ on: scope.terminal === t.key }" :title="t.label" @click="scope.setTerminal(t.key)">{{ t.label }}</button>
    </div>
    <div v-if="scope.project && !ends.length" class="muted tiny" style="padding:2px 14px 6px">本项目还没有建端，这里显示的是系统内置的端。</div>
    <div class="tree-group">模块</div>
    <button type="button" class="module-choice" :class="{ chosen: !scope.module }" @click="scope.setModule('')"><TgIcon name="folder" :size="14" /> 全部模块 <span v-if="hasCounts" class="cnt">{{ total }}</span></button>
    <button v-if="unlinked || scope.moduleId === 'none'" type="button" class="module-choice" :class="{ chosen: scope.moduleId === 'none' }" title="没有对上项目模块树的条目：需求是没挂模块的；测试点 / 用例是模块名没对上，在审核页的分组标题上可以指定归属" @click="scope.moduleId === 'none' ? scope.setModule('') : scope.setModule('未归属', 'none')"><TgIcon name="folder" :size="14" /> 未归属 <span class="cnt">{{ unlinked }}</span></button>
    <div v-for="n in flat" :key="n.module_id" class="tree-item" :class="'l' + Math.min(n.depth + 1, 5)" :style="{ paddingLeft: (n.depth * 12) + 'px' }">
      <span class="tw" :title="n.has ? (expanded.has(n.module_id) ? '收起' : '展开') : ''" @click="n.has && toggle(n.module_id)">{{ n.has ? (expanded.has(n.module_id) ? '▾' : '▸') : '·' }}</span>
      <button type="button" class="module-choice" :class="{ chosen: isChosen(n) }" :title="n.kind === 'terminal' ? `端：${n.name}` : n.path" @click="pick(n)">{{ n.name }}<span v-if="n.kind === 'terminal'" class="badge blue" style="margin-left:6px">端</span><span v-if="cnt(n) !== null && (n.kind !== 'terminal' || byId || byNode)" class="cnt">{{ cnt(n) }}</span></button>
    </div>
    <div v-if="!flat.length" class="muted tiny" style="padding:8px 14px">{{ scope.terminal && ends.some(e => e.key === scope.terminal) ? '这个端下面还没有模块' : '项目还没有端和模块' }}，到「项目 › 模块与端」添加。</div>
    <div class="side-foot"><div class="pill"><TgIcon name="shield" :size="13" /> AI 生成内容必须人工审核</div>端与模块来自项目「模块与端」页（产品线 › 项目 › 端 › 模块，连端在内最多 5 级）；端与模块筛选只作用于需求、待确认事项、设计任务、测试点 / 用例与用例库。</div>
  </aside>
</template>
