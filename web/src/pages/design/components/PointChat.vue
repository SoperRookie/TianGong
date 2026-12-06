<script setup>
/* 审核页的 AI 对话窗口（测试点 / 用例共用，kind 区分）：用自然语言提要求，AI 给出修改 / 新增 / 删除提案，逐条勾选确认后才落地。
   不带遮罩的浮动窗，开着它也能继续在列表里勾选、翻看；勾选的条目会随提问带给 AI（修改 / 删除默认只针对它们）。
   用例内容多：勾选了就只把勾选的全文给 AI，没勾选时默认针对当前打开的那条。 */
import { ref, computed, watch, nextTick } from 'vue'
import { api } from '@/api/client'
import { useUiStore } from '@/stores/ui'
import { fmtTime } from '@/utils/format'
const props = defineProps({
  modelValue: Boolean, tid: { type: String, required: true },
  kind: { type: String, default: 'points' },         // points 测试点 / cases 用例
  checkedIds: { type: Array, default: () => [] },   // 列表里勾选的条目（测试点 tp_id / 用例 uid）
  currentId: { type: String, default: '' },         // 当前打开的条目：用例页没勾选时默认针对它
  canAi: Boolean, canApply: Boolean, canDelete: Boolean,
})
const emit = defineEmits(['update:modelValue', 'changed', 'locate'])
const ui = useUiStore()
const messages = ref([]), text = ref(''), sending = ref(false), applying = ref(''), err = ref(''), useFocus = ref(true)
const picked = ref({})        // msg_id → Set(op_id)：每条回复里勾选要应用的提案
const body = ref(null)
const isCase = computed(() => props.kind === 'cases')
const noun = computed(() => (isCase.value ? '用例' : '测试点'))
const base = computed(() => `/api/v1/tasks/${props.tid}/${isCase.value ? 'cases' : 'points'}/chat`)
const scopeIds = computed(() => (props.checkedIds.length ? props.checkedIds : (isCase.value && props.currentId ? [props.currentId] : [])))
const focus = computed(() => (useFocus.value ? scopeIds.value : []))
const EXAMPLES = computed(() => isCase.value
  ? ['把这条的预期结果写具体，带上提示文案', '步骤太粗，拆成能照着操作的几步', '照这条再补一条弱网场景的用例', '把勾选的几条优先级改成 P1']
  : ['把勾选的几条改成带具体提示文案', '登录模块补充弱网和超时场景', '删掉和 TP003 重复的测试点', 'TP012 太粗了，按成功和失败拆成两条'])
const OP = { modify: ['修改', 'blue'], add: ['新增', 'green'], delete: ['删除', 'red'] }
const ST = { applied: ['已应用', 'green'], rejected: ['已忽略', 'gray'], stale: ['已失效', 'orange'] }
const toBottom = () => nextTick(() => { if (body.value) body.value.scrollTop = body.value.scrollHeight })
function accept(list) {
  messages.value = list || []
  const next = {}
  for (const m of messages.value) {
    if (m.role !== 'assistant') continue
    const pend = (m.ops || []).filter(o => o.status === 'pending' && usable(o)).map(o => o.op_id)
    const old = picked.value[m.id]
    next[m.id] = new Set(old ? pend.filter(id => old.has(id)) : pend)   // 新提案默认全选，已有的保留勾选状态
  }
  picked.value = next
}
async function load() {
  err.value = ''
  try { accept((await api.get(base.value)).messages); toBottom() } catch (e) { err.value = e.message }
}
watch(() => [props.modelValue, props.tid, props.kind], ([open]) => { if (open) load() }, { immediate: true })
const usable = o => o.op !== 'delete' || props.canDelete
const pending = m => (m.ops || []).filter(o => o.status === 'pending')
const pickedOf = m => [...(picked.value[m.id] || [])]
function toggle(m, o) { const s = new Set(picked.value[m.id] || []); s.has(o.op_id) ? s.delete(o.op_id) : s.add(o.op_id); picked.value = { ...picked.value, [m.id]: s } }
async function send() {
  const msg = text.value.trim()
  if (!msg || sending.value || !props.canAi) return
  sending.value = true; err.value = ''
  messages.value = [...messages.value, { id: '_tmp', role: 'user', text: msg }]
  text.value = ''; toBottom()
  try { accept((await api.post(base.value, isCase.value ? { message: msg, focus_uids: focus.value } : { message: msg, focus_ids: focus.value })).messages) }
  catch (e) { err.value = e.message; messages.value = messages.value.filter(m => m.id !== '_tmp'); text.value = msg }
  finally { sending.value = false; toBottom() }
}
async function decide(m, action, ids) {
  if (!ids.length || applying.value) return
  applying.value = m.id; err.value = ''
  try {
    const r = await api.post(`${base.value}/apply`, { msg_id: m.id, op_ids: ids, action })
    accept(r.messages)
    if (action === 'apply') {
      emit('changed')
      ui.toast(`已应用 ${r.applied.length} 条` + (r.skipped.length ? `，${r.skipped.length} 条已失效跳过` : ''), r.skipped.length ? 'warn' : 'ok')
    }
  } catch (e) { err.value = e.message; if (e.status === 409) load() } finally { applying.value = '' }
}
async function clear() {
  if (!messages.value.length || !await ui.confirm('清空对话？', '只清空对话记录，已应用的改动不受影响。', { ok: '清空', danger: true })) return
  try { await api.del(base.value); accept([]) } catch (e) { err.value = e.message }
}
function onKey(e) { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send() } }
</script>
<template>
  <aside v-if="modelValue" class="pc" role="dialog" aria-label="AI 对话" @keydown.stop>
    <div class="pc-head">
      <div><strong>AI 对话</strong><div class="tiny muted">说出要怎么改，AI 给出提案，确认后才生效</div></div>
      <div class="row">
        <span v-if="messages.length && canAi" class="link tiny" @click="clear">清空</span>
        <button type="button" class="drawer-x" aria-label="关闭" @click="emit('update:modelValue', false)">×</button>
      </div>
    </div>
    <div ref="body" class="pc-body">
      <div v-if="!messages.length" class="pc-empty muted">
        <div>可以这样说：</div>
        <div v-for="t in EXAMPLES" :key="t" class="pc-eg" @click="text = t">{{ t }}</div>
      </div>
      <div v-for="m in messages" :key="m.id" class="pc-msg" :class="m.role">
        <div class="pc-bubble">
          <div class="pc-text">{{ m.text }}</div>
          <div v-if="m.role === 'user' && (m.focus_ids || []).length" class="tiny pc-focus">针对 {{ m.focus_ids.length }} 条：{{ m.focus_ids.slice(0, 6).join('、') }}{{ m.focus_ids.length > 6 ? ' 等' : '' }}</div>
          <div v-if="m.role === 'assistant' && m.total && m.full < m.total" class="tiny muted pc-focus">{{ m.full ? `本次只把 ${m.full} 条用例的全文给了 AI，其余 ${m.total - m.full} 条只给了标题` : `用例较多且没有勾选，本次只给了 AI 标题清单，只能新增或删除；要修改请先勾选` }}</div>
          <div v-for="d in m.dropped || []" :key="d" class="tiny pc-drop">未采纳：{{ d }}</div>
          <template v-if="(m.ops || []).length">
            <div v-for="o in m.ops" :key="o.op_id" class="pc-op" :class="{ done: o.status !== 'pending' }">
              <div class="row pc-op-head">
                <input v-if="o.status === 'pending' && canApply" type="checkbox" :checked="(picked[m.id] || new Set()).has(o.op_id)" :disabled="!usable(o)" :title="usable(o) ? '' : '删除需要「删除项目内数据」权限'" @change="toggle(m, o)" />
                <span class="badge" :class="OP[o.op][1]">{{ OP[o.op][0] }}</span>
                <span v-if="o.tp_id || o.case_id" class="link mono" title="在列表里定位" @click="emit('locate', o.tp_id || o.uid)">{{ o.tp_id || o.case_id }}</span>
                <span class="tiny muted pc-mod" :title="o.module">{{ o.module }}</span>
                <span v-if="ST[o.status]" class="badge" :class="ST[o.status][1]" :title="o.note || ''">{{ ST[o.status][0] }}</span>
              </div>
              <template v-if="isCase">
                <div class="pc-after" :class="{ 'pc-del': o.op === 'delete' }">{{ o.title }}</div>
                <div v-for="c in o.changes || []" :key="c.field" class="pc-chg">
                  <div class="tiny muted">{{ c.label }}</div>
                  <div v-if="c.before" class="pc-before del">{{ c.before }}</div>
                  <div class="pc-after">{{ c.after || '（清空）' }}</div>
                </div>
              </template>
              <template v-else>
                <div v-if="o.before" class="pc-before" :class="{ del: o.op === 'delete' }">{{ o.before }}</div>
                <div v-if="o.after" class="pc-after">{{ o.after }}</div>
              </template>
              <div v-if="o.reason || o.note" class="tiny muted">{{ o.note || o.reason }}</div>
            </div>
            <div v-if="pending(m).length && canApply" class="row pc-acts">
              <button type="button" class="btn small primary" :disabled="!pickedOf(m).length || !!applying" @click="decide(m, 'apply', pickedOf(m))">{{ applying === m.id ? '处理中…' : `应用所选 ${pickedOf(m).length} 条` }}</button>
              <button type="button" class="btn small" :disabled="!!applying" @click="decide(m, 'reject', pending(m).map(o => o.op_id))">全部忽略</button>
            </div>
            <div v-else-if="pending(m).length" class="tiny muted">{{ isCase ? '应用提案需要用例的编辑权限' : '应用提案需要测试点的编辑与评审权限' }}</div>
          </template>
          <div v-if="m.at" class="tiny muted pc-at">{{ fmtTime(m.at) }}</div>
        </div>
      </div>
      <div v-if="sending" class="pc-msg assistant"><div class="pc-bubble"><span class="spinner" /> AI 正在看需求和{{ noun }}…</div></div>
    </div>
    <div v-if="err" class="err-box pc-err">{{ err }}</div>
    <div class="pc-foot">
      <label v-if="scopeIds.length" class="row tiny pc-scope"><input type="checkbox" v-model="useFocus" /> {{ checkedIds.length ? `只针对列表里勾选的 ${checkedIds.length} 条` : '只针对当前打开的这条用例' }}</label>
      <div v-else class="tiny muted pc-scope">在列表里勾选{{ noun }}后提问，可以只改勾选的</div>
      <div class="row pc-input">
        <textarea v-model="text" class="field" rows="2" maxlength="4000" :disabled="!canAi" :placeholder="canAi ? '输入要求，Enter 发送，Shift+Enter 换行' : `没有 AI 修改${noun}的权限`" @keydown="onKey" />
        <button type="button" class="btn primary" :disabled="!text.trim() || sending || !canAi" @click="send">发送</button>
      </div>
    </div>
  </aside>
</template>
<style scoped>
.pc { position: fixed; right: 18px; bottom: 54px; z-index: 60; width: min(440px, calc(100vw - 24px)); height: min(680px, calc(100vh - 110px)); display: flex; flex-direction: column; background: #fff; border: 1px solid #d9dfe8; border-radius: 10px; box-shadow: 0 12px 36px rgba(24, 39, 75, .18); }
.pc-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; padding: 10px 12px; border-bottom: 1px solid #e8ecf2; }
.pc-body { flex: 1; overflow: auto; padding: 12px; display: flex; flex-direction: column; gap: 10px; background: #f7f9fc; }
.pc-empty { font-size: 12px; display: flex; flex-direction: column; gap: 6px; }
.pc-eg { padding: 6px 9px; border: 1px dashed #cfd7e3; border-radius: 6px; background: #fff; cursor: pointer; color: #3d4b63; }
.pc-eg:hover { border-color: var(--blue, #3b6fe0); }
.pc-msg { display: flex; }
.pc-msg.user { justify-content: flex-end; }
.pc-bubble { max-width: 94%; padding: 8px 10px; border-radius: 8px; background: #fff; border: 1px solid #e3e8f0; font-size: 13px; }
.pc-msg.user .pc-bubble { background: #e9f0ff; border-color: #cddcff; }
.pc-text { white-space: pre-wrap; word-break: break-word; }
.pc-focus { color: #5c697b; margin-top: 4px; }
.pc-drop { color: #b26a00; margin-top: 4px; }
.pc-op { margin-top: 8px; padding: 7px 8px; border: 1px solid #e3e8f0; border-radius: 6px; background: #fbfcfe; }
.pc-op.done { opacity: .75; }
.pc-op-head { gap: 6px; margin-bottom: 4px; }
.pc-mod { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pc-before { color: #8a94a6; font-size: 12px; }
.pc-before.del { text-decoration: line-through; }
.pc-before, .pc-after { white-space: pre-wrap; word-break: break-word; }
.pc-del { text-decoration: line-through; color: #8a94a6; }
.pc-chg { margin-top: 4px; padding-left: 8px; border-left: 2px solid #e3e8f0; }
.pc-after { color: #1d2b45; margin: 2px 0; }
.pc-acts { gap: 6px; margin-top: 8px; }
.pc-at { margin-top: 4px; text-align: right; }
.pc-err { margin: 0 12px 6px; }
.pc-foot { padding: 8px 12px 10px; border-top: 1px solid #e8ecf2; }
.pc-scope { gap: 5px; margin-bottom: 6px; }
.pc-input { gap: 8px; align-items: flex-end; }
.pc-input textarea { flex: 1; resize: none; }
.link { cursor: pointer; }
</style>
