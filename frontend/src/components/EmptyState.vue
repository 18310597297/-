<script setup>
import Icon from './Icon.vue'

defineProps({
  title: { type: String, default: '暂无数据' },
  hint: { type: String, default: '' },
  icon: { type: String, default: 'layers' },
})
</script>

<template>
  <div class="empty">
    <span class="empty-icon"><Icon :name="icon" :size="20" /></span>
    <div>{{ title }}</div>
    <div v-if="hint" class="faint small">{{ hint }}</div>
    <slot />
  </div>
</template>
