"""罗盘额度探测：按每个用户自己的标签/登录态直查 get_view_quota。

每个 Chrome 用户是独立账号（可能同名/同 shop_id），额度必须各自实测，不能串用。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.browser import shop_channels  # noqa: E402
from app.browser.compass_accounts import (  # noqa: E402
    _quota_source, build_profile_views, parse_preview_remaining, sanitize_preview_remaining,
)


class _FakeTab:
    def __init__(self, name: str, remaining: int | str) -> None:
        self.name = name
        self.remaining = remaining


class _FakeSession:
    def __init__(self, by_tab: dict[str, int], fail: bool = False) -> None:
        self.by_tab = by_tab
        self.fail = fail
        self.calls: list[tuple[str, str]] = []

    def fetch_json(self, url: str, method: str = "GET", timeout: int = 0, tab=None, **_kw):
        self.calls.append((url, getattr(tab, "name", "")))
        if self.fail:
            raise RuntimeError("xhr timeout")
        if shop_channels.QUOTA_API_PATH in url:
            for name, rem in self.by_tab.items():
                if getattr(tab, "name", "") == name:
                    return {"data": {"remaining_cnt": rem}, "st": 0}
            return {"data": {"remaining_cnt": 0}, "st": 0}
        return {}


class QuotaApiProbeTest(unittest.TestCase):
    def test_each_profile_tab_gets_its_own_remaining(self) -> None:
        s = _FakeSession({"Profile 6": 199, "Profile 1": 0})
        t6 = _FakeTab("Profile 6", 199)
        t1 = _FakeTab("Profile 1", 0)
        self.assertEqual(shop_channels._probe_remaining_by_cached_ref(s, t6, "309413730"),
                         (199, "quota_api"))
        self.assertEqual(shop_channels._probe_remaining_by_cached_ref(s, t1, "309413730"),
                         (0, "quota_api"))
        # 每次都用各自标签发请求，且不消耗 ref 回退逻辑
        self.assertEqual([c[1] for c in s.calls], ["Profile 6", "Profile 1"])

    def test_numeric_string_supported(self) -> None:
        class _S:
            def fetch_json(self, *_a, **_kw):
                return {"data": {"remaining_cnt": "88"}, "st": 0}

        self.assertEqual(shop_channels._probe_remaining_by_quota_api(_S(), _FakeTab("x", 88)),
                         (88, "quota_api"))

    def test_api_failure_falls_back_to_ref(self) -> None:
        s = _FakeSession({}, fail=True)
        with mock.patch("app.storage.latest_video_ref_by_shop", return_value="ref-x"):
            with mock.patch("app.storage.latest_video_ref_any", return_value=None):
                # API 异常后尝试 ref 回退；假 session 的普通请求返回 {} 无 remaining_cnt
                rem, src = shop_channels._probe_remaining_by_cached_ref(
                    s, _FakeTab("Profile 1", 0), "309413730")
        self.assertIsNone(rem)
        self.assertEqual(src, "")


class QuotaActualValueAndSourceTest(unittest.TestCase):
    """实际实时探测返回多少就保留多少；来源不能把接口/实测误标成 ledger。"""

    def test_sanitize_keeps_actual_value_and_rejects_abnormal(self) -> None:
        self.assertEqual(sanitize_preview_remaining(198), 198)
        self.assertEqual(sanitize_preview_remaining(" 88 "), 88)
        self.assertEqual(sanitize_preview_remaining(0), 0)
        self.assertEqual(sanitize_preview_remaining(9999), 9999)
        self.assertEqual(sanitize_preview_remaining("9999"), 9999)
        self.assertIsNone(sanitize_preview_remaining(-1))
        self.assertIsNone(sanitize_preview_remaining(True))
        self.assertIsNone(sanitize_preview_remaining("abc"))

    def test_parse_page_returns_actual_number(self) -> None:
        # 页面解析不设阈值：页面显示多少就返回多少，拿不到才是 None
        self.assertEqual(parse_preview_remaining("今日剩余可预览视频数量：9999"), 9999)
        self.assertEqual(parse_preview_remaining("今日剩余可预览视频数量：198"), 198)
        self.assertIsNone(parse_preview_remaining("页面没有额度文案"))
        self.assertIsNone(parse_preview_remaining(""))

    def test_quota_api_returns_actual_returned_value(self) -> None:
        class _S:
            def __init__(self, payload):
                self.payload = payload

            def fetch_json(self, *_a, **_kw):
                return self.payload

        # 接口实际返回多少就按多少展示，不擅自把 9999 改成未知
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"remaining_cnt": 9999}, "st": 0}), _FakeTab("x", 0)),
            (9999, "quota_api"))
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"view_quota": 77}, "st": 0}), _FakeTab("x", 0)),
            (77, "quota_api"))
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"quota": 888}, "st": 0}), _FakeTab("x", 0)),
            (888, "quota_api"))
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"total_cnt": 200, "used_cnt": 20}, "st": 0}), _FakeTab("x", 0)),
            (180, "quota_api"))

    def test_probe_falls_back_to_single_live_entity_call_and_keeps_actual(self) -> None:
        class _S:
            def __init__(self):
                self.calls = []

            def fetch_json(self, url, **kw):
                self.calls.append(url)
                if shop_channels.QUOTA_API_PATH in url:
                    return {"data": {}, "st": 1}
                return {"remaining_cnt": 9999, "status": 0}

        s = _S()
        with mock.patch("app.storage.latest_video_ref_by_shop", return_value="ref-1"), \
                mock.patch("app.storage.latest_video_ref_any", return_value="ref-1"):
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s, _FakeTab("Profile 1", 0), "309413730")
        self.assertEqual((rem, src), (9999, "entity_ref"))
        # 额度接口失败后才真实调用一次 entity_by_ref，且只调用一次
        self.assertEqual(len(s.calls), 2)

    def test_source_labels_not_ledger_for_live_records(self) -> None:
        self.assertEqual(_quota_source("source=page trigger=scan profile=Profile 1"), "page")
        self.assertEqual(_quota_source("live refresh account=Profile 1"), "api")
        self.assertEqual(_quota_source("source=quota_api trigger=scan"), "api")
        self.assertEqual(_quota_source("source=shards account=x task=t"), "api")
        self.assertEqual(_quota_source("source=entity_ref_live"), "api")
        self.assertEqual(_quota_source("legacy import"), "ledger")

    def test_profile_view_shows_actual_value_from_live_probe(self) -> None:
        ids = {"p1": {"ok": True, "shop_id": "1001", "shop_name": "店铺"}}
        qmap = {"profile:p1": {"preview_remaining": 9999,
                               "preview_observed_at": 1798203506,
                               "preview_note": "live refresh account=p1"}}
        views = build_profile_views(
            profile_rows=[{"name": "p1"}], identities=ids, quota_by_key=qmap)
        self.assertEqual(views[0].preview_remaining, 9999)
        self.assertTrue(views[0].switchable)

    def test_profile_view_keeps_page_value_as_is(self) -> None:
        # 页面直接读到的数值不设阈值：页面显示 9999 就展示 9999
        ids = {"p1": {"ok": True, "shop_id": "1001", "shop_name": "店铺"}}
        qmap = {"profile:p1": {"preview_remaining": 9999,
                               "preview_observed_at": 1798203506,
                               "preview_note": "source=page trigger=scan profile=p1"}}
        views = build_profile_views(
            profile_rows=[{"name": "p1"}], identities=ids, quota_by_key=qmap)
        self.assertEqual(views[0].preview_remaining, 9999)
        self.assertEqual(views[0].quota_source, "page")


if __name__ == "__main__":
    unittest.main()
