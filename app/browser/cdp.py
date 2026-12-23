"""调试端口（CDP）直连助手。

背景（实测 2026-12）：用户手动打开的 Chrome 在 Windows 上可能只监听 IPv6
`[::1]:9223`（`127.0.0.1:9223` 超时）。DrissionPage 的 `set_address("ip:port")`
内部按 `":"` 硬切分，遇到 `[::1]:9223` 会抛 `ValueError`，于是 attach 失败、转而
**重新起一个空的 Chrome**——表现为所有页面都是登录页。

规避方法：先读 `http://[::1]:9223/json/version` 拿到 `webSocketDebuggerUrl`，
再用 `ChromiumOptions().set_address(ws_url)`（DrissionPage 原生支持 ws:// 直连，
绕开 IPv4/IPv6 拆分）。本模块把"探测可用地址 → 返回可 attach 的 options"封装起来。
"""
from __future__ import annotations

import json
import socket
import urllib.request

# 依次尝试：IPv6 回环、IPv4 回环、localhost。
# 优先 [::1]：Windows 上用户真实 Chrome 常只监听 IPv6；而 DrissionPage 自己起的
# 临时 Chrome 常占 127.0.0.1，两者可同时绑定同一端口。若先连 127 会连到空 profile，
# 表现为「明明登录了却全是登录页」。IPv6 连不上时再回退 IPv4。
_HOSTS = ("[::1]", "127.0.0.1", "localhost")


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    # 系统代理(如 127.0.0.1:7897)会劫持本地回环请求，必须显式绕过
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def debug_ws_url(port: int, timeout: float = 1.5) -> str | None:
    """返回调试端口的 webSocketDebuggerUrl；连不上返回 None。

    自动兼容 IPv4 / IPv6 回环（用户真实 Chrome 常见只监听 [::1]）。
    """
    op = _no_proxy_opener()
    for host in _HOSTS:
        url = f"http://{host}:{int(port)}/json/version"
        try:
            raw = op.open(url, timeout=timeout).read()
            data = json.loads(raw.decode("utf-8", "replace"))
            ws = data.get("webSocketDebuggerUrl")
            if ws:
                return ws
        except Exception:
            continue
    return None


def port_reachable(port: int, timeout: float = 0.3) -> bool:
    """TCP 探测端口是否被监听，IPv4 与 IPv6 回环都试。"""
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            s = socket.socket(family, socket.SOCK_STREAM)
            s.settimeout(timeout)
            try:
                if s.connect_ex((host, int(port))) == 0:
                    return True
            finally:
                s.close()
        except OSError:
            continue
    return False


def attach_options(port: int):
    """若端口上已有可连接的 Chrome，返回 ws 直连的 ChromiumOptions；否则 None。

    调用方在返回 None 时可回退到普通 `set_address("127.0.0.1:port")`（会自行启动）。
    """
    ws = debug_ws_url(port)
    if not ws:
        return None
    from DrissionPage import ChromiumOptions  # 延迟导入，缺依赖时由调用方处理

    return ChromiumOptions().set_address(ws)
