"""多账号并行下载调度器。

把一次下载任务的商品ID按账号分片，每个账号用自己的独立 Chrome（独立端口/登录态）
并发执行 `download_videos`，最后把各账号结果合并成与单账号同构的 detail。
任一账号失败/未登录只影响它那一片（该片商品标记 failed），不拖垮整体。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from app import config, storage
from app.workers_py.download_videos import (
    download_videos, event_remaining, item_key, normalize_targets,
)

from .browser import pool as _pool


def _pid_of(x) -> str:
    """下载目标项的商品ID（项可能是字符串商品ID，也可能是 (子账号, 商品) dict）。"""
    if isinstance(x, dict):
        return str(x.get("product_id") or "")
    return str(x or "")


def _partition(items: list[str], n: int) -> list[list[str]]:
    buckets: list[list[str]] = [[] for _ in range(n)]
    for i, x in enumerate(items):
        buckets[i % n].append(x)
    return [b for b in buckets if b]


def _account_quota_key(acc: dict) -> str:
    """额度键：按 Chrome 用户(profile)独立，同名/同店铺不合并。"""
    nm = str(acc.get("name"))
    try:
        from app.browser.compass_identity import identity_key
        return identity_key(nm) or nm
    except Exception:
        return nm


def _allocate(pids: list[str], accounts: list[dict]) -> tuple[list[list[str]], list[str]]:
    """按各账号的视频地址额度把 pids 分片。

    每个账号容量取最新 preview 额度；全部未知时退化为平均轮询。
    所有账号满后剩余商品作为 unassigned 返回。返回的 chunks 与 accounts 顺序一一对应。

    注意：同一罗盘店铺可能被多个 profile 登录，此时它们共享同一份额度；
    这里按「额度键」合并容量，避免重复计算导致超分。
    """
    keys = [_account_quota_key(a) for a in accounts]
    caps: dict[str, int] = {}
    for k in keys:
        cap = storage.latest_quota(k, "preview")
        if cap is None:
            cap = 0
        cap = max(0, int(cap))
        caps[k] = max(caps.get(k, 0), cap)

    if sum(caps.values()) == 0:
        return _partition(pids, max(1, len(accounts))), []

    chunks: list[list[str]] = [[] for _ in accounts]
    remaining = dict(caps)
    unassigned: list[str] = []
    # 轮询分配（而不是先把第一个账号填满）：只有 2 个商品时也能真正并行到 2 个账号。
    # 每个账号/额度键仍受 remaining 上限约束；所有桶都满后剩余商品进 unassigned。
    cursor = 0
    for pid in pids:
        placed = False
        for _ in range(len(keys)):
            i = cursor % len(keys)
            cursor = (cursor + 1) % len(keys)
            k = keys[i]
            if remaining.get(k, 0) > 0:
                chunks[i].append(pid)
                remaining[k] -= 1
                placed = True
                break
        if not placed:
            unassigned.append(pid)
    return chunks, unassigned


def parallel_download(
    task_id: str,
    pids: list[str],
    begin_date: str,
    end_date: str,
    out_dir: str,
    per_product: int,
    max_videos: int,
    accounts: list[dict],
    progress_cb=None,
    *,
    remaining_by_product: dict | None = None,
    existing_by_target: dict | None = None,
) -> dict:
    # 下载目标归一化：兼容旧「商品ID列表」与新「(子账号, 商品) 对」两种入参，
    # 不做商品级去重（同商品 N 个子账号 = N 条，各下各的）。
    pids = normalize_targets(pids)
    accounts = [a for a in accounts if a.get("name")]
    n = max(1, len(accounts))
    chunks, unassigned = _allocate(pids, accounts)

    def run(acc: dict, chunk: list[str], idx: int):
        qkey_box = {"key": _account_quota_key(acc)}
        last_quota = {"rem": None}

        def cb(ev):
            try:
                e = dict(ev or {})
                e["account"] = acc.get("name")
                rem = event_remaining(e)
                if rem is not None and rem != last_quota["rem"]:
                    last_quota["rem"] = rem
                    try:
                        storage.record_quota(
                            qkey_box["key"], rem, kind="preview",
                            note=(f"account={acc.get('name')} multi task={task_id} "
                                  f"video={e.get('video_id') or ''} status={e.get('status') or ''}"),
                        )
                    except Exception:
                        pass
                if progress_cb is not None:
                    progress_cb(e)
            except Exception:
                pass

        try:
            sess = _pool.get_session(acc)
            # 识别该账号当前登录的罗盘店铺，额度按店铺归属（失败不影响下载）
            try:
                from app.browser.compass_identity import resolve_compass_identity, save_identity
                save_identity(str(acc.get("name")), resolve_compass_identity(sess, force=True))
                qkey_box["key"] = _account_quota_key(acc)
            except Exception:
                pass
            out_json = str((config.DATA_DIR / f"download_{task_id}_{acc.get('name')}_{idx}.json").resolve())
            d = download_videos(
                sess, chunk, begin_date, end_date, out_dir, out_json,
                per_product=per_product, max_videos=max_videos,
                progress_cb=cb,
                remaining_by_product=remaining_by_product,
                existing_by_target=existing_by_target,
            )
            return acc, d
        except Exception as e:  # noqa: BLE001
            # 该账号整体失败：把它分到的商品标记 failed，不中断其它账号
            msg = str(e).splitlines()[0][:160]
            return acc, {
                "results": [{"product_id": _pid_of(p),
                             "advertiser_id": (str(p.get("advertiser_id") or "")
                                               if isinstance(p, dict) else ""),
                             "status": "failed", "message": msg, "videos": []} for p in chunk],
                "done": 0, "no_data": 0, "failed": len(chunk), "skipped": 0,
                "videos_downloaded": 0, "bytes": 0, "quota": {},
            }

    with ThreadPoolExecutor(max_workers=n) as ex:
        futs = [
            ex.submit(run, acc, chunk, i)
            for i, (acc, chunk) in enumerate(zip(accounts, chunks))
            if chunk
        ]
        got = [f.result() for f in futs]

    counts = {k: 0 for k in ("done", "no_data", "failed", "skipped")}
    results: list[dict] = []
    videos_downloaded = 0
    skipped_existing = 0
    total_bytes = 0
    per_account: list[dict] = []
    for acc, d in got:
        acc_results = d.get("results", []) or []
        for r in acc_results:
            # 标注账号归属，便于主流程按账号落库
            if isinstance(r, dict) and not r.get("account"):
                r["account"] = acc.get("name")
        results.extend(acc_results)
        for k in counts:
            counts[k] += int(d.get(k, 0) or 0)
        videos_downloaded += int(d.get("videos_downloaded", 0) or 0)
        skipped_existing += int(d.get("skipped_existing", 0) or 0)
        total_bytes += int(d.get("bytes", 0) or 0)
        q = d.get("quota") or {}
        per_account.append({
            "account": acc.get("name"), "port": acc.get("port"),
            "done": d.get("done", 0), "failed": d.get("failed", 0),
            "videos_downloaded": d.get("videos_downloaded", 0),
            "quota": q,
        })
        # 按账号分别记额度（账号级额度池，不混池）
        try:
            if q.get("last_remaining") is not None:
                storage.record_quota(
                    _account_quota_key(acc), int(q["last_remaining"]), kind="preview",
                    note=f"account={acc.get('name')} multi task={task_id} calls={q.get('calls')}",
                )
        except Exception:
            pass

    # 视频地址额度不足、未分配到账号的目标统一标记 skipped
    for item in unassigned:
        results.append({
            "product_id": _pid_of(item),
            "advertiser_id": (str(item.get("advertiser_id") or "")
                              if isinstance(item, dict) else ""),
            "status": "skipped",
            "message": "视频地址额度不足，未分配", "videos": [],
        })
    counts["skipped"] += len(unassigned)

    order = {item_key(p): i for i, p in enumerate(pids)}
    results.sort(key=lambda r: order.get(
        item_key({"advertiser_id": r.get("advertiser_id"),
                  "product_id": r.get("product_id")}), 0))

    return {
        "ok": all(r.get("status") in ("done", "no_data", "skipped") for r in results),
        "total": len(results),
        **counts,
        "videos_downloaded": videos_downloaded,
        "skipped_existing": skipped_existing,
        "bytes": total_bytes,
        "quota": {"multi": True, "accounts": per_account},
        "per_account": per_account,
        "results": results,
    }

