"""读取 ebp「账户信息」：主体（组织）下的全部广告户。

两条数据源：
1) **接口分页**（优先）：`POST /api/ebp/promotion/ecp/get_roi2_account_list?ebpid=`
   —— 带 offset/limit，翻到最后一页，保证拿到**全部账号**，同时返回净成交/消耗等指标。
2) **页面解析**（兜底）：`https://business.oceanengine.com/ebp/manage/account?ebpid=<ebpid>&appKey=80`
   表格列「账户信息 / 所属组织 / 账户主体 / 操作」，只读当前页。

接口失败或权限不足时自动回退页面解析。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone

ACCOUNT_URL_TMPL = "https://business.oceanengine.com/ebp/manage/account?ebpid={ebpid}&appKey=80"
ACCOUNT_LIST_API = "/api/ebp/promotion/ecp/get_roi2_account_list?ebpid={ebpid}"
ACCOUNT_REFER = "ebp,7460465270428123145,7471055054527807526,ebp_promotion_ecp_roi2_product_account"

_ID_RE = re.compile(r"ID[：:\s]*(\d{10,20})")
_CST = timezone(timedelta(hours=8))


def _day_range(date_str: str | None) -> tuple[str, str]:
    """业务日（东八区）→ [00:00, 次日 00:00) 秒级时间戳字符串。"""
    if date_str:
        y, m, d = (int(x) for x in date_str.split("-"))
        start = datetime(y, m, d, 0, 0, 0, tzinfo=_CST)
    else:
        start = datetime.now(_CST).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return str(int(start.timestamp())), str(int(end.timestamp()))


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def list_org_accounts_api(session, ebpid: str, biz_date: str | None = None,
                          page_limit: int = 100, max_pages: int = 50,
                          account_type: int = 80) -> list[dict]:
    """接口分页枚举组织下全部广告户（含净成交/消耗指标）。失败返回 []。"""
    ebpid = str(ebpid or "").strip()
    if not ebpid:
        return []
    start_ts, end_ts = _day_range(biz_date)
    body_base = {
        "startTime": start_ts,
        "endTime": end_ts,
        "cascadeMetrics": ["advertiser_name", "advertiser_id"],
        "fields": [
            "stat_cost_for_roi2",
            "total_pay_order_count_for_roi2",
            "total_order_settle_count_for_roi2_1h",
        ],
        "orderField": "total_pay_order_count_for_roi2",
        "orderType": 1,
        "accountType": account_type,
        "filter": {"pricingCategory": [2], "campaign": {"marketingGoal": ["1"]},
                   "advertiser": {}},
        "refer": ACCOUNT_REFER,
    }
    out: list[dict] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        body = dict(body_base)
        body["offset"] = page
        body["limit"] = page_limit
        try:
            j = session.fetch_json(
                ACCOUNT_LIST_API.format(ebpid=ebpid),
                method="POST",
                body=body,
                headers={"content-type": "application/json"},
                timeout=30000,
            )
        except Exception:
            return out
        if not isinstance(j, dict) or j.get("code") != 0:
            return out
        lst = (j.get("data") or {}).get("list") or []
        for it in lst:
            aid = str(it.get("advertiser_id") or "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            m = it.get("metrics") or {}
            out.append({
                "name": it.get("advertiser_name") or aid,
                "advertiser_id": aid,
                "subject": "",
                "net_orders": int(_num(m.get("total_order_settle_count_for_roi2_1h"))),
                "orders": int(_num(m.get("total_pay_order_count_for_roi2"))),
                "cost": _num(m.get("stat_cost_for_roi2")),
                "source": "account_api",
            })
        if not lst or len(lst) < page_limit:
            break
    return out


def _list_org_accounts_dom(session, ebpid: str, settle: float = 3.5, tab=None) -> list[dict]:
    """页面解析当前页账户表（兜底，不分页）。"""
    ebpid = str(ebpid or "").strip()
    if not ebpid:
        return []
    own_tab = tab is None
    try:
        if tab is None:
            tab = session.new_tab() if hasattr(session, "new_tab") else session.page.new_tab()
        tab.get(ACCOUNT_URL_TMPL.format(ebpid=ebpid), timeout=60)
        time.sleep(settle)
        rows = tab.run_js(
            "return [...document.querySelectorAll('tr')].map(function(tr){"
            "return (tr.innerText||'').replace(/\\s+/g,' ').trim();})"
            ".filter(function(t){return t && t.indexOf('ID')>=0;});"
        ) or []
    except Exception:
        return []
    finally:
        if own_tab and tab is not None:
            try:
                tab.close()
            except Exception:
                pass

    out: list[dict] = []
    seen: set[str] = set()
    for text in rows:
        m = _ID_RE.search(text)
        if not m:
            continue
        aid = m.group(1)
        if aid in seen:
            continue
        seen.add(aid)
        name = text[:m.start()].strip(" -|") or aid
        tail = text[m.end():]
        parts = [p.strip(" -|") for p in tail.split(" - ") if p.strip(" -|")]
        subject = parts[-1] if parts else ""
        for stop in ("绑定", "访问", "解绑", "查看详情"):
            subject = subject.replace(stop, "").strip()
        out.append({"name": name, "advertiser_id": aid, "subject": subject,
                    "source": "dom"})
    return out


def list_org_accounts(session, ebpid: str, settle: float = 3.5, tab=None,
                      biz_date: str | None = None) -> list[dict]:
    """组织下**全部**广告户：接口分页优先，页面解析兜底并补 subject。

    biz_date：指标日期（净成交等）；为空时用今天。
    """
    api_rows = list_org_accounts_api(session, ebpid, biz_date=biz_date)
    dom_rows = _list_org_accounts_dom(session, ebpid, settle=settle, tab=tab)
    if not api_rows and not dom_rows:
        return []

    by_id: dict[str, dict] = {}
    for r in dom_rows:
        by_id[r["advertiser_id"]] = dict(r)
    api_ids: list[str] = []
    for r in api_rows:
        aid = r["advertiser_id"]
        api_ids.append(aid)
        base = dict(by_id.get(aid) or {})
        base.update({k: v for k, v in r.items() if v not in ("", None)})
        if not base.get("subject"):
            base["subject"] = (by_id.get(aid) or {}).get("subject", "")
        by_id[aid] = base

    order = api_ids + [r["advertiser_id"] for r in dom_rows
                       if r["advertiser_id"] not in set(api_ids)]
    return [by_id[a] for a in order if a in by_id]
