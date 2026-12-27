<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import EmptyState from '../components/EmptyState.vue'
import { jget, jpost, fmtDate, fmtInt, fmtNum, fmtBytes, fmtRelative } from '../api'
import { accounts, applyQuotaPoolsToAccounts, refreshWorkspace, setSelectedAccount, status, workspaceError } from '../store'

const router = useRouter()

function ymd(d) {
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const accName = (a) => a?.account || a?.name || ''
function mainAccountLabel(name) {
  const key = String(name || '')
  if (!key) return ''
  const hit = (accounts.value || []).find((a) => accName(a) === key)
  if (!hit) return key
  // 具体执行取数/回传的那个巨量主账号：与顶部「巨量主账号」下拉选项保持一致
  // （Chrome 配置展示名/账号 key），已登录千川时附上千川用户；不能用多个主体汇总代替账号本身。
  const base = String(hit.display_name || hit.account || key)
  const user = String(hit.qianchuan_user || '').trim()
  if (user && user !== base) return `${base} · ${user}`
  return base || key
}
function mainAccountTitle(name) {
  const key = String(name || '')
  if (!key) return ''
  const hit = (accounts.value || []).find((a) => accName(a) === key)
  if (!hit) return ''
  const parts = []
  if (hit.qianchuan_user) parts.push(`千川用户：${hit.qianchuan_user}`)
  if (hit.display_name || hit.account) parts.push(`配置：${hit.display_name || hit.account}`)
  const orgs = (hit.qianchuan_orgs || []).filter((o) => o && (o.org_name || o.ebpid))
  if (orgs.length) {
    parts.push(`组织：${orgs.map((o) => `${o.org_name || ''}${o.ebpid ? `（${o.ebpid}）` : ''}${o.role ? ` ${o.role}` : ''}`).join('、')}`)
  }
  return parts.join(' · ')
}
// 每一行的主账号 = 该行子账号的直接上级千川组织（回传 SSO 按这个组织进入该子账号）
function rowParentAccountLabel(row) {
  const a = row?.account || {}
  const org = String(a.org_name || '').trim()
  const ebp = String(a.ebpid || '').trim()
  if (org) return org
  if (ebp) return ebp
  return mainAccountLabel(row?.main_account)
}
function rowParentAccountTitle(row) {
  const a = row?.account || {}
  const parts = []
  const org = String(a.org_name || '').trim()
  const ebp = String(a.ebpid || '').trim()
  if (org || ebp) {
    parts.push(`子账号上级组织：${org || '-'}${ebp ? `（${ebp}）` : ''}`)
  }
  if (a.advertiser_name || a.advertiser_id) {
    parts.push(`子账号：${a.advertiser_name || a.advertiser_id}${a.advertiser_id && a.advertiser_name ? `（${a.advertiser_id}）` : ''}`)
  }
  const parent = mainAccountLabel(row?.main_account)
  if (parent) parts.push(`巨量主账号：${parent}`)
  return parts.join(' · ')
}

const pools = ref([])
const msg = ref('')
const err = ref('')
const busy = ref(false)
const settings = ref({ upload_concurrency: 2, download_concurrency: 3 })

// ② 一键流水线：业务日期 + 人工指定的巨量主账号
const runDate = ref(ymd(new Date(Date.now() - 86400000)))
const runAccount = ref('')
// 业务日期不能晚于今天（YYYY-MM-DD）
const todayMax = ymd(new Date())
// （补跑下载/补跑回传按钮对任意日期可用，不再限定只能选过去日期）
function onRunDateChange() {
  if (!runDate.value) return
  if (runDate.value > todayMax) {
    runDate.value = todayMax
    err.value = '业务日期不能晚于今天，已自动调整为今天'
    msg.value = ''
  }
}

// 流水线运行状态：取数 → 下载视频 → 回传千川（回传前确认）
const pipeline = reactive({
  running: false,
  stage: '',
  message: '',
  taskId: '',
  awaitUpload: false,
  steps: { fetch: 'idle', download: 'idle', upload: 'idle' },
})
// 刷新后恢复流水线状态：本地快照 + 后端 job 状态共同恢复
const PIPELINE_KEY = 'jl.pipeline_state'
let resumeTimer = null
let quotaTimer = null
let quotaPolling = false
let restoringPipeline = false

function persistPipeline() {
  if (!pipeline.taskId) return
  const idle = !pipeline.stage && !pipeline.message && !pipeline.awaitUpload
    && Object.values(pipeline.steps).every((s) => s === 'idle')
  if (idle) return
  try {
    localStorage.setItem(PIPELINE_KEY, JSON.stringify({
      taskId: pipeline.taskId,
      stage: pipeline.stage,
      message: pipeline.message,
      awaitUpload: pipeline.awaitUpload,
      steps: { ...pipeline.steps },
      savedAt: Date.now(),
    }))
  } catch { /* 本地存储不可用时忽略 */ }
}

function readSnapshot() {
  try {
    const raw = localStorage.getItem(PIPELINE_KEY)
    if (!raw) return null
    const s = JSON.parse(raw)
    return s && s.taskId ? s : null
  } catch {
    return null
  }
}

watch(pipeline, () => {
  if (!restoringPipeline) persistPipeline()
}, { deep: true })

// 根据任务/下载/回传数据推导当前流水线阶段（切换任务或没有本地快照时使用）
function derivePipelineFromTask() {
  const t = detail.value?.task || {}
  const j = detail.value?.job || {}
  const hasProducts = (detail.value?.products || []).length > 0 || flows.value.length > 0
  const dls = detail.value?.downloads || []
  const taskStage = String(t.stage || '')
  const downloadDone = ['download_done', 'compass_done', 'upload_done'].includes(taskStage)
    || dls.some((d) => ['done', 'no_data', 'skipped', 'partial', 'failed'].includes(String(d.status || '')))
  const pendingCnt = Number(stat.value.pending) || 0
  const uploaded = stat.value.uploaded
  const issueCnt = (Number(stat.value.failed) || 0) + (Number(stat.value.rejected) || 0)
  const uploadDone = (taskStage === 'upload_done' && pendingCnt === 0 && issueCnt === 0)
    || (downloadDone && pendingCnt === 0 && issueCnt === 0 && uploaded > 0)
  if (taskStage === 'upload_done' && !j.running && pendingCnt === 0 && issueCnt === 0) {
    restoringPipeline = true
    pipeline.steps = { fetch: 'done', download: 'done', upload: 'done' }
    pipeline.awaitUpload = false
    pipeline.stage = 'done'
    pipeline.message = t.message || j.message || '全部流程完成'
    restoringPipeline = false
    return
  }
  const unfinishedDl = dls.some((d) => ['running', 'pending'].includes(String(d.status || '')))
  if (!j.running && !j.stage && unfinishedDl) {
    restoringPipeline = true
    pipeline.steps = { fetch: 'done', download: 'failed', upload: 'idle' }
    pipeline.awaitUpload = false
    pipeline.stage = 'download'
    pipeline.message = '上次下载任务未正常结束（后端可能已重启）；请点击「一键开始」补跑，已完成部分会自动跳过'
    restoringPipeline = false
    return
  }
  restoringPipeline = true
  pipeline.steps = {
    fetch: hasProducts || downloadDone ? 'done' : 'idle',
    download: downloadDone ? 'done' : 'idle',
    upload: uploadDone ? 'done' : 'idle',
  }
  pipeline.awaitUpload = false
  if (downloadDone && stat.value.downloaded > 0 && pendingCnt > 0 && !uploadDone) {
    pipeline.stage = 'confirm'
    pipeline.awaitUpload = true
    pipeline.steps.upload = 'idle'
    pipeline.message = `已下载 ${stat.value.downloaded} 个视频，点击「一键补跑」开始回传千川`
  } else if (downloadDone && stat.value.downloaded > 0) {
    pipeline.stage = 'downloaded'
    pipeline.message = t.message || j.message || `已下载 ${stat.value.downloaded} 个视频`
  } else if (downloadDone) {
    pipeline.stage = 'done'
    pipeline.message = t.message || j.message || '未搜索到可下载视频，已跳过'
  } else if (taskStage || j.stage) {
    pipeline.stage = taskStage || String(j.stage || '')
    pipeline.message = t.message || j.message || ''
  } else {
    pipeline.stage = ''
    pipeline.message = ''
  }
  restoringPipeline = false
}

function applyRunningJob(j) {
  const s = String(j.stage || '')
  const live = j.upload_live || {}
  const uploadActive = !!live.active || Number(live.processed || 0) > 0
  restoringPipeline = true
  if (s === 'upload') {
    pipeline.stage = 'upload'
    pipeline.steps = { fetch: 'done', download: 'done', upload: 'running' }
  } else if (s.includes('download') || s === 'batch') {
    pipeline.stage = 'download'
    // 下载与逐商品自动回传可能并发：回传已开始时同时把回传步骤标为进行中
    pipeline.steps = {
      fetch: 'done',
      download: 'running',
      upload: uploadActive ? 'running' : 'idle',
    }
  } else if (s === 'fetch') {
    pipeline.stage = 'fetch'
    pipeline.steps = { fetch: 'running', download: 'idle', upload: 'idle' }
  }
  pipeline.message = j.message || pipeline.message
  pipeline.awaitUpload = false
  restoringPipeline = false
}

function stopResumePoll() {
  if (resumeTimer) {
    clearInterval(resumeTimer)
    resumeTimer = null
  }
}

function startResumePoll() {
  if (resumeTimer) return
  resumeTimer = setInterval(async () => {
    await refreshResult(true)
    const j = detail.value?.job || {}
    if (j.running) {
      applyRunningJob(j)
      return
    }
    stopResumePoll()
    await refreshResult()
    pipeline.running = false
    restoringPipeline = true
    if (j.error) {
      err.value = String(j.error)
      pipeline.message = err.value
      markRunningFailed()
      restoringPipeline = false
      return
    }
    const s = String(j.stage || '')
    const taskStage = String(detail.value?.task?.stage || '')
    const terminalStage = ['download_done', 'compass_done', 'upload_done'].includes(taskStage)
    const unfinishedDl = (detail.value?.downloads || [])
      .some((d) => ['running', 'pending'].includes(String(d.status || '')))
    if (!s && !terminalStage && (unfinishedDl || detail.value?.task?.status === 'running')) {
      err.value = '后台任务状态已丢失（后端可能已重启）；请点击「一键开始」补跑，已完成部分会自动跳过'
      pipeline.message = err.value
      markRunningFailed()
      restoringPipeline = false
      return
    }
    if (j.auto_upload) {
      pipeline.steps = { fetch: 'done', download: 'done', upload: 'done' }
      pipeline.stage = 'done'
      pipeline.awaitUpload = false
      pipeline.message = j.message || '下载并自动回传完成'
    } else if (s === 'upload_done') {
      pipeline.steps = { fetch: 'done', download: 'done', upload: 'done' }
      pipeline.stage = 'downloaded'
      pipeline.awaitUpload = false
      pipeline.message = j.message || '回传完成'
    } else if (stat.value.downloaded > 0) {
      pipeline.steps = { fetch: 'done', download: 'done', upload: 'idle' }
      pipeline.stage = 'confirm'
      pipeline.awaitUpload = true
      pipeline.message = `已下载 ${stat.value.downloaded} 个视频，点击「一键补跑」开始回传千川`
    } else {
      pipeline.steps = { fetch: 'done', download: 'done', upload: 'idle' }
      pipeline.stage = 'done'
      pipeline.awaitUpload = false
      pipeline.message = j.message || '未搜索到可下载视频，已跳过'
    }
    restoringPipeline = false
    persistPipeline()
  }, 2000)
}

// 刷新/切回任务时恢复流水线状态；若后台任务仍在运行则继续轮询
async function syncPipelineFromBackend() {
  if (!currentTask.value || pipeline.running) return
  if (pipeline.taskId !== currentTask.value) pipeline.taskId = currentTask.value
  const j = detail.value?.job || {}
  if (j.running) {
    pipeline.running = true
    applyRunningJob(j)
    startResumePoll()
    return
  }
  stopResumePoll()
  const snap = readSnapshot()
  if (snap && snap.taskId === currentTask.value) {
    const unfinished = ['fetch', 'download', 'upload']
      .some((k) => snap.steps && snap.steps[k] === 'running')
    if (!unfinished) {
      restoringPipeline = true
      pipeline.stage = snap.stage || ''
      pipeline.message = snap.message || ''
      pipeline.awaitUpload = !!snap.awaitUpload
      pipeline.steps = { fetch: 'idle', download: 'idle', upload: 'idle', ...(snap.steps || {}) }
      restoringPipeline = false
      syncPipelineWithLiveState()
      return
    }
  }
  derivePipelineFromTask()
  persistPipeline()
  syncPipelineWithLiveState()
}

// ③ 结果概览
const tasks = ref([])
const currentTask = ref('')
const detail = ref(null)
const flows = ref([])
const pending = ref(null)
const resultBusy = ref(false)
// 结果列表分页：一行 = 一个「商品 × 子账号」，主账号/每个子账号各占一行
const page = ref(1)
const pageSize = ref(10)
function accountRowVideos(f, adv) {
  const vs = Array.isArray(f?.videos) ? f.videos : []
  const mapped = []
  for (const v of vs) {
    if (!adv) {
      mapped.push({ ...v })
      continue
    }
    const map = v.account_upload && typeof v.account_upload === 'object' ? v.account_upload : null
    const au = map && Object.prototype.hasOwnProperty.call(map, adv) ? map[adv] : null
    if (!au) {
      const targetAdvs = Array.isArray(v.advertiser_ids) ? v.advertiser_ids.map(String) : []
      const own = String(v.advertiser_id || '')
      if (own && own !== adv) continue
      if (targetAdvs.length && !targetAdvs.includes(adv)) continue
      mapped.push({ ...v })
      continue
    }
    let st = String(au.status || v.upload_status || '')
    let msg = String(au.message || v.upload_message || '')
    if (!v.file_exists && !['uploaded', 'verified', 'skipped_already_present', 'ignored'].includes(st)) {
      st = 'failed'
      msg = msg || `本地视频文件不存在，需点击「补跑下载」重新下载：${v.file_path || v.video_id || ''}`
    }
    mapped.push({ ...v, upload_status: st, upload_message: msg })
  }
  // 仅对当前这一行按视频ID去重展示（历史重复入库不重复显示）；
  // 不同主账号/子账号行仍各自独立计算、互不合并。
  const uniq = new Map()
  const out = []
  for (const v of mapped) {
    const key = String(v.video_id || v.id || '')
    if (!key) {
      out.push(v)
      continue
    }
    if (!uniq.has(key)) {
      uniq.set(key, v)
      out.push(v)
      continue
    }
    const cur = uniq.get(key)
    if (!cur.file_exists && v.file_exists) {
      const keep = { ...cur, ...v }
      const idx = out.indexOf(cur)
      if (idx >= 0) out[idx] = keep
      uniq.set(key, keep)
    }
  }
  return out
}
function finalUploadState(u) {
  const up = Number(u?.uploaded) || 0
  const sk = Number(u?.skipped) || 0
  const bad = (Number(u?.failed) || 0) + (Number(u?.rejected_spec) || 0)
  const pend = (Number(u?.pending) || 0) + (Number(u?.planned) || 0)
  const missing = Number(u?.missing_videos) || 0
  const ign = Number(u?.ignored) || 0
  const total = Number(u?.target_total || 0) || Number(u?.video_total) || 0
  if (!total && !missing) {
    if (ign > 0) return { code: 'ignored', label: '已归档（无需回传）', cls: 'muted' }
    return { code: 'empty', label: '未开始', cls: 'muted' }
  }
  if (bad > 0) {
    return { code: 'failed', label: up + sk > 0 ? '部分完成，有失败' : '上传未完成', cls: 'danger' }
  }
  if (pend > 0) {
    return { code: 'pending', label: up + sk > 0 ? '部分完成，仍有待传' : '待回传', cls: 'warn' }
  }
  if (missing > 0) {
    return { code: 'incomplete', label: `目标不完整（缺 ${missing} 个视频）`, cls: 'danger' }
  }
  if (ign > 0 && ign >= total && up + sk + bad === 0) {
    return { code: 'ignored', label: '已归档（无需回传）', cls: 'muted' }
  }
  if (sk > 0 && up === 0) return { code: 'skipped', label: '全部跳过（未上传）', cls: 'info' }
  if (sk > 0) return { code: 'partial_skipped', label: '上传完成（部分跳过）', cls: 'info' }
  if (up >= total) return { code: 'done', label: '全部上传完成', cls: 'ok' }
  return { code: 'pending', label: '待回传', cls: 'warn' }
}
function accountRowUpload(f, a, videos) {
  if (!a) {
    const u = f.upload || {}
    const issues = Array.isArray(u.issues) ? u.issues : []
    let ignored = 0
    const skipReasons = {}
    for (const v of videos) {
      const st = String(v.upload_status || '')
      if (st === 'ignored') ignored += 1
      else if (st === 'skipped_already_present' || st === 'skipped') {
        const rk = skipReasonTitle(v.upload_message)
        skipReasons[rk] = (skipReasons[rk] || 0) + 1
      }
    }
    const summary = {
      ...u,
      target_total: Math.max(0, (Number(u.video_total) || 0) - ignored),
      ignored,
      skip_reasons: skipReasons,
      self_heal: issues.filter((it) => !it.issue_frozen).length,
      frozen: issues.filter((it) => it.issue_frozen).length,
    }
    summary.final = finalUploadState(summary)
    return summary
  }
  const adv = String(a.advertiser_id || '')
  const issues = (Array.isArray(f?.upload?.issues) ? f.upload.issues : [])
    .filter((it) => !it.advertiser_id || String(it.advertiser_id) === adv)
  // 目标级统计（计划×视频）：后台 upload_targets 汇总，能精确判断每个子账号是否真的全部上传完成
  const ts = a.upload_targets && Number(a.upload_targets.total) > 0 ? a.upload_targets : null
  let uploaded = 0
  let skipped = 0
  let rejected = 0
  let failed = 0
  let planned = 0
  let pending = 0
  let ignored = 0
  const skipReasonCounts = {}
  let skipReasonsFromTargets = null
  if (ts) {
    uploaded = Number(ts.uploaded) || 0
    skipped = Number(ts.skipped) || 0
    rejected = Number(ts.rejected_spec) || 0
    failed = Number(ts.failed) || 0
    pending = Number(ts.pending) || 0
    if (ts.skip_reasons && typeof ts.skip_reasons === 'object') {
      skipReasonsFromTargets = { ...ts.skip_reasons }
    }
  } else {
    for (const v of videos) {
      const st = String(v.upload_status || '')
      if (st === 'uploaded' || st === 'verified') uploaded += 1
      else if (st === 'skipped_already_present' || st === 'skipped') {
        skipped += 1
        const rk = skipReasonTitle(v.upload_message)
        skipReasonCounts[rk] = (skipReasonCounts[rk] || 0) + 1
      }
      else if (st === 'rejected_spec') rejected += 1
      else if (st === 'failed') failed += 1
      else if (st === 'planned') planned += 1
      else if (st === 'ignored') ignored += 1
      else pending += 1
    }
  }
  const n = videos.length
  // 已归档（计划不可用被忽略）的视频不作为应传目标；无目标数据时按有效视频数计
  const targetTotal = ts ? Number(ts.total) || 0 : Math.max(0, n - ignored)
  const bad = rejected + failed
  const settled = uploaded + skipped
  let status = 'waiting'
  if (targetTotal > 0) {
    if (settled >= targetTotal && bad === 0) status = 'done'
    else if (settled > 0) status = 'partial'
    else if (bad > 0) status = 'failed'
    else if (planned > 0) status = 'planned'
    else status = 'pending'
  } else if (ignored > 0) {
    status = 'ignored'
  }
  const issueSelfHeal = issues.filter((it) => !it.issue_frozen).length
  const issueFrozen = issues.filter((it) => it.issue_frozen).length
  const selfHeal = ts && ts.self_heal !== undefined ? Number(ts.self_heal) || 0 : issueSelfHeal
  const frozen = ts && ts.frozen !== undefined ? Number(ts.frozen) || 0 : issueFrozen
  const summary = {
    status, video_total: n, target_total: targetTotal, uploaded, skipped,
    rejected_spec: rejected, failed, planned, pending, ignored,
    skip_reasons: skipReasonsFromTargets || skipReasonCounts,
    self_heal: selfHeal, frozen,
    missing_videos: ts ? Number(ts.missing_videos) || 0 : 0,
    materials_count: f.upload?.materials_count || 0,
    issues, issues_count: issues.length,
    issues_self_heal_count: issueSelfHeal,
    issues_frozen_count: issueFrozen,
    message: f.upload?.message || '',
  }
  summary.final = finalUploadState(summary)
  return summary
}
const resultRows = computed(() => {
  const out = []
  for (const f of flows.value || []) {
    const allAccts = (f.accounts || []).filter(
      (a) => a && (a.advertiser_id || a.advertiser_name || a.account))
    // 保留有真实数据的子账号行：有单、有回传目标、有视频/回传统计的行都不能丢；
    // 仅过滤完全无数据的挂靠账号；若都没有数据则回退全部账号避免丢行。
    const activeAccts = allAccts.filter((a) => Number(a.orders) > 0
      || Number(a.upload_targets?.total || 0) > 0
      || Number(a.video_count || 0) > 0
      || Number(a.uploaded_video_count || 0) > 0
      || Number(a.failed_video_count || 0) > 0)
    const accts = activeAccts.length ? activeAccts : allAccts
    if (!accts.length) {
      const vids = accountRowVideos(f, '')
      out.push({
        key: `${f.product_id}||`, flow: f, account: null, adv: '',
        main_account: f.main_account || detail.value?.task?.account || '',
        product_id: f.product_id, product_name: f.product_name,
        fetch: f.fetch || {}, videos: vids, upload: accountRowUpload(f, null, vids),
        download: f.download || {}, stages: f.stages || {},
        stage_badges: f.stage_badges || {},
      })
      continue
    }
    for (const a of accts) {
      const adv = String(a.advertiser_id || '')
      const vids = accountRowVideos(f, adv)
      out.push({
        key: `${f.product_id}||${adv}`, flow: f, account: a, adv,
        main_account: f.main_account || detail.value?.task?.account || '',
        product_id: f.product_id, product_name: f.product_name,
        fetch: {
          orders: Number(a.orders) || 0,
          cost: Number(a.cost) || 0,
          gmv: Number(a.gmv) || 0,
          plan_count: Number(a.plan_count) || 0,
          with_orders_plan_count: Number(a.with_orders_plan_count) || 0,
        },
        videos: vids, upload: accountRowUpload(f, a, vids),
        download: f.download || {}, stages: f.stages || {},
        stage_badges: f.stage_badges || {},
      })
    }
  }
  return out
})
// 结果列表搜索/筛选：所有选项均从当前任务结果动态生成（上级千川账号、子账号、状态），不写死账号
const resultFilter = reactive({
  keyword: '',
  org: '',
  sub: '',
  upload: '',
  download: '',
})
const filterOrgs = computed(() => {
  const s = new Set()
  for (const r of resultRows.value) {
    const v = String(rowParentAccountLabel(r) || '').trim()
    if (v) s.add(v)
  }
  return Array.from(s).sort((a, b) => a.localeCompare(b, 'zh-CN'))
})
const filterSubaccounts = computed(() => {
  const m = new Map()
  for (const r of resultRows.value) {
    const a = r.account
    if (!a) continue
    const id = String(a.advertiser_id || a.advertiser_name || a.account || '').trim()
    if (!id) continue
    if (!m.has(id)) m.set(id, String(a.advertiser_name || a.account || a.advertiser_id || id))
  }
  return Array.from(m.entries())
    .map(([value, label]) => ({ value, label }))
    .sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'))
})
const filterUploadStatuses = computed(() => {
  const s = new Set()
  for (const r of resultRows.value) {
    const lab = String(r.upload?.final?.label || flowLabel(r.upload?.status) || '').trim()
    if (lab) s.add(lab)
  }
  return Array.from(s).sort((a, b) => a.localeCompare(b, 'zh-CN'))
})
const filterDownloadStatuses = computed(() => {
  const m = new Map()
  for (const r of resultRows.value) {
    const st = String(r.download?.status || '').trim()
    if (!st) continue
    if (!m.has(st)) m.set(st, flowLabel(st))
  }
  return Array.from(m.entries()).map(([value, label]) => ({ value, label }))
})
const resultFilterActive = computed(() => Boolean(
  resultFilter.keyword.trim() || resultFilter.org || resultFilter.sub
  || resultFilter.upload || resultFilter.download,
))
function resetResultFilters() {
  resultFilter.keyword = ''
  resultFilter.org = ''
  resultFilter.sub = ''
  resultFilter.upload = ''
  resultFilter.download = ''
}
const filteredRows = computed(() => {
  const kw = resultFilter.keyword.trim().toLowerCase()
  return resultRows.value.filter((row) => {
    if (resultFilter.org && rowParentAccountLabel(row) !== resultFilter.org) return false
    if (resultFilter.sub) {
      const a = row.account || {}
      const id = String(a.advertiser_id || a.advertiser_name || a.account || '').trim()
      if (id !== resultFilter.sub) return false
    }
    if (resultFilter.upload) {
      const lab = String(row.upload?.final?.label || flowLabel(row.upload?.status) || '').trim()
      if (lab !== resultFilter.upload) return false
    }
    if (resultFilter.download) {
      if (String(row.download?.status || '').trim() !== resultFilter.download) return false
    }
    if (kw) {
      const hay = [
        row.product_name, row.product_id,
        row.account?.advertiser_name, row.account?.advertiser_id, row.account?.account,
        rowParentAccountLabel(row), rowParentAccountTitle(row),
        row.main_account, row.upload?.final?.label, row.upload?.message,
      ].filter(Boolean).join(' ').toLowerCase()
      if (!hay.includes(kw)) return false
    }
    return true
  })
})
const totalPages = computed(() => Math.max(1, Math.ceil(filteredRows.value.length / pageSize.value)))
const pagedRows = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return filteredRows.value.slice(start, start + pageSize.value)
})
watch(
  () => [resultFilter.keyword, resultFilter.org, resultFilter.sub, resultFilter.upload, resultFilter.download],
  () => { page.value = 1 },
)
watch(totalPages, (n) => {
  if (page.value > n) page.value = n
})
watch(pageSize, () => { page.value = 1 })
// 结果表格内的视频预览弹窗
const previewVideo = ref(null)
// 任务数据管理：多选任务后整体删除该任务全部数据
const showTaskManage = ref(false)
const manageTasks = ref([])
const manageSelected = ref([])
const manageBusy = ref(false)
const manageErr = ref('')
const manageMsg = ref('')
const manageAllChecked = computed(() => manageTasks.value.length > 0
  && manageTasks.value.every((t) => manageSelected.value.includes(t.id)))

const kindOf = (a) => a.account_class || 'unassigned'
const unassignedAccounts = computed(() => accounts.value.filter((a) => kindOf(a) === 'unassigned'))
const mainAccounts = computed(() => accounts.value.filter((a) => kindOf(a) === 'qianchuan'))
const compassAccounts = computed(() => accounts.value.filter((a) => kindOf(a) === 'compass'))
const selectedInfo = computed(() => mainAccounts.value.find((a) => accName(a) === runAccount.value) || null)
// 千川主体账号（组织）展示：同名千川用户可能对应不同主体，必须同时显示主体名称
const qcOrgText = (a) => {
  const orgs = (a?.qianchuan_orgs || []).filter((o) => o && (o.org_name || o.ebpid))
  const names = orgs.map((o) => String(o.org_name || o.ebpid))
  if (!names.length) return a?.qianchuan_org_name || ''
  if (names.length <= 2) return names.join('、')
  return `${names.slice(0, 2).join('、')} 等 ${names.length} 个主体`
}
// 罗盘与千川账号隔离：取罗盘商品卡时使用人工分类为「罗盘」且已登录的账号
const compassAccount = computed(() => {
  const list = compassAccounts.value
  const logged = list.find((a) => a.compass_logged_in)
  if (logged) return accName(logged)
  if (list.length) return accName(list[0] || {})
  // 未人工分配罗盘账号时，兼容使用已登录罗盘的账号（如单账号同时登录千川+罗盘）
  const dual = accounts.value.find((a) => a.compass_logged_in)
  return dual ? accName(dual) : ''
})
const uploadMax = computed(() => Math.max(1, Number(status.value?.upload_max) || 20))
const rerunningIssues = ref(false)

// 步骤条：只展示 3 个用户关心的阶段
const stepItems = computed(() => [
  { key: 'fetch', label: '取数', icon: 'database', state: pipeline.steps.fetch },
  { key: 'download', label: '下载视频', icon: 'download', state: pipeline.steps.download },
  { key: 'upload', label: '回传千川', icon: 'upload', state: pipeline.steps.upload },
])
const taskProgress = computed(() => {
  const t = detail.value?.task
  if (!t || !t.total) return 0
  return Math.min(100, Math.round(((t.done || 0) / t.total) * 100))
})
const canUploadAgain = computed(() => !!pipeline.taskId
  && pipeline.stage === 'downloaded'
  && pipeline.steps.download === 'done'
  && pipeline.steps.upload !== 'done'
  && stat.value.downloaded > 0)

const pendingShops = computed(() => pending.value?.shops || [])
const stat = computed(() => {
  // 已下载视频（去重）：按 (商品ID, 视频ID) 统计，同商品多子账号复用只算一次；
  // 已回传/需要处理：按「主账号×子账号×商品」行的实际回传目标汇总，不做视频去重
  // （同一视频回传到不同子账号/不同计划分别计数，因此已回传条数可以大于去重下载视频数）。
  let downloaded = 0
  for (const f of flows.value) {
    const ids = new Set()
    for (const v of (Array.isArray(f.videos) ? f.videos : [])) {
      const k = v.video_id || v.id || ''
      if (k) ids.add(String(k))
    }
    // 有视频明细时按去重明细计；无明细但沿用同日已完成任务记录时按记录数计，保证与行内下载数一致
    downloaded += ids.size || (Number(f.download?.video_count) || 0)
  }
  let uploadedOnly = 0
  let skipped = 0
  let rejected = 0
  let failed = 0
  let selfHeal = 0
  let frozen = 0
  let pendingTargets = 0
  for (const row of resultRows.value) {
    const u = row.upload || {}
    uploadedOnly += Number(u.uploaded) || 0
    skipped += Number(u.skipped) || 0
    rejected += Number(u.rejected_spec) || 0
    failed += Number(u.failed) || 0
    selfHeal += Number(u.self_heal) || 0
    frozen += Number(u.frozen) || 0
    pendingTargets += (Number(u.pending) || 0) + (Number(u.planned) || 0)
  }
  // 待回传统一按行内目标级统计汇总，避免与后端视频级 pending 视频数口径不一致，
  // 出现顶部/按钮显示待回传但列表各行待传为 0 的前后矛盾。
  const pendingCount = pendingTargets
  const pendingVideos = flows.value.reduce(
    (n, f) => n + (Number(f.upload?.pending_video_count) || 0), 0)
  const productCount = flows.value.length || new Set((detail.value?.products || []).map((p) => p.product_id).filter(Boolean)).size
  return {
    products: productCount,
    subaccounts: resultRows.value.length,
    downloaded,
    uploaded: uploadedOnly,
    uploaded_only: uploadedOnly,
    skipped,
    rejected,
    failed,
    selfHeal,
    frozen,
    pending: pendingCount,
    pendingVideos,
  }
})

// 顶部提示与实时统计保持同一口径：避免历史快照里「仍有 N 条需要处理」长期残留，
// 而统计卡/列表已是最新状态（前后文不一致）。
const INCOMPLETE_MSG_PREFIXES = ['回传未全部完成', '补跑回传结束', '逐商品自动回传已结束但未全部完成']
function isIncompleteMessage(text) {
  const s = String(text || '')
  if (!s) return false
  if (s.includes('仍有') && (s.includes('条需要处理') || s.includes('条待回传') || s.includes('条视频待回传') || s.includes('条未完成'))) return true
  return INCOMPLETE_MSG_PREFIXES.some((p) => s.startsWith(p))
}
function incompleteParts() {
  const p = Number(stat.value.pending) || 0
  const f = Number(stat.value.failed) || 0
  const r = Number(stat.value.rejected) || 0
  const issues = f + r
  const missing = Number(missingTargets.value) || 0
  const needDeal = issues + missing
  const parts = []
  if (f > 0) parts.push(`失败 ${f}`)
  if (r > 0) parts.push(`规格不符 ${r}`)
  if (issues > 0) parts.push(`规格不符 ${r}`, `失败 ${f}`)
  if (missing > 0) parts.push(`缺少回传目标视频 ${missing} 个`)
  const detail = parts.length ? `（${parts.join('，')}）` : ''
  const missingFiles = flows.value.reduce((n, f0) => n + (Array.isArray(f0.videos)
    ? f0.videos.filter((v) => !v.file_exists
      && !['uploaded', 'verified', 'skipped_already_present'].includes(String(v.upload_status || ''))).length
    : 0), 0)
  const missingTip = missingFiles > 0
    ? `；其中 ${missingFiles} 条本地视频文件缺失，请点「补跑下载」重新下载后再回传`
    : ''
  return { p, issues, missing, needDeal, detail, missingTip }
}
function buildIncompleteMessage(prefix = '回传未全部完成', fallbackCount = 0) {
  const { p, needDeal, detail, missingTip } = incompleteParts()
  let head = ''
  if (p > 0 && needDeal > 0) head = `仍有 ${p} 条视频待回传，${needDeal} 项需要处理${detail}`
  else if (p > 0) head = `仍有 ${p} 条视频待回传`
  else if (needDeal > 0) head = `待回传已清空，仍有 ${needDeal} 项需要处理${detail}`
  else head = `仍有 ${fallbackCount || (p + needDeal)} 项未完成`
  return `${prefix}：${head}${missingTip}；可点「一键补跑」继续处理`
}
function completionMessage() {
  const d = Number(stat.value.downloaded) || 0
  const u = Number(stat.value.uploaded) || 0
  return d > 0 ? `全部流程完成：已下载 ${d} 个视频（去重），已回传 ${u} 条视频` : '全部流程完成'
}
const missingTargets = computed(() => resultRows.value.reduce(
  (n, r) => n + (Number(r.upload?.missing_videos) || 0), 0))
const liveIssueCount = computed(() => (Number(stat.value.pending) || 0)
  + (Number(stat.value.failed) || 0) + (Number(stat.value.rejected) || 0)
  + Number(missingTargets.value || 0))
const pipelineBannerMessage = computed(() => {
  const m = String(pipeline.message || '')
  if (pipeline.running || !isIncompleteMessage(m)) return m
  if (liveIssueCount.value <= 0) return completionMessage()
  const prefix = m.includes('：') ? m.slice(0, m.indexOf('：')) : '回传未全部完成'
  return buildIncompleteMessage(prefix, liveIssueCount.value)
})
function syncPipelineWithLiveState() {
  if (pipeline.running) return
  const m = String(pipeline.message || '')
  if (!isIncompleteMessage(m)) return
  if (liveIssueCount.value > 0) return
  restoringPipeline = true
  pipeline.steps = { ...pipeline.steps, upload: 'done' }
  pipeline.stage = 'done'
  pipeline.awaitUpload = false
  pipeline.message = completionMessage()
  restoringPipeline = false
  persistPipeline()
}

// 异常明细/聚合清单已整合进后端「一键补跑」自动处理，前端不再逐条展示和分步操作。
// 每个商品行内仍展示单条视频的回传失败原因（uploadIssueText）。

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
function remClass(v) {
  if (isPlaceholderQuota(v)) return 'muted'
  return quotaValue(v) < 50 ? 'danger' : 'ok'
}

// 结果表格状态文案与样式（每个商品一行：取数 + 下载视频 + 回传状态）
const FLOW_LABELS = {
  done: '完成', complete: '完成', partial: '部分完成', quota_limited: '额度受限',
  no_data: '未搜索到', failed: '失败', pending: '待处理', waiting: '等待下载',
  planned: '待执行', skipped_already_present: '已跳过（计划不可用）', skipped: '已跳过',
  uploaded: '已上传', verified: '已核验', empty: '未执行',
  rejected_spec: '规格不符', downloaded: '已下载', downloaded_done: '已下载',
  unsupported: '不支持下载', content_invalid: '内容异常', download_failed: '下载失败',
  entity_failed: '换取地址失败', no_play_url: '未返回地址',
  ignored: '已归档（无需回传）',
}
function flowLabel(s) {
  return FLOW_LABELS[String(s || '')] || String(s || '-')
}
// 全域投放授权失效弹窗：后端自动关闭弹窗并按正常结束（skipped_already_present）落账，
// 不属于失败/未完成；这里只做前端可见说明，不计入异常清单。
function authExpiredSkipped(f) {
  const vids = Array.isArray(f?.videos) ? f.videos : []
  return vids.filter((v) => String(v.upload_status || '') === 'skipped_already_present'
    && String(v.upload_message || '').includes('全域投放授权失效'))
}
function isAuthExpiredSkipped(v) {
  return String(v?.upload_status || '') === 'skipped_already_present'
    && String(v?.upload_message || '').includes('全域投放授权失效')
}
// 计划已暂停/已删除/已停止全域投放：上传时直接跳过，不计失败，前端给出可见说明
function isPlanSkipped(v) {
  const msg = String(v?.upload_message || '')
  return ['skipped_already_present', 'skipped'].includes(String(v?.upload_status || ''))
    && !isAuthExpiredSkipped(v)
    && (msg.includes('已停止全域投放') || msg.includes('已暂停') || msg.includes('已删除')
      || (msg.includes('计划') && msg.includes('已跳过')))
}
function planSkipped(f) {
  const vids = Array.isArray(f?.videos) ? f.videos : []
  return vids.filter(isPlanSkipped)
}
function isSkippedVideo(v) {
  return ['skipped_already_present', 'skipped'].includes(String(v?.upload_status || ''))
}
function rowSkipped(f) {
  const vids = Array.isArray(f?.videos) ? f.videos : []
  return vids.filter(isSkippedVideo)
}
function skipReasonTitle(msg) {
  const m = String(msg || '')
  if (m.includes('全域投放授权已失效')) return '全域投放授权已失效'
  if (m.includes('已暂停/已删除')) return '计划已暂停/已删除'
  if (m.includes('已停止全域投放')) return '计划已停止全域投放'
  if (m.includes('已暂停')) return '计划已暂停'
  if (m.includes('已删除')) return '计划已删除'
  const clean = m.replace(/^计划\s*\d+\s*/, '').replace(/[，,]?\s*已跳过.*$/, '').trim()
  return clean || '计划不可用'
}
function skipReasonText(list) {
  const counts = new Map()
  for (const v of list || []) {
    const k = skipReasonTitle(v?.upload_message)
    counts.set(k, (counts.get(k) || 0) + 1)
  }
  return [...counts.entries()].map(([k, n]) => `${k} ${n} 条`).join('、')
}
// 跳过原因按目标条数展示：与行内「跳过 N」同一口径（历史无目标数据时回退视频级）
function uploadSkipInfo(u) {
  const count = Number(u?.skipped) || 0
  const reasons = u?.skip_reasons && typeof u.skip_reasons === 'object' ? u.skip_reasons : {}
  const entries = Object.entries(reasons)
    .map(([k, n]) => [k, Number(n) || 0])
    .filter(([, n]) => n > 0)
  const text = entries.map(([k, n]) => `${k} ${n} 条`).join('、')
  const title = entries.map(([k, n]) => `${k}：${n} 条`).join('\n')
  return { count, text: text || '计划不可用', title }
}

// 回传失败/异常的具体说明：优先展示后端返回的原因；原因缺失时给出可读提示
function uploadIssueText(it) {
  const st = String(it?.status || '')
  let msg = String(it?.message || '').trim()
  if (/^打开 uni-prom 失败[:：]?\s*$/.test(msg)) {
    return '打开千川投放页失败（专用 Chrome 会话可能已断开或页面未加载），请确认专用 Chrome 已打开并保持千川登录后重试回传'
  }
  if (!msg) {
    if (st === 'rejected_spec') msg = '平台判定素材规格不符合千川要求'
    else if (st === 'failed') msg = '上传未成功（平台未返回具体原因），请重试回传'
    else msg = '未完成回传'
  }
  return msg
}
function flowPill(s) {
  const v = String(s || '')
  if (['done', 'complete', 'uploaded', 'verified'].includes(v)) return 'ok'
  if (['skipped_already_present', 'skipped', 'downloaded', 'downloaded_done'].includes(v)) return 'info'
  if (['partial', 'quota_limited', 'planned', 'no_data', 'unsupported', 'pending', 'waiting', 'empty'].includes(v)) return 'warn'
  if (['failed', 'rejected_spec', 'content_invalid', 'download_failed', 'entity_failed', 'no_play_url'].includes(v)) return 'danger'
  return 'muted'
}

function flowVideoUrl(v) {
  return v?.preview_url || `/api/tasks/${currentTask.value}/videos/record/${v?.id}/file`
}
// 重叠缩略图：所有视频叠在同一个位置，按序号做轻微位移和旋转（花样重叠）
const FAN_POS = [
  { x: -6, y: 4, r: -9 },
  { x: 5, y: -4, r: 7 },
  { x: -3, y: -3, r: -4 },
  { x: 4, y: 4, r: 5 },
  { x: 0, y: 0, r: 0 },
]
function fanStyle(i) {
  const p = FAN_POS[i % FAN_POS.length]
  return { '--fx': `${p.x}px`, '--fy': `${p.y}px`, '--fr': `${p.r}deg`, zIndex: i + 1 }
}
const previewCur = computed(() => {
  const p = previewVideo.value
  if (!p || !p.videos.length) return null
  return p.videos[p.index] || null
})
function openPreview(f, start = 0) {
  const list = (f?.videos || []).filter((v) => v.file_exists)
  if (!list.length) return
  previewVideo.value = {
    product: f,
    videos: list,
    index: Math.max(0, Math.min(start, list.length - 1)),
  }
}
function stepPreview(delta) {
  const p = previewVideo.value
  if (!p || p.videos.length < 2) return
  p.index = (p.index + delta + p.videos.length) % p.videos.length
}
function closePreview() {
  previewVideo.value = null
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

async function load() {
  err.value = ''
  try {
    await refreshWorkspace()
    const [q, s] = await Promise.all([
      jget('/api/quota').catch(() => ({ pools: [] })),
      jget('/api/settings').catch(() => null),
    ])
    applyQuota(q)
    if (s) {
      settings.value = {
        upload_concurrency: Number(s.upload_concurrency) || 2,
        download_concurrency: Number(s.download_concurrency) || 3,
      }
    }
  } catch (e) {
    err.value = e.message
  }
  // 默认运行账号只取人工设为「巨量」的主账号
  if (!runAccount.value || !mainAccounts.value.some((a) => accName(a) === runAccount.value)) {
    const first = mainAccounts.value.find((a) => a.qianchuan_logged_in) || mainAccounts.value[0]
    runAccount.value = first ? accName(first) : ''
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
    msg.value = '并发设置已保存'
    await refreshWorkspace()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function loadTasks() {
  try {
    const t = await jget('/api/tasks')
    tasks.value = Array.isArray(t) ? t : (t.tasks || [])
  } catch {
    tasks.value = []
  }
  if (!currentTask.value) {
    const saved = localStorage.getItem('jl.pipeline_task')
    if (saved && tasks.value.some((x) => x.id === saved)) currentTask.value = saved
    else if (tasks.value.length) currentTask.value = tasks.value[0].id
  }
}

async function refreshDetail() {
  if (!pipeline.taskId) return false
  try {
    detail.value = await jget(`/api/tasks/${pipeline.taskId}`)
    return true
  } catch {
    /* 轮询偶发失败忽略，由调用方判断是否长时间失联 */
    return false
  }
}

async function refreshResult(quiet = false) {
  if (!currentTask.value) {
    detail.value = null
    flows.value = []
    pending.value = null
    return false
  }
  if (!quiet) resultBusy.value = true
  let ok = true
  try {
    const [d, f, p, q] = await Promise.all([
      jget(`/api/tasks/${currentTask.value}`).catch(() => null),
      jget(`/api/tasks/${currentTask.value}/product-flows`).catch(() => null),
      jget(`/api/tasks/${currentTask.value}/pending-uploads`).catch(() => null),
      jget('/api/quota').catch(() => null),
    ])
    if (!d) ok = false
    detail.value = d
    flows.value = f?.products || []
    pending.value = p
    if (q) applyQuota(q)
  } catch (e) {
    ok = false
    if (!quiet) err.value = e.message
  } finally {
    if (!quiet) resultBusy.value = false
  }
  // 数据刷新后若已无待回传/需要处理项，及时清掉历史残留的「仍有 N 条」提示
  syncPipelineWithLiveState()
  return ok
}

async function onTaskChange() {
  localStorage.setItem('jl.pipeline_task', currentTask.value || '')
  page.value = 1
  stopResumePoll()
  pipeline.running = false
  pipeline.taskId = currentTask.value || ''
  restoringPipeline = true
  pipeline.stage = ''
  pipeline.message = ''
  pipeline.awaitUpload = false
  pipeline.steps = { fetch: 'idle', download: 'idle', upload: 'idle' }
  restoringPipeline = false
  await refreshResult()
  await syncPipelineFromBackend()
}

async function refreshPage() {
  await load()
  await loadTasks()
  await refreshResult()
  await syncPipelineFromBackend()
}

function markRunningFailed() {
  for (const k of ['fetch', 'download', 'upload']) {
    if (pipeline.steps[k] === 'running') pipeline.steps[k] = 'failed'
  }
}

async function verifyEnv(account, needCompass = true, keepChrome = false) {
  const qs = `account=${encodeURIComponent(account)}${needCompass ? '' : '&need_compass=false'}${
    keepChrome ? '&keep_chrome=true' : ''}`
  const r = await jget(`/api/env/verify?${qs}`)
  if (!r?.ok) {
    const detailMsg = (r?.errors || []).join('；')
    throw new Error(detailMsg || '账号检查未通过：请确认千川与罗盘已登录')
  }
  return r
}

async function waitJob(label) {
  const started = Date.now()
  let sawRunning = false
  let lastOkAt = Date.now()
  let missingSince = 0
  // 后台线程什么时候执行由后端决定：只要 job.running=true 就持续轮询，
  // 不设 30 分钟前端超时（86 个商品 × 单通道可能跑很久），避免误报“等待超时”但后端仍在跑。
  while (Date.now() - started < 12 * 60 * 60 * 1000) {
    await sleep(2000)
    // 轮询明细 + 商品流 + 待回传统计：下载/回传状态与右侧统计实时同步，不等整批结束
    const ok = await refreshResult(true)
    if (!ok) {
      if (Date.now() - lastOkAt > 30000) {
        throw new Error(`${label}状态获取失败（后端可能已重启）；请点击「一键开始」补跑，已完成部分会自动跳过`)
      }
      continue
    }
    lastOkAt = Date.now()
    const j = detail.value?.job || {}
    if (j.running) {
      sawRunning = true
      missingSince = 0
      const s = String(j.stage || '')
      const live = j.upload_live || {}
      const uploadActive = !!live.active || Number(live.processed || 0) > 0
      if (s === 'upload') {
        pipeline.stage = 'upload'
        pipeline.steps.fetch = 'done'
        pipeline.steps.download = 'done'
        pipeline.steps.upload = 'running'
      } else if (s.includes('download') || s === 'batch') {
        pipeline.stage = 'download'
        pipeline.steps.fetch = 'done'
        pipeline.steps.download = 'running'
        if (uploadActive) pipeline.steps.upload = 'running'
      }
      if (j.message) pipeline.message = j.message
      continue
    }
    if (j.error) throw new Error(`${label}失败：${j.error}`)
    if (j.stage) {
      if (j.message) pipeline.message = j.message
      return j
    }
    if (sawRunning) {
      // 曾经处于运行中，但现在 job 状态消失：后端重启/进程被结束后台线程丢失
      if (!missingSince) missingSince = Date.now()
      if (Date.now() - missingSince > 8000) {
        throw new Error(`${label}后台任务状态已丢失（后端可能已重启）；请点击「一键开始」补跑，已完成部分会自动跳过`)
      }
      continue
    }
    if (Date.now() - started > 15000) throw new Error(`${label}未检测到后台任务`)
  }
  throw new Error(`${label}等待超时（已超过 12 小时）`)
}

// 一键开始：检查账号 → 千川取数 → 短视频榜按商品ID下载一次（多子账号有单计划分别回传）→ 点击「一键补跑」回传
async function startPipeline() {
  await runPipeline('normal')
}

// 补跑下载（任意日期）：复用该日期已有任务，只重置未完成下载并重新下载缺失视频；已下载完成商品跳过
async function startRerunDownload() {
  await runPipeline('download')
}

// 补跑回传（任意日期）：复用该日期已有任务，重置异常回传并直接重新上传已下载视频（不重新下载）
async function startRerunUpload() {
  await runPipeline('upload')
}

async function runPipeline(mode = 'normal') {
  if (pipeline.running) return
  const uploadOnly = mode === 'upload'
  const isRerun = mode === 'download' || mode === 'upload'
  const today = ymd(new Date())
  if (!runDate.value) {
    msg.value = ''
    err.value = '请先选择业务日期'
    return
  }
  if (runDate.value > today) {
    msg.value = ''
    err.value = `业务日期不能晚于今天（${today}），请重新选择`
    return
  }
  if (!runAccount.value) {
    err.value = '还没有巨量账号：请先在上方把要跑的主账号设为「巨量」'
    return
  }
  if (!uploadOnly && !compassAccount.value) {
    err.value = '还没有罗盘账号：请先在「账号分配」页把用于下载的账号设为「罗盘」'
    return
  }
  err.value = ''
  msg.value = ''
  pipeline.running = true
  pipeline.stage = 'verify'
  pipeline.message = '正在检查账号与登录状态…'
  pipeline.taskId = ''
  pipeline.awaitUpload = false
  pipeline.steps = { fetch: 'idle', download: 'idle', upload: 'idle' }

  try {
    // 补跑回传不涉及罗盘下载，只需校验千川登录与主体账号；
    // keepChrome=true：验证完保留（本次启动的）Chrome 给随后的取数/下载/回传复用，避免结束后又自动拉起
    await verifyEnv(runAccount.value, !uploadOnly, true)

    if (uploadOnly) {
      // 补跑回传：任意日期都可用，跳过取数/下载，直接把该日期任务未成功回传项重新上传
      pipeline.stage = 'upload'
      pipeline.steps = { fetch: 'done', download: 'done', upload: 'running' }
      pipeline.message = '正在准备补跑回传（复用该日期任务并重置异常回传）…'
      const r = await jpost('/api/tasks', {
        date: runDate.value, account: runAccount.value, rerun: true, rerun_mode: 'upload',
      })
      pipeline.taskId = r.task_id
      currentTask.value = r.task_id
      localStorage.setItem('jl.pipeline_task', r.task_id)
      setSelectedAccount(runAccount.value)
      await loadTasks()
      await refreshResult()
      if (!stat.value.downloaded) {
        throw new Error('该日期任务没有已下载视频，无法补跑回传；请先点「补跑下载」或「一键开始」')
      }
      pipeline.message = `补跑回传：已重置异常回传 ${r.reset_uploads || 0} 项，正在重新上传已下载视频…`
      const fin = await drainUploadQueue()
      const left = Number(fin?.unresolved ?? fin?.pending) || 0
      if (left > 0) {
        markUploadIncomplete(left, '补跑回传结束')
        return
      }
      pipeline.steps.upload = 'done'
      pipeline.stage = 'done'
      pipeline.message = `补跑回传完成：已下载 ${stat.value.downloaded} 个视频，已回传 ${stat.value.uploaded} 条`
      msg.value = pipeline.message
      // 浏览器收尾由后端按所有权处理（用户原有 Chrome/其它罗盘窗口不关闭），前端不再强制关闭
      return
    }

    // 1. 千川取数（拿到全部子账号的有单商品 ID；不再阻塞在罗盘商品卡取数）
    pipeline.stage = 'fetch'
    pipeline.steps.fetch = 'running'
    pipeline.message = mode === 'download'
      ? '正在准备补跑下载（复用该日期任务并重置未完成下载）…'
      : '正在取数…'
    const body = { date: runDate.value, account: runAccount.value }
    if (isRerun) {
      body.rerun = true
      body.rerun_mode = mode
    }
    const r = await jpost('/api/tasks', body)
    pipeline.taskId = r.task_id
    currentTask.value = r.task_id
    localStorage.setItem('jl.pipeline_task', r.task_id)
    setSelectedAccount(runAccount.value)
    await loadTasks()
    let j
    if (r.reused) {
      // 当天任务已存在：复用已有取数结果，不重复取数/下载/上传已成功的数据
      if (r.rerun) {
        pipeline.message = r.rerun_mode === 'download'
          ? `补跑下载：已重置未完成下载 ${r.reset_downloads || 0} 项，正在重新下载缺失视频…`
          : `补跑：已重置未完成下载 ${r.reset_downloads || 0} 项、异常回传 ${r.reset_uploads || 0} 项，正在重新下载缺失视频并补传…`
      } else {
        pipeline.message = '当天已有处理记录，正在复用已有任务（已处理数据不会二次处理）…'
      }
      await refreshResult()
      if (!(detail.value?.products || []).length) throw new Error('复用任务缺少取数结果，请稍后重试')
    } else {
      j = await waitJob('千川取数')
      if (!(detail.value?.products || []).length) {
        const why = j?.message || detail.value?.message || ''
        throw new Error(why ? `千川取数未返回有单商品：${why}` : '千川取数未返回商品，请确认所选日期有出单计划')
      }
    }
    pipeline.steps.fetch = 'done'

    // 2. 下载视频：按商品ID在短视频榜搜索并下载一次（同一商品只下载一次，多子账号有单计划共用）
    pipeline.stage = 'download'
    pipeline.steps.download = 'running'
    pipeline.message = '正在准备罗盘并发下载（短视频榜按商品ID搜索，每商品下载一次）…'
    // 若后端同一任务仍在执行（例如上次前端超时/断线后再次点一键开始），直接接回轮询，不再重复提交 409。
    await refreshDetail()
    if (detail.value?.job?.running) {
      pipeline.message = detail.value.job.message || '后台下载仍在执行，继续等待…'
      await refreshResult()
    } else {
      await jpost(`/api/tasks/${pipeline.taskId}/download-shards`, {
        date_from: runDate.value,
        date_to: runDate.value,
        product_ids: null,
        download_dir: null,
      })
    }
    j = await waitJob('视频下载')
    await refreshResult()
    if (j?.auto_upload) {
      const up = j.upload || {}
      const remUp = Number(j.remaining_uploads ?? up.remaining_uploads ?? 0) || 0
      const pendingCnt = Number(stat.value.pending) || 0
      const issueCnt = (Number(stat.value.failed) || 0) + (Number(stat.value.rejected) || 0)
      const leftUp = (pendingCnt > 0 ? pendingCnt : remUp) + issueCnt
      if (leftUp > 0) {
        pipeline.steps.download = 'done'
        markUploadIncomplete(leftUp, '逐商品自动回传已结束但未全部完成')
        return
      }
      pipeline.steps.download = 'done'
      pipeline.steps.upload = 'done'
      pipeline.awaitUpload = false
      pipeline.stage = 'done'
      const parts = [
        `成功 ${up.uploaded || 0}`,
        `计划不可用跳过 ${up.skipped || 0}`,
        `规格不符 ${up.rejected_spec || 0}`,
        `失败 ${up.failed || 0}`,
      ].join('，')
      pipeline.message = `全部流程完成：已下载 ${stat.value.downloaded} 个视频；已按有单子账号计划自动回传（${parts}）`
      msg.value = pipeline.message
      return
    }
    if (!stat.value.downloaded) {
      // 未搜索到视频：直接跳过，不算失败；结果区会逐商品展示「未搜索到」
      pipeline.steps.download = 'done'
      pipeline.awaitUpload = false
      pipeline.stage = 'done'
      pipeline.message = j.message || '未搜索到可下载视频，已跳过'
      msg.value = '未搜索到可下载视频，已在下方结果中标记跳过'
      return
    }
    pipeline.steps.download = 'done'

    // 3. 下载完成：统一由「一键补跑」入口开始回传（不再展示单独的确认回传条）
    pipeline.stage = 'confirm'
    pipeline.awaitUpload = true
    pipeline.message = `已下载 ${stat.value.downloaded} 个视频，点击「一键补跑」开始回传千川`
    msg.value = '视频已下载完成，点击「一键补跑」开始回传千川'
  } catch (e) {
    // 同步一次账号状态，避免页面残留与实际检测不一致的「已登录/未登录」提示
    try { await refreshWorkspace() } catch { /* 忽略刷新失败 */ }
    err.value = e.message || String(e)
    pipeline.message = err.value
    markRunningFailed()
  } finally {
    pipeline.running = false
    syncPipelineWithLiveState()
  }
}

function skipUpload() {
  pipeline.awaitUpload = false
  pipeline.stage = 'downloaded'
  pipeline.message = '已下载视频，暂未回传；可随时点击「回传已下载的视频」'
}

// 分批回传队列：每批处理 uploadMax 个（子账号×商品），直到无剩余；
// 返回累计结果与最终仍待回传的视频数（未全部完成时由调用方明确提示，不再假报完成）
async function drainUploadQueue() {
  let round = 0
  let uploaded = 0
  let skipped = 0
  while (true) {
    round += 1
    const u = await jpost(`/api/tasks/${pipeline.taskId}/upload`, {
      account: runAccount.value,
      target: 'plan',
      dry_run: false,
      confirmed: true,
      limit: uploadMax.value,
      drain_all: true,
    })
    if (!u || (!u.accepted && !u.plan && !u.results)) throw new Error('回传提交失败，请稍后重试')
    const j = await waitJob('千川回传')
    const up = j.upload || {}
    const rem = Number(up.remaining_keys) || 0
    const batchUp = Number(up.uploaded) || 0
    const batchSkip = Number(up.skipped) || 0
    uploaded += batchUp
    skipped += batchSkip
    const progressed = batchUp + batchSkip
    await refreshResult(true)
    if (rem <= 0) break
    const rejected = Number(up.rejected_spec ?? up.rejected ?? 0) || 0
    const failed = Number(up.failed) || 0
    if (progressed <= 0) {
      throw new Error(
        `回传中止：本批成功 0、跳过 0（失败 ${failed}，规格不符 ${rejected}），`
        + `仍有 ${rem} 个「子账号×商品」待回传；请检查千川页面/日志后点「补跑回传」继续`)
    }
    if (round >= 200) {
      throw new Error(
        `已连续执行 ${round} 批仍未全部完成，仍有 ${rem} 个「子账号×商品」待回传；请点「补跑回传」继续`)
    }
  }
  await refreshResult(true)
  const livePending = Number(stat.value.pending) || 0
  return {
    uploaded,
    skipped,
    pending: livePending,
    unresolved: livePending + (Number(stat.value.failed) || 0) + (Number(stat.value.rejected) || 0)
      + Number(missingTargets.value || 0),
  }
}

// 回传结束后仍有未完成项时的统一提示（不把待回传误报成完成）
function markUploadIncomplete(pendingCount, prefix = '回传未全部完成') {
  if (liveIssueCount.value <= 0) {
    // 刷新后已无待处理项：不再残留「仍有 N 条」的过期提示
    pipeline.steps.upload = 'done'
    pipeline.stage = 'done'
    pipeline.awaitUpload = false
    pipeline.message = completionMessage()
    msg.value = pipeline.message
    return pipeline.message
  }
  pipeline.steps.upload = 'idle'
  pipeline.stage = 'confirm'
  pipeline.awaitUpload = true
  pipeline.message = buildIncompleteMessage(prefix, pendingCount)
  msg.value = pipeline.message
  return pipeline.message
}

// 确认回传：自动分批处理全部剩余视频，已成功/已存在的自动跳过
async function confirmUpload() {
  if (pipeline.running || !pipeline.taskId) return
  pipeline.awaitUpload = false
  err.value = ''
  msg.value = ''
  pipeline.running = true
  pipeline.stage = 'upload'
  pipeline.steps.upload = 'running'
  pipeline.message = '正在回传千川…'
  try {
    const fin = await drainUploadQueue()
    const left = Number(fin?.unresolved ?? fin?.pending) || 0
    if (left > 0) {
      markUploadIncomplete(left, '回传未全部完成')
      return
    }
    pipeline.steps.upload = 'done'
    pipeline.stage = 'done'
    pipeline.message = '全部流程完成'
    msg.value = `流程完成：已下载 ${stat.value.downloaded} 个视频，已回传 ${stat.value.uploaded} 条`
    // 浏览器收尾由后端按所有权处理（用户原有 Chrome/其它罗盘窗口不关闭），前端不再强制关闭
  } catch (e) {
    err.value = e.message || String(e)
    pipeline.message = err.value
    markRunningFailed()
  } finally {
    pipeline.running = false
  }
}

// 一键补跑（全自动整合）：一次点击完成后端全部异常处理（A/B 自愈、C 计划复查+归档不可用、
// D 解冻重试、坏片补下载准备），随后自动串联补跑下载（如需）→ 补跑回传，不再分步操作。
async function rerunIssues() {
  if (pipeline.running || rerunningIssues.value) return
  const tid = String(currentTask.value || pipeline.taskId || '')
  if (!tid) {
    err.value = '请先在下方结果区选择一个任务'
    return
  }
  if (!runAccount.value) {
    err.value = '还没有巨量账号：请先在上方把要跑的主账号设为「巨量」'
    return
  }
  err.value = ''
  msg.value = ''
  rerunningIssues.value = true
  const tdate = String(detail.value?.task?.date || '')
  if (tdate) runDate.value = tdate
  try {
    const r = await jpost(
      `/api/tasks/${tid}/auto-rerun?account=${encodeURIComponent(runAccount.value || '')}`,
      {},
    )
    await refreshResult(true)
    const removed = Number(r.corrupt_videos_removed) || 0
    const reset = Number(r.reset_uploads) || 0
    const unfrozen = Number(r.unfrozen_targets) || 0
    const dismissed = Number(r.dismissed_targets) || 0
    const recheck = r.recheck_plans || {}
    const recovered = Number(recheck.recovered_targets) || 0
    const summary = String(r.summary || '')
    // 仅归档不可用计划时无需再跑回传；其余（自愈/解冻/恢复/缺视频/待回传）继续自动补跑
    const hasRetryWork = removed > 0 || reset > 0 || unfrozen > 0
      || recovered > 0 || stat.value.pending > 0 || missingTargets.value > 0
    if (!hasRetryWork) {
      msg.value = summary || (dismissed > 0 ? `已自动归档不可用计划 ${dismissed} 项，无需补跑` : '没有需要补跑的异常项')
      if (liveIssueCount.value <= 0) {
        pipeline.steps = { ...pipeline.steps, upload: 'done' }
        pipeline.stage = 'done'
        pipeline.awaitUpload = false
        pipeline.message = msg.value
      } else {
        pipeline.message = msg.value
      }
      persistPipeline()
      return
    }
    if (r.redownload_required) {
      if (!compassAccount.value) {
        msg.value = `${summary}；未配置罗盘账号，请到「账号分配」设置罗盘账号后重试`
        return
      }
      msg.value = `${summary}；正在自动补跑下载缺失视频…`
      rerunningIssues.value = false
      await runPipeline('download')
      await refreshResult(true)
      if (err.value) return
      // 补跑下载结束后尚未自动回传（停在确认阶段）时，继续自动补跑回传
      if (pipeline.awaitUpload || pipeline.stage === 'confirm') {
        msg.value = `${summary}；缺失视频已补下，继续自动补跑回传…`
        await runPipeline('upload')
      }
      return
    }
    rerunningIssues.value = false
    msg.value = `${summary}；正在自动补跑回传…`
    await runPipeline('upload')
  } catch (e) {
    err.value = e.message || String(e)
  } finally {
    rerunningIssues.value = false
  }
}

async function reloadManageTasks() {
  try {
    const t = await jget('/api/tasks?limit=500')
    manageTasks.value = Array.isArray(t) ? t : (t.tasks || [])
  } catch (e) {
    manageErr.value = e.message
    manageTasks.value = []
  }
}
async function openTaskManage() {
  showTaskManage.value = true
  manageErr.value = ''
  manageMsg.value = ''
  manageSelected.value = []
  await reloadManageTasks()
}
function toggleManageTask(id) {
  const i = manageSelected.value.indexOf(id)
  if (i >= 0) manageSelected.value.splice(i, 1)
  else manageSelected.value.push(id)
}
function toggleAllManage() {
  if (manageAllChecked.value) manageSelected.value = []
  else manageSelected.value = manageTasks.value.map((t) => t.id)
}
async function deleteSelectedTasks() {
  const ids = [...manageSelected.value]
  if (!ids.length || manageBusy.value) return
  if (!confirm(`确定删除选中的 ${ids.length} 个任务？\n将同时删除这些任务的全部数据（取数、商品、视频文件、回传记录、商品卡），不可恢复。`)) return
  manageBusy.value = true
  manageErr.value = ''
  manageMsg.value = ''
  try {
    const r = await jpost('/api/tasks/delete', { ids })
    const deleted = r.deleted_ids || []
    let text = `已删除 ${r.deleted_tasks || deleted.length} 个任务，清理视频文件 ${r.removed_video_files || 0} 个`
    if ((r.skipped || []).length) {
      text += `；跳过 ${r.skipped.length} 个（${r.skipped.map((s) => s.reason).join('、')}）`
    }
    manageMsg.value = text
    manageSelected.value = []
    await reloadManageTasks()
    if (deleted.includes(currentTask.value)) {
      currentTask.value = ''
      localStorage.removeItem('jl.pipeline_task')
    }
    if (deleted.includes(pipeline.taskId)) {
      stopResumePoll()
      pipeline.taskId = ''
      pipeline.stage = ''
      pipeline.awaitUpload = false
      pipeline.steps = { fetch: 'idle', download: 'idle', upload: 'idle' }
      try { localStorage.removeItem(PIPELINE_KEY) } catch { /* ignore */ }
    }
    await loadTasks()
    await refreshResult()
    await syncPipelineFromBackend()
  } catch (e) {
    manageErr.value = e.message
  } finally {
    manageBusy.value = false
  }
}

function openDetail() {
  if (currentTask.value) router.push({ path: '/result', query: { task: currentTask.value } })
}

function openVideos() {
  if (currentTask.value) router.push({ path: '/videos', query: { task: currentTask.value } })
}

onMounted(async () => {
  await load()
  quotaTimer = setInterval(refreshQuotaPools, 3000)
  await loadTasks()
  if (currentTask.value) {
    pipeline.taskId = currentTask.value
    await refreshResult()
    await syncPipelineFromBackend()
  }
})

onBeforeUnmount(() => {
  stopResumePoll()
  if (quotaTimer) clearInterval(quotaTimer)
})
</script>

<template>
  <div class="page pipeline-page">
    <PageHeader
      title="巨量引擎工作台"
      subtitle="一条主线：① 分配账号 → ② 一键开始 → ③ 查看结果。复杂设置都收在底部「高级设置」里。"
      icon="activity"
    >
      <template #actions>
        <span v-if="workspaceError" class="pill danger"><span class="dot"></span>后端未连接</span>
        <span v-else class="pill ok"><span class="dot"></span>服务正常</span>
        <button class="btn" :disabled="resultBusy" @click="refreshPage"><Icon name="refresh" :size="15" />刷新</button>
      </template>
    </PageHeader>

    <div v-if="err" class="alert error">{{ err }}</div>
    <div v-if="msg" class="alert ok">{{ msg }}</div>

    <!-- ① 账号准备（具体分配在单独的「账号分配」页面设置） -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="users" :size="16" />① 账号准备</div>
          <div class="card-sub">账号分配已独立成页：先获取全部用户资料，再手动设为「巨量」或「罗盘」</div>
        </div>
        <div class="card-actions">
          <span class="pill info">巨量 {{ mainAccounts.length }}</span>
          <span class="pill info">罗盘 {{ compassAccounts.length }}</span>
          <span class="pill" :class="unassignedAccounts.length ? 'warn' : 'ok'">待分配 {{ unassignedAccounts.length }}</span>
          <button class="btn primary sm" @click="router.push('/settings')">
            <Icon name="users" :size="14" />账号分配
          </button>
        </div>
      </div>
      <div class="card-body">
        <div v-if="!accounts.length" class="alert info" style="display: block">
          还没有账号资料：请先进入「账号分配」获取全部用户资料，并手动完成分类。
        </div>
        <div v-else-if="unassignedAccounts.length" class="alert info" style="display: block">
          还有 {{ unassignedAccounts.length }} 个账号待分配（{{ unassignedAccounts.slice(0, 5).map(accName).join('、') }}{{ unassignedAccounts.length > 5 ? ' 等' : '' }}）。
          请到「账号分配」页面手动设为「巨量」或「罗盘」。
        </div>
        <div v-else class="row tight" style="flex-wrap: wrap">
          <span class="pill ok">账号已就绪</span>
          <span class="small muted">巨量主账号：{{ mainAccounts.map((a) => mainAccountLabel(accName(a)) || accName(a)).join('、') || '-' }}</span>
          <span class="small muted">罗盘账号：{{ compassAccounts.map(accName).join('、') || '-' }}</span>
        </div>
      </div>
    </section>

    <!-- ② 一键开始 -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="spark" :size="16" />② 一键开始</div>
          <div class="card-sub">选好日期和巨量主账号，自动完成 取数 → 下载视频（每商品下载一次）→ 按有单子账号计划回传千川；回传前会再确认一次</div>
        </div>
      </div>
      <div class="card-body stack" style="gap: 14px">
        <div class="run-row">
          <div class="field" style="min-width: 150px">
            <label>业务日期</label>
            <input v-model="runDate" type="date" :max="todayMax" :disabled="pipeline.running" @change="onRunDateChange" />
          </div>
          <div class="field grow" style="min-width: 240px">
            <label>巨量主账号（名下子账号全部处理）</label>
            <select v-model="runAccount" :disabled="!mainAccounts.length || pipeline.running">
              <option v-if="!mainAccounts.length" value="">请先在上方把主账号设为「巨量」</option>
              <option v-for="a in mainAccounts" :key="'run-' + accName(a)" :value="accName(a)">
                {{ a.display_name || accName(a) }}{{ a.qianchuan_user ? ' · ' + a.qianchuan_user : '' }}{{ a.qianchuan_logged_in ? '' : '（未登录）' }}
              </option>
            </select>
          </div>
          <div class="field" style="flex: 0 0 auto">
            <label>&nbsp;</label>
            <div class="row tight">
              <button class="btn primary lg" :disabled="pipeline.running || !runAccount" @click="startPipeline">
                <Icon name="spark" :size="16" />{{ pipeline.running ? '执行中…' : '一键开始' }}
              </button>
              <button
                class="btn lg"
                :disabled="pipeline.running || !runAccount"
                title="补跑下载（任意日期）：复用该日期已有任务，只重置未完成下载并重新下载缺失视频；已下载完成商品跳过"
                @click="startRerunDownload"
              >
                <Icon name="refresh" :size="16" />{{ pipeline.running ? '执行中…' : '补跑下载' }}
              </button>
              <button
                class="btn lg"
                :disabled="pipeline.running || !runAccount"
                title="补跑回传（任意日期）：复用该日期已有任务，重置异常回传并直接重新上传已下载视频（不重新下载）"
                @click="startRerunUpload"
              >
                <Icon name="upload" :size="16" />{{ pipeline.running ? '执行中…' : '补跑回传' }}
              </button>
            </div>
          </div>
        </div>

        <!-- 少量状态提示：仅展示千川主账号状态，罗盘账号与千川登录相互隔离，不在此处混显 -->
        <div v-if="selectedInfo" class="hint-row">
          <span class="pill" :class="selectedInfo.qianchuan_logged_in ? 'ok' : 'warn'">千川 {{ selectedInfo.qianchuan_logged_in ? '已登录' : '未登录' }}</span>
          <span v-if="selectedInfo.qianchuan_user" class="small muted">千川用户 {{ selectedInfo.qianchuan_user }}</span>
          <span v-if="qcOrgText(selectedInfo)" class="pill info">主体 {{ qcOrgText(selectedInfo) }}</span>
          <span v-else-if="selectedInfo.qianchuan_logged_in" class="pill warn">未识别到主体</span>
          <span class="small muted">罗盘账号与千川登录相互隔离，请在「账号分配」中单独设置</span>
        </div>

        <div v-if="!mainAccounts.length && accounts.length" class="alert info" style="display: block">
          还没有巨量账号：请先在上方「待分配」里把要跑的主账号点「设为巨量」。
        </div>

        <!-- 三步进度 -->
        <div v-if="pipeline.running || pipeline.stage" class="pipeline-progress">
          <div class="steps">
            <div v-for="s in stepItems" :key="s.key" class="step" :class="s.state">
              <span class="step-dot">
                <Icon :name="s.state === 'done' ? 'check' : (s.state === 'failed' ? 'close' : s.icon)" :size="13" />
              </span>
              <span>{{ s.label }}</span>
            </div>
          </div>
          <div class="row between">
            <span class="small">{{ pipelineBannerMessage || '准备中…' }}</span>
            <span v-if="pipeline.running" class="pill info"><span class="spinner"></span>执行中</span>
          </div>
          <div v-if="pipeline.running && taskProgress > 0" class="progress"><div :style="{ width: taskProgress + '%' }"></div></div>
        </div>

        <!-- 回传入口统一收敛为下方「一键补跑」，不再单独展示确认回传条 -->
        <div v-if="canUploadAgain && !pipeline.running" class="row tight">
          <button class="btn" @click="confirmUpload"><Icon name="upload" :size="15" />回传已下载的视频</button>
          <span class="small muted">仅回传当前任务已下载、尚未上传的视频</span>
        </div>
        <div v-if="(stat.failed + stat.rejected + stat.pending + missingTargets) > 0 && !pipeline.running" class="row tight" style="margin-top: 8px">
          <button class="btn primary" :disabled="rerunningIssues || pipeline.running" @click="rerunIssues">
            <Icon name="refresh" :size="14" />{{ rerunningIssues ? '自动处理中…' : `一键补跑（待处理 ${stat.failed + stat.rejected + stat.pending + missingTargets}）` }}
          </button>
        </div>
      </div>
    </section>

    <!-- ③ 结果 -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="chart" :size="16" />③ 结果</div>
          <div class="card-sub">每行 = 主账号 × 子账号 × 商品：取数、下载视频（同商品多子账号复用同一组视频）</div>
        </div>
        <div class="card-actions">
          <select v-if="tasks.length" v-model="currentTask" style="max-width: 280px" @change="onTaskChange">
            <option v-for="t in tasks.slice(0, 20)" :key="'tk-' + t.id" :value="t.id">
              {{ t.id }} · {{ fmtDate(t.date) }} · {{ t.status }}
            </option>
          </select>
          <button class="btn sm" :disabled="resultBusy || !currentTask" @click="refreshResult">
            <Icon name="refresh" :size="14" />{{ resultBusy ? '刷新中…' : '刷新' }}
          </button>
          <button class="btn sm danger" :disabled="!tasks.length" @click="openTaskManage"><Icon name="trash" :size="14" />任务管理</button>
          <button class="btn sm" :disabled="!currentTask" @click="openDetail"><Icon name="box" :size="14" />详细结果</button>
        </div>
      </div>
      <div class="card-body stack" style="gap: 12px">
        <div v-if="!currentTask" class="muted small">还没有任务，先在上方点击「一键开始」。</div>
        <template v-else>
          <div class="simple-stats">
            <div class="simple-stat">
              <div class="simple-stat-label">商品 / 子账号行</div>
              <div class="simple-stat-value">{{ stat.products }} <span class="small muted">商品 · {{ stat.subaccounts }} 行</span></div>
              <div class="simple-stat-hint">{{ fmtDate(detail?.task?.date) }}</div>
            </div>
            <div class="simple-stat">
              <div class="simple-stat-label">已下载视频（去重）</div>
              <div class="simple-stat-value">{{ stat.downloaded }}</div>
              <div class="simple-stat-hint">按商品×视频去重，多子账号复用</div>
            </div>
            <div class="simple-stat">
              <div class="simple-stat-label">已回传视频</div>
              <div class="simple-stat-value">{{ stat.uploaded }}</div>
              <div class="simple-stat-hint">真实上传成功 {{ stat.uploaded_only }} · 计划不可用跳过 {{ stat.skipped }}</div>
            </div>
            <div class="simple-stat" :class="{ warn: stat.pending + missingTargets > 0 }">
              <div class="simple-stat-label">待回传视频</div>
              <div class="simple-stat-value">{{ stat.pending }}</div>
              <div class="simple-stat-hint">
                共 {{ stat.pending }} 条待上传，涉及 {{ stat.pendingVideos }} 个视频（同视频多计划/多子账号分别计）<template v-if="missingTargets > 0">（另有 {{ missingTargets }} 个视频缺少回传目标，需补跑）</template>
              </div>
            </div>
            <div class="simple-stat" :class="{ warn: stat.rejected + stat.failed > 0 }">
              <div class="simple-stat-label">需要处理</div>
              <div class="simple-stat-value">{{ stat.rejected + stat.failed }}</div>
              <div class="simple-stat-hint">
                规格不符 {{ stat.rejected }} · 失败 {{ stat.failed }}<template v-if="stat.rejected + stat.failed > 0">（可点「一键补跑」自动处理）</template>
              </div>
            </div>
          </div>

          <div v-if="flows.length" class="list-toolbar result-toolbar">
            <div class="row tight result-filter-controls">
              <input
                v-model.trim="resultFilter.keyword"
                class="input result-search"
                type="search"
                placeholder="搜索商品名称 / ID / 子账号 / 上级千川账号"
              />
              <select v-model="resultFilter.org" class="result-filter-select" title="按上级千川账号筛选">
                <option value="">全部上级千川账号</option>
                <option v-for="o in filterOrgs" :key="'fo-' + o" :value="o">{{ o }}</option>
              </select>
              <select v-model="resultFilter.sub" class="result-filter-select" title="按子账号筛选">
                <option value="">全部子账号</option>
                <option v-for="o in filterSubaccounts" :key="'fs-' + o.value" :value="o.value">{{ o.label }}</option>
              </select>
              <select v-model="resultFilter.upload" class="result-filter-select" title="按回传状态筛选">
                <option value="">全部回传状态</option>
                <option v-for="o in filterUploadStatuses" :key="'fu-' + o" :value="o">{{ o }}</option>
              </select>
              <select v-model="resultFilter.download" class="result-filter-select" title="按下载状态筛选">
                <option value="">全部下载状态</option>
                <option v-for="o in filterDownloadStatuses" :key="'fd-' + o.value" :value="o.value">{{ o.label }}</option>
              </select>
              <button class="btn ghost sm" :disabled="!resultFilterActive" @click="resetResultFilters">
                <Icon name="refresh" :size="13" />重置
              </button>
            </div>
            <span class="small muted">筛选结果 {{ filteredRows.length }} / {{ resultRows.length }} 行</span>
          </div>
          <div v-if="flows.length" class="result-list">
            <div v-if="filteredRows.length" class="result-row result-head">
              <div class="col-shop">主账号 / 子账号</div>
              <div class="col-product">商品</div>
              <div class="col-fetch">取数（订单 / 消耗 / 成交）</div>
              <div class="col-video">下载视频（同商品复用，点击预览）</div>
              <div class="col-upload">回传最终状态（按子账号）</div>
            </div>
            <div v-for="row in pagedRows" :key="'row-' + row.key" class="result-row">
              <div class="col-shop">
                <div class="shop-main-card" :class="{ unknown: !rowParentAccountLabel(row) }">
                  <span class="shop-role-tag">主账号</span>
                  <span
                    class="shop-main-name"
                    :title="rowParentAccountLabel(row) ? rowParentAccountTitle(row) : '历史任务未保存子账号的上级组织，且无可用映射可回填'"
                  >{{ rowParentAccountLabel(row) || '主账号未知' }}</span>
                </div>
                <template v-if="row.account">
                  <div class="shop-sub-line">
                    <span class="shop-role-tag sub">子账号</span>
                    <span class="shop-sub-name">{{ row.account.advertiser_name || row.account.account || row.account.advertiser_id || '未归属' }}</span>
                  </div>
                  <div v-if="row.account.advertiser_id" class="cell-sub mono">{{ row.account.advertiser_id }}</div>
                </template>
                <div v-else class="cell-sub faint">无子账号</div>
              </div>
              <div class="col-product">
                <div class="cell-strong">{{ row.product_name || '未命名商品' }}</div>
                <div class="cell-sub mono">{{ row.product_id }}</div>
              </div>
              <div class="col-fetch">
                <div class="cell-strong">{{ fmtInt(row.fetch?.orders) }} 单</div>
                <div class="cell-sub">消耗 {{ fmtNum(row.fetch?.cost) }}</div>
                <div class="cell-sub">成交 {{ fmtNum(row.fetch?.gmv) }}</div>
              </div>
              <div class="col-video">
                <div class="row tight" style="gap: 8px">
                  <span class="pill" :class="flowPill(row.download?.status)">{{ flowLabel(row.download?.status) }}</span>
                  <span v-if="row.download?.status === 'no_data'" class="small muted">已跳过（商品级只下载一次，不重复重试）</span>
                  <span v-else class="small muted">{{ row.download?.video_count || 0 }} 个 · {{ fmtBytes(row.download?.video_bytes) }}</span>
                </div>
                <div v-if="row.flow?.download?.rank_category" class="cell-sub" style="color: var(--accent)">来源类目：{{ row.flow.download.rank_category }}</div>
                <div v-else-if="(row.download?.categories_checked || []).length" class="cell-sub faint" :title="(row.download?.categories_checked || []).join('、')">已查类目：{{ (row.download?.categories_checked || []).join('、') }}</div>
                <button
                  v-if="row.videos.length"
                  type="button"
                  class="video-fan"
                  :title="`共 ${row.videos.length} 个视频，点击预览（可切换上一个/下一个）`"
                  @click="openPreview(row, 0)"
                >
                  <span
                    v-for="(v, vi) in row.videos.slice(0, 5)"
                    :key="v.id || v.video_id || vi"
                    class="v-layer"
                    :style="fanStyle(vi)"
                  >
                    <video v-if="v.file_exists" :src="flowVideoUrl(v)" muted playsinline preload="metadata"></video>
                    <span v-else class="v-missing">无</span>
                  </span>
                  <span class="v-count">{{ row.videos.length }}</span>
                </button>
              </div>
              <div class="col-upload">
                <span class="pill" :class="row.upload?.final?.cls || flowPill(row.upload?.status)">{{ row.upload?.final?.label || flowLabel(row.upload?.status) }}</span>
                <div class="cell-sub" style="margin-top: 6px">
                  已完成 {{ (row.upload?.uploaded || 0) + (row.upload?.skipped || 0) }} / 应传 {{ row.upload?.target_total || row.upload?.video_total || 0 }} 条视频
                  · 已传 {{ row.upload?.uploaded || 0 }}
                  · 跳过 {{ row.upload?.skipped || 0 }}
                  · 失败 {{ (row.upload?.failed || 0) + (row.upload?.rejected_spec || 0) }}
                  · 待传 {{ (row.upload?.pending || 0) + (row.upload?.planned || 0) }}
                </div>
                <div v-if="row.videos.length" class="cell-sub faint">
                  {{ row.account ? '该子账号' : '本商品' }}共 {{ row.videos.length }} 个视频（同商品多子账号复用同一组视频）
                </div>
                <div v-else-if="Number(row.download?.video_count || 0) > 0" class="cell-sub faint">
                  视频明细未落库（下载记录 {{ row.download.video_count }} 个，沿用同日已完成任务）
                </div>
                <div
                  v-if="(row.upload?.target_total || 0) > row.videos.length && (row.fetch?.with_orders_plan_count || 0) > 1"
                  class="cell-sub faint"
                >
                  {{ row.fetch?.with_orders_plan_count || 0 }} 个有单计划 × 视频 = {{ row.upload.target_total }} 条视频（同视频多计划分别回传）
                </div>
                <div v-if="row.upload?.missing_videos > 0" class="cell-sub" style="color: var(--red)">
                  有 {{ row.upload.missing_videos }} 个视频未生成回传目标，请点「一键补跑」或「补跑回传」补齐
                </div>
                <div v-if="Number(row.upload?.ignored || 0) > 0" class="cell-sub faint">
                  已归档 {{ row.upload.ignored }} 条（对应计划不可用/已删除，无需回传）
                </div>
                <div
                  v-if="uploadSkipInfo(row.upload).count > 0"
                  class="cell-sub"
                  style="color: var(--accent)"
                  :title="uploadSkipInfo(row.upload).title"
                >
                  已跳过 {{ uploadSkipInfo(row.upload).count }} 条：{{ uploadSkipInfo(row.upload).text }}（按正常结束，不计失败）
                </div>
                <div v-if="(row.upload?.failed || 0) + (row.upload?.rejected_spec || 0) > 0" class="cell-sub" style="color: var(--red)">
                  失败 {{ row.upload?.failed || 0 }} · 规格不符 {{ row.upload?.rejected_spec || 0 }}
                </div>
                <div v-if="(row.upload?.issues || []).length" class="fail-explain">
                  <div class="fail-explain-title">失败说明（{{ row.upload.issues.length }} 条记录）</div>
                  <div
                    v-for="(it, ii) in row.upload.issues.slice(0, 3)"
                    :key="'fi-' + row.product_id + '-' + row.adv + '-' + ii"
                    class="fail-explain-line"
                  >
                    <span class="mono">{{ it.video_id || it.file || '-' }}</span>：{{ uploadIssueText(it) }}
                  </div>
                  <div v-if="row.upload.issues.length > 3" class="cell-sub">
                    另有 {{ row.upload.issues.length - 3 }} 条失败说明，请到「详细结果」查看
                  </div>
                </div>
              </div>
            </div>
            <div v-if="!filteredRows.length" class="filter-empty">
              <span class="small muted">没有符合筛选条件的行</span>
              <button class="btn sm" @click="resetResultFilters">重置筛选</button>
            </div>
            <!-- 分页 -->
            <div class="pager">
              <div class="small muted">共 {{ filteredRows.length }} 行{{ resultFilterActive ? `（筛选中，全部 ${resultRows.length} 行）` : '' }}（主账号 × 子账号 × 商品，共 {{ flows.length }} 个商品） · 视频去重 {{ stat.downloaded }} 个 · 第 {{ page }} / {{ totalPages }} 页</div>
              <div class="row tight">
                <select v-model.number="pageSize" class="pager-size" title="每页条数">
                  <option :value="10">10 条/页</option>
                  <option :value="20">20 条/页</option>
                  <option :value="50">50 条/页</option>
                </select>
                <button class="btn sm" :disabled="page <= 1" @click="page = 1">首页</button>
                <button class="btn sm" :disabled="page <= 1" @click="page -= 1">上一页</button>
                <span class="pager-num">{{ page }}</span>
                <button class="btn sm" :disabled="page >= totalPages" @click="page += 1">下一页</button>
                <button class="btn sm" :disabled="page >= totalPages" @click="page = totalPages">末页</button>
              </div>
            </div>
          </div>
          <EmptyState
            v-else-if="!resultBusy"
            icon="box"
            title="暂无结果数据"
            hint="点击上方「一键开始」后，每个商品的取数、下载视频和回传状态会一行展示在这里"
          />

        </template>
      </div>
    </section>

    <!-- 高级设置：默认折叠，保持主界面简洁 -->
    <details class="card advanced-card">
      <summary><Icon name="settings" :size="15" />高级设置（并发 / 运行环境 / 额度池）</summary>
      <div class="card-body stack" style="gap: 16px">
        <div class="adv-grid">
          <div>
            <div class="cell-strong" style="margin-bottom: 8px">并发设置</div>
            <div class="row tight">
              <label class="small muted">上传并发
                <select v-model.number="settings.upload_concurrency" :disabled="busy">
                  <option v-for="n in 6" :key="'u' + n" :value="n">{{ n }}</option>
                </select>
              </label>
              <label class="small muted">下载并发
                <select v-model.number="settings.download_concurrency" :disabled="busy">
                  <option v-for="n in 8" :key="'d' + n" :value="n">{{ n }}</option>
                </select>
              </label>
              <button class="btn sm" :disabled="busy" @click="saveSettings">保存</button>
            </div>
          </div>
          <div>
            <div class="cell-strong" style="margin-bottom: 8px">运行环境</div>
            <div class="kv"><span>驱动</span><b>{{ status?.driver || '-' }}</b></div>
            <div class="kv"><span>Chrome 端口</span><b>{{ status?.chrome_port || '-' }}</b></div>
            <div class="kv"><span>上传单批上限</span><b>{{ status?.upload_max ?? '-' }}</b></div>
          </div>
        </div>
        <div>
          <div class="cell-strong" style="margin-bottom: 8px">额度池（仅下载用）</div>
          <div class="table-wrap medium">
            <table>
              <thead>
                <tr><th>店铺</th><th>Profiles</th><th class="num">视频地址余量</th><th>来源</th><th>最后观测</th></tr>
              </thead>
              <tbody>
                <tr v-for="p in pools" :key="p.quota_key">
                  <td><div class="cell-strong">{{ p.shop_name || '-' }}</div></td>
                  <td class="mono small">{{ (p.profiles || []).join(', ') || '-' }}</td>
                  <td class="num"><span class="pill" :class="remClass(p.preview_remaining)">{{ quotaText(p.preview_remaining) }}</span></td>
                  <td class="small">{{ p.source || '-' }}</td>
                  <td class="muted small">{{ p.last_observed_at ? fmtRelative(p.last_observed_at) : '-' }}</td>
                </tr>
                <tr v-if="!pools.length"><td colspan="5" class="muted small" style="padding: 14px">暂无额度池数据</td></tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </details>

    <!-- 任务数据管理弹窗：多选任务后整体删除 -->
    <div v-if="showTaskManage" class="modal-backdrop" @click.self="showTaskManage = false">
      <div class="modal task-manage-modal">
        <div class="modal-head">
          <div>
            <div class="modal-title">任务数据管理</div>
            <div class="small muted" style="margin-top: 3px">勾选任务后整体删除：取数、商品、视频文件、回传记录、商品卡全部清除</div>
          </div>
          <button class="icon-btn" @click="showTaskManage = false"><Icon name="close" :size="17" /></button>
        </div>
        <div class="modal-body stack" style="gap: 12px">
          <div v-if="manageErr" class="alert error">{{ manageErr }}</div>
          <div v-if="manageMsg" class="alert ok">{{ manageMsg }}</div>
          <div class="row between" style="flex-wrap: wrap; gap: 8px">
            <label class="check">
              <input type="checkbox" :checked="manageAllChecked" @change="toggleAllManage" />全选（{{ manageTasks.length }} 个任务）
            </label>
            <div class="row tight">
              <span v-if="manageSelected.length" class="pill danger">已选 {{ manageSelected.length }} 个</span>
              <button class="btn danger sm" :disabled="!manageSelected.length || manageBusy" @click="deleteSelectedTasks">
                <Icon name="trash" :size="14" />{{ manageBusy ? '删除中…' : '删除选中任务全部数据' }}
              </button>
            </div>
          </div>
          <div v-if="!manageTasks.length" class="muted small" style="padding: 18px 0">暂无历史任务</div>
          <div v-else class="manage-list">
            <label
              v-for="t in manageTasks"
              :key="'mg-' + t.id"
              class="manage-item"
              :class="{ selected: manageSelected.includes(t.id), current: t.id === currentTask }"
            >
              <input type="checkbox" :checked="manageSelected.includes(t.id)" @change="toggleManageTask(t.id)" />
              <div class="grow" style="min-width: 0">
                <div class="cell-strong" style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                  <span>{{ fmtDate(t.date) }}</span>
                  <span class="pill">{{ t.status }}</span>
                  <span v-if="t.id === currentTask" class="pill info">当前展示</span>
                </div>
                <div class="mono small muted" style="margin-top: 2px">{{ t.id }}</div>
                <div v-if="t.message" class="small muted" style="margin-top: 3px">{{ String(t.message).slice(0, 120) }}</div>
              </div>
              <span class="small muted" style="white-space: nowrap">{{ t.created_at ? fmtRelative(t.created_at) : '' }}</span>
            </label>
          </div>
        </div>
      </div>
    </div>

    <!-- 视频预览弹窗：支持同一商品多个视频切换 -->
    <div v-if="previewVideo" class="video-modal" @click.self="closePreview">
      <div class="video-modal-box">
        <div class="row between" style="padding: 10px 14px">
          <div class="cell-strong">
            {{ previewCur?.author || '视频预览' }}
            <span class="muted small"> · {{ previewVideo.index + 1 }}/{{ previewVideo.videos.length }}</span>
          </div>
          <button class="btn ghost sm" @click="closePreview"><Icon name="close" :size="14" />关闭</button>
        </div>
        <video
          v-if="previewCur"
          :key="previewCur.id || previewCur.video_id"
          :src="flowVideoUrl(previewCur)"
          controls
          autoplay
          playsinline
          class="video-modal-player"
        ></video>
        <div class="row between" style="padding: 8px 14px; gap: 10px; flex-wrap: wrap">
          <div class="small muted">
            {{ previewVideo.product?.product_name || '' }} · {{ previewCur?.video_id }} · {{ fmtBytes(previewCur?.file_size) }}
          </div>
          <div v-if="previewVideo.videos.length > 1" class="row tight">
            <button class="btn ghost sm" @click="stepPreview(-1)">上一个</button>
            <button class="btn ghost sm" @click="stepPreview(1)">下一个</button>
          </div>
        </div>
        <div v-if="isAuthExpiredSkipped(previewCur)" class="small" style="padding: 0 14px 10px; color: var(--accent)">
          {{ previewCur.upload_message || '页面提示「以下全域投放授权已失效，相关全域投放不可用」：已自动跳过该计划素材上传，按正常结束处理（不计入未完成上传，无需重试）' }}
        </div>
        <div v-if="isPlanSkipped(previewCur)" class="small" style="padding: 0 14px 10px; color: var(--accent)">
          {{ previewCur.upload_message || '该视频所属计划已暂停/已删除/已停止全域投放：已自动跳过上传，按正常结束处理（不计入失败，无需重试）' }}
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.pipeline-page .assign-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 10px;
}
.assign-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 13px 15px;
  border: 1px solid var(--border);
  border-radius: 13px;
  background: var(--bg-soft);
}
.suggest {
  margin-top: 6px;
  font-size: 11px;
  color: var(--faint);
}
.assign-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.pipeline-details > summary {
  cursor: pointer;
}
.assigned-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 11px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--bg-soft);
}
.run-row {
  display: flex;
  align-items: flex-end;
  gap: 12px;
  flex-wrap: wrap;
}
/* 结果列表：flex 行布局，间距放宽，充分利用右侧空间 */
.result-list {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--border);
  border-radius: 14px;
  overflow: hidden;
  background: var(--bg-soft);
}
.result-toolbar {
  padding: 10px 14px;
}
.result-filter-controls {
  flex: 1 1 auto;
  flex-wrap: wrap;
  gap: 8px;
}
.result-search {
  width: 260px;
  max-width: 100%;
}
.result-filter-select {
  width: 150px;
  max-width: 100%;
}
.filter-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 28px 22px;
}
.result-row {
  display: flex;
  align-items: flex-start;
  gap: 22px;
  padding: 18px 22px;
  border-bottom: 1px solid var(--border);
}
.result-row:last-child {
  border-bottom: none;
}
.result-row.result-head {
  padding: 11px 22px;
  background: var(--surface-2);
  font-size: 11.5px;
  color: var(--muted);
  letter-spacing: 0.02em;
}
.result-row .col-shop { flex: 0 0 205px; min-width: 0; }
/* 主账号置顶高亮：用蓝底卡片 + 角色标签，和子账号层级区分开 */
.shop-main-card {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 7px;
  padding: 6px 8px;
  border: 1px solid var(--accent-line);
  border-radius: 8px;
  background: var(--accent-soft);
}
.shop-role-tag {
  flex: 0 0 auto;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--accent);
  color: #fff;
  font-size: 10px;
  font-weight: 650;
  line-height: 1.5;
  letter-spacing: 0.02em;
}
.shop-main-card.unknown {
  border-color: rgba(239, 68, 68, 0.4);
  background: rgba(239, 68, 68, 0.08);
}
.shop-main-card.unknown .shop-role-tag { background: var(--red); }
.shop-main-card.unknown .shop-main-name { color: var(--red); font-weight: 650; }
.shop-role-tag.sub {
  background: var(--surface-2);
  color: var(--muted);
  border: 1px solid var(--border);
}
.shop-main-name {
  color: var(--text);
  font-size: 13.5px;
  font-weight: 700;
  line-height: 1.35;
  word-break: break-all;
}
.shop-sub-line {
  display: flex;
  align-items: center;
  gap: 6px;
}
.shop-sub-name {
  color: var(--text);
  font-size: 12px;
  font-weight: 560;
  line-height: 1.4;
  word-break: break-all;
}
.result-row .col-product { flex: 1.15; min-width: 190px; }
.result-row .col-fetch { flex: 0 0 145px; }
.result-row .col-video { flex: 0 0 200px; }
.result-row .col-upload { flex: 1; min-width: 200px; }
/* 回传失败说明：把平台画面上的失败原因直接展示在商品行里 */
.fail-explain {
  margin-top: 8px;
  padding: 8px 10px;
  border: 1px solid rgba(239, 68, 68, 0.35);
  border-radius: 8px;
  background: rgba(239, 68, 68, 0.08);
  color: var(--red);
  font-size: 12px;
  line-height: 1.55;
  word-break: break-word;
}
.fail-explain-title {
  font-weight: 650;
  margin-bottom: 2px;
}
.fail-explain-line + .fail-explain-line {
  margin-top: 4px;
}
.result-line + .result-line {
  margin-top: 8px;
}
/* 分页栏 */
.pager {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 14px 18px;
  background: var(--surface-2);
  border-top: 1px solid var(--border);
}
.pager-size {
  height: 30px;
  padding: 0 8px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--text);
  font-size: 12px;
}
.pager-num {
  min-width: 28px;
  height: 28px;
  padding: 0 8px;
  border-radius: 8px;
  display: inline-grid;
  place-items: center;
  font-size: 12px;
  font-weight: 650;
  color: #fff;
  background: var(--accent);
}
.task-manage-modal {
  width: min(780px, 96vw);
}
.manage-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.manage-item {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--bg-soft);
  cursor: pointer;
}
.manage-item.selected {
  border-color: var(--accent);
  background: var(--surface-2);
}
.manage-item.current {
  box-shadow: inset 3px 0 0 var(--accent);
}
.manage-item input[type="checkbox"] {
  margin-top: 3px;
}
/* 视频花样重叠：多个视频叠在同一个位置，带轻微位移与旋转 */
.video-fan {
  position: relative;
  width: 76px;
  height: 76px;
  margin-top: 10px;
  padding: 0;
  border: none;
  background: transparent;
  cursor: pointer;
}
.v-layer {
  position: absolute;
  left: 10px;
  top: 10px;
  width: 56px;
  height: 56px;
  border-radius: 11px;
  overflow: hidden;
  border: 2px solid var(--surface);
  background: var(--surface-2);
  box-shadow: 0 6px 14px -6px rgba(0, 0, 0, 0.7);
  transform: translate(var(--fx), var(--fy)) rotate(var(--fr));
  transition: transform 0.18s ease;
}
.video-fan:hover .v-layer {
  transform: translate(calc(var(--fx) * 1.7), calc(var(--fy) * 1.7)) rotate(calc(var(--fr) * 1.25)) scale(1.03);
}
.v-layer video {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.v-missing {
  display: grid;
  place-items: center;
  width: 100%;
  height: 100%;
  font-size: 10px;
  color: var(--faint);
}
.v-count {
  position: absolute;
  right: -2px;
  bottom: 0;
  min-width: 20px;
  height: 20px;
  padding: 0 5px;
  border-radius: 999px;
  display: grid;
  place-items: center;
  font-size: 10.5px;
  font-weight: 650;
  color: #fff;
  background: var(--accent);
  border: 2px solid var(--surface);
  z-index: 10;
}
@media (max-width: 1100px) {
  .result-row {
    flex-wrap: wrap;
    gap: 14px;
  }
  .result-row .col-shop,
  .result-row .col-product,
  .result-row .col-fetch,
  .result-row .col-video,
  .result-row .col-upload {
    flex: 1 1 220px;
  }
  .result-row.result-head {
    display: none;
  }
}
.video-modal {
  position: fixed;
  inset: 0;
  z-index: 200;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: rgba(0, 0, 0, 0.74);
}
.video-modal-box {
  width: min(520px, 92vw);
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-radius: 14px;
  overflow: hidden;
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, 0.9);
}
.video-modal-player {
  width: 100%;
  max-height: 70vh;
  display: block;
  background: #000;
}
.run-row .field {
  min-width: 150px;
}
.hint-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.pipeline-progress {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 16px;
  border: 1px solid var(--border);
  border-radius: 13px;
  background: var(--bg-soft);
}
.steps {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.step {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 5px 11px 5px 6px;
  border-radius: 999px;
  border: 1px solid var(--border);
  font-size: 12px;
  color: var(--muted);
}
.step-dot {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  background: var(--surface-2);
}
.step.running {
  border-color: var(--accent-line);
  color: #dbe7ff;
  background: var(--accent-soft);
}
.step.running .step-dot { color: var(--accent); }
.step.done {
  border-color: rgba(45, 212, 167, 0.3);
  color: #8ff3d8;
  background: var(--green-soft);
}
.step.done .step-dot { color: var(--green); }
.step.failed {
  border-color: rgba(243, 108, 116, 0.3);
  color: #ffb4b9;
  background: var(--red-soft);
}
.step.failed .step-dot { color: var(--red); }
.confirm-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 14px 16px;
  border: 1px solid rgba(246, 181, 69, 0.35);
  border-radius: 13px;
  background: var(--amber-soft);
}
.advanced-card > summary {
  cursor: pointer;
  padding: 14px 20px;
  font-size: 13px;
  color: var(--muted);
  display: flex;
  align-items: center;
  gap: 8px;
}
.adv-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 18px;
}
</style>
