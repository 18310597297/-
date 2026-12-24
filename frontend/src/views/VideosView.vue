<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatCard from '../components/StatCard.vue'
import EmptyState from '../components/EmptyState.vue'
import { jget, jpost, fmtBytes, fmtDuration, fmtInt } from '../api'

const videos = ref([])
const saveDir = ref('')
const defaultDir = ref('')
const saveDirInput = ref('')
const search = ref('')
const productFilter = ref('')
const loading = ref(false)
const busy = ref(false)
const err = ref('')
const msg = ref('')
const playing = ref(null)
const selectedIds = ref([])

const products = computed(() => {
  const set = new Set(videos.value.map((v) => v.product_id).filter(Boolean))
  return [...set].sort()
})
// 账号展示：商品级共享/多账号下载的视频 advertiser_id 为空，名称为「共享账号：店1 / 店2」或为空
function accountLabel(v) {
  return v?.advertiser_name || v?.account || (v?.advertiser_id ? v.advertiser_id : '商品级共享/多账号')
}
const filtered = computed(() => {
  const q = search.value.trim().toLowerCase()
  return videos.value.filter((v) => {
    if (productFilter.value && v.product_id !== productFilter.value) return false
    if (!q) return true
    const hay = [
      v.video_id, v.author, v.product_id, v.advertiser_id,
      ...(Array.isArray(v.advertiser_ids) ? v.advertiser_ids : []),
      v.advertiser_name, v.task_id, v.account, accountLabel(v),
    ].filter(Boolean).join(' ').toLowerCase()
    return hay.includes(q)
  })
})
const totalBytes = computed(() => videos.value.reduce((s, v) => s + (Number(v.file_size) || 0), 0))
const taskCount = computed(() => new Set(videos.value.map((v) => v.task_id).filter(Boolean)).size)
const allVisibleSelected = computed(() => filtered.value.length > 0 && filtered.value.every((v) => selectedIds.value.includes(v.id)))

function toggleAllVisible() {
  if (allVisibleSelected.value) selectedIds.value = []
  else selectedIds.value = filtered.value.map((v) => v.id)
}

function toggleVideo(id) {
  const i = selectedIds.value.indexOf(id)
  if (i >= 0) selectedIds.value.splice(i, 1)
  else selectedIds.value.push(id)
}

function videoUrl(v) {
  return v?.preview_url || `/api/videos/record/${v?.id}/file`
}

function hoverPlay(e) {
  const el = e.currentTarget
  if (el && el.play) el.play().catch(() => {})
}

function hoverPause(e) {
  const el = e.currentTarget
  if (el && el.pause) { el.pause() }
}

function openPlayer(v) {
  playing.value = v
}

function closePlayer() {
  playing.value = null
}

async function load() {
  loading.value = true
  err.value = ''
  selectedIds.value = []
  try {
    const r = await jget('/api/videos')
    videos.value = r.videos || []
    saveDir.value = r.video_save_dir || ''
    defaultDir.value = r.default_video_save_dir || ''
    saveDirInput.value = saveDir.value || defaultDir.value
  } catch (e) {
    err.value = e.message
  } finally {
    loading.value = false
  }
}

async function pickFolder() {
  err.value = ''
  try {
    const r = await jget('/api/system/select-folder')
    if (r && r.ok && r.path) saveDirInput.value = r.path
  } catch (e) {
    err.value = e.message
  }
}

async function savePath() {
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    const raw = saveDirInput.value.trim()
    // 输入等于默认目录时按「恢复默认」处理，避免把默认目录固化成自定义路径
    const value = raw && raw !== defaultDir.value ? raw : ''
    const r = await jpost('/api/settings', { video_save_dir: value })
    msg.value = r.video_save_dir
      ? `视频保存路径已保存：${r.video_save_dir}（实际保存在该目录下的任务ID子目录）`
      : `已恢复默认保存路径：${defaultDir.value}`
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function openFolder() {
  err.value = ''
  try {
    const path = saveDir.value || defaultDir.value
    if (!path) return
    await jget(`/api/system/open-folder?path=${encodeURIComponent(path)}`)
  } catch (e) {
    err.value = e.message
  }
}

async function deleteIds(ids) {
  if (!ids.length) return
  busy.value = true
  err.value = ''
  msg.value = ''
  try {
    const r = await jpost('/api/videos/delete', { ids })
    msg.value = `已删除 ${r.deleted_videos || 0} 个视频，移除磁盘文件 ${r.removed_files || 0} 个`
    if (playing.value && ids.includes(playing.value.id)) playing.value = null
    await load()
  } catch (e) {
    err.value = e.message
  } finally {
    busy.value = false
  }
}

async function removeVideo(v) {
  if (!confirm(`删除视频 ${v.video_id || v.id}？（同时移除磁盘文件）`)) return
  await deleteIds([v.id])
}

async function deleteSelected() {
  const ids = [...selectedIds.value]
  if (!ids.length) return
  if (!confirm(`删除选中的 ${ids.length} 个视频？（同时移除磁盘文件）`)) return
  await deleteIds(ids)
}

async function clearAll() {
  if (!videos.value.length) return
  if (!confirm(`清空视频库全部 ${videos.value.length} 个视频？（记录和磁盘文件都会删除）`)) return
  await deleteIds(videos.value.map((v) => v.id))
}

function onKey(e) {
  if (e.key === 'Escape') closePlayer()
}

onMounted(async () => {
  await load()
  window.addEventListener('keydown', onKey)
})

onBeforeUnmount(() => window.removeEventListener('keydown', onKey))
</script>

<template>
  <div class="page">
    <PageHeader
      title="视频库"
      subtitle="全局视频库：跨任务统一展示和删除，不再按任务切换；可设置所有新下载视频的保存路径。"
      icon="video"
    >
      <template #actions>
        <button class="btn" :disabled="busy" @click="load"><Icon name="refresh" :size="15" />刷新</button>
        <button class="btn danger" :disabled="!videos.length || busy" @click="clearAll"><Icon name="trash" :size="15" />清空全部视频</button>
      </template>
    </PageHeader>

    <div v-if="err" class="alert error">{{ err }}</div>
    <div v-if="msg" class="alert ok">{{ msg }}</div>

    <!-- 视频保存路径设置 -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title"><Icon name="folder" :size="16" />视频保存路径</div>
          <div class="card-sub">新下载的视频统一保存到「保存目录 / 任务ID」；仅影响之后执行的下载任务</div>
        </div>
        <span class="pill" :class="saveDir ? 'info' : 'muted'">{{ saveDir ? '自定义路径' : '默认路径' }}</span>
      </div>
      <div class="card-body">
        <div class="form-row" style="align-items: flex-end">
          <div class="field grow" style="min-width: 320px">
            <label>保存根目录</label>
            <input v-model="saveDirInput" class="input" :placeholder="defaultDir || '默认 files/<任务ID>'" />
            <span class="field-hint">留空或保持默认即保存到：{{ defaultDir }}</span>
          </div>
          <button class="btn" :disabled="busy" @click="pickFolder"><Icon name="folder" :size="14" />选择文件夹</button>
          <button class="btn primary" :disabled="busy" @click="savePath"><Icon name="check" :size="14" />保存路径</button>
          <button class="btn ghost" :disabled="busy" @click="openFolder"><Icon name="external" :size="14" />打开目录</button>
        </div>
      </div>
    </section>

    <div class="stat-grid">
      <StatCard label="视频总数" :value="fmtInt(videos.length)" :hint="`当前筛选 ${filtered.length} 个`" icon="video" tone="cyan" />
      <StatCard label="占用空间" :value="fmtBytes(totalBytes)" hint="全部已下载视频的磁盘占用" icon="database" tone="violet" />
      <StatCard label="覆盖商品" :value="fmtInt(products.length)" hint="不同 product_id" icon="box" tone="green" />
      <StatCard label="涉及任务" :value="fmtInt(taskCount)" hint="视频来自多少个历史任务" icon="workflow" tone="amber" />
    </div>

    <section class="card">
      <div class="card-body" style="padding: 14px 20px">
        <div class="form-row">
          <div class="field" style="min-width: 200px">
            <label>商品筛选</label>
            <select v-model="productFilter">
              <option value="">全部商品</option>
              <option v-for="p in products" :key="p" :value="p">{{ p }}</option>
            </select>
          </div>
          <div class="field grow" style="min-width: 240px">
            <label>搜索</label>
            <input v-model="search" class="input" placeholder="视频 ID / 作者 / 商品 ID / 账号（含共享账号）/ 任务 ID" />
          </div>
        </div>
      </div>
    </section>

    <div v-if="filtered.length" class="list-toolbar">
      <label class="check"><input type="checkbox" :checked="allVisibleSelected" @change="toggleAllVisible" />全选当前筛选（{{ filtered.length }}）</label>
      <div class="row tight">
        <span v-if="selectedIds.length" class="pill">已选 {{ selectedIds.length }} 个</span>
        <button class="btn danger sm" :disabled="!selectedIds.length || busy" @click="deleteSelected">
          <Icon name="trash" :size="14" />批量删除{{ selectedIds.length ? `（${selectedIds.length}）` : '' }}
        </button>
      </div>
    </div>

    <div v-if="loading" class="card">
      <EmptyState icon="video" title="加载视频中…" hint="正在读取全局视频清单" />
    </div>

    <div v-else-if="!filtered.length" class="card">
      <EmptyState
        icon="video"
        title="暂无视频"
        :hint="videos.length ? '当前筛选没有匹配结果' : '在工作台执行「一键开始」下载视频后，素材会全部出现在这里'"
      />
    </div>

    <div v-else class="video-grid">
      <article v-for="(v, idx) in filtered" :key="v.id" class="video-card" :class="{ selected: selectedIds.includes(v.id) }">
        <div class="video-thumb" @click="openPlayer(v)">
          <video
            v-if="v.file_exists"
            :src="videoUrl(v)"
            muted
            loop
            playsinline
            :preload="idx < 8 ? 'metadata' : 'none'"
            @mouseenter="hoverPlay"
            @mouseleave="hoverPause"
          ></video>
          <div v-else class="faint small" style="padding: 22px">文件不存在</div>
          <label class="video-check" @click.stop>
            <input type="checkbox" :checked="selectedIds.includes(v.id)" @change="toggleVideo(v.id)" />
          </label>
          <span class="acct">{{ accountLabel(v) }}</span>
          <span class="play-badge"><Icon name="play" :size="20" /></span>
          <span class="dur">{{ fmtDuration(v.duration) }}</span>
        </div>
        <div class="video-body">
          <div class="video-name" :title="v.author">{{ v.author || '未知作者' }}</div>
          <div class="mono">{{ v.video_id }}</div>
          <div class="video-meta">
            <span>商品 {{ v.product_id }}</span>
            <span>{{ fmtBytes(v.file_size) }}</span>
            <span>播放 {{ fmtInt(v.watch_cnt) }}</span>
          </div>
          <div class="video-meta">
            <span class="pill" :title="v.task_id">任务 {{ String(v.task_id || '').slice(0, 8) }}</span>
            <span v-if="v.task_date" class="pill">{{ v.task_date }}</span>
          </div>
          <div class="video-actions">
            <button class="btn ghost sm grow" :disabled="!v.file_exists" @click="openPlayer(v)"><Icon name="eye" :size="14" />预览</button>
            <button class="btn danger sm" :disabled="busy" @click="removeVideo(v)"><Icon name="trash" :size="14" /></button>
          </div>
        </div>
      </article>
    </div>

    <teleport to="body">
      <div v-if="playing" class="modal-backdrop" @click.self="closePlayer">
        <div class="modal">
          <div class="modal-head">
            <div>
              <div class="modal-title">{{ playing.author || '视频预览' }}</div>
              <div class="mono" style="margin-top: 3px">{{ playing.video_id }} · 商品 {{ playing.product_id }}</div>
            </div>
            <button class="icon-btn" @click="closePlayer"><Icon name="close" :size="17" /></button>
          </div>
          <div class="modal-body">
            <video :src="videoUrl(playing)" controls autoplay playsinline></video>
            <div class="video-meta" style="margin-top: 10px">
              <span class="pill">{{ fmtDuration(playing.duration) }}</span>
              <span class="pill">{{ fmtBytes(playing.file_size) }}</span>
              <span class="pill">播放 {{ fmtInt(playing.watch_cnt) }}</span>
              <span class="pill">账号 {{ accountLabel(playing) }}</span>
              <span class="pill">任务 {{ String(playing.task_id || '').slice(0, 8) }}</span>
            </div>
          </div>
        </div>
      </div>
    </teleport>
  </div>
</template>
