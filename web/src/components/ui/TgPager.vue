<script setup>
/* 分页：page / size v-model，total 总数。
   auto：总数不超过最小每页数且在第 1 页时整个不渲染（小列表不占位）；compact：窄栏（工作台左列表）用的紧凑样式；unit：计数单位。
   page 超出范围时按最后一页显示（数据变少时不用调用方回写）。 */
import { computed } from 'vue'
import { PAGE_SIZES } from '@/utils/usePager'
const props = defineProps({
  page: { type: Number, default: 1 }, size: { type: Number, default: 20 }, total: { type: Number, default: 0 },
  sizes: { type: Array, default: () => PAGE_SIZES }, auto: Boolean, compact: Boolean, unit: { type: String, default: '条' },
})
const emit = defineEmits(['update:page', 'update:size'])
const pages = computed(() => Math.max(1, Math.ceil(props.total / (props.size || 1))))
const cur = computed(() => Math.min(Math.max(1, props.page || 1), pages.value))
const hidden = computed(() => props.auto && cur.value === 1 && props.total <= Math.min(...props.sizes))
</script>
<template>
  <div v-if="!hidden" class="table-footer pager" :class="{ compact }">
    <span class="muted">共 {{ total }} {{ unit }}<template v-if="!compact || pages > 1"> · 第 {{ cur }} / {{ pages }} 页</template></span>
    <span class="row nowrap">
      <select class="select small" :value="size" @change="emit('update:size', +$event.target.value); emit('update:page', 1)"><option v-for="s in sizes" :key="s" :value="s">{{ s }} {{ unit }} / 页</option></select>
      <button type="button" class="btn small" :disabled="cur <= 1" @click="emit('update:page', cur - 1)">上一页</button>
      <button type="button" class="btn small" :disabled="cur >= pages" @click="emit('update:page', cur + 1)">下一页</button>
    </span>
  </div>
</template>
<style scoped>
.pager .nowrap { flex-wrap: nowrap; gap: 6px; }
.pager.compact { padding: 7px 10px; gap: 6px; flex-wrap: wrap; }
.pager.compact .select { max-width: 92px; }
</style>
