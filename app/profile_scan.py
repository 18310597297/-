"""自动扫描 9223 Chrome 里的**全部个人资料（profile）**，串行登录检测并采集账号信息。

对每个 profile：
  1) 千川：打开 org-select → `/api/ebp/ebp_info/get_root_ebp` 取组织列表，
     再取 `get_global_info` 的用户名；
  2) 账户信息：对每个组织 `list_org_accounts` 列出全部广告户；
  3) 罗盘：打开商品卡列表页判登录，并识别当前店铺主体；
  4) 可选 capture：落盘全部 cookie / localStorage / sessionStorage / UA（含敏感值，仅本机）。

串行执行（同一 Chrome 一次只用一个 profile），每个 profile 结束释放会话，
不会并行、不会新起 Chrome 实例。结果写 data/profile_scan.json；API 只返回摘要。
"""
from __future__ import annotations

import io
import json
import logging
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from app import chrome_profiles as profiles
from app import config

_LOG = logging.getLogger("juliang")

_LOCK = threading.Lock()
_STATE: dict = {
    "running": False,
    "total": 0,
    "done": 0,
    "current": "",
    "started_at": None,
    "finished_at": None,
    "error": "",
    "results": [],
    "report": None,
    "trigger": "manual",
    "auto": {},
    "stopped": False,
}
_THREAD: Optional[threading.Thread] = None
_STOP = threading.Event()

COMPASS_URL = "https://compass.jinritemai.com/shop/merchandise-traffic"
_LOGIN_TEXT = "商品卡列表"
_LOGIN_NEG = ("扫码登录", "请登录", "验证码")


class ScanStopped(BaseException):
    """扫描被手动停止：在阶段边界抛出，快速中止当前 profile（已完成结果保留）。

    继承 BaseException（类似 asyncio.CancelledError）：确保不会被各阶段
    「失败隔离」的 `except Exception` 吞掉，从而真正中止而不是记一条错误继续跑。
    """


def _check_stop() -> None:
    """阶段边界检查停止标记；已请求停止则中止当前 profile。"""
    if _STOP.is_set():
        raise ScanStopped()


def _sleep(seconds: float) -> None:
    """可被停止打断的 sleep（避免停止后仍等待固定的页面加载时长）。"""
    end = time.time() + max(0.0, float(seconds))
    while True:
        remaining = end - time.time()
        if remaining <= 0:
            return
        if _STOP.is_set():
            return
        time.sleep(min(0.2, remaining))


def report_path() -> Path:
    return (config.DATA_DIR / "profile_scan.json").resolve()


def load_report() -> dict | None:
    p = report_path()
    if not p.exists():
        return None
    try:
        with io.open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def state() -> dict:
    with _LOCK:
        return dict(_STATE)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fetch_json(session, url: str, timeout: int = 15000):
    try:
        return session.fetch_json(url, timeout=timeout)
    except Exception:
        return None


def _scan_one(name: str, capture: bool) -> dict:
    """扫描单个 profile（会切到该 profile 的窗口，串行）。"""
    from app.browser.session_factory import get_session
    from app.browser.ebp import list_ebps
    from app.browser.org_accounts import list_org_accounts

    res: dict = {
        "profile": name,
        "qianchuan": {"ok": False, "user": ""},
        "compass": {"ok": False, "shop": None},
        "orgs": [],
        "accounts": [],
        "scanned_at": None,
        # 今日剩余可预览视频数量（只读；读不到记 unknown，不虚构默认值）
        "quota": {"preview_remaining": None, "source": "unknown", "observed_at": None},
        "quota_key": None,
        "usable_for_switch": False,
        "error": "",
    }
    # 停止响应：每个阶段开始前检查（单阶段阻塞调用无法中断，但阶段间可秒级中止）
    _check_stop()
    session = get_session(name, headless=config.DP_HEADLESS, allow_attach=True)
    _check_stop()

    # ---- 千川登录 / 用户 ----
    try:
        session.goto("https://business.oceanengine.com/org-select", timeout=60000)
        _sleep(2.5)
        _check_stop()
        gi = _fetch_json(session, "/api/ebp/ebp_info/get_global_info")
        if isinstance(gi, dict) and gi.get("code") == 0 and (gi.get("data") or {}).get("coreUser"):
            res["qianchuan"] = {"ok": True,
                                "user": str(((gi.get("data") or {}).get("coreUser") or {}).get("name") or "")}
    except Exception as e:  # noqa: BLE001
        res["error"] += f"qianchuan:{str(e)[:120]};"

    # ---- 组织 + 账户信息 ----
    _check_stop()
    try:
        orgs = list_ebps(session, force=True)
        res["orgs"] = orgs
        for org in orgs:
            _check_stop()
            rid = str(org.get("rootId") or "")
            if not rid:
                continue
            try:
                accs = list_org_accounts(session, rid)
            except Exception:
                accs = []
            for a in accs:
                a["ebpid"] = rid
                a["org_name"] = org.get("rootName") or ""
            res["accounts"].extend(accs)
    except Exception as e:  # noqa: BLE001
        res["error"] += f"orgs:{str(e)[:120]};"

    # ---- 罗盘登录 / 店铺主体 ----
    _check_stop()
    try:
        session.goto(COMPASS_URL, timeout=60000)
        _sleep(3.5)
        _check_stop()
        t = session.text() or ""
        ok = _LOGIN_TEXT in t and not any(w in t[:400] for w in _LOGIN_NEG)
        shop = None
        if ok:
            try:
                from app.browser.compass_identity import resolve_compass_identity
                shop = resolve_compass_identity(session, force=True)
            except Exception:
                shop = None
        res["compass"] = {"ok": bool(ok), "shop": shop}
        # 扫描结果**显式持久化身份**：已登录写真实店铺；未登录写 ok=False 覆盖旧缓存，
        # 防止未登录用户仍沿用旧身份/旧额度显示。
        try:
            from app.browser.compass_identity import save_identity
            if ok and shop:
                save_identity(name, shop)
            else:
                save_identity(name, {"ok": False, "shop_id": None,
                                     "shop_name": None, "user_id": None})
        except Exception as e:  # noqa: BLE001
            res["error"] += f"save_identity:{str(e)[:120]};"
    except Exception as e:  # noqa: BLE001
        res["error"] += f"compass:{str(e)[:120]};"

    # ---- 额度键（= 用户额度池键；未登录不归属额度池） ----
    if res["compass"]["ok"]:
        try:
            from app.browser.compass_identity import identity_key
            res["quota_key"] = identity_key(name)
        except Exception:
            res["quota_key"] = None
    else:
        res["quota_key"] = None

    # ---- 今日剩余可预览视频数量（已登录则以实际接口探测返回值为准；未登录不探测） ----
    _check_stop()
    if not res["compass"]["ok"]:
        res["quota"] = {"preview_remaining": None, "source": "not_logged_in",
                        "observed_at": None}
    elif getattr(config, "LOGIN_DETECT_READ_QUOTA", True):
        try:
            from app.browser.compass_accounts import read_preview_remaining
            remaining = None
            source = "unknown"
            # 先用该账号自己的登录态调接口实测一次（接口返回实际多少就记多少，占位值按未知）。
            try:
                from app.browser.shop_channels import _probe_remaining_by_cached_ref
                shop_id = (shop or {}).get("shop_id") if isinstance(shop, dict) else None
                rem2, _src2 = _probe_remaining_by_cached_ref(
                    session, getattr(session, "tab", None), shop_id)
                if rem2 is not None:
                    remaining = int(rem2)
                    source = "api"
            except Exception as e:  # noqa: BLE001
                res["error"] += f"quota_probe:{str(e)[:100]};"
            if remaining is None:
                # 接口未取到真实值时再用页面实际数值兜底（占位值/空值不会返回数字）。
                page_rem = read_preview_remaining(session)
                if page_rem is not None:
                    remaining = int(page_rem)
                    source = "page"
            if remaining is not None:
                res["quota"] = {"preview_remaining": int(remaining), "source": source,
                                "observed_at": int(time.time())}
                qkey = res.get("quota_key")
                if qkey:
                    try:
                        from app import storage
                        storage.record_quota(
                            qkey, int(remaining), kind="preview",
                            note=f"source={source} trigger=scan profile={name}",
                        )
                    except Exception as e:  # noqa: BLE001
                        res["error"] += f"record_quota:{str(e)[:120]};"
            # 读不到：保持 source=unknown（不虚构数值；前端按空值规则展示）
        except Exception as e:  # noqa: BLE001 失败隔离：额度读取异常不影响其余字段
            res["quota"]["source"] = "unknown"
            res["error"] += f"quota:{str(e)[:120]};"

    # 可用于自动切换 = 罗盘已登录 且 识别到店铺（有额度池键）
    res["usable_for_switch"] = bool(res["compass"]["ok"] and res.get("quota_key"))

    # ---- 可选：cookie / storage ----
    _check_stop()
    if capture:
        try:
            page = session.page
            cookies = page.cookies(all_domains=True) or []
            ua = page.run_js("return navigator.userAgent") or ""
            ses = session.tab
            ls = {}
            ss = {}
            try:
                ls["qianchuan"] = ses.run_js(
                    "try{var o={};for(var i=0;i<localStorage.length;i++){var k=localStorage.key(i);o[k]=localStorage.getItem(k);}return o;}catch(e){return {}}")
            except Exception:
                pass
            try:
                ss["qianchuan"] = ses.run_js(
                    "try{var o={};for(var i=0;i<sessionStorage.length;i++){var k=sessionStorage.key(i);o[k]=sessionStorage.getItem(k);}return o;}catch(e){return {}}")
            except Exception:
                pass
            res["capture"] = {
                "cookie_count": len(cookies),
                "cookies": cookies,
                "user_agent": ua,
                "local_storage": ls,
                "session_storage": ss,
                "captured_at": _now(),
            }
        except Exception as e:  # noqa: BLE001
            res["error"] += f"capture:{str(e)[:120]};"
    res["scanned_at"] = _now()
    res["ok"] = bool(res["qianchuan"]["ok"] or res["compass"]["ok"])
    return res


def _auto_snapshot() -> dict:
    """自动识别状态快照（写入报告，便于重启后回看上次识别来源）。"""
    try:
        from app import login_detect
        return login_detect.status()
    except Exception:
        return {}


def _runner(names: List[str], capture: bool, on_done=None, trigger: str = "manual") -> None:
    from app.browser.session_factory import detach_current, port_alive

    # 扫描前是否已有用户正在运行的 Chrome：有则扫描结束绝不能关闭整个浏览器（避免误关其它罗盘窗口）
    try:
        chrome_was_running = bool(port_alive())
    except Exception:  # noqa: BLE001
        chrome_was_running = False

    with _LOCK:
        _STATE.update(running=True, total=len(names), done=0, current="",
                      started_at=_now(), finished_at=None, error="", results=[],
                      trigger=trigger, stopped=False)
    results: List[dict] = []
    for i, name in enumerate(names, 1):
        if _STOP.is_set():
            break
        with _LOCK:
            _STATE.update(current=name, done=i - 1)
        try:
            from app import login_detect
            login_detect.set_progress(total=len(names), done=i - 1, current=name)
        except Exception:
            pass
        try:
            r = _scan_one(name, capture)
        except ScanStopped:
            # 手动停止：丢弃当前未完成的 profile，保留已完成结果，尽快结束
            try:
                detach_current()
            except Exception:
                pass
            break
        except Exception as e:  # noqa: BLE001
            r = {"profile": name, "ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}",
                 "qianchuan": {"ok": False, "user": ""}, "compass": {"ok": False, "shop": None},
                 "orgs": [], "accounts": [],
                 "quota": {"preview_remaining": None, "source": "unknown", "observed_at": None},
                 "quota_key": None, "usable_for_switch": False}
        results.append(r)
        # 串行：每个 profile 结束后只释放本会话工作标签，不关闭整个 Chrome
        # （后续 profile 继续复用同一浏览器窗口；扫描收尾再按拥有权决定是否关闭）
        try:
            detach_current()
        except Exception:
            pass
        with _LOCK:
            _STATE.update(done=i, results=[_summary(x) for x in results])
        time.sleep(0.5)

    stopped = _STOP.is_set()
    auto_snapshot = _auto_snapshot()
    report = {"scanned_at": _now(), "trigger": trigger, "stopped": stopped,
              "auto": auto_snapshot, "profiles": results}
    try:
        report_path().parent.mkdir(parents=True, exist_ok=True)
        with io.open(report_path(), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    # 罗盘/账号探测完成：仅当本次扫描是自己拉起 Chrome（扫描前用户没有运行 Chrome）时才关闭，
    # 避免误关用户原本开着/其它罗盘 Chrome 窗口；用户主动中止扫描时也不关闭，便于接管页面。
    if not stopped:
        if chrome_was_running:
            _LOG.info("[账号扫描] 探测完成：Chrome 为用户原有窗口，保留不关闭")
        else:
            try:
                from app.browser.session_factory import close_chrome, is_program_owned
                if is_program_owned():
                    closed = close_chrome()
                    _LOG.info("[账号扫描] 探测完成已关闭本次启动的 Chrome: %s", closed)
                else:
                    _LOG.info("[账号扫描] 探测完成：未确认 Chrome 由本次启动，保留不关闭")
            except Exception as e:  # noqa: BLE001
                _LOG.warning("[账号扫描] 探测完成关闭 Chrome 失败: %s", str(e)[:160])
    with _LOCK:
        _STATE.update(running=False, current="", finished_at=_now(), stopped=stopped,
                      results=[_summary(x) for x in results],
                      report=str(report_path()), trigger=trigger, auto=auto_snapshot)
    if on_done is not None:
        try:
            on_done()
        except Exception:
            pass


def _summary(r: dict) -> dict:
    """API 返回用的摘要（不含 cookie 值）。"""
    cap = r.get("capture") or {}
    cp = r.get("compass") or {}
    shop_obj = cp.get("shop") if isinstance(cp, dict) else None
    shop = shop_obj.get("shop_id") if isinstance(shop_obj, dict) else None
    shop_name = shop_obj.get("shop_name") if isinstance(shop_obj, dict) else None
    quota = r.get("quota") or {"preview_remaining": None, "source": "unknown",
                               "observed_at": None}
    quota_key = r.get("quota_key")
    return {
        "profile": r.get("profile"),
        "ok": bool(r.get("ok")),
        "qianchuan": r.get("qianchuan"),
        "compass": r.get("compass"),
        "shop": shop,
        "shop_name": shop_name,
        "quota": quota,
        "quota_key": quota_key,
        "usable_for_switch": bool(r.get("usable_for_switch", bool(cp.get("ok") and quota_key))),
        "orgs": r.get("orgs") or [],
        "account_count": len(r.get("accounts") or []),
        "accounts": r.get("accounts") or [],
        "error": r.get("error") or "",
        "scanned_at": r.get("scanned_at"),
        "capture": ({"cookie_count": cap.get("cookie_count", 0),
                     "captured_at": cap.get("captured_at")} if cap else None),
    }


def start_scan(names: Optional[List[str]] = None, capture: bool = False,
               on_done=None, trigger: str = "manual") -> dict:
    """启动一次串行全量/指定 profile 扫描。

    trigger: "manual"（用户点按钮） | "auto"（启动自动识别）。写入运行状态与报告。
    """
    global _THREAD
    trigger = "auto" if str(trigger) == "auto" else "manual"
    with _LOCK:
        if _STATE.get("running"):
            return {"ok": False, "message": "扫描进行中"}
        all_names = [p["name"] for p in profiles.get_accounts(with_login=False)]
        target = [str(n) for n in (names or all_names) if str(n) in all_names]
        if not target:
            return {"ok": False, "message": "没有可扫描的 profile"}
        if _THREAD is not None and _THREAD.is_alive():
            return {"ok": False, "message": "扫描进行中"}
        _STOP.clear()
        _STATE.update(running=True, total=len(target), done=0, current="",
                      started_at=_now(), finished_at=None, error="", results=[],
                      trigger=trigger, auto={}, stopped=False)
        _THREAD = threading.Thread(
            target=_runner, args=(target, bool(capture), on_done, trigger), daemon=True)
        _THREAD.start()
        return {"ok": True, "profiles": target, "trigger": trigger}


def stop_scan() -> None:
    _STOP.set()
