"""多开 Chrome 实例：等待登录 + 保存 cookie / 登录信息。

用途（2026-12-11）：
- 每个「实例」= 独立端口 + 独立 user-data-dir 的 Chrome（见 app/instances.py）。
- 用户在实例窗口里登录千川/罗盘后，本模块自动探测登录态，并把**该实例**的
  cookie 罐、localStorage、登录用户、罗盘店铺主体等落盘到
  `data/instance_sessions/<name>.json`，供后续换机/排查/复用。

安全边界：
- 只读取 cookie / localStorage 与登录状态，绝不执行登录、退出、验证码等操作。
- API 只返回摘要（数量、域名、用户、店铺、时间），**不返回 cookie 值**；
  完整内容仅保存在本机 data 目录。
- 若实例端口就是主 9223 且后台任务正占用浏览器，等待/抓取会跳过，不打断任务。
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from app import config
from app.browser import cdp, pool
from app.browser.driver import BrowserSession
from app.workers_py.check_login import probe_login

_LOCK = threading.Lock()
_STATE: dict[str, dict] = {}
_THREADS: dict[str, threading.Thread] = {}

QC_URL = (
    "https://business.oceanengine.com/ebp/account-manage/ecp/bidding/universe/uni"
    "?ebpid={ebpid}"
)
QC_GLOBAL_INFO = "/api/ebp/ebp_info/get_global_info"
COMPASS_URL = "https://compass.jinritemai.com/shop/merchandise-traffic"


# ---------------------------------------------------------------------------
# 文件 / 摘要
# ---------------------------------------------------------------------------

def session_dir() -> Path:
    d = Path(config.DATA_DIR) / "instance_sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe(name: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", str(name or ""))[:60] or "instance"


def session_file(name: str) -> Path:
    return session_dir() / (_safe(name) + ".json")


def load_session(name: str) -> dict | None:
    try:
        return json.loads(session_file(name).read_text(encoding="utf-8"))
    except Exception:
        return None


def session_summary(name: str) -> dict | None:
    """只返回可安全展示的摘要（不含 cookie/localStorage 的值）。"""
    data = load_session(name)
    if not isinstance(data, dict):
        return None
    login = data.get("login") or {}
    return {
        "captured_at": data.get("captured_at"),
        "checked_at": data.get("checked_at"),
        "cookie_count": data.get("cookie_count", 0),
        "cookie_domains": (data.get("cookie_domains") or [])[:12],
        "user_agent": data.get("user_agent", ""),
        "compass": bool(login.get("compass")),
        "qianchuan": bool(login.get("qianchuan")),
        "user": login.get("user", ""),
        "shop": login.get("shop") or None,
        "storage_keys": data.get("storage_keys") or {},
        "session_keys": {k: sorted(v.keys()) for k, v in (data.get("session_storage") or {}).items()
                         if isinstance(v, dict)},
        "file": str(session_file(name)),
    }


def get_state(name: str) -> dict:
    return dict(_STATE.get(name, {}))


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------

def _row(name: str) -> dict:
    for a in pool.load_accounts():
        if str(a.get("name")) == str(name):
            return a
    raise ValueError(f"实例不存在：{name}")


def _is_main_port(port: int) -> bool:
    return int(port) == int(getattr(config, "CHROME_PORT", 9223))


def _main_browser_busy() -> bool:
    """主 9223 是否正被后台任务占用（避免抓取时和取数/下载抢标签页）。"""
    try:
        from app.main import _BROWSER_BUSY
        return _BROWSER_BUSY.locked()
    except Exception:
        return False


def _ls_snapshot(tab) -> dict:
    """读取当前页 origin 的 localStorage（返回 dict；失败返回空）。"""
    try:
        raw = tab.run_js(
            "return JSON.stringify(Object.assign({}, window.localStorage))"
        )
        j = json.loads(raw) if isinstance(raw, str) and raw else {}
        return j if isinstance(j, dict) else {}
    except Exception:
        return {}


def _ss_snapshot(tab) -> dict:
    """读取当前页 origin 的 sessionStorage（返回 dict；失败返回空）。"""
    try:
        raw = tab.run_js(
            "return JSON.stringify(Object.assign({}, window.sessionStorage))"
        )
        j = json.loads(raw) if isinstance(raw, str) and raw else {}
        return j if isinstance(j, dict) else {}
    except Exception:
        return {}


def _read_qianchuan_user(session, ebpid: str) -> str:
    """打开千川 EBP 页并读当前登录用户（只读接口）。"""
    try:
        session.goto(QC_URL.format(ebpid=ebpid), timeout=45000)
        time.sleep(2.2)
        j = session.fetch_json(QC_GLOBAL_INFO, timeout=15000)
        if isinstance(j, dict) and j.get("code") == 0:
            core = (j.get("data") or {}).get("coreUser") or {}
            return core.get("name") or ""
    except Exception:
        pass
    return ""


def capture_instance(name: str, session: BrowserSession | None = None,
                     navigate: bool = True, launch: bool = False) -> dict:
    """抓取某实例的登录态、cookie、localStorage 与店铺主体，落盘并返回摘要。

    - launch=True 且端口未开：先启动该实例的可见 Chrome。
    - navigate=True：在实例的工作标签里打开千川/罗盘以获取登录用户、店铺主体和
      localStorage；只读，不点击登录/退出。
    """
    row = _row(name)
    port = int(row.get("port") or 0)
    ud = str(row.get("user_data_dir") or "")
    if not port:
        raise ValueError("实例端口无效")

    if launch and not cdp.port_reachable(port):
        from app.instances import launch_instance
        launch_instance(name)
        for _ in range(50):
            if cdp.port_reachable(port):
                break
            time.sleep(0.4)

    if not cdp.port_reachable(port):
        raise RuntimeError(f"实例 {name} 的 Chrome 未启动（端口 {port} 未监听）")

    with _LOCK:
        own = session is None
        sess = session
        try:
            if sess is None:
                sess = BrowserSession(attach=True, port=port, profile_dir=ud)
                sess.start()

            probe = probe_login(sess)
            qc_user = ""
            shop = None
            ls: dict[str, dict] = {}
            ss: dict[str, dict] = {}

            if navigate and (probe.get("qianchuan") or probe.get("compass")):
                if probe.get("qianchuan"):
                    qc_user = _read_qianchuan_user(sess, str(getattr(config, "DEFAULT_EBPID", "")))
                    ls["qianchuan"] = _ls_snapshot(sess.tab)
                    ss["qianchuan"] = _ss_snapshot(sess.tab)
                    ls.setdefault("_origins", {})["qianchuan"] = "business.oceanengine.com"
                if probe.get("compass"):
                    try:
                        from app.browser.compass_identity import resolve_compass_identity
                        ident = resolve_compass_identity(sess, force=True)
                        if ident.get("ok"):
                            shop = ident
                    except Exception:
                        pass
                    ls["compass"] = _ls_snapshot(sess.tab)
                    ss["compass"] = _ss_snapshot(sess.tab)
                    ls.setdefault("_origins", {})["compass"] = "compass.jinritemai.com"

            cookies = sess.page.cookies(all_domains=True) or []
            try:
                ua = sess.tab.run_js("return navigator.userAgent") or ""
            except Exception:
                ua = ""
        finally:
            if own and sess is not None:
                try:
                    sess.quit()
                except Exception:
                    pass

    cookie_rows = []
    for c in cookies if isinstance(cookies, list) else []:
        if not isinstance(c, dict):
            continue
        cookie_rows.append({
            "name": c.get("name"),
            "value": c.get("value"),
            "domain": c.get("domain"),
            "path": c.get("path"),
            "expiry": c.get("expiry") or c.get("expires"),
            "secure": c.get("secure"),
            "httpOnly": c.get("httpOnly") or c.get("http_only"),
            "sameSite": c.get("sameSite"),
        })
    domains = sorted({str(c.get("domain") or "") for c in cookie_rows if c.get("domain")})
    now = time.time()

    compass_ok = bool(probe.get("compass"))
    qc_ok = bool(probe.get("qianchuan"))
    data = {
        "sensitive": True,
        "note": "本文件包含登录 cookie，仅保存在本机；请勿外传/上传公开仓库。",
        "name": str(name),
        "port": port,
        "user_data_dir": ud,
        "captured_at": now,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "user_agent": ua,
        "cookie_count": len(cookie_rows),
        "cookie_domains": domains,
        "cookies": cookie_rows,
        "storage": ls,
        "session_storage": ss,
        "storage_keys": {k: sorted(v.keys()) for k, v in ls.items() if isinstance(v, dict)},
        "login": {
            "compass": compass_ok,
            "qianchuan": qc_ok,
            "logged_in": bool(compass_ok and qc_ok),
            "user": qc_user,
            "shop": shop,
            "probe": {k: probe.get(k) for k in ("compass", "qianchuan", "error", "detail")},
        },
    }
    f = session_file(name)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(f)

    summ = session_summary(name) or {}
    _STATE.setdefault(name, {}).update({
        "compass": compass_ok, "qianchuan": qc_ok,
        "logged_in": bool(compass_ok and qc_ok),
        "user": qc_user, "shop": shop,
        "cookie_count": len(cookie_rows), "captured_at": now,
        "error": "", "phase": "captured",
    })
    return summ


# ---------------------------------------------------------------------------
# 等待登录（后台线程）
# ---------------------------------------------------------------------------

def _monitor(name: str, timeout: int, interval: int) -> None:
    st = _STATE.setdefault(name, {})
    st.update({"running": True, "logged_in": False, "error": "",
               "started_at": time.time(), "phase": "waiting_login",
               "stop_requested": False})
    try:
        row = _row(name)
        port = int(row.get("port") or 0)
        if not cdp.port_reachable(port):
            from app.instances import launch_instance
            st["phase"] = "launching"
            launch_instance(name)
            for _ in range(60):
                if cdp.port_reachable(port):
                    break
                time.sleep(0.4)
        if not cdp.port_reachable(port):
            st.update({"running": False, "error": f"Chrome 未启动（端口 {port}）",
                       "phase": "failed"})
            return

        sess = BrowserSession(attach=True, port=port,
                              profile_dir=str(row.get("user_data_dir") or ""))
        sess.start()
        deadline = time.time() + max(30, int(timeout))
        try:
            while time.time() < deadline:
                if st.get("stop_requested"):
                    st.update({"running": False, "phase": "stopped"})
                    return
                probe = probe_login(sess)
                st.update({
                    "compass": bool(probe.get("compass")),
                    "qianchuan": bool(probe.get("qianchuan")),
                    "user": st.get("user") or "",
                    "error": probe.get("error") or "",
                    "checked_at": time.time(),
                })
                if probe.get("compass") and probe.get("qianchuan"):
                    # 避免和主 9223 上的后台任务抢标签页
                    if _is_main_port(port) and _main_browser_busy():
                        st["phase"] = "login_ok_wait_browser"
                        time.sleep(interval)
                        continue
                    st["phase"] = "capturing"
                    summ = capture_instance(name, session=sess, navigate=True)
                    st.update({
                        "running": False, "logged_in": True, "phase": "captured",
                        "user": summ.get("user", ""), "shop": summ.get("shop"),
                        "cookie_count": summ.get("cookie_count", 0),
                        "captured_at": summ.get("captured_at"), "error": "",
                    })
                    return
                time.sleep(max(2, int(interval)))
            st.update({"running": False, "phase": "timeout",
                       "error": f"等待登录超时（{timeout}s）"})
        finally:
            try:
                sess.quit()
            except Exception:
                pass
    except Exception as e:  # noqa: BLE001
        st.update({"running": False, "phase": "failed", "error": str(e)[:200]})


def start_wait_login(name: str, timeout: int = 600, interval: int = 4) -> dict:
    """启动（或复用）等待登录线程；立即返回状态。登录成功后自动抓取并落盘。"""
    _row(name)  # 校验存在
    with _LOCK:
        t = _THREADS.get(name)
        if t is not None and t.is_alive():
            return {"ok": True, "reused": True, **get_state(name)}
        st = _STATE.setdefault(name, {})
        st.update({"running": True, "logged_in": False, "error": "",
                   "phase": "launching", "started_at": time.time(),
                   "stop_requested": False})
        t = threading.Thread(target=_monitor, args=(name, int(timeout), int(interval)),
                             daemon=True, name=f"wait-login-{name}")
        _THREADS[name] = t
        t.start()
    return {"ok": True, "reused": False, **get_state(name)}


def stop_wait_login(name: str) -> dict:
    st = _STATE.setdefault(name, {})
    st.update({"running": False, "phase": "stopped", "stop_requested": True})
    return {"ok": True, **st}
