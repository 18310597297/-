"""持久化回传调度：upload_targets 目标生成 + 统一回传队列服务。

目标模型：「商品ID一次下载」→ 每个 (子账号 × 计划 × 视频) 一条 upload_targets 记录。
- build_product_upload_targets：把已下载视频展开成目标行（幂等 upsert）；
- UploadQueueService.run_pending：重新领取 pending/failed 目标，按「子账号×计划」动态并行、
  同计划批量上传（任务不足并发槽时拆分多视频计划填满槽位），结果落回 upload_targets，
  进程重启后不丢队列（running 恢复为 pending）。
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable

from . import storage

_LOG = logging.getLogger("juliang")

# ---- 目标状态常量 ----
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_UPLOADED = "uploaded"
STATUS_VERIFIED = "verified"
STATUS_SKIPPED = "skipped_already_present"
STATUS_REJECTED_SPEC = "rejected_spec"
STATUS_FAILED = "failed"
STATUS_NO_PLAN = "no_plan"

# 成功终态（不再重试）
SUCCESS_STATUSES = frozenset((STATUS_UPLOADED, STATUS_VERIFIED, STATUS_SKIPPED))
# 不再重试的终态（成功 + 规格不符 + 无计划）
TERMINAL_STATUSES = SUCCESS_STATUSES | frozenset((STATUS_REJECTED_SPEC, STATUS_NO_PLAN))

# batch_upload_fn 返回的 status 别名 → 内部状态
_STATUS_ALIASES = {
    "uploaded": STATUS_UPLOADED,
    "ok": STATUS_UPLOADED,
    "success": STATUS_UPLOADED,
    "verified": STATUS_VERIFIED,
    "skipped": STATUS_SKIPPED,
    "skipped_already_present": STATUS_SKIPPED,
    "rejected_spec": STATUS_REJECTED_SPEC,
    "failed": STATUS_FAILED,
    "error": STATUS_FAILED,
}


def _normalize_status(status: Any) -> str:
    """把上传函数返回的 status 归一到内部状态；未知/空值按 failed 处理。"""
    key = str(status or "").strip().lower()
    return _STATUS_ALIASES.get(key, STATUS_FAILED)


def _normalize_videos(videos: Iterable[dict]) -> list[dict]:
    """把 videos 行归一为 [{video_id, file_path}]，按 video_id 去重（保留顺序）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for v in videos or []:
        if not isinstance(v, dict):
            continue
        fp = str(v.get("file") or v.get("file_path") or "")
        vid = str(v.get("video_id") or "")
        if not vid and fp:
            vid = os.path.splitext(os.path.basename(fp))[0]
        if not vid or not fp or vid in seen:
            continue
        seen.add(vid)
        out.append({"video_id": vid, "file_path": fp})
    return out


def build_product_upload_targets(task_id: str, product_id: str, videos: Iterable[dict], *,
                                 include_zero_order_plans: bool = False) -> dict:
    """为某商品生成 (子账号 × 计划 × 视频) 回传目标并幂等写入 upload_targets。

    - 归属子账号来自 storage.list_product_advertisers 中 products.orders > 0 的行；
      一个都没有则直接返回全 0 统计（不产生任何目标）；
    - 每个子账号取该子账号+该商品的 plans：默认只用 orders > 0 的计划；
      include_zero_order_plans=True 时，若该子账号没有有单计划则回退使用其全部计划；
    - 每个 plan × video 一条 target（status=pending）；即使计划素材列表里已有同名视频，
      也照样生成 pending 目标真实上传一次（不再按 material_exists_for_plan 预先跳过）；
    - videos 元素取 file / file_path 作为 file_path，video_id 缺失时用文件名去后缀。

    返回统计 dict：{task_id, product_id, advertisers, plans, targets, written, pending, skipped}。
    """
    task_id = str(task_id or "")
    pid = str(product_id or "")
    stats = {
        "task_id": task_id, "product_id": pid, "advertisers": 0, "plans": 0,
        "targets": 0, "written": 0, "pending": 0, "skipped": 0,
    }
    vids = _normalize_videos(videos)
    if not task_id or not pid or not vids:
        return stats

    owners = [
        a for a in storage.list_product_advertisers(task_id)
        if str(a.get("product_id") or "") == pid
        and str(a.get("advertiser_id") or "")
        and int(a.get("orders") or 0) > 0
    ]
    if not owners:
        return stats

    all_plans = storage.list_plans(task_id)
    rows: list[dict] = []
    for owner in owners:
        adv = str(owner.get("advertiser_id") or "")
        adv_name = str(owner.get("advertiser_name") or "")
        adv_plans = [
            p for p in all_plans
            if str(p.get("advertiser_id") or "") == adv
            and str(p.get("product_id") or "") == pid
        ]
        with_orders = [p for p in adv_plans if int(p.get("orders") or 0) > 0]
        plans = with_orders or (adv_plans if include_zero_order_plans else [])
        stats["advertisers"] += 1
        stats["plans"] += len(plans)
        for p in plans:
            ad_id = str(p.get("ad_id") or "")
            if not ad_id:
                continue
            for v in vids:
                # 需求：计划素材列表里已存在该视频也必须再真实上传一次，不按素材存在性预跳过；
                # 本任务内已成功的回传目标由 upsert_upload_targets 的成功终态保护，不会被重复重试。
                status = STATUS_PENDING
                stats["pending"] += 1
                rows.append({
                    "task_id": task_id,
                    "product_id": pid,
                    "advertiser_id": adv,
                    "advertiser_name": adv_name,
                    "ad_id": ad_id,
                    "video_id": v["video_id"],
                    "file_path": v["file_path"],
                    "status": status,
                })
    stats["targets"] = len(rows)
    stats["written"] = storage.upsert_upload_targets(rows)
    return stats


class UploadQueueService:
    """统一回传调度服务：从 upload_targets 领取目标并驱动 batch_upload_fn。

    batch_upload_fn 签名约定：
        batch_upload_fn(advertiser_id, ad_id, items) -> list[dict]
        - items: [{"video_id": ..., "file_path": ..., "product_id": ...}, ...]
          （同一子账号、同一计划下的多个视频一次性批量传入）
        - 返回每个视频的结果 dict：
          {"status": "uploaded"|"skipped_already_present"|"rejected_spec"|"failed",
           "message": ..., "material_id": ..., "video_id": ...}
          （video_id 可省略，省略时按 items 顺序对齐；结果缺失按 failed 记录）

    执行模型：
    - run_pending 先把 running 重置为 pending（重启恢复），再原子领取
      pending / failed(attempts < max_attempts) 的目标并置 running、attempts+1；
    - 按「子账号 × 计划」拆成任务，用线程池动态并行（不再同一子账号内串行）；
    - 同一 ad_id 下多视频默认合并为一次 batch_upload_fn 调用；当任务数少于并发槽时，
      会把多视频计划拆成更小任务（直到单视频），保证每个并发槽都有工作可做；
    - 任务从线程池队列动态领取，谁先完成谁接下一个，并发度全程保持；
    - rejected_spec 为终态不再重试；failed 由下次 run_pending 重试，最多 max_attempts 次。
    """

    def __init__(self, task_id: str,
                 batch_upload_fn: Callable[[str, str, list[dict]], list[dict]], *,
                 max_workers: int = 2, max_attempts: int = 3) -> None:
        self.task_id = str(task_id or "")
        self.batch_upload_fn = batch_upload_fn
        self.max_workers = max(1, int(max_workers or 1))
        self.max_attempts = max(1, int(max_attempts or 1))

    # ---- 内部工具 ----
    @staticmethod
    def _index_results(results: Any) -> tuple[dict, list[dict]]:
        """把 batch_upload_fn 返回结果拆成 {video_id: result} 与无 video_id 的顺序列表。"""
        by_vid: dict[str, dict] = {}
        positional: list[dict] = []
        if isinstance(results, dict):
            results = [results]
        for r in results or []:
            if not isinstance(r, dict):
                continue
            vid = str(r.get("video_id") or "")
            if vid:
                by_vid.setdefault(vid, r)
            else:
                positional.append(r)
        return by_vid, positional

    def _mark(self, target_id: int, status: str, *, error: str = "",
              material_id: str = "") -> None:
        """写回单条目标结果；写库异常不让线程崩溃（该行保持 running，下次重置重试）。"""
        try:
            storage.mark_upload_target(target_id, status, error=error, material_id=material_id)
        except Exception:  # noqa: BLE001 - 单条落库失败不拖垮整批
            pass

    def _run_ad_id(self, advertiser_id: str, ad_id: str, rows: list[dict]) -> dict:
        """处理同一子账号同一计划下的所有目标：一次 batch_upload_fn 调用并逐条落库。"""
        cnt = {"uploaded": 0, "skipped": 0, "rejected_spec": 0, "failed": 0}
        items = [
            {
                "video_id": str(r.get("video_id") or ""),
                "file_path": str(r.get("file_path") or ""),
                "product_id": str(r.get("product_id") or ""),
            }
            for r in rows
        ]
        try:
            results = self.batch_upload_fn(advertiser_id, ad_id, items)
        except Exception as e:  # noqa: BLE001 - 上传异常记录 failed，线程不崩
            msg = f"批量上传异常: {e}"[:300]
            for r in rows:
                self._mark(r["id"], STATUS_FAILED, error=msg)
                cnt["failed"] += 1
            return cnt

        by_vid, positional = self._index_results(results)
        for i, r in enumerate(rows):
            vid = str(r.get("video_id") or "")
            res = by_vid.get(vid)
            if res is None and i < len(positional):
                res = positional[i]
            if res is None:
                self._mark(r["id"], STATUS_FAILED, error="上传结果缺失")
                cnt["failed"] += 1
                continue
            status = _normalize_status(res.get("status"))
            message = str(res.get("message") or res.get("error") or "")
            material_id = str(res.get("material_id") or "")
            if status == STATUS_FAILED:
                error = message or "上传失败"
            elif status == STATUS_REJECTED_SPEC:
                error = message or "规格不符"
            else:
                error = ""
            self._mark(r["id"], status, error=error, material_id=material_id)
            if status in (STATUS_UPLOADED, STATUS_VERIFIED):
                cnt["uploaded"] += 1
            elif status == STATUS_SKIPPED:
                cnt["skipped"] += 1
            elif status == STATUS_REJECTED_SPEC:
                cnt["rejected_spec"] += 1
            else:
                cnt["failed"] += 1
        return cnt

    def _run_advertiser(self, advertiser_id: str, ad_groups: dict[str, list[dict]]) -> dict:
        """同一子账号内串行处理其各计划；异常兜底保证不向上抛。"""
        total = {"uploaded": 0, "skipped": 0, "rejected_spec": 0, "failed": 0}
        for ad_id, rows in ad_groups.items():
            try:
                cnt = self._run_ad_id(advertiser_id, ad_id, rows)
            except Exception as e:  # noqa: BLE001 - 兜底：整组记 failed
                msg = f"回传处理异常: {e}"[:300]
                for r in rows:
                    self._mark(r["id"], STATUS_FAILED, error=msg)
                cnt = {"uploaded": 0, "skipped": 0, "rejected_spec": 0, "failed": len(rows)}
            for k in total:
                total[k] += int(cnt.get(k) or 0)
        return total

    # ---- 对外入口 ----
    def _rows_to_tasks(self, rows: list[dict]) -> list[tuple[str, str, list[dict]]]:
        """把目标行按「子账号 × 计划」分组；不足并发槽时拆分多视频计划填满槽位。"""
        groups: dict[str, dict[str, list[dict]]] = {}
        for r in rows:
            adv = str(r.get("advertiser_id") or "")
            ad = str(r.get("ad_id") or "")
            groups.setdefault(adv, {}).setdefault(ad, []).append(r)
        # 任务粒度=「子账号 × 计划」：不同计划/子账号可并发，不再同一子账号串行
        tasks: list[tuple[str, str, list[dict]]] = []
        for adv, ad_groups in groups.items():
            for ad_id, ad_rows in ad_groups.items():
                tasks.append((adv, ad_id, list(ad_rows)))
        # 任务数少于并发槽时拆分多视频计划（直到单视频），保证所有并发槽都用上
        if tasks and self.max_workers > 1:
            while len(tasks) < self.max_workers:
                idx = max(range(len(tasks)), key=lambda i: len(tasks[i][2]))
                adv_i, ad_i, rr_i = tasks[idx]
                if len(rr_i) <= 1:
                    break
                mid = len(rr_i) // 2
                tasks[idx:idx + 1] = [
                    (adv_i, ad_i, rr_i[:mid]), (adv_i, ad_i, rr_i[mid:]),
                ]
        return tasks

    def _run_task_group(self, adv: str, ad_id: str, rr_i: list[dict]) -> dict:
        """执行一个任务组；异常兜底保证整组标记 failed 且不向上抛。"""
        try:
            return self._run_ad_id(adv, ad_id, rr_i)
        except Exception as e:  # noqa: BLE001 - 兜底：整任务记 failed
            msg = f"回传处理异常: {e}"[:300]
            for r in rr_i:
                self._mark(r["id"], STATUS_FAILED, error=msg)
            return {"uploaded": 0, "skipped": 0,
                    "rejected_spec": 0, "failed": len(rr_i)}

    def run_pending(self, *, follow: bool = False,
                    drain_event: "threading.Event | None" = None,
                    idle_poll: float = 0.15) -> dict:
        """执行待回传目标，返回统计 dict。

        follow=False：执行一轮当前可回传目标后返回（保留原有静态批量行为）。
        follow=True：持续动态调度模式（下载/自动回传全程使用）：
        - 固定 max_workers 个 worker 共享一个任务池，谁完成谁立即领取下一个；
        - 任务池为空时立即从数据库补领新产生的 pending 目标，不让并发槽空等下一批；
        - 直到 drain_event 置位（上游不再产生新目标）且队列与 pending 均已清空才返回；
        - 补领只取 pending，不再把刚 failed 的目标在同一轮里无限立即重领。

        返回键：task_id, reset(重置 running 数), claimed(领取数),
        uploaded, skipped, rejected_spec, failed, summary(执行后 upload_targets_summary)。
        """
        reset = storage.reset_running_upload_targets(self.task_id)
        # 一次领取完当前所有可回传目标（默认 200 条上限会把大商品剩余目标留在 pending）
        rows = storage.claim_upload_targets(
            self.task_id, limit=1000000, max_attempts=self.max_attempts
        )
        stats = {
            "task_id": self.task_id,
            "reset": reset,
            "claimed": len(rows),
            "uploaded": 0,
            "skipped": 0,
            "rejected_spec": 0,
            "failed": 0,
        }
        if not follow:
            tasks = self._rows_to_tasks(rows)
            results: list[dict] = []
            if not tasks:
                pass
            elif len(tasks) == 1 or self.max_workers <= 1:
                for adv, ad_id, rr_i in tasks:
                    results.append(self._run_task_group(adv, ad_id, rr_i))
            else:
                workers = max(1, min(self.max_workers, len(tasks)))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [
                        pool.submit(self._run_task_group, adv, ad_id, rr_i)
                        for adv, ad_id, rr_i in tasks
                    ]
                    for f in futures:
                        try:
                            results.append(f.result())
                        except Exception:  # noqa: BLE001 - 线程异常不影响其它任务
                            continue
            for cnt in results:
                for k in ("uploaded", "skipped", "rejected_spec", "failed"):
                    stats[k] += int(cnt.get(k) or 0)
            stats["summary"] = storage.upload_targets_summary(self.task_id)
            return stats

        # 动态持续调度：固定并发槽的 worker 持续领取 / 补领任务，不按批次等待。
        workers_n = max(1, int(self.max_workers or 1))
        task_q: "queue.Queue[Any]" = queue.Queue()
        for _t in self._rows_to_tasks(rows):
            task_q.put(_t)
        claim_lock = threading.Lock()
        stats_lock = threading.Lock()
        stop_check = drain_event.is_set if drain_event is not None else (lambda: False)

        def _claim_pending_locked() -> int:
            """在 claim_lock 内补领新 pending 目标并入队，返回补领行数。"""
            new_rows = storage.claim_upload_targets(
                self.task_id, limit=1000000, max_attempts=self.max_attempts,
                include_failed=False,
            )
            if not new_rows:
                return 0
            with stats_lock:
                stats["claimed"] += len(new_rows)
            for t in self._rows_to_tasks(new_rows):
                task_q.put(t)
            return len(new_rows)

        def _worker() -> None:
            while True:
                try:
                    adv, ad_id, rr_i = task_q.get_nowait()
                except queue.Empty:
                    # 队列空了立刻看数据库有没有新目标（下载线程随时在增量生成）；
                    # 补领异常不能让并发槽静默退出，否则并发度会无故下降。
                    try:
                        with claim_lock:
                            if _claim_pending_locked():
                                continue
                        if stop_check():
                            # 上游已结束：再最终确认一次 pending，避免与最后一个目标的写入竞态
                            with claim_lock:
                                if _claim_pending_locked():
                                    continue
                            return
                    except Exception as e:  # noqa: BLE001
                        _LOG.exception(
                            "动态回传补领异常 task=%s: %s", self.task_id, str(e)[:200])
                        if stop_check():
                            return
                    time.sleep(max(0.02, float(idle_poll)))
                    continue
                cnt = self._run_task_group(adv, ad_id, rr_i)
                with stats_lock:
                    for k in ("uploaded", "skipped", "rejected_spec", "failed"):
                        stats[k] += int(cnt.get(k) or 0)

        threads = [
            threading.Thread(
                target=_worker, name=f"upload-slot-{self.task_id[:8]}-{i}", daemon=True)
            for i in range(workers_n)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        stats["summary"] = storage.upload_targets_summary(self.task_id)
        return stats
