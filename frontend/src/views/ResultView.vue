<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatCard from '../components/StatCard.vue'
import StatusPill from '../components/StatusPill.vue'
import EmptyState from '../components/EmptyState.vue'
import { jget, fmtNum, fmtBytes, fmtDate, fmtInt, fmtTime } from '../api'

const route = useRoute()
const router = useRouter()

const tasks = ref([])
const current = ref('')
const loading = ref(false)
const err = ref('')
const flows = ref([])
// 更多明细（默认折叠，保持主界面简洁）
const plans = ref([])
const materials = ref([])
const materialsAgg = ref([])
const accountStats = ref([])

const search = ref('')
const statusFilter = ref('')
const page = ref(1)
const pageSize = ref(10)
const previewVideo = ref(null)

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

const taskInfo = computed(() => tasks.value.find((t) => t.id === current.value) || {})

// 回传统计口径与工作台一致：按「子账号 × 计划 × 视频」目标条次汇总，不做视频去重；
// 跳过（计划已暂停/已删除/已停止全域投放/授权失效）单独统计，不计入已回传/失败。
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
function mergeSkipReasons(target, src) {
  for (const [k, v] of Object.entries(src || {})) {
    const n = Number(v) || 0
    if (n > 0) target[k] = (target[k] || 0) + n
  }
  return target
}
function skipReasonsText(reasons) {
  return Object.entries(reasons || {})
    .map(([k, n]) => [k, Number(n) || 0])
    .filter(([, n]) => n > 0)
    .map(([k, n]) => `${k} ${n} 条`)
    .join('、') || '计划不可用'
}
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
function accountUploadSummary(f, a, videos) {
  if (!a) {
    const u = f.upload || {}
    const issues = Array.isArray(u.issues) ? u.issues : []
    const reasons = {}
    let ignored = 0
    for (const v of videos) {
      const st = String(v.upload_status || '')
      if (st === 'skipped_already_present' || st === 'skipped') {
        const rk = skipReasonTitle(v.upload_message)
        reasons[rk] = (reasons[rk] || 0) + 1
      } else if (st === 'ignored') ignored += 1
    }
    const summary = {
      ...u,
      target_total: Math.max(0, (Number(u.video_total) || 0) - ignored),
      ignored,
      skip_reasons: reasons,
      self_heal: issues.filter((it) => !it.issue_frozen).length,
      frozen: issues.filter((it) => it.issue_frozen).length,
    }
    summary.final = finalUploadState(summary)
    return summary
  }
  const adv = String(a.advertiser_id || '')
  const issues = (Array.isArray(f?.upload?.issues) ? f.upload.issues : [])
    .filter((it) => !it.advertiser_id || String(it.advertiser_id) === adv)
  const ts = a.upload_targets && Number(a.upload_targets.total) > 0 ? a.upload_targets : null
  let uploaded = 0
  let skipped = 0
  let rejected = 0
  let failed = 0
  let planned = 0
  let pending = 0
  let ignored = 0
  const skipReasons = {}
  if (ts) {
    uploaded = Number(ts.uploaded) || 0
    skipped = Number(ts.skipped) || 0
    rejected = Number(ts.rejected_spec) || 0
    failed = Number(ts.failed) || 0
    pending = Number(ts.pending) || 0
    if (ts.skip_reasons && typeof ts.skip_reasons === 'object') mergeSkipReasons(skipReasons, ts.skip_reasons)
  } else {
    for (const v of videos) {
      const st = String(v.upload_status || '')
      if (st === 'uploaded' || st === 'verified') uploaded += 1
      else if (st === 'skipped_already_present' || st === 'skipped') {
        skipped += 1
        const rk = skipReasonTitle(v.upload_message)
        skipReasons[rk] = (skipReasons[rk] || 0) + 1
      }
      else if (st === 'rejected_spec') rejected += 1
      else if (st === 'failed') failed += 1
      else if (st === 'planned') planned += 1
      else if (st === 'ignored') ignored += 1
      else pending += 1
    }
  }
  // 已归档（计划不可用被忽略）的视频不作为应传目标；无目标数据时按有效视频数计
  const targetTotal = ts ? Number(ts.total) || 0 : Math.max(0, videos.length - ignored)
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
  const summary = {
    status,
    video_total: videos.length,
    target_total: targetTotal,
    uploaded,
    skipped,
    rejected_spec: rejected,
    failed,
    planned,
    pending,
    ignored,
    skip_reasons: skipReasons,
    self_heal: ts && ts.self_heal !== undefined ? Number(ts.self_heal) || 0 : issueSelfHeal,
    frozen: ts && ts.frozen !== undefined ? Number(ts.frozen) || 0 : issueFrozen,
    missing_videos: ts ? Number(ts.missing_videos) || 0 : 0,
    issues,
    message: f.upload?.message || '',
  }
  summary.final = finalUploadState(summary)
  return summary
}
// 商品行展示的账号列表：与工作台 resultRows 完全一致（有单/有目标/有视频/有回传数据）
function activeAccountsOf(f) {
  const allAccts = (f.accounts || []).filter(
    (a) => a && (a.advertiser_id || a.advertiser_name || a.account))
  const activeAccts = allAccts.filter((a) => Number(a.orders) > 0
    || Number(a.upload_targets?.total || 0) > 0
    || Number(a.video_count || 0) > 0
    || Number(a.uploaded_video_count || 0) > 0
    || Number(a.failed_video_count || 0) > 0)
  return activeAccts.length ? activeAccts : allAccts
}
// 商品行回传统计：汇总该商品所有有数据子账号的目标级状态（与工作台逐行相加完全一致）
function productUpload(f) {
  const accts = activeAccountsOf(f)
  const advSet = new Set(accts.map((a) => String(a.advertiser_id || '')))
  const issues = (Array.isArray(f?.upload?.issues) ? f.upload.issues : [])
    .filter((it) => !accts.length || !it.advertiser_id || advSet.has(String(it.advertiser_id)))
  if (!accts.length) return accountUploadSummary(f, null, accountRowVideos(f, ''))
  let uploaded = 0
  let skipped = 0
  let rejected = 0
  let failed = 0
  let planned = 0
  let pending = 0
  let ignored = 0
  let targetTotal = 0
  let selfHeal = 0
  let frozen = 0
  let missing = 0
  const skipReasons = {}
  for (const a of accts) {
    const u = accountUploadSummary(f, a, accountRowVideos(f, String(a.advertiser_id || '')))
    uploaded += Number(u.uploaded) || 0
    skipped += Number(u.skipped) || 0
    rejected += Number(u.rejected_spec) || 0
    failed += Number(u.failed) || 0
    planned += Number(u.planned) || 0
    pending += Number(u.pending) || 0
    ignored += Number(u.ignored) || 0
    targetTotal += Number(u.target_total) || 0
    selfHeal += Number(u.self_heal) || 0
    frozen += Number(u.frozen) || 0
    missing += Number(u.missing_videos) || 0
    mergeSkipReasons(skipReasons, u.skip_reasons)
  }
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
  const summary = {
    status,
    target_total: targetTotal,
    uploaded,
    skipped,
    rejected_spec: rejected,
    failed,
    planned,
    pending,
    ignored,
    skip_reasons: skipReasons,
    self_heal: selfHeal,
    frozen,
    missing_videos: missing,
    issues,
    message: f.upload?.message || '',
  }
  summary.final = finalUploadState(summary)
  return summary
}
const uploadByProduct = computed(() => {
  const m = new Map()
  for (const f of flows.value) m.set(f.product_id, productUpload(f))
  return m
})
function uploadOf(f) {
  return uploadByProduct.value.get(f.product_id) || productUpload(f)
}
// 每个商品行展示的「账号 + 该账号目标级统计」：账号列与汇总同源，避免两处数字不一致
const flowAccountsMap = computed(() => {
  const m = new Map()
  for (const f of flows.value) {
    const list = activeAccountsOf(f).map((a) => ({
      account: a,
      upload: accountUploadSummary(f, a, accountRowVideos(f, String(a.advertiser_id || ''))),
    }))
    m.set(f.product_id, list)
  }
  return m
})
function flowAccountsOf(f) {
  return flowAccountsMap.value.get(f.product_id) || []
}

const stat = computed(() => {
  // 已下载视频（去重）：按 (商品ID, 视频ID) 统计，同商品多子账号复用只算一次；
  // 已回传/待传/异常：按子账号×计划×视频目标条次汇总，不做视频去重，跳过单列。
  let downloaded = 0
  for (const f of flows.value) {
    const ids = new Set()
    for (const v of (Array.isArray(f.videos) ? f.videos : [])) {
      const k = v.video_id || v.id || ''
      if (k) ids.add(String(k))
    }
    // 有视频明细时按去重明细计；无明细但沿用同日已完成任务记录时按记录数计，与行内下载数一致
    downloaded += ids.size || (Number(f.download?.video_count) || 0)
  }
  let uploaded = 0
  let skipped = 0
  let rejected = 0
  let failed = 0
  let pending = 0
  let pendingVideos = 0
  let missing = 0
  for (const f of flows.value) {
    const up = uploadOf(f)
    uploaded += Number(up.uploaded) || 0
    skipped += Number(up.skipped) || 0
    rejected += Number(up.rejected_spec) || 0
    failed += Number(up.failed) || 0
    pending += (Number(up.pending) || 0) + (Number(up.planned) || 0)
    pendingVideos += Number(f.upload?.pending_video_count) || 0
    missing += Number(up.missing_videos) || 0
  }
  return { products: flows.value.length, downloaded, uploaded, skipped, rejected, failed, pending, pendingVideos, missing }
})

const filteredFlows = computed(() => {
  const q = search.value.trim().toLowerCase()
  return flows.value.filter((f) => {
    const up = uploadOf(f)
    const pend = (Number(up.pending) || 0) + (Number(up.planned) || 0)
    const bad = (Number(up.failed) || 0) + (Number(up.rejected_spec) || 0)
    const miss = Number(up.missing_videos) || 0
    if (statusFilter.value === 'pending' && !pend && !miss) return false
    if (statusFilter.value === 'problem' && !bad) return false
    if (statusFilter.value === 'done' && !((Number(up.uploaded) || 0) > 0 && !pend && !bad && !miss)) return false
    if (!q) return true
    const hay = [
      f.product_id, f.product_name, f.main_account, up.final?.label,
      ...flowAccountsOf(f).flatMap(({ account: a }) => [
        a.advertiser_id, a.advertiser_name, a.account, a.org_name, a.ebpid,
      ]),
      // 商品级共享视频：advertiser_name 可能是「共享账号：店1 / 店2」或为空（多账号共用）
      ...(f.videos || []).flatMap((v) => [
        v.advertiser_name, v.account,
        ...(Array.isArray(v.advertiser_ids) ? v.advertiser_ids : []),
        (!v.advertiser_name && !v.account && !v.advertiser_id) ? '商品级共享/多账号' : '',
      ]),
    ].filter(Boolean).join(' ').toLowerCase()
    return hay.includes(q)
  })
})
const totalPages = computed(() => Math.max(1, Math.ceil(filteredFlows.value.length / pageSize.value)))
const pagedFlows = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return filteredFlows.value.slice(start, start + pageSize.value)
})
watch([search, statusFilter, pageSize], () => { page.value = 1 })
watch(totalPages, (n) => { if (page.value > n) page.value = n })

// 重叠缩略图（与工作台一致的展示方式）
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
function videoUrl(v) {
  return v?.preview_url || `/api/tasks/${current.value}/videos/record/${v?.id}/file`
}
const previewCur = computed(() => {
  const p = previewVideo.value
  if (!p || !p.videos.length) return null
  return p.videos[p.index] || null
})
function openPreview(f) {
  const list = (f?.videos || []).filter((v) => v.file_exists)
  if (!list.length) return
  previewVideo.value = { product: f, videos: list, index: 0 }
}
function stepPreview(delta) {
  const p = previewVideo.value
  if (!p || p.videos.length < 2) return
  p.index = (p.index + delta + p.videos.length) % p.videos.length
}

const UP_LABELS = {
  pending: '待回传', planned: '待执行', failed: '上传失败', rejected_spec: '规格不符',
  uploaded: '已上传', verified: '已核验', skipped_already_present: '已跳过（计划不可用）', skipped: '已跳过',
}
function upLabel(s) {
  return UP_LABELS[String(s || '')] || String(s || '待回传')
}

function planMat(p) {
  const m = {}
  for (const a of materialsAgg.value || []) m[`${a.ad_id || ''}::${a.product_id || ''}`] = a
  return m[`${p.ad_id || ''}::${p.product_id || ''}`]
}
function aggStatus(row) {
  if (!row) return '-'
  if (row.failed) return 'failed'
  if (row.uploaded) return 'uploaded'
  const keys = Object.keys(row.counts || {})
  return keys.length ? keys[0] : '-'
}
function fmtUpdated(v) {
  if (!v) return '-'
  if (typeof v === 'number' || /^\d+$/.test(String(v))) return fmtTime(Number(v))
  return String(v)
}

async function loadTasks() {
  const t = await jget('/api/tasks')
  tasks.value = Array.isArray(t) ? t : (t.tasks || [])
  const q = route.query.task
  current.value = q ? String(q) : (tasks.value[0]?.id || '')
  if (current.value) await loadCurrent()
}
async function loadCurrent() {
  if (!current.value) {
    flows.value = []
    return
  }
  loading.value = true
  err.value = ''
  page.value = 1
  try {
    const [f, p, m, s] = await Promise.all([
      jget(`/api/tasks/${current.value}/product-flows`),
      jget(`/api/tasks/${current.value}/plans`).catch(() => null),
      jget(`/api/tasks/${current.value}/materials`).catch(() => null),
      jget(`/api/tasks/${current.value}/stats/by-account`).catch(() => null),
    ])
    flows.value = f?.products || []
    plans.value = p?.plans || []
    materials.value = m?.materials || []
    materialsAgg.value = m?.aggregate || []
    accountStats.value = s?.accounts || []
  } catch (e) {
    err.value = e.message
  } finally {
    loading.value = false
  }
}
function openVideos() {
  router.push({ path: '/videos', query: { task: current.value } })
}

onMounted(async () => {
  try {
    await loadTasks()
  } catch (e) {
    err.value = e.message
  }
})
</script>

<template>
  <div class="page">
    <PageHeader
      title="详细结果"
      subtitle="按商品查看取数、视频与目标级回传状态（与工作台同口径）；更多账号/计划/素材明细折叠在底部。"
      icon="chart"
    >
      <template #actions>
        <button class="btn" :disabled="!current" @click="openVideos"><Icon name="video" :size="15" />视频库</button>
        <button class="btn" :disabled="loading || !current" @click="loadCurrent">
          <Icon name="refresh" :size="15" />{{ loading ? '加载中…' : '刷新' }}
        </button>
      </template>
    </PageHeader>

    <div v-if="err" class="alert error">{{ err }}</div>

    <section class="card">
      <div class="card-body" style="padding: 14px 20px">
        <div class="form-row" style="align-items: flex-end">
          <div class="field grow" style="min-width: 260px">
            <label>任务</label>
            <select v-model="current" @change="loadCurrent">
              <option value="">请选择任务</option>
              <option v-for="t in tasks" :key="t.id" :value="t.id">{{ t.id }} · {{ fmtDate(t.date) }} · {{ t.status }}</option>
            </select>
          </div>
          <div v-if="taskInfo.id" class="row tight" style="padding-bottom: 4px; flex-wrap: wrap">
            <StatusPill :value="taskInfo.status" />
            <span class="pill">{{ fmtDate(taskInfo.date) }}</span>
            <span v-if="taskInfo.message" class="small muted" style="max-width: 360px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">{{ taskInfo.message }}</span>
          </div>
        </div>
      </div>
    </section>

    <div class="stat-grid four">
      <StatCard label="商品数" :value="fmtInt(stat.products)" hint="每个商品ID一行" icon="box" tone="cyan" />
      <StatCard label="已下载视频" :value="fmtInt(stat.downloaded)" hint="按商品ID×视频ID去重（同商品多子账号复用只算一次）" icon="video" tone="violet" />
      <StatCard label="已回传视频" :value="fmtInt(stat.uploaded)" :hint="`真实上传成功，不含计划不可用跳过 ${stat.skipped}`" icon="upload" tone="green" />
      <StatCard
        label="待回传 / 异常"
        :value="`${stat.pending} / ${stat.rejected + stat.failed}`"
        :hint="stat.missing > 0 ? `待回传 ${stat.pending} 条（涉及 ${stat.pendingVideos} 个视频）/ 规格不符与失败；另有 ${stat.missing} 个视频缺少回传目标（需补跑）` : `待回传 ${stat.pending} 条（涉及 ${stat.pendingVideos} 个视频）/ 规格不符与失败（原因见下方商品行）`"
        icon="alert"
        tone="amber"
      />
    </div>

    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="box" :size="16" />商品结果</div>
          <div class="card-sub">每行一个商品：店铺/子账号（含上级千川组织与目标统计）、取数、下载视频、回传状态；点击重叠缩略图可直接预览</div>
        </div>
        <div class="card-actions">
          <input v-model="search" class="input" style="width: 220px" placeholder="搜索商品 / 店铺" />
          <select v-model="statusFilter" style="width: 130px">
            <option value="">全部状态</option>
            <option value="pending">待回传</option>
            <option value="problem">有异常</option>
            <option value="done">已完成</option>
          </select>
        </div>
      </div>

      <div v-if="pagedFlows.length" class="result-list">
        <div class="result-row result-head">
          <div class="col-shop">店铺 / 子账号</div>
          <div class="col-product">商品</div>
          <div class="col-fetch">取数（订单 / 消耗 / 成交）</div>
          <div class="col-video">下载视频（点击预览）</div>
          <div class="col-upload">回传状态</div>
        </div>
        <div v-for="f in pagedFlows" :key="'flow-' + f.product_id" class="result-row">
          <div class="col-shop">
            <template v-if="flowAccountsOf(f).length">
              <div v-for="rowAcc in flowAccountsOf(f)" :key="(rowAcc.account.advertiser_id || '') + '|' + f.product_id" class="result-line">
                <div class="cell-strong">{{ rowAcc.account.advertiser_name || rowAcc.account.account || rowAcc.account.advertiser_id || '未归属' }}</div>
                <div v-if="rowAcc.account.advertiser_id" class="cell-sub mono">{{ rowAcc.account.advertiser_id }}</div>
                <div v-if="rowAcc.account.org_name || rowAcc.account.ebpid" class="cell-sub">上级：{{ rowAcc.account.org_name || rowAcc.account.ebpid }}</div>
                <div v-if="Number(rowAcc.upload.target_total || 0) > 0 || Number(rowAcc.upload.video_total || 0) > 0" class="cell-sub">
                  已传 {{ rowAcc.upload.uploaded || 0 }} / 应传 {{ rowAcc.upload.target_total || 0 }} 条视频
                  <template v-if="Number(rowAcc.upload.skipped || 0) > 0"> · 跳过 {{ rowAcc.upload.skipped }}</template>
                  <template v-if="(Number(rowAcc.upload.pending || 0) + Number(rowAcc.upload.planned || 0)) > 0">
                    · 待传 {{ (Number(rowAcc.upload.pending) || 0) + (Number(rowAcc.upload.planned) || 0) }}
                  </template>
                  <template v-if="(Number(rowAcc.upload.failed || 0) + Number(rowAcc.upload.rejected_spec || 0)) > 0">
                    · 异常 {{ (Number(rowAcc.upload.failed) || 0) + (Number(rowAcc.upload.rejected_spec) || 0) }}
                  </template>
                  <template v-if="Number(rowAcc.upload.ignored || 0) > 0"> · 已归档 {{ rowAcc.upload.ignored }}</template>
                </div>
              </div>
            </template>
            <span v-else class="faint small">-</span>
          </div>
          <div class="col-product">
            <div class="cell-strong">{{ f.product_name || '未命名商品' }}</div>
            <div class="cell-sub mono">{{ f.product_id }}</div>
          </div>
          <div class="col-fetch">
            <div class="cell-strong">{{ fmtInt(f.fetch?.orders) }} 单</div>
            <div class="cell-sub">消耗 {{ fmtNum(f.fetch?.cost) }}</div>
            <div class="cell-sub">成交 {{ fmtNum(f.fetch?.gmv) }}</div>
          </div>
          <div class="col-video">
            <div class="row tight" style="gap: 8px">
              <span class="pill" :class="flowPill(f.download?.status)">{{ flowLabel(f.download?.status) }}</span>
              <span v-if="f.download?.status === 'no_data'" class="small muted">已跳过（商品级只下载一次，不重复重试）</span>
              <span v-else class="small muted">{{ f.download?.video_count || 0 }} 个 · {{ fmtBytes(f.download?.video_bytes) }}</span>
            </div>
            <div v-if="!(f.videos || []).length && Number(f.download?.video_count || 0) > 0" class="cell-sub faint">
              视频明细未落库（沿用同日已完成任务记录 {{ f.download.video_count }} 个）
            </div>
            <div v-if="f.download?.rank_category" class="cell-sub" style="color: var(--accent)">来源类目：{{ f.download.rank_category }}</div>
            <div v-else-if="(f.download?.categories_checked || []).length" class="cell-sub faint" :title="(f.download?.categories_checked || []).join('、')">已查类目：{{ (f.download?.categories_checked || []).join('、') }}</div>
            <button
              v-if="(f.videos || []).length"
              type="button"
              class="video-fan"
              :title="`共 ${f.videos.length} 个视频，点击预览`"
              @click="openPreview(f)"
            >
              <span
                v-for="(v, vi) in f.videos.slice(0, 5)"
                :key="v.id || v.video_id || vi"
                class="v-layer"
                :style="fanStyle(vi)"
              >
                <video v-if="v.file_exists" :src="videoUrl(v)" muted playsinline preload="metadata"></video>
                <span v-else class="v-missing">无</span>
              </span>
              <span class="v-count">{{ f.videos.length }}</span>
            </button>
          </div>
          <div class="col-upload">
            <span class="pill" :class="uploadOf(f).final.cls">{{ uploadOf(f).final.label }}</span>
            <div class="cell-sub" style="margin-top: 6px">
              已传 {{ uploadOf(f).uploaded }} / 应传 {{ uploadOf(f).target_total }} 条视频 · 跳过 {{ uploadOf(f).skipped }} · 待传 {{ (Number(uploadOf(f).pending) || 0) + (Number(uploadOf(f).planned) || 0) }}
            </div>
            <div v-if="(Number(uploadOf(f).failed) || 0) + (Number(uploadOf(f).rejected_spec) || 0) > 0" class="cell-sub" style="color: var(--red)">
              失败 {{ uploadOf(f).failed || 0 }} · 规格不符 {{ uploadOf(f).rejected_spec || 0 }}
            </div>
            <div v-if="Number(uploadOf(f).missing_videos || 0) > 0" class="cell-sub" style="color: var(--red)">
              目标不完整：缺 {{ uploadOf(f).missing_videos }} 个视频的回传目标
            </div>
            <div v-if="Number(uploadOf(f).skipped || 0) > 0" class="cell-sub" style="color: var(--accent)">
              已跳过 {{ uploadOf(f).skipped }} 条：{{ skipReasonsText(uploadOf(f).skip_reasons) }}（按正常结束，不计失败）
            </div>
            <div v-if="Number(uploadOf(f).ignored || 0) > 0" class="cell-sub faint">
              已归档 {{ uploadOf(f).ignored }} 条（对应计划不可用/已删除，无需回传）
            </div>
            <div v-if="(uploadOf(f).issues || []).length" class="fail-explain">
              <div class="fail-explain-title">失败说明（{{ uploadOf(f).issues.length }} 条记录）</div>
              <div
                v-for="(it, ii) in uploadOf(f).issues"
                :key="'fi-' + f.product_id + '-' + ii"
                class="fail-explain-line"
              >
                <span class="mono">{{ it.video_id || it.file || '-' }}</span>：{{ uploadIssueText(it) }}
              </div>
            </div>
          </div>
        </div>
        <div class="pager">
          <div class="small muted">共 {{ filteredFlows.length }} 个商品 · 第 {{ page }} / {{ totalPages }} 页</div>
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
        v-else
        icon="box"
        :title="loading ? '加载中…' : '暂无商品结果'"
        :hint="flows.length ? '当前搜索/筛选没有匹配商品' : '先在工作台执行一次任务，结果会显示在这里'"
      />
    </section>

    <!-- 更多明细默认折叠，避免主页面杂乱 -->
    <details class="card advanced-card">
      <summary><Icon name="layers" :size="15" />更多明细（按账号 / 计划 / 回传素材）</summary>
      <div class="card-body stack" style="gap: 18px">
        <div>
          <div class="cell-strong" style="margin-bottom: 8px">按账号统计（下载口径，非回传条次）</div>
          <div class="table-wrap medium">
            <table>
              <thead>
                <tr><th>账号</th><th class="num">商品数</th><th class="num">视频数</th><th class="num">大小</th><th class="num">下载完成</th><th class="num">下载失败</th><th>最后更新</th></tr>
              </thead>
              <tbody>
                <tr v-for="a in accountStats" :key="a.account">
                  <td>{{ a.account || '商品级共享/多账号' }}</td>
                  <td class="num">{{ a.products || 0 }}</td>
                  <td class="num">{{ a.videos || 0 }}</td>
                  <td class="num">{{ fmtBytes(a.bytes) }}</td>
                  <td class="num">{{ a.done_downloads || 0 }}</td>
                  <td class="num">{{ a.failed_downloads || 0 }}</td>
                  <td class="muted small">{{ fmtUpdated(a.last_updated) }}</td>
                </tr>
                <tr v-if="!accountStats.length"><td colspan="7" class="muted small" style="padding: 14px">暂无账号统计</td></tr>
              </tbody>
            </table>
          </div>
        </div>

        <div>
          <div class="cell-strong" style="margin-bottom: 8px">计划明细（{{ plans.length }}）</div>
          <div class="table-wrap medium">
            <table>
              <thead>
                <tr><th>计划</th><th>商品</th><th>广告户</th><th class="num">整体成交</th><th class="num">消耗</th><th class="num">成交额</th><th>计划素材</th></tr>
              </thead>
              <tbody>
                <tr v-for="p in plans" :key="p.ad_id + '-' + p.product_id">
                  <td><div class="cell-strong">{{ p.ad_name || '-' }}</div><div class="cell-sub mono">{{ p.ad_id }}</div></td>
                  <td class="mono">{{ p.product_id }}</td>
                  <td class="mono">{{ p.advertiser_id }}</td>
                  <td class="num">{{ p.orders }}</td>
                  <td class="num">{{ fmtNum(p.cost) }}</td>
                  <td class="num">{{ fmtNum(p.gmv) }}</td>
                  <td>
                    <span v-if="planMat(p)" class="pill" :class="planMat(p).failed ? 'danger' : 'ok'">已传 {{ planMat(p).uploaded }}</span>
                    <span v-else class="pill muted">—</span>
                  </td>
                </tr>
                <tr v-if="!plans.length"><td colspan="7" class="muted small" style="padding: 14px">暂无计划明细</td></tr>
              </tbody>
            </table>
          </div>
        </div>

        <div>
          <div class="cell-strong" style="margin-bottom: 8px">回传素材（{{ materials.length }}）</div>
          <div class="table-wrap medium">
            <table>
              <thead>
                <tr><th>计划</th><th>商品</th><th>素材</th><th>素材ID</th><th>状态</th><th>消息</th></tr>
              </thead>
              <tbody>
                <tr v-for="m in materials" :key="m.id">
                  <td class="mono">{{ m.ad_id || '-' }}</td>
                  <td class="mono">{{ m.product_id }}</td>
                  <td>{{ m.name || m.file_path }}</td>
                  <td class="mono">{{ m.video_id || '-' }}</td>
                  <td><StatusPill :value="m.status" /></td>
                  <td class="muted small">{{ m.message || '-' }}</td>
                </tr>
                <tr v-if="!materials.length"><td colspan="6" class="muted small" style="padding: 14px">暂无回传记录</td></tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </details>

    <!-- 视频预览弹窗 -->
    <div v-if="previewVideo" class="video-modal" @click.self="previewVideo = null">
      <div class="video-modal-box">
        <div class="row between" style="padding: 10px 14px">
          <div class="cell-strong">
            {{ previewCur?.author || '视频预览' }}
            <span class="muted small"> · {{ previewVideo.index + 1 }}/{{ previewVideo.videos.length }}</span>
          </div>
          <button class="btn ghost sm" @click="previewVideo = null"><Icon name="close" :size="14" />关闭</button>
        </div>
        <video
          v-if="previewCur"
          :key="previewCur.id || previewCur.video_id"
          :src="videoUrl(previewCur)"
          controls
          autoplay
          playsinline
          class="video-modal-player"
        ></video>
        <div class="row between" style="padding: 8px 14px; gap: 10px; flex-wrap: wrap">
          <div class="small muted">
            {{ previewVideo.product?.product_name || '' }} · {{ previewCur?.video_id }} · {{ fmtBytes(previewCur?.file_size) }} · {{ upLabel(previewCur?.upload_status) }}
            <div
              v-if="['failed', 'rejected_spec'].includes(String(previewCur?.upload_status || ''))"
              class="preview-fail-text"
            >
              失败原因：{{ uploadIssueText({ status: previewCur?.upload_status, message: previewCur?.upload_message }) }}
            </div>
          </div>
          <div v-if="previewVideo.videos.length > 1" class="row tight">
            <button class="btn ghost sm" @click="stepPreview(-1)">上一个</button>
            <button class="btn ghost sm" @click="stepPreview(1)">下一个</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.stat-grid.four {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
@media (max-width: 1100px) {
  .stat-grid.four { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.result-list {
  display: flex;
  flex-direction: column;
  margin: 0 20px 20px;
  border: 1px solid var(--border);
  border-radius: 14px;
  overflow: hidden;
  background: var(--bg-soft);
}
.result-row {
  display: flex;
  align-items: flex-start;
  gap: 22px;
  padding: 18px 22px;
  border-bottom: 1px solid var(--border);
}
.result-row:last-child { border-bottom: none; }
.result-row.result-head {
  padding: 11px 22px;
  background: var(--surface-2);
  font-size: 11.5px;
  color: var(--muted);
}
.result-row .col-shop { flex: 0 0 180px; min-width: 0; }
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
.preview-fail-text {
  margin-top: 6px;
  color: var(--red);
  line-height: 1.5;
}
.result-line + .result-line { margin-top: 8px; }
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
.v-layer video { width: 100%; height: 100%; object-fit: cover; display: block; }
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
@media (max-width: 1100px) {
  .result-row { flex-wrap: wrap; gap: 14px; }
  .result-row .col-shop,
  .result-row .col-product,
  .result-row .col-fetch,
  .result-row .col-video,
  .result-row .col-upload { flex: 1 1 220px; }
  .result-row.result-head { display: none; }
}
</style>
