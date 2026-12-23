"""按登录会话自动解析 ebpid（组织 ID），替代硬编码。

来源（实测 2026-12-11）：打开 `https://business.oceanengine.com/org-select`（已登录会落到
组织选择页），调用 `/api/ebp/ebp_info/get_root_ebp` 返回该用户所属组织列表，每项含
`rootId`（= ebpid）、`rootName`、`roleName` 等。

- 只有一个组织：直接用其 rootId。
- 多个组织：若 config.EBP_ROOT_NAME 指定了组织名则按名匹配，否则取第一个。
- 解析失败：回退 config.DEFAULT_EBPID（保底，不阻塞）。
- 结果按会话端口缓存（同账号复用），可 clear 强制刷新。
"""
from __future__ import annotations

from app import config

_cache: dict[int, str] = {}
_orgs_cache: dict[int, list[dict]] = {}


def list_ebps(session, force: bool = False) -> list[dict]:
    """返回当前登录用户名下的全部组织（主体）：[{rootId, rootName, roleName}]。

    来源 `/api/ebp/ebp_info/get_root_ebp`。失败返回 []（调用方回退单一 ebpid）。
    结果按会话端口缓存。
    """
    key = int(getattr(session, "port", 0) or 0)
    if not force and key in _orgs_cache:
        return _orgs_cache[key]
    orgs: list[dict] = []
    try:
        session.goto("https://business.oceanengine.com/org-select", timeout=60000)
        j = session.fetch_json("/api/ebp/ebp_info/get_root_ebp", timeout=20000)
        data = j.get("data") or [] if isinstance(j, dict) else []
        for x in data:
            rid = str(x.get("rootId") or "")
            if not rid:
                continue
            orgs.append({
                "rootId": rid,
                "rootName": str(x.get("rootName") or ""),
                "roleName": str(x.get("roleName") or x.get("role") or ""),
            })
    except Exception:
        orgs = []
    if orgs:
        _orgs_cache[key] = orgs
    return orgs


def resolve_ebpid(session, force: bool = False) -> str:
    key = int(getattr(session, "port", 0) or 0)
    if not force and key in _cache:
        return _cache[key]

    ebpid = ""
    try:
        orgs = list_ebps(session, force=force)
        want = getattr(config, "EBP_ROOT_NAME", None)
        pick = None
        if want:
            pick = next((x for x in orgs if str(x.get("rootName")) == str(want)), None)
        if pick is None and orgs:
            pick = orgs[0]
        if isinstance(pick, dict):
            ebpid = str(pick.get("rootId") or "")
    except Exception:
        ebpid = ""

    if not ebpid:
        ebpid = str(getattr(config, "DEFAULT_EBPID", "") or "")
    if ebpid:
        _cache[key] = ebpid
    return ebpid


def clear_cache(port: int | None = None) -> None:
    if port is None:
        _cache.clear()
        _orgs_cache.clear()
    else:
        _cache.pop(int(port), None)
        _orgs_cache.pop(int(port), None)
