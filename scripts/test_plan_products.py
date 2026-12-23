"""纯逻辑测试：plan_products 往返 + 多商品展开（不启动浏览器）。

运行：python -I scripts/test_plan_products.py
"""
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

_TMP = tempfile.mkdtemp(prefix="pp_test_")
os.environ["JULIANG_DB"] = os.path.join(_TMP, "test.db")

from app import storage  # noqa: E402
from app.workers_py import fetch_qianchuan as fq  # noqa: E402


def _ok(cond, msg):
    if not cond:
        raise AssertionError(msg)


def test_roundtrip():
    storage.init_db()
    task_id = "T-PP-1"
    rows = [
        {"ebpid": "E1", "advertiser_id": "A1", "ad_id": "AD1",
         "product_id": "P1", "product_name": "商品一", "orders": 10,
         "net_orders": 8, "cost": 12.5, "gmv": 100.0, "seq": 0},
        {"ebpid": "E1", "advertiser_id": "A1", "ad_id": "AD1",
         "product_id": "P2", "product_name": "商品二", "orders": 5,
         "net_orders": 4, "cost": 6.0, "gmv": 50.0, "seq": 1},
        {"ebpid": "E1", "advertiser_id": "A1", "ad_id": "AD2",
         "product_id": "P3", "product_name": "商品三", "orders": 3,
         "net_orders": 3, "cost": 1.0, "gmv": 30.0, "seq": 0},
    ]
    storage.replace_plan_products(task_id, rows)
    got = storage.list_plan_products(task_id)
    _ok(len(got) == 3, "行数错误：%d" % len(got))
    by = {(r["ad_id"], r["product_id"]): r for r in got}
    _ok(by[("AD1", "P1")]["orders"] == 10 and by[("AD1", "P1")]["seq"] == 0,
        "P1 往返错误：%r" % (by.get(("AD1", "P1")),))
    _ok(by[("AD1", "P2")]["net_orders"] == 4 and by[("AD1", "P2")]["gmv"] == 50.0,
        "P2 往返错误")
    _ok(by[("AD2", "P3")]["product_name"] == "商品三", "P3 往返错误")
    # 重跑覆盖：只留一行
    storage.replace_plan_products(task_id, [rows[0]])
    _ok(len(storage.list_plan_products(task_id)) == 1, "重跑未覆盖旧数据")


def test_multi_expand():
    row = {"product_id": "P-FIRST", "product_name": "首个", "orders": 9,
           "net_orders": 7, "cost": 3.0, "gmv": 90.0}
    # 1) 接口多商品列表（含分商品指标）
    it = {"ad_goods_list": [
        {"product_id": "P1", "product_name": "A", "orders": 6, "gmv": 60},
        {"product_id": "P2", "product_name": "B", "orders": 3, "gmv": 30},
    ]}
    ps = fq._extract_products(it, row)
    _ok([p["product_id"] for p in ps] == ["P1", "P2"], "多商品展开错误：%r" % (ps,))
    _ok(ps[0]["orders"] == 6 and ps[1]["orders"] == 3, "分商品指标未采用")

    # 2) 仅 ID 列表：首商品沿用计划级指标，其余为 0
    ps2 = fq._extract_products({"ad_goods_ids": ["X1", "X2", "X3"]}, row)
    _ok([p["product_id"] for p in ps2] == ["X1", "X2", "X3"], "ID 列表展开错误")
    _ok(ps2[0]["orders"] == 9 and ps2[1]["orders"] == 0, "首商品指标回填错误")

    # 3) 无多商品字段：只含首商品（沿用计划级指标）
    ps3 = fq._extract_products({}, row)
    _ok(len(ps3) == 1 and ps3[0]["product_id"] == "P-FIRST" and ps3[0]["orders"] == 9,
        "单商品兜底错误：%r" % (ps3,))


if __name__ == "__main__":
    test_roundtrip()
    test_multi_expand()
    print("TEST OK")
