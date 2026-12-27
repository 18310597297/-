import { computed, ref } from 'vue'
import { jget } from './api'

export const status = ref(null)
export const accounts = ref([])
export const selectedAccount = ref(localStorage.getItem('jl.account') || '')
export const workspaceError = ref('')

export const defaultAccount = computed(() => {
  const s = status.value
  if (s && s.default_account) return s.default_account
  const a = accounts.value[0]
  return a ? (a.account || a.name || '') : ''
})

export function setSelectedAccount(name) {
  selectedAccount.value = name || ''
  localStorage.setItem('jl.account', selectedAccount.value)
}

// 把最新额度池快照同步回账号列表（账号卡片按 quota_key 取最新余量）
export function applyQuotaPoolsToAccounts(pools) {
  const byKey = {}
  for (const p of (pools || [])) {
    if (p && p.quota_key) byKey[p.quota_key] = p
  }
  for (const a of accounts.value) {
    const p = a.quota_key ? byKey[a.quota_key] : null
    if (!p) continue
    if (p.preview_remaining !== undefined) a.preview_remaining = p.preview_remaining
    if (p.source !== undefined) a.quota_source = p.source
    if (p.last_observed_at !== undefined) a.last_observed_at = p.last_observed_at
  }
}

export async function refreshWorkspace() {
  workspaceError.value = ''
  try {
    const [s, a] = await Promise.all([jget('/api/status'), jget('/api/accounts')])
    status.value = s
    accounts.value = a.accounts || []
    const saved = accounts.value.find((x) => (x.account || x.name) === selectedAccount.value)
    const def = accounts.value.find((x) => (x.account || x.name) === defaultAccount.value)
    // 已保存账号若没有千川登录、而默认账号有，则切到默认账号，避免一进页面就验证失败。
    if (!saved || (!saved.qianchuan_logged_in && def && def.qianchuan_logged_in)) {
      selectedAccount.value = defaultAccount.value || ''
    }
    if (!selectedAccount.value) selectedAccount.value = defaultAccount.value || ''
  } catch (e) {
    workspaceError.value = e.message
  }
}
