<script setup>
/* 审核工作台的脑图视图（kity + kityminder-core，与旧版界面同一内核，脚本在 /vendor 下按需加载）。
   root 为 { data: { text, key?, resource? }, children: [...] }；带 key 的节点（测试点 / 用例）被选中时抛出 select，
   双击抛出 open。内容变了但节点没增减时只改文字与标签，不重排整张图，展开 / 缩放状态保留。 */
import { ref, watch, onMounted, onBeforeUnmount } from 'vue'
const props = defineProps({ root: { type: Object, default: null }, sel: { type: String, default: '' }, hint: { type: String, default: '' } })
const emit = defineEmits(['select', 'open'])
const box = ref(null), state = ref('loading'), err = ref('')
let minder = null, alive = true, shape = '', muted = false

let loader = null
function loadKernel() {
  if (window.kityminder) return Promise.resolve()
  if (!loader) {
    const script = src => new Promise((ok, fail) => { const s = document.createElement('script'); s.src = src; s.onload = ok; s.onerror = () => fail(new Error(`脑图内核加载失败：${src}`)); document.head.appendChild(s) })
    const css = document.createElement('link'); css.rel = 'stylesheet'; css.href = '/vendor/kityminder.core.css?v=2'; document.head.appendChild(css)
    loader = script('/vendor/kity.min.js?v=2').then(() => script('/vendor/kityminder.core.min.js?v=2')).catch(e => { loader = null; throw e })
  }
  return loader
}
const sleep = ms => new Promise(r => setTimeout(r, ms))
const keysOf = n => [n.data.key || `#${n.data.text}`, ...(n.children || []).flatMap(keysOf)]
const flat = (n, out = {}) => { if (n.data.key) out[n.data.key] = n.data; (n.children || []).forEach(c => flat(c, out)); return out }
function each(fn) { try { minder?.getRoot().traverse(fn) } catch { /* 图已销毁 */ } }
function nodeOf(key) { let hit = null; each(n => { if (!hit && n.getData('key') === key) hit = n }); return hit }

async function mount() {
  if (!props.root || !box.value) return
  state.value = 'loading'
  try { await loadKernel() } catch (e) { state.value = 'error'; err.value = e.message; return }
  if (!alive || !box.value) return
  try { minder?.destroy?.() } catch { /* 忽略 */ }
  box.value.innerHTML = ''
  const m = new window.kityminder.Minder({ renderTo: box.value })
  minder = m
  m.importJson({ root: props.root, template: 'right', theme: 'fresh-blue' })
  shape = keysOf(props.root).join('|')
  m.on('selectionchange', () => {
    if (muted) return
    const key = m.getSelectedNode()?.getData('key')
    if (key && key !== props.sel) emit('select', key)
  })
  m.on('dblclick', () => { const key = m.getSelectedNode()?.getData('key'); if (key) emit('open', key) })
  // 首次导入时文字宽度还没量好，节点会叠在一起：多轮 refresh → layout 收敛后再揭开；大图少跑几轮
  await sleep(80)
  const t0 = performance.now()
  try { m.refresh() } catch { /* 忽略 */ }
  const cost = performance.now() - t0
  const rounds = cost > 800 ? 1 : cost > 250 ? 2 : 4
  for (let i = 0; i < rounds && alive && minder === m; i++) {
    await sleep(cost > 250 ? 120 : 300)
    try { m.layout() } catch { /* 忽略 */ }
    await sleep(cost > 250 ? 120 : 300)
    if (i < rounds - 1) { try { m.refresh() } catch { /* 忽略 */ } }
  }
  if (!alive || minder !== m) return
  try { m.execCommand('camera', m.getRoot(), 100) } catch { /* 忽略 */ }
  state.value = 'ready'
  focus(props.sel)
}
/** 节点没增减：只把变了的文字 / 标签写回去 */
function patch() {
  const want = flat(props.root)
  let changed = false
  each(n => {
    const d = want[n.getData('key')]
    if (!d) return
    if (n.getData('text') !== d.text || JSON.stringify(n.getData('resource') || []) !== JSON.stringify(d.resource || [])) {
      n.setData('text', d.text); n.setData('resource', d.resource || []); n.render(); changed = true
    }
  })
  if (changed) { try { minder.layout() } catch { /* 忽略 */ } }
}
function focus(key) {
  if (!minder || !key || minder.getSelectedNode()?.getData('key') === key) return
  const n = nodeOf(key); if (!n) return
  muted = true
  try { minder.select(n, true); minder.execCommand('camera', n, 200) } catch { /* 忽略 */ }   // 外部选中（列表 / 快捷键 / 审核后跳下一条）时把节点移到视野中间
  muted = false
}
watch(() => props.root, r => {
  if (!r) return
  if (!minder || state.value !== 'ready' || keysOf(r).join('|') !== shape) mount(); else patch()
})
watch(() => props.sel, focus)
onMounted(mount)
onBeforeUnmount(() => { alive = false; try { minder?.destroy?.() } catch { /* 忽略 */ } minder = null })
const zoom = d => { try { minder.execCommand(d > 0 ? 'zoomIn' : 'zoomOut') } catch { /* 忽略 */ } }
function expand(level) { try { minder.execCommand('ExpandToLevel', level); setTimeout(() => { try { minder.refresh(); minder.layout() } catch { /* 忽略 */ } }, 60) } catch { /* 忽略 */ } }
const center = () => { try { minder.execCommand('camera', minder.getSelectedNode() || minder.getRoot(), 300) } catch { /* 忽略 */ } }
</script>
<template>
  <div class="wm">
    <div class="wm-bar">
      <button type="button" class="btn small" @click="zoom(1)">放大</button>
      <button type="button" class="btn small" @click="zoom(-1)">缩小</button>
      <button type="button" class="btn small" @click="expand(9999)">展开全部</button>
      <button type="button" class="btn small" @click="expand(2)">收起到模块</button>
      <button type="button" class="btn small" @click="center">定位选中</button>
      <span class="tiny muted wm-hint">{{ hint || '点节点在右侧查看并审核；滚轮缩放，拖动画布' }}</span>
    </div>
    <div class="wm-wrap">
      <div ref="box" class="wm-box" />
      <div v-if="state !== 'ready'" class="wm-veil" :class="{ err: state === 'error' }">{{ state === 'error' ? err : '脑图布局中…' }}</div>
    </div>
  </div>
</template>
<style scoped>
.wm { display: flex; flex-direction: column; flex: 1; min-height: 0; }
.wm-bar { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; padding: 8px 12px; border-bottom: 1px solid #edf0f3; }
.wm-hint { margin-left: auto; }
.wm-wrap { position: relative; flex: 1; min-height: 520px; background: #fafbfc; }
.wm-box { position: absolute; inset: 0; overflow: hidden; }
.wm-box :deep(.km-view) { width: 100%; height: 100%; }
.wm-veil { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; background: #fafbfc; color: #8b95a5; font-size: 13px; z-index: 5; }
.wm-veil.err { color: var(--red, #db5361); }
</style>
