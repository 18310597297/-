const base = ''

async function handle(res) {
  const text = await res.text()
  let data = null
  try { data = text ? JSON.parse(text) : null } catch { data = text }
  if (!res.ok) {
    const msg = (data && (data.detail || data.message)) || text || `HTTP ${res.status}`
    const err = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg))
    err.status = res.status
    err.data = data
    throw err
  }
  return data
}

export function jget(path) {
  return fetch(base + path, { headers: { 'Accept': 'application/json' } }).then(handle)
}

export function jpost(path, body) {
  return fetch(base + path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
    body: JSON.stringify(body || {}),
  }).then(handle)
}

export function jdel(path) {
  return fetch(base + path, { method: 'DELETE', headers: { 'Accept': 'application/json' } }).then(handle)
}

export function fmtTime(ts) {
  if (!ts) return '-'
  const d = new Date(Number(ts) * 1000)
  const p = n => String(n).padStart(2, '0')
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

export function fmtStatus(s) {
  if (!s) return '-'
  const map = {
    uploaded: '已上传',
    verified: '已核验',
    failed: '失败',
    planned: '待执行',
    dry_run: '演练',
    skipped_already_present: '已存在',
    running: '进行中',
    done: '已完成',
    complete: '已达标',
    partial: '部分完成',
    quota_limited: '额度受限',
    no_data: '无数据',
    pending: '待处理',
    skipped: '已跳过',
    cancel: '已取消',
  }
  return map[s] || String(s)
}

export function fmtDate(v) {
  if (!v) return '-'
  const s = String(v)
  if (/^\d{4}-\d{2}-\d{2}/.test(s)) return s.slice(0, 10)
  return s
}

export function fmtInt(v) {
  if (v === null || v === undefined || v === '') return '-'
  const n = Number(v)
  if (Number.isNaN(n)) return String(v)
  return n.toLocaleString('zh-CN')
}

export function fmtDuration(sec) {
  const n = Number(sec)
  if (!n || Number.isNaN(n)) return '--:--'
  const total = Math.round(n)
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${m}:${String(s).padStart(2, '0')}`
}

export function fmtRelative(ts) {
  if (!ts) return '-'
  const n = Number(ts)
  if (Number.isNaN(n)) return String(ts)
  const diff = Math.floor(Date.now() / 1000 - n)
  if (diff < 60) return '刚刚'
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`
  return fmtTime(n)
}

export function pct(part, total) {
  const p = Number(part) || 0
  const t = Number(total) || 0
  if (t <= 0) return 0
  return Math.max(0, Math.min(100, Math.round((p / t) * 100)))
}

export function fmtBytes(n) {
  if (n === null || n === undefined || n === '') return '-'
  const num = Number(n)
  if (Number.isNaN(num)) return String(n)
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let v = Math.abs(num)
  let i = 0
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1 }
  const sign = num < 0 ? '-' : ''
  return `${sign}${v.toFixed(i === 0 || v >= 100 ? 0 : 1)} ${units[i]}`
}

export function fmtNum(v, digits = 2) {
  if (v === null || v === undefined || v === '') return '-'
  const n = Number(v)
  if (Number.isNaN(n)) return String(v)
  return n.toFixed(digits).replace(/\.00$/, '')
}
