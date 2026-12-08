<script setup>
/* 页头：标题 · 徽标；右侧 #actions（主按钮 + 更多）；#back 返回链接。
   页面说明（sub 属性的那行介绍文字）2026-12-08 起不再显示；#sub 插槽放的是对象自身的信息（项目 / 负责人 / 编号等），照常显示。 */
defineProps({ title: { type: String, default: '' }, sub: { type: String, default: '' } })
</script>
<template>
  <div v-if="$slots.back" class="back"><slot name="back" /></div>
  <div class="page-heading">
    <div>
      <h1><slot name="title">{{ title }}</slot> <slot name="badge" /></h1>
      <p v-if="$slots.sub"><slot name="sub" /></p>
    </div>
    <div v-if="$slots.actions" class="actions"><slot name="actions" /></div>
  </div>
</template>
