"""罗盘「店铺通道」发现：单 Chrome · 多 Chrome 用户(profile) · 一店一登录 · 按店铺并行下载的基础。

架构事实（已实测，勿推翻）
--------------------------
- 一个 Chrome、一个 user-data-dir、一个调试端口（默认 9223），里面多个 Chrome 用户
  (profile)，每个 profile 各自登录一个罗盘店铺，用于叠加下载额度。
- `page.new_tab()` 新开的标签**只会落在启动时那个 profile**（无法创建到其它 profile
  的窗口）。因此多店铺并行**不能靠 new_tab**，只能复用各 profile 窗口里**已存在的标签**。
- 调试端口能看到所有 profile 的页面（/json/list、CDP Target.getTargets），可以 attach
  到这些标签，并由该标签自己的 cookie 发请求。

本模块如何识别「标签属于哪个店铺」（全部运行时动态，不读 profile 名/命令行参数）
------------------------------------------------------------------------------
1. CDP 枚举所有 page 类型标签；
2. 只保留 URL 落在罗盘域名的标签（其它标签记录原因后忽略）；
3. 在**该标签自身的页面上下文**里 XHR 调罗盘账号接口
   `/ecomauth/loginv1/get_account_info?login_source=compass`（失败再试
   `/ecomauth/loginv1/get_login_info?...`），从返回的 data.account_id / account_name
   读出该标签当前登录的店铺；
4. 按用户(profile 登录态)分组：同一 profile 的多余标签只保留一个（其余记冗余）；
   不同 profile 即使登录了同名/同 shop_id 的店铺，也各自独立成通道、独立判定，
   绝不因同名或同店铺跳过；
5. 每个用户剩余额度优先读页面文案；页面不展示时用 entity_by_ref 实测（当天同店 ref 免费；
   若无则借用当天/历史 ref，可能消耗 1 次），确保每个已识别用户都有真实额度值。
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, List, Optional

from .compass_identity import ACCOUNT_INFO_PATH, LOGIN_INFO_PATH

_LOG = logging.getLogger("juliang")

# 罗盘域名标记（用于筛选「可能是罗盘标签」的页面；不同环境子域可能不同，用主域匹配）
COMPASS_HOST_MARK = "compass.jinritemai.com"


@dataclass
class ShopChannel:
    """一个下载通道 = 一个已登录罗盘的用户(profile)标签（按登录态独立判定）。"""

    shop_id: Optional[str] = None
    shop_name: Optional[str] = None
    profile: str = ""               # 所属 Chrome 用户(profile)名；未知为空
    tab: Any = None                 # 该通道专用的标签页（同通道内串行使用）
    tab_id: str = ""
    url: str = ""
    remaining: Optional[int] = None  # 今日剩余额度（页面/实时接口）；None = 未知
    remaining_source: str = ""        # 额度来源：page / entity_ref / entity_ref_live
    usable: bool = True
    reason: str = ""                 # 不可用/不参与分片的原因

    @property
    def key(self) -> str:
        """通道/额度键：按用户(profile)独立；未知 profile 时按标签隔离。

        同名店铺或同 shop_id 的不同用户不合并，保证每个用户都被独立判定与实测。
        """
        if self.profile:
            return "profile:" + str(self.profile)
        return "tab:" + str(self.tab_id or "")

    def to_dict(self) -> dict:
        """可 JSON 序列化的通道信息（不含 tab 对象，供 job/日志展示）。"""
        return {
            "profile": self.profile,
            "shop_id": self.shop_id,
            "shop_name": self.shop_name,
            "quota_key": self.key,
            "tab_id": self.tab_id,
            "url": self.url,
            "remaining": self.remaining,
            "remaining_source": self.remaining_source,
            "usable": bool(self.usable),
            "reason": self.reason,
        }


@dataclass
class DiscoveryResult:
    """一次通道发现的结果。"""

    ok: bool = False
    channels: List[ShopChannel] = field(default_factory=list)
    ignored: List[dict] = field(default_factory=list)
    total_tabs: int = 0
    error: str = ""

    @property
    def usable(self) -> List[ShopChannel]:
        return [c for c in self.channels if c.usable]

    def to_dict(self) -> dict:
        return {
            "ok": bool(self.ok),
            "total_tabs": int(self.total_tabs),
            "shops": len(self.channels),
            "usable_shops": len(self.usable),
            "channels": [c.to_dict() for c in self.channels],
            "ignored": list(self.ignored),
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# 标签枚举与身份识别
# ---------------------------------------------------------------------------
def list_page_targets(session) -> List[dict]:
    """枚举浏览器内**所有** page 类型标签（跨 profile/浏览器上下文）。

    优先 CDP Target.getTargets（能跨上下文看到各 profile 的页面）；失败时退回
    DrissionPage 的 get_tabs()。返回 [{tab_id, url, title}]。
    """
    page = session.page
    infos: list = []
    try:
        r = page.run_cdp("Target.getTargets") or {}
        infos = r.get("targetInfos") or []
    except Exception:  # noqa: BLE001
        infos = []
    out: List[dict] = []
    if infos:
        for t in infos:
            if str(t.get("type") or "") != "page":
                continue
            tid = str(t.get("targetId") or "")
            if not tid:
                continue
            out.append({"tab_id": tid, "url": str(t.get("url") or ""),
                        "title": str(t.get("title") or ""),
                        "browserContextId": str(t.get("browserContextId") or "")})
        return out
    # 兜底：DrissionPage 自己的标签列表
    try:
        for tab in page.get_tabs():
            out.append({"tab_id": str(getattr(tab, "tab_id", "") or ""),
                        "url": str(getattr(tab, "url", "") or ""), "title": ""})
    except Exception:  # noqa: BLE001
        return []
    return [t for t in out if t["tab_id"]]


def _xhr_js(path: str, timeout_ms: int = 8000) -> str:
    """构造「在该标签页面上下文内发同源 GET」的 JS（返回 JSON 字符串）。"""
    return (
        "return new Promise(function(resolve){"
        "  try{"
        "    var x=new XMLHttpRequest();"
        f"    x.open('GET', {json.dumps(path)}, true);"
        f"    x.timeout={int(timeout_ms)};"
        "    x.onload=function(){resolve(JSON.stringify({status:x.status,"
        "      body:(x.responseText||'').slice(0,4000)}));};"
        "    x.onerror=function(){resolve(JSON.stringify({status:0,body:'XHR_ERROR'}));};"
        "    x.ontimeout=function(){resolve(JSON.stringify({status:0,body:'XHR_TIMEOUT'}));};"
        "    x.send(null);"
        "  }catch(e){ resolve(JSON.stringify({status:0,body:'XHR_EXC:'+e})); }"
        "})"
    )


def _identity_from_json(j) -> dict:
    """从 get_account_info / get_login_info 的响应里提取店铺身份（不猜、不补默认值）。"""
    out = {"ok": False, "shop_id": None, "shop_name": None, "user_id": None,
           "code": None, "msg": ""}
    if not isinstance(j, dict):
        out["msg"] = "响应非 JSON"
        return out
    out["code"] = j.get("code")
    out["msg"] = str(j.get("msg") or "")
    data = j.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    sid = data.get("account_id") or data.get("shop_id") or data.get("shopId")
    name = data.get("account_name") or data.get("shop_name") or data.get("shopName")
    uid = data.get("uid")
    if not sid:
        # get_login_info 里店铺ID藏在 extra.CompassAccountInfo(JSON 字符串)
        extra = data.get("extra") or {}
        raw = extra.get("CompassAccountInfo") if isinstance(extra, dict) else None
        if raw:
            try:
                ci = json.loads(raw) if isinstance(raw, str) else dict(raw)
                sid = sid or ci.get("minor_id") or ci.get("major_id")
                name = name or ci.get("account_name") or ci.get("name")
            except Exception:  # noqa: BLE001
                pass
    out["shop_id"] = str(sid) if sid not in (None, "", 0) else None
    out["shop_name"] = str(name) if name not in (None, "") else None
    out["user_id"] = str(uid) if uid not in (None, "") else None
    out["ok"] = bool(out["shop_id"] or out["shop_name"])
    if not out["ok"] and not out["msg"]:
        out["msg"] = "接口未返回店铺身份"
    return out


def identify_tab_shop(tab, timeout_ms: int = 8000) -> dict:
    """在**指定标签**里读它当前登录的罗盘店铺身份。

    返回 {"ok", "shop_id", "shop_name", "user_id", "code", "msg", "error"}。
    标签不是罗盘页面（跨域相对路径不可用）或未登录时返回 ok=False 并给原因。
    """
    last = {"ok": False, "shop_id": None, "shop_name": None, "user_id": None,
            "code": None, "msg": "未登录罗盘或接口未返回店铺身份", "error": ""}
    js_timeout = max(8, min(14, timeout_ms // 1000 + 5))
    for path in (ACCOUNT_INFO_PATH, LOGIN_INFO_PATH):
        raw = None
        exc_text = ""
        for _attempt in range(2):
            try:
                raw = tab.run_js(_xhr_js(path, timeout_ms), timeout=js_timeout)
                exc_text = ""
                break
            except Exception as e:  # noqa: BLE001
                exc_text = str(e)[:160]
                # 仅对瞬时超时/上下文重建重试一次；"js运行环境出错"通常是该标签页面本身异常，
                # 快速跳过避免 10+ 旧标签逐个卡住几十秒。
                transient = _is_cdp_timeout_text(exc_text) or "context" in exc_text.lower() \
                    or "navigat" in exc_text.lower()
                if _attempt == 0 and transient:
                    time.sleep(0.6)
                    continue
                break
        if exc_text:
            return {"ok": False, "shop_id": None, "shop_name": None, "user_id": None,
                    "code": None, "msg": "", "error": exc_text}
        try:
            payload = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            payload = None
        if not isinstance(payload, dict):
            continue
        status = int(payload.get("status") or 0)
        if not (200 <= status < 300):
            last = {"ok": False, "shop_id": None, "shop_name": None, "user_id": None,
                    "code": None, "msg": f"HTTP {status}",
                    "error": str(payload.get("body") or "")[:160]}
            continue
        body = payload.get("body") or ""
        try:
            j = json.loads(body) if body else None
        except (TypeError, ValueError):
            j = None
        ident = _identity_from_json(j)
        if ident.get("ok"):
            ident["error"] = ""
            return ident
        last = ident
    return last


def _read_tab_remaining(tab) -> Optional[int]:
    """只读当前标签页文案里的「今日剩余可预览视频数量」；读不到返回 None。

    不导航、不点详情、不调 entity_by_ref —— 不消耗任何额度。
    """
    try:
        from .compass_accounts import parse_preview_remaining
    except Exception:  # noqa: BLE001
        return None
    try:
        text = tab.run_js("return document.body ? document.body.innerText : ''", timeout=10) or ""
    except Exception:  # noqa: BLE001
        return None
    try:
        return parse_preview_remaining(text)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 多罗盘账号并行前准备
# ---------------------------------------------------------------------------
def prepare_compass_tabs(session, profile_names, url: Optional[str] = None,
                         settle: float = 2.5, progress=None) -> List[dict]:
    """为每个已分配罗盘的 profile 确保有一个可用的罗盘标签页。

    多账号并发下载需要同时发现每个 profile 窗口里的罗盘登录身份：
    - 已有窗口且已有罗盘标签 → 直接复用；
    - 窗口未打开 → 一次性批量打开所有缺失 profile 窗口（不再逐个串行等待，
      避免长时间像“一直在切换罗盘用户”）；
    - 窗口内没有罗盘标签 → 在该 profile 的 browserContext 中创建额度探测页标签。

    progress(ev) 可选：透出“批量打开/准备标签”步骤，便于前端显示明确进度。
    返回每个 profile 的准备结果（不抛异常）；失败原因写 error，后续
    `discover_shop_channels` 仍按实际可用标签决定并发通道数。
    """
    if not profile_names:
        return []
    from .session_factory import (
        _live_profile_name, _map_contexts, _open_profile_window, _running_profile, _target_infos)

    names = [str(n) for n in profile_names if str(n)]
    if not names:
        return []

    def _emit(**ev):
        if callable(progress):
            try:
                progress(ev)
            except Exception:  # noqa: BLE001
                pass

    def _context_map() -> dict:
        try:
            m = _map_contexts(page) or {}
        except Exception:  # noqa: BLE001
            return {}
        return {str(prof): str(ctx) for ctx, prof in m.items() if prof}

    page = session.page
    target_url = url
    if not target_url:
        try:
            from app import config as _config
            target_url = getattr(_config, "COMPASS_QUOTA_PROBE_URL", "") or ""
        except Exception:  # noqa: BLE001
            target_url = ""
    target_url = target_url or (
        "https://compass.jinritemai.com/shop/chance/merchandise-product-rank?rank_type=3")

    # 当前前台/默认 profile 通常没有 browserContextId，不能用 Target.createTarget(ctx)
    # 打开；识别出来后可走默认上下文建标签，避免为它重复弹新窗口。
    active_prof = ""
    try:
        active_prof = str(_live_profile_name() or _running_profile() or "")
    except Exception:  # noqa: BLE001
        try:
            active_prof = str(_running_profile() or "")
        except Exception:  # noqa: BLE001
            active_prof = ""

    _emit(phase="map", profiles=names, total=len(names))
    ctx_by_prof = _context_map()
    missing = [n for n in names if n not in ctx_by_prof]
    open_errors: dict = {}
    opened: set = set()
    opened_new = False
    before_tids = {
        str(t.get("targetId") or "") for t in (_target_infos(page) or [])
        if str(t.get("type") or "") == "page"
    }

    def _open_once(name: str) -> bool:
        """每个 profile 每次准备最多发一次新窗口命令，避免重试时弹出一串空白窗口。"""
        if name in opened:
            return True
        try:
            ok = bool(_open_profile_window(name, url=target_url))
        except TypeError:
            ok = bool(_open_profile_window(name))
        except Exception as e:  # noqa: BLE001
            open_errors[name] = "打开 profile 窗口失败：" + str(e)[:120]
            return False
        if ok:
            opened.add(name)
        else:
            open_errors[name] = "无法启动该 profile 窗口"
        return ok

    # 关键顺序：**先**为已存在的 profile 窗口准备标签，**再**批量打开缺失 profile 的窗口。
    # Chrome 一旦再打开第二个 profile 窗口，先前 profile 的 browserContextId 会失效
    # （Target.createTarget 报 Failed to find browser context with id），所以不能先开窗口再建标签。
    cli_missing = [n for n in names if n not in ctx_by_prof and n != active_prof]
    ordered = [n for n in names if n not in cli_missing] + cli_missing
    missing_opened = False

    out: List[dict] = []
    created_any = False
    created_ids: List[str] = []
    targets_cache = None
    for i, name in enumerate(ordered, 1):
        info = {"profile": name, "ok": False, "tab_id": "",
                "action": "", "error": ""}
        if name in cli_missing:
            if not missing_opened:
                missing_opened = True
                for j, mname in enumerate(cli_missing, 1):
                    _emit(phase="open", profile=mname, index=j, total=len(cli_missing))
                    _open_once(mname)
                opened_new = bool(opened)
            if name in opened:
                info.update(ok=True, action="opened")
            else:
                info["error"] = open_errors.get(name) or "无法打开该 profile 窗口"
            out.append(info)
            continue
        _emit(phase="tab", profile=name, index=i, total=len(names))
        ctx = ctx_by_prof.get(name)
        if name == active_prof and not ctx:
            # 当前启动的首个 profile 若没有 browserContextId：在默认上下文（此时尚未打开
            # 其它 profile 窗口，默认上下文仍指向它）复用或新建标签，绝不再弹同 profile 新窗口。
            try:
                t_list = _target_infos(page) or []
                d_compass = next((
                    t for t in t_list
                    if str(t.get("type") or "") == "page"
                    and not t.get("browserContextId")
                    and COMPASS_HOST_MARK in str(t.get("url") or "").lower()
                ), None)
                if d_compass:
                    tid_existing = str(d_compass.get("targetId") or "")
                    info.update(ok=True, tab_id=tid_existing, action="reuse")
                    cur_url = str(d_compass.get("url") or "").lower()
                    if "merchandise-product-rank" not in cur_url:
                        try:
                            tab_old = page.get_tab(tid_existing)
                            if tab_old is not None:
                                tab_old.get(target_url, timeout=30000)
                                info["action"] = "reuse_navigated"
                        except Exception as e:  # noqa: BLE001
                            info["error"] = "复用默认 profile 罗盘标签失败：" + str(e)[:120]
                    out.append(info)
                    continue
                r = page.run_cdp("Target.createTarget", url=target_url) or {}
                tid_default = str((r or {}).get("targetId") or "")
                if tid_default:
                    info.update(ok=True, tab_id=tid_default, action="created")
                    created_any = True
                    created_ids.append(tid_default)
                    out.append(info)
                    continue
                info["error"] = "默认 profile 创建罗盘标签失败：CDP 未返回 targetId"
            except Exception as e:  # noqa: BLE001
                info["error"] = "默认 profile 创建罗盘标签失败：" + str(e)[:140]
            out.append(info)
            continue
        if not ctx:
            if name in opened:
                # 窗口已按目标榜单 URL 打开过（只是 CDP 上下文暂未映射到该 profile），
                # 后续 discover_shop_channels 会按标签实际内容识别；不再重复弹窗。
                info.update(ok=True, action="opened")
                out.append(info)
                continue
            info["error"] = open_errors.get(name) or "无法定位该 profile 的窗口（窗口未打开或 CDP 不可用）"
            out.append(info)
            continue
        try:
            if targets_cache is None:
                targets_cache = _target_infos(page)
            existing = None
            for t in targets_cache:
                if str(t.get("type") or "") != "page":
                    continue
                if str(t.get("browserContextId") or "") != str(ctx):
                    continue
                if COMPASS_HOST_MARK in str(t.get("url") or "").lower():
                    existing = t
                    break
            if existing:
                tid_existing = str(existing.get("targetId") or "")
                info.update(ok=True, tab_id=tid_existing, action="reuse")
                cur_url = str(existing.get("url") or "").lower()
                # 旧标签可能停在商品卡列表（历史遗留/旧任务），复用前先切到短视频榜额度探测页，
                # 避免停留在商品卡空列表页面造成“卡住”的观感。
                if "merchandise-product-rank" not in cur_url:
                    try:
                        tab_old = page.get_tab(tid_existing)
                        if tab_old is not None:
                            tab_old.get(target_url, timeout=30000)
                            info["action"] = "reuse_navigated"
                    except Exception as e:  # noqa: BLE001
                        info["error"] = "复用旧罗盘标签并导航到短视频榜失败：" + str(e)[:120]
                out.append(info)
                continue
            # 创建标签带重试：browserContextId 可能因窗口被关闭/重建而失效，重新定位后再建。
            # 注意：这里绝不重复调用 _open_profile_window，否则前端一对多 profile 时会弹出一串窗口。
            tid = ""
            last_err = ""
            for _attempt in range(3):
                ctx_try = ctx_by_prof.get(name)
                if not ctx_try:
                    time.sleep(1.2)
                    ctx_by_prof.update(_context_map())
                    ctx_try = ctx_by_prof.get(name)
                if not ctx_try:
                    last_err = "无法定位该 profile 的窗口（窗口未打开或 CDP 不可用）"
                    continue
                try:
                    r = page.run_cdp("Target.createTarget", url=target_url,
                                     browserContextId=str(ctx_try)) or {}
                    tid = str((r or {}).get("targetId") or "")
                    if tid:
                        # 重试后 ctx 可能已变化，后续等待阶段不依赖旧缓存
                        ctx_by_prof[name] = str(ctx_try)
                        break
                    last_err = "创建罗盘标签失败：CDP 未返回 targetId"
                except Exception as e:  # noqa: BLE001
                    last_err = (f"创建罗盘标签失败：{type(e).__name__}: {e}")[:160]
                    ctx_by_prof.pop(name, None)
                    time.sleep(1.2)
                    ctx_by_prof.update(_context_map())
            if not tid:
                if name in opened:
                    # 已为它按目标 URL 打开过窗口；即使上下文短暂失效也不再弹窗，
                    # 由发现阶段按窗口里的实际罗盘标签识别。
                    info.update(ok=True, action="opened")
                    out.append(info)
                    continue
                info["error"] = last_err or "创建罗盘标签失败"
                out.append(info)
                continue
            info.update(ok=True, tab_id=tid, action="created")
            created_any = True
            created_ids.append(tid)
        except Exception as e:  # noqa: BLE001
            info["error"] = "准备罗盘标签失败：" + str(e)[:140]
        out.append(info)
    # 等待新建标签真正加载到罗盘域名并 readyState=complete，再做身份识别；
    # 否则并发打开多个账号时页面还在导航，XHR 识别会失败并被误判为“没有已登录罗盘标签”。
    if created_any:
        pending = set(created_ids)
        load_deadline = time.time() + max(12.0, settle * 4)
        while pending and time.time() < load_deadline:
            time.sleep(0.5)
            for tid in list(pending):
                try:
                    tab_wait = page.get_tab(tid)
                    if tab_wait is None:
                        pending.discard(tid)
                        continue
                    st = str(tab_wait.run_js(
                        "return (location.href||'') + '|' + document.readyState",
                        timeout=3) or "")
                    href, _, ready = st.partition("|")
                    if ready == "complete" and COMPASS_HOST_MARK in href.lower():
                        pending.discard(tid)
                    elif ready == "complete" and href and "about:blank" not in href.lower() \
                            and COMPASS_HOST_MARK not in href.lower():
                        # 页面已跳到登录/其它域名，无需继续等；识别阶段会给出未登录原因
                        pending.discard(tid)
                except Exception:  # noqa: BLE001
                    continue
    if opened_new:
        # 通过新窗口直接打开榜单 URL 的 profile：等新标签真正进入罗盘域名再交给发现阶段。
        open_deadline = time.time() + max(
            10.0, min(20.0, settle * 3 + len(opened) * 1.5))
        while time.time() < open_deadline:
            time.sleep(0.5)
            try:
                infos = _target_infos(page) or []
            except Exception:  # noqa: BLE001
                infos = []
            for t in infos:
                if str(t.get("type") or "") != "page":
                    continue
                tid0 = str(t.get("targetId") or "")
                if not tid0 or tid0 in before_tids:
                    continue
                if COMPASS_HOST_MARK in str(t.get("url") or "").lower():
                    time.sleep(1.0)
                    break
            else:
                continue
            break
    if opened_new:
        # 为通过新窗口打开的 profile 补上目标 tab_id（否则调用方只能按标签内容猜）。
        try:
            after_t = _target_infos(page) or []
        except Exception:  # noqa: BLE001
            after_t = []
        new_compass = [
            t for t in after_t
            if str(t.get("type") or "") == "page"
            and str(t.get("targetId") or "") not in before_tids
        ]
        # 优先匹配罗盘页面；若跳到登录页也返回该新标签，便于调用方识别未登录并关闭释放内存
        new_compass.sort(
            key=lambda t: 0 if COMPASS_HOST_MARK in str(t.get("url") or "").lower() else 1)
        ctx_now = _context_map() if opened else {}
        for info in out:
            if info.get("action") != "opened" or info.get("tab_id"):
                continue
            prof = str(info.get("profile") or "")
            ctx = ctx_now.get(prof)
            pick = None
            if ctx:
                pick = next((t for t in new_compass
                             if str(t.get("browserContextId") or "") == str(ctx)), None)
            if pick is None and len(opened) == 1 and new_compass:
                pick = new_compass[0]
            if pick is not None:
                info["tab_id"] = str(pick.get("targetId") or "")
                info["opened_by_us"] = True
                new_compass = [t for t in new_compass if t is not pick]
    if (created_any or opened_new) and settle > 0:
        time.sleep(min(settle, 1.5))
    return out


def close_compass_tabs(session, tab_ids) -> List[str]:
    """关闭指定的标签页（用于清理本次并发下载临时打开的罗盘标签/窗口）。

    只关闭调用方明确传入的 tab_id，不碰其它标签；单标签关闭失败记录后忽略。
    """
    ids = [str(t) for t in (tab_ids or []) if str(t)]
    if not ids:
        return []
    try:
        page = session.page
    except Exception:  # noqa: BLE001
        return []
    closed: List[str] = []
    for tid in dict.fromkeys(ids):
        try:
            page.run_cdp("Target.closeTarget", targetId=tid)
            closed.append(tid)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.15)
    return closed


# ---------------------------------------------------------------------------
# 发现主入口
# ---------------------------------------------------------------------------
_PERMISSION_DENIED_MARKS = (
    "您当前没有权限查看",
    "没有权限查看商品卡排行",
    "无权限查看",
)


def _tab_permission_blocked(tab) -> str:
    """罗盘页面明确提示无权限查看榜单时返回原因（空串=未发现无权限提示）。

    只在罗盘标签已打开到榜单页时按页面真实文案判断，不消耗额度、不按 profile 名猜测。
    """
    try:
        txt = str(tab.run_js(
            "return document.body ? document.body.innerText.slice(0, 1500) : ''",
            timeout=5) or "")
    except Exception:  # noqa: BLE001
        return ""
    for mark in _PERMISSION_DENIED_MARKS:
        if mark in txt:
            return "罗盘页面提示无权限查看商品榜单，不参与本轮分片"
    return ""


QUOTA_API_PATH = "/compass_api/shop/common/competition/get_view_quota"


def _probe_remaining_by_quota_api(session, tab):
    """用该标签所属用户(profile)自己的登录态直接查罗盘额度接口。

    返回 (remaining, "quota_api")；接口失败/未返回剩余额度/只给了占位值返回 (None, "")。
    这是每个 Chrome 用户独立账号（即使同名/同 shop_id）自己的真实剩余额度，
    不依赖任何视频 ref，不会串用其它账号的 ref，也不会消耗视频预览额度。
    注意：只认 remaining_* 字段（或用 total-used 推算），不把含义不明的 quota/view_quota
    当剩余额度；9999 等占位/哨兵值按未知处理，避免额度池显示 9999。
    """
    from .compass_accounts import sanitize_preview_remaining
    try:
        j = session.fetch_json(QUOTA_API_PATH, method="GET", timeout=12000, tab=tab)
    except Exception as e:  # noqa: BLE001
        _LOG.info("额度 API 探测异常 err=%s", str(e).splitlines()[0][:120])
        return None, ""
    if not isinstance(j, dict):
        return None, ""
    data = j.get("data")
    if isinstance(data, dict):
        for k in ("remaining_cnt", "remaining_count", "remaining", "remain_cnt", "left_cnt",
                  "view_quota", "quota", "view_remaining"):
            if k not in data:
                continue
            raw = data.get(k)
            # 9999 等平台占位/哨兵值按未知处理；其余数值（含旧版可用的 view_quota/quota 字段）
            # 正常作为该用户自己的剩余额度返回，避免接口字段改名后全部误判为探测失败。
            v = sanitize_preview_remaining(raw)
            if v is not None:
                return v, "quota_api"
            if raw is not None:
                _LOG.info("额度 API 返回异常占位值 key=%s raw=%s，按未知处理", k, str(raw)[:80])
        # 兜底：接口只给总量/已用量时自行相减
        total = None
        used = None
        for k in ("total_cnt", "total_count", "total_quota", "total"):
            v = sanitize_preview_remaining(data.get(k))
            if v is not None:
                total = v
                break
        for k in ("used_cnt", "used_count", "used", "consume_cnt"):
            v = sanitize_preview_remaining(data.get(k))
            if v is not None:
                used = v
                break
        if total is not None and used is not None:
            v = sanitize_preview_remaining(max(0, total - used))
            if v is not None:
                return v, "quota_api"
    _LOG.info("额度 API 未返回剩余额度 st=%s msg=%s keys=%s",
              j.get("st"), str(j.get("msg") or "")[:100],
              ",".join(str(x) for x in list(data.keys())[:10]) if isinstance(data, dict) else "")
    return None, ""


def _probe_remaining_by_cached_ref(session, tab, shop_id):
    """真实接口探测店铺今日剩余额度，返回 (remaining, source)。

    1) 先调用罗盘额度接口 get_view_quota（按当前用户自己的登录态，独立不串号）；
    2) 接口不可用时再用该店铺当天已下载视频的 ref（当天同 ref 命中缓存，不扣次数）；
    3) 若该店铺当天没用过 ref，则依次用当天任意 ref、历史任意 ref 调
       entity_by_ref 实时取 remaining_cnt（可能消耗 1 次额度，但可保证每个
       已识别账号都经过接口实测，不靠旧台账猜 0）。
    """
    rem_api, src_api = _probe_remaining_by_quota_api(session, tab)
    if rem_api is not None:
        return rem_api, src_api
    try:
        from datetime import datetime

        from app import storage
        from app.workers_py.download_videos import ENTITY_API

        today0 = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        candidates = []
        if shop_id:
            ref = storage.latest_video_ref_by_shop(str(shop_id), today0)
            if ref:
                candidates.append((ref, "entity_ref"))
        ref = storage.latest_video_ref_any(today0)
        if ref and all(ref != x[0] for x in candidates):
            candidates.append((ref, "entity_ref_live"))
        ref = storage.latest_video_ref_any(0)
        if ref and all(ref != x[0] for x in candidates):
            candidates.append((ref, "entity_ref_live"))
        if not candidates:
            # 没有任何历史 ref 可用于接口实测（首次运行/空库）：交给下载接口首次实测，
            # 不能当成“额度为 0”，否则新环境永远无法开始第一次下载。
            return None, "no_ref"
        for ref, source in candidates:
            try:
                j = session.fetch_json(
                    ENTITY_API,
                    method="POST",
                    body={"ref": ref, "access_type": 1},
                    headers={
                        "content-type": "application/json",
                        "Accept": "application/json, text/plain, */*",
                        "x-e2e-platform": "compass",
                        "Agw-Js-Conv": "str",
                    },
                    timeout=20000,
                    tab=tab,
                )
            except Exception as e:  # noqa: BLE001
                _LOG.info("额度接口探测异常 shop=%s source=%s err=%s",
                          shop_id, source, str(e).splitlines()[0][:120])
                continue
            rem_raw = j.get("remaining_cnt") if isinstance(j, dict) else None
            from .compass_accounts import sanitize_preview_remaining
            rem = sanitize_preview_remaining(rem_raw)
            if rem is not None:
                return rem, source
            if isinstance(rem_raw, (int, float)):
                _LOG.info("额度接口返回异常占位值 shop=%s source=%s raw=%s，按未知处理",
                          shop_id, source, rem_raw)
            status = j.get("status") if isinstance(j, dict) else None
            _LOG.info("额度接口探测无 remaining shop=%s source=%s status=%s",
                      shop_id, source, status)
    except Exception as e:  # noqa: BLE001
        _LOG.info("额度接口探测失败 shop=%s err=%s", shop_id, str(e).splitlines()[0][:120])
    return None, ""


def _get_tab_retry(page, tab_id: str):
    """附加到指定标签；CDP 偶发卡顿时重试一次，仍失败抛出带类型的异常。"""
    last = None
    for attempt in range(2):
        try:
            return page.get_tab(str(tab_id))
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt == 0:
                time.sleep(0.8)
    raise last  # type: ignore[misc]


def _is_cdp_timeout_text(msg: str) -> bool:
    s = str(msg or "").lower()
    return any(k in s for k in ("timeout", "超时", "target.gettargets", "timed out"))


def _discover_shop_channels_once(session, read_remaining: bool = True,
                                 timeout_ms: int = 8000,
                                 preferred_tab_ids: Optional[List[str]] = None,
                                 profile_by_tab: Optional[dict] = None,
                                 only_tab_ids: Optional[List[str]] = None
                                 ) -> DiscoveryResult:
    """枚举罗盘标签，产出「已登录店铺通道」列表。

    只保留识别出店铺的标签；未登录/识别失败/非罗盘/同一用户多余标签都记录在
    ignored（含原因），不参与分片。同名或同 shop_id 的不同用户各自独立成通道。
    不抛异常（失败写 error）。

    preferred_tab_ids：准备阶段为各 profile 选定的标签，优先识别并跳过同一
    browserContext 里的旧/多余罗盘标签，避免对已失效旧标签逐个执行 JS 导致卡死。
    profile_by_tab：准备阶段已确定的 tab_id → profile 权威映射，优先于 CDP 反推。
    only_tab_ids：只检查这些标签（按需准备的单用户探测用，避免扫描其它窗口）。
    """
    res = DiscoveryResult()
    only_set = {str(x) for x in (only_tab_ids or []) if str(x)}
    prof_map = {str(k): str(v) for k, v in (profile_by_tab or {}).items()
                if str(k) and str(v)}
    try:
        targets = list_page_targets(session)
    except Exception as e:  # noqa: BLE001
        res.error = "枚举标签失败：" + str(e)[:160]
        return res
    if only_set:
        targets = [t for t in targets if str(t.get("tab_id") or "") in only_set]
    res.total_tabs = len(targets)
    if not targets:
        if only_set:
            res.error = "本次准备的罗盘标签已不可用（标签被关闭或 CDP 未枚举到）"
        else:
            res.error = "没有枚举到任何标签页（请先在 9223 浏览器里打开各店铺的罗盘页面）"
        return res

    pref_set = {str(x) for x in (preferred_tab_ids or []) if str(x)}
    pref_ctxs = {
        str(t.get("browserContextId") or "")
        for t in targets if str(t.get("tab_id") or "") in pref_set
    }
    if pref_set:
        targets = sorted(
            targets,
            key=lambda t: 0 if str(t.get("tab_id") or "") in pref_set else 1,
        )

    page = session.page
    # 标签 -> Chrome 用户(profile) 映射：优先使用准备阶段已知映射（权威），
    # 只有没有权威映射的标签才回退到 CDP browserContext 反推。
    ctx_to_prof: dict = {}
    default_prof = ""
    need_ctx_map = any(
        str(t.get("tab_id") or "") not in prof_map
        and str(t.get("browserContextId") or "")
        for t in targets
    )
    try:
        from .session_factory import _live_profile_name, _map_contexts
        if need_ctx_map:
            try:
                ctx_to_prof = {str(c): str(p) for c, p in (_map_contexts(page) or {}).items() if p}
            except Exception:  # noqa: BLE001
                ctx_to_prof = {}
        try:
            default_prof = str(_live_profile_name() or "") if (need_ctx_map or not prof_map) else ""
        except Exception:  # noqa: BLE001
            default_prof = ""
    except Exception:  # noqa: BLE001
        ctx_to_prof = {}
        default_prof = ""

    def _prof_of_target(t: dict) -> str:
        tid_map = str(t.get("tab_id") or "")
        if tid_map and tid_map in prof_map:
            return prof_map[tid_map]
        ctx = str(t.get("browserContextId") or "")
        if ctx and ctx in ctx_to_prof:
            return str(ctx_to_prof[ctx])
        if not ctx:
            return default_prof
        return ""

    # 第一阶段：逐个罗盘标签识别身份（并把「能读到额度」的标签也记下来）
    cands: List[dict] = []
    for t in targets:
        url = str(t.get("url") or "")
        tid_now = str(t.get("tab_id") or "")
        item = {"tab_id": tid_now, "url": url, "profile": _prof_of_target(t),
                "shop_id": None, "shop_name": None, "reason": ""}
        if COMPASS_HOST_MARK not in url.lower():
            item["reason"] = "非罗盘域名标签，不参与分片"
            res.ignored.append(item)
            continue
        if pref_set and tid_now not in pref_set:
            ctx_now = str(t.get("browserContextId") or "")
            if ctx_now in pref_ctxs:
                item["reason"] = "同一 profile 已有准备阶段选定的罗盘标签，旧/多余标签不参与分片"
                res.ignored.append(item)
                continue
        try:
            tab = _get_tab_retry(page, tid_now)
        except Exception as e:  # noqa: BLE001
            es = str(e)
            if _is_cdp_timeout_text(es):
                item["reason"] = "浏览器 CDP 无响应/超时，无法附加该标签：" + es[:100]
            else:
                item["reason"] = "无法附加到该标签：" + es[:100]
            res.ignored.append(item)
            continue

        ident = identify_tab_shop(tab, timeout_ms=timeout_ms)
        if not ident.get("ok") and "js运行环境" in str(ident.get("error") or ""):
            # 个别标签 JS 环境异常，刷新一次页面再确认，避免漏测某个已登录账号
            try:
                tab.refresh()
                time.sleep(2.0)
                ident = identify_tab_shop(tab, timeout_ms=timeout_ms)
            except Exception:  # noqa: BLE001
                pass
        if not ident.get("ok"):
            # 未登录罗盘/识别不到店铺的账号直接跳过，不计入错误摘要，也不参与下载分片
            why = ident.get("msg") or ident.get("error") or "未登录罗盘"
            _LOG.info("跳过未登录/未识别罗盘标签 profile=%s tab=%s why=%s",
                      item.get("profile") or "-", tid_now[:8], str(why)[:120])
            continue

        blocked = _tab_permission_blocked(tab)
        if blocked:
            item["shop_id"] = ident.get("shop_id")
            item["shop_name"] = ident.get("shop_name")
            item["reason"] = blocked
            res.ignored.append(item)
            continue

        # 身份键按用户(profile)登录态隔离；只有 profile 未知时按标签隔离。
        # 同名店铺/同一 shop_id 的不同用户也各自独立成通道，不能跳过判定。
        prof = _prof_of_target(t)
        key = ("profile:" + prof) if prof else ("tab:" + tid_now)
        cands.append({
            "key": key,
            "profile": prof,
            "ident": ident,
            "tab": tab,
            "tab_id": tid_now,
            "url": url,
            "remaining": _read_tab_remaining(tab) if read_remaining else None,
            "remaining_source": "page" if read_remaining else "",
        })

    # 第二阶段：同一用户(profile)内只保留一个标签；页面无额度文案时
    # 对每个已登录用户做真实接口探测（同名/同店也逐一实测，不跳过）。
    grouped: dict[str, List[dict]] = {}
    for c in cands:
        grouped.setdefault(c["key"], []).append(c)

    picked: dict[str, dict] = {}
    for key, group in grouped.items():
        chosen = group[0]
        for c in group:
            if c.get("remaining") is not None:
                chosen = c
                break
        if chosen.get("remaining") is None and read_remaining:
            # 每个已登录用户都做真实接口探测；首次失败稍等重试一次，仍失败则标记不可用。
            no_ref_seen = False
            for attempt in range(2):
                for c in group:
                    ident = c.get("ident") or {}
                    rem, src = _probe_remaining_by_cached_ref(
                        session, c.get("tab"), ident.get("shop_id"))
                    if rem is not None:
                        c["remaining"] = rem
                        c["remaining_source"] = src
                        chosen = c
                        break
                    if src == "no_ref":
                        no_ref_seen = True
                if chosen.get("remaining") is not None:
                    break
                if attempt == 0:
                    time.sleep(1.0)
            if chosen.get("remaining") is None and no_ref_seen:
                chosen["_probe_no_ref"] = True
        picked[key] = chosen

    for c in cands:
        if picked.get(c["key"]) is c:
            ident = c["ident"]
            ch = ShopChannel(
                shop_id=ident.get("shop_id"),
                shop_name=ident.get("shop_name"),
                profile=c.get("profile") or "",
                tab=c["tab"],
                tab_id=c["tab_id"],
                url=c["url"],
                remaining=c.get("remaining"),
                remaining_source=str(c.get("remaining_source") or ""),
            )
            if ch.remaining is not None and int(ch.remaining) <= 0:
                # 已登录但本用户额度用尽：保留通道信息，但不参与分片
                ch.usable = False
                src_txt = {"page": "页面", "quota_api": "接口", "entity_ref": "接口",
                           "entity_ref_live": "接口实测"}.get(
                    ch.remaining_source, "实时探测")
                ch.reason = f"{src_txt}显示今日剩余额度为 0，本通道不参与分片"
            elif read_remaining and ch.remaining is None:
                # 额度探测失败/接口返回占位值或暂无历史 ref 时，不能把已登录账号直接判死：
                # 保留通道由下载接口首次实测（拿到真实 remaining_cnt / 耗尽信号后再决定是否继续）。
                ch.usable = True
                if c.get("_probe_no_ref"):
                    ch.reason = "暂无历史额度记录，保留通道由下载接口首次实测"
                    _LOG.info("通道无历史 ref 可探测，保留通道由下载接口实测 user=%s shop=%s(%s)",
                              ch.profile or ch.tab_id[:8], ch.shop_name, ch.shop_id)
                else:
                    ch.reason = "额度暂未取到，保留通道由下载接口首次实测"
                    _LOG.info("通道额度未取到，保留通道由下载接口实测 user=%s shop=%s(%s)",
                              ch.profile or ch.tab_id[:8], ch.shop_name, ch.shop_id)
            res.channels.append(ch)
            continue
        keep = picked[c["key"]]
        ident = c["ident"]
        res.ignored.append({
            "tab_id": c["tab_id"], "url": c["url"], "profile": c.get("profile") or "",
            "shop_id": ident.get("shop_id"), "shop_name": ident.get("shop_name"),
            "reason": (f"与用户 {c.get('profile') or keep['tab_id'][:8]} 的罗盘标签重复，"
                       f"冗余标签不参与分片（保留标签 {keep['tab_id']}）"),
        })

    res.ok = bool(res.channels)
    if not res.ok and not res.error:
        res.error = "未找到任何已登录罗盘的标签（各 profile 请打开罗盘页面并保持登录）"
    return res


def discover_shop_channels(session, read_remaining: bool = True,
                           timeout_ms: int = 8000, retry_empty: bool = True,
                           preferred_tab_ids: Optional[List[str]] = None,
                           profile_by_tab: Optional[dict] = None,
                           only_tab_ids: Optional[List[str]] = None) -> DiscoveryResult:
    """发现罗盘下载通道；首轮一个都没识别到时稍等重试一次（页面仍在加载/跳转）。"""
    res = _discover_shop_channels_once(session, read_remaining=read_remaining,
                                       timeout_ms=timeout_ms,
                                       preferred_tab_ids=preferred_tab_ids,
                                       profile_by_tab=profile_by_tab,
                                       only_tab_ids=only_tab_ids)
    if retry_empty and not res.channels and not only_tab_ids:
        time.sleep(2.0)
        res2 = _discover_shop_channels_once(session, read_remaining=read_remaining,
                                            timeout_ms=timeout_ms,
                                            preferred_tab_ids=preferred_tab_ids,
                                            profile_by_tab=profile_by_tab,
                                            only_tab_ids=only_tab_ids)
        if res2.channels:
            return res2
    return res


def format_discovery(res: DiscoveryResult) -> str:
    """把发现结果拼成一句进度文案（下载通道数/剩余额度/被忽略标签及原因）。"""
    if not res.channels:
        msg = f"罗盘下载通道发现失败：{res.error or '无可用通道'}（共 {res.total_tabs} 个标签）"
        if res.ignored:
            ign = []
            for it in res.ignored:
                label = it.get("shop_name") or it.get("shop_id") or \
                    f"标签{(it.get('tab_id') or '')[:8]}"
                ign.append(f"{label}：{it.get('reason') or '忽略'}")
            msg += "；忽略标签：" + "；".join(ign)
        return msg
    parts = []
    for c in res.channels:
        rem = "未知" if c.remaining is None else str(c.remaining)
        who = c.profile or f"标签{c.tab_id[:8]}"
        shop = f"{c.shop_name or '未识别罗盘'}({c.shop_id or '-'})" if c.shop_id or c.shop_name \
            else "未识别店铺"
        tag = f"{who}·{shop}"
        parts.append(f"{tag} 剩余 {rem}" + ("" if c.usable else f"（{c.reason}）"))
    msg = f"罗盘下载通道 {len(res.channels)} 个（可用 {len(res.usable)}）：" + "；".join(parts)
    if res.ignored:
        ign = []
        for it in res.ignored:
            label = it.get("shop_name") or it.get("shop_id") or \
                f"标签{(it.get('tab_id') or '')[:8]}"
            ign.append(f"{label}：{it.get('reason') or '忽略'}")
        msg += f"。忽略标签 {len(res.ignored)} 个：" + "；".join(ign)
    return msg
