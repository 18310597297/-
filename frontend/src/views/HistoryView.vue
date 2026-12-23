<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatCard from '../components/StatCard.vue'
import StatusPill from '../components/StatusPill.vue'
import EmptyState from '../components/EmptyState.vue'
import { jget, jdel, fmtDate, fmtTime, fmtInt, pct } from '../api'

const router = useRouter()
const tasks = ref([])
const err = ref('')
const msg = ref('')
const loading = ref(false)
const keyword = ref('')
const status = ref('all')
const selectedIds = ref([])

const STATUS_TABS = [
  { key: 'all', label: '全部' },
  { key: 'done', label: '已结束' },
  { key: 'running', label: '进行中' },
  { key: 'failed', label: '失败' },
  { key: 'pending', label: '待处理' },
]

const counts = computed(() => ({
  total: tasks.value.length,
  done: tasks.value.filter((t) => t.status === 'done').length,
  running: tasks.value.filter((t) => t.status === 'running').length,
  failed: tasks.value.filter((t) => t.status === 'failed').length,
  pending: tasks.value.filter((t) => t.status === 'pending').length,
}))

const filtered = computed(() => {
  const q = keyword.value.trim().toLowerCase()
  return tasks.value.filter((t) => {
    if (status.value !== 'all' && t.status !== status.value) return false
    if (!q) return true
    return `${t.id || ''} ${t.date || ''} ${t.message || ''}`.toLowerCase().includes(q)
  })
})

const totalProducts = computed(() => tasks.value.reduce((s, t) => s + (Number(t.total) || 0), 0))
const totalDone = computed(() => tasks.value.reduce((s, t) => s + (Number(t.done) || 0), 0))
const allFilteredSelected = computed(() => filtered.value.length > 0 && filtered.value.every((t) => selectedIds.value.includes(t.id)))

function toggleAllFiltered() {
  if (allFilteredSelected.value) {
    selectedIds.value = selectedIds.value.filter((id) => !filtered.value.some((t) => t.id === id))
  } else {
    const set = new Set(selectedIds.value)
    for (const t of filtered.value) set.add(t.id)
    selectedIds.value = [...set]
  }
}

function toggleTask(id) {
  const i = selectedIds.value.indexOf(id)
  if (i >= 0) selectedIds.value.splice(i, 1)
  else selectedIds.value.push(id)
}

async function deleteSelected() {
  const ids = [...selectedIds.value]
  if (!ids.length) return
  if (!confirm(`删除选中的 ${ids.length} 个任务？（含任务数据，仅移除 files/ 下视频文件）`)) return
  err.value = ''
  let ok = 0
  for (const id of ids) {
    try { await jdel(`/api/tasks/${id}`); ok += 1 } catch (e) { err.value = e.message }
  }
  selectedIds.value = []
  msg.value = `已删除 ${ok}/${ids.length} 个任务`
  await load()
}

async function load() {
  loading.value = true
  err.value = ''
  try {
    const t = await jget('/api/tasks')
    tasks.value = Array.isArray(t) ? t : (t.tasks || [])
    selectedIds.value = selectedIds.value.filter((id) => tasks.value.some((x) => x.id === id))
  } catch (e) {
    err.value = e.message
  } finally {
    loading.value = false
  }
}

async function remove(id) {
  if (!confirm(`删除任务 ${id}？（含任务数据，仅移除 files/ 下视频文件）`)) return
  try {
    await jdel(`/api/tasks/${id}`)
    msg.value = `已删除任务 ${id}`
    await load()
  } catch (e) {
    err.value = e.message
  }
}

function open(id) {
  router.push({ path: '/result', query: { task: id } })
}

function openVideos(id) {
  router.push({ path: '/videos', query: { task: id } })
}

onMounted(load)
</script>

<template>
  <div class="page">
    <PageHeader
      title="历史任务"
      subtitle="回溯每一次采集执行的状态、阶段与进度，快速进入结果或视频库。"
      icon="history"
    >
      <template #actions>
        <button class="btn" :disabled="loading" @click="load">
          <Icon name="refresh" :size="15" />{{ loading ? '刷新中…' : '刷新' }}
        </button>
        <router-link to="/task" class="btn primary"><Icon name="plus" :size="15" />新建任务</router-link>
      </template>
    </PageHeader>

    <div v-if="err" class="alert error">{{ err }}</div>
    <div v-if="msg" class="alert ok">{{ msg }}</div>

    <div class="stat-grid">
      <StatCard label="任务数" :value="fmtInt(counts.total)" hint="最近 50 条任务" icon="history" tone="cyan" />
      <StatCard label="已结束" :value="fmtInt(counts.done)" :hint="`${counts.total ? Math.round((counts.done / counts.total) * 100) : 0}% 占比`" icon="circleCheck" tone="green" />
      <StatCard label="进行中" :value="fmtInt(counts.running)" hint="后台正在执行的任务" icon="activity" tone="amber" />
      <StatCard label="失败 / 待处理" :value="`${counts.failed} / ${counts.pending}`" :hint="`${fmtInt(totalDone)}/${fmtInt(totalProducts)} 商品已处理`" icon="alert" tone="red" />
    </div>

    <section class="card">
      <div class="card-head">
        <div class="tabs" style="border-bottom: none; gap: 2px">
          <div v-for="t in STATUS_TABS" :key="t.key" class="tab" :class="{ active: status === t.key }" style="padding: 7px 12px" @click="status = t.key">
            {{ t.label }}
            <span class="badge">{{ t.key === 'all' ? counts.total : counts[t.key] }}</span>
          </div>
        </div>
        <div class="row tight">
          <button class="btn danger sm" :disabled="!selectedIds.length" @click="deleteSelected">
            <Icon name="trash" :size="14" />批量删除{{ selectedIds.length ? `（${selectedIds.length}）` : '' }}
          </button>
          <div class="field" style="width: 240px">
            <input v-model="keyword" class="input" placeholder="搜索任务 ID / 日期 / 消息" />
          </div>
        </div>
      </div>

      <div class="table-wrap tall">
        <table>
          <thead>
            <tr>
              <th style="width: 40px"><input type="checkbox" :checked="allFilteredSelected" @change="toggleAllFiltered" /></th>
              <th>任务</th><th>业务日期</th><th>阶段</th><th>状态</th><th class="num">进度</th><th style="width: 150px">完成度</th><th>消息</th><th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="t in filtered" :key="t.id" :class="{ selected: selectedIds.includes(t.id) }">
              <td><input type="checkbox" :checked="selectedIds.includes(t.id)" @change="toggleTask(t.id)" /></td>
              <td>
                <div class="mono" style="color: var(--text-soft)">{{ t.id }}</div>
                <div class="cell-sub">{{ t.created_at ? fmtTime(t.created_at) : '-' }}</div>
              </td>
              <td>{{ fmtDate(t.date) }}</td>
              <td><span class="badge">{{ t.stage || '-' }}</span></td>
              <td><StatusPill :value="t.status" /></td>
              <td class="num">{{ t.done }}/{{ t.total }}</td>
              <td>
                <div class="progress sm"><div :style="{ width: pct(t.done, t.total) + '%' }"></div></div>
                <div class="cell-sub">{{ pct(t.done, t.total) }}%</div>
              </td>
              <td class="muted small" style="max-width: 260px">{{ (t.message || '-').slice(0, 64) }}</td>
              <td>
                <div class="row tight" style="justify-content: flex-end">
                  <button class="btn ghost sm" @click="open(t.id)">结果</button>
                  <button class="btn ghost sm" @click="openVideos(t.id)">视频</button>
                  <button class="btn danger sm" @click="remove(t.id)"><Icon name="trash" :size="13" /></button>
                </div>
              </td>
            </tr>
            <tr v-if="!filtered.length">
              <td colspan="9"><EmptyState icon="history" title="没有匹配的任务" hint="调整筛选条件或创建新任务" /></td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>
