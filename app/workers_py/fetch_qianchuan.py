"""千川取数 worker（Python + DrissionPage 版）。

对照 app/workers/fetch_qianchuan.mjs 逐行迁移：
  1) 打开千川工作台并等待页面加载
  2) 校验登录（/api/ebp/ebp_info/get_global_info）
  3) 分页拉取出单计划（get_roi2_ad_list），订单数 <=0 即停
  4) 聚合出 details / uniqueProducts / accounts / summary
  5) 写 out_json 并返回同结构 dict

调用方（后续由 main.py 适配）传入已登录的 session（app.browser.driver.BrowserSession），
本模块不自己创建浏览器实例。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

try:  # 包内导入
    from app import config
except ImportError:  # 兼容被当作顶层模块导入
    import config  # type: ignore

# 千川工作台地址模板（同 .mjs 的 WORKBENCH_URL）
WORKBENCH_URL = (
    "https://business.oceanengine.com/ebp/account-manage/ecp/bidding/universe/uni?ebpid={ebpid}"
)

# 请求参数默认来自 config（可用 JULIANG_QC_* 环境变量覆盖，改版时无需改代码）
ACCOUNT_TYPE = getattr(config, "QC_ACCOUNT_TYPE", 80)
PAGE_LIMIT = getattr(config, "QC_PAGE_LIMIT", 100)
MAX_PAGES = getattr(config, "QC_MAX_PAGES", 200)

# refer 上下文（默认值见 config.QC_REFER；务必与平台当前版本一致）
REFER = getattr(config, "QC_REFER", "")


def _day_range_seconds(date_str: str) -> tuple[str, str]:
    """计算 [date 00:00, date+1 00:00) 的**东八区**秒级时间戳（字符串）。

    固定按 Asia/Shanghai(+08:00) 计算，不依赖机器本地时区：
    - 中国无夏令时，固定 +08:00 恒等；
    - 避免换机/服务器时区不是东八区时"昨天"错位。
    """
    y, m, d = (int(x) for x in date_str.split("-"))
    cst = timezone(timedelta(hours=8))
    start = datetime(y, m, d, 0, 0, 0, tzinfo=cst)
    end = start + timedelta(days=1)
    start_ts = str(int(start.timestamp()))
    end_ts = str(int(end.timestamp()))
    return start_ts, end_ts


def _to_float(v, default: float = 0.0) -> float:
    """对应 JS parseFloat(x) || 0 的语义：解析失败或为 0 时返回 default。"""
    try:
        val = float(v)
    except (TypeError, ValueError):
        return default
    return val if val else default


def _to_int(v, default: int = 0) -> int:
    """对应 JS parseInt(x) || 0 的语义。"""
    try:
        val = int(float(v))
    except (TypeError, ValueError):
        return default
    return val if val else default


# 多商品计划可能的接口字段（按优先级探测）；当前 get_roi2_ad_list 实测不返回，
# 保留解析能力以便接口升级后自动展开全部商品。
_PRODUCT_LIST_FIELDS = ("ad_goods_list", "goods_list", "ad_goods_ids", "ad_goods")

# 单商品对象里可能的键名（不同版本接口命名不一）
_PID_KEYS = ("product_id", "ad_goods_id", "goods_id", "productId", "id")
_PNAME_KEYS = ("product_name", "ad_goods_name", "goods_name", "productName", "name")
_ORDERS_KEYS = ("orders", "total_pay_order_count_for_roi2", "pay_order_count", "order_count")
_NET_ORDERS_KEYS = ("net_orders", "total_order_settle_count_for_roi2_1h", "settle_order_count")
_COST_KEYS = ("cost", "stat_cost_for_roi2", "stat_cost")
_GMV_KEYS = ("gmv", "total_pay_order_gmv_for_roi2", "pay_order_gmv")


def _pick(d: dict, keys: tuple, default=None):
    for k in keys:
        if k in d and d.get(k) not in (None, ""):
            return d.get(k)
    return default


def _normalize_product_entry(entry) -> dict:
    """把单个商品条目（字符串ID 或 dict）归一化为标准字段。"""
    if isinstance(entry, (str, int)):
        return {"product_id": str(entry), "product_name": "", "orders": None,
                "net_orders": None, "cost": None, "gmv": None}
    if not isinstance(entry, dict):
        return {"product_id": "", "product_name": "", "orders": None,
                "net_orders": None, "cost": None, "gmv": None}
    return {
        "product_id": str(_pick(entry, _PID_KEYS, "") or ""),
        "product_name": str(_pick(entry, _PNAME_KEYS, "") or ""),
        "orders": _pick(entry, _ORDERS_KEYS),
        "net_orders": _pick(entry, _NET_ORDERS_KEYS),
        "cost": _pick(entry, _COST_KEYS),
        "gmv": _pick(entry, _GMV_KEYS),
    }


def _extract_products(it: dict, row: dict) -> list[dict]:
    """解析计划下全部商品；接口无多商品字段时只含首商品（沿用计划级指标）。"""
    plan_metrics = {
        "orders": int(row.get("orders") or 0),
        "net_orders": int(row.get("net_orders") or 0),
        "cost": float(row.get("cost") or 0),
        "gmv": float(row.get("gmv") or 0),
    }
    raw = None
    for field in _PRODUCT_LIST_FIELDS:
        v = it.get(field)
        if v:
            raw = v
            break

    entries: list = []
    if isinstance(raw, str):
        entries = [s.strip() for s in raw.replace("，", ",").split(",") if s.strip()]
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)

    products = [p for p in (_normalize_product_entry(e) for e in entries)
                if p.get("product_id")]
    if not products:
        # 接口只给首个商品：products 仅含首商品，指标即计划级指标
        return [{
            "product_id": str(row.get("product_id") or ""),
            "product_name": str(row.get("product_name") or ""),
            **plan_metrics,
        }]

    any_explicit = any(p.get("orders") is not None or p.get("net_orders") is not None
                       or p.get("cost") is not None or p.get("gmv") is not None
                       for p in products)
    for i, p in enumerate(products):
        if not any_explicit and i == 0:
            # 多商品列表缺少分商品指标时，仅首商品沿用计划级指标，避免重复计数
            p.update(plan_metrics)
        else:
            p["orders"] = int(p["orders"] or 0) if p.get("orders") is not None else 0
            p["net_orders"] = int(p["net_orders"] or 0) if p.get("net_orders") is not None else 0
            p["cost"] = float(p["cost"] or 0) if p.get("cost") is not None else 0.0
            p["gmv"] = float(p["gmv"] or 0) if p.get("gmv") is not None else 0.0
    return products


def fetch_qianchuan(session, ebpid: str, date: str, out_json: str,
                    all_pages: bool | None = None) -> dict:
    """拉取指定业务日的千川出单计划，并按商品/账号聚合。

    参数
    ----
    session  : BrowserSession，须已登录千川工作台（由调用方提供）
    ebpid    : EBP 组织 ID
    date     : 业务日 YYYY-MM-DD
    out_json : 结果 JSON 输出绝对路径

    返回
    ----
    dict: {"summary","accounts","uniqueProducts","details","date","ebpid", ...}
          字段名与 fetch_qianchuan.mjs 完全一致。
    """
    ebpid = str(ebpid or "")
    date = str(date or "")
    out_json = str(out_json or "")
    if not ebpid or not date or not out_json:
        raise ValueError("ebpid/date/out_json 必填")

    start_ts, end_ts = _day_range_seconds(date)
    workbench_url = WORKBENCH_URL.format(ebpid=ebpid)
    # 翻页口径：默认遇到 0 出单即停；all_pages=True 时翻到最后一页（含 0 出单计划）
    if all_pages is None:
        all_pages = bool(getattr(config, "FETCH_ALL_PLANS", False))

    # 1) 打开工作台（同源 fetch 上下文），等待页面就绪
    session.goto(workbench_url, timeout=60000)
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if session.tab.run_js("return document.readyState") == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.5)
    except Exception:
        pass
    # 给页面安全 SDK（XHR 补签名/msToken）留足加载时间（新电脑/首次加载较慢）
    time.sleep(4)

    # 2) 登录校验
    user = None
    try:
        info = session.fetch_json("/api/ebp/ebp_info/get_global_info", timeout=30000)
        if isinstance(info, dict) and info.get("code") == 0:
            data = info.get("data") or {}
            if data.get("coreUser"):
                user = data.get("coreUser")
    except Exception:
        user = None
    if not user:
        raise RuntimeError("NOT_LOGGED_IN: 千川工作台未登录或已过期")

    # 固定请求体基础部分（与 .mjs BASE_BODY 完全对齐）
    base_body = {
        "startTime": start_ts,
        "endTime": end_ts,
        "cascadeMetrics": ["ad_name", "ad_id"],
        "fields": [
            "stat_cost_for_roi2",
            "total_pay_order_count_for_roi2",
            "total_pay_order_gmv_for_roi2",
            "total_order_settle_count_for_roi2_1h",
            "total_order_settle_amount_for_roi2_1h",
            "total_prepay_and_pay_settle_roi2_1h",
            "total_refund_order_gmv_for_roi2_1h_rate",
        ],
        "orderField": "total_pay_order_count_for_roi2",
        "orderType": 1,
        "accountType": ACCOUNT_TYPE,
        "filter": {"pricingCategory": [2], "campaign": {"marketingGoal": ["1"]}, "ad": {}},
        "refer": REFER,
    }
    list_url = f"/api/ebp/promotion/ecp/get_roi2_ad_list?ebpid={ebpid}"

    def _post_list(body: dict) -> dict:
        """请求计划列表；遇到 418/风控/页面未就绪时刷新工作台后自动重试。"""
        last_err = None
        attempts = 4
        for attempt in range(1, attempts + 1):
            try:
                jj = session.fetch_json(
                    list_url, method="POST", body=body,
                    headers={"content-type": "application/json"},
                    timeout=60000,
                )
                if isinstance(jj, dict) and jj.get("code") == 0:
                    return jj
                code = jj.get("code") if isinstance(jj, dict) else "?"
                msg = jj.get("msg", "") if isinstance(jj, dict) else ""
                last_err = RuntimeError(f"接口 code={code} msg={msg}")
            except Exception as e:  # noqa: BLE001
                last_err = e
                status = getattr(e, "status", None)
                if status not in (0, 403, 418, 429, 500, 502, 503, 504):
                    raise
            if attempt < attempts:
                time.sleep(2 + attempt)
                try:
                    session.goto(workbench_url, timeout=60000)
                    time.sleep(4 + attempt)
                except Exception:
                    pass
        code_txt = f"HTTP {getattr(last_err, 'status', '')}".strip()
        raise RuntimeError(
            f"计划接口请求失败（{code_txt}，已自动重试 {attempts} 次）：{str(last_err)[:160]}"
            "；HTTP 418 通常是平台风控/签名未就绪，请在 9223 Chrome 手动打开千川工作台刷新后重试"
        )

    # 3) 分页拉取计划：**始终翻到最后一页**，保证拿到全部数据。
    #    口径过滤放在取完之后做（默认只保留有出单），不依赖排序提前停止。
    all_rows: list[dict] = []
    page_no = 1
    stop_flag = False
    while not stop_flag and page_no <= MAX_PAGES:
        body = dict(base_body)
        body["offset"] = page_no
        body["limit"] = PAGE_LIMIT
        j = _post_list(body)
        data = j.get("data") or {}
        lst = data.get("list") or []

        for it in lst:
            metrics = it.get("metrics") or {}
            # 翻页/筛选口径：**整体成交订单数**（total_pay_order_count_for_roi2），
            # 不是净成交订单数（total_order_settle_count_for_roi2_1h）。
            orders = _to_int(metrics.get("total_pay_order_count_for_roi2") or "0", 0)
            row = {
                "product_id": it.get("ad_goods_first_id") or "",
                "product_name": it.get("ad_goods_first_name") or "",
                "account": it.get("roi2_anchor_name") or "",
                "advertiser_id": it.get("advertiser_id") or "",
                "ad_id": it.get("ad_id") or "",
                "ad_name": it.get("ad_name") or "",
                "orders": orders,
                "total_orders": orders,
                "cost": _to_float(metrics.get("stat_cost_for_roi2") or "0", 0.0),
                "gmv": _to_float(metrics.get("total_pay_order_gmv_for_roi2") or "0", 0.0),
                "net_orders": _to_int(metrics.get("total_order_settle_count_for_roi2_1h") or "0", 0),
                "net_gmv": _to_float(metrics.get("total_order_settle_amount_for_roi2_1h") or "0", 0.0),
                "net_roi": _to_float(metrics.get("total_prepay_and_pay_settle_roi2_1h") or "0", 0.0),
                "refund_rate": metrics.get("total_refund_order_gmv_for_roi2_1h_rate") or "",
                "goods_len": _to_int(it.get("ad_goods_lenth") or "1", 1),
            }
            # 多商品计划：解析全部商品（无多商品字段时只含首商品）
            row["products"] = _extract_products(it, row)
            # 兼容接口改版：ad_goods_first_id 为空时从商品列表中回填首商品ID/名称
            if not row["product_id"]:
                for _p in row["products"]:
                    if _p.get("product_id"):
                        row["product_id"] = str(_p["product_id"])
                        if not row["product_name"]:
                            row["product_name"] = str(_p.get("product_name") or "")
                        break
            all_rows.append(row)

        if not lst or len(lst) < PAGE_LIMIT:
            stop_flag = True
        page_no += 1

    # 翻页期间数据可能变化导致重复行：按 (ad_id, product_id) 去重
    _seen_rows: set[tuple] = set()
    _uniq_rows: list[dict] = []
    for d in all_rows:
        k = (d.get("ad_id"), d.get("product_id"))
        if k in _seen_rows:
            continue
        _seen_rows.add(k)
        _uniq_rows.append(d)
    all_rows = _uniq_rows

    # 排序：整体成交订单数降序，同订单按消耗降序
    all_rows.sort(key=lambda x: (-x.get("total_orders", x["orders"]), -x["cost"]))
    # 口径过滤：默认只保留「整体成交订单数 > 0」的计划；all_pages=True 保留全部计划
    details = all_rows if all_pages else [
        x for x in all_rows if x.get("total_orders", x["orders"]) > 0
    ]

    # 3b) 账户维度扫描（不参与聚合）：统计每户计划数/有单计划数，用于核对
    # 「账户信息」里的全部账号是否都被覆盖（有的户有计划但 0 出单，有的户无计划）。
    account_scan: dict[str, dict] = {}
    try:
        scan_page = 1
        while scan_page <= MAX_PAGES:
            body = dict(base_body)
            body["offset"] = scan_page
            body["limit"] = PAGE_LIMIT
            try:
                js = _post_list(body)
            except Exception:
                break
            srows = (js.get("data") or {}).get("list") or []
            for it in srows:
                aid = str(it.get("advertiser_id") or "")
                if not aid:
                    continue
                rec = account_scan.setdefault(
                    aid, {"plans": 0, "with_orders": 0,
                          "name": it.get("roi2_anchor_name") or ""})
                rec["plans"] += 1
                m = it.get("metrics") or {}
                if _to_int(m.get("total_pay_order_count_for_roi2") or "0", 0) > 0:
                    rec["with_orders"] += 1
            if len(srows) < PAGE_LIMIT:
                break
            scan_page += 1
    except Exception:
        account_scan = {}

    # 4) 按商品聚合（uniqueProducts）
    by_product: dict[str, dict] = {}
    for d in details:
        key = d["product_id"] or f"(无商品ID)-{d['ad_id']}"
        if key not in by_product:
            by_product[key] = {
                "product_id": d["product_id"],
                "product_name": d["product_name"],
                "accounts": set(),
                "advertiser_ids": set(),
                "orders": 0,
                "cost": 0.0,
                "gmv": 0.0,
                "plans": 0,
            }
        u = by_product[key]
        u["accounts"].add(d["account"])
        u["advertiser_ids"].add(d["advertiser_id"])
        u["orders"] += d["orders"]
        u["cost"] += d["cost"]
        u["gmv"] += d["gmv"]
        u["plans"] += 1

    unique_products = [
        {
            "product_id": u["product_id"],
            "product_name": u["product_name"],
            # 过滤空串后用 ";" 连接（对应 [...set].filter(Boolean).join(";")）
            "accounts": ";".join(sorted(a for a in u["accounts"] if a)),
            "advertiser_ids": ";".join(sorted(a for a in u["advertiser_ids"] if a)),
            "orders": u["orders"],
            "cost": round(u["cost"], 2),
            "gmv": round(u["gmv"], 2),
            "plans": u["plans"],
        }
        for u in by_product.values()
    ]
    unique_products.sort(key=lambda x: (-x["orders"], -x["cost"]))

    # 5) 按广告主账号聚合（accounts）
    by_account: dict[str, dict] = {}
    for d in details:
        key = d["advertiser_id"]
        if key not in by_account:
            by_account[key] = {
                "advertiser_id": d["advertiser_id"],
                "account": d["account"],
                "plans": 0,
                "orders": 0,
                "cost": 0.0,
                "gmv": 0.0,
                "products": set(),
            }
        a = by_account[key]
        a["plans"] += 1
        a["orders"] += d["orders"]
        a["cost"] += d["cost"]
        a["gmv"] += d["gmv"]
        if d["product_id"]:
            a["products"].add(d["product_id"])

    accounts = [
        {
            "advertiser_id": a["advertiser_id"],
            "account": a["account"],
            "plan_rows": a["plans"],
            "unique_products": len(a["products"]),
            "orders": a["orders"],
            "cost": round(a["cost"], 2),
            "gmv": round(a["gmv"], 2),
        }
        for a in by_account.values()
    ]
    accounts.sort(key=lambda x: -x["orders"])

    # 5b) 展开「计划 × 商品」关系：字段与 storage.plan_products 表一致。
    #     task_id 由调用方入库时回填，这里留空占位。
    plan_products: list[dict] = []
    _seen_pp: set[tuple] = set()
    for d in all_rows:
        for seq, p in enumerate(d.get("products") or []):
            pid = str(p.get("product_id") or "")
            ad_id = str(d.get("ad_id") or "")
            if not pid or not ad_id:
                continue
            key = (ad_id, pid)
            if key in _seen_pp:
                continue
            _seen_pp.add(key)
            plan_products.append({
                "task_id": "",
                "ebpid": ebpid,
                "advertiser_id": d.get("advertiser_id") or "",
                "ad_id": ad_id,
                "product_id": pid,
                "product_name": p.get("product_name") or "",
                "orders": int(p.get("orders") or 0),
                "net_orders": int(p.get("net_orders") or 0),
                "cost": float(p.get("cost") or 0),
                "gmv": float(p.get("gmv") or 0),
                "seq": seq,
            })

    result = {
        "date": date,
        "startTime": start_ts,
        "endTime": end_ts,
        "ebpid": ebpid,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        ),
        "summary": {
            "plan_rows": len(details),
            "all_plan_rows": len(all_rows),
            "unique_products": len(unique_products),
            "accounts": len(accounts),
            "multi_goods_plans": sum(1 for x in all_rows if x["goods_len"] > 1),
        },
        "accounts": accounts,
        "uniqueProducts": unique_products,
        "details": details,
        "all_details": all_rows,
        "plan_products": plan_products,
        "account_scan": account_scan,
    }

    # 6) 写文件（UTF-8，ensure_ascii=False，缩进对齐 .mjs 的 2 空格）
    parent = os.path.dirname(out_json)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    return result


# ---------------------------------------------------------------------------
# 子账户维度取数（千川工作台 /uni-prom，按 aavid 逐个取数）
# 说明：EBP 主体层接口 get_roi2_ad_list 只返回 EBP 视角下的计划且容易触发
# HTTP 418 频率风控；实际全量子账户计划与商品ID在千川子账户工作台页。
# ---------------------------------------------------------------------------

ACCOUNT_WORKBENCH_URL = (
    "https://qianchuan.jinritemai.com/uni-prom?aavid={aavid}&dr={date}%2C{date}"
)

# 子账户计划列表接口（与页面自身请求一致；由站点 SDK 自动补齐签名/verifyFp/msToken）
ACCOUNT_LIST_API = (
    "/ad/api/pmc/v1/uni-promotion/ad/list-required"
    "?aavid={aavid}&gfversion=1.0.1.2144"
)

# 页面计划列表请求的指标集合（与千川页面保持一致，避免缺字段）
ACCOUNT_METRICS = [
    "stat_cost_for_roi2",
    "stat_cost_for_roi2_primary",
    "total_prepay_and_pay_settle_roi2_1h",
    "total_prepay_and_pay_settle_roi2_1h_primary",
    "total_pay_order_gmv_include_coupon_for_roi2",
    "total_pay_order_gmv_include_coupon_for_roi2_primary",
    "total_order_settle_count_for_roi2_1h",
    "total_order_settle_count_for_roi2_1h_primary",
    "total_pay_order_count_for_roi2",
    "total_pay_order_count_for_roi2_primary",
    "total_prepay_and_pay_order_roi2",
    "total_prepay_and_pay_order_roi2_primary",
    "total_cost_per_pay_order_for_roi2",
    "total_cost_per_pay_order_for_roi2_primary",
    "total_ecom_platform_subsidy_amount_for_roi2",
    "total_ecom_platform_subsidy_amount_for_roi2_primary",
    "total_order_settle_amount_for_roi2_1h",
    "total_order_settle_amount_for_roi2_1h_primary",
    "total_refund_order_gmv_for_roi2_1h_rate",
    "total_refund_order_gmv_for_roi2_1h_rate_primary",
]


def _metric_entry(metrics: dict, snake_name: str):
    """从指标字典（键为驼峰或下划线）中按忽略下划线/大小写取指标对象。"""
    if not isinstance(metrics, dict):
        return None
    target = str(snake_name).replace("_", "").lower()
    for k, v in metrics.items():
        if str(k).replace("_", "").lower() == target:
            return v
    return None


def _metric_num(metrics: dict, snake_name: str, default=0.0) -> float:
    v = _metric_entry(metrics, snake_name)
    if isinstance(v, dict):
        raw = v.get("value")
        if raw in (None, ""):
            raw = v.get("valueStr")
        return _to_float(raw, float(default))
    return _to_float(v, float(default))


def _account_row(ad: dict, metrics: dict, goods: list, advertiser_id: str,
                 account_name: str) -> dict:
    """把子账户接口的单条计划记录转换为下游统一行结构。"""
    orders = int(_metric_num(metrics, "total_pay_order_count_for_roi2"))
    cost = _metric_num(metrics, "stat_cost_for_roi2")
    gmv = _metric_num(metrics, "total_pay_order_gmv_include_coupon_for_roi2")
    if not gmv:
        gmv = _metric_num(metrics, "total_pay_order_gmv_for_roi2")
    net_orders = int(_metric_num(metrics, "total_order_settle_count_for_roi2_1h"))
    net_gmv = _metric_num(metrics, "total_order_settle_amount_for_roi2_1h")
    net_roi = _metric_num(metrics, "total_prepay_and_pay_settle_roi2_1h")
    refund_entry = _metric_entry(metrics, "total_refund_order_gmv_for_roi2_1h_rate")
    refund_rate = ""
    if isinstance(refund_entry, dict):
        refund_rate = str(refund_entry.get("valueStr") or refund_entry.get("value") or "")
    elif refund_entry not in (None, ""):
        refund_rate = str(refund_entry)

    # 多商品计划：计划级指标只记到首商品，其余商品记 0，避免重复计数；
    # 所有商品仍会写入 plan_products，供后续回传定位。
    products: list[dict] = []
    for idx, g in enumerate(goods or []):
        if not isinstance(g, dict):
            continue
        pid = str(g.get("id") or "")
        if not pid:
            continue
        products.append({
            "product_id": pid,
            "product_name": str(g.get("name") or ""),
            "orders": orders if idx == 0 else 0,
            "net_orders": net_orders if idx == 0 else 0,
            "cost": cost if idx == 0 else 0.0,
            "gmv": gmv if idx == 0 else 0.0,
        })

    first_pid = products[0]["product_id"] if products else ""
    first_name = products[0]["product_name"] if products else ""
    return {
        "product_id": first_pid,
        "product_name": first_name,
        "account": account_name,
        "advertiser_id": str(ad.get("advId") or advertiser_id),
        "ad_id": str(ad.get("id") or ""),
        "ad_name": str(ad.get("name") or ""),
        "orders": orders,
        "total_orders": orders,
        "cost": cost,
        "gmv": gmv,
        "net_orders": net_orders,
        "net_gmv": net_gmv,
        "net_roi": net_roi,
        "refund_rate": refund_rate,
        "goods_len": len(products) or 1,
        "products": products,
    }


class AccountPageSchemaError(RuntimeError):
    """子账户计划接口返回结构不符合预期（页面改版/接口异常/未就绪）。"""


def _account_page_body(aavid: str, date: str, page_no: int,
                       page_size: int = 50) -> dict:
    """构造子账户计划列表请求体（字段与千川 /uni-prom 页面一致）。"""
    return {
        "_origin_ajax_": 1,
        "mar_goal": 1,
        "dataSetKey": "product_roi2_promotion",
        "page": page_no,
        "page_size": page_size,
        "order_by_type": 2,
        "order_by_field": "create_time",
        "start_time": f"{date} 00:00:00",
        "end_time": f"{date} 23:59:59",
        "smartBidType": 0,
        "adlabScene": 0,
        "ad_cost_status": -1,
        "ad_status_filter_type": 0,
        "uniPromShopView": 1,
        "metrics": list(ACCOUNT_METRICS),
        "listModules": [10, 4, 20, 25, 254, 25],
        "needRequestOptional": True,
        "DiscardTotalNum": True,
        "aavid": aavid,
    }


def _validate_account_page(j) -> dict:
    """校验子账户计划接口响应结构；不合法时抛出 AccountPageSchemaError。

    校验点：status_code/code=0；data 为对象；adInfos 为列表；有数据时
    adGoodsMap/adStatsMap 必须存在且为对象；分页 totalNum>0 时列表不能为空。
    """
    if not isinstance(j, dict):
        raise AccountPageSchemaError(f"接口返回非 JSON 对象：{str(j)[:120]}")
    code = j.get("status_code", j.get("code"))
    if code not in (0, "0", None):
        raise AccountPageSchemaError(
            f"接口 status_code={code} message={j.get('message') or j.get('msg') or ''}"
        )
    data = j.get("data")
    if not isinstance(data, dict):
        raise AccountPageSchemaError("响应缺少 data 对象")
    ads = data.get("adInfos")
    if not isinstance(ads, list):
        raise AccountPageSchemaError("响应缺少 adInfos 列表（可能页面/接口已改版）")
    if ads:
        if not isinstance(data.get("adGoodsMap"), dict):
            raise AccountPageSchemaError("响应缺少 adGoodsMap 对象")
        if not isinstance(data.get("adStatsMap"), dict):
            raise AccountPageSchemaError("响应缺少 adStatsMap 对象")
    pagination = data.get("pagination")
    if pagination is None:
        pagination = {}
    if not isinstance(pagination, dict):
        raise AccountPageSchemaError("pagination 字段结构异常")
    try:
        total_num = int(pagination.get("totalNum") or 0)
    except (TypeError, ValueError):
        total_num = 0
    if total_num > 0 and not ads:
        raise AccountPageSchemaError("pagination.totalNum>0 但 adInfos 为空")
    return data


def _post_account_page(session, api_url: str, body: dict, aavid: str) -> dict:
    """直连通道：请求单页并做结构校验；风控时低频重试一次。"""
    last_err = None
    for attempt in (1, 2):
        try:
            jj = session.fetch_json(
                api_url, method="POST", body=body,
                headers={"content-type": "application/json"}, timeout=60000,
            )
            # 结构不合法直接抛出，交给页面监听通道兜底
            return _validate_account_page(jj)
        except AccountPageSchemaError:
            raise
        except Exception as e:  # noqa: BLE001
            last_err = e
        status = getattr(last_err, "status", None)
        if status in (418, 429) or "-100" in str(last_err) or "频繁" in str(last_err):
            time.sleep(20)
        elif attempt == 1:
            time.sleep(1.5)
        else:
            break
    raise RuntimeError(
        f"子账户 {aavid} 计划接口请求失败："
        f"HTTP {getattr(last_err, 'status', '')} {str(last_err)[:180]}"
    )


def _fetch_account_pages(session, advertiser_id: str, date: str) -> list[dict]:
    """通道 A：在已打开的子账户 /uni-prom 页面内直接分页请求计划列表。"""
    aavid = str(advertiser_id or "")
    if not aavid or not date:
        raise ValueError("advertiser_id/date 必填")
    api_url = ACCOUNT_LIST_API.format(aavid=aavid)
    pages: list[dict] = []
    page_no = 1
    while page_no <= MAX_PAGES:
        data = _post_account_page(
            session, api_url, _account_page_body(aavid, date, page_no, 50), aavid
        )
        pages.append(data)
        ads = data.get("adInfos") or []
        pagination = data.get("pagination") or {}
        try:
            total_pages = int(pagination.get("totalPage") or 0)
        except (TypeError, ValueError):
            total_pages = 0
        try:
            page_size = int(pagination.get("pageSize") or 50)
        except (TypeError, ValueError):
            page_size = 50
        if total_pages and page_no >= total_pages:
            break
        if not ads or (not total_pages and len(ads) < page_size):
            break
        page_no += 1
        time.sleep(1.2)
    return pages


def _packet_json(pkt) -> dict | None:
    """从监听到的请求包中取出 JSON 响应体（dict）。"""
    resp = getattr(pkt, "response", None)
    if resp is None:
        return None
    body = getattr(resp, "body", None)
    if body is None:
        body = getattr(resp, "text", None)
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            body = body.decode("utf-8", "replace")
        except Exception:
            return None
    if isinstance(body, str) and body.strip():
        try:
            val = json.loads(body)
            return val if isinstance(val, dict) else None
        except Exception:
            return None
    return None


def _packet_post_text(pkt) -> str:
    req = getattr(pkt, "request", None)
    if req is None:
        return ""
    post = getattr(req, "postData", None)
    if post is None:
        post = getattr(req, "post_data", None)
    if isinstance(post, (dict, list)):
        try:
            return json.dumps(post, ensure_ascii=False)
        except Exception:
            return str(post)
    return str(post or "")


def _click_next_page(tab) -> bool:
    """页面监听通道兜底：点击当前页面的“下一页”触发页面自身请求。"""
    js = """
    var els = Array.from(document.querySelectorAll('button, li, a, span'));
    var target = els.find(function(e) {
      var t = (e.innerText || '').trim();
      if (!t || t.length > 8) return false;
      return t === '下一页' || t === '下页' || t === '>' || t === '下一页 >' || t === 'Next';
    });
    if (target) { target.click(); return true; }
    return false;
    """
    try:
        return bool(tab.run_js(js))
    except Exception:
        return False


def _fetch_account_pages_via_page(session, advertiser_id: str, date: str) -> list[dict]:
    """通道 B：重新打开页面并监听页面自身发出的 list-required 响应。

    适用于直连接口失败/返回结构不合法（页面改版/未就绪）的情况：
    先拿到页面自动触发的第 1 页响应，再补齐后续页（优先直接请求，失败则点击
    “下一页”并继续监听）。
    """
    aavid = str(advertiser_id or "")
    if not aavid or not date:
        raise ValueError("advertiser_id/date 必填")
    url = ACCOUNT_WORKBENCH_URL.format(aavid=aavid, date=date)
    api_url = ACCOUNT_LIST_API.format(aavid=aavid)
    tab = session.tab
    try:
        tab.listen.stop()
    except Exception:
        pass
    try:
        tab.listen.start("uni-promotion/ad/list-required", is_regex=False)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"无法启动页面请求监听：{e}")

    pages_by_no: dict[int, dict] = {}
    try:
        session.goto(url, timeout=60000)
        deadline = time.time() + 40
        while time.time() < deadline:
            try:
                pkt = tab.listen.wait(timeout=2, count=1, fit_count=False)
            except Exception:
                pkt = None
            if pkt is None:
                continue
            ps = _packet_post_text(pkt)
            # 必须区分页面自身的按日期查询请求：顶层 dataSetKey=product_roi2_promotion
            # 且带 start_time；页面初始化时还有空数据的 new-chain 请求，需忽略。
            if "product_roi2_promotion" not in ps or "start_time" not in ps:
                continue
            body = _packet_json(pkt)
            if not body:
                continue
            try:
                data = _validate_account_page(body)
            except AccountPageSchemaError:
                continue
            pag = data.get("pagination") or {}
            pno = max(1, _to_int(pag.get("page") or 1, 1))
            pages_by_no[pno] = data
            if pno == 1:
                break

        first = pages_by_no.get(1)
        if not first:
            raise RuntimeError("页面监听超时或未捕获到有效的计划列表响应")

        pagination = first.get("pagination") or {}
        total_pages = _to_int(pagination.get("totalPage") or 0, 0)
        page_size = _to_int(pagination.get("pageSize") or 10, 10) or 10
        if total_pages <= 1 or not first.get("adInfos"):
            return [first]

        # 先尝试直连补齐后续页（此时页面已就绪且 SDK 已注入，通常可恢复）
        for pno in range(2, total_pages + 1):
            if pno in pages_by_no:
                continue
            try:
                data = _post_account_page(
                    session, api_url,
                    _account_page_body(aavid, date, pno, page_size), aavid,
                )
                pages_by_no[pno] = data
                time.sleep(1.2)
                continue
            except Exception:
                pass
            # 直连仍失败：点击页面“下一页”，继续监听页面自身响应
            if not _click_next_page(tab):
                continue
            wait_until = time.time() + 10
            while time.time() < wait_until:
                try:
                    pkt = tab.listen.wait(timeout=1.5, count=1, fit_count=False)
                except Exception:
                    pkt = None
                if pkt is None:
                    continue
                ps2 = _packet_post_text(pkt)
                if "product_roi2_promotion" not in ps2 or "start_time" not in ps2:
                    continue
                body = _packet_json(pkt)
                if not body:
                    continue
                try:
                    data = _validate_account_page(body)
                except AccountPageSchemaError:
                    continue
                pag2 = data.get("pagination") or {}
                pno2 = max(1, _to_int(pag2.get("page") or pno, pno))
                pages_by_no[pno2] = data
                if pno2 == pno:
                    break

        missing = [i for i in range(1, total_pages + 1) if i not in pages_by_no]
        if missing:
            raise RuntimeError(
                f"页面监听兜底仅获取 {len(pages_by_no)}/{total_pages} 页"
                f"（缺页 {missing[:5]}）"
            )
        return [pages_by_no[i] for i in range(1, total_pages + 1)]
    finally:
        try:
            tab.listen.stop()
        except Exception:
            pass


def _aggregate_account_result(all_rows: list[dict], date: str, advertiser_id: str,
                              account_name: str, out_json: str | None = None,
                              all_pages: bool | None = None,
                              channel: str = "direct") -> dict:
    """按商品/账户聚合单子账户取数结果（输出结构与旧 fetch_qianchuan 兼容）。"""
    # 去重（同一计划翻页重复）与排序
    _seen: set[tuple] = set()
    uniq_rows: list[dict] = []
    for d in all_rows:
        k = (d.get("ad_id"), d.get("product_id"))
        if k in _seen:
            continue
        _seen.add(k)
        uniq_rows.append(d)
    uniq_rows.sort(key=lambda x: (-x.get("total_orders", x["orders"]), -x["cost"]))

    if all_pages is None:
        all_pages = bool(getattr(config, "FETCH_ALL_PLANS", False))
    details = uniq_rows if all_pages else [x for x in uniq_rows if x.get("total_orders", x["orders"]) > 0]

    # 按商品聚合
    by_product: dict[str, dict] = {}
    for d in details:
        key = d["product_id"] or f"(无商品ID)-{d['ad_id']}"
        u = by_product.setdefault(key, {
            "product_id": d["product_id"],
            "product_name": d["product_name"],
            "accounts": set(),
            "advertiser_ids": set(),
            "orders": 0,
            "cost": 0.0,
            "gmv": 0.0,
            "plans": 0,
        })
        if d.get("account"):
            u["accounts"].add(d["account"])
        if d.get("advertiser_id"):
            u["advertiser_ids"].add(d["advertiser_id"])
        u["orders"] += d["orders"]
        u["cost"] += d["cost"]
        u["gmv"] += d["gmv"]
        u["plans"] += 1
    unique_products = [{
        "product_id": u["product_id"],
        "product_name": u["product_name"],
        "accounts": ";".join(sorted(a for a in u["accounts"] if a)),
        "advertiser_ids": ";".join(sorted(a for a in u["advertiser_ids"] if a)),
        "orders": u["orders"],
        "cost": round(u["cost"], 2),
        "gmv": round(u["gmv"], 2),
        "plans": u["plans"],
    } for u in by_product.values()]
    unique_products.sort(key=lambda x: (-x["orders"], -x["cost"]))

    # 按广告主账号聚合（此处仅一个子账户）
    accounts = []
    if details:
        orders_sum = sum(x["orders"] for x in details)
        cost_sum = sum(x["cost"] for x in details)
        gmv_sum = sum(x["gmv"] for x in details)
        pids = {x["product_id"] for x in details if x.get("product_id")}
        accounts = [{
            "advertiser_id": str(advertiser_id),
            "account": account_name,
            "plan_rows": len(details),
            "unique_products": len(pids),
            "orders": orders_sum,
            "cost": round(cost_sum, 2),
            "gmv": round(gmv_sum, 2),
        }]

    # 计划 × 商品关系
    plan_products: list[dict] = []
    seen_pp: set[tuple] = set()
    for d in uniq_rows:
        for seq, p in enumerate(d.get("products") or []):
            pid = str(p.get("product_id") or "")
            ad_id = str(d.get("ad_id") or "")
            if not pid or not ad_id:
                continue
            key = (ad_id, pid)
            if key in seen_pp:
                continue
            seen_pp.add(key)
            plan_products.append({
                "task_id": "",
                "ebpid": "",
                "advertiser_id": d.get("advertiser_id") or str(advertiser_id),
                "ad_id": ad_id,
                "product_id": pid,
                "product_name": p.get("product_name") or "",
                "orders": int(p.get("orders") or 0),
                "net_orders": int(p.get("net_orders") or 0),
                "cost": float(p.get("cost") or 0),
                "gmv": float(p.get("gmv") or 0),
                "seq": seq,
            })

    account_scan = {
        str(advertiser_id): {
            "plans": len(uniq_rows),
            "with_orders": sum(1 for x in uniq_rows if x.get("total_orders", x["orders"]) > 0),
            "name": account_name,
        }
    }
    result = {
        "date": date,
        "advertiser_id": str(advertiser_id),
        "channel": channel,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        ),
        "summary": {
            "plan_rows": len(details),
            "all_plan_rows": len(uniq_rows),
            "unique_products": len(unique_products),
            "accounts": len(accounts),
            "multi_goods_plans": sum(1 for x in uniq_rows if x.get("goods_len", 1) > 1),
        },
        "accounts": accounts,
        "uniqueProducts": unique_products,
        "details": details,
        "all_details": uniq_rows,
        "plan_products": plan_products,
        "account_scan": account_scan,
    }
    if out_json:
        parent = os.path.dirname(out_json)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    return result


def fetch_qianchuan_account(session, advertiser_id: str, date: str,
                            out_json: str | None = None,
                            account_name: str = "",
                            all_pages: bool | None = None) -> dict:
    """按单个千川子账户（aavid）取数：打开 /uni-prom 页面并分页拉取计划。

    与旧 fetch_qianchuan（EBP 主体维度）不同，本函数真正逐个进入子账户千川
    工作台，返回该子账户当日全域商品投放计划、商品ID及指标。
    """
    aavid = str(advertiser_id or "")
    date = str(date or "")
    if not aavid or not date:
        raise ValueError("advertiser_id/date 必填")
    url = ACCOUNT_WORKBENCH_URL.format(aavid=aavid, date=date)
    session.goto(url, timeout=60000)
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                if session.tab.run_js("return document.readyState") == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.5)
    except Exception:
        pass
    # 站点 SDK 需要一点时间注入 XHR 签名；首次打开给足等待
    time.sleep(2.5)
    try:
        cur_url = str(getattr(session.tab, "url", "") or "")
        if "login" in cur_url.lower() or "passport" in cur_url.lower():
            raise RuntimeError("NOT_LOGGED_IN: 千川子账户页面跳转到登录页")
    except RuntimeError:
        raise
    except Exception:
        pass

    # 双通道：先直连页面接口；结构不合法/请求失败时切换到“监听页面自身请求”兜底
    channel = "direct"
    try:
        pages = _fetch_account_pages(session, aavid, date)
    except Exception as primary_err:  # noqa: BLE001
        try:
            pages = _fetch_account_pages_via_page(session, aavid, date)
            channel = "page_listen"
        except Exception as fallback_err:  # noqa: BLE001
            raise RuntimeError(
                f"子账户 {aavid} 取数失败：直连接口({str(primary_err)[:160]})；"
                f"页面监听兜底({str(fallback_err)[:160]})"
            )
    rows: list[dict] = []
    for data in pages:
        ads = data.get("adInfos") or []
        goods_map = data.get("adGoodsMap") or {}
        stats_map = data.get("adStatsMap") or {}
        for ad in ads:
            if not isinstance(ad, dict):
                continue
            ad_id = str(ad.get("id") or "")
            if not ad_id:
                continue
            raw_goods = goods_map.get(ad_id)
            goods = raw_goods if isinstance(raw_goods, list) else []
            metrics = ((stats_map.get(ad_id) or {}).get("metrics") or {})
            rows.append(_account_row(ad, metrics, goods, aavid, account_name))
    return _aggregate_account_result(rows, date, aavid, account_name,
                                     out_json=out_json, all_pages=all_pages,
                                     channel=channel)
