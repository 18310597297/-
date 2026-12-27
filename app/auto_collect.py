"""启动自动采集：零浏览器快照 + 可选后台 preview 额度探测。

快照只读本地数据（Chrome profile / 罗盘身份缓存 / 额度台账），不启动浏览器、
不导航、不扣额度。后台探测默认关闭，仅探测 preview 额度（不探测会扣额的 detail）。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Dict, List, Optional

from app import chrome_profiles, storage
from app.browser import compass_identity

_STATUS_KEYS = ("running", "done", "total", "last_error", "started_at", "finished_at")

_probe_lock = threading.Lock()
_probe_thread: Optional[threading.Thread] = None
_probe_state: Dict[str, object] = {
    "running": False,
    "done": 0,
    "total": 0,
    "last_error": "",
    "started_at": None,
    "finished_at": None,
}


def _identity_key(ident: Optional[dict], profile: str = "") -> Optional[str]:
    """额度池键：按 Chrome 用户(profile)登录态独立记账，不按店铺名/店铺ID合并。"""
    if not ident or not ident.get("ok"):
        return None
    if profile:
        return "profile:" + str(profile)
    return None


def _source_from_note(note: str) -> str:
    n = (note or "").lower()
    if "source=page" in n:
        return "page"
    if "source=api" in n or "entity" in n:
        return "api"
    return "ledger" if n else ""


def _latest_meta(key: str, kind: str) -> Optional[dict]:
    try:
        return storage.latest_quota_meta(key, kind=kind)
    except Exception:
        return None


def _pick_latest(preview: Optional[dict]):
    """返回 (preview_remaining, last_observed_at, source)。"""
    prev_rem = preview.get("remaining") if preview else None
    last_at = preview.get("observed_at") if preview else None
    source = _source_from_note(preview.get("note", "")) if preview else ""
    return prev_rem, last_at, source


def snapshot() -> dict:
    """零浏览器快照：返回 profiles / pools / counts。纯本地，不启动浏览器。"""
    try:
        rows = chrome_profiles.list_profiles() or []
    except Exception:
        rows = []

    try:
        identities = compass_identity.load_map() or {}
    except Exception:
        identities = {}

    prepared: List[tuple] = []
    keys: List[str] = []
    for row in rows:
        name = str(row.get("name") or row.get("profile") or "")
        if not name:
            continue
        try:
            has_login = bool(chrome_profiles.has_login_cookie(name))
        except Exception:
            has_login = False
        ident = identities.get(name) or {}
        qk = _identity_key(ident, name)
        if qk and qk not in keys:
            keys.append(qk)
        prepared.append((name, row, ident, qk, has_login))

    preview_map: Dict[str, dict] = {}
    try:
        if keys:
            preview_map = storage.latest_quota_many(keys, kind="preview") or {}
    except Exception:
        preview_map = {}

    profiles: List[dict] = []
    pools: Dict[str, dict] = {}

    for name, row, ident, qk, has_login in prepared:
        preview = preview_map.get(qk) if qk else None
        if qk and preview is None:
            preview = _latest_meta(qk, "preview")
        prev_rem, last_at, source = _pick_latest(preview)

        shop_id = str(ident["shop_id"]) if ident.get("shop_id") not in (None, "") else None
        shop_name = str(ident["shop_name"]) if ident.get("shop_name") not in (None, "") else None

        profiles.append({
            "profile": name,
            "display_name": str(row.get("display_name") or name),
            "has_login": bool(has_login),
            "shop_id": shop_id,
            "shop_name": shop_name,
            "preview_remaining": prev_rem,
            "observed_at": last_at,
            "source": source,
        })

        if not qk:
            continue
        pool = pools.get(qk)
        if pool is None:
            pool = {
                "quota_key": qk,
                "shop_id": shop_id,
                "shop_name": shop_name,
                "profiles": [name],
                "preview_remaining": prev_rem,
                "last_observed_at": last_at,
                "source": source,
            }
            pools[qk] = pool
        else:
            pool["profiles"].append(name)
            if pool.get("shop_id") is None and shop_id:
                pool["shop_id"] = shop_id
            if pool.get("shop_name") is None and shop_name:
                pool["shop_name"] = shop_name
            if pool.get("preview_remaining") is None and prev_rem is not None:
                pool["preview_remaining"] = prev_rem
            if last_at is not None and (
                    pool.get("last_observed_at") is None or last_at > pool["last_observed_at"]):
                pool["last_observed_at"] = last_at
                pool["source"] = source

    pool_list = list(pools.values())
    return {
        "generated_at": int(time.time()),
        "profiles": profiles,
        "pools": pool_list,
        "counts": {"profiles": len(profiles), "pools": len(pool_list)},
    }


def _flag_enabled() -> bool:
    return str(os.environ.get("JULIANG_STARTUP_QUOTA_SCAN", "0")).strip().lower() in (
        "1", "true", "yes", "on")


def _resolve_interval(value) -> int:
    if value is not None:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            pass
    try:
        return max(0, int(os.environ.get("JULIANG_STARTUP_QUOTA_INTERVAL", "5")))
    except (TypeError, ValueError):
        return 5


def _probe_targets(profiles=None) -> List[str]:
    if profiles is not None:
        return [str(p) for p in profiles if p]
    try:
        identities = compass_identity.load_map() or {}
    except Exception:
        identities = {}
    out: List[str] = []
    for name, ident in identities.items():
        if _identity_key(ident, name):
            out.append(str(name))
    return out


def _probe_loop(targets: List[str], interval: int) -> None:
    global _probe_thread
    try:
        from app.browser import session_factory
        from app.browser.compass_identity import resolve_compass_identity, save_identity
        from app.browser.shop_channels import _probe_remaining_by_cached_ref
    except Exception as e:  # noqa: BLE001
        with _probe_lock:
            _probe_state.update({"running": False, "last_error": str(e)[:200],
                                 "finished_at": int(time.time())})
            _probe_thread = None
        return

    # 探测前 Chrome 是否已运行：仅关闭本次探测拉起的 Chrome，不误关用户已开的窗口
    try:
        was_running = bool(session_factory.port_alive())
    except Exception:  # noqa: BLE001
        was_running = False

    for idx, name in enumerate(targets):
        if idx and interval:
            time.sleep(interval)
        try:
            session = session_factory.get_session(name)
            # 每个用户都用自己当前登录态重新识别店铺（force=True，避免复用别的 profile 身份）
            ident = resolve_compass_identity(session, force=True)
            save_identity(name, ident)
            if not ident.get("ok"):
                continue
            rem_p, src_p = _probe_remaining_by_cached_ref(
                session, getattr(session, "tab", None), ident.get("shop_id"))
            if rem_p is not None:
                storage.record_quota(
                    "profile:" + str(name), int(rem_p), kind="preview",
                    note=f"source=api probe={src_p or 'api'} trigger=startup profile={name}")
        except Exception as e:  # noqa: BLE001
            with _probe_lock:
                _probe_state["last_error"] = name + ": " + str(e)[:160]
        finally:
            with _probe_lock:
                _probe_state["done"] = idx + 1

    # 罗盘账号额度探测完成：程序启动的 Chrome 立即关闭，不残留窗口；用户 Chrome 只释放工作标签
    try:
        if session_factory.is_program_owned():
            session_factory.close_chrome()
        else:
            session_factory.detach_current()
    except Exception:  # noqa: BLE001
        pass
    with _probe_lock:
        _probe_state.update({"running": False, "finished_at": int(time.time())})
        _probe_thread = None


def start_background_probe(profiles=None, interval=None) -> dict:
    """按 env 开关启动后台 preview 额度探测；串行，绝不探测 detail 额度。"""
    global _probe_thread
    if not _flag_enabled():
        return {"ok": True, "started": False, "reason": "disabled"}

    targets = _probe_targets(profiles)
    with _probe_lock:
        if _probe_state.get("running"):
            return {"ok": True, "started": False, "reason": "already_running"}
        if not targets:
            return {"ok": True, "started": False, "reason": "no_targets"}
        _probe_state.update({
            "running": True,
            "done": 0,
            "total": len(targets),
            "last_error": "",
            "started_at": int(time.time()),
            "finished_at": None,
        })
        t = threading.Thread(target=_probe_loop,
                             args=(list(targets), _resolve_interval(interval)),
                             daemon=True)
        _probe_thread = t
        t.start()
    return {"ok": True, "started": True, "total": len(targets)}


def probe_status() -> dict:
    with _probe_lock:
        return {k: _probe_state.get(k) for k in _STATUS_KEYS}
