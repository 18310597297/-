"""会话工厂（单 Chrome · 多 profile · 串行）。

模型（简单版）：
- 一个固定 user-data-dir + 一个固定端口(9223)。
- 一个「账号」= 一个 Chrome profile（--profile-directory）。登录态按 profile 存在磁盘上，天然隔离。
- **切换账号 = 用该 profile 打开 9223 的 Chrome**（同一时刻只有一个 profile 在前台，串行）。
  于是 page.cookies() 读到的就是当前账户的登录态，无需任何 contextId 技巧。
- 若 9223 已有用户在用的 Chrome，直接连它（attach），用其当前前台账户；不重开、不打断。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from .driver import BrowserSession, BrowserUnavailable
from app import config, chrome_profiles as profiles

_lock = threading.Lock()
_current: BrowserSession | None = None
_current_key: str | None = None  # f"{profile}::{headless}" 或 ATTACH@port
_current_profile: str | None = None  # 我们启动时用的账户(profile)；attach 未知时为 None

# 每个 profile 的登录监控状态：{profile: {"running":bool, "logged_in":bool, "checkedAt":ts, "user":str, "compass":bool, "qianchuan":bool, "error":str}}
# ---- profile ↔ browserContextId 映射 ----
# 多 profile 窗口并存时，browser-level new_tab 会落在"最后活动"的窗口，可能不是目标 profile。
# 通过 CDP Target.getTargets 拿到各窗口的 browserContextId，再在目标 context 里建工作标签。
_ctx_cache: dict[tuple[int, str], str] = {}
_aux_page = None
_aux_lock = threading.Lock()

# 当前 9223 Chrome 是否由本程序启动：
# - True：程序启动的 Chrome（没有用户原有窗口），探测/任务结束后可安全关闭；
# - False：用户原本就在运行的 Chrome（可能开着其它罗盘窗口），任何收尾都不得自动关闭。
# _owned_pid 记录程序启动的 Chrome 主进程 PID，用于识别“程序 Chrome 被手动关闭后用户又重开了新 Chrome”。
_program_owned = False
_owned_pid: int | None = None


def _get_aux_page():
    """浏览器级辅助连接（attach 一次，复用；绝不 quit 用户浏览器）。"""
    global _aux_page
    from . import cdp
    from DrissionPage import ChromiumPage, ChromiumOptions
    with _aux_lock:
        if _aux_page is not None:
            try:
                _ = _aux_page.tab_id
                return _aux_page
            except Exception:
                _aux_page = None
        ws = cdp.debug_ws_url(config.CHROME_PORT)
        if not ws:
            return None
        _aux_page = ChromiumPage(ChromiumOptions().set_address(ws))
        return _aux_page


def _target_infos(page) -> list:
    try:
        r = page.run_cdp("Target.getTargets") or {}
        return r.get("targetInfos") or []
    except Exception:
        return []


def _probe_context_profile(page, ctx: str) -> str | None:
    """在指定 browserContext 里开 chrome://version，读「个人资料路径」的目录名。"""
    try:
        r = page.run_cdp("Target.createTarget", url="chrome://version",
                         browserContextId=ctx) or {}
        tid = r.get("targetId")
        if not tid:
            return None
        tab = page.get_tab(tid)
        time.sleep(0.6)
        txt = tab.run_js("return document.body.innerText") or ""
        prof = None
        for line in txt.splitlines():
            if "个人资料路径" in line or "Profile Path" in line:
                path = line.split("\t")[-1].strip()
                prof = Path(path).name
                break
        try:
            tab.close()
        except Exception:
            pass
        return prof
    except Exception:
        return None



def _tab_profile(tab, settle: float = 0.6) -> str | None:
    """读取某个标签页所在窗口的 profile 名（打开 chrome://version 看「个人资料路径」）。"""
    try:
        tab.get("chrome://version", timeout=15)
        time.sleep(settle)
        txt = tab.run_js("return document.body.innerText") or ""
        for line in txt.splitlines():
            if "个人资料路径" in line or "Profile Path" in line:
                path = line.split("\t")[-1].strip()
                return Path(path).name
    except Exception:
        return None
    return None


def _map_contexts(page) -> dict:
    """返回 {browserContextId: profile名}（未知的现场探测并缓存）。"""
    out: dict[str, str] = {}
    for t in _target_infos(page):
        ctx = t.get("browserContextId")
        if not ctx:
            continue
        key = (int(config.CHROME_PORT), str(ctx))
        if key in _ctx_cache:
            out[str(ctx)] = _ctx_cache[key]
        else:
            prof = _probe_context_profile(page, str(ctx))
            if prof:
                _ctx_cache[key] = prof
                out[str(ctx)] = prof
    return out


def context_for_profile(name: str) -> str | None:
    """找目标 profile 所在窗口的 browserContextId；找不到时先打开该 profile 窗口再重试。"""
    page = _get_aux_page()
    if page is None:
        return None
    m = _map_contexts(page)
    inv = {v: k for k, v in m.items()}
    if name in inv:
        return inv[name]
    if not profiles.profile_exists(name):
        return None
    if _open_profile_window(name):
        for delay in (1.5, 2.0, 3.0, 4.0):
            time.sleep(delay)
            m = _map_contexts(page)
            inv = {v: k for k, v in m.items()}
            if name in inv:
                return inv[name]
    return None


_login_state: dict[str, dict] = {}
_login_threads: dict[str, threading.Thread] = {}
_login_lock = threading.Lock()


def _running_profile() -> str | None:
    """探测 9223 Chrome 当前实际运行的 profile（从命令行 --profile-directory= 取）。

    读不到（无该参数或无进程）返回 None。注意：无 --profile-directory 时
    Chrome 实际用的是 Default，但本函数严格只返回显式值；如需「实际在用」请用
    `_live_profile_name()`。
    """
    import re
    m = re.search(r"--profile-directory=([^\s\"]+)", _chrome_cmdline_9223())
    return m.group(1) if m else None


def _first_profile() -> str:
    ps = profiles.list_profiles()
    if ps:
        return ps[0]["name"]
    return "Default"


def _owned_marker_path():
    return Path(config.DATA_DIR) / "chrome_owned.pid"


def _read_owned_marker() -> int | None:
    try:
        p = _owned_marker_path()
        if not p.exists():
            return None
        txt = p.read_text(encoding="utf-8").strip()
        return int(txt) if txt.isdigit() else None
    except Exception:  # noqa: BLE001
        return None


def _write_owned_marker(pid: int) -> None:
    try:
        _owned_marker_path().write_text(str(int(pid)), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _clear_owned_marker() -> None:
    try:
        p = _owned_marker_path()
        if p.exists():
            p.unlink()
    except Exception:  # noqa: BLE001
        pass


def set_program_owned(owned: bool) -> None:
    """记录当前 9223 Chrome 是否由本程序启动（供任务/探测收尾判断能否自动关闭）。"""
    global _program_owned, _owned_pid
    _program_owned = bool(owned)
    _owned_pid = None
    if not _program_owned:
        _clear_owned_marker()


def _chrome_pid_9223() -> int | None:
    """读取 9223 调试端口 Chrome 主进程 PID（读不到返回 None）。"""
    try:
        import subprocess
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"name='chrome.exe' OR name='msedge.exe'\" | "
             f"Where-Object {{ $_.CommandLine -match 'remote-debugging-port={config.CHROME_PORT}' "
             "-and $_.CommandLine -notmatch '--type=' } | "
             "Select-Object -ExpandProperty ProcessId -First 1"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=8,
        )
        lines = [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]
        return int(lines[0]) if lines and lines[0].isdigit() else None
    except Exception:
        return None


def is_program_owned() -> bool:
    """当前 9223 Chrome 是否由本程序启动且仍在运行。

    用户原本就开着的 Chrome 返回 False（收尾禁止自动关闭，避免误关其它罗盘窗口）；
    端口已无 Chrome、或端口上的 Chrome 已换成用户重新打开的进程（PID 变化）时复位为 False。
    程序启动 Chrome 后会把主进程 PID 落盘，后端重启后仍能识别并关闭遗留的程序 Chrome，
    避免罗盘使用结束后浏览器窗口残留。
    """
    global _program_owned, _owned_pid
    if not port_alive(config.CHROME_PORT):
        _program_owned = False
        _owned_pid = None
        _clear_owned_marker()
        return False
    if not _program_owned:
        saved = _read_owned_marker()
        if saved:
            cur = _chrome_pid_9223()
            if cur is not None and int(cur) == int(saved):
                _program_owned = True
                _owned_pid = int(cur)
                return True
            _clear_owned_marker()
        return False
    if _owned_pid is None:
        pid = None
        try:
            cur = _current
            pg = getattr(cur, "_page", None) if cur is not None else None
            pid = int(getattr(pg, "process_id", 0) or 0) or None
        except Exception:
            pid = None
        if pid is None:
            pid = _chrome_pid_9223()
        if pid:
            _owned_pid = int(pid)
            _write_owned_marker(_owned_pid)
        return True
    cur_pid = _chrome_pid_9223()
    if cur_pid is not None and cur_pid != _owned_pid:
        # 原程序启动的 Chrome 已退出，当前端口上是用户重新打开的 Chrome：不再是本次拥有
        _program_owned = False
        _owned_pid = None
        _clear_owned_marker()
        return False
    return True


def port_alive(port: int | None = None, host: str | None = None) -> bool:
    """探测某端口是否有 Chrome 调试服务在跑（能连上即视为已运行）。

    IPv4/IPv6 回环都探测：真实 Chrome 在 Windows 上常只监听 [::1]:9223。
    """
    from . import cdp as _cdp

    port = int(port or config.CHROME_PORT)
    return _cdp.port_reachable(port)


def _graceful_close_running(port: int) -> bool:
    """优雅关闭运行在 port 上的 Chrome（CDP Browser.close），触发 cookie 落盘。

    实测：优雅关闭后登录 cookie 会保留，重开同一 profile 自动带回；硬杀则会丢失。
    返回是否已关闭（端口已释放）。
    """
    try:
        from .driver import ChromiumPage, ChromiumOptions  # 复用其导入
        from . import cdp as _cdp

        opts = _cdp.attach_options(port) or ChromiumOptions().set_address(
            f"127.0.0.1:{port}"
        )
        page = ChromiumPage(opts)
        try:
            page.run_cdp("Browser.close")
        except Exception:
            try:
                page.quit()
            except Exception:
                pass
    except Exception:
        pass
    # 等端口释放（最多 ~6s）
    for _ in range(20):
        if not port_alive(port):
            return True
        time.sleep(0.3)
    return not port_alive(port)


def _chrome_cmdline_9223() -> str:
    """读取 9223 调试端口主进程的 Chrome 命令行（空串表示读不到）。

    用进程名 + 端口号匹配，不依赖命令行里的中文路径（Windows 下 PowerShell
    通过管道回传中文可能被破坏，故 `--user-data-dir` 路径不可靠）。
    """
    try:
        import subprocess
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"name='chrome.exe' OR name='msedge.exe'\" | "
             f"Where-Object {{ $_.CommandLine -match 'remote-debugging-port={config.CHROME_PORT}' "
             "-and $_.CommandLine -notmatch '--type=' } | "
             "Select-Object -ExpandProperty CommandLine -First 1"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=8,
        )
        return (r.stdout or "").strip()
    except Exception:
        return ""


def _running_headless_9223() -> bool:
    """9223 当前 Chrome 是否为无头模式（命令行含 --headless）。"""
    try:
        return "--headless" in _chrome_cmdline_9223().lower()
    except Exception:
        return False


def _live_profile_name() -> str | None:
    """推断 9223 Chrome 当前实际在用的 profile 名。

    - 命令行带 --profile-directory=<x> → 返回 x；
    - 否则通过 CDP 打开一个临时 chrome://version 标签，读取「个人资料路径」的最后一段
      （Chrome 支持同一进程内多个 profile 窗口，命令行不会随窗口切换变化）；
    - 端口没开或读不到 → None。
    """
    cl = _chrome_cmdline_9223()
    if not cl:
        return None
    import re
    # 同一 Chrome 进程可打开多个 profile 窗口；命令行里的 --profile-directory 只反映
    # 首次启动的那个 profile，不能代表当前活动窗口。优先用 CDP 读取当前活动窗口。
    if "remote-debugging-port" in cl:
        try:
            name = _active_profile_via_cdp(force=True)
        except Exception:
            name = None
        if name:
            return name
    m = re.search(r"--profile-directory=([^\s\"]+)", cl)
    if m:
        return m.group(1)
    return "Default" if "remote-debugging-port" in cl else None


# 缓存「当前活动 profile」，避免每次判断都开临时标签
_live_cache: dict = {"ts": 0.0, "name": None}


def _active_profile_via_cdp(port: int | None = None, force: bool = False) -> str | None:
    """用 CDP 临时开一个 chrome://version 标签，读取活动窗口的 profile 名。"""
    now = time.time()
    if (not force and _live_cache["name"]
            and now - _live_cache["ts"] < 3.0):
        return _live_cache["name"]
    try:
        from DrissionPage import ChromiumPage
        from . import cdp as _cdp
        opts = _cdp.attach_options(int(port or config.CHROME_PORT))
        if opts is None:
            return None
        page = ChromiumPage(opts)
        tab = page.new_tab()
        try:
            tab.get("chrome://version", timeout=5)
            time.sleep(0.5)
            txt = tab.run_js(
                "return document.body?document.body.innerText:''", timeout=8
            ) or ""
            for line in str(txt).splitlines():
                if "个人资料路径" in line or "Profile Path" in line:
                    path = line.split("\t")[-1].strip()
                    if path:
                        name = Path(path).name
                        _live_cache.update({"ts": time.time(), "name": name})
                        return name
        finally:
            try:
                tab.close()
            except Exception:
                pass
    except Exception:
        pass
    return None


def _open_profile_window(profile_name: str, url: str | None = None) -> bool:
    """在同一个 Chrome 进程里打开/聚焦目标 profile 的窗口（不关闭现有窗口）。

    已运行的 Chrome 会接管这次启动：打开目标 profile 窗口并让新标签落在该
    browserContext 中；CDP 端口保持不变。传入 url 时窗口直接打开该地址（避免只
    留下空白新标签页）。返回是否成功发出启动命令。
    """
    import subprocess
    try:
        chrome = str(config.DP_BROWSER_PATH)
        args = [
            chrome,
            f"--user-data-dir={profiles.user_data_dir()}",
            f"--profile-directory={profile_name}",
            f"--remote-debugging-port={config.CHROME_PORT}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if url:
            args.append(str(url))
        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(args, close_fds=True, creationflags=flags)
        return True
    except Exception:
        return False


def _session_alive(session: "BrowserSession | None") -> bool:
    """会话是否仍连接到存活的 Chrome 标签。

    Chrome 被手动关闭/重开后，旧 BrowserSession 的 _page 对象还在（started=True），
    但 websocket 已失联；不校验就会继续复用失效会话，把“已登录”误报成未登录。
    """
    if session is None or not port_alive(config.CHROME_PORT):
        return False
    try:
        if not session.started:
            return False
        return str(session.tab.run_js("return 1", timeout=2) or "").strip() == "1"
    except Exception:
        return False


def get_session(profile_name: str | None = None, headless: bool | None = None,
                prefer_attach: bool = True, allow_attach: bool = False,
                mark_owned: bool = True) -> BrowserSession:
    """取得会话，**确保 9223 Chrome 运行在指定账户(profile)上**。

    简单模型（已实测）：
    - 一个端口、一个 user-data-dir；一个账户 = 一个 profile；同一时刻只跑一个 profile（串行）。
    - **切换账户 = 用目标 profile 重开 9223 的 Chrome**（登录态按 profile 持久化，重开自动带回）。
    - 已经跑着目标账户 → 复用；否则 → 先**优雅关闭**（cookie 落盘）再按目标 profile 重开。

    profile_name 明确给出时，一定确保切到该账户（不能只 attach 到别的账户的浏览器）。
    只有 profile_name 为 None（纯监控/默认）且 prefer_attach 时，才直接连当前前台账户。

    allow_attach : 若 9223 当前**正在用**的就是目标账户（含无 --profile-directory 的 Default），
                   直接 attach 复用、**不关闭、不重启**（保护用户当前登录态，避免重开丢登录）。
    """
    global _current, _current_key, _current_profile
    name = profile_name or _first_profile()
    hl = config.DP_HEADLESS if headless is None else bool(headless)
    key = f"{name}::{hl}"

    with _lock:
        if not mark_owned:
            set_program_owned(False)
        # 已按目标账户启动且活着 → 复用（校验 Chrome/标签仍存活，避免复用已失效会话）
        if (_current is not None and _current_key == key
                and _current_profile == name and _current.started
                and _session_alive(_current)):
            return _current
        running = port_alive(config.CHROME_PORT)
        # 需要可见窗口但当前 9223 是无头实例时，先优雅关闭，避免 attach 到看不见的 Chrome。
        if running and not hl and _running_headless_9223():
            _graceful_close_running(config.CHROME_PORT)
            running = port_alive(config.CHROME_PORT)
        # 未指定账户且允许 attach：直接连当前运行中的 Chrome。
        # 必须在 quit 旧会话之前判断：/launch 打开的账号 Chrome 是「自己启动」的
        # 非 attach 会话，若先 quit 会把它关掉并用第一个 profile 重开，导致
        # 千川账号与罗盘窗口错位（回传找不到已登录千川标签）。
        if running and prefer_attach and profile_name is None:
            if (_current is not None and _current.attach and _current.started
                    and _current_key == f"ATTACH@{config.CHROME_PORT}"):
                return _current
            s = BrowserSession(port=config.CHROME_PORT, attach=True,
                               profile_dir=str(profiles.user_data_dir()))
            _current = s
            _current_key = f"ATTACH@{config.CHROME_PORT}"
            _current_profile = None
            return s
        # 释放旧会话：Chrome 仍在运行时只断开/关工作标签，绝不顺手关掉整个浏览器
        # （多 profile 窗口可能并存，关整个浏览器会误关其它罗盘窗口并导致反复重启）。
        # 注意：此处已持有 _lock，不能调用 detach_current()/release_current()（会重复取锁）。
        if _current is not None:
            was_attach = bool(getattr(_current, "attach", False))
            try:
                if running:
                    detach = getattr(_current, "detach", None)
                    if callable(detach):
                        detach()
                    elif was_attach:
                        _current.quit()  # attach 会话 quit 只关工作标签、不关浏览器
                else:
                    _current.quit()
            except Exception:
                pass
            _current = None
            _current_key = None
            _current_profile = None
            if not was_attach and not running:
                running = port_alive(config.CHROME_PORT)
        # 端口上已有 Chrome：
        if running:
            if prefer_attach and profile_name is None:
                # 纯监控：直接连当前前台账户，不切、不关
                s = BrowserSession(port=config.CHROME_PORT, attach=True,
                                   profile_dir=str(profiles.user_data_dir()))
                _current = s
                _current_key = f"ATTACH@{config.CHROME_PORT}"
                _current_profile = None
                return s
            if profile_name is not None:
                # 以「工作标签实际落在哪个 profile」为准（打开 chrome://version 读个人资料路径）。
                # 多 profile 窗口并存时 new_tab 落在**前台窗口**，所以必须先拿到目标
                # browserContextId，把工作标签建在目标 profile 的窗口里；绝不静默用错 profile 读数据。
                last_prof = None
                for _attempt in (1, 2):
                    ctx = None
                    try:
                        ctx = context_for_profile(name)
                    except Exception:
                        ctx = None
                    if not ctx and profiles.profile_exists(name):
                        _open_profile_window(name)
                        time.sleep(2.5)
                        try:
                            ctx = context_for_profile(name)
                        except Exception:
                            ctx = None
                    s = BrowserSession(
                        port=config.CHROME_PORT, attach=True,
                        profile_dir=str(profiles.user_data_dir()),
                        profile_name=name,
                        browser_context_id=ctx,
                    )
                    try:
                        last_prof = _tab_profile(s.tab)
                    except Exception:
                        last_prof = None
                    if last_prof == name:
                        _current = s
                        _current_key = f"ATTACH@{config.CHROME_PORT}"
                        _current_profile = name
                        return s
                    try:
                        s.quit()
                    except Exception:
                        pass
                    if not profiles.profile_exists(name):
                        break
                    _open_profile_window(name)
                    time.sleep(2.5)
                raise BrowserUnavailable(
                    f"工作标签当前落在 profile『{last_prof}』，不是目标『{name}』。"
                    "已尝试聚焦/打开目标 profile 窗口仍失败，请手动点一下该 profile 的窗口后重试。"
                )

        # 端口上没有 Chrome → 接下来会由本程序启动浏览器，登记拥有权；
        # 用户主动「启动浏览器/登录」流程（mark_owned=False）则视为用户拥有，收尾不得自动关闭
        set_program_owned(bool(mark_owned))
        s = BrowserSession(
            headless=hl,
            profile_dir=str(profiles.user_data_dir()),
            port=config.CHROME_PORT,
            profile_name=name,
        )
        _current = s
        _current_key = key
        _current_profile = name
        return s


def current_profile() -> str | None:
    return _current_profile


def current_live_profile() -> str | None:
    """推断 9223 当前实际在用的 profile（供编排层记录当前账号）。

    - 端口无 Chrome → None；
    - 优先读命令行 / CDP 活动窗口；读不到时回退到最近一次 get_session 记录的 profile。
    """
    if not port_alive(config.CHROME_PORT):
        return _current_profile
    try:
        return _live_profile_name() or _current_profile
    except Exception:
        return _current_profile


def switch_to_profile(profile_name: str, verify_shop: str | None = None,
                      require_identity: bool = True) -> BrowserSession:
    """把 9223 串行切换到目标 profile，并校验实际工作 profile。

    步骤（D-005）：
    1) 释放当前会话的工作标签（attach 模式只关工作标签，不动用户浏览器）；
    2) 打开/复用目标 profile 窗口（同进程优先；无法定位时由 get_session 处理重开）；
    3) 校验工作标签实际落在目标 profile，否则报错（绝不静默用错账号）；
    4) 清空端口身份缓存并强制刷新罗盘店铺身份，持久化到 compass_identities.json。

    verify_shop：期望的额度键（shop:<id>）；若刷新到的店铺与期望不符则抛错（切换失败）。
    端口可连但 CDP 尚未就绪时做短重试；整体受 config.SWITCH_TIMEOUT 约束。
    失败统一抛 BrowserUnavailable，调用方据此跳过该 profile。
    """
    name = str(profile_name or "").strip()
    if not name:
        raise BrowserUnavailable("切换目标 profile 为空")
    if not profiles.profile_exists(name):
        raise BrowserUnavailable(f"目标 profile『{name}』不存在（Local State 未登记或目录缺失）")

    timeout = max(5, int(getattr(config, "SWITCH_TIMEOUT", 30)))
    deadline = time.time() + timeout

    # 1) 释放当前工作标签；若当前已经是目标 profile 的程序自启会话且仍存活，
    #    直接复用（否则 quit 会把用户正在登录的可见 Chrome 关掉再重开）。
    try:
        reuse_same = bool(
            _current is not None and not _current.attach
            and _current_profile == name and _session_alive(_current)
        )
        if not reuse_same:
            # Chrome 仍在运行时不关闭整个浏览器，只释放旧工作标签，避免误关其它罗盘窗口
            if (_current is not None and not getattr(_current, "attach", False)
                    and port_alive(config.CHROME_PORT)):
                detach_current()
            else:
                release_current()
    except Exception:
        pass
    # 4a) 切换前清空端口身份缓存，避免拿到上一个店铺
    try:
        from .compass_identity import clear_cache
        clear_cache(int(config.CHROME_PORT))
    except Exception:
        pass
    _live_cache.update({"ts": 0.0, "name": None})

    # 2+3) 取得目标 profile 会话并校验实际 profile（端口可连但 CDP 未就绪的短重试）
    session: BrowserSession | None = None
    last_err: Exception | None = None
    for _attempt in (1, 2, 3):
        try:
            session = get_session(name, headless=config.DP_HEADLESS, allow_attach=True)
            break
        except BrowserUnavailable as e:
            last_err = e
            # 端口没开就没必要重试（需要用户先启动 9223 Chrome）
            if not port_alive(config.CHROME_PORT):
                raise
            if time.time() >= deadline:
                raise
            time.sleep(1.5)
        except Exception as e:  # noqa: BLE001
            last_err = e
            if time.time() >= deadline:
                raise BrowserUnavailable(f"切换到 {name} 失败：{str(e)[:160]}")
            time.sleep(1.5)

    if session is None:
        raise BrowserUnavailable(f"切换到 {name} 失败：{str(last_err)[:160] if last_err else '未知错误'}")

    actual = None
    try:
        actual = _tab_profile(session.tab)
    except Exception:
        actual = None
    if actual is not None and actual != name:
        # 再尝试一次聚焦/打开目标 profile 窗口
        if profiles.profile_exists(name):
            _open_profile_window(name)
            time.sleep(2.5)
            try:
                actual = _tab_profile(session.tab)
            except Exception:
                actual = None
    if actual is None:
        raise BrowserUnavailable(
            f"无法读取工作标签实际 profile，不能安全切换到『{name}』（拒绝在未知上下文上传）"
        )
    if actual != name:
        raise BrowserUnavailable(
            f"工作标签实际落在 profile『{actual}』，不是目标『{name}』；已尝试打开目标 profile 窗口仍失败"
        )

    # 4b) 强制刷新罗盘身份并持久化（清空端口缓存已在前面做过）
    if require_identity:
        try:
            from .compass_identity import resolve_compass_identity, save_identity
            ident = resolve_compass_identity(session, force=True)
            save_identity(name, ident)
        except Exception as e:  # noqa: BLE001
            raise BrowserUnavailable(
                f"切换到『{name}』后无法读取罗盘店铺身份：{str(e)[:160]}"
            )
        if not (ident or {}).get("ok"):
            raise BrowserUnavailable(
                f"切换到『{name}』后未识别到罗盘登录店铺，已跳过（不猜测账号）"
            )

    if require_identity and verify_shop:
        try:
            from .compass_identity import identity_key
            got = identity_key(name)
        except Exception:
            got = None
        if got != verify_shop:
            raise BrowserUnavailable(
                f"目标 profile『{name}』当前店铺为 {got or '未知'}，与预期 {verify_shop} 不符"
            )

    return session


def release_current() -> None:
    """关闭当前会话（例如登录完成后释放锁）。"""
    global _current, _current_key, _current_profile
    with _lock:
        if _current is not None:
            try:
                _current.quit()
            except Exception:
                pass
        _current = None
        _current_key = None
        _current_profile = None


def detach_current() -> None:
    """释放当前会话引用但不关闭 9223 Chrome 浏览器（只关本会话的工作标签）。

    用于多 profile 窗口并存时切换会话、以及任务结束时保留浏览器（不误关其它罗盘窗口）。
    """
    global _current, _current_key, _current_profile
    with _lock:
        cur = _current
        if cur is not None:
            try:
                detach = getattr(cur, "detach", None)
                if callable(detach):
                    detach()
                elif getattr(cur, "attach", False):
                    cur.quit()  # attach 会话 quit 只关工作标签，不关浏览器
            except Exception:
                pass
        _current = None
        _current_key = None
        _current_profile = None


# ---- 兼容旧接口（部分代码历史上调用过这些名字） ----
def get_account_session(account: str | None = None, headless: bool | None = None) -> BrowserSession:
    return get_session(account, headless=headless)


def get_default_session(headless: bool | None = None) -> BrowserSession:
    return get_session(None, headless=headless)


def list_accounts() -> list[dict]:
    """账号清单（转发 chrome_profiles；字段兼容旧 UI：account/port/profile_dir/has_profile/default）。"""
    acc = []
    for i, p in enumerate(profiles.get_accounts()):
        acc.append({
            "account": p["name"],
            "port": config.CHROME_PORT,
            "profile_dir": str(profiles.user_data_dir() / p["name"]),
            "profile_name": p["name"],
            "display_name": p.get("display_name") or p["name"],
            "user_name": p.get("user_name") or "",
            "has_profile": True,
            "has_login": p.get("has_login"),
            "default": i == 0,
        })
    return acc


def evict(account: str) -> None:
    """切走某账号：若当前正按该账号跑，关闭会话（attach 的浏览器不会被关）。"""
    if current_profile() == account:
        release_current()


def shutdown_all() -> None:
    release_current()


def close_chrome() -> dict:
    """优雅关闭 9223 Chrome（保留登录 cookie）并停止后台监控。

    用于账号识别/配置结束后释放浏览器；运行中的任务不会调用此函数。
    """
    release_current()
    with _login_lock:
        for k in list(_login_threads.keys()):
            _login_state.setdefault(k, {})["running"] = False
        _login_threads.clear()
    was_running = port_alive(config.CHROME_PORT)
    if was_running:
        _graceful_close_running(config.CHROME_PORT)
    alive = port_alive(config.CHROME_PORT)
    # 浏览器已关闭：清除程序拥有标记（含 PID），下次使用需重新判定
    set_program_owned(False)
    return {"ok": True, "was_running": was_running, "closed": not alive, "port_alive": alive}


# ---------------------------------------------------------------------------
# 一键启动 + 后台监控（用户自己操作浏览器，程序只观测）
# ---------------------------------------------------------------------------

def launch_visible(profile_name: str, start_url: str | None = None) -> dict:
    """一键启动：以可见模式打开**指定账户(profile)**的 Chrome，立即返回。

    切换账户 = 若 9223 上跑的不是这个 profile，则优雅关闭后用该 profile 重开（登录态带回）。
    用户自行登录/操作；后台监控仅在后台只读 cookie。start_url 默认不导航（避免刷页面）。
    """
    # prefer_attach=False：确保真的切到目标账户，而不是连上别的账户的浏览器
    # mark_owned=False：用户主动「启动浏览器」，后续任何任务/探测收尾都不得自动关闭它
    set_program_owned(False)
    s = get_session(profile_name, headless=False, prefer_attach=False, mark_owned=False)
    page = s.start().page  # 触发可见 Chrome
    # 默认不导航；仅当显式传 start_url 时才打开（一般不用）
    if start_url:
        try:
            page.get(start_url, timeout=30)
        except Exception:
            pass
    return {"ok": True, "profile": profile_name, "headless": False,
            "user_data": str(profiles.user_data_dir())}


def _monitor_loop(profile_name: str, interval: int = 10, max_seconds: int = 3600) -> None:
    """后台监控：每 interval 秒**只读 cookie** 检查罗盘/千川登录态（绝不导航/开页）。

    不关闭窗口、不刷新任何页面；检测到两个都登录成功即标记并停止轮询（窗口保留）。
    """
    st = _login_state.setdefault(profile_name, {})
    st.update({"running": True, "error": "", "started_at": time.time()})
    deadline = time.time() + max_seconds
    time.sleep(5)  # 给用户开始操作的时间
    while time.time() < deadline:
        # 若会话已被切到别的账户（或关闭），停止监控（登录态已按 profile 保存）。
        # 注意：多 profile 窗口共存时 attach 会话的 _current_key 都是 ATTACH@端口，
        # 必须按 _current_profile 判断，否则会用别的 profile 的 cookie 污染本账户登录态。
        cur = _current_key or ""
        same = (_current_profile == profile_name)
        if not cur or not same or _current is None:
            st["running"] = False
            st["error"] = "已切换账户或会话关闭；本账户登录态已保存"
            return
        try:
            from app.workers_py.check_login import probe_login  # 只读当前账户 cookie，零导航
            res = probe_login(_current)
            st.update({
                "compass": bool(res.get("compass")),
                "qianchuan": bool(res.get("qianchuan")),
                "user": res.get("user") or "",
                "checkedAt": time.time(),
                "error": res.get("error") or "",
            })
            st["logged_in"] = bool(res.get("compass") and res.get("qianchuan"))
        except Exception as e:
            st["error"] = str(e)[:160]
        if st.get("logged_in"):
            st["running"] = False
            return
        time.sleep(interval)
    st["running"] = False


def start_monitor(profile_name: str, interval: int = 5) -> dict:
    """启动（或复用）某 profile 的后台登录监控。不阻塞。"""
    with _login_lock:
        t = _login_threads.get(profile_name)
        if t and t.is_alive():
            return {"ok": True, "monitoring": True, "reused": True}
        _login_state.setdefault(profile_name, {}).update({"running": True, "logged_in": False, "error": ""})
        t = threading.Thread(target=_monitor_loop, args=(profile_name, interval), daemon=True)
        _login_threads[profile_name] = t
        t.start()
    return {"ok": True, "monitoring": True, "reused": False}


def stop_monitor(profile_name: str) -> None:
    with _login_lock:
        _login_threads.pop(profile_name, None)
    _login_state.setdefault(profile_name, {})["running"] = False


def get_login_state(profile_name: str) -> dict:
    return dict(_login_state.get(profile_name, {}))
