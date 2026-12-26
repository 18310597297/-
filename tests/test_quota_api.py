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
from app.workers_py import download_shards  # noqa: E402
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
        with mock.patch("app.storage.latest_video_ref_by_shop", return_value=None), \
                mock.patch("app.storage.latest_video_ref_any", return_value=None):
            self.assertEqual(shop_channels._probe_remaining_by_cached_ref(s, t6, "309413730"),
                             (199, "quota_api"))
            self.assertEqual(shop_channels._probe_remaining_by_cached_ref(s, t1, "309413730"),
                             (0, "quota_api"))
        # 没有可用 ref 时回退额度接口，每次都用各自标签发请求
        self.assertEqual([c[1] for c in s.calls], ["Profile 6", "Profile 1"])

    def test_entity_probe_consumes_once_and_returns_actual_199(self) -> None:
        class _S:
            def __init__(self):
                self.calls = []

            def fetch_json(self, url, **kw):
                self.calls.append(url)
                if shop_channels.QUOTA_API_PATH in url:
                    # 额度接口字段含义不明（quota=10）不能当剩余额度，也不能抢先返回
                    return {"data": {"quota": 10, "view_quota": 10}, "st": 0}
                return {"remaining_cnt": 199, "status": 0}

        s = _S()
        with mock.patch("app.storage.latest_video_ref_by_shop", return_value="ref-1"), \
                mock.patch("app.storage.latest_video_ref_any", return_value="ref-1"):
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s, _FakeTab("Profile 1", 0), "309413730")
        self.assertEqual((rem, src), (199, "entity_ref"))
        # 优先实际调用一次 entity_by_ref 消耗1次拿真实值，不调用含义不明的额度接口
        self.assertEqual(len(s.calls), 1)
        self.assertNotIn(shop_channels.QUOTA_API_PATH, s.calls[0])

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
    """真实接口返回的实际额度原样使用；9999 占位值不算数据，来源不能误标 ledger。"""

    def test_sanitize_keeps_actual_value_and_rejects_placeholder(self) -> None:
        self.assertEqual(sanitize_preview_remaining(198), 198)
        self.assertEqual(sanitize_preview_remaining(" 88 "), 88)
        self.assertEqual(sanitize_preview_remaining(0), 0)
        self.assertIsNone(sanitize_preview_remaining(9999))
        self.assertIsNone(sanitize_preview_remaining("9999"))
        self.assertIsNone(sanitize_preview_remaining(-1))
        self.assertIsNone(sanitize_preview_remaining(True))
        self.assertIsNone(sanitize_preview_remaining("abc"))

    def test_parse_page_ignores_placeholder_and_returns_real_number(self) -> None:
        # 页面显示 9999 视为占位值（不展示），需继续调真实接口；真实数值正常返回
        self.assertIsNone(parse_preview_remaining("今日剩余可预览视频数量：9999"))
        self.assertEqual(parse_preview_remaining("今日剩余可预览视频数量：198"), 198)
        self.assertIsNone(parse_preview_remaining("页面没有额度文案"))
        self.assertIsNone(parse_preview_remaining(""))

    def test_quota_api_returns_actual_value_and_rejects_placeholder(self) -> None:
        class _S:
            def __init__(self, payload):
                self.payload = payload

            def fetch_json(self, *_a, **_kw):
                return self.payload

        # 9999 不是真实接口数据，按未知返回，继续下一次真实探测
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"remaining_cnt": 9999}, "st": 0}), _FakeTab("x", 0)),
            (None, ""))
        # view_quota/quota 含义不明（可能返回配置值 10），不能当剩余额度
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"view_quota": 10}, "st": 0}), _FakeTab("x", 0)),
            (None, ""))
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"quota": 10}, "st": 0}), _FakeTab("x", 0)),
            (None, ""))
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"remaining_cnt": 199}, "st": 0}), _FakeTab("x", 0)),
            (199, "quota_api"))
        self.assertEqual(
            shop_channels._probe_remaining_by_quota_api(
                _S({"data": {"total_cnt": 200, "used_cnt": 20}, "st": 0}), _FakeTab("x", 0)),
            (180, "quota_api"))

    def test_probe_falls_back_to_single_live_entity_call_with_actual_value(self) -> None:
        class _S:
            def __init__(self):
                self.calls = []

            def fetch_json(self, url, **kw):
                self.calls.append(url)
                if shop_channels.QUOTA_API_PATH in url:
                    return {"data": {}, "st": 1}
                return {"remaining_cnt": 173, "status": 0}

        s = _S()
        with mock.patch("app.storage.latest_video_ref_by_shop", return_value="ref-1"), \
                mock.patch("app.storage.latest_video_ref_any", return_value="ref-1"):
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s, _FakeTab("Profile 1", 0), "309413730")
        self.assertEqual((rem, src), (173, "entity_ref"))
        # 直接真实调用一次 entity_by_ref，返回实际值且只调用一次
        self.assertEqual(len(s.calls), 1)
        self.assertNotIn(shop_channels.QUOTA_API_PATH, s.calls[0])

    def test_source_labels_not_ledger_for_live_records(self) -> None:
        self.assertEqual(_quota_source("source=page trigger=scan profile=Profile 1"), "page")
        self.assertEqual(_quota_source("live refresh account=Profile 1"), "api")
        self.assertEqual(_quota_source("source=quota_api trigger=scan"), "api")
        self.assertEqual(_quota_source("source=shards account=x task=t"), "api")
        self.assertEqual(_quota_source("source=entity_ref_live"), "api")
        self.assertEqual(_quota_source("legacy import"), "ledger")

    def test_profile_view_ignores_placeholder_9999(self) -> None:
        ids = {"p1": {"ok": True, "shop_id": "1001", "shop_name": "店铺"}}
        qmap = {"profile:p1": {"preview_remaining": 9999,
                               "preview_observed_at": 1798203506,
                               "preview_note": "live refresh account=p1"}}
        views = build_profile_views(
            profile_rows=[{"name": "p1"}], identities=ids, quota_by_key=qmap)
        self.assertIsNone(views[0].preview_remaining)
        self.assertTrue(views[0].switchable)

    def test_profile_view_shows_real_value(self) -> None:
        ids = {"p1": {"ok": True, "shop_id": "1001", "shop_name": "店铺"}}
        qmap = {"profile:p1": {"preview_remaining": 176,
                               "preview_observed_at": 1798203506,
                               "preview_note": "live refresh account=p1"}}
        views = build_profile_views(
            profile_rows=[{"name": "p1"}], identities=ids, quota_by_key=qmap)
        self.assertEqual(views[0].preview_remaining, 176)
        self.assertEqual(views[0].quota_source, "api")

    def test_unlogged_newer_scan_hides_stale_identity_and_old_quota(self) -> None:
        # 旧身份缓存 ok=True + 旧台账 10；最新扫描明确未登录 → 必须显示未登录、无额度
        ids = {"p1": {"ok": True, "shop_id": "1001", "shop_name": "店铺",
                      "checked_at": 1798200000}}
        report = {"scanned_at": "2026-12-27T00:30:00Z",
                  "profiles": [{"profile": "p1", "scanned_at": "2026-12-27T00:30:00Z",
                                "compass": {"ok": False, "shop": None}}]}
        qmap = {"profile:p1": {"preview_remaining": 10,
                               "preview_observed_at": 1798203506,
                               "preview_note": "source=api"}}
        with mock.patch("app.browser.compass_identity.load_map", return_value=ids), \
                mock.patch("app.browser.compass_accounts.profile_scan.load_report",
                           return_value=report):
            views = build_profile_views(profile_rows=[{"name": "p1"}], quota_by_key=qmap)
        self.assertFalse(views[0].compass_logged_in)
        self.assertIsNone(views[0].quota_key)
        self.assertIsNone(views[0].preview_remaining)
        self.assertFalse(views[0].switchable)

    def test_older_unlogged_scan_does_not_override_newer_login(self) -> None:
        ids = {"p1": {"ok": True, "shop_id": "1001", "shop_name": "店铺",
                      "checked_at": 1798400000}}
        report = {"scanned_at": "2026-12-27T00:30:00Z",
                  "profiles": [{"profile": "p1", "scanned_at": "2026-12-27T00:30:00Z",
                                "compass": {"ok": False, "shop": None}}]}
        qmap = {"profile:p1": {"preview_remaining": 199,
                               "preview_observed_at": 1798401000,
                               "preview_note": "source=api"}}
        with mock.patch("app.browser.compass_identity.load_map", return_value=ids), \
                mock.patch("app.browser.compass_accounts.profile_scan.load_report",
                           return_value=report):
            views = build_profile_views(profile_rows=[{"name": "p1"}], quota_by_key=qmap)
        self.assertTrue(views[0].compass_logged_in)
        self.assertEqual(views[0].preview_remaining, 199)


class ShardProgressQuotaTest(unittest.TestCase):
    """每完成一次下载就按进度事件里的真实剩余额度立即写入台账（动态更新）。"""

    class _Ch:
        key = "profile:P1"
        profile = "Profile 1"
        shop_id = "309413730"
        shop_name = "店铺A"

    def test_progress_event_records_actual_remaining_immediately(self) -> None:
        seen = []
        cb = download_shards._wrap_progress(seen.append, self._Ch())
        with mock.patch("app.storage.record_quota") as rec:
            cb({"phase": "video", "status": "done", "video_id": "v1", "remaining": 198})
            cb({"phase": "video", "status": "done", "video_id": "v2", "remaining": 198})
            cb({"phase": "video", "status": "done", "video_id": "v3", "remaining": 9999})
            cb({"phase": "video", "status": "done", "video_id": "v4", "remaining": 197})
        # 相同值不重复写；9999 占位值不入账；197 立即写入
        self.assertEqual([c.args[1] for c in rec.call_args_list], [198, 197])
        self.assertTrue(all(c.args[0] == "profile:P1" for c in rec.call_args_list))
        # 原进度事件照常转发，并带上通道归属字段
        self.assertEqual(len(seen), 4)
        self.assertEqual(seen[0]["profile"], "Profile 1")
        self.assertEqual(seen[0]["channel"], "profile:P1")

    def test_records_even_without_progress_cb(self) -> None:
        cb = download_shards._wrap_progress(None, self._Ch())
        with mock.patch("app.storage.record_quota") as rec:
            cb({"phase": "video", "status": "done", "remaining": 0})
        self.assertEqual(rec.call_count, 1)
        self.assertEqual(rec.call_args.args[1], 0)


if __name__ == "__main__":
    unittest.main()
