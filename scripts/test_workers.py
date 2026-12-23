"""离线单元测试：三个 worker 的纯 / 可推导函数。

用法（项目根目录）：
  python -I scripts/test_workers.py

约束：
- 不联网、不启动浏览器、不 import DrissionPage（用 FakeSession 顶替）。
- `python -I` 是隔离模式：脚本目录不会自动进 sys.path，这里手动把项目根加入。
- 覆盖：
    fetch_qianchuan: _day_range_seconds / _to_float / _to_int / fetch_qianchuan 全量聚合
    download_videos: _parse_videos / _d2c / _joinp
    download_compass: _decode_value / _extract_row / _d2c / _joinp

全部通过后打印 WORKER TESTS OK；失败则断言抛出（非零退出）。
"""
import json
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

# 1) 隔离模式下把项目根加入 sys.path（必须在 import app 之前）。
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.workers_py import fetch_qianchuan as fq  # noqa: E402
from app.workers_py import download_videos as dv  # noqa: E402
from app.workers_py import download_compass as dc  # noqa: E402


# --------------------------------------------------------------------------
# 假 session：只有 goto / fetch_json / fetch_text / text，不发任何网络请求。
# --------------------------------------------------------------------------
class FakeSession:
    """按 URL 片段返回预设数据的最小会话对象。

    fetch_json 的分派键：
      - get_global_info  -> 登录校验
      - get_roi2_ad_list -> 千川列表（按 body["offset"] 取页）
    """

    def __init__(self, pages=None, login=None, list_ok=True):
        self.pages = pages or {}
        self.login = login if login is not None else {
            "code": 0,
            "data": {"coreUser": {"name": "X"}},
        }
        self.list_ok = list_ok
        self.goto_calls = []
        self.list_offsets = []  # 实际请求过的页号
        self.other_calls = []

    def goto(self, url, timeout=0, **_kw):
        self.goto_calls.append(url)

    def text(self):
        return ""

    def fetch_text(self, url, **_kw):
        return ""

    def fetch_json(self, url, method=None, body=None, headers=None, timeout=0):
        if "get_global_info" in url:
            return self.login
        if "get_roi2_ad_list" in url:
            off = (body or {}).get("offset")
            self.list_offsets.append(off)
            if not self.list_ok:
                return {"code": 500, "msg": "boom"}
            return {"code": 0, "data": {"list": self.pages.get(off, [])}}
        self.other_calls.append(url)
        return {}


@contextmanager
def no_sleep(module):
    """临时替换 worker 模块里的 time.sleep，避免真实等待。"""
    orig = module.time
    module.time = types.SimpleNamespace(sleep=lambda *_a, **_k: None)
    try:
        yield
    finally:
        module.time = orig


def _qc_row(pid, name, account, adv, ad_id, orders, cost, gmv, goods_len=1):
    return {
        "ad_goods_first_id": pid,
        "ad_goods_first_name": name,
        "roi2_anchor_name": account,
        "advertiser_id": adv,
        "ad_id": ad_id,
        "ad_name": "计划-" + ad_id,
        "ad_goods_lenth": str(goods_len),
        "metrics": {
            "total_pay_order_count_for_roi2": str(orders),
            "stat_cost_for_roi2": str(cost),
            "total_pay_order_gmv_for_roi2": str(gmv),
        },
    }


# ==========================================================================
# fetch_qianchuan
# ==========================================================================
class TestFetchQianchuanHelpers(unittest.TestCase):
    def test_day_range_seconds(self):
        got = fq._day_range_seconds("2025-01-02")
        start = datetime(2025, 1, 2, 0, 0, 0)
        end = start + timedelta(days=1)
        self.assertEqual(got, (str(int(start.timestamp())), str(int(end.timestamp()))))
        self.assertEqual(int(got[1]) - int(got[0]), 86400)
        self.assertLess(int(got[0]), int(got[1]))

    def test_to_float(self):
        self.assertEqual(fq._to_float("1.5"), 1.5)
        self.assertEqual(fq._to_float(2), 2.0)
        self.assertEqual(fq._to_float("abc"), 0.0)
        self.assertEqual(fq._to_float(None), 0.0)
        self.assertEqual(fq._to_float(""), 0.0)
        # JS `parseFloat(x) || 0` 语义：值为 0 时落到默认值
        self.assertEqual(fq._to_float(0), 0.0)
        self.assertEqual(fq._to_float(0, 9.0), 9.0)
        self.assertEqual(fq._to_float("bad", 7.0), 7.0)

    def test_to_int(self):
        self.assertEqual(fq._to_int("3.9"), 3)  # 截断，同 parseInt 取整部分
        self.assertEqual(fq._to_int("5"), 5)
        self.assertEqual(fq._to_int("abc"), 0)
        self.assertEqual(fq._to_int(None), 0)
        self.assertEqual(fq._to_int("0"), 0)
        self.assertEqual(fq._to_int("0", 7), 7)  # 0 落默认
        self.assertEqual(fq._to_int("bad", 3), 3)


class TestFetchQianchuanAggregation(unittest.TestCase):
    def _run(self, page):
        tmp = tempfile.mkdtemp(prefix="juliang_qc_")
        out_json = str(Path(tmp) / "qc.json")
        sess = FakeSession(pages={1: page})
        with no_sleep(fq):
            result = fq.fetch_qianchuan(sess, ebpid="999", date="2025-01-02", out_json=out_json)
        return sess, result, out_json

    def test_stop_on_zero_orders_and_aggregate(self):
        page = [
            _qc_row("P1", "商品一", "账号A", "ADV1", "ad1", 5, 10.0, 100.0, 1),
            _qc_row("P1", "商品一", "账号B", "ADV2", "ad2", 3, 5.0, 60.0, 2),
            _qc_row("P2", "商品二", "账号A", "ADV1", "ad3", 2, 8.0, 20.0, 1),
            _qc_row("P9", "不该出现", "账号Z", "ADV9", "ad4", 0, 1.0, 1.0, 1),  # orders=0 -> 停止
            _qc_row("P8", "也被丢弃", "账号Y", "ADV8", "ad5", 0, 1.0, 1.0, 1),  # 0 出单 -> 丢弃
        ]
        sess, result, out_json = self._run(page)

        # 登录校验：只请求了第 1 页（orders=0 已触发停止，不再翻页）；账户核对再取一遍第 1 页
        self.assertEqual(sess.list_offsets, [1, 1])

        # summary
        s = result["summary"]
        self.assertEqual(s["plan_rows"], 3)
        self.assertEqual(s["unique_products"], 2)
        self.assertEqual(s["accounts"], 2)
        self.assertEqual(s["multi_goods_plans"], 1)  # 仅 ad2 的 goods_len=2

        # details 排序：订单降序，同订单按消耗降序；P9/P8 不应出现
        details = result["details"]
        self.assertEqual([d["ad_id"] for d in details], ["ad1", "ad2", "ad3"])
        self.assertEqual(details[0]["product_id"], "P1")
        self.assertEqual(details[0]["orders"], 5)
        self.assertEqual(details[0]["cost"], 10.0)
        self.assertEqual(details[1]["goods_len"], 2)

        # uniqueProducts：按订单降序；accounts/advertiser_ids 用 ";" 连接并排序
        ups = result["uniqueProducts"]
        self.assertEqual([u["product_id"] for u in ups], ["P1", "P2"])
        p1 = ups[0]
        self.assertEqual(p1["accounts"], "账号A;账号B")
        self.assertEqual(p1["advertiser_ids"], "ADV1;ADV2")
        self.assertEqual(p1["orders"], 8)
        self.assertEqual(p1["cost"], 15.0)
        self.assertEqual(p1["gmv"], 160.0)
        self.assertEqual(p1["plans"], 2)
        p2 = ups[1]
        self.assertEqual(p2["accounts"], "账号A")
        self.assertEqual(p2["advertiser_ids"], "ADV1")
        self.assertEqual(p2["orders"], 2)
        self.assertEqual(p2["plans"], 1)

        # accounts：按订单降序
        accts = result["accounts"]
        self.assertEqual([a["advertiser_id"] for a in accts], ["ADV1", "ADV2"])
        a1 = accts[0]
        self.assertEqual(a1["account"], "账号A")
        self.assertEqual(a1["plan_rows"], 2)
        self.assertEqual(a1["unique_products"], 2)
        self.assertEqual(a1["orders"], 7)
        self.assertEqual(a1["cost"], 18.0)
        self.assertEqual(a1["gmv"], 120.0)
        a2 = accts[1]
        self.assertEqual(a2["plan_rows"], 1)
        self.assertEqual(a2["orders"], 3)
        self.assertEqual(a2["unique_products"], 1)

        # 元数据 + 落盘文件与返回值一致
        self.assertEqual(result["ebpid"], "999")
        self.assertEqual(result["date"], "2025-01-02")
        self.assertIn("startTime", result)
        self.assertIn("endTime", result)
        with open(out_json, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), result)

    def test_stop_on_short_page(self):
        page = [
            _qc_row("P1", "商品一", "账号A", "ADV1", "ad1", 4, 1.0, 5.0),
            _qc_row("P2", "商品二", "账号A", "ADV1", "ad2", 2, 1.0, 3.0),
            _qc_row("P3", "商品三", "账号A", "ADV1", "ad3", 1, 1.0, 2.0),
        ]
        sess, result, _ = self._run(page)
        self.assertEqual(sess.list_offsets, [1, 1])  # 短页即停；账户核对再取一遍
        self.assertEqual(result["summary"]["plan_rows"], 3)

    def test_pagination_page2_shorter(self):
        # page1 满 PAGE_LIMIT（全部 orders>0）才会继续请求 page2
        page1 = [
            _qc_row(f"P{i}", f"商品{i}", "账号A", "ADV1", f"ad{i}", 2, 1.0, 2.0)
            for i in range(fq.PAGE_LIMIT)
        ]
        page2 = [
            _qc_row("Q1", "尾一", "账号A", "ADV1", "adq1", 1, 1.0, 1.0),
            _qc_row("Q2", "尾二", "账号A", "ADV1", "adq2", 1, 1.0, 1.0),
        ]  # 短于 PAGE_LIMIT -> 停止
        tmp = tempfile.mkdtemp(prefix="juliang_qc_")
        out_json = str(Path(tmp) / "qc.json")
        sess = FakeSession(pages={1: page1, 2: page2})
        with no_sleep(fq):
            result = fq.fetch_qianchuan(sess, ebpid="999", date="2025-01-02", out_json=out_json)

        self.assertEqual(sess.list_offsets, [1, 2, 1, 2])  # 明细 + 账户核对各翻两页
        self.assertEqual(result["summary"]["plan_rows"], fq.PAGE_LIMIT + 2)
        self.assertEqual(result["summary"]["unique_products"], fq.PAGE_LIMIT + 2)
        self.assertEqual(result["summary"]["accounts"], 1)

    def test_not_logged_in(self):
        tmp = tempfile.mkdtemp(prefix="juliang_qc_")
        out_json = str(Path(tmp) / "qc.json")
        sess = FakeSession(pages={1: []}, login={"code": 0, "data": {}})
        with no_sleep(fq), self.assertRaises(RuntimeError):
            fq.fetch_qianchuan(sess, ebpid="999", date="2025-01-02", out_json=out_json)


# ==========================================================================
# download_videos
# ==========================================================================
class TestDownloadVideosHelpers(unittest.TestCase):
    def test_d2c(self):
        self.assertEqual(dv._d2c("2025-01-02"), "2025/01/02 00:00:00")
        self.assertEqual(dv._d2c("2024-12-31"), "2024/12/31 00:00:00")

    def test_joinp(self):
        self.assertEqual(dv._joinp("a", "b", "c"), "a/b/c")
        self.assertEqual(dv._joinp("dir\\sub", "x.mp4"), "dir/sub/x.mp4")
        self.assertEqual(dv._joinp("a/", "/b"), "a/b")  # 折叠重复斜杠
        self.assertEqual(dv._joinp("out", "P1", "v.mp4"), "out/P1/v.mp4")


# ==========================================================================
# download_compass
# ==========================================================================
class TestDownloadCompassHelpers(unittest.TestCase):
    def test_decode_value(self):
        self.assertIsNone(dc._decode_value(None))
        # value_str 优先（即使同时有 value/unit）
        self.assertEqual(dc._decode_value({"value_str": "12.5", "value": 999, "unit": 3}), "12.5")
        # unit=3 -> ÷100
        self.assertEqual(dc._decode_value({"unit": 3, "value": 12345}), 123.45)
        # unit=4 -> 原值
        self.assertEqual(dc._decode_value({"unit": 4, "value": 7}), 7)
        # 其它 unit -> 原值
        self.assertEqual(dc._decode_value({"unit": 1, "value": 8}), 8)
        self.assertEqual(dc._decode_value({"value": 5}), 5)
        # 非数字此时回落原值（TypeError 分支）
        self.assertEqual(dc._decode_value({"unit": 3, "value": "abc"}), "abc")
        # 非 dict 原样返回
        self.assertEqual(dc._decode_value(5), 5)

    def _row(self):
        return {
            "cell_info": {
                "metrics": {
                    # cell 内是 index_values 节点，键名以 _index_values 结尾
                    "pay_cnt_index_values": {
                        "index_values": {
                            "value": {"unit": 4, "value": 7},
                            "out_period_ratio": {"value_str": "0.10"},
                        }
                    },
                    "pay_amt_index_values": {
                        "index_values": {
                            "value": {"unit": 3, "value": 12345},  # -> 123.45
                            "out_period_ratio": {"value_str": "0.05"},
                        }
                    },
                    "pay_ucnt_index_values": {
                        "index_values": {"value": {"unit": 4, "value": 6}}
                    },
                    "product_click_ucnt_rate_index_values": {
                        "index_values": {"value": {"value_str": "8.8"}}
                    },
                },
                "product": {
                    "product_id_value": {"value": {"value_str": "P1"}},
                    "product_name_value": {"value": {"value_str": "商品一"}},
                    "product_price_value": {"value": {"unit": 3, "value": 9900}},  # -> 99.0
                    "product_detail_h5_url_value": {
                        "value": {"value_str": "https://x/p/P1"}
                    },
                },
            }
        }

    def test_extract_row(self):
        out = dc._extract_row(self._row())
        m = out["metrics"]
        self.assertEqual(m["pay_cnt"], 7)
        self.assertEqual(m["pay_amt"], 123.45)
        self.assertEqual(m["pay_ucnt"], 6)
        self.assertEqual(m["product_click_ucnt_rate"], "8.8")
        # ratios（仅带 out_period_ratio 的指标）
        self.assertEqual(out["ratios"]["pay_cnt"], "0.10")
        self.assertEqual(out["ratios"]["pay_amt"], "0.05")
        self.assertNotIn("pay_ucnt", out["ratios"])
        # 商品信息
        self.assertEqual(out["product_id"], "P1")
        self.assertEqual(out["product_name"], "商品一")
        self.assertEqual(out["price"], 99.0)
        self.assertEqual(out["detail_url"], "https://x/p/P1")
        # 结构齐全
        for k in ("metrics", "ratios", "extra"):
            self.assertIn(k, out)

    def test_extract_row_missing_product(self):
        out = dc._extract_row({"cell_info": {}})
        self.assertEqual(out["product_id"], "")
        self.assertEqual(out["product_name"], "")
        self.assertIsNone(out["price"])
        self.assertEqual(out["detail_url"], "")
        self.assertEqual(out["metrics"], {})

    def test_extract_row_extra_branch(self):
        # 非 index_values、但 cell 带 dict value -> 落入 extra
        row = {"cell_info": {"misc": {"some_extra": {"value": {"unit": 4, "value": 9}}}}}
        out = dc._extract_row(row)
        self.assertEqual(out["extra"]["some_extra"], 9)

    def test_d2c(self):
        self.assertEqual(dc._d2c("2025-03-04"), "2025/03/04 00:00:00")

    def test_joinp(self):
        self.assertEqual(dc._joinp("out", "商品卡数据_P1.json"), "out/商品卡数据_P1.json")
        self.assertEqual(dc._joinp("dir\\sub", "x.json"), "dir/sub/x.json")
        self.assertEqual(dc._joinp("a/", "/b"), "a/b")


def main() -> int:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for cls in (
        TestFetchQianchuanHelpers,
        TestFetchQianchuanAggregation,
        TestDownloadVideosHelpers,
        TestDownloadCompassHelpers,
    ):
        suite.addTests(loader.loadTestsFromTestCase(cls))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.wasSuccessful():
        print("WORKER TESTS OK")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
