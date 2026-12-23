<script setup>
import { computed } from 'vue'

const props = defineProps({
  value: { type: String, default: '' },
  label: { type: String, default: '' },
  tone: { type: String, default: '' },
  dot: { type: Boolean, default: true },
})

const MAP = {
  done: ['ok', '已结束'],
  complete: ['ok', '已达标'],
  uploaded: ['ok', '已上传'],
  verified: ['ok', '已核验'],
  success: ['ok', '成功'],
  ok: ['ok', '正常'],
  running: ['info', '进行中'],
  fetch: ['info', '取数中'],
  compass: ['info', '商品卡'],
  pending: ['muted', '待处理'],
  planned: ['info', '待执行'],
  partial: ['warn', '部分完成'],
  quota_limited: ['warn', '额度受限'],
  skipped: ['warn', '已跳过'],
  no_data: ['muted', '无数据'],
  dry_run: ['warn', '演练'],
  failed: ['danger', '失败'],
  error: ['danger', '异常'],
  canceled: ['muted', '已取消'],
  not_started: ['muted', '未开始'],
}

const meta = computed(() => {
  if (props.tone) return [props.tone, props.label || props.value || '-']
  const hit = MAP[props.value]
  if (hit) return [hit[0], props.label || hit[1]]
  return ['muted', props.label || props.value || '-']
})
</script>

<template>
  <span class="pill" :class="meta[0]">
    <span v-if="dot" class="dot"></span>{{ meta[1] }}
  </span>
</template>
