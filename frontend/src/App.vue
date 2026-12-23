<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import Icon from './components/Icon.vue'
import { refreshWorkspace, status, workspaceError } from './store'

const route = useRoute()
const collapsed = ref(localStorage.getItem('jl.collapsed') === '1')
const mobileOpen = ref(false)
const now = ref(new Date())
let timer = null

// 主页面一屏跑完流程；账号分配、视频库单独成页；复杂明细放到「详细结果」
const NAV = [
  { path: '/', title: '工作台', icon: 'activity' },
  { path: '/settings', title: '账号分配', icon: 'users' },
  { path: '/videos', title: '视频库', icon: 'video' },
  { path: '/result', title: '详细结果', icon: 'chart' },
]

const pageTitle = computed(() => route.meta.title || '工作台')
const today = computed(() => {
  const d = now.value
  const p = (n) => String(n).padStart(2, '0')
  const week = ['日', '一', '二', '三', '四', '五', '六'][d.getDay()]
  return `${d.getMonth() + 1} 月 ${p(d.getDate())} 日 · 周${week}`
})
const serviceOk = computed(() => !!status.value && !workspaceError.value)

function isActive(path) {
  return route.path === path
}

function toggleCollapse() {
  collapsed.value = !collapsed.value
  localStorage.setItem('jl.collapsed', collapsed.value ? '1' : '0')
}

watch(() => route.fullPath, () => { mobileOpen.value = false })

onMounted(() => {
  refreshWorkspace()
  timer = setInterval(() => { now.value = new Date() }, 30000)
})

onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
})
</script>

<template>
  <div class="layout">
    <div v-if="mobileOpen" class="sidebar-scrim" @click="mobileOpen = false"></div>

    <aside class="sidebar" :class="{ collapsed, 'mobile-open': mobileOpen }">
      <div class="brand">
        <div class="brand-logo"><Icon name="activity" :size="20" :stroke="2" /></div>
        <div class="brand-text">
          <div class="brand-title">巨量引擎</div>
          <div class="brand-sub">一键流水线</div>
        </div>
      </div>

      <nav class="nav">
        <div class="nav-group">
          <div class="nav-label">主线</div>
          <router-link
            v-for="item in NAV"
            :key="item.path"
            :to="item.path"
            class="nav-item"
            :class="{ 'router-link-active': isActive(item.path) }"
            :title="item.title"
          >
            <Icon :name="item.icon" :size="17" />
            <span>{{ item.title }}</span>
          </router-link>
        </div>
      </nav>

      <div class="sidebar-footer">
        <div class="side-link" style="cursor: default">
          <Icon name="shield" :size="15" />
          <span>本地安全运行 · v2</span>
        </div>
      </div>
    </aside>

    <section class="main-shell">
      <header class="topbar">
        <div class="topbar-left">
          <button class="icon-btn menu-btn" type="button" @click="mobileOpen = true" aria-label="打开菜单">
            <Icon name="menu" :size="18" />
          </button>
          <button class="icon-btn hide-sm" type="button" @click="toggleCollapse" aria-label="折叠侧栏">
            <Icon :name="collapsed ? 'chevronRight' : 'chevronLeft'" :size="17" />
          </button>
          <div class="crumbs">
            <span>巨量引擎</span>
            <span class="sep">/</span>
            <b>{{ pageTitle }}</b>
          </div>
        </div>

        <div class="topbar-right">
          <span class="pill hide-sm">
            <Icon name="calendar" :size="13" />{{ today }}
          </span>
          <span v-if="workspaceError" class="pill danger"><span class="dot"></span>后端未连接</span>
          <span v-else-if="serviceOk" class="pill ok"><span class="dot"></span>服务正常</span>
          <span v-else class="pill"><span class="spinner"></span>连接中</span>
        </div>
      </header>

      <main class="content">
        <router-view />
      </main>
    </section>
  </div>
</template>
