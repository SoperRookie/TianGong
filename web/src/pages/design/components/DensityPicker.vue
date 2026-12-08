<script setup>
/* 任务颗粒度：精简 / 标准 / 详尽。v-model 为 lean / standard / detailed；空值表示用系统默认（由 /api/v1/models 的 default_density 给出）。 */
import { computed } from 'vue'
import { TgSeg } from '@/components/ui'
import { DENSITY_ITEMS, DENSITY_HINT } from './taskUtils'
const props = defineProps({ modelValue: { type: String, default: '' }, fallback: { type: String, default: 'lean' } })
defineEmits(['update:modelValue'])
const value = computed(() => props.modelValue || props.fallback)
</script>
<template>
  <div>
    <TgSeg :model-value="value" :items="DENSITY_ITEMS" @update:model-value="v => $emit('update:modelValue', v)" />
    <div class="tiny muted" style="margin-top:5px">{{ DENSITY_HINT[value] }}</div>
  </div>
</template>
