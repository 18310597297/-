"""9223 浏览器登录态「自动识别」编排层（只读）。

职责（不做任何扫描细节，扫描全部复用 app/profile_scan.py）：
  1) 仅在显式开启（JULIANG_AUTO_LOGIN_DETECT=1）时，服务启动后延迟一小段时间自动发起一次全量登录态识别；默认关闭；
  2) 识别前做前置检查（端口存活 / 忙锁 / 近期人工操作），不满足则**推迟**并退避重试；
  3) 暴露状态机（disabled/waiting/delayed/running/done/exhausted），供前端轮询展示「为什么还没识别」。

安全约束：
  - 全程只读：不扣减视频地址额度、不写任何店铺数据（额度读取只解析页面文案）；
  - 同一时刻只跑一个识别（自动/手动共享 app/profile_scan 的运行状态与 app.main._BROWSER_BUSY 锁）；
  - 本模块在 import 时不启动任何后台线程，只由 app.main 的 startup 显式调用 start_auto()。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

from app import config

# 状态机取值
STATE_DISABLED = "disabled"
STATE_WAITING = "waiting"
STATE_DELAYED = "delayed"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_EXHAUSTED = "exhausted"
STATES = (
    STATE_DISABLED,
    STATE_WAITING,
    STATE_DELAYED,
    STATE_RUNNING,
    STATE_DONE,
    STATE_EXHAUSTED,
)

# 推迟原因码（前端映射为中文）
REASON_BROWSER_NOT_RUNNING = "browser_not_running"
REASON_TASK_BUSY = "task_busy"
REASON_RECENT_ACTIVITY = "recent_activity"

# 判定「近期人工操作」时检查的 profile 关键文件（相对 profile 目录）
_PROFILE_FILES = (
    "Cookies",
    "Network/Cookies",
    "Preferences",
    "Current Tabs",
    "Current Session",
)

_LOCK = threading.Lock()

# 进程内状态（后端重启后归零，但识别结果本身由 data/profile_scan.json 持久化）
_STATE: dict = {
    "enabled": bool(getattr(config, "AUTO_LOGIN_DETECT", False)),
    "state": STATE_DISABLED,
    "reason": "",
    "attempts": 0,
    "next_at": None,
    "last_run_at": None,
    "last_result_at": None,
    # 识别进度（供前端在自动识别期间显示「当前 profile / 完成数」）
    "total": 0,
    "done": 0,
    "current": "",
}

_THREAD: Optional[threading.Thread] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def status() -> dict:
    """返回自动识别状态快照（只读；不会触发扫描）。"""
    with _LOCK:
        snap = dict(_STATE)
    # enabled 以当前配置为准（配置可在运行期间被环境变量调整后重启生效）
    snap["enabled"] = bool(getattr(config, "AUTO_LOGIN_DETECT", False))
    return snap


def is_running() -> bool:
    """自动识别当前是否处于 running（供手动扫描接口做互斥判断）。"""
    with _LOCK:
        return _STATE.get("state") == STATE_RUNNING


def set_progress(total: int = 0, done: int = 0, current: str = "") -> None:
    """由扫描进度回调更新自动识别进度（仅 running 时生效）。"""
    with _LOCK:
        if _STATE.get("state") != STATE_RUNNING:
            return
        _STATE.update(total=int(total or 0), done=int(done or 0), current=str(current or ""))


def reset() -> None:
    """重置状态（测试/排障用；不影响正在运行的扫描线程）。"""
    global _THREAD
    with _LOCK:
        _THREAD = None
        _STATE.update(enabled=bool(getattr(config, "AUTO_LOGIN_DETECT", False)),
                      state=STATE_DISABLED, reason="", attempts=0, next_at=None,
                      last_run_at=None, last_result_at=None,
                      total=0, done=0, current="")


# ---------------------------------------------------------------------------
# 前置检查（避让）：端口存活 → 忙锁 → 近期人工操作
# ---------------------------------------------------------------------------
def _profile_base_dir(base_dir=None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    try:
        from app import chrome_profiles
        return chrome_profiles.user_data_dir()
    except Exception:
        try:
            return Path(config.CHROME_USER_DATA)
        except Exception:
            return Path(".")


def recent_activity_seconds(profile_names: Iterable[str],
                            base_dir=None) -> Optional[float]:
    """各 profile 关键文件（Cookies/Preferences/Current Tabs…）最新修改距今秒数。

    - 无任何关键文件 → 返回 None（视为无活动，不推迟）；
    - 用于启发式判断「用户是否刚在浏览器里操作（疑似正在登录）」。
    """
    base = _profile_base_dir(base_dir)
    newest: Optional[float] = None
    for name in profile_names or []:
        pdir = base / str(name)
        for rel in _PROFILE_FILES:
            fp = pdir / rel
            try:
                mtime = fp.stat().st_mtime
            except Exception:
                continue
            if newest is None or mtime > newest:
                newest = mtime
    if newest is None:
        return None
    return max(0.0, time.time() - newest)


def resolve_defer_reason(port_ok: bool, busy: bool,
                         recent_seconds: Optional[float],
                         idle_seconds: Optional[float]) -> str:
    """按固定优先级推导推迟原因：浏览器未启动 → 任务占用 → 近期人工操作。

    返回空串表示可以开始识别。
    """
    if not port_ok:
        return REASON_BROWSER_NOT_RUNNING
    if busy:
        return REASON_TASK_BUSY
    if (recent_seconds is not None and idle_seconds is not None
            and recent_seconds < idle_seconds):
        return REASON_RECENT_ACTIVITY
    return ""


def retry_plan(attempts: int, reason: str, now: int,
               interval: int, max_attempts: int) -> dict:
    """一次「推迟」后的状态计划（纯函数，便于测试）。

    返回 {exhausted, state, reason, attempts, next_at}：
    - 尝试次数超过上限 → exhausted（不再自动重试）；
    - 否则 → delayed + 下次重试时间 now + interval。
    """
    new_attempts = int(attempts or 0) + 1
    if new_attempts > int(max_attempts or 0):
        return {"exhausted": True, "state": STATE_EXHAUSTED, "reason": reason,
                "attempts": new_attempts, "next_at": None}
    return {"exhausted": False, "state": STATE_DELAYED, "reason": reason,
            "attempts": new_attempts, "next_at": int(now) + int(interval)}


def _busy_lock():
    """惰性取 app.main._BROWSER_BUSY（避免循环导入）。"""
    try:
        from app import main as _main
        return getattr(_main, "_BROWSER_BUSY", None)
    except Exception:
        return None


def _profile_names() -> List[str]:
    try:
        from app import chrome_profiles as profiles
        return [str(p.get("name")) for p in profiles.list_profiles() if p.get("name")]
    except Exception:
        return []


def _probe_busy() -> bool:
    """非阻塞探测忙锁：能拿到说明空闲（立刻释放）；拿不到说明有任务占用。"""
    lock = _busy_lock()
    if lock is None:
        return False
    try:
        if lock.acquire(blocking=False):
            try:
                lock.release()
            except Exception:
                pass
            return False
        return True
    except Exception:
        return False


def should_defer(profile_names: Optional[Iterable[str]] = None,
                 base_dir=None) -> tuple:
    """识别前的前置检查。返回 (defer, reason)。

    reason ∈ browser_not_running / task_busy / recent_activity / ""。
    忙锁在此仅**探测**（拿到立即释放），真正持锁由启动扫描的调用方完成。
    """
    names = list(profile_names) if profile_names is not None else _profile_names()
    try:
        from app.browser.session_factory import port_alive
        port_ok = bool(port_alive())
    except Exception:
        port_ok = False
    if not port_ok:
        return True, REASON_BROWSER_NOT_RUNNING
    busy = _probe_busy()
    if not busy:
        # 上传等任务有意不持 _BROWSER_BUSY（按标签并发），需额外检查是否仍有后台任务在跑
        try:
            from app import main as _main
            fn = getattr(_main, "has_running_job", None)
            if fn is not None and fn():
                busy = True
        except Exception:  # noqa: BLE001
            pass
    recent = recent_activity_seconds(names, base_dir=base_dir)
    reason = resolve_defer_reason(
        True, busy, recent,
        getattr(config, "LOGIN_DETECT_HUMAN_IDLE_SECONDS", 60),
    )
    return bool(reason), reason


# ---------------------------------------------------------------------------
# 自动触发：延迟 → 前置检查 → 持锁启动扫描；未通过则退避重试
# ---------------------------------------------------------------------------
def _acquire_busy() -> bool:
    """非阻塞获取忙锁（真正持锁，扫描结束后由 on_done 释放）。"""
    lock = _busy_lock()
    if lock is None:
        return True  # 无锁环境（极端情况）直接放行
    try:
        return bool(lock.acquire(blocking=False))
    except Exception:
        return False


def _release_busy() -> None:
    lock = _busy_lock()
    if lock is None:
        return
    try:
        lock.release()
    except Exception:
        pass


def _defer(reason: str) -> bool:
    """登记一次推迟；返回 True 表示已 exhausted（应停止自动重试）。"""
    interval = int(getattr(config, "AUTO_LOGIN_DETECT_RETRY_INTERVAL", 120))
    max_attempts = int(getattr(config, "AUTO_LOGIN_DETECT_RETRY_MAX", 5))
    with _LOCK:
        attempts = int(_STATE.get("attempts") or 0)
        plan = retry_plan(attempts, reason, int(time.time()), interval, max_attempts)
        _STATE.update(state=plan["state"], reason=plan["reason"],
                      attempts=plan["attempts"], next_at=plan["next_at"])
        return bool(plan["exhausted"])


def _auto_loop() -> None:
    """自动识别主循环（daemon 线程）：延迟后尝试，未通过则按间隔重试。"""
    delay = int(getattr(config, "AUTO_LOGIN_DETECT_DELAY", 30))
    interval = int(getattr(config, "AUTO_LOGIN_DETECT_RETRY_INTERVAL", 120))
    if delay > 0:
        time.sleep(delay)
    while True:
        with _LOCK:
            if not _STATE.get("enabled"):
                _STATE.update(state=STATE_DISABLED, reason="", next_at=None)
                return
            _STATE.update(state=STATE_WAITING, reason="", next_at=None)
        defer, reason = should_defer(_profile_names())
        if defer:
            if _defer(reason):
                return  # exhausted：不再自动重试（手动入口仍可用）
            time.sleep(interval)
            continue
        # 前置检查通过：真正持锁，再启动扫描（扫描线程结束后由 on_done 释放）
        if not _acquire_busy():
            if _defer(REASON_TASK_BUSY):
                return
            time.sleep(interval)
            continue

        def _on_done() -> None:
            _release_busy()
            with _LOCK:
                _STATE.update(state=STATE_DONE, reason="", next_at=None,
                              last_result_at=_now_iso(), current="")

        from app import profile_scan
        try:
            r = profile_scan.start_scan(trigger="auto", on_done=_on_done)
        except Exception:  # noqa: BLE001
            _release_busy()
            with _LOCK:
                _STATE.update(state=STATE_DONE, reason="", last_result_at=_now_iso())
            return
        if not r.get("ok"):
            # 启动失败（多为手动扫描已在进行）：释放锁并按任务占用重试
            _release_busy()
            if _defer(REASON_TASK_BUSY):
                return
            time.sleep(interval)
            continue
        with _LOCK:
            _STATE.update(state=STATE_RUNNING, reason="", next_at=None,
                          last_run_at=_now_iso(), attempts=0,
                          total=int(r.get("profiles") and len(r.get("profiles")) or 0),
                          done=0, current="")
        return  # 扫描在线程中继续；完成后 on_done 置 done


def start_auto() -> dict:
    """按配置登记「启动自动识别」。重复调用幂等。

    返回 {ok, scheduled, reason}：
      - scheduled=True  本次新登记了后台线程；
      - scheduled=False 已有线程在跑（reason=already）或功能已关闭（reason=disabled）。
    """
    global _THREAD
    enabled = bool(getattr(config, "AUTO_LOGIN_DETECT", False))
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return {"ok": True, "scheduled": False, "reason": "already"}
        if not enabled:
            _STATE.update(enabled=False, state=STATE_DISABLED, reason="", next_at=None)
            return {"ok": True, "scheduled": False, "reason": "disabled"}
        _STATE.update(enabled=True, state=STATE_WAITING, reason="", attempts=0,
                      next_at=None, total=0, done=0, current="")
        _THREAD = threading.Thread(target=_auto_loop, daemon=True, name="login-detect-auto")
        _THREAD.start()
    return {"ok": True, "scheduled": True, "reason": ""}
