<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import EmptyState from '../components/EmptyState.vue'
import { jget, jpost, fmtInt, fmtTime, fmtRelative } from '../api'
import { accounts, applyQuotaPoolsToAccounts, refreshWorkspace, setSelectedAccount, status } from '../store'

const router = useRouter()

function ymd(d) {
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

const pools = ref([])
const scan = ref(null)
const roster = ref(null)
const msg = ref('')
const err = ref('')
const busy = ref(false)
const newName = ref('')
const loginState = ref({})
const classSaving = ref('')
// 运行设置（data/settings.json）：上传并发与下载并发均可调，保存后即时生效。
const settings = ref({ upload_concurrency: 2, download_concurrency: 3 })
// 第三步：选好业务日期与巨量主账号后直接开始取数
const runDate = ref(ymd(new Date(Date.now() - 86400000)))
const runAccount = ref('')
const runBusy = ref(false)
let timer = null
let quotaTimer = null
let quotaPolling = false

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
const quotaSum = computed(() => pools.value.reduce(
  (s, p) => s + (isPlaceholderQuota(p.preview_remaining) ? 0 : quotaValue(p.preview_remaining)), 0))
const quotaUnknown = computed(() => pools.value.filter((p) => isPlaceholderQuota(p.preview_remaining)).length)
const lowCount = computed(() => pools.value.filter(
  (p) => !isPlaceholderQuota(p.preview_remaining) && quotaValue(p.preview_remaining) < 50).length)
const scanning = computed(() => !!scan.value?.running)

// 扫描结果按 profile 建索引，用于展示每个主账号名下的全部子账号
const scanMap = computed(() => {
  const m = {}
  for (const r of (scan.value?.results || [])) if (r.profile) m[r.profile] = r
  return m
})
// 完全人工分配：后端未手动分类一律返回 unassigned（待分配），系统不自动归组
const kindOf = (a) => a.account_class || 'unassigned'
const qcAccounts = computed(() => accounts.value.filter((a) => kindOf(a) === 'qianchuan'))
const compassAccounts = computed(() => accounts.value.filter((a) => kindOf(a) === 'compass'))
const unassignedAccounts = computed(() => accounts.value.filter((a) => !['qianchuan', 'compass'].includes(kindOf(a))))
const CLASS_LABELS = { qianchuan: '巨量', compass: '罗盘', unassigned: '待分配' }

// 「巨量」类：主账号（profile）+ 名下全部子账号（广告户）
const mainAccounts = computed(() => qcAccounts.value.map((a) => {
  const profile = a.account || a.name || ''
  let subs = scanMap.value[profile]?.accounts || []
  if (!subs.length && (roster.value?.accounts || []).length
    && (roster.value?.account === profile || qcAccounts.value.length === 1)) {
    subs = roster.value.accounts
  }
  return { ...a, profile, subAccounts: subs }
}))
// 运行账号只取人工分类为「巨量」的主账号，不做任何自动回退
const runOptions = computed(() => mainAccounts.value.map((x) => ({
  profile: x.profile, user: x.qianchuan_user || '', logged: x.qianchuan_logged_in,
})))
const scanTimeText = computed(() => {
  const v = scan.value?.finished_at || scan.value?.last_report_at
  if (!v) return ''
  const n = Number(v)
  return Number.isFinite(n) && n > 0 ? fmtTime(n) : String(v)
})

function applyQuota(q) {
  pools.value = q?.pools || []
  applyQuotaPoolsToAccounts(pools.value)
}

// 下载期间动态刷新额度（每完成一次下载后端即时写台账，前端轮询同步显示）
async function refreshQuotaPools() {
  if (quotaPolling || document.hidden) return
  quotaPolling = true
  try {
    const q = await jget('/api/quota')
    applyQuota(q)
  } catch {
    /* 轮询偶发失败忽略 */
  } finally {
    quotaPolling = false
  }
}

function startQuotaPoll() {
  if (quotaTimer) clearInterval(quotaTimer)
  quotaTimer = setInterval(refreshQuotaPools, 3000)
}

async function load() {
  err.value = ''
  try {
    await refreshWorkspace()
    const [q, r] = await Promise.all([
      jget('/api/quota'),
      jget('/api/account-roster').catch(() => null),
    ])
    applyQuota(q)
    roster.value = r?.roster || null
  } catch (e) {
    err.value = e.message
  }
  await loadSettings()
  // 默认运行账号：优先已登录千川的主账号
  if (!runAccount.value || !runOptions.value.some((x) => x.profile === runAccount.value)) {
    const first = runOptions.value.find((x) => x.logged) || runOptions.value[0]
    runAccount.value = first ? first.profile : ''
  }
}

async function loadSettings() {
  try {
    const s = await jget('/api/settings')
    settings.value = {
      upload_concurrency: Number(s.upload_concurrency) || 2,
      download_concurrency: Number(s.download_concurrency) || 3,
    }
  } catch {
    /* 设置读取失败不阻塞页面（照旧用默认值） */
  }
}

async function saveSettings() {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    const r = await jpost('/api/settings', {
      upload_concurrency: Number(settings.value.upload_concurrency),
      download_concurrency: Number(settings.value.download_concurrency),
    })
    settings.value = {
      upload_concurrency: Number(r.upload_concurrency) || 2,
      download_concurrency: Number(r.download_concurrency) || 3,
    }
    msg.value = `已保存：上传并发 ${settings.value.upload_concurrency}，下载并发 ${settings.value.download_concurrency}`
    await refreshWorkspace()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

// 手动分类：qianchuan=巨量（取数/回传主账号），compass=罗盘（下载时自动轮换），unassigned=移回待分配
async function classify(name, cls) {
  if (!name || classSaving.value) return
  classSaving.value = name
  err.value = ''
  msg.value = ''
  try {
    // 空值提交表示清除手动分类，后端恢复为待分配
    await jpost('/api/account-classes', { account: name, account_class: cls === 'unassigned' ? '' : cls })
    msg.value = cls === 'unassigned'
      ? `${name} 已移回「待分配」`
      : `${name} 已分类为「${CLASS_LABELS[cls] || cls}」`
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    classSaving.value = ''
  }
}

async function launch(name) {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    await jpost(`/api/accounts/${encodeURIComponent(name)}/launch`, {})
    msg.value = `已启动 Chrome：${name}，请在弹出窗口登录罗盘 / 千川`
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function refreshQuota(name) {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    const r = await jpost('/api/quota/refresh', { account: name })
    if (r.compass_logged_in === false) {
      msg.value = `${name}：未登录罗盘`
    } else {
      msg.value = `${name}：视频地址剩余 ${quotaText(r.preview_remaining)}（${r.shop_name || r.quota_key}）`
    }
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function loginStatus(name) {
  busy.value = true
  err.value = ''
  try {
    const r = await jget(`/api/accounts/${encodeURIComponent(name)}/login-status`)
    loginState.value = { ...loginState.value, [name]: r }
    msg.value = `${name}：千川 ${r.qianchuan?.ok ? '已登录' : '未登录'}；罗盘 ${r.compass?.ok ? '已登录' : '未登录'}`
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function createAccount() {
  const name = newName.value.trim()
  if (!name) return
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    const r = await jpost('/api/accounts', { account: name })
    msg.value = r.existed ? `账号已存在：${name}` : `账号已创建：${name}`
    newName.value = ''
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function startScan() {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    await jpost('/api/profiles/scan', {})
    msg.value = '已开始获取全部用户资料（会依次切换 profile，请勿同时操作浏览器）'
    pollScan()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function stopScan() {
  try {
    await jpost('/api/profiles/scan/stop', {})
    msg.value = '已请求停止扫描'
  } catch (e) {
    err.value = e.message
  }
}

function pollScan() {
  if (timer) clearInterval(timer)
  timer = setInterval(async () => {
    try {
      scan.value = await jget('/api/profiles/scan')
      if (!scan.value?.running) {
        clearInterval(timer)
        timer = null
        await load()
      }
    } catch {
      /* ignore transient poll errors */
    }
  }, 2000)
}

function scanPct() {
  if (!scan.value || !scan.value.total) return 0
  return Math.min(100, Math.round(((scan.value.done || 0) / scan.value.total) * 100))
}

async function startRun() {
  if (runBusy.value) return
  const account = runAccount.value || runOptions.value[0]?.profile || ''
  if (!account) {
    err.value = '还没有巨量主账号：请先在②分类配置里把要跑的主账号手动设为「巨量」'
    return
  }
  runBusy.value = true
  err.value = ''
  msg.value = ''
  try {
    const r = await jpost('/api/tasks', { date: runDate.value, account })
    setSelectedAccount(account)
    msg.value = `已启动取数任务：${r.task_id}，正在进入任务中心…`
    router.push({ path: '/task' })
  } catch (e) {
    err.value = e.message
  } finally {
    runBusy.value = false
  }
}

onMounted(async () => {
  await load()
  startQuotaPoll()
  try {
    scan.value = await jget('/api/profiles/scan')
    // 只恢复正在进行的扫描进度；绝不自动发起扫描（避免仅打开页面就自行启动 Chrome）
    if (scan.value?.running) pollScan()
  } catch {
    /* 扫描状态可选 */
  }
})

onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
  if (quotaTimer) clearInterval(quotaTimer)
})
</script>

<template>
  <div class="page">
    <PageHeader
      title="账号与分类"
      subtitle="三步走：① 获取全部用户资料 → ② 人工分配为巨量 / 罗盘 → ③ 直接开始跑任务"
      icon="settings"
    >
      <template #actions>
        <button class="btn primary" :disabled="busy || scanning" @click="startScan">
          <Icon name="search" :size="15" />{{ scanning ? '获取中…' : '获取全部用户资料' }}
        </button>
        <button class="btn" :disabled="busy" @click="load"><Icon name="refresh" :size="15" />刷新</button>
      </template>
    </PageHeader>

    <div v-if="err" class="alert error">{{ err }}</div>
    <div v-if="msg" class="alert ok">{{ msg }}</div>

    <!-- ① 获取全部用户资料 -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="search" :size="16" />① 获取全部用户资料</div>
          <div class="card-sub">一次扫描当前 Chrome 的全部用户：千川主账号、名下子账号、罗盘店铺与额度</div>
        </div>
        <div class="card-actions">
          <button class="btn primary" :disabled="busy || scanning" @click="startScan">
            <Icon name="search" :size="14" />{{ scanning ? '获取中…' : (scan ? '重新获取全部资料' : '获取全部用户资料') }}
          </button>
          <button v-if="scanning" class="btn" @click="stopScan">停止</button>
        </div>
      </div>
      <div class="card-body stack" style="gap: 10px">
        <div v-if="scanning" class="stack" style="gap: 8px">
          <div class="row between">
            <span class="small">正在获取用户资料…</span>
            <span class="muted small">{{ scan.done || 0 }}/{{ scan.total || 0 }}</span>
          </div>
          <div class="progress"><div :style="{ width: scanPct() + '%' }"></div></div>
          <div v-if="scan.current" class="muted small">当前：{{ scan.current }}</div>
        </div>
        <div v-else-if="scan" class="row tight" style="flex-wrap: wrap">
          <span class="pill ok">已获取 {{ (scan.results || []).length }} 个用户</span>
          <span class="pill info">巨量主账号 {{ qcAccounts.length }}</span>
          <span class="pill info">罗盘账号 {{ compassAccounts.length }}</span>
          <span v-if="unassignedAccounts.length" class="pill warn">待分配 {{ unassignedAccounts.length }}</span>
          <span v-if="scanTimeText" class="small muted">上次获取：{{ scanTimeText }}</span>
        </div>
        <div v-else class="muted small">尚未获取用户资料，点击右上角「获取全部用户资料」开始。</div>
      </div>
    </section>

    <!-- ② 分类配置 -->
    <section class="card" style="margin-top: 16px">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="layers" :size="16" />② 人工分配账号</div>
          <div class="card-sub">系统不自动分类：所有账号初始都在「待分配」，请手动指定为「巨量」或「罗盘」后才生效</div>
        </div>
      </div>
      <div class="card-body stack" style="gap: 18px">
        <!-- 待分配（置顶，初始全部账号都在这里，必须人工点选） -->
        <div>
          <div class="row between" style="flex-wrap: wrap; gap: 8px">
            <div class="row tight">
              <span class="pill warn">待分配</span>
              <span class="muted small">{{ unassignedAccounts.length }} 个账号等待人工分配</span>
            </div>
            <span class="faint small">请为每个账号点击「设为巨量」或「设为罗盘」</span>
          </div>
          <div v-if="unassignedAccounts.length" class="account-grid" style="margin-top: 10px">
            <article v-for="a in unassignedAccounts" :key="'ot-' + (a.account || a.name)" class="account-card">
              <div class="row between" style="align-items: flex-start">
                <div class="row" style="gap: 10px">
                  <span class="avatar">{{ (a.shop_name || a.display_name || a.account || '?').slice(0, 2).toUpperCase() }}</span>
                  <div>
                    <div class="cell-strong">{{ a.account || a.name }}</div>
                    <div class="cell-sub">
                      {{ a.shop_name || (a.qianchuan_logged_in ? `千川：${a.qianchuan_user || '已登录'}` : (a.compass_logged_in ? '罗盘已登录' : '未登录')) }}
                    </div>
                  </div>
                </div>
                <span class="pill warn">待分配</span>
              </div>
              <div v-if="a.auto_kind && a.auto_kind !== 'unknown'" class="login-state">
                登录建议：{{ a.auto_kind_label }}（仅供参考，不会自动生效）
              </div>
              <div class="row tight" style="margin-top: 10px; flex-wrap: wrap">
                <button class="btn sm" :disabled="busy" @click="launch(a.account || a.name)"><Icon name="external" :size="13" />启动/登录</button>
                <button class="btn ghost sm" :disabled="classSaving === (a.account || a.name)" @click="classify(a.account || a.name, 'qianchuan')">设为巨量</button>
                <button class="btn ghost sm" :disabled="classSaving === (a.account || a.name)" @click="classify(a.account || a.name, 'compass')">设为罗盘</button>
              </div>
            </article>
          </div>
          <div v-else class="login-state" style="margin-top: 10px">没有待分配账号：已全部人工分配完成。</div>
        </div>

        <!-- 巨量类 -->
        <div>
          <div class="row between" style="flex-wrap: wrap; gap: 8px">
            <div class="row tight">
              <span class="pill info">巨量（取数 / 回传）</span>
              <span class="muted small">{{ mainAccounts.length }} 个主账号 · 子账号数据全部处理</span>
            </div>
            <span class="faint small">主账号可点击卡片按钮改到罗盘类</span>
          </div>
          <div v-if="mainAccounts.length" class="account-grid" style="margin-top: 10px">
            <article v-for="m in mainAccounts" :key="'qc-' + m.profile" class="account-card">
              <div class="row between" style="align-items: flex-start">
                <div class="row" style="gap: 10px">
                  <span class="avatar">{{ (m.profile || '?').slice(0, 2).toUpperCase() }}</span>
                  <div>
                    <div class="cell-strong">{{ m.profile }}</div>
                    <div class="cell-sub">千川用户：{{ m.qianchuan_user || '-' }}</div>
                  </div>
                </div>
                <span class="pill ok">巨量</span>
              </div>
              <div class="kv"><span>名下子账号</span><b>{{ m.subAccounts.length }} 个</b></div>
              <div v-if="m.subAccounts.length" class="table-wrap" style="margin-top: 6px">
                <table>
                  <thead>
                    <tr><th>店铺名（子账号）</th><th>子账号ID</th><th>主体</th></tr>
                  </thead>
                  <tbody>
                    <tr v-for="s in m.subAccounts" :key="s.advertiser_id || s.name">
                      <td><div class="cell-strong">{{ s.name || s.advertiser_name || '未命名' }}</div></td>
                      <td class="mono small">{{ s.advertiser_id || '-' }}</td>
                      <td class="small muted">{{ s.subject || '-' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div v-else class="login-state">暂无子账号明细，点击右上角「重新获取全部资料」刷新</div>
              <div v-if="loginState[m.profile]" class="login-state">
                千川 {{ loginState[m.profile].qianchuan?.ok ? '已登录' : '未登录' }} ·
                罗盘 {{ loginState[m.profile].compass?.ok ? '已登录' : '未登录' }}
              </div>
              <div class="row tight" style="margin-top: 10px; flex-wrap: wrap">
                <button class="btn sm" :disabled="busy" @click="launch(m.profile)"><Icon name="external" :size="13" />启动/登录</button>
                <button class="btn ghost sm" :disabled="busy" @click="loginStatus(m.profile)">检测</button>
                <button class="btn ghost sm" :disabled="classSaving === m.profile" @click="classify(m.profile, 'compass')">改为罗盘</button>
                <button class="btn ghost sm" :disabled="classSaving === m.profile" @click="classify(m.profile, 'unassigned')">移回待分配</button>
              </div>
            </article>
          </div>
          <EmptyState
            v-else
            icon="users"
            title="还没有巨量主账号"
            hint="在上方「待分配」里把要跑的账号点「设为巨量」，其名下子账号数据都会被处理"
          />
        </div>

        <!-- 罗盘类 -->
        <div>
          <div class="row between" style="flex-wrap: wrap; gap: 8px">
            <div class="row tight">
              <span class="pill info">罗盘（视频下载，自动轮换）</span>
              <span class="muted small">{{ compassAccounts.length }} 个账号 · 下载时自动切换，无需手动操作</span>
            </div>
          </div>
          <div v-if="compassAccounts.length" class="account-grid" style="margin-top: 10px">
            <article v-for="a in compassAccounts" :key="'cp-' + (a.account || a.name)" class="account-card">
              <div class="row between" style="align-items: flex-start">
                <div class="row" style="gap: 10px">
                  <span class="avatar">{{ (a.shop_name || a.account || '?').slice(0, 2).toUpperCase() }}</span>
                  <div>
                    <div class="cell-strong">{{ a.shop_name || '未识别店铺' }}</div>
                    <div class="cell-sub mono">{{ a.account || a.name }}</div>
                  </div>
                </div>
                <span class="pill" :class="a.compass_logged_in ? 'ok' : 'warn'">{{ a.compass_logged_in ? '已登录' : '未登录' }}</span>
              </div>
              <div class="kv"><span>视频地址余量</span><b>{{ !a.compass_logged_in ? '未登录' : quotaText(a.preview_remaining) }}</b></div>
              <div class="kv"><span>罗盘店铺ID</span><b class="mono">{{ a.shop_id || '-' }}</b></div>
              <div class="kv"><span>可参与轮换</span><b>{{ a.switchable ? '是' : (a.switch_block_reason || '否') }}</b></div>
              <div v-if="loginState[a.account || a.name]" class="login-state">
                千川 {{ loginState[a.account || a.name].qianchuan?.ok ? '已登录' : '未登录' }} ·
                罗盘 {{ loginState[a.account || a.name].compass?.ok ? '已登录' : '未登录' }}
              </div>
              <div class="row tight" style="margin-top: 10px; flex-wrap: wrap">
                <button class="btn sm" :disabled="busy" @click="launch(a.account || a.name)"><Icon name="external" :size="13" />启动/登录</button>
                <button class="btn ghost sm" :disabled="busy" @click="refreshQuota(a.account || a.name)">刷新额度</button>
                <button class="btn ghost sm" :disabled="classSaving === (a.account || a.name)" @click="classify(a.account || a.name, 'qianchuan')">改为巨量</button>
                <button class="btn ghost sm" :disabled="classSaving === (a.account || a.name)" @click="classify(a.account || a.name, 'unassigned')">移回待分配</button>
              </div>
            </article>
          </div>
          <EmptyState
            v-else
            icon="compass"
            title="还没有罗盘账号"
            hint="在上方「待分配」里把用于下载视频的账号点「设为罗盘」"
          />
        </div>

      </div>
    </section>

    <!-- ③ 直接开始跑 -->
    <section class="card" style="margin-top: 16px">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="spark" :size="16" />③ 开始跑任务</div>
          <div class="card-sub">选好业务日期与巨量主账号后直接开始取数；下载视频时自动轮换罗盘账号</div>
        </div>
      </div>
      <div class="card-body">
        <div class="form-row" style="align-items: flex-end">
          <div class="field" style="min-width: 150px">
            <label>业务日期</label>
            <input v-model="runDate" type="date" />
          </div>
          <div class="field" style="min-width: 260px">
            <label>巨量主账号（名下子账号全部处理）</label>
            <select v-model="runAccount" :disabled="!runOptions.length">
              <option v-if="!runOptions.length" value="">请先在上方②把主账号设为「巨量」</option>
              <option v-for="o in runOptions" :key="'run-' + o.profile" :value="o.profile">
                {{ o.profile }}{{ o.user ? ' · ' + o.user : '' }}{{ o.logged ? '' : '（未登录）' }}
              </option>
            </select>
          </div>
          <div class="field" style="flex: 0 0 auto">
            <label>&nbsp;</label>
            <button class="btn primary" :disabled="runBusy || scanning || !runAccount || !runOptions.length" @click="startRun">
              <Icon name="spark" :size="15" />{{ runBusy ? '启动中…' : '开始跑（取数）' }}
            </button>
          </div>
        </div>
        <div class="small muted" style="margin-top: 8px">
          取数完成后会自动进入任务中心继续下载视频与回传千川；罗盘账号会在下载时自动切换。
        </div>
      </div>
    </section>

    <div class="split-2" style="margin-top: 16px">
      <section class="card">
        <div class="card-head"><div class="card-title"><Icon name="plus" :size="16" />新建账号</div></div>
        <div class="card-body stack" style="gap: 9px">
          <div class="field">
            <label>账号名（Chrome profile）</label>
            <input v-model="newName" class="input" placeholder="例如 shopA" @keyup.enter="createAccount" />
            <span class="field-hint">≤ 40 字符，不能包含 \ / : * ? " &lt; &gt; |</span>
          </div>
          <button class="btn" :disabled="busy || !newName.trim()" @click="createAccount"><Icon name="plus" :size="14" />创建并登记 profile</button>
        </div>
      </section>

      <div class="stack">
        <section class="card">
          <div class="card-head"><div class="card-title"><Icon name="upload" :size="16" />并发设置</div></div>
          <div class="card-body stack" style="gap: 9px">
            <div class="field">
              <label>千川素材回传并发（1-6）</label>
              <select v-model.number="settings.upload_concurrency" :disabled="busy">
                <option v-for="n in 6" :key="n" :value="n">{{ n }}{{ n === 1 ? '（串行，最稳）' : '' }}</option>
              </select>
              <span class="field-hint">按子账号并行：同一子账号内串行；并发越高越吃浏览器资源</span>
            </div>
            <div class="field">
              <label>多标签并行下载并发（1-8）</label>
              <select v-model.number="settings.download_concurrency" :disabled="busy">
                <option v-for="n in 8" :key="n" :value="n">{{ n }}{{ n === 1 ? '（单店串行）' : '' }}</option>
              </select>
              <span class="field-hint">仅作用于「多标签并行下载」：并发上限 = min(可用罗盘通道数, 该值)</span>
            </div>
            <button class="btn" :disabled="busy" @click="saveSettings"><Icon name="check" :size="14" />保存并发设置</button>
          </div>
        </section>

        <section class="card">
          <div class="card-head"><div class="card-title"><Icon name="server" :size="16" />运行环境</div></div>
          <div class="card-body">
            <div class="kv"><span>驱动</span><b>{{ status?.driver || '-' }}</b></div>
            <div class="kv"><span>Chrome 端口</span><b>{{ status?.chrome_port || '-' }}</b></div>
            <div class="kv"><span>上传单批上限</span><b>{{ status?.upload_max ?? '-' }}</b></div>
            <div class="kv"><span>下载并发</span><b>{{ status?.concurrency ?? '-' }}</b></div>
            <div class="kv"><span>上传并发</span><b>{{ status?.upload_concurrency ?? settings.upload_concurrency }}</b></div>
            <div class="kv"><span>EBP 主体</span><b class="mono">{{ status?.ebpid || '-' }}</b></div>
          </div>
        </section>
      </div>
    </div>

    <section class="card" style="margin-top: 16px">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="wallet" :size="16" />额度池</div>
          <div class="card-sub">按 Chrome 用户(profile)独立记录，按罗盘登录态实测（同名/同店铺不合并，仅下载用）</div>
        </div>
        <span class="pill">合计 {{ fmtInt(quotaSum) }}</span>
      </div>
      <div class="table-wrap medium">
        <table>
          <thead>
            <tr><th>店铺</th><th>额度键</th><th>Profiles</th><th class="num">视频地址</th><th>来源</th><th>最后观测</th></tr>
          </thead>
          <tbody>
            <tr v-for="p in pools" :key="p.quota_key">
              <td><div class="cell-strong">{{ p.shop_name || '-' }}</div></td>
              <td class="mono">{{ p.quota_key }}</td>
              <td class="mono">{{ (p.profiles || []).join(', ') || '-' }}</td>
              <td class="num">
                <span class="pill" :class="isPlaceholderQuota(p.preview_remaining) ? 'muted' : (quotaValue(p.preview_remaining) < 50 ? 'danger' : 'ok')">{{ quotaText(p.preview_remaining) }}</span>
              </td>
              <td>{{ p.source || '-' }}</td>
              <td class="muted small">{{ p.last_observed_at ? fmtRelative(p.last_observed_at) : '-' }}</td>
            </tr>
            <tr v-if="!pools.length"><td colspan="6"><EmptyState icon="wallet" title="暂无额度池" hint="登录账号并刷新额度后会出现" /></td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>
