<script setup>
/* 左侧筛选：端（本项目的端——模块树第一层里标成端的节点；项目还没建端时退回系统内置的端）+ 模块树；筛选写入 scope.module / scope.terminal。
   选了某个端时模块树只显示这个端下面的模块；树里点端节点等于切换端筛选。 */
import { computed, ref } from 'vue'
import { useScopeStore } from '@/stores/scope'
import { TERMINALS } from '@/utils/terminals'
import { TgIcon } from '@/components/ui'
const scope = useScopeStore()
const collapsed = ref(new Set())
const counts = computed(() => scope.moduleCounts || {})
const total = computed(() => Object.values(counts.value).reduce((s, n) => s + n, 0))
function toggle(id) { const s = new Set(collapsed.value); s.has(id) ? s.delete(id) : s.add(id); collapsed.value = s }
function cnt(n) { const c = counts.value; if (!scope.moduleCounts) return null; return c[n.name] ?? c[n.path] ?? 0 }
const flat = computed(() => {
  const out = []
  const walk = (nodes, depth, hiddenParent) => (nodes || []).forEach(n => {
    const path = n.path || n.name
    if (!hiddenParent) out.push({ ...n, depth, path, has: !!(n.children && n.children.length) })
    walk(n.children, depth + 1, hiddenParent || collapsed.value.has(n.module_id))
  })
  const own = ends.value.find(e => e.key === scope.terminal)
  walk(own ? own.node.children : scope.modules.tree, 0, false)
  return out
})
/* 本项目的端：模块树第一层里 kind=terminal 的节点；通用 / 端到端 / 其他固定跟在后面 */
const ends = computed(() => (scope.modules.tree || []).filter(n => n.kind === 'terminal').map(n => ({ key: n.terminal_key || n.name, label: n.name, node: n })))
const FIXED = TERMINALS.filter(t => ['common', 'e2e', 'other'].includes(t.key))
const endButtons = computed(() => ends.value.length ? [...ends.value, ...FIXED] : TERMINALS)
function pick(n) {
  if (n.kind === 'terminal') return scope.setTerminal(scope.terminal === (n.terminal_key || n.name) ? '' : (n.terminal_key || n.name))
  scope.setModule(scope.module === n.name ? '' : n.name)
}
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
    <button type="button" class="module-choice" :class="{ chosen: !scope.module }" @click="scope.setModule('')"><TgIcon name="folder" :size="14" /> 全部模块 <span v-if="scope.moduleCounts" class="cnt">{{ total }}</span></button>
    <div v-for="n in flat" :key="n.module_id" class="tree-item" :class="'l' + Math.min(n.depth + 1, 5)" :style="{ paddingLeft: (n.depth * 12) + 'px' }">
      <span class="tw" @click="n.has && toggle(n.module_id)">{{ n.has ? (collapsed.has(n.module_id) ? '▸' : '▾') : '·' }}</span>
      <button type="button" class="module-choice" :class="{ chosen: n.kind === 'terminal' ? scope.terminal === (n.terminal_key || n.name) : scope.module === n.name }" :title="n.kind === 'terminal' ? `端：${n.name}` : n.path" @click="pick(n)">{{ n.name }}<span v-if="n.kind === 'terminal'" class="badge blue" style="margin-left:6px">端</span><span v-else-if="cnt(n) !== null" class="cnt">{{ cnt(n) }}</span></button>
    </div>
    <div v-if="!flat.length" class="muted tiny" style="padding:8px 14px">{{ scope.terminal && ends.some(e => e.key === scope.terminal) ? '这个端下面还没有模块' : '项目还没有端和模块' }}，到「项目 › 模块与端」添加。</div>
    <div class="side-foot"><div class="pill"><TgIcon name="shield" :size="13" /> AI 生成内容必须人工审核</div>端与模块来自项目「模块与端」页（产品线 › 项目 › 端 › 模块，连端在内最多 5 级）；端与模块筛选只作用于需求、待确认事项、设计任务、测试点 / 用例与用例库。</div>
  </aside>
</template>
