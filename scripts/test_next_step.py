"""下一步功能纯逻辑测试（**不启动浏览器、不访问网络**）。

用法（项目根目录）：
  python -I scripts/test_next_step.py

覆盖：
  1. app/browser/compass_rank.py：rank_url 参数、collect_product_videos 翻页 + 去重
  2. app/storage.py：plans 表存在、replace_plans/list_plans 往返
  3. app/browser/org_accounts.py：list_org_accounts_api 分页 + 指标映射
  4. app/config.py：默认配置值

所有断言通过后打印 TEST OK。
"""
import importlib
import os
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# 隔离模式（-I）下脚本目录不进 sys.path，手动加入项目根。
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在 import app 之前把 DB 指向临时库（config/storage import 时即绑定 DB_PATH）。
_tmp_dir = tempfile.mkdtemp(prefix="juliang_nextstep_")
os.environ["JULIANG_DB"] = os.path.join(_tmp_dir, "nextstep.db")

from app import config, storage  # noqa: E402
from app.browser import compass_rank, org_accounts  # noqa: E402


def _ok(cond, msg):
    assert cond, msg


# ======================================================================
# 1) compass_rank
# ======================================================================
class _FakeRankSession:
    """按 URL 里的 page_no 返回不同页。"""

    def __init__(self):
        self.pages = []

    def fetch_json(self, url, timeout=None, **kw):
        q = parse_qs(urlparse(url).query)
        page = int(q["page_no"][0])
        self.pages.append(page)
        if page == 1:
            refs = [f"r{i}" for i in range(10)]
        elif page == 2:
            # 9 条重复（r1..r9）+ 1 条新 ref（r10）
            refs = [f"r{i}" for i in range(1, 10)] + ["r10"]
        else:
            refs = []
        rows = [{
            "video_list": [{
                "video_ref": ref,
                "video_id": ref.upper(),
                "author_name": "作者" + ref,
                "publish_ts": 1000,
                "video_img": "http://img/" + ref,
                "video_name": "视频" + ref,
            }],
        } for ref in refs]
        return {"st": 0, "data": {"data_result": rows, "page_result": {"total": 20}}}


def test_rank_url():
    query = {
        "industry_id": "4", "category_id": "1000003282,0",
        "brand_type": "-1", "price_bin": "不限", "rank_data_type": "1",
    }
    url = compass_rank._page_url(
        "3456789", 3, 7, "2025-01-01", "2025-01-02", query)
    q = parse_qs(urlparse(url).query)
    _ok(url.startswith(compass_rank.RANK_API + "?"), "rank_url 未指向 RANK_API")
    # 商品ID 通过 search_info 传（接口实际字段名）
    _ok(q["search_info"] == ["3456789"], f"search_info 应为商品ID，实为 {q.get('search_info')}")
    _ok("3456789" in url, "URL 未包含 product_id 值")
    _ok(q["industry_id"] == ["4"], f"industry_id 期望 4，实为 {q.get('industry_id')}")
    _ok(q["category_id"] == ["1000003282,0"],
        f"category_id 期望 1000003282,0，实为 {q.get('category_id')}")
    _ok(q["brand_type"] == ["-1"], f"brand_type 期望 -1，实为 {q.get('brand_type')}")
    _ok(q["price_bin"] == ["不限"], f"price_bin 期望 不限，实为 {q.get('price_bin')}")
    _ok(q["rank_data_type"] == ["1"], f"rank_data_type 期望 1，实为 {q.get('rank_data_type')}")
    _ok(q["page_no"] == ["3"], f"page_no 期望 3，实为 {q.get('page_no')}")
    _ok(q["page_size"] == ["7"], f"page_size 期望 7，实为 {q.get('page_size')}")
    _ok(q["begin_date"] == ["2025/01/01 00:00:00"],
        f"begin_date 错误：{q.get('begin_date')}")
    _ok(q["end_date"] == ["2025/01/02 00:00:00"],
        f"end_date 错误：{q.get('end_date')}")
    _ok(q["date_type"] == ["21"], f"date_type 期望 21，实为 {q.get('date_type')}")


def test_collect_product_videos():
    sess = _FakeRankSession()
    res = compass_rank.collect_product_videos(
        sess, product_id="3456789", begin_date="2025-01-01", end_date="2025-01-02",
        page_size=10,
    )
    _ok(sess.pages == [1, 2], f"翻页页码应为 [1, 2]，实为 {sess.pages}")
    _ok(res["pages"] == 2, f"pages 期望 2，实为 {res['pages']}")
    _ok(res["rows"] == 20, f"rows 期望 20，实为 {res['rows']}")
    _ok(res["total"] == 20, f"total 期望 20，实为 {res['total']}")
    refs = [v["video_ref"] for v in res["videos"]]
    _ok(len(refs) == len(set(refs)), f"video_ref 未去重：{refs}")
    _ok(len(refs) == 11, f"videos 期望 11（10 + 1 新），实为 {len(refs)}")
    _ok("r10" in refs, "第二页新 ref r10 未被收集")
    _ok(refs.count("r1") == 1, f"重复 ref r1 出现 {refs.count('r1')} 次")


# ======================================================================
# 2) storage plans
# ======================================================================
def test_plans_table_exists():
    storage.init_db()
    with storage.conn() as c:
        row = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='plans'"
        ).fetchone()
    _ok(row is not None, "init_db 后 plans 表不存在")


def test_plans_roundtrip():
    storage.init_db()
    tid = "nextstep_" + uuid.uuid4().hex
    details = [
        {"ebpid": "EBP1", "advertiser_id": "ADV1", "ad_id": "A100",
         "ad_name": "计划一", "product_id": "P9001", "product_name": "商品一",
         "goods_len": 3, "orders": 12, "net_orders": 9,
         "cost": 123.45, "gmv": 999.0, "net_gmv": 800.5,
         "net_roi": 6.48, "refund_rate": "12.5%"},
        {"ebpid": "EBP1", "advertiser_id": "ADV2", "ad_id": "A200",
         "ad_name": "计划二", "product_id": "P9002", "product_name": "商品二",
         "goods_len": 1, "orders": 4, "net_orders": 3,
         "cost": 20.0, "gmv": 66.0, "net_gmv": 60.0,
         "net_roi": 3.0, "refund_rate": "0%"},
    ]
    try:
        storage.replace_plans(tid, details)
        rows = storage.list_plans(tid)
        _ok(len(rows) == 2, f"plans 期望 2 行，实为 {len(rows)}")
        by_ad = {r["ad_id"]: r for r in rows}
        _ok(set(by_ad) == {"A100", "A200"}, f"ad_id 集合不符：{set(by_ad)}")
        a = by_ad["A100"]
        _ok(a["product_id"] == "P9001", f"product_id 往返错误：{a['product_id']}")
        _ok(a["net_orders"] == 9, f"net_orders 往返错误：{a['net_orders']}")
        _ok(a["goods_len"] == 3, f"goods_len 往返错误：{a['goods_len']}")
        _ok(a["orders"] == 12, f"orders 往返错误：{a['orders']}")
        _ok(abs(a["cost"] - 123.45) < 1e-6, f"cost 往返错误：{a['cost']}")
        b = by_ad["A200"]
        _ok(b["product_id"] == "P9002" and b["net_orders"] == 3 and b["goods_len"] == 1,
            f"第二行往返错误：{b}")
    finally:
        with storage.conn() as c:
            c.execute("DELETE FROM plans WHERE task_id=?", (tid,))
        _ok(storage.list_plans(tid) == [], "plans 临时记录未清理干净")


# ======================================================================
# 3) org_accounts
# ======================================================================
class _FakeAccountSession:
    def __init__(self):
        self.offsets = []

    def fetch_json(self, url, method=None, body=None, headers=None, timeout=None):
        offset = (body or {}).get("offset")
        self.offsets.append(offset)
        if offset == 1:
            lst = [
                {"advertiser_id": "111", "advertiser_name": "账户A", "metrics": {
                    "total_order_settle_count_for_roi2_1h": 5,
                    "total_pay_order_count_for_roi2": 10,
                    "stat_cost_for_roi2": 100.5}},
                {"advertiser_id": "222", "advertiser_name": "账户B", "metrics": {
                    "total_order_settle_count_for_roi2_1h": 3,
                    "total_pay_order_count_for_roi2": 7,
                    "stat_cost_for_roi2": 50}},
            ]
        elif offset == 2:
            lst = [
                {"advertiser_id": "333", "advertiser_name": "账户C", "metrics": {
                    "total_order_settle_count_for_roi2_1h": 1,
                    "total_pay_order_count_for_roi2": 2,
                    "stat_cost_for_roi2": 10.25}},
            ]
        else:
            lst = []
        return {"code": 0, "data": {"list": lst}}


def test_org_accounts_api():
    sess = _FakeAccountSession()
    accts = org_accounts.list_org_accounts_api(
        sess, ebpid="1882116518241356", biz_date="2025-01-02", page_limit=2,
    )
    _ok(sess.offsets == [1, 2], f"翻页请求 offset 应为 [1, 2]，实为 {sess.offsets}")
    _ok(len(accts) == 3, f"账户数期望 3，实为 {len(accts)}")
    by_id = {a["advertiser_id"]: a for a in accts}
    _ok(set(by_id) == {"111", "222", "333"}, f"advertiser_id 集合不符：{set(by_id)}")
    a = by_id["111"]
    _ok(a["net_orders"] == 5, f"账户A net_orders 期望 5，实为 {a['net_orders']}")
    _ok(a["orders"] == 10, f"账户A orders 期望 10，实为 {a['orders']}")
    _ok(abs(a["cost"] - 100.5) < 1e-6, f"账户A cost 错误：{a['cost']}")
    _ok(a["name"] == "账户A", f"账户A name 错误：{a['name']}")
    b = by_id["222"]
    _ok(b["net_orders"] == 3 and b["orders"] == 7 and abs(b["cost"] - 50) < 1e-6,
        f"账户B 指标错误：{b}")
    c = by_id["333"]
    _ok(c["net_orders"] == 1 and c["orders"] == 2 and abs(c["cost"] - 10.25) < 1e-6,
        f"账户C 指标错误：{c}")


# ======================================================================
# 4) config 默认值
# ======================================================================
def test_config_defaults():
    # 断开可能存在的覆盖变量，reload 得到“未设置 env 时”的默认值。
    saved = {k: os.environ.pop(k, None) for k in (
        "JULIANG_VIDEOS_PER_PRODUCT", "JULIANG_DB",
    )}
    try:
        importlib.reload(config)
        vpp = config.VIDEOS_PER_PRODUCT
        _ok(isinstance(vpp, int), f"VIDEOS_PER_PRODUCT 应为 int，实为 {type(vpp)}")
        _ok(vpp == 0, f"VIDEOS_PER_PRODUCT 默认值期望 0（不限），实为 {vpp}")
        _ok(config.RANK_CATEGORY_PATH == "服饰内衣/服装/全部",
            f"RANK_CATEGORY_PATH 默认值错误：{config.RANK_CATEGORY_PATH!r}")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
        importlib.reload(config)

    # compass_rank 模块内的类目固定为「服饰内衣/服装/全部」。
    _ok(compass_rank.DEFAULT_CATEGORY_PATH == ("服饰内衣", "服装", "全部"),
        "compass_rank DEFAULT_CATEGORY_PATH 期望 服饰内衣/服装/全部")


def main():
    test_rank_url()
    test_collect_product_videos()
    test_plans_table_exists()
    test_plans_roundtrip()
    test_org_accounts_api()
    test_config_defaults()
    print("TEST OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as e:
        print(f"TEST FAILED: {e}")
        raise
