<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import EmptyState from '../components/EmptyState.vue'
import { jget, jpost, fmtInt, fmtTime, fmtRelative } from '../api'
import { accounts, applyQuotaPoolsToAccounts, refreshWorkspace } from '../store'

const scan = ref(null)
const pools = ref([])
const msg = ref('')
const err = ref('')
const busy = ref(false)
const classSaving = ref('')
const loginState = ref({})
// 9223 桌面快捷方式状态（通用 9223 端口默认没有常驻 Chrome）
const shortcutExists = ref(false)
const shortcutPath = ref('')
let timer = null
let quotaTimer = null
let quotaPolling = false

const accName = (a) => a?.account || a?.name || ''
// 展示名：优先 Chrome 里改过的用户名（display_name），目录名仅作内部唯一键
const accLabel = (a) => a?.display_name || a?.account || a?.name || ''
// 千川主体账号（组织）：同名千川用户可能对应不同主体，需要一并显示
const qcOrgText = (a) => {
  const orgs = (a?.qianchuan_orgs || []).filter((o) => o && (o.org_name || o.ebpid))
  const names = orgs.map((o) => String(o.org_name || o.ebpid))
  if (!names.length) return a?.qianchuan_org_name || ''
  if (names.length <= 2) return names.join('、')
  return `${names.slice(0, 2).join('、')} 等 ${names.length} 个主体`
}
const kindOf = (a) => a.account_class || 'unassigned'
const unassignedAccounts = computed(() => accounts.value.filter((a) => kindOf(a) === 'unassigned'))
const mainAccounts = computed(() => accounts.value.filter((a) => kindOf(a) === 'qianchuan'))
const compassAccounts = computed(() => accounts.value.filter((a) => kindOf(a) === 'compass'))
const scanning = computed(() => !!scan.value?.running)
const scanPct = computed(() => {
  if (!scan.value || !scan.value.total) return 0
  return Math.min(100, Math.round(((scan.value.done || 0) / scan.value.total) * 100))
})
const scanTimeText = computed(() => {
  const v = scan.value?.finished_at || scan.value?.last_report_at
  if (!v) return ''
  const n = Number(v)
  return Number.isFinite(n) && n > 0 ? fmtTime(n) : String(v)
})
const scanMap = computed(() => {
  const m = {}
  for (const r of (scan.value?.results || [])) if (r.profile) m[r.profile] = r
  return m
})
// 额度展示规则：占位值（>=9999）不按数字展示；未登录显示未登录；实际值原样展示；空值按 0。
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
  if (isPlaceholderQuota(v)) return '占位值'
  return String(quotaValue(v))
}
const quotaSum = computed(() => pools.value.reduce(
  (s, p) => s + (isPlaceholderQuota(p.preview_remaining) ? 0 : quotaValue(p.preview_remaining)), 0))
const quotaCounts = computed(() => {
  let available = 0; let exhausted = 0; let unknown = 0
  for (const a of compassAccounts.value) {
    if (!a.compass_logged_in) continue
    if (isPlaceholderQuota(a.preview_remaining)) { unknown++; continue }
    if (a.quota_source === 'unavailable' && (a.preview_remaining === null || a.preview_remaining === undefined)) { unknown++; continue }
    const n = quotaValue(a.preview_remaining)
    if (n <= 0) exhausted++
    else available++
  }
  return { available, exhausted, unknown }
})
function quotaLevel(a) {
  if (!a?.compass_logged_in) return 'logged_out'
  if (isPlaceholderQuota(a.preview_remaining)) return 'placeholder'
  if (a.quota_source === 'unavailable' && (a.preview_remaining === null || a.preview_remaining === undefined)) return 'unavailable'
  const n = quotaValue(a.preview_remaining)
  if (n <= 0) return 'exhausted'
  if (n < 50) return 'low'
  return 'ok'
}
function poolLevel(p) {
  if (isPlaceholderQuota(p?.preview_remaining)) return 'muted'
  if (p?.source === 'unavailable' && (p?.preview_remaining === null || p?.preview_remaining === undefined)) return 'muted'
  if (quotaValue(p?.preview_remaining) <= 0) return 'danger'
  if (quotaValue(p?.preview_remaining) < 50) return 'warn'
  return 'ok'
}
function quotaSourceLabel(src) {
  if (src === 'api') return '接口实测'
  if (src === 'page') return '页面读取'
  if (src === 'unavailable') return '接口未返回实际值'
  if (src === 'ledger') return '历史台账'
  return '暂无实测'
}

// 智能识别建议：仅作为提示，仍需用户点击（或一键采纳）后才生效
function suggestOf(a) {
  const cls = a.suggested_class || (a.qianchuan_logged_in ? 'qianchuan' : (a.compass_logged_in ? 'compass' : ''))
  const label = a.suggested_label || (cls === 'qianchuan' ? '巨量' : (cls === 'compass' ? '罗盘' : ''))
  let reason = a.suggested_reason || ''
  if (!reason) {
    const orgTxt = qcOrgText(a)
    if (cls === 'qianchuan') reason = `检测到千川用户 ${a.qianchuan_user || '-'}${orgTxt ? `（主体 ${orgTxt}）` : ''}，建议设为巨量`
    else if (cls === 'compass') reason = `检测到罗盘店铺 ${shopLabel(a)}，建议设为罗盘`
    else reason = '未检测到千川或罗盘登录，请先启动登录并完成授权'
  }
  return { cls, label, reason }
}
function shopLabel(a) {
  if (!a) return ''
  return a.shop_label || a.shop_name || (a.shop_id ? `店铺ID ${a.shop_id}` : '')
}
function mismatchOf(a) {
  const cls = kindOf(a)
  if (cls === 'qianchuan' && !a.qianchuan_logged_in) return '当前设为巨量，但未检测到千川登录'
  if (cls === 'compass' && !a.compass_logged_in) return '当前设为罗盘，但未检测到罗盘登录'
  return ''
}
const assignableAccounts = computed(() => accounts.value.filter((a) => suggestOf(a).cls && suggestOf(a).cls !== kindOf(a)))
const actualCounts = computed(() => {
  let qc = 0; let cp = 0
  for (const a of accounts.value) {
    if (a.qianchuan_logged_in) qc++
    if (a.compass_logged_in) cp++
  }
  return { qc, cp }
})

// 一键按登录态识别结果分配（只覆盖有识别结果的账号，仍由用户主动确认）
async function smartAssign() {
  if (busy.value || classSaving.value || !assignableAccounts.value.length) return
  const patch = {}
  const lines = []
  for (const a of assignableAccounts.value) {
    const s = suggestOf(a)
    patch[accName(a)] = s.cls
    lines.push(`${accName(a)} → ${s.label}`)
  }
  if (!confirm(`按登录态智能分配以下 ${lines.length} 个账号？\n\n${lines.join('\n')}`)) return
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    await jpost('/api/account-classes', { classes: patch })
    msg.value = `已按登录态分配 ${lines.length} 个账号`
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

// 取某个主账号在扫描结果里的名下子账号
function subAccounts(a) {
  const name = accName(a)
  return scanMap.value[name]?.accounts || []
}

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
    const [q, a] = await Promise.all([
      jget('/api/quota').catch(() => ({ pools: [] })),
      jget('/api/accounts').catch(() => null),
    ])
    applyQuota(q)
    shortcutExists.value = !!a?.shortcut_exists
    shortcutPath.value = a?.shortcut || ''
  } catch (e) {
    err.value = e.message
  }
}

async function startScan() {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    await jpost('/api/profiles/scan', {})
    msg.value = '已开始获取全部用户资料（会依次切换 profile；若由本次扫描启动 Chrome，完成后自动关闭）'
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
        // Chrome 关闭由后端按“是否本次扫描启动”判断（用户原有窗口/其它罗盘窗口不会关闭），
        // 前端不再无条件调用 /api/chrome/close，避免误关其它罗盘 Chrome。
        if (!scan.value?.stopped) {
          msg.value = '资料获取完成'
        }
        await load()
      }
    } catch {
      /* 轮询偶发失败忽略 */
    }
  }, 2000)
}

// 人工分配：qianchuan=巨量，compass=罗盘，unassigned=移回待分配
async function classify(name, cls) {
  if (!name || classSaving.value) return
  classSaving.value = name
  err.value = ''
  msg.value = ''
  try {
    await jpost('/api/account-classes', { account: name, account_class: cls === 'unassigned' ? '' : cls })
    const a = accounts.value.find((x) => accName(x) === name)
    const label = accLabel(a || { account: name })
    msg.value = cls === 'unassigned'
      ? `${label} 已移回「待分配」`
      : `${label} 已设为「${cls === 'qianchuan' ? '巨量' : '罗盘'}」`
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
    const a = accounts.value.find((x) => accName(x) === name)
    msg.value = `已启动 Chrome：${accLabel(a || { account: name })}，请在弹出的窗口登录千川 / 罗盘`
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function loginStatus(name) {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    // 真实访问检测（会切到该 profile），检测后刷新账号识别结果
    const r = await jget(`/api/login-check?account=${encodeURIComponent(name)}`)
    loginState.value = { ...loginState.value, [name]: r }
    const shop = r.identity?.shop_name || r.identity?.shop_id || ''
    const a = accounts.value.find((x) => accName(x) === name)
    const label = accLabel(a || { account: name })
    const orgs = (r.qianchuan?.orgs || []).map((o) => o.org_name || o.ebpid).filter(Boolean)
    const qcTxt = r.qianchuan?.ok
      ? `已登录（${r.qianchuan.user || '-'}${orgs.length ? ` · 主体 ${orgs.join('、')}` : ' · 未识别主体'}）`
      : '未登录'
    msg.value = `${label}：千川 ${qcTxt}；罗盘 ${r.compass?.ok ? `已登录${shop ? `（${shop}）` : ''}` : '未登录'}`
    await load()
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
    } else if (r.preview_remaining === null || r.preview_remaining === undefined) {
      msg.value = `${name}：接口未返回实际额度（${r.message || r.source || '探测失败'}）`
    } else {
      msg.value = `${name}：视频地址剩余 ${quotaText(r.preview_remaining)}（${r.shop_name || r.quota_key} · ${r.message || '接口实测'}）`
    }
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

// 逐个 Chrome 用户真实调用接口一次实测额度并写台账，展示接口实际返回值
async function refreshAllQuota() {
  if (busy.value) return
  busy.value = true
  err.value = ''
  msg.value = '正在逐个 Chrome 用户调用接口实测视频地址余量（会真实消耗 1 次测试额度）…'
  try {
    const r = await jpost('/api/quota/refresh-all', {})
    const rows = r?.results || []
    const okRows = rows.filter((x) => x.compass_logged_in && x.preview_remaining !== null && x.preview_remaining !== undefined)
    const parts = okRows.map((x) => `${x.account} 剩余 ${x.preview_remaining}`)
    msg.value = `接口实测完成：${okRows.length}/${rows.length} 个用户返回实际额度` +
      (parts.length ? `（${parts.join('；')}）` : '')
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

// 手动关闭 9223 Chrome（识别/配置完成后释放浏览器，登录态保留）
async function closeChrome() {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    const r = await jpost('/api/chrome/close', {})
    msg.value = r?.was_running ? '已关闭 Chrome（登录态已保留）' : 'Chrome 当前未运行'
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

// 在桌面创建「巨量引擎 Chrome 9223」快捷方式（9223 端口默认没有常驻浏览器）
async function createShortcut() {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    const r = await jpost('/api/chrome-shortcut', {})
    if (r?.ok) {
      msg.value = r.exists ? `快捷方式已存在：${r.path || shortcutPath.value}` : `已创建桌面快捷方式：${r.path || ''}`
      await load()
    } else {
      err.value = r?.error || '创建快捷方式失败'
    }
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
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
  <div class="page assign-page">
    <PageHeader
      title="账号分配"
      subtitle="先获取全部用户资料，再手动分配：设为「巨量」用于取数/回传，设为「罗盘」用于下载视频；系统不会自动分类"
      icon="users"
    >
      <template #actions>
        <button class="btn primary" :disabled="busy || scanning" @click="startScan">
          <Icon name="search" :size="15" />{{ scanning ? '获取中…' : '获取全部资料' }}
        </button>
        <button class="btn" :disabled="busy || scanning" @click="refreshAllQuota" title="逐个 Chrome 用户调用接口实测视频地址余量">
          <Icon name="wallet" :size="15" />刷新全部额度
        </button>
        <button v-if="scanning" class="btn" @click="stopScan">停止</button>
        <button class="btn" :disabled="busy || scanning" @click="closeChrome"><Icon name="close" :size="15" />关闭 Chrome</button>
        <button class="btn" :disabled="busy" @click="load"><Icon name="refresh" :size="15" />刷新</button>
      </template>
    </PageHeader>

    <div v-if="err" class="alert error">{{ err }}</div>
    <div v-if="msg" class="alert ok">{{ msg }}</div>

    <!-- 获取与统计 -->
    <section class="card">
      <div class="card-body" style="padding: 14px 20px">
        <div v-if="scanning" class="stack" style="gap: 8px">
          <div class="row between">
            <span class="small">正在获取全部用户资料…</span>
            <span class="muted small">{{ scan.done || 0 }}/{{ scan.total || 0 }}</span>
          </div>
          <div class="progress"><div :style="{ width: scanPct + '%' }"></div></div>
          <div v-if="scan.current" class="muted small">当前：{{ scan.current }}</div>
        </div>
        <div v-else class="row between" style="gap: 10px; flex-wrap: wrap">
          <div class="row tight">
            <span class="pill info">巨量 {{ mainAccounts.length }}</span>
            <span class="pill info">罗盘 {{ compassAccounts.length }}</span>
            <span class="pill" :class="unassignedAccounts.length ? 'warn' : 'ok'">待分配 {{ unassignedAccounts.length }}</span>
            <span class="pill">视频额度合计 {{ fmtInt(quotaSum) }}</span>
            <span v-if="quotaCounts.exhausted" class="pill danger">罗盘额度已用尽 {{ quotaCounts.exhausted }}</span>
            <span v-if="quotaCounts.unknown" class="pill muted">罗盘额度未知 {{ quotaCounts.unknown }}</span>
            <span v-if="scanTimeText" class="small muted">资料获取于 {{ scanTimeText }}</span>
          </div>
          <span class="small muted">所有账号初始都是「待分配」，必须手动指定后才生效</span>
        </div>
      </div>
    </section>

    <!-- ① 待分配 -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="users" :size="16" />① 待分配</div>
          <div class="card-sub">请为每个账号选择归属：巨量（取数/回传）或罗盘（下载视频）</div>
        </div>
        <div class="card-actions" style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap">
          <span class="pill" :class="unassignedAccounts.length ? 'warn' : 'ok'">{{ unassignedAccounts.length }} 个待分配</span>
          <button
            class="btn primary sm"
            :disabled="busy || !!classSaving || !assignableAccounts.length"
            :title="assignableAccounts.length ? '按识别到的登录态分配有识别结果的账号' : '没有需要按识别结果调整的账号'"
            @click="smartAssign"
          >
            <Icon name="check" :size="14" />按识别结果分配{{ assignableAccounts.length ? `（${assignableAccounts.length}）` : '' }}
          </button>
        </div>
      </div>
      <div class="card-body">
        <div v-if="!accounts.length" class="alert info" style="display: block">
          还没有获取到账号资料：点击右上角「获取全部资料」开始。
        </div>
        <div v-else-if="unassignedAccounts.length" class="assign-grid">
          <div v-for="a in unassignedAccounts" :key="'ua-' + accName(a)" class="assign-card">
            <div class="row between" style="align-items: flex-start">
              <div>
                <div class="cell-strong">{{ accLabel(a) }}</div>
                <div class="cell-sub">{{ accLabel(a) !== accName(a) ? `目录：${accName(a)}` : `Profile：${accName(a)}` }}</div>
              </div>
              <span class="pill warn">待分配</span>
            </div>
            <div class="detect-list">
              <div class="detect-row">
                <span class="small muted">千川</span>
                <span class="pill" :class="a.qianchuan_logged_in ? 'ok' : 'muted'">{{ a.qianchuan_logged_in ? '已登录' : '未登录' }}</span>
                <span class="small muted ellipsis">{{ a.qianchuan_logged_in ? `${a.qianchuan_user || '已读取用户'}${qcOrgText(a) ? ` · 主体 ${qcOrgText(a)}` : ''}` : '未检测到用户' }}</span>
              </div>
              <div class="detect-row">
                <span class="small muted">罗盘</span>
                <span class="pill" :class="a.compass_logged_in ? 'ok' : 'muted'">{{ a.compass_logged_in ? '已登录' : '未登录' }}</span>
                <span class="small muted ellipsis">{{ a.compass_logged_in ? (shopLabel(a) || '已识别店铺') : '未识别店铺' }}</span>
              </div>
            </div>
            <div class="suggest" :class="{ strong: !!suggestOf(a).cls }">
              智能建议：{{ suggestOf(a).cls ? `${suggestOf(a).label} · ${suggestOf(a).reason}` : suggestOf(a).reason }}
            </div>
            <div class="row tight" style="margin-top: 10px; flex-wrap: wrap">
              <button
                class="btn sm"
                :class="{ primary: suggestOf(a).cls === 'qianchuan' }"
                :disabled="classSaving === accName(a)"
                @click="classify(accName(a), 'qianchuan')"
              >设为巨量{{ suggestOf(a).cls === 'qianchuan' ? '（建议）' : '' }}</button>
              <button
                class="btn sm"
                :class="{ primary: suggestOf(a).cls === 'compass' }"
                :disabled="classSaving === accName(a)"
                @click="classify(accName(a), 'compass')"
              >设为罗盘{{ suggestOf(a).cls === 'compass' ? '（建议）' : '' }}</button>
              <button v-if="!a.qianchuan_logged_in && !a.compass_logged_in" class="btn ghost sm" :disabled="busy" @click="launch(accName(a))">
                <Icon name="external" :size="13" />启动登录
              </button>
            </div>
          </div>
        </div>
        <div v-else class="alert ok" style="display: block">没有待分配账号：已全部人工分配完成。</div>
      </div>
    </section>

    <!-- ② 巨量 -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="workflow" :size="16" />② 巨量账号（取数 / 回传）</div>
          <div class="card-sub">主账号及其名下全部子账号的数据都会被处理</div>
        </div>
        <span class="pill info">{{ mainAccounts.length }} 个主账号</span>
      </div>
      <div class="card-body">
        <div v-if="mainAccounts.length" class="assign-grid">
          <div v-for="a in mainAccounts" :key="'qc-' + accName(a)" class="assign-card">
            <div class="row between" style="align-items: flex-start">
              <div>
                <div class="cell-strong">{{ accLabel(a) }}</div>
                <div class="cell-sub">{{ accLabel(a) !== accName(a) ? `目录：${accName(a)} · ` : '' }}千川用户：{{ a.qianchuan_user || '-' }}{{ qcOrgText(a) ? ` · 主体：${qcOrgText(a)}` : '' }}</div>
              </div>
              <span class="pill info">巨量</span>
            </div>
            <div class="row tight" style="margin-top: 6px; flex-wrap: wrap">
              <span class="pill" :class="a.qianchuan_logged_in ? 'ok' : 'warn'">千川 {{ a.qianchuan_logged_in ? '已登录' : '未登录' }}</span>
              <span class="pill" :class="a.compass_logged_in ? 'ok' : 'muted'">罗盘 {{ a.compass_logged_in ? '已登录' : '未登录' }}</span>
              <span class="pill">子账号 {{ subAccounts(a).length }} 个</span>
            </div>
            <div v-if="mismatchOf(a)" class="suggest warn">
              <Icon name="alert" :size="13" /> {{ mismatchOf(a) }}
              <button
                v-if="suggestOf(a).cls"
                class="btn ghost sm"
                style="margin-left: 6px"
                :disabled="classSaving === accName(a)"
                @click="classify(accName(a), suggestOf(a).cls)"
              >按识别改为{{ suggestOf(a).label }}</button>
            </div>
            <details v-if="subAccounts(a).length" class="sub-details">
              <summary class="small muted">查看名下子账号</summary>
              <div class="table-wrap" style="margin-top: 8px; max-height: 200px">
                <table>
                  <thead><tr><th>店铺名（子账号）</th><th>子账号ID</th><th>主体</th></tr></thead>
                  <tbody>
                    <tr v-for="s in subAccounts(a)" :key="s.advertiser_id || s.name">
                      <td>{{ s.name || s.advertiser_name || '未命名' }}</td>
                      <td class="mono small">{{ s.advertiser_id || '-' }}</td>
                      <td class="small muted">{{ s.subject || '-' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </details>
            <div class="row tight" style="margin-top: 10px; flex-wrap: wrap">
              <button class="btn sm" :disabled="busy" @click="launch(accName(a))"><Icon name="external" :size="13" />启动/登录</button>
              <button class="btn ghost sm" :disabled="busy" @click="loginStatus(accName(a))">{{ busy ? '检测中…' : '实时检测' }}</button>
              <button class="btn ghost sm" :disabled="classSaving === accName(a)" @click="classify(accName(a), 'compass')">改为罗盘</button>
              <button class="btn ghost sm" :disabled="classSaving === accName(a)" @click="classify(accName(a), 'unassigned')">移回待分配</button>
            </div>
          </div>
        </div>
        <EmptyState v-else icon="workflow" title="还没有巨量账号" hint="在上方「待分配」里把要跑的主账号点「设为巨量」" />
      </div>
    </section>

    <!-- ③ 罗盘 -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="compass" :size="16" />③ 罗盘账号（下载视频时自动轮换）</div>
          <div class="card-sub">按用户罗盘登录态独立判定与实测额度；同名/同店铺不合并、不跳过</div>
        </div>
        <span class="pill info">{{ compassAccounts.length }} 个罗盘账号</span>
      </div>
      <div class="card-body">
        <div v-if="compassAccounts.length" class="assign-grid">
          <div v-for="a in compassAccounts" :key="'cp-' + accName(a)" class="assign-card">
            <div class="row between" style="align-items: flex-start">
              <div>
                <div class="cell-strong">{{ shopLabel(a) || '未识别店铺' }}</div>
                <div class="cell-sub mono">{{ accLabel(a) }}{{ accLabel(a) !== accName(a) ? `（${accName(a)}）` : '' }}</div>
              </div>
              <span class="pill" :class="a.compass_logged_in ? 'ok' : 'warn'">{{ a.compass_logged_in ? '已登录' : '未登录' }}</span>
            </div>
            <div class="kv">
              <span>视频地址余量</span>
              <span v-if="quotaLevel(a) === 'logged_out'" class="pill muted">未登录</span>
              <span v-else-if="quotaLevel(a) === 'placeholder'" class="pill muted">占位数据（不展示）</span>
              <span v-else-if="quotaLevel(a) === 'unavailable'" class="pill muted">接口未返回实际值</span>
              <span v-else-if="quotaLevel(a) === 'exhausted'" class="pill danger">已用尽（剩余 0）</span>
              <span v-else-if="quotaLevel(a) === 'low'" class="pill warn">剩余 {{ quotaText(a.preview_remaining) }}</span>
              <span v-else class="pill ok">剩余 {{ quotaText(a.preview_remaining) }}</span>
            </div>
            <div class="kv"><span>罗盘店铺ID</span><b class="mono">{{ a.shop_id || '-' }}</b></div>
            <div class="kv">
              <span>额度观测</span>
              <span class="muted small">{{ quotaSourceLabel(a.quota_source) }} · {{ a.last_observed_at ? fmtRelative(a.last_observed_at) : '-' }}</span>
            </div>
            <div class="kv">
              <span>可参与轮换</span>
              <span v-if="a.switchable" class="pill ok">是</span>
              <span v-else class="pill danger">{{ a.switch_block_reason || '否' }}</span>
            </div>
            <div v-if="mismatchOf(a)" class="suggest warn">
              <Icon name="alert" :size="13" /> {{ mismatchOf(a) }}
              <button
                v-if="suggestOf(a).cls"
                class="btn ghost sm"
                style="margin-left: 6px"
                :disabled="classSaving === accName(a)"
                @click="classify(accName(a), suggestOf(a).cls)"
              >按识别改为{{ suggestOf(a).label }}</button>
            </div>
            <div class="row tight" style="margin-top: 10px; flex-wrap: wrap">
              <button class="btn sm" :disabled="busy" @click="launch(accName(a))"><Icon name="external" :size="13" />启动/登录</button>
              <button class="btn ghost sm" :disabled="busy" @click="loginStatus(accName(a))">{{ busy ? '检测中…' : '实时检测' }}</button>
              <button class="btn ghost sm" :disabled="busy" @click="refreshQuota(accName(a))">刷新额度</button>
              <button class="btn ghost sm" :disabled="classSaving === accName(a)" @click="classify(accName(a), 'qianchuan')">改为巨量</button>
              <button class="btn ghost sm" :disabled="classSaving === accName(a)" @click="classify(accName(a), 'unassigned')">移回待分配</button>
            </div>
          </div>
        </div>
        <EmptyState v-else icon="compass" title="还没有罗盘账号" hint="在上方「待分配」里把用于下载视频的账号点「设为罗盘」" />
      </div>
    </section>

    <!-- 辅助：9223 快捷方式 + 额度池 -->
    <div class="double-grid">
      <section class="card">
        <div class="card-head">
          <div>
            <div class="card-title"><Icon name="external" :size="16" />Chrome 9223 启动方式</div>
            <div class="card-sub">固定使用 9223 调试端口；通常该端口没有常驻 Chrome，需要桌面快捷方式一键启动</div>
          </div>
          <span class="pill" :class="shortcutExists ? 'ok' : 'warn'">{{ shortcutExists ? '快捷方式已存在' : '尚未创建快捷方式' }}</span>
        </div>
        <div class="card-body stack" style="gap: 9px">
          <div class="small muted">
            点击下方按钮会在桌面创建「巨量引擎 Chrome 9223」快捷方式，双击即可打开 9223 端口专用 Chrome，在其中切换用户登录千川 / 罗盘。
          </div>
          <div v-if="shortcutPath" class="mono small muted" style="word-break: break-all">{{ shortcutPath }}</div>
          <button class="btn primary" :disabled="busy" @click="createShortcut">
            <Icon name="external" :size="14" />{{ shortcutExists ? '确认桌面快捷方式' : '创建桌面 9223 快捷方式' }}
          </button>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <div>
            <div class="card-title"><Icon name="wallet" :size="16" />额度池</div>
            <div class="card-sub">按 Chrome 用户独立记录，仅下载用</div>
          </div>
          <span class="pill">合计 {{ fmtInt(quotaSum) }}</span>
        </div>
        <div class="table-wrap medium">
          <table>
            <thead>
              <tr><th>店铺</th><th>店铺ID</th><th>Profiles</th><th class="num">视频地址</th><th>最后观测</th></tr>
            </thead>
            <tbody>
              <tr v-for="p in pools" :key="p.quota_key">
                <td><div class="cell-strong">{{ p.shop_name || '-' }}</div></td>
                <td class="mono small">{{ p.shop_id || '-' }}</td>
                <td class="mono small">{{ (p.profiles || []).join(', ') || '-' }}</td>
                <td class="num">
                  <span class="pill" :class="poolLevel(p)">
                    <template v-if="isPlaceholderQuota(p.preview_remaining)">占位数据（不展示）</template>
                    <template v-else-if="p.source === 'unavailable' && (p.preview_remaining === null || p.preview_remaining === undefined)">接口未返回实际值</template>
                    <template v-else-if="quotaValue(p.preview_remaining) <= 0">0 · 已用尽</template>
                    <template v-else>{{ quotaText(p.preview_remaining) }}</template>
                  </span>
                </td>
                <td class="muted small">{{ p.last_observed_at ? fmtRelative(p.last_observed_at) : '-' }}</td>
              </tr>
              <tr v-if="!pools.length"><td colspan="5" class="muted small" style="padding: 14px">暂无额度池数据</td></tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.assign-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 12px;
}
.assign-card {
  display: flex;
  flex-direction: column;
  padding: 14px 15px;
  border: 1px solid var(--border);
  border-radius: 13px;
  background: var(--bg-soft);
}
.suggest {
  margin-top: 6px;
  font-size: 11px;
  color: var(--faint);
}
.suggest.strong {
  color: var(--text);
  font-weight: 600;
}
.suggest.warn {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  padding: 7px 9px;
  border-radius: 8px;
  background: rgba(245, 158, 11, 0.12);
  color: var(--amber);
}
.detect-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 10px;
  padding: 9px 10px;
  border-radius: 9px;
  background: var(--surface-2);
}
.detect-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.detect-row > .small:first-child {
  flex: 0 0 30px;
}
.ellipsis {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sub-details > summary {
  cursor: pointer;
  margin-top: 8px;
}
.double-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
  gap: 16px;
}
</style>
