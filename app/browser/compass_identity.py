"""解析罗盘「当前登录主体（店铺）」，用于额度归属。

背景：罗盘额度（视频地址 ~200/天）是**按登录店铺**计算的，
不是按 Chrome profile 计算的。同一个 profile 换登不同店铺时，额度必须跟着店铺走。

实现（2026-12-11 实测）：
- 打开罗盘页面时，站点自身会发起
    GET /ecomauth/loginv1/get_login_info?login_strategy=compass&need_fake_mark=true
    GET /ecomauth/loginv1/get_account_info?login_source=compass
  其中 get_account_info 返回 {account_id, account_name, uid, ...}（实测：98998090 / 山创优选）。
- 这些接口需要站点自己的鉴权上下文，页面内直调 XHR 可能返回 10001「账户未登录」；
  因此优先**监听站点自己的请求**读取响应，拿不到时再退回直调。
- 识别结果按会话端口缓存 10 分钟，并持久化「profile -> 最近识别主体」到
  data/compass_identities.json，供额度接口/前端展示。
"""
from __future__ import annotations

import json
import time

from app import config

_CACHE_TTL = 600  # 秒
_cache: dict[int, dict] = {}
_IDENTITY_FILE = config.DATA_DIR / "compass_identities.json"

LOGIN_INFO_PATH = (
    "/ecomauth/loginv1/get_login_info?login_strategy=compass&need_fake_mark=true"
)
ACCOUNT_INFO_PATH = "/ecomauth/loginv1/get_account_info?login_source=compass"
_LISTEN_TARGETS = ["get_login_info", "get_account_info"]


def _as_json(body):
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, str)):
        try:
            return json.loads(body)
        except Exception:
            return None
    return None


def _identity_from_packets(packets) -> dict:
    """从监听到的站点请求里提取店铺身份。"""
    acc: dict = {}
    info: dict = {}
    for p in packets:
        req = getattr(p, "request", None)
        url = getattr(req, "url", "") or ""
        rsp = getattr(p, "response", None)
        body = None
        try:
            body = rsp.body
        except Exception:
            pass
        j = _as_json(body)
        if not isinstance(j, dict):
            continue
        data = j.get("data") or {}
        if "get_account_info" in url:
            acc = data if isinstance(data, dict) else {}
        elif "get_login_info" in url:
            info = data if isinstance(data, dict) else {}

    name = acc.get("account_name")
    shop_id = acc.get("account_id")
    uid = acc.get("uid")
    if not shop_id and isinstance(info, dict):
        shop_id = info.get("account_id")
        extra = info.get("extra") or {}
        raw = extra.get("CompassAccountInfo") if isinstance(extra, dict) else None
        if raw:
            try:
                ci = json.loads(raw)
                shop_id = shop_id or ci.get("minor_id") or ci.get("major_id")
            except Exception:
                pass
    return {
        "ok": bool(name or shop_id),
        "shop_id": str(shop_id) if shop_id not in (None, "") else None,
        "shop_name": str(name) if name not in (None, "") else None,
        "user_id": str(uid) if uid not in (None, "") else None,
    }


def _pick(obj, keys: tuple[str, ...]):
    """在 dict（含一层子 dict）里按候选键取值（直调兜底用）。"""
    if not isinstance(obj, dict):
        return None
    for k in keys:
        v = obj.get(k)
        if v not in (None, "", 0):
            return v
    for v in obj.values():
        if isinstance(v, dict):
            got = _pick(v, keys)
            if got not in (None, ""):
                return got
    return None


def resolve_compass_identity(session, force: bool = False) -> dict:
    """打开罗盘并解析当前登录店铺；失败返回 ok=False（不抛异常）。"""
    port = int(getattr(session, "port", 0) or 0)
    now = time.time()
    if (not force and port in _cache
            and now - _cache[port]["ts"] < _CACHE_TTL
            and _cache[port]["value"].get("ok")):
        return _cache[port]["value"]

    val = {"ok": False, "shop_id": None, "shop_name": None, "user_id": None}
    try:
        tab = session.tab
        tab.listen.start(_LISTEN_TARGETS)
        packets = []
        try:
            tab.get(config.COMPASS_PRODUCT_LIST_URL)
            deadline = time.time() + 15
            while time.time() < deadline and len(packets) < 2:
                p = tab.listen.wait(count=1, timeout=3, raise_err=False)
                if not p:
                    continue
                packets.extend(p if isinstance(p, list) else [p])
        finally:
            try:
                tab.listen.stop()
            except Exception:
                pass

        ident = _identity_from_packets(packets)
        if ident.get("ok"):
            val = ident
        else:
            # 兜底：页面内直调（部分环境可直接返回；失败则保留 ok=False）
            j = session.fetch_json(LOGIN_INFO_PATH, timeout=20000)
            data = j.get("data") if isinstance(j, dict) else None
            sid = _pick(data, ("shop_id", "shopId", "account_id", "accountId"))
            name = _pick(data, ("shop_name", "shopName", "account_name", "accountName"))
            if sid or name:
                val.update(ok=True,
                           shop_id=str(sid) if sid not in (None, "") else None,
                           shop_name=str(name) if name not in (None, "") else None)
            else:
                val["code"] = j.get("code") if isinstance(j, dict) else None
                val["msg"] = j.get("msg") if isinstance(j, dict) else None
    except Exception as e:  # noqa: BLE001
        val["error"] = str(e)[:160]

    _cache[port] = {"ts": now, "value": val}
    return val


# ---------------------------------------------------------------------------
# 持久化：profile/account -> 最近识别到的主体
# ---------------------------------------------------------------------------

def load_map() -> dict:
    try:
        return json.loads(_IDENTITY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_identity(account: str, ident: dict) -> None:
    if not account:
        return
    m = load_map()
    m[str(account)] = {**ident, "checked_at": int(time.time())}
    try:
        _IDENTITY_FILE.write_text(
            json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def get_identity(account: str) -> dict | None:
    return load_map().get(str(account)) if account else None


def identity_key(account: str) -> str | None:
    """额度台账使用的账号键：优先真实店铺，其次店铺名；未识别返回 None。"""
    ident = get_identity(account)
    if not ident or not ident.get("ok"):
        return None
    if ident.get("shop_id"):
        return "shop:" + str(ident["shop_id"])
    if ident.get("shop_name"):
        return "shopname:" + str(ident["shop_name"])
    return None


def clear_cache(port: int | None = None) -> None:
    if port is None:
        _cache.clear()
    else:
        _cache.pop(int(port), None)
