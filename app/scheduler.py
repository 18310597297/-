"""每日定时取数 + 下载的后台调度器。

只用标准库实现：单个 daemon 线程按时唤醒，通过本机 HTTP API（127.0.0.1:8765）
驱动「创建/复用任务 → 千川取数 → 罗盘下载」全流程，失败按指数退避重试。

对外接口：
    start_scheduler()  启动（幂等，重复调用不叠加线程）
    stop_scheduler()   停止（通过 threading.Event 通知线程退出）
    run_daily_once()   立即执行一次“昨天”的取数+下载（可单独调用/测试）

配置（用 getattr 读取，缺失时用默认值）：
    config.DAILY_AUTO     = False      是否启用每日自动执行
    config.DAILY_RUN_AT   = "09:00"    每天触发时刻（东八区，"HH:MM"）
    config.DAILY_ACCOUNT  = None       用哪个账号(profile)的登录态
    config.DAILY_RETRIES  = 2          失败重试次数（不含首次尝试）

时区固定为东八区（UTC+8，中国无夏令时）。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

try:  # 正常以包内模块导入
    from . import config
except ImportError:  # 兼容被当作顶层模块导入的场景
    import config  # type: ignore


# 固定东八区（中国无夏令时，直接用固定偏移即可）
TZ = timezone(timedelta(hours=8))

BASE_URL = getattr(config, "BASE_URL", "http://127.0.0.1:8765").rstrip("/")

# 绕过系统代理（与下载 worker 一致），直连本机 FastAPI
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 后台线程与停止信号（模块级，供 start/stop 幂等管理）
_thread = None
_stop = threading.Event()
_start_lock = threading.Lock()

__all__ = ["start_scheduler", "stop_scheduler", "run_daily_once"]


# ---------------- 日志 ----------------
def _log(msg: str) -> None:
    print(f"[scheduler {datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ---------------- HTTP 小工具 ----------------
def _http_json(method: str, path: str, payload=None, timeout: float = 30.0):
    """请求本机 API 并解析 JSON。异常向上抛出，由调用方捕获记录。"""
    url = BASE_URL + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw else None


def _get_task_snapshot(task_id: str) -> dict:
    """GET /api/tasks/{id}，返回 {"task": {...}, "job": {...}}（字段可能为空）。"""
    data = _http_json("GET", f"/api/tasks/{task_id}")
    return data if isinstance(data, dict) else {}


def _ensure_task(biz_date: str, account) -> str:
    """简单去重：同 date 且 status != failed 的任务直接复用，否则新建。"""
    listing = _http_json("GET", "/api/tasks")
    if isinstance(listing, list):
        tasks = listing
    elif isinstance(listing, dict):
        tasks = listing.get("tasks") or []
    else:
        tasks = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if t.get("date") == biz_date and t.get("status") != "failed" and t.get("id"):
            _log(f"复用已有任务 {t['id']}（date={biz_date}, status={t.get('status')}）")
            return str(t["id"])

    resp = _http_json("POST", "/api/tasks", {"date": biz_date, "account": account}, timeout=60)
    task_id = resp.get("task_id") if isinstance(resp, dict) else None
    if not task_id:
        raise RuntimeError(f"创建任务失败，响应异常：{resp!r}")
    _log(f"已创建任务 {task_id}（date={biz_date}, account={account}）")
    return str(task_id)


def _wait_stage(task_id: str, ok_stages, timeout: float, interval: float,
                label: str, done_when_status_done: bool = False):
    """轮询任务直到满足条件。

    - task.status == "failed" 视为失败；
    - job.stage / task.stage 含任一 ok_stages 子串视为成功；
    - done_when_status_done=True 时，task.status == "done" 也算成功（用于取数阶段）。

    返回 (ok: bool, info: str)。
    """
    deadline = time.time() + timeout
    last_stage = None
    while time.time() < deadline:
        if _stop.is_set():
            return False, "stopped"
        try:
            snap = _get_task_snapshot(task_id)
        except Exception as e:  # 网络抖动：记录后继续等
            _log(f"[{label}] 查询任务状态失败（继续轮询）：{e}")
            snap = {}

        task = snap.get("task") or {}
        job = snap.get("job") or {}
        status = task.get("status")
        stage = str(job.get("stage") or task.get("stage") or "")

        if status == "failed":
            reason = task.get("message") or job.get("error") or "任务失败"
            _log(f"[{label}] 任务失败：{reason}")
            return False, f"failed: {reason}"
        for s in ok_stages:
            if s in stage:
                return True, stage
        if done_when_status_done and status == "done":
            return True, stage

        if stage != last_stage:
            _log(f"[{label}] 当前阶段：{stage or '(未知)'}（status={status}）")
            last_stage = stage

        if _stop.wait(interval):
            return False, "stopped"

    _log(f"[{label}] 轮询超时（{timeout:.0f}s）")
    return False, "timeout"


# ---------------- 单次执行 ----------------
def _attempt_once(biz_date: str, account) -> bool:
    """执行一轮完整流程（不含重试）。成功返回 True。"""
    task_id = _ensure_task(biz_date, account)

    # 取数阶段：最多等 180s，每 3s 查一次；已完成过的任务（download_done）直接跳过
    ok, info = _wait_stage(task_id, ("fetch_done",), 180, 3, "fetch",
                           done_when_status_done=True)
    if not ok:
        return False
    if "download_done" in (info or ""):
        _log(f"任务 {task_id} 取数与下载均已完成，跳过重复下载")
        return True

    # 下载阶段：POST 触发后最多等 1800s，每 5s 查一次
    resp = _http_json("POST", f"/api/tasks/{task_id}/download", {"account": account}, timeout=60)
    _log(f"已触发下载：{resp!r}")
    ok, info = _wait_stage(task_id, ("download_done",), 1800, 5, "download")
    if ok:
        _log(f"任务 {task_id} 下载完成（stage={info}）")
    return ok


def run_daily_once() -> bool:
    """对东八区“昨天”执行一次取数 + 下载，失败按 DAILY_RETRIES 指数退避重试。

    - 去重：同 date 且非 failed 的任务复用其 id，否则新建；
    - 先轮询取数阶段，成功后再触发下载并轮询下载阶段；
    - 失败/超时按 30s × 次数 退避，每次重试重新走完整流程；
    - 所有网络异常都捕获并打印，绝不让调度线程崩溃。
    返回 True 表示最终成功。
    """
    biz_date = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
    account = getattr(config, "DAILY_ACCOUNT", None)
    try:
        retries = int(getattr(config, "DAILY_RETRIES", 2))
    except (TypeError, ValueError):
        retries = 2
    if retries < 0:
        retries = 0

    _log(f"开始每日任务：date={biz_date}, account={account}, retries={retries}")
    attempt = 0
    while True:
        if _stop.is_set():
            _log("收到停止信号，终止本次每日任务")
            return False
        try:
            if _attempt_once(biz_date, account):
                _log(f"每日任务成功：date={biz_date}")
                return True
        except Exception as e:  # 网络/HTTP/解析异常一律不冒泡
            _log(f"第 {attempt + 1} 次尝试异常：{e}")

        if attempt >= retries:
            _log(f"每日任务失败且已用尽重试（{retries} 次）：date={biz_date}")
            return False

        attempt += 1
        delay = 30 * attempt  # 指数退避：30s、60s、90s ...
        _log(f"第 {attempt} 次重试将在 {delay}s 后进行")
        if _stop.wait(delay):
            _log("等待重试期间收到停止信号，终止")
            return False


# ---------------- 定时循环 ----------------
def _parse_run_at(value) -> tuple[int, int]:
    """解析 "HH:MM"，非法时回退 09:00。"""
    try:
        hh_str, mm_str = str(value).strip().split(":", 1)
        hh, mm = int(hh_str), int(mm_str)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except (ValueError, AttributeError):
        pass
    _log(f"DAILY_RUN_AT={value!r} 非法，回退 09:00")
    return 9, 0


def _next_run_time(hh: int, mm: int) -> datetime:
    """返回下一个东八区 HH:MM（今天已过则顺延到明天）。"""
    now = datetime.now(TZ)
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _sleep_until(target: datetime) -> bool:
    """睡到目标时刻；分片等待以便及时响应停止信号。返回 True 表示被停止。"""
    while not _stop.is_set():
        remaining = (target - datetime.now(TZ)).total_seconds()
        if remaining <= 0:
            return False
        if _stop.wait(min(remaining, 60.0)):
            return True
    return True


def _loop() -> None:
    _log("调度线程已启动")
    while not _stop.is_set():
        enabled = bool(getattr(config, "DAILY_AUTO", False))
        run_at = getattr(config, "DAILY_RUN_AT", "09:00")
        hh, mm = _parse_run_at(run_at)

        target = _next_run_time(hh, mm)
        _log(f"下次触发：{target.isoformat()}（enabled={enabled}, run_at={run_at}）")
        if _sleep_until(target):
            break
        if _stop.is_set():
            break

        if not bool(getattr(config, "DAILY_AUTO", False)):
            _log("DAILY_AUTO 未启用，跳过本次")
            continue

        try:
            run_daily_once()
        except Exception as e:  # 兜底：任何意外都不让线程退出
            _log(f"每日任务未捕获异常：{e}")

        # 防止同一时刻重复触发：下一轮会计算到明天同一时刻
    _log("调度线程已退出")


# ---------------- 对外接口 ----------------
def start_scheduler():
    """启动后台调度线程（幂等）。返回线程对象。"""
    global _thread
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            _log("调度线程已在运行，忽略重复启动")
            return _thread
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="juliang-daily-scheduler", daemon=True)
        _thread.start()
        return _thread


def stop_scheduler() -> None:
    """通知调度线程停止并短暂等待其退出（可安全重复调用）。"""
    global _thread
    with _start_lock:
        _stop.set()
        t = _thread
    if t is not None and t.is_alive():
        t.join(timeout=10)
        if t.is_alive():
            _log("调度线程未在 10s 内退出（可能正卡在 HTTP 调用），已发出停止信号")
        else:
            _log("调度线程已停止")
