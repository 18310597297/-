"""标签页治理：复用/清理辅助页，避免 9223 里堆积大量窗口。

只关闭**本程序流程产生的辅助页**（about:blank、chrome://newtab、组织选择页、
ebp 账户中心页），不动用户自己打开的标签（千川/罗盘/工作台等业务页由各自流程管理）。
"""
from __future__ import annotations

import json
import time
import urllib.request

_AUX_URL_MARKS = (
    "about:blank",
    "chrome://newtab",
    "business.oceanengine.com/org-select",
    "business.oceanengine.com/ebp/manage/account",
)


def _is_aux(url: str) -> bool:
    u = (url or "").lower()
    if not u:
        return True  # 空白页
    return any(m.lower() in u for m in _AUX_URL_MARKS)


def _devtools_http(port: int, path: str, timeout: float = 2.0):
    """直连 CDP HTTP 接口（绕过系统代理，兼容 IPv6 回环）。"""
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for host in ("[::1]", "127.0.0.1"):
        try:
            return op.open(f"http://{host}:{int(port)}{path}", timeout=timeout).read()
        except Exception:
            continue
    return None


def cleanup_aux_tabs(port: int, keep_tab_ids: set | None = None) -> int:
    """关闭本程序产生的辅助标签页，返回关闭数量。失败不抛。

    纯 CDP HTTP（`/json/list` + `/json/close/<id>`），**在 DrissionPage 建立连接之前调用**。
    实测：在 DrissionPage 已绑定页面后再关闭任何 tab，会让当前页连接断开
    （PageDisconnectedError）；因此本函数只接受端口，不接受 session。
    """
    keep = set(keep_tab_ids or set())
    p = int(port or 0)
    if not p:
        return 0
    raw = _devtools_http(p, "/json/list")
    if not raw:
        return 0
    try:
        targets = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return 0
    closed = 0
    for t in targets:
        try:
            if t.get("type") != "page":
                continue
            tid = t.get("id")
            if not tid or tid in keep:
                continue
            if _is_aux(t.get("url", "") or ""):
                if _devtools_http(p, f"/json/close/{tid}"):
                    closed += 1
        except Exception:
            continue
    return closed


def get_aux_tab(session, url: str, settle: float = 2.5):
    """复用一个辅助 tab：优先 session 上已绑定的 `_aux_tab`，否则新开一个并记录。

    返回 (tab, created)。调用方结束时可保留不关（下次继续复用），
    由 cleanup_aux_tabs 在任务结束时统一清理。
    """
    tab = getattr(session, "_aux_tab", None)
    if tab is None:
        tab = session.new_tab() if hasattr(session, "new_tab") else session.page.new_tab()
        try:
            session._aux_tab = tab
        except Exception:
            pass
    try:
        tab.get(url, timeout=45)
    except Exception:
        pass
    time.sleep(settle)
    return tab, False


def release_aux_tab(session) -> None:
    """任务结束时关闭并解绑辅助 tab。"""
    tab = getattr(session, "_aux_tab", None)
    if tab is not None:
        try:
            tab.close()
        except Exception:
            pass
        try:
            session._aux_tab = None
        except Exception:
            pass
