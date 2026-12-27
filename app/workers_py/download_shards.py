"""按用户并行分片下载（单 Chrome · 多 Chrome 用户/profile · 按登录态独立额度）。

解决的问题
----------
罗盘视频地址额度按**用户登录态**计算；同一个 Chrome 里多个 profile 各自登录罗盘，
额度独立判定与实测。`page.new_tab()` 无法把标签建到其它 profile，所以并行只能复用
`app.browser.shop_channels` 发现的**已存在标签**：一个用户(profile) = 一个通道 = 一个标签。

模型
----
- **通道内串行**：同一标签不能被多线程同时驱动，故一个通道的所有目标顺序处理；
- **用户之间并行**：通道并行执行，并发上限 = min(通道数, config.DOWNLOAD_CONCURRENCY)；
- **分片**：目标按用户轮转分配（round-robin），每个目标只由一个用户的标签处理；
- **额度约束**：每通道视频上限 = min(全局上限, 该用户实测剩余额度)，额度见底即停
  该通道；未完成目标（含已下一部分但未达目标数的 partial 商品）进入待处理
  （pending_targets），不影响其它通道继续跑完，并由下一轮切换其它用户续下剩余数量；
- **结果兼容**：返回结构与 `download_videos` 单通道版一致（results/videos/quota/
  concurrency 等字段不变），额外给 `channels[]`（每店铺统计）与 `pending_targets[]`。
"""
from __future__ import annotations

import json
import os
import queue
import threading
from typing import Callable, List, Optional

from app import config

from .download_videos import date_type_for, download_videos, event_remaining


def _pair_key(item) -> tuple:
    """(子账号, 商品) 归属键。"""
    return (str(item.get("advertiser_id") or ""), str(item.get("product_id") or ""))


def resolve_concurrency(channel_count: int, requested=None) -> int:
    """并发店铺数 = min(通道数, 请求值或 config.DOWNLOAD_CONCURRENCY)，至少 1。"""
    cap = requested
    if cap is None:
        cap = getattr(config, "DOWNLOAD_CONCURRENCY", 3)
    try:
        cap = int(cap)
    except (TypeError, ValueError):
        cap = 1
    n = max(0, int(channel_count or 0))
    if n <= 0:
        return 1
    return max(1, min(n, max(1, cap)))


def shard_targets(targets, channels) -> List[tuple]:
    """把 (子账号, 商品) 目标按用户轮转分片。

    返回 [(channel, [target, ...]), ...]，顺序与 channels 一致（含空分片）。
    轮转分配让各用户下载量接近，避免单个用户额度先被单个大目标吃光。
    """
    usable = [c for c in (channels or []) if getattr(c, "usable", True)]
    if not usable:
        return []
    buckets: List[list] = [[] for _ in usable]
    for i, t in enumerate(targets or []):
        buckets[i % len(usable)].append(t)
    return list(zip(usable, buckets))


def channel_cap(channel, max_videos: int = 0) -> int:
    """该通道本次视频上限（0 = 不限）= min(全局上限, 该店铺剩余额度)。

    剩余额度未知(None)时不额外收紧；额度已知(含 0)时按额度封顶。
    """
    try:
        cap = max(0, int(max_videos or 0))
    except (TypeError, ValueError):
        cap = 0
    rem = getattr(channel, "remaining", None)
    if rem is None:
        return cap
    try:
        rem = max(0, int(rem))
    except (TypeError, ValueError):
        return cap
    return rem if cap <= 0 else min(cap, rem)


def _channel_json_path(out_json: str, channel) -> str:
    """每通道独立的结果 JSON 路径（避免多线程写同一文件互相覆盖）。

    优先按用户(profile)/标签区分：同名或同 shop_id 的不同用户不能共用输出文件。
    """
    p = str(out_json or "")
    if not p:
        return p
    base, ext = os.path.splitext(p)
    tag = str(getattr(channel, "profile", "") or getattr(channel, "tab_id", "")
              or getattr(channel, "shop_id", "") or "ch")
    safe = "".join(c for c in tag if c.isalnum() or c in "-_") or "ch"
    return f"{base}__{safe}{ext or '.json'}"


def _wrap_progress(progress_cb, channel):
    """给通道的进度回调补上用户/店铺标识，并实时写入实际剩余额度台账。

    每完成一次视频地址获取/视频下载，进度事件会带上接口返回的真实剩余额度
    （remaining / remaining_after）；这里立即写入 quota_ledger，前端轮询即可动态更新，
    不必等到整轮下载或自动回传结束。
    """
    qkey = str(getattr(channel, "key", "") or "")
    last_written = {"rem": None}

    def cb(ev):
        try:
            e = dict(ev or {})
            e["profile"] = getattr(channel, "profile", "") or None
            e["shop_id"] = getattr(channel, "shop_id", None)
            e["shop_name"] = getattr(channel, "shop_name", None)
            e["channel"] = getattr(channel, "key", "")
            if qkey:
                rem = event_remaining(e)
                if rem is not None and rem != last_written["rem"]:
                    last_written["rem"] = rem
                    try:
                        from app import storage
                        storage.record_quota(
                            qkey, rem, kind="preview",
                            note=(f"source=shards account={e.get('profile') or ''} "
                                  f"shop={e.get('shop_name') or e.get('shop_id') or ''} "
                                  f"video={e.get('video_id') or ''} "
                                  f"status={e.get('status') or ''}"),
                        )
                    except Exception:  # noqa: BLE001
                        pass
            if progress_cb is not None:
                progress_cb(e)
        except Exception:  # noqa: BLE001
            pass

    return cb


def run_shop_shards(
    session,
    channels,
    targets,
    begin_date: str,
    end_date: str,
    out_dir: str,
    out_json: str,
    per_product: int = 0,
    max_videos: int = 0,
    progress_cb=None,
    remaining_by_product=None,
    concurrency=None,
    runner: Optional[Callable] = None,
    stop_on_preview_exhausted: bool = True,
    existing_by_target=None,
    result_cb=None,
    task_id: str = "",
) -> dict:
    """按用户并行分片下载并合并结果。

    parameters
    ----------
    session     : BrowserSession（多店铺共用同一个浏览器连接）
    channels    : [ShopChannel]（app.browser.shop_channels 发现结果）
    targets     : [(子账号, 商品)] 目标（同 download_videos 的 product_ids）
    out_json    : 合并结果 JSON 路径（每通道另写 <name>__<shop>.json）
    concurrency : 并发店铺上限；None = min(通道数, config.DOWNLOAD_CONCURRENCY)
    runner      : 单通道执行函数（默认 download_videos；测试可注入假实现）

    returns
    -------
    dict: 与 download_videos 兼容的 summary + channels[]（每店铺统计）+ pending_targets[]
    """
    run = runner or download_videos
    usable = [c for c in (channels or []) if getattr(c, "usable", True)]
    shards = shard_targets(targets, usable)
    conc = resolve_concurrency(len(shards), concurrency)
    date_type = date_type_for(begin_date, end_date)

    work: "queue.Queue" = queue.Queue()
    for item in shards:
        work.put(item)

    lock = threading.Lock()
    records: List[dict] = []

    def run_channel(ch, shard) -> dict:
        """执行单个通道（该函数在一个工作线程里跑，通道内串行）。"""
        rec = {
            "profile": getattr(ch, "profile", "") or "",
            "shop_id": getattr(ch, "shop_id", None),
            "shop_name": getattr(ch, "shop_name", None),
            "quota_key": getattr(ch, "key", ""),
            "tab_id": getattr(ch, "tab_id", ""),
            "remaining_before": getattr(ch, "remaining", None),
            "remaining_after": None,
            "targets": len(shard or []),
            "processed": 0,
            "done": 0, "no_data": 0, "failed": 0, "skipped": 0,
            "videos": 0, "skipped_existing": 0, "bytes": 0,
            "quota": {}, "ok": False, "error": "", "skipped_reason": "",
            "_shard": list(shard or []),
            "_detail": None,
        }
        rem = getattr(ch, "remaining", None)
        try:
            rem_zero = rem is not None and int(rem) <= 0
        except (TypeError, ValueError):
            rem_zero = False
        if rem_zero:
            rec["skipped_reason"] = "该用户今日剩余额度为 0，通道未执行"
            return rec
        if not shard:
            rec["skipped_reason"] = "该通道分片为空"
            rec["ok"] = True
            return rec
        cap = channel_cap(ch, max_videos)
        try:
            run_kwargs = dict(
                per_product=per_product,
                max_videos=cap,
                progress_cb=_wrap_progress(progress_cb, ch),
                remaining_by_product=remaining_by_product,
                stop_on_preview_exhausted=stop_on_preview_exhausted,
                tab=getattr(ch, "tab", None),
                existing_by_target=existing_by_target,
            )
            if result_cb is not None:
                run_kwargs["result_cb"] = result_cb
            if task_id:
                run_kwargs["task_id"] = task_id
            detail = run(
                session, shard, begin_date, end_date, out_dir,
                _channel_json_path(out_json, ch),
                **run_kwargs,
            )
        except Exception as e:  # noqa: BLE001 - 单通道异常不能拖垮其它通道
            rec["error"] = str(e)[:200]
            rec["skipped_reason"] = "通道执行异常，未完成目标转入待处理"
            return rec
        detail = detail or {}
        quota = detail.get("quota") or {}
        rec["_detail"] = detail
        rec["processed"] = int(detail.get("total") or 0)
        rec["done"] = int(detail.get("done") or 0)
        rec["no_data"] = int(detail.get("no_data") or 0)
        rec["failed"] = int(detail.get("failed") or 0)
        rec["skipped"] = int(detail.get("skipped") or 0)
        rec["videos"] = int(detail.get("videos_downloaded") or 0)
        rec["skipped_existing"] = int(detail.get("skipped_existing") or 0)
        rec["bytes"] = int(detail.get("bytes") or 0)
        rec["quota"] = dict(quota)
        rec["remaining_after"] = quota.get("last_remaining")
        rec["ok"] = bool(detail.get("ok"))
        return rec

    def worker():
        while True:
            try:
                ch, shard = work.get_nowait()
            except queue.Empty:
                return
            rec = run_channel(ch, shard)
            with lock:
                records.append(rec)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(conc)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 通道顺序与发现顺序一致（线程完成顺序不稳定，输出要稳定便于核对）
    order_ch = {getattr(c, "tab_id", "") or str(i): i for i, c in enumerate(usable)}
    records.sort(key=lambda r: order_ch.get(r.get("tab_id") or "", len(order_ch)))

    # ---- 合并 results（按原目标顺序） ----
    results: List[dict] = []
    for rec in records:
        detail = rec.get("_detail") or {}
        results.extend(detail.get("results") or [])
    order: dict = {}
    for i, t in enumerate(targets or []):
        order.setdefault(_pair_key(t), i)
    results.sort(key=lambda r: order.get(_pair_key(r), len(order)))

    # ---- 待处理目标：通道未执行/异常，或本轮未达成的目标 ----
    # 必须同时包含 partial（商品已下载一部分、因额度耗尽/榜单耗尽中途停下）与
    # skipped/failed/pending：否则“一个商品先下几个，剩余切换其它罗盘用户续下”
    # 在并行分片路径会丢失剩余目标，下一轮不会用其它用户补下。
    pending_keys = set()
    for rec in records:
        if rec.get("skipped_reason") or rec.get("error"):
            for t in rec.get("_shard") or []:
                pending_keys.add(_pair_key(t))
        for r in (rec.get("_detail") or {}).get("results") or []:
            st = str(r.get("status") or "")
            partial = (bool(r.get("partial"))
                       or str(r.get("download_status") or "") in ("partial", "quota_limited"))
            if st in ("skipped", "failed", "pending") or partial:
                pending_keys.add(_pair_key(r))
    pending_targets = [dict(t) for t in (targets or []) if _pair_key(t) in pending_keys]
    unprocessed_pids: List[str] = []
    for t in pending_targets:
        pid = str(t.get("product_id") or "")
        if pid and pid not in unprocessed_pids:
            unprocessed_pids.append(pid)

    partial_products: List[dict] = []
    for rec in records:
        partial_products.extend((rec.get("_detail") or {}).get("partial_products") or [])

    # ---- 合并额度：各店铺额度独立，汇总时相加（未知则不虚构） ----
    quotas = [rec.get("quota") or {} for rec in records]
    firsts = [q.get("first_remaining") for q in quotas if q.get("first_remaining") is not None]
    lasts = [q.get("last_remaining") for q in quotas if q.get("last_remaining") is not None]
    calls = sum(int(q.get("calls") or 0) for q in quotas)
    quota_merged = {
        "calls": calls,
        "first_remaining": (sum(int(x) for x in firsts) if firsts else None),
        "last_remaining": (sum(int(x) for x in lasts) if lasts else None),
        "start_estimate": (sum(int(x) for x in firsts) + 1 if firsts else None),
        "exhausted": any(bool(q.get("exhausted")) for q in quotas),
    }

    def _cnt(key: str) -> int:
        return sum(1 for r in results if r.get("status") == key)

    def _dcnt(key: str) -> int:
        return sum(1 for r in results if r.get("download_status") == key)

    summary = {
        "source": "rank",
        "date_type": date_type,
        "ok": all(r.get("status") in ("done", "no_data", "skipped") for r in results)
              and not any(rec.get("error") for rec in records),
        "total": len(results),
        "done": _cnt("done"),
        "no_data": _cnt("no_data"),
        "failed": _cnt("failed"),
        "skipped": _cnt("skipped"),
        "complete": _dcnt("complete"),
        "partial": _dcnt("partial"),
        "quota_limited": _dcnt("quota_limited"),
        "videos_downloaded": sum(int(rec.get("videos") or 0) for rec in records),
        "skipped_existing": sum(int(rec.get("skipped_existing") or 0) for rec in records),
        "bytes": sum(int(rec.get("bytes") or 0) for rec in records),
        "quota": quota_merged,
        "concurrency": conc,
        "shops": len(usable),
        "outDir": out_dir,
        "results": results,
        "unprocessed_products": unprocessed_pids,
        "partial_products": partial_products,
        "pending_targets": pending_targets,
        "channels": [
            {k: v for k, v in rec.items() if not k.startswith("_")}
            for rec in records
        ],
    }

    parent = os.path.dirname(str(out_json or ""))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if out_json:
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary
