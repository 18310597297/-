import { createRouter, createWebHashHistory } from 'vue-router'

import PipelineView from './views/PipelineView.vue'
import AccountAssignView from './views/AccountAssignView.vue'
import ResultView from './views/ResultView.vue'
import VideosView from './views/VideosView.vue'

export default createRouter({
  history: createWebHashHistory(),
  routes: [
    // 主线只有一屏流水线：分配账号 → 一键开始 → 查看结果
    {
      path: '/', name: 'pipeline', component: PipelineView,
      meta: { title: '工作台', subtitle: '分配账号 → 一键开始 → 查看结果', icon: 'activity' },
    },
    {
      path: '/settings', name: 'settings', component: AccountAssignView,
      meta: { title: '账号分配', subtitle: '获取全部资料并手动分配为巨量 / 罗盘', icon: 'users' },
    },
    {
      path: '/result', name: 'result', component: ResultView,
      meta: { title: '详细结果', subtitle: '按店铺 / 商品查看处理结果与视频', icon: 'chart' },
    },
    // 视频库作为结果页的明细视图保留（从工作台/详细结果进入），不占主导航
    {
      path: '/videos', name: 'videos', component: VideosView,
      meta: { title: '视频库', subtitle: '按任务浏览已下载素材', icon: 'video' },
    },
    // 旧入口统一回到工作台，保持兼容
    { path: '/task', redirect: '/' },
    { path: '/history', redirect: '/' },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})
