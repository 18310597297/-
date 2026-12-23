<script setup>
import Icon from './Icon.vue'

defineProps({
  label: { type: String, default: '' },
  value: { type: [String, Number], default: '-' },
  hint: { type: String, default: '' },
  icon: { type: String, default: 'activity' },
  tone: { type: String, default: '' },
})
</script>

<template>
  <div class="card stat-card" :class="tone ? `tone-${tone}` : ''">
    <div class="stat-top">
      <span class="stat-label">{{ label }}</span>
      <span class="stat-icon"><Icon :name="icon" :size="17" /></span>
    </div>
    <div class="stat-value">{{ value }}</div>
    <div v-if="hint" class="stat-hint">{{ hint }}</div>
  </div>
</template>
