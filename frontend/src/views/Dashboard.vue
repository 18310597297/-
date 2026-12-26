<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import * as echarts from 'echarts'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatCard from '../components/StatCard.vue'
import StatusPill from '../components/StatusPill.vue'
import EmptyState from '../components/EmptyState.vue'
import { jget, fmtDate, fmtInt, pct } from '../api'
import { accounts, applyQuotaPoolsToAccounts, refreshWorkspace, status, selectedAccount, workspaceError } from '../store'

const router = useRouter()
const pools = ref([])
const tasks = ref([])
const err = ref('')
const loading = ref(false)
const chartEl = ref(null)
let chart = null
let quotaTimer = null
let quotaPolling = false

const STAGES = [
  { key: 'fetch', title: '千川取数', desc: '出单商品 / 消耗 / 成交', icon: 'database', tone: 'tone-cyan' },
  { key: 'compass', title: '罗盘商品卡', desc: '卡成交单 / 成交额', icon: 'compass', tone: 'tone-violet' },
  { key: 'download', title: '视频下载', desc: '短视频榜关联素材', icon: 'download', tone: 'tone-green' },
  { key: 'upload', title: '千川回传', desc: '按广告户回传素材', icon: 'upload', tone: 'tone-amber' },
]

function isPlaceholderQuota(v) {
  if (v === null || v === undefined || v === '') return false
  const n = Number(v)
  return Number.isFinite(n) && n >= 9999
}
function quotaValue(v) {
  if (v === null || v === undefined || v === '') return 0
  const n = Number(v)
  return Number.isFinite(n) ? n : 0
}
function quotaText(v) {
  if (isPlaceholderQuota(v)) return '占位数据'
  return String(quotaValue(v))
}
const videoRemaining = computed(() =>
  pools.value.reduce((sum, p) => sum + (isPlaceholderQuota(p.preview_remaining) ? 0 : quotaValue(p.preview_remaining)), 0))
const quotaUnknown = computed(() => pools.value.filter((p) => isPlaceholderQuota(p.preview_remaining)).length)
const doneTasks = computed(() => tasks.value.filter((t) => t.status === 'done').length)
const runningTasks = computed(() => tasks.value.filter((t) => t.status === 'running').length)
const latestTask = computed(() => tasks.value[0] || null)
const recentTasks = computed(() => tasks.value.slice(0, 6))
const healthAccounts = computed(() => accounts.value.slice(0, 4))
const loggedIn = computed(() => accounts.value.filter((a) => a.compass_logged_in).length)

const stageCounts = computed(() => {
  const c = { fetch: 0, compass: 0, download: 0, upload: 0 }
  for (const t of tasks.value) {
    if (t.status === 'done') continue
    if (t.stage === 'upload' || t.stage === 'upload_done') c.upload += 1
    else if (t.stage === 'download') c.download += 1
    else if (t.stage === 'compass') c.compass += 1
    else c.fetch += 1
  }
  return c
})

const lowQuota = computed(() =>
  [...pools.value]
    .filter((p) => !isPlaceholderQuota(p.preview_remaining))
    .filter((p) => quotaValue(p.preview_remaining) < 50)
    .sort((a, b) => quotaValue(a.preview_remaining) - quotaValue(b.preview_remaining))
    .slice(0, 4))

const latestProgress = computed(() => latestTask.value ? pct(latestTask.value.done, latestTask.value.total) : 0)
const chartHeight = computed(() => Math.max(140, Math.min(260, pools.value.length * 46 + 60)))

const todayLabel = computed(() => {
  const d = new Date()
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
})

async function load() {
  loading.value = true
  err.value = ''
  try {
    await refreshWorkspace()
    const [q, t] = await Promise.all([jget('/api/quota'), jget('/api/tasks')])
    pools.value = q.pools || []
    applyQuotaPoolsToAccounts(pools.value)
    tasks.value = Array.isArray(t) ? t : (t.tasks || [])
    await nextTick()
    renderChart()
  } catch (e) {
    err.value = e.message
  } finally {
    loading.value = false
  }
}

// 下载期间动态刷新额度（每完成一次下载后端即时写台账，前端轮询同步显示）
async function refreshQuotaPools() {
  if (quotaPolling || document.hidden || !chartEl.value) return
  quotaPolling = true
  try {
    const q = await jget('/api/quota')
    pools.value = q.pools || []
    applyQuotaPoolsToAccounts(pools.value)
    await nextTick()
    renderChart()
  } catch {
    /* 轮询偶发失败忽略 */
  } finally {
    quotaPolling = false
  }
}

function renderChart() {
  if (!chartEl.value) return
  if (!chart) chart = echarts.init(chartEl.value)
  const list = [...pools.value]
    .sort((a, b) => (isPlaceholderQuota(b.preview_remaining) ? -1 : quotaValue(b.preview_remaining))
      - (isPlaceholderQuota(a.preview_remaining) ? -1 : quotaValue(a.preview_remaining))).slice(0, 8)
  const names = list.map((p) => p.shop_name || p.quota_key || '未知店铺')
  const values = list.map((p) => (isPlaceholderQuota(p.preview_remaining) ? 0 : quotaValue(p.preview_remaining)))
  chart.setOption({
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: '#111722',
      borderColor: '#232f3f',
      textStyle: { color: '#e8eef7', fontSize: 12 },
      axisPointer: { type: 'shadow', shadowStyle: { color: 'rgba(91,140,255,0.06)' } },
    },
    grid: { left: 6, right: 22, top: 12, bottom: 6, containLabel: true },
    xAxis: {
      type: 'value',
      axisLabel: { color: '#8798ad', fontSize: 11 },
      splitLine: { lineStyle: { color: '#1b2534' } },
    },
    yAxis: {
      type: 'category',
      inverse: true,
      data: names,
      axisLabel: { color: '#a7b6c9', fontSize: 11.5 },
      axisLine: { lineStyle: { color: '#232f3f' } },
      axisTick: { show: false },
    },
    series: [{
      name: '视频地址余量',
      type: 'bar',
      data: values,
      barMaxWidth: 18,
      itemStyle: {
        borderRadius: [0, 8, 8, 0],
        color: new echarts.graphic.LinearGradient(0, 0, 1, 0, [
          { offset: 0, color: '#3f6ee6' },
          { offset: 1, color: '#2dd4a7' },
        ]),
      },
      label: { show: true, position: 'right', color: '#c3cedd', fontSize: 11 },
    }],
  })
  chart.resize()
}

function onResize() { if (chart) chart.resize() }

function openTask(t) {
  router.push({ path: '/result', query: { task: t.id } })
}

function goSettings() {
  router.push('/settings')
}

onMounted(() => {
  load()
  quotaTimer = setInterval(refreshQuotaPools, 3000)
  window.addEventListener('resize', onResize)
})
onBeforeUnmount(() => {
  if (quotaTimer) clearInterval(quotaTimer)
  window.removeEventListener('resize', onResize)
  if (chart) { chart.dispose(); chart = null }
})
</script>

<template>
  <div class="page">
    <PageHeader
      title="运营总览"
      subtitle="账号、额度与任务流水线一屏掌握；所有数据来自本机采集服务。"
      icon="grid"
    >
      <template #actions>
        <span class="pill"><Icon name="calendar" :size="13" />{{ todayLabel }}</span>
        <button class="btn" :disabled="loading" @click="load">
          <Icon name="refresh" :size="15" />{{ loading ? '刷新中…' : '刷新' }}
        </button>
        <router-link to="/task" class="btn primary"><Icon name="plus" :size="15" />新建任务</router-link>
      </template>
    </PageHeader>

    <div v-if="err || workspaceError" class="alert error">接口异常：{{ err || workspaceError }}</div>

    <div class="stat-grid cols-3">
      <StatCard
        label="Chrome 账号"
        :value="status?.profile_count ?? accounts.length"
        :hint="`当前账号 ${selectedAccount || status?.default_account || '-'}`"
        icon="users"
        tone="cyan"
      />
      <StatCard
        label="视频地址余量"
        :value="fmtInt(videoRemaining)"
        :hint="`${pools.length} 个用户额度 · ${loggedIn} 个账号已登录${quotaUnknown ? ` · ${quotaUnknown} 个未观测` : ''}`"
        icon="wallet"
        tone="green"
      />
      <StatCard
        label="任务数"
        :value="tasks.length"
        :hint="`${doneTasks} 已结束 · ${runningTasks} 进行中`"
        icon="workflow"
        tone="violet"
      />
    </div>

    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="workflow" :size="16" />任务流水线</div>
          <div class="card-sub">当前未完成任务在各阶段的分布，点击进入任务中心</div>
        </div>
        <router-link to="/task" class="btn ghost sm">打开任务中心<Icon name="chevronRight" :size="14" /></router-link>
      </div>
      <div class="card-body">
        <div class="pipeline">
          <div v-for="(s, i) in STAGES" :key="s.key" class="pipe-node">
            <div class="pipe-icon" :class="s.tone"><Icon :name="s.icon" :size="18" /></div>
            <div class="pipe-body">
              <div class="pipe-title">{{ s.title }}</div>
              <div class="pipe-count">{{ stageCounts[s.key] }} <span class="faint small">个任务处于此阶段</span></div>
              <div class="pipe-desc">{{ s.desc }}</div>
            </div>
            <Icon v-if="i < STAGES.length - 1" name="chevronRight" :size="16" class="pipe-arrow" />
          </div>
        </div>

        <div v-if="latestTask" class="latest-task">
          <div class="row between">
            <div class="row tight">
              <span class="badge">最新</span>
              <span class="mono">{{ latestTask.id }}</span>
              <span class="muted small">{{ fmtDate(latestTask.date) }}</span>
              <StatusPill :value="latestTask.status" />
            </div>
            <span class="muted small">{{ latestTask.done }}/{{ latestTask.total }} 商品 · {{ latestProgress }}%</span>
          </div>
          <div class="progress" style="margin-top: 8px"><div :style="{ width: latestProgress + '%' }"></div></div>
          <div class="muted small" style="margin-top: 6px">{{ latestTask.message || '等待下一步操作' }}</div>
        </div>
      </div>
    </section>

    <div class="split-2">
      <section class="card">
        <div class="card-head">
          <div>
            <div class="card-title"><Icon name="chart" :size="16" />罗盘额度分布</div>
            <div class="card-sub">按用户独立记录的罗盘视频地址余量</div>
          </div>
          <button class="btn ghost sm" @click="load"><Icon name="refresh" :size="14" />刷新</button>
        </div>
        <div class="card-body">
          <div v-if="pools.length" ref="chartEl" class="chart-box" :style="{ height: chartHeight + 'px' }"></div>
          <EmptyState
            v-else
            icon="wallet"
            title="暂无额度数据"
            hint="在任务中心执行一次下载，或在账号页登录并刷新额度"
          />
          <div class="chart-foot">
            <span class="muted small">低于 50：</span>
            <template v-if="lowQuota.length">
              <span v-for="p in lowQuota" :key="p.quota_key" class="pill danger">
                {{ p.shop_name || p.quota_key }} · {{ quotaText(p.preview_remaining) }}
              </span>
            </template>
            <span v-else class="pill ok">额度充足</span>
          </div>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <div>
            <div class="card-title"><Icon name="users" :size="16" />账号健康</div>
            <div class="card-sub">{{ loggedIn }}/{{ accounts.length }} 个账号已登录罗盘</div>
          </div>
          <button class="btn ghost sm" @click="goSettings">管理</button>
        </div>
        <div class="card-body">
          <div v-if="healthAccounts.length" class="list">
            <div v-for="a in healthAccounts" :key="a.account || a.name" class="list-row">
              <span class="avatar">{{ (a.account || a.name || '?').slice(0, 2).toUpperCase() }}</span>
              <div class="grow">
                <div class="list-title">{{ a.account || a.name }}</div>
                <div class="list-sub">{{ a.shop_name || '未识别店铺' }}</div>
              </div>
              <div class="row tight">
                <span class="pill" :class="a.compass_logged_in ? 'ok' : 'warn'">{{ a.compass_logged_in ? '已登录' : '未登录' }}</span>
                <span class="muted small nowrap">{{ a.compass_logged_in ? quotaText(a.preview_remaining) : '未登录' }}</span>
              </div>
            </div>
          </div>
          <EmptyState v-else icon="users" title="暂无账号" hint="在账号页扫描或新建 Chrome profile" />
        </div>
      </section>
    </div>

    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="history" :size="16" />最近任务</div>
          <div class="card-sub">最近 {{ recentTasks.length }} 条任务，点击查看结果</div>
        </div>
        <router-link to="/history" class="btn ghost sm">全部任务</router-link>
      </div>
      <div class="table-wrap medium">
        <table>
          <thead>
            <tr><th>任务</th><th>业务日期</th><th>阶段</th><th>状态</th><th class="num">进度</th></tr>
          </thead>
          <tbody>
            <tr v-for="t in recentTasks" :key="t.id" style="cursor: pointer" @click="openTask(t)">
              <td><span class="mono">{{ t.id }}</span></td>
              <td>{{ fmtDate(t.date) }}</td>
              <td><span class="badge">{{ t.stage || '-' }}</span></td>
              <td><StatusPill :value="t.status" /></td>
              <td class="num">{{ t.done }}/{{ t.total }}</td>
            </tr>
            <tr v-if="!recentTasks.length">
              <td colspan="5"><EmptyState icon="workflow" title="暂无任务" hint="从任务中心创建第一条采集任务" /></td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>
