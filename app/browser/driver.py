"""核心会话管理器：BrowserSession。

设计要点（均由实测验证）：
- 登录态持久化必须同时固定 user_data_path 与 local_port，**绝不能用 auto_port()**
  （auto_port 会改用临时目录，user_data_path 被忽略，登录态随之丢失）。
- 页面内 fetch 会自动携带同源 cookie（page.run_js 里发 fetch 即可复用登录态）。
- run_js 会等待返回的 Promise 解析，且返回值必须 JSON 可序列化。

线程模型：
- 同一个 BrowserSession 的 page（单标签页）**不是线程安全的**，不要在多线程里
  并发对同一个 session 调用 fetch/goto。请用 threading.Lock 在业务侧串行化。
- 不同 BrowserSession 实例（不同 port/profile）互相独立，可以并行——各自是一个
  Chrome 进程，同一个浏览器多标签页也可通过各自 session 区分。
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from pathlib import Path
from typing import Any

try:
    # DrissionPage 不是可选依赖，但延迟到真正 import 时再报错更友好
    from DrissionPage import ChromiumPage, ChromiumOptions
except Exception as _e:  # pragma: no cover - 环境缺依赖时给出明确提示
    ChromiumPage = None  # type: ignore[assignment]
    ChromiumOptions = None  # type: ignore[assignment]
    _DP_IMPORT_ERROR = _e
else:
    _DP_IMPORT_ERROR = None

from app import config


class BrowserUnavailable(RuntimeError):
    """Chrome 启动/连接失败时抛出（含端口占用、浏览器路径错误等）。"""


class FetchError(RuntimeError):
    """页面内 fetch 返回非 2xx 时抛出，携带 status 与 body 片段。"""

    def __init__(self, status: int, body: str, url: str = ""):
        self.status = status
        self.body = body
        self.url = url
        preview = (body or "")[:300]
        super().__init__(f"fetch 失败 HTTP {status} （{url}）：{preview}")


# ---------------------------------------------------------------------------
# 配置读取（容错：config.py 不保证有这些键，用 getattr 兜底）
# ---------------------------------------------------------------------------

_DEFAULT_CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
_DEFAULT_PORT = 9223

# 登录失效的软特征：出现在页面文本里即认为「未登录/需重新登录」
_LOGIN_PATTERNS = re.compile(r"扫码登录|请登录|登录已过期|验证码")


def _default_profile_dir() -> Path:
    # 优先 config.DP_PROFILE_DIR（若将来加了），否则 DATA_DIR/dp_profile
    explicit = getattr(config, "DP_PROFILE_DIR", None)
    if explicit:
        return Path(explicit)
    return Path(getattr(config, "DATA_DIR", Path.cwd() / "data")) / "dp_profile"


def _default_port() -> int:
    return int(getattr(config, "DP_PORT", _DEFAULT_PORT))


def _default_browser_path() -> str:
    p = getattr(config, "DP_BROWSER_PATH", "")
    if p:
        return str(p)
    try:
        return str(config._detect_browser_path())
    except Exception:  # noqa: BLE001
        return _DEFAULT_CHROME


def _port_in_use(port: int, host: str | None = None) -> bool:
    """轻量判断端口是否已被监听（用于给出更清晰的错误信息）。

    同时探测 IPv4/IPv6 回环：用户真实 Chrome 在 Windows 上常只监听 [::1]。
    """
    from . import cdp as _cdp

    return _cdp.port_reachable(int(port))


class BrowserSession:
    """一个受管的 Chrome 会话（惰性启动）。"""

    def __init__(
        self,
        headless: bool = True,
        profile_dir: str | None = None,
        port: int | None = None,
        browser_path: str | None = None,
        profile_name: str | None = None,
        attach: bool = False,
        browser_context_id: str | None = None,
    ) -> None:
        """会话。

        profile_name: Chrome「用户配置」名（--profile-directory），如 "Default"/"Profile 1"。
                      与 profile_dir(user-data-dir) 配合：一个 user-data-dir 下多个 profile。
                      None 时不指定，用 Chrome 默认行为。
        profile_dir : user-data-dir（多个账号共享同一个 user-data-dir 时传同一个值）。
        attach      : True 时**连接已运行在 self.port 的 Chrome**（不启动新的）。
        """
        self.headless = bool(headless)
        self.profile_dir = Path(profile_dir) if profile_dir else _default_profile_dir()
        self.port = int(port) if port else _default_port()
        self.browser_path = str(browser_path) if browser_path else _default_browser_path()
        self.profile_name = profile_name or None
        self.attach = bool(attach)
        # 指定 browserContextId 时，工作标签创建在该 profile 的窗口里（多 profile 并存时必需）
        self.browser_context_id = browser_context_id or None

        self._page: Any = None
        # attach 模式下，导航/取数专用标签（避免占用用户自己的 ebp/罗盘标签）
        self._work_tab: Any = None
        # 保护 page 创建，避免多线程同时 start 触发两次 ChromiumPage 构造
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 生命周期

    def start(self) -> "BrowserSession":
        """惰性启动 ChromiumPage。幂等；失败重试 1 次。"""
        if self._page is not None:
            return self
        with self._lock:
            # 双重检查：拿到锁后可能已被其它线程启动
            if self._page is not None:
                return self
            if _DP_IMPORT_ERROR is not None:
                raise BrowserUnavailable(
                    f"DrissionPage 未安装或导入失败：{_DP_IMPORT_ERROR}"
                )
            last_err: Exception | None = None
            # 首次失败后重试 1 次（有时端口/进程尚未就绪）
            for attempt in (1, 2):
                try:
                    self._page = self._launch()
                    return self
                except Exception as e:  # noqa: BLE001 - 需要统一包装为 BrowserUnavailable
                    last_err = e
                    self._page = None
                    if attempt == 2:
                        break
            # 构造清晰错误信息
            port_busy = _port_in_use(self.port)
            hint = (
                f"端口 {self.port} 已被占用，请换端口或关闭占用该端口的 Chrome 进程。"
                if port_busy
                else f"端口 {self.port} 未监听。请检查 Chrome 路径：{self.browser_path}"
            )
            raise BrowserUnavailable(
                f"启动 Chrome 失败（重试 1 次仍失败）：{last_err}。{hint}"
            ) from last_err

    def _launch(self) -> Any:
        """真正创建 ChromiumPage。

        - attach=True：连接到**已运行**在 self.port 的 Chrome（复用用户自己开的窗口/登录态）。
        - 否则：自己启动 Chrome，固定 user_data_path + local_port，禁止 auto_port；
          若指定 profile_name 则加 --profile-directory 切 profile。
        """
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        co = ChromiumOptions()
        if self.attach:
            # 连接已有调试端口的 Chrome，不启动新实例、不接管其生命周期。
            # 优先用 ws:// 直连（兼容只监听 [::1] 的真实 Chrome，避免 DrissionPage
            # 对 IPv6 地址拆分报错后误开新窗口）；探测不到再按 127.0.0.1 处理。
            from . import cdp as _cdp

            opts = _cdp.attach_options(self.port)
            if opts is None:
                # 关键：不再回退 set_address(127.0.0.1) —— 那会**新起一个 Chrome**，
                # 造成多开/多窗口。单 Chrome 模式下宁可报错让用户启动。
                raise BrowserUnavailable(
                    f"端口 {self.port} 上没有可连接的 Chrome（已禁止新开实例以避免多开）。"
                    "请先用桌面「巨量引擎 Chrome」快捷方式启动并登录后重试。"
                )
            page = ChromiumPage(opts)
            # 分配专属工作标签：后续 goto/fetch 都落在这里，不动用户的现有标签。
            # 指定了 browserContextId 时，必须在该 profile 的窗口里创建，
            # 否则 new_tab 会落在"最后活动"的窗口（可能是另一个 profile）。
            try:
                if self.browser_context_id:
                    r = page.run_cdp("Target.createTarget", url="about:blank",
                                     browserContextId=self.browser_context_id) or {}
                    tid = r.get("targetId")
                    self._work_tab = page.get_tab(tid) if tid else page.new_tab()
                else:
                    self._work_tab = page.new_tab()
            except Exception:
                self._work_tab = None
            return page

        # 非 attach：如果端口上已经有 Chrome（用户开着），**复用它**而不是再起一个实例。
        from . import cdp as _cdp
        _opts = _cdp.attach_options(self.port)
        if _opts is not None:
            page = ChromiumPage(_opts)
            try:
                self._work_tab = page.new_tab()
            except Exception:
                self._work_tab = None
            return page

        co.set_browser_path(self.browser_path)
        # 关键：固定 user_data_path 与 local_port，才能持久化登录态
        co.set_user_data_path(str(self.profile_dir))
        co.set_local_port(self.port)
        co.headless(self.headless)
        co.set_argument("--no-sandbox")
        co.set_argument("--disable-gpu")
        if self.profile_name:
            co.set_argument(f"--profile-directory={self.profile_name}")

        return ChromiumPage(co)

    @property
    def page(self) -> Any:
        """返回底层 ChromiumPage（未启动则先启动）。浏览器级操作（new_tab/get_tabs）。"""
        if self._page is None:
            self.start()
        return self._page

    def new_tab(self, url: str = "about:blank") -> Any:
        """在**当前会话所属 profile 的 browserContext** 里新建标签。

        多 profile 共存时 `page.new_tab()` 会落到“最后活动窗口”的 profile，
        可能进入另一个未登录千川的账号，导致莫名跳登录页。指定了
        browser_context_id 时必须用 CDP Target.createTarget 带 context 创建；
        失败才降级回 page.new_tab（兼容假会话/旧环境）。
        """
        page = self.page
        if self.browser_context_id:
            try:
                r = page.run_cdp("Target.createTarget", url=url or "about:blank",
                                 browserContextId=self.browser_context_id) or {}
                tid = r.get("targetId")
                if tid:
                    tab = page.get_tab(tid)
                    if tab is not None:
                        return tab
            except Exception:
                pass
        return page.new_tab(url)

    @property
    def tab(self) -> Any:
        """返回导航/取数用的标签页：attach 模式用专属工作标签，否则就是 page。

        必须先确保已 start()（_launch 里才会创建 _work_tab），再判定；否则未启动时
        会误返回 page，导致 goto 导航到用户标签而工作标签仍空。
        """
        if self._page is None:
            self.start()
        return self._work_tab if self._work_tab is not None else self._page

    @property
    def started(self) -> bool:
        return self._page is not None

    def quit(self) -> None:
        """关闭并复位。

        - attach 模式（连接用户自己的 Chrome）：**不关闭浏览器**，只断开连接。
        - 自己启动的浏览器：关闭整个浏览器进程。
        """
        with self._lock:
            page, self._page = self._page, None
            work, self._work_tab = self._work_tab, None
        if self.attach:
            # 用户自己的浏览器，绝不 quit；只关闭我们开的工作标签
            if work is not None:
                try:
                    work.close()
                except Exception:
                    pass
            return
        if page is not None:
            try:
                page.quit()
            except Exception:
                pass

    def detach(self) -> None:
        """释放本会话只断开连接，不关闭 Chrome 进程（只关本会话的工作标签）。

        多 profile 窗口并存时切换会话/任务结束保留浏览器时使用，避免误关用户其它罗盘窗口。
        """
        with self._lock:
            page, self._page = self._page, None
            work, self._work_tab = self._work_tab, None
        if work is not None:
            try:
                work.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ 页面动作

    def goto(self, url: str, timeout: int = 60000) -> bool:
        """导航到 url。

        注意：timeout 单位为毫秒（沿用外部调用习惯），内部换算为 DrissionPage 的秒。
        返回页面是否可用。
        """
        secs = timeout / 1000 if timeout else None
        ok = bool(self.tab.get(url, timeout=secs))
        # attach 的专属工作标签从 about:blank 起步，goto 返回时文档可能尚未提交，
        # 此刻做相对 URL fetch 会报 "Failed to parse URL"。等目标 origin 就绪再返回。
        # 注意：导航过程中 run_js 可能抛异常，必须放在循环内吞掉继续等。
        for _ in range(80):
            try:
                href = self.tab.run_js("return location.href") or ""
            except Exception:
                href = ""
            if href.startswith("http"):
                break
            time.sleep(0.1)
        return ok

    def text(self) -> str:
        """当前页面的 innerText。"""
        return self.tab.run_js("return document.body ? document.body.innerText : ''") or ""

    def title(self) -> str:
        return self.tab.title or ""

    # ------------------------------------------------------------------ 登录判断

    def is_logged_in(self, site: str, marker: str, timeout: int = 15) -> bool:
        """访问 site，判断「已登录」。

        判定 = marker 出现在页面文本 且 不含登录失效特征（扫码登录/请登录/…）。
        timeout 单位为秒。
        """
        self.goto(site, timeout=int(timeout * 1000))
        txt = self.text()
        if marker not in txt:
            return False
        if _LOGIN_PATTERNS.search(txt):
            return False
        return True

    # ------------------------------------------------------------------ 同源 fetch

    def _fetch_raw(self, url: str, method: str, body: Any, headers: dict | None,
                   timeout: int, tab: Any = None) -> tuple[int, bool, str]:
        """在页面内用 XMLHttpRequest 发请求，返回 (status, ok, body_text)。

        tab 指定「由哪个标签发请求」：多 profile（多店铺）并行时必须显式传入，
        否则所有请求都会落到会话默认工作标签（只有启动时那个 profile 的登录态）。
        tab 为 None 时行为与旧版完全一致（用 self.tab）。

        为什么用 XHR 而不是 fetch（实测 2026-12-11）：
        站点前端安全 SDK 挂在原生 XMLHttpRequest 上，会对同源请求自动补签名
        ——罗盘补 msToken/a_bogus/verifyFp/fp，千川补 csrf 等。用原生 fetch 则不
        带这些签名；一旦后端开始强校验签名就会失败。改用 XHR 等于"借站点请求层"，
        签名随站点 SDK 更新，无需自己逆向 a_bogus。

        用 json.dumps 安全注入参数，避免 URL/body 破坏 JS 字符串。
        """
        method_u = method.upper()
        body_str = (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)) \
            if body is not None else None
        ms = max(1, int(timeout * 1000))

        js = (
            "return new Promise(function(resolve){"
            "  try{"
            "    var x = new XMLHttpRequest();"
            f"    x.open({json.dumps(method_u)}, {json.dumps(url)}, true);"
            f"    x.timeout = {ms};"
            f"    var H = {json.dumps(headers or {}, ensure_ascii=False)};"
            "    for (var k in H){ if(H.hasOwnProperty(k)){ try{ x.setRequestHeader(k, H[k]); }catch(e){} } }"
            "    x.onload = function(){ resolve(JSON.stringify({status:x.status, ok:(x.status>=200&&x.status<300), body:(x.responseText||'')})); };"
            "    x.onerror = function(){ resolve(JSON.stringify({status:0, ok:false, body:'XHR_ERROR'})); };"
            "    x.ontimeout = function(){ resolve(JSON.stringify({status:0, ok:false, body:'XHR_TIMEOUT'})); };"
            f"    var B = {json.dumps(body_str, ensure_ascii=False)};"
            "    x.send(B === null ? null : B);"
            "  }catch(e){ resolve(JSON.stringify({status:0, ok:false, body:'XHR_EXC:'+e})); }"
            "})"
        )
        # run_js 的超时稍大于 XHR 超时，保证 JS 侧先因超时返回
        target = tab if tab is not None else self.tab
        raw = target.run_js(js, timeout=timeout + 10)
        if raw is None:
            # JS 抛错或被中断
            raise BrowserUnavailable(f"页面内 fetch 未返回结果（url={url}）")
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError) as e:
            raise BrowserUnavailable(
                f"页面内 fetch 返回值不是合法 JSON（url={url}）：{str(raw)[:200]}"
            ) from e
        return int(parsed.get("status", 0)), bool(parsed.get("ok", False)), parsed.get("body", "")

    def fetch_json(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: dict | None = None,
        timeout: int = 30,
        tab: Any = None,
    ) -> Any:
        """页面内同源 fetch 并解析 JSON。非 2xx 抛 FetchError（带 status 与 body 片段）。

        tab：可选，指定发请求的标签页（多店铺并行时按店铺标签发请求）。
             不传 = 沿用会话默认工作标签（旧行为，向后兼容）。
        """
        status, ok, text = self._fetch_raw(url, method, body, headers, timeout, tab=tab)
        if not (200 <= status < 300):
            raise FetchError(status, text, url)
        try:
            return json.loads(text) if text else None
        except ValueError as e:
            raise FetchError(status, text[:300], url) from e

    def fetch_text(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: dict | None = None,
        timeout: int = 30,
        tab: Any = None,
    ) -> str:
        """页面内同源 fetch 并返回原始文本。非 2xx 抛 FetchError。

        tab：同 fetch_json，可选指定发请求的标签页。
        """
        status, ok, text = self._fetch_raw(url, method, body, headers, timeout, tab=tab)
        if not (200 <= status < 300):
            raise FetchError(status, text, url)
        return text

    # ------------------------------------------------------------------ 上下文管理

    def __enter__(self) -> "BrowserSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.quit()

    def __repr__(self) -> str:
        state = "started" if self.started else "idle"
        return (
            f"<BrowserSession port={self.port} headless={self.headless} "
            f"profile={self.profile_dir} state={state}>"
        )
