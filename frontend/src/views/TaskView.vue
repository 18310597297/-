<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatusPill from '../components/StatusPill.vue'
import EmptyState from '../components/EmptyState.vue'
import { jget, jpost, jdel, fmtDate, fmtTime, fmtBytes, fmtNum, fmtInt, fmtDuration } from '../api'
import { accounts, refreshWorkspace, selectedAccount, setSelectedAccount, status } from '../store'

const router = useRouter()

function ymd(d) {
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

function addDays(dateStr, n) {
  const [y, m, d] = dateStr.split('-').map(Number)
  const dt = new Date(y, m - 1, d)
  dt.setDate(dt.getDate() + n)
  return ymd(dt)
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

const tasks = ref([])
const current = ref('')
const detail = ref(null)
const form = reactive({ date: ymd(new Date(Date.now() - 86400000)), account: selectedAccount.value })
const download = reactive({ date_from: '', date_to: '', per_product: 0, dir: '', account: '' })
const folderBusy = ref(false)
const selectedProducts = ref([])
const upload = reactive({ dry_run: false, limit: 20, auto_batch: true })
// 单批上限以服务端配置为准（JULIANG_QC_UPLOAD_MAX，默认 20），避免输入超过上限被后端拒绝
const uploadMax = computed(() => Math.max(1, Number(status.value?.upload_max) || 20))
const uploadResult = ref(null)
const uploadRows = ref([])
const uploadSummary = ref(null)
const allMaterials = ref([])
const env = ref(null)
const envAll = ref(null)
const envBusy = ref(false)
const busy = ref(false)
const matBusy = ref(false)
const msg = ref('')
const err = ref('')
const showUploadConfirm = ref(false)
// 简洁模式（默认）：只展示三步主流程与关键结果；专业明细模式展示全部表格/日志/通道
const proMode = ref(false)
try { proMode.value = localStorage.getItem('jl_task_pro_mode') === '1' } catch (_) { /* 忽略本地存储不可用 */ }
function togglePro() {
  proMode.value = !proMode.value
  try { localStorage.setItem('jl_task_pro_mode', proMode.value ? '1' : '0') } catch (_) { /* 忽略本地存储不可用 */ }
}
// 商品全流程：每个商品ID的取数→商品卡→下载→回传 + 全部视频预览
const productFlows = ref([])
const flowLoading = ref(false)
const flowSearch = ref('')
const flowExpanded = ref([])
const flowPreview = ref(null)

const selectedTaskIds = ref([])

const auto = reactive({ running: false, step: '', cancel: false, log: [] })
let timer = null
let lastRunning = false

const task = computed(() => detail.value?.task || {})
const job = computed(() => detail.value?.job || {})
const products = computed(() => detail.value?.products || [])
const compassCards = computed(() => detail.value?.compass_cards || [])
const downloads = computed(() => detail.value?.downloads || [])
const uploadJob = computed(() => job.value.upload || null)
// 分片并行下载通道：运行中可能是 discovery 的 {channels:[]}，结束后是每店统计数组
const shardChannels = computed(() => {
  const c = job.value.channels
  if (Array.isArray(c)) return c
  if (c && Array.isArray(c.channels)) return c.channels
  return []
})
const pendingTargets = computed(() => (Array.isArray(job.value.pending_targets) ? job.value.pending_targets : []))
const uploadRunning = computed(() => job.value.stage === 'upload' && !!job.value.running)
const uploadPct = computed(() => {
  const u = uploadJob.value
  if (!u || !u.total_plans) return 0
  return Math.min(100, Math.round(((u.done_plans || 0) / u.total_plans) * 100))
})
const progress = computed(() => {
  const t = task.value
  if (!t || !t.total) return 0
  return Math.min(100, Math.round(((t.done || 0) / t.total) * 100))
})
const videoTotal = computed(() => downloads.value.reduce((s, d) => s + (Number(d.video_count) || 0), 0))
const videoBytes = computed(() => downloads.value.reduce((s, d) => s + (Number(d.video_bytes) || 0), 0))
const uploadedTotal = computed(() => allMaterials.value.filter((m) => m.status === 'uploaded' || m.status === 'verified').length)
const rejectedTotal = computed(() => allMaterials.value.filter((m) => m.status === 'rejected_spec').length)
const failedTotal = computed(() => allMaterials.value.filter((m) => m.status === 'failed').length)
const recentMaterials = computed(() => allMaterials.value.slice(0, 12))
const running = computed(() => !!job.value.running)
const envOk = computed(() => !!env.value?.ok)
const envText = computed(() => {
  if (envBusy.value) return '验证中…'
  if (!env.value) return '未验证'
  return envOk.value ? '环境通过' : '环境未通过'
})
const envShop = computed(() => {
  const c = env.value?.compass || {}
  return c.shop_name || c.shop_id || '未识别罗盘'
})

const uniqueProducts = computed(() => {
  const set = new Set()
  for (const p of products.value) if (p.product_id) set.add(p.product_id)
  return set.size
})

// ---- 子账号视图：数字全部来自 /api/tasks/{id} 的 advertisers 聚合（后端只算一次） ----
const ADV_NONE = '__none__'        // 归属不明的占位键（advertiser_id 为空）
const advSort = ref('plans')       // plans=按计划数倒序 / videos=按视频数倒序
const advExpanded = ref([])        // 已展开商品列表的子账号
const advFilter = ref('')          // ''=全部；其它=广告户ID（或 ADV_NONE），用于过滤下方回传明细

const advertisers = computed(() => detail.value?.advertisers || [])
const advertiserRows = computed(() => {
  const list = [...advertisers.value]
  const plans = (a) => Number(a.plan_count) || 0
  const videos = (a) => Number(a.video_count) || 0
  list.sort((a, b) => (advSort.value === 'videos'
    ? (videos(b) - videos(a)) || (plans(b) - plans(a))
    : (plans(b) - plans(a)) || (videos(b) - videos(a))))
  return list
})
const advertiserTotals = computed(() => advertiserRows.value.reduce((s, a) => ({
  plans: s.plans + (Number(a.plan_count) || 0),
  videos: s.videos + (Number(a.video_count) || 0),
  uploaded: s.uploaded + (Number(a.uploaded) || 0),
  pending: s.pending + (Number(a.pending) || 0),
}), { plans: 0, videos: 0, uploaded: 0, pending: 0 }))
// 回传明细按子账号过滤（未选子账号时展示全部）
const uploadRowsShown = computed(() => (advFilter.value
  ? uploadRows.value.filter((r) => (String(r.advertiser_id || '') || ADV_NONE) === advFilter.value)
  : uploadRows.value))
const advFilterLabel = computed(() => (advFilter.value === ADV_NONE ? '未归属子账号' : advFilter.value))

function advKey(a) {
  return String(a.advertiser_id || '') || ADV_NONE
}

// 子账号没有名称时回退显示 ID（历史任务常见）
function advLabel(a) {
  return a.advertiser_name || a.advertiser_id || '未归属子账号'
}

function advExpandedRow(key) {
  return advExpanded.value.includes(key)
}

function toggleAdv(a) {
  const key = advKey(a)
  const i = advExpanded.value.indexOf(key)
  if (i >= 0) advExpanded.value.splice(i, 1)
  else advExpanded.value.push(key)
  // 展开商品的同时，把下方「回传执行」明细也过滤到该子账号，方便对账
  advFilter.value = advFilter.value === key ? '' : key
}

const taskOptions = computed(() => tasks.value.slice(0, 30))
const allTasksSelected = computed(() => taskOptions.value.length > 0 && selectedTaskIds.value.length === taskOptions.value.length)

const productList = computed(() => {
  const seen = new Map()
  for (const p of products.value) {
    const pid = p.product_id
    if (!pid) continue
    if (!seen.has(pid)) seen.set(pid, p.product_name || pid)
  }
  return [...seen.entries()].map(([product_id, name]) => ({ product_id, name }))
})

const flowVideoTotal = computed(() => productFlows.value.reduce((s, f) => s + (Number(f.download?.video_count) || 0), 0))
const filteredFlows = computed(() => {
  const q = flowSearch.value.trim().toLowerCase()
  if (!q) return productFlows.value
  return productFlows.value.filter((f) => {
    const hay = [
      f.product_id, f.product_name,
      ...(f.accounts || []).flatMap((a) => [a.advertiser_id, a.advertiser_name, a.account]),
    ].filter(Boolean).join(' ').toLowerCase()
    return hay.includes(q)
  })
})

// 商品全流程汇总（状态机制：已成功的数据单独计数，前端明确展示不再重复处理）
const flowSummary = computed(() => {
  const s = { videos: 0, uploaded: 0, skipped: 0, rejected: 0, failed: 0, pendingUpload: 0, downloadIssues: 0 }
  for (const f of productFlows.value) {
    const vs = Array.isArray(f.videos) ? f.videos : []
    s.videos += vs.length
    s.downloadIssues += Number(f.download?.issues_count || 0)
    for (const v of vs) {
      const st = String(v.upload_status || '')
      if (st === 'uploaded') s.uploaded += 1
      else if (st === 'skipped_already_present') s.skipped += 1
      else if (st === 'rejected_spec') s.rejected += 1
      else if (st === 'failed') s.failed += 1
      else if (st === 'pending' || st === 'planned') s.pendingUpload += 1
    }
  }
  return s
})

const FLOW_LABELS = {
  done: '完成', complete: '完成', partial: '部分完成', quota_limited: '额度受限',
  no_data: '未搜索到', failed: '失败', pending: '待处理', waiting: '等待下载',
  planned: '待执行', skipped_already_present: '已跳过（计划不可用）', skipped: '已跳过',
  uploaded: '已上传', verified: '已核验', empty: '未执行/无数据',
  rejected_spec: '规格不符', downloaded: '已下载', downloaded_done: '已下载',
  unsupported: '不支持下载', skipped_unsupported: '不支持(已跳过)',
  content_invalid: '内容异常', download_failed: '下载失败',
  entity_failed: '换取地址失败', no_play_url: '未返回地址',
}
function flowLabel(s) {
  return FLOW_LABELS[String(s || '')] || String(s || '-')
}
function flowPillClass(s) {
  const v = String(s || '')
  if (['done', 'complete', 'uploaded', 'verified'].includes(v)) return 'ok'
  if (['skipped_already_present', 'skipped', 'downloaded', 'downloaded_done'].includes(v)) return 'info'
  if (['partial', 'quota_limited', 'planned', 'no_data', 'unsupported', 'skipped_unsupported'].includes(v)) return 'warn'
  if (['failed', 'rejected_spec', 'content_invalid', 'download_failed', 'entity_failed', 'no_play_url'].includes(v)) return 'danger'
  return 'muted'
}
function flowExpandedRow(pid) {
  return flowExpanded.value.includes(String(pid))
}
function toggleFlow(pid) {
  const k = String(pid)
  const i = flowExpanded.value.indexOf(k)
  if (i >= 0) flowExpanded.value.splice(i, 1)
  else flowExpanded.value.push(k)
}
function flowVideoUrl(v) {
  return v?.preview_url || `/api/tasks/${current.value}/videos/record/${v.id}/file`
}
function openFlowPreview(product, video) {
  flowPreview.value = { product, video }
}
function closeFlowPreview() {
  flowPreview.value = null
}
function hoverPlay(e) {
  const el = e.currentTarget
  if (el && el.play) el.play().catch(() => {})
}
function hoverPause(e) {
  const el = e.currentTarget
  if (el && el.pause) el.pause()
}

// 首次使用引导：根据当前数据告诉用户下一步该点哪个按钮
const nextHint = computed(() => {
  if (!current.value || !products.value.length) return '第 1 步：点击「爬取数据」'
  if (!videoTotal.value) return '第 2 步：点击「下载视频」'
  if (!uploadedTotal.value) return '第 3 步：点击「回传千川」'
  return '三步都已完成，可在下方查看结果'
})
const needFixCount = computed(() => rejectedTotal.value + failedTotal.value)

// 只使用「账号分配」里人工指定的账号，不做自动回退
const mainAccountOptions = computed(() => accounts.value.filter((a) => a.account_class === 'qianchuan'))
const compassAccountOptions = computed(() => accounts.value.filter((a) => a.account_class === 'compass'))
const noMainAccount = computed(() => accounts.value.length > 0 && !mainAccountOptions.value.length)

const canDownload = computed(() => !!current.value && products.value.length > 0 && !running.value && !busy.value && !auto.running)
const canUpload = computed(() => !!current.value && videoTotal.value > 0 && !running.value && !busy.value && !auto.running)

function resetDownloadDefaults(taskDate, dir = '') {
  // 默认“昨天单日”：搜索到多少下多少，不做视频去重；用户可在界面改日期。
  const to = ymd(new Date(Date.now() - 86400000))
  download.date_to = to
  download.date_from = to
  download.per_product = 0
  download.dir = dir || ''
}

function setDownloadRange(days) {
  const to = ymd(new Date(Date.now() - 86400000))
  download.date_to = to
  download.date_from = days <= 1 ? to : addDays(to, -(days - 1))
}

async function pickFolder() {
  folderBusy.value = true
  err.value = ''
  try {
    const r = await jget('/api/system/select-folder')
    if (r && r.ok && r.path) download.dir = r.path
  } catch (e) {
    err.value = e.message
  } finally {
    folderBusy.value = false
  }
}

async function verifyEnv(keepChrome = false) {
  envBusy.value = true
  err.value = ''
  try {
    const params = []
    if (form.account) params.push(`account=${encodeURIComponent(form.account)}`)
    if (keepChrome) params.push('keep_chrome=true')
    const q = params.length ? `?${params.join('&')}` : ''
    env.value = await jget(`/api/env/verify${q}`)
    if (env.value?.account && !form.account) form.account = env.value.account
    if (!env.value?.ok) {
      err.value = (env.value?.errors || []).join('；') || '环境验证未通过'
      return env.value
    }
    addLog(`环境验证通过：${env.value.current_profile || env.value.account} · ${envShop.value}`)
    return env.value
  } catch (e) {
    env.value = { ok: false, checks: [], errors: [e.message || String(e)] }
    err.value = e.message || String(e)
    return env.value
  } finally {
    envBusy.value = false
  }
}

async function verifyAll() {
  envBusy.value = true
  err.value = ''
  try {
    envAll.value = await jget('/api/env/verify-all')
    const rows = envAll.value?.results || []
    let hit = rows.find((r) => r.profile === form.account)
    if (!hit && envAll.value?.best_account) hit = rows.find((r) => r.profile === envAll.value.best_account)
    if (hit) {
      if (!form.account || !env.value?.ok) form.account = hit.profile
      env.value = {
        ok: !!hit.ok,
        account: hit.profile,
        current_profile: hit.profile,
        qianchuan: hit.qianchuan,
        compass: hit.compass,
        quota: hit.quota,
        checks: [
          { name: '千川登录', ok: !!hit.qianchuan?.ok, detail: hit.qianchuan?.user || '' },
          { name: '罗盘登录', ok: !!hit.compass?.ok, detail: hit.compass?.shop_name || '' },
          { name: '罗盘店铺', ok: !!(hit.compass?.shop_id || hit.compass?.shop_name), detail: hit.compass?.shop_name || hit.compass?.shop_id || '' },
          { name: '视频地址额度', ok: hit.quota?.remaining !== null && hit.quota?.remaining !== undefined, detail: hit.quota?.remaining ?? '未知' },
        ],
        errors: hit.error ? [hit.error] : [],
        checked_at: envAll.value.checked_at,
      }
    }
    if (env.value?.ok) addLog(`全部账号验证完成：${env.value.account} · ${envShop.value}`)
    else err.value = '全部账号验证完成，但没有可用账号，请检查登录'
    return envAll.value
  } catch (e) {
    env.value = { ok: false, checks: [], errors: [e.message || String(e)] }
    err.value = e.message || String(e)
    return null
  } finally {
    envBusy.value = false
  }
}

async function ensureEnv() {
  if (env.value?.ok && env.value.checked_at && Date.now() / 1000 - env.value.checked_at < 300) return env.value
  // 一键流程中的环境验证保留 Chrome 给随后的取数/下载/回传复用，避免验证完关闭后又自动拉起
  const r = await verifyEnv(true)
  if (!r?.ok) throw new Error('环境验证未通过，请先处理账号/登录/罗盘状态问题')
  return r
}

function addLog(text) {
  auto.log.push({ time: new Date().toLocaleTimeString('zh-CN', { hour12: false }), text })
  if (auto.log.length > 40) auto.log.shift()
}

function beginAuto(label) {
  auto.running = true
  auto.cancel = false
  auto.log = []
  err.value = ''
  msg.value = ''
  addLog(label)
}

function endAuto() {
  auto.running = false
  auto.step = ''
}

function fail(e) {
  err.value = e.message || String(e)
  addLog(`停止：${err.value}`)
}

function parseUpload(r) {
  uploadResult.value = r || null
  const plan = r?.plan
  let list = []
  if (plan && Array.isArray(plan.results) && plan.results.length) list = plan.results
  else if (Array.isArray(r?.results) && r.results.length) list = r.results
  uploadRows.value = list
  const pick = (...vals) => {
    const hit = vals.find((v) => v !== undefined && v !== null)
    return hit === undefined ? null : hit
  }
  uploadSummary.value = {
    total: pick(plan?.total_plans, r?.planned_count, r?.would_upload, list.length),
    planned: pick(plan?.planned, r?.would_upload),
    bound: pick(plan?.bound, r?.uploaded),
    failed: pick(plan?.failed, r?.failed),
    remaining: pick(r?.remaining_keys, plan?.remaining_keys),
    dry_run: r?.dry_run ?? false,
  }
}

async function loadTasks() {
  const t = await jget('/api/tasks')
  tasks.value = Array.isArray(t) ? t : (t.tasks || [])
}

async function refreshDetail() {
  if (!current.value) return
  try {
    detail.value = await jget(`/api/tasks/${current.value}`)
    const j = detail.value?.job
    if (j?.stage === 'upload_done' && j.upload && (j.upload.plan || j.upload.results)) {
      parseUpload(j.upload)
    }
  } catch (e) {
    err.value = e.message
  }
}

async function refreshMaterials() {
  if (!current.value) return
  matBusy.value = true
  try {
    const m = await jget(`/api/tasks/${current.value}/materials`)
    allMaterials.value = m.materials || []
  } catch (e) {
    err.value = e.message
  } finally {
    matBusy.value = false
  }
}

async function refreshProductFlows() {
  if (!current.value) { productFlows.value = []; return }
  flowLoading.value = true
  try {
    const r = await jget(`/api/tasks/${current.value}/product-flows`)
    productFlows.value = r.products || []
  } catch (e) {
    err.value = e.message
  } finally {
    flowLoading.value = false
  }
}

async function refreshAll() {
  await Promise.all([refreshDetail(), refreshMaterials(), refreshProductFlows()])
}

async function selectTask(id) {
  current.value = id
  lastRunning = false
  uploadResult.value = null
  uploadRows.value = []
  uploadSummary.value = null
  allMaterials.value = []
  productFlows.value = []
  flowExpanded.value = []
  flowPreview.value = null
  flowSearch.value = ''
  selectedProducts.value = []
  advExpanded.value = []
  advFilter.value = ''
  if (!id) { detail.value = null; return }
  await refreshDetail()
  resetDownloadDefaults(detail.value?.task?.date, detail.value?.task?.download_dir)
  await Promise.all([refreshMaterials(), refreshProductFlows()])
}

async function createAndFetch() {
  const r = await jpost('/api/tasks', { date: form.date, account: form.account || null })
  addLog(`任务已创建：${r.task_id}`)
  await loadTasks()
  await selectTask(r.task_id)
  return r.task_id
}

async function startCompassInternal() {
  const r = await jpost(`/api/tasks/${current.value}/compass`, { account: form.account || null })
  return r
}

async function startDownloadInternal() {
  const pp = download.per_product === '' || download.per_product === null ? 0 : Number(download.per_product)
  const r = await jpost(`/api/tasks/${current.value}/download`, {
    account: download.account || null,
    date_from: download.date_from || null,
    date_to: download.date_to || null,
    per_product: Number.isNaN(pp) ? 0 : pp,
    product_ids: selectedProducts.value.length ? selectedProducts.value : null,
    download_dir: download.dir || null,
  })
  addLog(`下载已启动：${r.begin} ~ ${r.end}，${r.product_count} 个商品，每商品 ${r.per_product === 0 ? '全部返回数据' : r.per_product} 条，目录 ${r.out_dir || r.download_dir || '默认'}`)
  return r
}

async function startDownloadShardsInternal() {
  const pp = download.per_product === '' || download.per_product === null ? 0 : Number(download.per_product)
  const r = await jpost(`/api/tasks/${current.value}/download-shards`, {
    account: download.account || null,
    date_from: download.date_from || null,
    date_to: download.date_to || null,
    per_product: Number.isNaN(pp) ? 0 : pp,
    product_ids: selectedProducts.value.length ? selectedProducts.value : null,
    download_dir: download.dir || null,
  })
  addLog(`多标签并行下载已启动：${r.begin} ~ ${r.end}，${r.target_count} 个（子账号×商品）目标，并发通道上限 ≤${r.concurrency_cap}，目录 ${r.out_dir || '默认'}`)
  return r
}

async function doUpload(real, drainAll = false) {
  const lim = Math.min(Math.max(1, Number(upload.limit) || uploadMax.value), uploadMax.value)
  const r = await jpost(`/api/tasks/${current.value}/upload`, {
    account: form.account || null,
    target: 'plan',
    dry_run: !real,
    confirmed: real,
    limit: lim,
    drain_all: !!drainAll,
  })
  if (r && r.accepted) {
    uploadResult.value = null
    addLog(`回传已提交：巨量账号 ${r.account || form.account || '-'}${r.account_note ? '（' + r.account_note + '）' : ''}`)
    return r
  }
  parseUpload(r)
  return r
}

async function waitJob(label) {
  const started = Date.now()
  let sawRunning = false
  while (Date.now() - started < 30 * 60 * 1000) {
    if (auto.cancel) throw new Error('已取消自动流程（后台任务不会被中断）')
    await sleep(2000)
    await refreshDetail()
    const j = job.value
    if (j && j.running) { sawRunning = true; continue }
    if (j && j.error) throw new Error(`${label}失败：${j.error}`)
    if (j && j.stage) return j
    if (!sawRunning && Date.now() - started > 15000) throw new Error(`${label}未检测到后台任务`)
  }
  throw new Error(`${label}等待超时`)
}

async function fetchAndCompass() {
  await createAndFetch()
  auto.step = 'fetch'
  addLog('千川取数执行中…')
  let j = await waitJob('千川取数')
  addLog(`千川取数完成：${j.message || '无消息'}`)
  if (!products.value.length) {
    const why = j?.message || ''
    throw new Error(why ? `千川取数未返回有单商品：${why}` : '千川取数未返回商品，请确认所选日期有出单计划')
  }
  if (!compassCards.value.length) {
    auto.step = 'compass'
    addLog('罗盘商品卡执行中…')
    await startCompassInternal()
    j = await waitJob('罗盘商品卡')
    addLog(`商品卡完成：${j.message || '无消息'}`)
  } else {
    addLog('已有商品卡数据，跳过商品卡步骤')
  }
}

async function downloadFlow() {
  if (!current.value) throw new Error('请先选择或创建任务')
  if (!products.value.length) throw new Error('当前任务没有商品数据，请先爬取数据')
  auto.step = 'download'
  addLog('视频下载执行中…')
  await startDownloadInternal()
  const j = await waitJob('视频下载')
  await refreshDetail()
  if (!videoTotal.value) {
    const reason = j.message || '短视频榜无返回数据'
    addLog(`未下载到任何视频：${reason}`)
    throw new Error(`未下载到任何视频：${reason}`)
  }
  addLog(`下载完成：${j.message || '无消息'}`)
}

async function downloadShardsFlow() {
  if (!current.value) throw new Error('请先选择或创建任务')
  if (!products.value.length) throw new Error('当前任务没有商品数据，请先爬取数据')
  auto.step = 'download-shards'
  addLog('多标签并行下载执行中…')
  await startDownloadShardsInternal()
  const j = await waitJob('多标签并行下载')
  await refreshDetail()
  if (!videoTotal.value) {
    const reason = j.message || '罗盘通道无可用额度或无返回数据'
    addLog(`未下载到任何视频：${reason}`)
    throw new Error(`未下载到任何视频：${reason}`)
  }
  addLog(`并行下载完成：${j.message || '无消息'}`)
  const pending = (j.pending_targets || []).length
  if (pending) addLog(`尚有 ${pending} 个（子账号×商品）目标待续传；额度恢复后可再次点击「多标签并行下载」继续`)
}

async function uploadFlow(real) {
  if (!current.value) throw new Error('请先选择任务')
  auto.step = 'upload'
  let round = 0
  while (true) {
    if (auto.cancel) throw new Error('已取消自动流程（后台任务不会被中断）')
    round += 1
    addLog(real ? `回传任务已提交（第 ${round} 批，真实写入计划素材）` : '回传演练已提交（dry-run，不写入）')
    await doUpload(real, !!upload.auto_batch)
    const j = await waitJob('千川回传')
    const u = j.upload || {}
    const rem = Number(u.remaining_keys) || 0
    addLog(`第 ${round} 批回传完成：成功 ${u.uploaded || 0}，跳过 ${u.skipped || 0}，失败 ${u.failed || 0}${rem ? `，剩余 ${rem} 个组合` : ''}`)
    await refreshDetail()
    await refreshMaterials()
    if (!real || !upload.auto_batch || rem <= 0) break
    // 仅在本批有新增成功/跳过时继续下一批，避免全部失败时无限重试
    const progressed = (Number(u.uploaded) || 0) + (Number(u.skipped) || 0)
    if (progressed <= 0) {
      addLog(`本批无新增成功，停止自动分批（剩余 ${rem} 个组合待排查后重试）`)
      break
    }
    addLog(`继续下一批：剩余 ${rem} 个组合…`)
  }
}

function requireMainAccount() {
  if (mainAccountOptions.value.length) return true
  err.value = '还没有巨量账号：请先到「账号分配」把要跑的主账号设为「巨量」'
  return false
}

async function runFetch() {
  if (auto.running) return
  if (!requireMainAccount()) return
  beginAuto('开始爬取数据：千川取数 + 罗盘商品卡')
  try {
    await ensureEnv()
    await fetchAndCompass()
    msg.value = '爬取完成，可继续下载视频'
  } catch (e) {
    fail(e)
  } finally {
    endAuto()
    await Promise.all([refreshDetail(), refreshProductFlows()])
  }
}

async function runDownload() {
  if (auto.running) return
  beginAuto('开始下载视频')
  try {
    await ensureEnv()
    await downloadFlow()
    msg.value = `下载完成：${videoTotal.value} 个视频`
  } catch (e) {
    fail(e)
  } finally {
    endAuto()
    await Promise.all([refreshDetail(), refreshProductFlows()])
  }
}

async function runDownloadShards() {
  if (auto.running) return
  beginAuto('开始多标签并行下载视频')
  try {
    await ensureEnv()
    await downloadShardsFlow()
    msg.value = `多标签并行下载完成：${videoTotal.value} 个视频`
  } catch (e) {
    fail(e)
  } finally {
    endAuto()
    await Promise.all([refreshDetail(), refreshProductFlows()])
  }
}

async function runUpload(real) {
  if (auto.running) return
  if (!requireMainAccount()) return
  beginAuto(real ? '确认回传：真实写入计划素材' : '回传演练（dry-run）')
  try {
    await ensureEnv()
    await uploadFlow(real)
    msg.value = real ? (upload.auto_batch ? '回传完成（自动分批）' : '回传完成') : '演练完成（未提交）'
  } catch (e) {
    fail(e)
  } finally {
    endAuto()
    await Promise.all([refreshDetail(), refreshMaterials(), refreshProductFlows()])
  }
}

async function runAll() {
  if (auto.running) return
  if (!requireMainAccount()) return
  beginAuto('一键跑完：环境验证 → 爬取 → 下载 → 回传')
  try {
    await ensureEnv()
    if (!current.value || !products.value.length) {
      await fetchAndCompass()
    } else {
      addLog(`使用当前任务 ${current.value}`)
      if (!compassCards.value.length) {
        auto.step = 'compass'
        addLog('罗盘商品卡执行中…')
        await startCompassInternal()
        const j = await waitJob('罗盘商品卡')
        addLog(`商品卡完成：${j.message || '无消息'}`)
      }
    }
    await downloadFlow()
    auto.step = 'upload-confirm'
    addLog(`已下载 ${videoTotal.value} 个视频，等待确认回传`)
    showUploadConfirm.value = true
    msg.value = '流水线就绪：确认后执行回传'
  } catch (e) {
    fail(e)
  } finally {
    endAuto()
    await Promise.all([refreshDetail(), refreshProductFlows()])
  }
}

function requestUpload() {
  if (!current.value || auto.running) return
  if (upload.dry_run) {
    runUpload(false)
    return
  }
  showUploadConfirm.value = true
}

function confirmUpload() {
  showUploadConfirm.value = false
  runUpload(true)
}

function requestRetryFailed() {
  if (!current.value || auto.running || running.value) return
  // 失败/缺失组合在服务端仍属待处理，不重复上传已成功项
  showUploadConfirm.value = true
}

function cancelAuto() {
  auto.cancel = true
  addLog('已请求取消前端等待（后台任务继续执行）')
}

function openResult() {
  if (current.value) router.push({ path: '/result', query: { task: current.value } })
}

function openVideos() {
  if (current.value) router.push({ path: '/videos', query: { task: current.value } })
}

function onAccountChange(e) {
  form.account = e.target.value
  env.value = null
  setSelectedAccount(e.target.value)
}

function toggleTask(id) {
  const i = selectedTaskIds.value.indexOf(id)
  if (i >= 0) selectedTaskIds.value.splice(i, 1)
  else selectedTaskIds.value.push(id)
}

function toggleAllTasks() {
  if (allTasksSelected.value) selectedTaskIds.value = []
  else selectedTaskIds.value = taskOptions.value.map((t) => t.id)
}

async function deleteSelectedTasks() {
  const ids = [...selectedTaskIds.value]
  if (!ids.length) return
  if (!confirm(`删除选中的 ${ids.length} 个任务？（含任务数据，仅移除 files/ 下视频文件）`)) return
  busy.value = true
  err.value = ''
  try {
    let ok = 0
    for (const id of ids) {
      try { await jdel(`/api/tasks/${id}`); ok += 1 } catch (e) { err.value = e.message }
    }
    if (ids.includes(current.value)) {
      current.value = ''
      detail.value = null
    }
    selectedTaskIds.value = []
    await loadTasks()
    msg.value = `已删除 ${ok}/${ids.length} 个任务`
  } finally {
    busy.value = false
  }
}

onMounted(async () => {
  form.account = selectedAccount.value || ''
  try {
    await refreshWorkspace()
    if (!form.account) form.account = selectedAccount.value
    if (!form.account || !mainAccountOptions.value.some((a) => (a.account || a.name) === form.account)) {
      const first = mainAccountOptions.value.find((a) => a.qianchuan_logged_in) || mainAccountOptions.value[0]
      form.account = first ? (first.account || first.name || '') : ''
    }
    await loadTasks()
    if (tasks.value.length) await selectTask(tasks.value[0].id)
  } catch (e) {
    err.value = e.message
  }
  timer = setInterval(async () => {
    if (!current.value || auto.running) return
    const wasRunning = lastRunning
    await refreshDetail()
    lastRunning = !!job.value.running
    // 后台任务刚结束：自动拉取回传素材与商品全流程，免去手动刷新
    if (wasRunning && !lastRunning) {
      await Promise.all([refreshMaterials(), refreshProductFlows()])
    }
  }, 2500)
})

onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
})
</script>

<template>
  <div class="page">
    <PageHeader
      title="任务中心"
      subtitle="三步完成：① 爬取数据 ② 下载视频 ③ 回传千川。默认只看关键结果，需要细节时切换「专业明细」。"
      icon="workflow"
    >
      <template #actions>
        <button class="btn" :disabled="busy || auto.running" @click="refreshAll"><Icon name="refresh" :size="15" />刷新</button>
        <button class="btn ghost" @click="togglePro">
          <Icon :name="proMode ? 'eye' : 'settings'" :size="15" />{{ proMode ? '简洁模式' : '专业明细' }}
        </button>
        <button v-if="proMode" class="btn" :disabled="!current" @click="openResult"><Icon name="chart" :size="15" />查看结果</button>
        <button v-if="proMode" class="btn" :disabled="!current" @click="openVideos"><Icon name="video" :size="15" />视频库</button>
      </template>
    </PageHeader>

    <div v-if="err" class="alert error">{{ err }}</div>
    <div v-if="msg" class="alert ok">{{ msg }}</div>
    <div v-if="noMainAccount" class="alert info" style="display: block; margin-bottom: 12px">
      还没有巨量账号：请先到「账号分配」把要跑的主账号手动设为「巨量」，再回来执行任务。
      <button class="btn primary sm" style="margin-left: 10px" @click="router.push('/settings')">去账号分配</button>
    </div>

    <section class="card" style="margin-bottom: 12px">
      <div class="card-body" style="padding: 10px 16px">
        <div class="row between" style="gap: 12px; flex-wrap: wrap">
          <div class="row tight">
            <span class="pill" :class="envOk ? 'ok' : (env ? 'danger' : 'warn')">
              <Icon name="check" :size="13" />{{ envText }}
            </span>
            <span v-if="env" class="small muted">
              {{ env.current_profile || env.account || '-' }} · {{ envShop }}
              <template v-if="env.quota?.remaining !== null && env.quota?.remaining !== undefined">
                · 额度 {{ env.quota.remaining }}
              </template>
            </span>
            <span v-else class="small muted">执行前会自动检查账号和登录状态，一般无需手动操作</span>
          </div>
          <div class="row tight">
            <button v-if="proMode" class="btn sm" :disabled="envBusy || auto.running || running" @click="verifyEnv()">
              <Icon name="shield" :size="14" />{{ envBusy ? '验证中…' : '验证当前账号' }}
            </button>
            <button class="btn ghost sm" :disabled="envBusy || auto.running || running" @click="verifyAll">
              <Icon name="users" :size="14" />{{ proMode ? '验证全部账号' : '检查账号和登录' }}
            </button>
          </div>
        </div>
        <details v-if="proMode && envAll?.results?.length" style="margin-top: 8px">
          <summary class="small muted">全部账号验证结果（{{ envAll.results.length }} 个）</summary>
          <div class="table-wrap medium" style="margin-top: 8px">
            <table>
              <thead><tr><th>Profile</th><th>千川</th><th>罗盘登录</th><th class="num">额度</th><th>结果</th></tr></thead>
              <tbody>
                <tr v-for="r in envAll.results" :key="r.profile">
                  <td class="mono">{{ r.profile }}</td>
                  <td><StatusPill :value="r.qianchuan?.ok ? 'done' : 'failed'" /></td>
                  <td class="small">{{ r.compass?.shop_name || r.compass?.shop_id || '-' }}</td>
                  <td class="num">{{ r.quota?.remaining ?? '-' }}</td>
                  <td class="small muted">{{ r.error || (r.ok ? '可用' : (r.download_ok ? '仅可下载' : '未通过')) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </details>
        <details v-if="proMode && env && env.checks?.length" style="margin-top: 8px">
          <summary class="small muted">验证详情（{{ env.checks.length }} 项）</summary>
          <div class="list" style="margin-top: 8px">
            <div v-for="c in env.checks" :key="c.name" class="list-row" style="padding: 6px 0">
              <span class="pill" :class="c.ok ? 'ok' : 'danger'">{{ c.ok ? '通过' : '未通过' }}</span>
              <div class="grow small">{{ c.name }}：{{ c.detail }}</div>
            </div>
          </div>
          <div v-if="env.errors?.length" class="faint small" style="margin-top: 6px">{{ env.errors.join('；') }}</div>
        </details>
      </div>
    </section>

    <section class="card console-card">
      <div class="card-head console-head">
        <div class="console-title">
          <div class="card-title">
            <Icon name="layers" :size="16" />
            <span v-if="current" class="mono">{{ current }}</span>
            <span v-else>任务控制台</span>
            <StatusPill v-if="current" :value="task.status || 'pending'" />
            <span v-if="running" class="pill info"><span class="spinner"></span>{{ job.stage || '执行中' }}</span>
          </div>
          <div v-if="current" class="card-sub">业务日期 {{ fmtDate(task.date) }} · 商品 {{ uniqueProducts }} 个 · 视频 {{ videoTotal }} 个</div>
          <div v-else class="card-sub">先选择业务日期和账号，再点下面的步骤开始</div>
        </div>
        <div class="card-actions">
          <span v-if="proMode && current" class="pill muted">数据来源：/api/tasks/{{ current }}</span>
          <button v-if="auto.running" class="btn danger sm" @click="cancelAuto"><Icon name="close" :size="14" />取消等待</button>
          <button class="btn primary" :disabled="auto.running || busy || running || noMainAccount" @click="runAll">
            <Icon name="spark" :size="15" />{{ auto.running ? '执行中…' : '一键跑完' }}
          </button>
        </div>
      </div>
      <div class="card-body">
        <div class="console-form">
          <div class="field">
            <label>业务日期</label>
            <input v-model="form.date" type="date" />
          </div>
          <div class="field">
            <label>巨量账号（取数 / 回传）</label>
            <select :value="form.account" :disabled="!mainAccountOptions.length" @change="onAccountChange">
              <option v-if="!mainAccountOptions.length" value="">请先到「账号分配」设置巨量账号</option>
              <option v-for="a in mainAccountOptions" :key="a.account || a.name" :value="a.account || a.name">
                {{ a.account_kind_label ? `[${a.account_kind_label}] ` : '' }}{{ a.display_name || a.account || a.name }}{{ a.shop_name ? ` · ${a.shop_name}` : '' }}
              </option>
            </select>
          </div>
          <div class="field">
            <label>当前任务</label>
            <select v-model="current" @change="selectTask(current)">
              <option value="">请选择任务</option>
              <option v-for="t in taskOptions" :key="t.id" :value="t.id">
                {{ t.id }} · {{ fmtDate(t.date) }} · {{ t.status }}
              </option>
            </select>
          </div>
        </div>

        <div class="run-grid">
          <button class="run-tile" :class="{ done: products.length && compassCards.length }" :disabled="auto.running || busy || running || noMainAccount" @click="runFetch">
            <span class="run-icon tone-cyan"><Icon name="database" :size="20" /></span>
            <span class="run-body">
              <span class="run-title">① 爬取数据</span>
              <span class="run-desc">获取出单商品和商品卡数据</span>
              <span class="run-meta">{{ uniqueProducts }} 个商品 · {{ compassCards.length }} 条商品卡</span>
            </span>
          </button>
          <button class="run-tile" :class="{ done: videoTotal > 0 }" :disabled="!canDownload" @click="runDownload">
            <span class="run-icon tone-green"><Icon name="download" :size="20" /></span>
            <span class="run-body">
              <span class="run-title">② 下载视频</span>
              <span class="run-desc">下载商品关联短视频，已下载的自动跳过</span>
              <span class="run-meta">{{ videoTotal }} 个视频 · {{ fmtBytes(videoBytes) }}</span>
            </span>
          </button>
          <button class="run-tile" :class="{ done: uploadedTotal > 0 }" :disabled="!canUpload || noMainAccount" @click="requestUpload">
            <span class="run-icon tone-amber"><Icon name="upload" :size="20" /></span>
            <span class="run-body">
              <span class="run-title">③ 回传千川</span>
              <span class="run-desc">{{ upload.dry_run ? '演练模式（不提交）' : '上传视频到对应计划，已上传的自动跳过' }}</span>
              <span class="run-meta">已上传 {{ uploadedTotal }} 条<template v-if="proMode"> · {{ rejectedTotal }} 条规格不符 · {{ failedTotal }} 条失败</template></span>
            </span>
          </button>
        </div>

        <div v-if="proMode" class="row tight" style="margin-top: 8px">
          <button class="btn sm" :disabled="!canDownload" @click="runDownloadShards">
            <Icon name="layers" :size="14" />多标签并行下载
          </button>
          <span class="muted small">复用单 Chrome 各 profile 已登录罗盘的标签并行下载（罗盘仅作下载工具，不分店铺）；通道内串行，通道间额度叠加</span>
        </div>

        <div class="run-hint">
          <span class="muted small"><Icon name="info" :size="13" />不确定怎么操作？直接点右上角「一键跑完」：系统自动爬取并下载视频，回传前会再确认。</span>
          <span v-if="current" class="pill info">下一步：{{ nextHint }}</span>
        </div>

        <div v-if="auto.running || auto.step" class="auto-status">
          <span class="spinner"></span>
          <span class="small">当前阶段：{{ auto.step || '准备中' }}</span>
        </div>

        <details v-if="auto.log.length" class="auto-log">
          <summary class="small muted">执行日志（最近 {{ Math.min(auto.log.length, 10) }} 条）</summary>
          <div v-for="(l, i) in auto.log.slice(-10)" :key="i" class="auto-log-row">
            <span class="mono">{{ l.time }}</span>
            <span>{{ l.text }}</span>
          </div>
        </details>

        <div v-if="current" class="progress-panel">
          <div class="row between">
            <span class="muted small">任务进度</span>
            <span class="small">{{ task.done || 0 }}/{{ task.total || 0 }} 商品 · {{ progress }}%</span>
          </div>
          <div class="progress" style="margin-top: 8px"><div :style="{ width: progress + '%' }"></div></div>
          <div class="row between" style="margin-top: 10px; align-items: flex-start">
            <span class="muted small" style="line-height: 1.7; max-width: 70%">{{ job.message || task.message || '等待操作…' }}</span>
            <div class="row tight">
              <StatusPill :value="task.status || 'pending'" />
              <span v-if="job.account" class="pill">账号 {{ job.account }}</span>
            </div>
          </div>
          <details v-if="proMode && job.progress" style="margin-top: 10px">
            <summary class="small muted">运行明细</summary>
            <pre class="mono progress-json">{{ JSON.stringify(job.progress, null, 2) }}</pre>
          </details>
          <div v-if="proMode && (shardChannels.length || pendingTargets.length)" class="stack" style="margin-top: 12px; gap: 8px">
            <div class="row between">
              <span class="muted small">多标签并行下载通道</span>
              <span class="pill info">{{ shardChannels.length }} 个通道</span>
            </div>
            <div v-if="shardChannels.length" class="table-wrap">
              <table>
                <thead>
                  <tr><th>下载通道（罗盘登录）</th><th class="num">分配目标</th><th class="num">完成</th><th class="num">视频</th><th class="num">剩余额度</th><th>状态</th></tr>
                </thead>
                <tbody>
                  <tr v-for="(ch, i) in shardChannels" :key="ch.tab_id || ch.quota_key || i">
                    <td>{{ ch.shop_name || ch.shop_id || '未识别罗盘' }}</td>
                    <td class="num">{{ ch.targets ?? '-' }}</td>
                    <td class="num">{{ ch.done ?? 0 }}</td>
                    <td class="num">{{ ch.videos ?? 0 }}</td>
                    <td class="num">{{ ch.remaining ?? ch.remaining_after ?? ch.quota?.last_remaining ?? ch.remaining_before ?? '-' }}</td>
                    <td>
                      <span v-if="ch.error" class="pill danger">{{ ch.error }}</span>
                      <span v-else-if="ch.skipped_reason" class="pill warn">{{ ch.skipped_reason }}</span>
                      <span v-else-if="ch.usable === false" class="pill warn">{{ ch.reason || '不可用' }}</span>
                      <span v-else class="pill ok">已参与</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="pendingTargets.length" class="muted small">
              待续传目标 {{ pendingTargets.length }} 个：<span class="mono">{{ pendingTargets.slice(0, 8).map((t) => t.product_id || t.productId || '-').join('、') }}</span><span v-if="pendingTargets.length > 8"> 等</span>（额度恢复后再次点击「多标签并行下载」续下）
            </div>
          </div>
        </div>

        <details v-if="current" class="advanced-settings">
          <summary><Icon name="settings" :size="15" />高级设置（下载日期范围 / 每商品数量 / 下载位置 / 回传批次）</summary>
          <div class="advanced-body">
            <div class="form-row" style="align-items: flex-end">
              <div class="field" style="min-width: 130px">
                <label>下载起始日</label>
                <input v-model="download.date_from" type="date" />
              </div>
              <div class="field" style="min-width: 130px">
                <label>下载结束日</label>
                <input v-model="download.date_to" type="date" />
              </div>
              <div class="field" style="flex: 0 0 auto">
                <label>快捷日期</label>
                <div class="row tight">
                  <button class="btn ghost sm" type="button" @click="setDownloadRange(1)">昨天</button>
                  <button class="btn ghost sm" type="button" @click="setDownloadRange(7)">近7天</button>
                </div>
              </div>
              <div class="field" style="min-width: 190px">
                <label>下载启动账号（罗盘，可自动切换）</label>
                <select v-model="download.account">
                  <option value="">自动：优先罗盘账号并自动切换</option>
                  <option v-for="a in compassAccountOptions" :key="'dl-' + (a.account || a.name)" :value="a.account || a.name">
                    {{ a.account_kind_label ? `[${a.account_kind_label}] ` : '' }}{{ a.display_name || a.account || a.name }}{{ a.shop_name ? ` · ${a.shop_name}` : '' }}
                  </option>
                </select>
              </div>
              <div class="field grow" style="min-width: 260px">
                <label>下载文件夹（留空=默认 files/任务ID）</label>
                <div class="row tight">
                  <input v-model="download.dir" class="input grow" placeholder="例如 D:\\巨量下载" />
                  <button class="btn sm" type="button" :disabled="folderBusy" @click="pickFolder">
                    <Icon name="folder" :size="14" />{{ folderBusy ? '选择中…' : '选择' }}
                  </button>
                </div>
              </div>
            </div>
            <div class="mini-grid">
              <div class="field"><label>每商品数量（0=全部返回数据）</label><input v-model="download.per_product" type="number" min="0" max="100" /></div>
              <div class="field"><label>回传批次上限（≤{{ uploadMax }}）</label><input v-model="upload.limit" type="number" min="1" :max="uploadMax" /></div>
            </div>
            <label class="check"><input v-model="upload.dry_run" type="checkbox" />仅演练（dry-run，不写入千川）</label>
            <label class="check"><input v-model="upload.auto_batch" type="checkbox" />自动分批处理全部剩余商品（每批最多上方上限，失败不阻塞下批）</label>
            <details class="picker">
              <summary>
                下载商品范围
                <span class="faint">{{ selectedProducts.length ? `已选 ${selectedProducts.length}/${productList.length}` : '全部商品' }}</span>
              </summary>
              <div class="picker-tools">
                <button class="btn ghost sm" type="button" @click.prevent="selectedProducts = productList.map((p) => p.product_id)">全选</button>
                <button class="btn ghost sm" type="button" @click.prevent="selectedProducts = []">清空</button>
              </div>
              <div v-if="productList.length" class="picker-list">
                <label v-for="p in productList" :key="p.product_id" class="picker-item">
                  <input v-model="selectedProducts" type="checkbox" :value="p.product_id" />
                  <span class="grow">{{ p.name }}</span>
                  <span class="mono">{{ p.product_id }}</span>
                </label>
              </div>
              <div v-else class="faint small">暂无商品，先完成取数</div>
            </details>
            <div class="muted small">回传目标为商品对应计划的「素材」（docx 流程）；真实写入需要确认，dry-run 仅识别不提交。</div>
          </div>
        </details>
      </div>
    </section>

    <!-- 简洁模式：只展示关键结果与下一步提示，明细收进「专业明细」 -->
    <section v-if="current && !proMode" class="card simple-summary" style="margin-top: 16px">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="chart" :size="16" />处理结果</div>
          <div class="card-sub">已成功的视频不会重复下载或回传，可以放心多次执行</div>
        </div>
        <div class="card-actions">
          <button class="btn sm" :disabled="flowLoading" @click="refreshAll"><Icon name="refresh" :size="14" />{{ flowLoading ? '刷新中…' : '刷新结果' }}</button>
          <button class="btn ghost sm" @click="togglePro"><Icon name="settings" :size="14" />查看专业明细</button>
        </div>
      </div>
      <div class="card-body">
        <div class="simple-stats">
          <div class="simple-stat">
            <div class="simple-stat-label">商品</div>
            <div class="simple-stat-value">{{ uniqueProducts }}</div>
            <div class="simple-stat-hint">{{ productFlows.length ? '已生成商品流程' : '尚未取数' }}</div>
          </div>
          <div class="simple-stat">
            <div class="simple-stat-label">已下载视频</div>
            <div class="simple-stat-value">{{ videoTotal }}</div>
            <div class="simple-stat-hint">{{ fmtBytes(videoBytes) }}</div>
          </div>
          <div class="simple-stat">
            <div class="simple-stat-label">已回传</div>
            <div class="simple-stat-value">{{ uploadedTotal }}</div>
            <div class="simple-stat-hint">计划不可用/授权失效跳过 {{ flowSummary.skipped }} 条</div>
          </div>
          <div class="simple-stat" :class="{ warn: needFixCount > 0 }">
            <div class="simple-stat-label">需要处理</div>
            <div class="simple-stat-value">{{ needFixCount }}</div>
            <div class="simple-stat-hint">规格不符 {{ rejectedTotal }} · 失败 {{ failedTotal }}</div>
          </div>
          <div class="simple-stat">
            <div class="simple-stat-label">待回传</div>
            <div class="simple-stat-value">{{ flowSummary.pendingUpload }}</div>
            <div class="simple-stat-hint">可点击上方「③ 回传千川」</div>
          </div>
        </div>

        <div v-if="uploadJob && (uploadRunning || uploadPct > 0)" class="simple-upload">
          <div class="row between">
            <span class="small muted">回传进度</span>
            <span class="small">{{ uploadJob.done_plans || 0 }}/{{ uploadJob.total_plans || 0 }} 个计划 · {{ uploadPct }}%</span>
          </div>
          <div class="progress" style="margin-top: 6px"><div :style="{ width: uploadPct + '%' }"></div></div>
          <div v-if="uploadJob.current" class="muted small" style="margin-top: 6px">
            正在处理计划 {{ uploadJob.current.ad_id || '-' }}（{{ uploadJob.current.status || '处理中' }}）
          </div>
        </div>

        <div v-if="failedTotal > 0 || Number(uploadSummary?.failed || 0) > 0" class="simple-actions">
          <span class="small" style="color: var(--amber)">有 {{ failedTotal || uploadSummary?.failed }} 条视频回传失败，可以重试失败项，或切换到专业明细查看原因。</span>
          <button class="btn danger sm" :disabled="running || auto.running || busy" @click="requestRetryFailed">
            <Icon name="refresh" :size="14" />重试失败项（{{ failedTotal || uploadSummary?.failed }}）
          </button>
        </div>

        <div v-if="!flowLoading && !products.length" class="alert info" style="display: block; margin-top: 12px">
          还没有数据。先在上方选好业务日期和账号，点击「① 爬取数据」开始。
        </div>
        <div v-else-if="productFlows.length && !videoTotal" class="alert info" style="display: block; margin-top: 12px">
          已获取 {{ uniqueProducts }} 个商品，但还没有下载视频。点击上方「② 下载视频」开始；若所选日期没有可下载视频，可在「高级设置」里更换日期。
        </div>
        <div v-else-if="productFlows.length && videoTotal && !uploadedTotal" class="alert info" style="display: block; margin-top: 12px">
          已下载 {{ videoTotal }} 个视频，下一步点击上方「③ 回传千川」把视频上传到对应计划。
        </div>
        <div v-else-if="flowSummary.videos && !flowSummary.pendingUpload && flowSummary.uploaded + flowSummary.skipped >= flowSummary.videos" class="alert ok" style="display: block; margin-top: 12px">
          当前任务的视频已全部处理完成（已上传或已存在），无需重复操作。
        </div>

        <div class="row tight" style="margin-top: 12px; flex-wrap: wrap">
          <span class="small muted">想看每个商品、每个子账号的明细和全部视频？</span>
          <button class="btn ghost sm" @click="togglePro"><Icon name="eye" :size="14" />切换到专业明细</button>
          <button class="btn ghost sm" @click="openVideos"><Icon name="video" :size="14" />打开视频库</button>
        </div>
      </div>
    </section>

    <section v-if="proMode && current" class="card" style="margin-top: 16px">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="box" :size="16" />商品全流程</div>
          <div class="card-sub">
            共 {{ productFlows.length }} 个商品 · {{ flowVideoTotal }} 个视频；每个商品ID完整展示 千川取数 → 商品卡 → 下载 → 回传，展开可查看并预览该商品全部视频
          </div>
          <div class="row tight" style="margin-top: 6px; flex-wrap: wrap">
            <span class="pill info">已下载 {{ flowSummary.videos }}</span>
            <span class="pill ok">已上传 {{ flowSummary.uploaded }}</span>
            <span class="pill info">计划不可用跳过 {{ flowSummary.skipped }}</span>
            <span v-if="flowSummary.rejected" class="pill danger">规格不符 {{ flowSummary.rejected }}</span>
            <span v-if="flowSummary.failed" class="pill danger">失败 {{ flowSummary.failed }}</span>
            <span v-if="flowSummary.downloadIssues" class="pill warn">下载异常/不支持 {{ flowSummary.downloadIssues }}</span>
            <span class="pill" :class="flowSummary.pendingUpload ? 'warn' : 'muted'">待回传 {{ flowSummary.pendingUpload }}</span>
            <span class="small muted">状态机制：已下载成功 / 已上传 / 计划不可用跳过的数据再次执行时自动跳过，不重复处理；计划素材已存在仍会真实上传</span>
          </div>
        </div>
        <div class="card-actions">
          <input v-model="flowSearch" class="input" style="width: 210px" placeholder="商品ID / 商品名 / 账号" />
          <button class="btn ghost sm" :disabled="flowLoading" @click="refreshProductFlows">
            <Icon name="refresh" :size="14" />{{ flowLoading ? '加载中…' : '刷新全流程' }}
          </button>
          <span class="pill">{{ filteredFlows.length }}/{{ productFlows.length }} 个商品</span>
        </div>
      </div>
      <div class="table-wrap tall">
        <table>
          <thead>
            <tr>
              <th>商品ID</th>
              <th>账号（子账号）</th>
              <th class="num">取数订单 / 消耗</th>
              <th>商品卡</th>
              <th>下载</th>
              <th>回传</th>
              <th>全流程</th>
              <th class="num">视频</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="f in filteredFlows" :key="'flow-' + f.product_id">
              <tr style="cursor: pointer" :class="{ selected: flowExpandedRow(f.product_id) }" @click="toggleFlow(f.product_id)">
                <td>
                  <div class="row tight">
                    <Icon :name="flowExpandedRow(f.product_id) ? 'chevronDown' : 'chevronRight'" :size="14" />
                    <div>
                      <div class="cell-strong">{{ f.product_name || '未命名商品' }}</div>
                      <div class="cell-sub mono">{{ f.product_id }}</div>
                    </div>
                  </div>
                </td>
                <td>
                  <div v-for="a in f.accounts" :key="(a.advertiser_id || '') + '|' + f.product_id" class="cell-sub">
                    <span class="mono">{{ a.advertiser_id || '未归属' }}</span>
                    <span v-if="a.advertiser_name"> · {{ a.advertiser_name }}</span>
                    <span v-if="a.plan_count"> · {{ a.plan_count }} 计划</span>
                  </div>
                  <span v-if="!f.accounts.length" class="faint small">-</span>
                </td>
                <td class="num">
                  {{ fmtInt(f.fetch.orders) }}
                  <div class="cell-sub">消耗 {{ fmtNum(f.fetch.cost) }} · GMV {{ fmtNum(f.fetch.gmv) }}</div>
                </td>
                <td>
                  <template v-if="f.compass">
                    <div class="cell-strong">成交 {{ fmtInt(f.compass.pay_cnt) }}</div>
                    <div class="cell-sub">金额 {{ fmtNum(f.compass.pay_amt) }} · 曝光 {{ fmtInt(f.compass.show_ucnt) }}</div>
                  </template>
                  <span v-else class="pill muted">未执行/无数据</span>
                </td>
                <td>
                  <span class="pill" :class="flowPillClass(f.download.status)">{{ flowLabel(f.download.status) }}</span>
                  <div class="cell-sub">{{ f.download.video_count }} 个视频 · {{ fmtBytes(f.download.video_bytes) }}<template v-if="f.download.video_count"> · 已成功不再重复下载</template></div>
                  <div v-if="f.download.not_found" class="cell-sub" style="color: var(--amber)">未搜索到可下载视频</div>
                  <div v-if="f.download.rank_category" class="cell-sub" style="color: var(--accent)">来源类目：{{ f.download.rank_category }}</div>
                  <div v-else-if="(f.download.categories_checked || []).length" class="cell-sub faint" :title="(f.download.categories_checked || []).join('、')">已查类目：{{ (f.download.categories_checked || []).join('、') }}</div>
                  <div v-if="f.download.issues_count" class="cell-sub" style="color: var(--amber)">不支持/下载异常 {{ f.download.issues_count }} 条 · 见展开详情</div>
                  <div v-if="f.download.message" class="cell-sub faint" :title="f.download.message">{{ String(f.download.message).slice(0, 36) }}</div>
                </td>
                <td>
                  <span class="pill" :class="flowPillClass(f.upload.status)">{{ flowLabel(f.upload.status) }}</span>
                  <div class="cell-sub">已传 {{ f.upload.uploaded }} · 跳过 {{ f.upload.skipped }}<template v-if="f.upload.rejected_spec"> · 规格不符 {{ f.upload.rejected_spec }}</template> · 失败 {{ f.upload.failed }} · 待传 {{ f.upload.pending + f.upload.planned }}<span v-if="f.upload.issues_count"> · 异常记录 {{ f.upload.issues_count }}</span></div>
                  <div v-if="f.upload.video_total && f.upload.uploaded + f.upload.skipped >= f.upload.video_total && !f.upload.failed && !f.upload.rejected_spec" class="cell-sub faint">已全部成功，不再重复处理</div>
                </td>
                <td>
                  <div class="row tight" style="gap: 4px; flex-wrap: wrap">
                    <span class="pill" :class="flowPillClass(f.stages.fetch)">取数</span>
                    <span class="faint">→</span>
                    <span class="pill" :class="flowPillClass(f.stages.compass)">商品卡</span>
                    <span class="faint">→</span>
                    <span class="pill" :class="flowPillClass(f.stages.download)">下载</span>
                    <span class="faint">→</span>
                    <span class="pill" :class="flowPillClass(f.stages.upload)">回传</span>
                  </div>
                </td>
                <td class="num">{{ f.videos.length }}</td>
              </tr>
              <tr v-if="flowExpandedRow(f.product_id)">
                <td colspan="8" style="padding: 12px 18px 18px 40px">
                  <div class="stack">
                    <div v-if="f.accounts.length" class="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>子账号</th><th>账号名</th><th class="num">订单</th><th class="num">消耗</th>
                            <th class="num">成交额</th><th class="num">计划 / 有单计划</th>
                            <th class="num">视频</th><th class="num">已回传视频</th>
                          </tr>
                        </thead>
                        <tbody>
                          <tr v-for="a in f.accounts" :key="'acc-' + f.product_id + '-' + (a.advertiser_id || '')">
                            <td class="mono">{{ a.advertiser_id || '未归属' }}</td>
                            <td>{{ a.advertiser_name || a.account || '-' }}</td>
                            <td class="num">{{ fmtInt(a.orders) }}</td>
                            <td class="num">{{ fmtNum(a.cost) }}</td>
                            <td class="num">{{ fmtNum(a.gmv) }}</td>
                            <td class="num">{{ a.plan_count }} / {{ a.with_orders_plan_count }}</td>
                            <td class="num">{{ a.video_count }}</td>
                            <td class="num">{{ a.uploaded_video_count }}</td>
                          </tr>
                        </tbody>
                      </table>
                    </div>
                    <div class="row tight">
                      <span class="pill info">全部视频 {{ f.videos.length }} 个</span>
                      <span v-if="f.download.expected_videos" class="pill">榜单预期 {{ f.download.expected_videos }}</span>
                      <span v-if="f.download.missing_videos" class="pill warn">缺失 {{ f.download.missing_videos }}</span>
                      <span v-if="f.download.rank_category" class="pill info">来源类目：{{ f.download.rank_category }}</span>
                      <span v-else-if="(f.download.categories_checked || []).length" class="pill">已查类目：{{ (f.download.categories_checked || []).join('、') }}</span>
                      <span v-if="f.download.message" class="small muted">{{ f.download.message }}</span>
                      <span v-if="f.upload.message" class="small muted">{{ f.upload.message }}</span>
                    </div>
                    <div v-if="f.download.not_found" class="alert info" style="display: block">
                      <div class="cell-strong">未搜索到可下载视频</div>
                      <div class="small" style="margin-top: 4px">
                        罗盘短视频榜未返回该商品ID的视频（状态：{{ flowLabel(f.download.status) }}）。
                        <template v-if="(f.download.categories_checked || []).length">已检查类目：{{ (f.download.categories_checked || []).join('、') }}。</template>
                        <template v-if="f.download.message">原因：{{ f.download.message }}</template>
                      </div>
                    </div>
                    <div v-if="f.download.issues?.length" class="alert info" style="display: block">
                      <div class="cell-strong">下载异常/不支持记录（{{ f.download.issues.length }} 条，便于追溯）</div>
                      <div v-for="(it, i) in f.download.issues" :key="'dissue-' + f.product_id + '-' + i" class="small" style="margin-top: 4px">
                        <span class="pill" :class="flowPillClass(it.status)">{{ flowLabel(it.status) }}</span>
                        <span v-if="it.video_id"> · 视频 <span class="mono">{{ it.video_id }}</span></span>
                        <span v-if="it.author"> · {{ it.author }}</span>
                        <span> · {{ it.message || '-' }}</span>
                      </div>
                    </div>
                    <div v-if="f.upload.issues?.length" class="alert info" style="display: block">
                      <div class="cell-strong">未找到/未成功回传记录（{{ f.upload.issues.length }} 条，便于追溯）</div>
                      <div v-for="(it, i) in f.upload.issues" :key="'issue-' + f.product_id + '-' + i" class="small" style="margin-top: 4px">
                        <span class="mono">{{ it.advertiser_id || '未归属子账号' }}</span>
                        <span v-if="it.advertiser_name">（{{ it.advertiser_name }}）</span>
                        <span v-if="it.ad_id"> · 计划 <span class="mono">{{ it.ad_id }}</span></span>
                        <span v-if="it.video_id"> · 视频 <span class="mono">{{ it.video_id }}</span></span>
                        <span> · {{ flowLabel(it.status) }} · {{ it.message || '-' }}</span>
                      </div>
                    </div>
                    <div v-if="f.videos.length" class="video-grid">
                      <article v-for="(v, idx) in f.videos" :key="v.id" class="video-card">
                        <div class="video-thumb" @click="openFlowPreview(f, v)">
                          <video
                            v-if="v.file_exists"
                            :src="flowVideoUrl(v)"
                            muted
                            loop
                            playsinline
                            :preload="idx < 6 ? 'metadata' : 'none'"
                            @mouseenter="hoverPlay"
                            @mouseleave="hoverPause"
                          ></video>
                          <div v-else class="faint small" style="padding: 18px">文件不存在</div>
                          <span class="acct">{{ v.advertiser_name || v.advertiser_id || v.account || '未知账号' }}</span>
                          <span class="play-badge"><Icon name="play" :size="20" /></span>
                          <span class="dur">{{ fmtDuration(v.duration) }}</span>
                        </div>
                        <div class="video-body">
                          <div class="video-name" :title="v.author">{{ v.author || '未知作者' }}</div>
                          <div class="mono">{{ v.video_id }}</div>
                          <div class="video-meta">
                            <span>{{ fmtBytes(v.file_size) }}</span>
                            <span>播放 {{ fmtInt(v.watch_cnt) }}</span>
                          </div>
                          <div class="row tight" style="margin-top: 6px; flex-wrap: wrap">
                            <span class="pill" :class="flowPillClass(v.download_status || 'downloaded')">{{ flowLabel(v.download_status || 'downloaded') }}</span>
                            <span class="pill" :class="flowPillClass(v.upload_status)">{{ flowLabel(v.upload_status) }}</span>
                            <button class="btn ghost sm grow" :disabled="!v.file_exists" @click.stop="openFlowPreview(f, v)">
                              <Icon name="eye" :size="14" />预览
                            </button>
                          </div>
                          <div v-if="v.upload_message && ['rejected_spec', 'failed'].includes(v.upload_status)" class="cell-sub" style="margin-top: 4px; color: var(--red)" :title="v.upload_message">
                            {{ String(v.upload_message).slice(0, 60) }}
                          </div>
                          <div v-else-if="v.upload_status === 'skipped_already_present' && (String(v.upload_message || '').includes('全域投放授权已失效') || String(v.upload_message || '').includes('已停止全域投放') || String(v.upload_message || '').includes('已暂停/已删除'))" class="cell-sub" style="margin-top: 4px" :title="v.upload_message">
                            {{ String(v.upload_message).slice(0, 60) }}
                          </div>
                        </div>
                      </article>
                    </div>
                    <EmptyState
                      v-else
                      icon="video"
                      :title="(f.download.status === 'no_data' || f.download.not_found) ? '该商品在所选日期未搜索到视频' : '该商品暂无视频'"
                      :hint="(f.download.status === 'no_data' || f.download.not_found)
                        ? '罗盘短视频榜未返回该商品视频数据：无视频可下载，也无视频可回传；可更换日期或罗盘账号后重新下载'
                        : (f.download.message || '尚未完成下载，可在上方执行下载')"
                    />
                  </div>
                </td>
              </tr>
            </template>
            <tr v-if="!filteredFlows.length">
              <td colspan="8">
                <EmptyState
                  icon="box"
                  :title="flowLoading ? '加载商品全流程中…' : (productFlows.length ? '当前搜索无匹配商品' : '暂无商品全流程数据')"
                  hint="完成千川取数后，每个商品ID都会在这里展示取数→商品卡→下载→回传全流程与全部视频"
                />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section v-if="proMode && current" class="card" style="margin-top: 16px">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="users" :size="16" />子账号视图</div>
          <div class="card-sub">
            计划 {{ advertiserTotals.plans }} · 视频 {{ advertiserTotals.videos }}
            · 已回传 {{ advertiserTotals.uploaded }} · 待回传 {{ advertiserTotals.pending }}
            （来源 /api/tasks/{{ current }} 的 advertisers 聚合）
          </div>
        </div>
        <div class="card-actions">
          <button class="btn ghost sm" :disabled="!advertisers.length" @click="advSort = advSort === 'plans' ? 'videos' : 'plans'">
            <Icon name="filter" :size="14" />{{ advSort === 'plans' ? '按计划数倒序' : '按视频数倒序' }}
          </button>
          <span class="pill">{{ advertisers.length }} 个子账号</span>
        </div>
      </div>
      <div class="table-wrap medium">
        <table>
          <thead>
            <tr>
              <th>子账号</th>
              <th class="num">计划数</th><th class="num">视频数</th>
              <th class="num">已回传</th><th class="num">计划不可用跳过</th><th class="num">规格不符</th>
              <th class="num">失败</th><th class="num">待回传</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="a in advertiserRows" :key="advKey(a)">
              <tr style="cursor: pointer" :class="{ selected: advExpandedRow(advKey(a)) }" @click="toggleAdv(a)">
                <td>
                  <div class="row tight">
                    <Icon :name="advExpandedRow(advKey(a)) ? 'chevronDown' : 'chevronRight'" :size="14" />
                    <div>
                      <div class="cell-strong">{{ advLabel(a) }}</div>
                      <div class="cell-sub mono">{{ a.advertiser_id || '未归属' }} · {{ a.product_count || 0 }} 个商品</div>
                    </div>
                  </div>
                </td>
                <td class="num">{{ a.plan_count || 0 }}</td>
                <td class="num">
                  {{ a.video_count || 0 }}
                  <div class="cell-sub">{{ fmtBytes(a.video_bytes) }}</div>
                </td>
                <td class="num">{{ a.uploaded || 0 }}</td>
                <td class="num">{{ a.skipped || 0 }}</td>
                <td class="num">{{ a.rejected_spec || 0 }}</td>
                <td class="num" :style="{ color: a.failed ? 'var(--red)' : '' }">{{ a.failed || 0 }}</td>
                <td class="num">
                  <span class="pill" :class="a.pending ? 'warn' : 'muted'">{{ a.pending || 0 }}</span>
                </td>
              </tr>
              <tr v-if="advExpandedRow(advKey(a))">
                <td colspan="8" style="padding: 0 13px 12px 34px">
                  <div class="table-wrap" style="margin-top: 2px">
                    <table>
                      <thead>
                        <tr>
                          <th>商品</th><th class="num">视频数</th><th class="num">已回传</th>
                          <th class="num">计划不可用跳过</th><th class="num">规格不符</th>
                          <th class="num">失败</th><th class="num">待回传</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr v-for="p in a.products" :key="p.product_id">
                          <td>
                            <div class="cell-strong">{{ p.product_name || '未命名商品' }}</div>
                            <div class="cell-sub mono">{{ p.product_id || '-' }}</div>
                          </td>
                          <td class="num">
                            {{ p.video_count || 0 }}
                            <div class="cell-sub">{{ fmtBytes(p.video_bytes) }}</div>
                          </td>
                          <td class="num">{{ p.uploaded || 0 }}</td>
                          <td class="num">{{ p.skipped || 0 }}</td>
                          <td class="num">{{ p.rejected_spec || 0 }}</td>
                          <td class="num" :style="{ color: p.failed ? 'var(--red)' : '' }">{{ p.failed || 0 }}</td>
                          <td class="num">{{ p.pending || 0 }}</td>
                        </tr>
                        <tr v-if="!a.products.length">
                          <td colspan="7" class="faint small">该子账号下暂无商品/视频明细</td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </td>
              </tr>
            </template>
            <tr v-if="!advertiserRows.length">
              <td colspan="8"><EmptyState icon="users" title="暂无子账号数据" hint="完成千川取数后，这里按子账号展示计划数 / 视频数 / 回传状态" /></td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <div v-if="proMode && current && (uploadJob || uploadSummary || allMaterials.length)" class="split-2">
      <section class="card">
        <div class="card-head">
          <div>
            <div class="card-title"><Icon name="upload" :size="16" />回传执行</div>
            <div class="card-sub">数据来自 /api/tasks/{{ current }}/upload 的后台任务</div>
          </div>
          <div class="card-actions">
            <span v-if="uploadSummary" class="pill" :class="uploadSummary.dry_run ? 'warn' : 'ok'">
              {{ uploadSummary.dry_run ? 'dry-run' : '真实写入' }}
            </span>
            <button
              v-if="failedTotal > 0 || Number(uploadSummary?.failed || 0) > 0"
              class="btn danger sm"
              :disabled="running || auto.running || busy"
              @click="requestRetryFailed"
            >
              <Icon name="refresh" :size="14" />重试失败项（{{ failedTotal || uploadSummary?.failed }}）
            </button>
          </div>
        </div>
        <div class="card-body">
          <div v-if="uploadSummary" class="row tight" style="margin-bottom: 12px">
            <span class="pill">总计划 {{ uploadSummary.total ?? '-' }}</span>
            <span class="pill">规划 {{ uploadSummary.planned ?? '-' }}</span>
            <span class="pill" :class="uploadSummary.bound ? 'ok' : ''">绑定 {{ uploadSummary.bound ?? '-' }}</span>
            <span class="pill" :class="uploadSummary.failed ? 'danger' : ''">失败 {{ uploadSummary.failed ?? '-' }}</span>
            <span v-if="uploadSummary.remaining" class="pill warn">剩余 {{ uploadSummary.remaining }} 组</span>
          </div>

          <div v-if="uploadJob" class="stack" style="margin-bottom: 12px">
            <div class="row tight">
              <span class="pill">目标 {{ uploadJob.target || 'plan' }}</span>
              <span v-if="uploadJob.dry_run" class="pill warn">dry-run</span>
              <span class="pill">计划 {{ uploadJob.done_plans || 0 }}/{{ uploadJob.total_plans || 0 }}</span>
              <span class="pill ok">成功 {{ uploadJob.uploaded || 0 }}</span>
              <span v-if="uploadJob.skipped" class="pill info">计划不可用跳过 {{ uploadJob.skipped }}</span>
              <span v-if="uploadJob.rejected" class="pill danger">规格不符 {{ uploadJob.rejected }}</span>
              <span class="pill" :class="uploadJob.failed ? 'danger' : ''">失败 {{ uploadJob.failed || 0 }}</span>
            </div>
            <div class="progress"><div :style="{ width: uploadPct + '%' }"></div></div>
            <div v-if="uploadJob.current" class="muted small">
              当前：计划 {{ uploadJob.current.ad_id || '-' }} · 商品 {{ uploadJob.current.product_id || '-' }}
              · {{ uploadJob.current.status || '-' }} {{ uploadJob.current.message || '' }}
            </div>
          </div>

          <div v-if="advFilter" class="row tight" style="margin-bottom: 8px">
            <span class="pill info">已按子账号 {{ advFilterLabel }} 过滤明细</span>
            <button class="btn ghost sm" @click="advFilter = ''">清除筛选</button>
          </div>

          <div v-if="uploadRowsShown.length" class="table-wrap medium">
            <table>
              <thead>
                <tr><th>广告户</th><th>计划</th><th>商品</th><th>视频/文件</th><th>状态</th><th>说明</th></tr>
              </thead>
              <tbody>
                <tr v-for="(r, i) in uploadRowsShown" :key="i">
                  <td class="mono">{{ r.advertiser_id || '-' }}</td>
                  <td class="mono">{{ r.ad_id || '-' }}</td>
                  <td class="mono">{{ r.product_id || '-' }}</td>
                  <td class="mono small">{{ r.video_id || r.file || '-' }}</td>
                  <td><StatusPill :value="r.status" /></td>
                  <td class="small muted" :title="r.message || ''">{{ (r.message || '-').slice(0, 80) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState v-else-if="!uploadRows.length" icon="upload" title="暂无回传执行结果" hint="完成下载后点击「回传千川」" />
          <div v-else class="faint small">该子账号在本轮回传里没有记录，点击「清除筛选」查看全部。</div>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <div class="card-title"><Icon name="database" :size="16" />回传素材</div>
          <div class="card-actions">
            <span class="pill ok">成功 {{ uploadedTotal }}</span>
            <span class="pill" :class="failedTotal ? 'danger' : ''">失败 {{ failedTotal }}</span>
            <button class="btn ghost sm" :disabled="matBusy" @click="refreshMaterials">刷新</button>
          </div>
        </div>
        <div class="card-body">
          <div v-if="recentMaterials.length" class="list">
            <div v-for="m in recentMaterials" :key="m.id" class="list-row">
              <span class="avatar"><Icon name="video" :size="16" /></span>
              <div class="grow">
                <div class="list-title">{{ m.name || m.file_path || '素材' }}</div>
                <div class="list-sub">计划 {{ m.ad_id || '-' }} · 商品 {{ m.product_id || '-' }}</div>
                <div v-if="m.message" class="list-sub" :title="m.message">{{ String(m.message).slice(0, 120) }}</div>
              </div>
              <StatusPill :value="m.status" />
            </div>
          </div>
          <EmptyState v-else icon="video" title="暂无回传素材" hint="回传完成后这里显示最近 12 条（成功/失败总数来自完整列表）" />
        </div>
      </section>
    </div>

    <details class="card" style="margin-top: 16px">
      <summary class="card-head" style="cursor: pointer">
        <div class="card-title"><Icon name="history" :size="16" />任务列表（{{ taskOptions.length }}）</div>
        <div class="card-actions">
          <button class="btn danger sm" :disabled="!selectedTaskIds.length || busy" @click.stop="deleteSelectedTasks">
            <Icon name="trash" :size="14" />批量删除{{ selectedTaskIds.length ? `（${selectedTaskIds.length}）` : '' }}
          </button>
          <button class="btn ghost sm" @click.stop="loadTasks">刷新</button>
        </div>
      </summary>
      <div class="table-wrap medium">
        <table>
          <thead>
            <tr>
              <th style="width: 40px"><input type="checkbox" :checked="allTasksSelected" @change="toggleAllTasks" /></th>
              <th>任务</th><th>业务日期</th><th>阶段</th><th>状态</th><th class="num">进度</th><th>消息</th><th></th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="t in taskOptions"
              :key="t.id"
              :class="{ selected: t.id === current }"
              style="cursor: pointer"
              @click="selectTask(t.id)"
            >
              <td @click.stop><input type="checkbox" :checked="selectedTaskIds.includes(t.id)" @change="toggleTask(t.id)" /></td>
              <td><span class="mono">{{ t.id }}</span></td>
              <td>{{ fmtDate(t.date) }}</td>
              <td><span class="badge">{{ t.stage || '-' }}</span></td>
              <td><StatusPill :value="t.status" /></td>
              <td class="num">{{ t.done }}/{{ t.total }}</td>
              <td class="muted small">{{ (t.message || '-').slice(0, 48) }}</td>
              <td class="num">
                <button class="btn ghost sm" @click.stop="router.push({ path: '/result', query: { task: t.id } })">结果</button>
              </td>
            </tr>
            <tr v-if="!taskOptions.length">
              <td colspan="8"><EmptyState icon="workflow" title="暂无任务" hint="点击上方「爬取数据」创建第一条任务" /></td>
            </tr>
          </tbody>
        </table>
      </div>
    </details>

    <teleport to="body">
      <div v-if="flowPreview" class="modal-backdrop" @click.self="closeFlowPreview">
        <div class="modal">
          <div class="modal-head">
            <div>
              <div class="modal-title">{{ flowPreview.video.author || '视频预览' }}</div>
              <div class="mono" style="margin-top: 3px">
                {{ flowPreview.video.video_id }} · 商品 {{ flowPreview.product.product_id }}
                · 账号 {{ flowPreview.video.advertiser_id || '-' }}
              </div>
            </div>
            <button class="icon-btn" @click="closeFlowPreview"><Icon name="close" :size="17" /></button>
          </div>
          <div class="modal-body">
            <video v-if="flowPreview.video.file_exists" :src="flowVideoUrl(flowPreview.video)" controls autoplay playsinline></video>
            <div v-else class="alert error">视频文件不存在：{{ flowPreview.video.file_path || '-' }}</div>
            <div class="video-meta" style="margin-top: 10px">
              <span class="pill">{{ fmtDuration(flowPreview.video.duration) }}</span>
              <span class="pill">{{ fmtBytes(flowPreview.video.file_size) }}</span>
              <span class="pill">播放 {{ fmtInt(flowPreview.video.watch_cnt) }}</span>
              <span class="pill" :class="flowPillClass(flowPreview.video.upload_status)">{{ flowLabel(flowPreview.video.upload_status) }}</span>
            </div>
            <div v-if="flowPreview.video.uploaded_ad_ids?.length" class="small muted" style="margin-top: 8px">
              已回传计划：{{ flowPreview.video.uploaded_ad_ids.join('、') }}
            </div>
            <div v-if="flowPreview.video.upload_message" class="small muted" style="margin-top: 4px">
              {{ flowPreview.video.upload_message }}
            </div>
          </div>
        </div>
      </div>
      <div v-if="showUploadConfirm" class="modal-backdrop" @click.self="showUploadConfirm = false">
        <div class="modal sm">
          <div class="modal-head">
            <div class="modal-title">确认回传千川</div>
            <button class="icon-btn" @click="showUploadConfirm = false"><Icon name="close" :size="17" /></button>
          </div>
          <div class="modal-body stack">
            <div class="alert info">这是写操作：将本地视频上传到对应计划的「素材」（docx 流程）。</div>
            <div class="kv"><span>任务</span><b class="mono">{{ current }}</b></div>
            <div class="kv"><span>待回传视频</span><b>{{ videoTotal }} 个</b></div>
            <div class="kv"><span>回传目标</span><b>计划素材（docx）</b></div>
            <div class="kv"><span>单批上限</span><b>{{ upload.limit }} 个组合（上限 {{ uploadMax }}）</b></div>
            <div class="kv"><span>自动分批</span><b>{{ upload.auto_batch ? '开启（循环处理全部剩余商品）' : '关闭（仅本批）' }}</b></div>
            <div class="row" style="justify-content: flex-end; margin-top: 6px">
              <button class="btn" @click="showUploadConfirm = false">取消</button>
              <button class="btn green" @click="confirmUpload"><Icon name="check" :size="15" />确认回传</button>
            </div>
          </div>
        </div>
      </div>
    </teleport>
  </div>
</template>
