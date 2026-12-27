"""罗盘账号额度领域逻辑：profile 视图、切换计划、额度探测、陈旧身份清理。

聚合「profile → 店铺 → 额度 → 可切换性」规则，供 main.py 的额度接口与下载编排复用，
避免把账号池决策散落到路由层与页面 worker。

设计要点（见 spec/compass-account-failover/plan.md）：
- 额度按**用户(profile)登录态**独立记账，键统一走 compass_identity.identity_key()
  （profile:<profile>）；同名/同店铺的不同用户不合并，也不因同名跳过判定。
- 切换计划排除「未登录罗盘 / 当前 profile」，其余已登录用户按顺序逐一判定与实测。
- 额度探测读罗盘商品榜页的「今日剩余可预览视频数量」，**不打开详情页**、
  **不调用 entity_by_ref**，因此不消耗视频/详情额度；读不到返回 None（未知，不虚构 200）。
- 陈旧身份清理只作用于 data/ 内的 compass_identities.json 与 login_check_*.json，
  绝不触碰 Chrome profile 目录、Cookies、数据库或已下载视频。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from app import config, profile_scan, storage


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class CompassProfileView:
    """单个 profile 的罗盘身份 + 额度视图（非持久化）。"""

    profile: str
    display_name: str = ""
    compass_logged_in: bool = False
    shop_id: Optional[str] = None
    shop_name: Optional[str] = None
    quota_key: Optional[str] = None
    preview_remaining: Optional[int] = None
    quota_source: str = ""
    last_observed_at: Optional[int] = None
    switchable: bool = False
    switch_block_reason: str = ""
    # 该用户独立的额度键（= quota_key）；同名/同店铺的不同用户也各自独立。
    pool_key: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "profile": self.profile,
            "name": self.profile,
            "display_name": self.display_name or self.profile,
            "compass_logged_in": bool(self.compass_logged_in),
            "shop_id": self.shop_id,
            "shop_name": self.shop_name,
            "quota_key": self.quota_key,
            "pool_key": self.pool_key or self.quota_key,
            "preview_remaining": self.preview_remaining,
            # 旧前端兼容字段：详情页额度已移除，固定为 None（不虚构）。
            "detail_remaining": None,
            "quota_source": self.quota_source,
            "last_observed_at": self.last_observed_at,
            "switchable": bool(self.switchable),
            "switch_block_reason": self.switch_block_reason,
        }


@dataclass
class SwitchPlanItem:
    """切换计划中的一项（有序）。"""

    profile: str
    quota_key: Optional[str] = None
    order: int = 0
    reason_included: str = ""

    def to_dict(self) -> dict:
        return {
            "profile": self.profile,
            "quota_key": self.quota_key,
            "order": self.order,
            "reason_included": self.reason_included,
        }


@dataclass
class CleanupResult:
    """一次陈旧身份清理的结果。"""

    dry_run: bool = False
    removed_identity_keys: List[str] = field(default_factory=list)
    removed_files: List[str] = field(default_factory=list)
    kept_profiles: List[str] = field(default_factory=list)
    executed_at: int = 0
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "dry_run": bool(self.dry_run),
            "removed_identity_keys": list(self.removed_identity_keys),
            "removed_files": list(self.removed_files),
            "kept_profiles": list(self.kept_profiles),
            "executed_at": self.executed_at,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# 额度键 / 同池判定
# ---------------------------------------------------------------------------
def quota_key_for(profile: str, identities: Optional[dict] = None) -> Optional[str]:
    """返回某 profile 的额度键 profile:<profile>；未登录/未识别返回 None。

    按用户登录态独立判定与记账，绝不按店铺名或 shop_id 合并（同名/同店也可能登录态不同）。
    优先使用显式传入的 identities（便于纯逻辑测试），否则走 compass_identity 缓存。
    """
    ident = None
    if identities is not None:
        ident = identities.get(str(profile))
    else:
        # 统一走 compass_identity.identity_key()，与配额台账键保持一致
        try:
            from .compass_identity import identity_key as _identity_key
            return _identity_key(profile)
        except Exception:
            ident = None
    if not ident or not ident.get("ok"):
        return None
    return "profile:" + str(profile)


def same_quota_pool(a, b) -> bool:
    """两个 profile（或额度键）是否属于同一额度池。

    接受 CompassProfileView / SwitchPlanItem / str / dict（取 quota_key 或 pool_key）。
    """
    ka = _extract_key(a)
    kb = _extract_key(b)
    return bool(ka) and bool(kb) and ka == kb


def _extract_key(obj) -> Optional[str]:
    if obj is None:
        return None
    if isinstance(obj, str):
        return obj or None
    if isinstance(obj, dict):
        return obj.get("quota_key") or obj.get("pool_key")
    return getattr(obj, "quota_key", None) or getattr(obj, "pool_key", None)


def _quota_source(note: str) -> str:
    """从台账 note 推断额度来源：page（页面读取）/ api（接口返回）/ ledger（历史台账）。"""
    n = (note or "").lower()
    # 已实测但接口未返回实际额度（未知）
    if "source=unavailable" in n or "probe=failed" in n:
        return "unavailable"
    # 页面读取
    if "source=page" in n:
        return "page"
    # 接口/实测（download_shards、quota_api、entity_ref、实时刷新等）都归 api，不显示成 ledger
    if ("source=api" in n or "source=quota_api" in n or "source=entity" in n
            or "entity_ref" in n or "source=shards" in n or "live refresh" in n
            or "接口" in n):
        return "api"
    if "页面" in n:
        return "page"
    # 扫描记录但 note 未写明 source：至少不是历史台账
    if "trigger=scan" in n:
        return "api"
    return "ledger"


# ---------------------------------------------------------------------------
# T005 视图合并
# ---------------------------------------------------------------------------
def build_profile_views(profile_rows: Optional[List[dict]] = None,
                        identities: Optional[dict] = None,
                        quota_by_key: Optional[Dict[str, dict]] = None,
                        switch_current: Optional[str] = None) -> List[CompassProfileView]:
    """合并 Local State profile、罗盘身份缓存、额度台账，计算可切换性。

    参数（均可注入，便于纯逻辑测试；默认读真实数据源）：
    - profile_rows: [{name, display_name}]；默认 chrome_profiles.list_profiles()
    - identities  : {profile: {ok, shop_id, shop_name, ...}}；默认 compass_identity.load_map()
    - quota_by_key: {quota_key: {"preview_remaining",
                                 "preview_observed_at", "preview_note"}}；默认批量读 quota_ledger
    - switch_current: 当前 profile 名（用于标记它自身不可「切换到自己」）
    """
    if profile_rows is None:
        try:
            from app import chrome_profiles as profiles
            profile_rows = profiles.list_profiles()
        except Exception:
            profile_rows = []
    auto_identities = identities is None
    if identities is None:
        try:
            from .compass_identity import load_map
            identities = load_map()
        except Exception:
            identities = {}
    identities = dict(identities or {})
    # 最近一次真实扫描若明确未登录，且扫描时间不早于身份缓存时间：覆盖旧缓存，
    # 绝不把未登录用户继续显示为已登录或展示旧额度。
    if auto_identities:
        try:
            rep = profile_scan.load_report() or {}
            from datetime import datetime as _dt
            for r in rep.get("profiles") or []:
                if not isinstance(r, dict):
                    continue
                nm = str(r.get("profile") or "")
                if not nm or bool((r.get("compass") or {}).get("ok")):
                    continue
                ident = identities.get(nm) or {}
                if not ident.get("ok"):
                    continue
                scan_ts = 0
                try:
                    raw = str(r.get("scanned_at") or rep.get("scanned_at") or "")
                    if raw:
                        scan_ts = int(_dt.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
                except Exception:
                    scan_ts = 0
                checked = int(ident.get("checked_at") or 0)
                if scan_ts and scan_ts >= checked:
                    identities[nm] = {"ok": False, "shop_id": None,
                                      "shop_name": None, "user_id": None}
        except Exception:
            pass

    # 先算每行额度键，再批量取台账（避免 N+1）
    keys: List[str] = []
    row_keys: List[Optional[str]] = []
    for row in profile_rows or []:
        name = str(row.get("name") or row.get("profile") or "")
        qk = quota_key_for(name, identities)
        row_keys.append(qk)
        if qk:
            keys.append(qk)

    if quota_by_key is None:
        quota_by_key = {}
        try:
            from datetime import datetime
            today0 = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
            prev = storage.latest_quota_many(keys, kind="preview")
            for k in prev.keys():
                p = prev.get(k) or {}
                obs = p.get("observed_at")
                # 罗盘额度每日重置：昨天及更早的台账不能当作今日剩余展示，等实时探测/下载后更新
                if obs is not None and int(obs) < today0:
                    continue
                quota_by_key[k] = {
                    "preview_remaining": p.get("remaining"),
                    "preview_observed_at": obs,
                    "preview_note": p.get("note", ""),
                }
        except Exception:
            quota_by_key = {}

    views: List[CompassProfileView] = []
    for row, qk in zip(profile_rows or [], row_keys):
        name = str(row.get("name") or row.get("profile") or "")
        ident = identities.get(name) or {}
        logged_in = bool(ident.get("ok")) and bool(qk)
        q = quota_by_key.get(qk) if qk else {}
        q = q or {}
        # 最近一次观测时间/来源
        last_at = q.get("preview_observed_at")
        note_raw = str(q.get("preview_note") or "")
        source = _quota_source(note_raw) if last_at is not None else ""
        # 真实观测值原样展示；9999 等占位值与未登录账号不展示为额度数字。
        remaining = sanitize_preview_remaining(q.get("preview_remaining"))
        if not ident.get("ok"):
            remaining = None

        block = ""
        switchable = True
        if not ident.get("ok"):
            block = "未登录罗盘或未识别店铺"
            switchable = False
        elif not qk:
            block = "未识别店铺（无法归属额度）"
            switchable = False
        elif remaining is not None and remaining <= 0:
            block = "页面显示剩余额度为 0"
            switchable = False
        elif switch_current and name == switch_current:
            block = "当前正在使用的 profile"
            switchable = False

        views.append(CompassProfileView(
            profile=name,
            display_name=str(row.get("display_name") or name),
            compass_logged_in=logged_in,
            shop_id=(str(ident.get("shop_id")) if ident.get("shop_id") not in (None, "") else None),
            shop_name=(str(ident.get("shop_name")) if ident.get("shop_name") not in (None, "") else None),
            quota_key=qk,
            preview_remaining=remaining,
            quota_source=source,
            last_observed_at=last_at,
            switchable=switchable,
            switch_block_reason=block,
            pool_key=qk,
        ))
    return views


# ---------------------------------------------------------------------------
# T006 切换计划
# ---------------------------------------------------------------------------
def build_switch_plan(current_profile: Optional[str],
                      views: List[CompassProfileView],
                      switch_order: Optional[List[str]] = None) -> List[SwitchPlanItem]:
    """生成切换计划：排除未登录/无店铺/当前 profile。

    每个已登录用户按自己的登录态独立判定，不因店铺名或 shop_id 相同而跳过；
    按 switch_order 或视图顺序排列。
    """
    switch_order = switch_order if switch_order is not None else getattr(config, "SWITCH_ORDER", [])
    order_index = {str(n): i for i, n in enumerate(switch_order or [])}

    current_key = None
    if current_profile:
        for v in views:
            if v.profile == current_profile:
                current_key = v.quota_key
                break

    seen_keys: set = set()
    if current_key:
        seen_keys.add(current_key)

    selected: List[CompassProfileView] = []
    for v in views:
        if not v.compass_logged_in or not v.quota_key:
            continue
        if current_profile and v.profile == current_profile:
            continue
        if v.quota_key in seen_keys:
            continue
        seen_keys.add(v.quota_key)
        selected.append(v)

    # 排序：配置了 switch_order 的按其顺序在前，其余保持原顺序
    def sort_key(v: CompassProfileView):
        idx = order_index.get(v.profile)
        return (0, idx, 0) if idx is not None else (1, 0, views.index(v))

    selected.sort(key=sort_key)
    return [
        SwitchPlanItem(profile=v.profile, quota_key=v.quota_key, order=i,
                       reason_included="已登录罗盘的用户（按登录态独立判定）")
        for i, v in enumerate(selected)
    ]


# ---------------------------------------------------------------------------
# T007 / T027 额度探测（读商品榜页，不扣额度）
# ---------------------------------------------------------------------------
# 兼容多种文案与全角/半角冒号、空格：
#   今日剩余可预览视频数量：198
#   今日剩余可预览视频数量: 198
#   剩余可预览视频数量　１９８
_PREVIEW_PATTERNS = [
    re.compile(r"今日剩余可预览视频数量\s*[:：]?\s*([0-9]+)"),
    re.compile(r"剩余可预览视频数量\s*[:：]?\s*([0-9]+)"),
    re.compile(r"可预览视频数量\s*[:：]?\s*([0-9]+)"),
    re.compile(r"剩余视频数量\s*[:：]?\s*([0-9]+)"),
]


# 9999 是罗盘前端/接口的占位哨兵值，不是真实剩余额度；遇到时按未知处理并继续真实接口探测。
QUOTA_SENTINEL_MIN = 9999


def sanitize_preview_remaining(value) -> Optional[int]:
    """规范化视频地址余量：真实返回值原样使用（0 也有效），9999 等占位值按未知返回 None。

    不对通过的数值做加减/改写；仅拒绝无法解析、负数以及平台占位值。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            v = int(value)
        elif isinstance(value, str):
            s = value.strip().replace(",", "").translate(
                str.maketrans("０１２３４５６７８９", "0123456789"))
            if not s.isdigit():
                return None
            v = int(s)
        else:
            return None
    except (TypeError, ValueError):
        return None
    if v < 0 or v >= QUOTA_SENTINEL_MIN:
        return None
    return v


def parse_preview_remaining(text: str) -> Optional[int]:
    """从页面文本解析「今日剩余可预览视频数量」；解析不到或只看到占位值（9999）返回 None。"""
    if not text:
        return None
    # 全角数字 → 半角
    norm = str(text).translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    for pat in _PREVIEW_PATTERNS:
        m = pat.search(norm)
        if m:
            try:
                v = sanitize_preview_remaining(m.group(1))
            except (TypeError, ValueError):
                v = None
            if v is not None:
                return v
            continue
    return None


def read_preview_remaining(session) -> Optional[int]:
    """打开罗盘商品榜页读取今日剩余可预览视频数量。

    - 只打开榜单页（config.COMPASS_QUOTA_PROBE_URL），**不打开详情页**、
      **不调用 entity_by_ref**，因此不消耗视频/详情额度。
    - 页面未展示余量、导航失败、解析失败 → 返回 None（未知，不虚构 200）。
    """
    if session is None:
        return None
    url = getattr(config, "COMPASS_QUOTA_PROBE_URL", None) or getattr(
        config, "COMPASS_PRODUCT_LIST_URL", "")
    try:
        session.goto(url, timeout=60000)
        # 等待前端渲染出余量文案（轮询若干次，尽量读到）
        deadline = time.time() + 12
        text = ""
        while time.time() < deadline:
            try:
                text = session.text() or ""
            except Exception:
                text = ""
            if parse_preview_remaining(text) is not None:
                return parse_preview_remaining(text)
            time.sleep(1.0)
        return parse_preview_remaining(text)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# T008 陈旧身份清理
# ---------------------------------------------------------------------------
def _profile_name_set(profile_names: Optional[List[str]]) -> set:
    if profile_names is not None:
        return {str(x) for x in profile_names if x}
    try:
        from app import chrome_profiles as profiles
        return {str(p.get("name")) for p in profiles.list_profiles() if p.get("name")}
    except Exception:
        return set()


def cleanup_stale_identities(dry_run: bool = False,
                             data_dir: Optional[Path] = None,
                             profile_names: Optional[List[str]] = None) -> CleanupResult:
    """删除无对应 profile 的身份键与孤儿 login_check 文件。

    安全边界：
    - 只处理 data_dir（默认 config.DATA_DIR）下的 compass_identities.json 与 login_check_*.json；
    - 不删除 Chrome profile 目录、Cookies、数据库、已下载视频；
    - dry_run=True 时只返回将要删除的清单，不落盘。
    返回 CleanupResult（removed_identity_keys / removed_files / kept_profiles）。
    """
    import json as _json

    base = Path(data_dir) if data_dir is not None else Path(config.DATA_DIR)
    result = CleanupResult(dry_run=bool(dry_run), executed_at=int(time.time()))
    names = _profile_name_set(profile_names)
    names_lower = {str(n).lower() for n in names}
    result.kept_profiles = sorted(names)

    # 1) compass_identities.json：删除不在 Local State 的键
    ident_file = base / "compass_identities.json"
    if ident_file.exists():
        try:
            raw = _json.loads(ident_file.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            result.error = "读取 compass_identities.json 失败：" + str(e)[:120]
            raw = None
        if isinstance(raw, dict):
            keep = {}
            removed = []
            for k, v in raw.items():
                if str(k).lower() in names_lower:
                    keep[k] = v
                else:
                    removed.append(str(k))
            result.removed_identity_keys = sorted(removed)
            if removed and not dry_run:
                try:
                    ident_file.write_text(
                        _json.dumps(keep, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception as e:  # noqa: BLE001
                    result.error = "写入 compass_identities.json 失败：" + str(e)[:120]

    # 2) login_check_<profile>.json：删除无对应 profile 的孤儿文件
    if base.is_dir():
        for fp in base.glob("login_check_*.json"):
            fname = fp.name
            if not fname.startswith("login_check_") or not fname.endswith(".json"):
                continue
            prof = fname[len("login_check_"):-len(".json")]
            if prof.lower() in names_lower:
                continue
            result.removed_files.append(str(fp))
            if not dry_run:
                try:
                    fp.unlink()
                except Exception as e:  # noqa: BLE001
                    result.error = (result.error + "；" if result.error else "") + \
                        "删除文件失败：" + str(e)[:120]

    result.removed_identity_keys = sorted(result.removed_identity_keys)
    result.removed_files = sorted(result.removed_files)
    return result


# ---------------------------------------------------------------------------
# T018 下载编排纯逻辑辅助（无浏览器，便于单测）
# ---------------------------------------------------------------------------
def products_to_process(all_pids: List[str], done_pids) -> List[str]:
    """从全部商品中剔除已完成商品，返回需要处理的商品（保持原顺序）。"""
    done = {str(p) for p in (done_pids or [])}
    out: List[str] = []
    for p in all_pids or []:
        sp = str(p)
        if sp and sp not in done:
            out.append(sp)
    return out


def collect_done_product_ids(results) -> set:
    """从下载结果中取「成功且非部分完成」的商品 ID。"""
    out = set()
    for r in results or []:
        if r.get("status") == "done" and not r.get("partial"):
            out.add(str(r.get("product_id")))
    return out


def collect_retry_product_ids(results) -> List[str]:
    """从下载结果中取需要下一账号重试的商品（额度跳过/失败/详情上限/部分完成）。"""
    out: List[str] = []
    seen = set()
    for r in results or []:
        pid = str(r.get("product_id"))
        if not pid or pid in seen:
            continue
        if r.get("status") in ("skipped", "failed", "pending") or r.get("partial"):
            seen.add(pid)
            out.append(pid)
    return out


def remaining_video_budget(max_videos: int, already_done: int) -> int:
    """跨账号累计后剩余的全局视频上限。"""
    return max(0, int(max_videos or 0) - int(already_done or 0))


def pending_after_round(pending: List[str], cumulative_counts: Dict[str, int],
                        per_product: int, retry_ids=None) -> List[str]:
    """一轮下载结束后仍需带入**下一个罗盘账号**继续下载的目标。

    - `pending` 项可以是商品ID字符串，也可以是 (子账号, 商品) 目标 dict（原样返回）。
    - `cumulative_counts` 键优先用 "advertiser_id|product_id"，缺失回退商品ID。
    - per_product > 0：**累计已下载 < 目标数 → 必须继续下一个账号**。
      不论本轮结果是额度跳过、失败、无数据还是榜单耗尽未达标——只要未达标就续跑，
      直到达标或全部账号用尽（不同店铺榜单对同一商品可见的视频集合不同，
      下一个账号很可能补足）。
    - per_product = 0（不限，无目标数）：沿用 retry 口径（额度跳过/失败/部分完成）。
    """
    try:
        per = int(per_product or 0)
    except (TypeError, ValueError):
        per = 0
    retry = {str(x) for x in (retry_ids or []) if str(x)}
    counts = cumulative_counts or {}
    out: List[str] = []
    for item in pending or []:
        if isinstance(item, dict):
            sp = str(item.get("product_id") or "")
            key = f"{str(item.get('advertiser_id') or '')}|{sp}"
        else:
            sp = str(item or "")
            key = sp
        if not sp:
            continue
        if per > 0:
            try:
                done = int(counts.get(key, counts.get(sp, 0)) or 0)
            except (TypeError, ValueError):
                done = 0
            if done < per:
                out.append(item)
        elif sp in retry:
            out.append(item)
    return out
