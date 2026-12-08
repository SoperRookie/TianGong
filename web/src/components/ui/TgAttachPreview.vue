<script setup>
/* 附件预览（灯箱）：图片 / 视频 / 文本直接在页面上看，其余类型给下载。带登录凭证取文件，所以不能直接用 <img src>。
   用法：<TgAttachPreview v-model="att" :list="atts" :url="a => `/api/v1/plans/${id}/attachments/${a.att_id}`" />，v-model 是当前附件（null = 关闭）。 */
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { api } from '@/api/client'
import { fmtSize } from '@/utils/format'
const props = defineProps({ modelValue: { type: Object, default: null }, list: { type: Array, default: () => [] }, url: { type: Function, required: true } })
const emit = defineEmits(['update:modelValue'])
const src = ref(''), text = ref(''), loading = ref(false), error = ref(''), zoom = ref(false)
const IMG = /\.(png|jpe?g|gif|webp|bmp|svg|ico|avif)$/i, VID = /\.(mp4|webm|mov|m4v)$/i, TXT = /\.(log|txt|json|xml|har|ya?ml|md|csv)$/i
const kindOf = a => !a ? '' : IMG.test(a.filename || '') || /^image\//.test(a.content_type || '') ? 'image' : VID.test(a.filename || '') ? 'video' : TXT.test(a.filename || '') ? 'text' : 'file'
const kind = computed(() => kindOf(props.modelValue))
const idx = computed(() => props.list.findIndex(a => a.att_id === props.modelValue?.att_id))
function free() { if (src.value) URL.revokeObjectURL(src.value); src.value = ''; text.value = '' }
async function load(a) {
  free(); error.value = ''; zoom.value = false
  if (!a || kindOf(a) === 'file') return
  loading.value = true
  try {
    const blob = await api.blob(props.url(a))
    if (props.modelValue?.att_id !== a.att_id) return   // 取回来时已经切到别的附件
    if (kindOf(a) === 'text') text.value = (await blob.slice(0, 512 * 1024).text()) + (blob.size > 512 * 1024 ? '\n\n…（只显示前 512KB，完整内容请下载）' : '')
    else src.value = URL.createObjectURL(blob)
  } catch (e) { error.value = e.message || '加载失败' } finally { loading.value = false }
}
watch(() => props.modelValue?.att_id, () => load(props.modelValue), { immediate: true })
onBeforeUnmount(free)
const close = () => emit('update:modelValue', null)
function step(d) { const n = props.list[idx.value + d]; if (n) emit('update:modelValue', n) }
async function download() { try { await api.download(props.url(props.modelValue), props.modelValue.filename) } catch (e) { error.value = e.message || '下载失败' } }
function onKey(e) { if (!props.modelValue) return; if (e.key === 'Escape') { e.stopPropagation(); close() } else if (e.key === 'ArrowLeft') step(-1); else if (e.key === 'ArrowRight') step(1) }
watch(() => !!props.modelValue, v => { v ? window.addEventListener('keydown', onKey, true) : window.removeEventListener('keydown', onKey, true) }, { immediate: true })
onBeforeUnmount(() => window.removeEventListener('keydown', onKey, true))
</script>
<template>
  <Teleport to="body">
    <div v-if="modelValue" class="ap-mask" @click.self="close">
      <div class="ap-bar">
        <span class="ap-name" :title="modelValue.filename">{{ modelValue.filename }}</span>
        <span class="ap-meta">{{ fmtSize(modelValue.size) }}<template v-if="list.length > 1 && idx >= 0"> · {{ idx + 1 }} / {{ list.length }}</template></span>
        <span class="ap-grow" />
        <button v-if="list.length > 1" type="button" class="ap-btn" :disabled="idx <= 0" @click="step(-1)">‹ 上一个</button>
        <button v-if="list.length > 1" type="button" class="ap-btn" :disabled="idx >= list.length - 1" @click="step(1)">下一个 ›</button>
        <button type="button" class="ap-btn" @click="download">下载</button>
        <button type="button" class="ap-btn" @click="close">关闭 Esc</button>
      </div>
      <div class="ap-body" @click.self="close">
        <div v-if="loading" class="ap-tip">加载中…</div>
        <div v-else-if="error" class="ap-tip">{{ error }}</div>
        <img v-else-if="kind === 'image' && src" :src="src" :alt="modelValue.filename" :class="{ zoom }" @click="zoom = !zoom" />
        <video v-else-if="kind === 'video' && src" :src="src" controls autoplay />
        <pre v-else-if="kind === 'text'">{{ text }}</pre>
        <div v-else class="ap-tip">这种文件不能在页面上预览，请下载后查看。<br /><button type="button" class="ap-btn" style="margin-top:12px" @click="download">下载 {{ modelValue.filename }}</button></div>
      </div>
    </div>
  </Teleport>
</template>
<style scoped>
.ap-mask { position: fixed; inset: 0; z-index: 3000; background: rgba(12, 18, 32, .86); display: flex; flex-direction: column; }
.ap-bar { display: flex; align-items: center; gap: 10px; padding: 10px 16px; color: #e8edf7; font-size: 13px; }
.ap-name { font-weight: 700; max-width: 46vw; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ap-meta { color: #9fb0cc; font-size: 12px; }
.ap-grow { flex: 1; }
.ap-btn { height: 28px; padding: 0 10px; border: 1px solid rgba(255, 255, 255, .28); border-radius: 4px; background: rgba(255, 255, 255, .08); color: #fff; font-size: 12px; cursor: pointer; }
.ap-btn:disabled { opacity: .4; cursor: default; }
.ap-body { flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; overflow: auto; padding: 0 16px 16px; }
.ap-body img { max-width: 100%; max-height: 100%; object-fit: contain; cursor: zoom-in; background: #fff; }
.ap-body img.zoom { max-width: none; max-height: none; cursor: zoom-out; align-self: flex-start; }
.ap-body video { max-width: 100%; max-height: 100%; }
.ap-body pre { align-self: stretch; width: 100%; margin: 0; padding: 14px; overflow: auto; background: #101827; color: #d6deee; font-size: 12px; line-height: 1.5; white-space: pre-wrap; word-break: break-all; border-radius: 4px; }
.ap-tip { color: #cfd8ea; font-size: 13px; text-align: center; }
</style>
