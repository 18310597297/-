"""罗盘额度探测：按每个用户自己的登录态用全新 ref 真实调用 entity_by_ref。

每个 Chrome 用户是独立账号（可能同名/同 shop_id），额度必须各自实测，不能串用；
严禁用竞品查看额度 get_view_quota（固定 10）冒充视频地址余量。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import storage  # noqa: E402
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
        if "entity_by_ref" in url:
            for name, rem in self.by_tab.items():
                if getattr(tab, "name", "") == name:
                    return {"remaining_cnt": rem, "st": 0}
            return {"remaining_cnt": 0, "st": 0}
        return {}


class QuotaApiProbeTest(unittest.TestCase):
    def test_each_profile_tab_gets_its_own_remaining(self) -> None:
        s = _FakeSession({"Profile 6": 199, "Profile 1": 0})
        t6 = _FakeTab("Profile 6", 199)
        t1 = _FakeTab("Profile 1", 0)
        with mock.patch("app.browser.compass_rank.fetch_fresh_ref",
                        side_effect=["ref-p6", "ref-p1"]), \
                mock.patch("app.storage.latest_video_ref_by_shop", return_value=None):
            self.assertEqual(shop_channels._probe_remaining_by_cached_ref(s, t6, "309413730"),
                             (199, "entity_ref_live"))
            self.assertEqual(shop_channels._probe_remaining_by_cached_ref(s, t1, "309413730"),
                             (0, "entity_ref_live"))
        # 每个 profile 用各自标签、各自全新 ref 发请求
        self.assertEqual([c[1] for c in s.calls], ["Profile 6", "Profile 1"])

    def test_entity_probe_consumes_once_and_returns_actual_199(self) -> None:
        class _S:
            def __init__(self):
                self.calls = []

            def fetch_json(self, url, **kw):
                self.calls.append((url, kw.get("body")))
                return {"remaining_cnt": 199, "status": 0}

        s = _S()
        with mock.patch("app.browser.compass_rank.fetch_fresh_ref", return_value="fresh-1"), \
                mock.patch("app.storage.latest_video_ref_by_shop", return_value="ref-1"):
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s, _FakeTab("Profile 1", 0), "309413730")
        self.assertEqual((rem, src), (199, "entity_ref_live"))
        # 优先用全新 ref 实际调用一次 entity_by_ref 消耗1次拿真实值
        self.assertEqual(len(s.calls), 1)
        self.assertIn("entity_by_ref", s.calls[0][0])
        self.assertEqual(s.calls[0][1], {"ref": "fresh-1", "access_type": 1})

    def test_numeric_string_supported(self) -> None:
        class _S:
            def fetch_json(self, *_a, **_kw):
                return {"remaining_cnt": "88", "st": 0}

        self.assertEqual(
            shop_channels._entity_remaining(_S(), _FakeTab("x", 88), "r", "309413730", "test"),
            88)

    def test_api_failure_falls_back_to_ref(self) -> None:
        s = _FakeSession({}, fail=True)
        with mock.patch("app.storage.latest_video_ref_by_shop", return_value="ref-x"):
            # API 异常后尝试 ref 回退；假 session 的普通请求返回 {} 无 remaining_cnt
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s, _FakeTab("Profile 1", 0), "309413730")
        self.assertIsNone(rem)
        self.assertEqual(src, "")


class FreshRefProbeTest(unittest.TestCase):
    """必须用全新 ref 真实调一次接口拿当前值；禁止跨账号/跨天借用旧 ref；禁止只按端口缓存身份。"""

    def test_probe_prefers_fresh_rank_ref_and_calls_entity_once(self) -> None:
        class _S:
            def __init__(self):
                self.calls = []

            def fetch_json(self, url, **kw):
                self.calls.append((url, kw.get("body")))
                return {"remaining_cnt": 199, "st": 0}

        s = _S()
        with mock.patch("app.browser.compass_rank.fetch_fresh_ref", return_value="fresh-ref-1"), \
                mock.patch("app.storage.latest_video_ref_by_shop") as by_shop, \
                mock.patch("app.storage.latest_video_ref_any",
                           side_effect=AssertionError("不得跨账号借 ref")):
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s, _FakeTab("Profile 1", 0), "409413730")
        self.assertEqual((rem, src), (199, "entity_ref_live"))
        self.assertEqual(len(s.calls), 1)
        self.assertEqual(s.calls[0][1], {"ref": "fresh-ref-1", "access_type": 1})
        by_shop.assert_not_called()

    def test_probe_without_fresh_or_shop_ref_never_uses_other_account_or_view_quota(self) -> None:
        class _S:
            def __init__(self):
                self.calls = []

            def fetch_json(self, url, **kw):
                self.calls.append(url)
                # 竞品查看额度接口（固定 remaining_cnt=10）不得再当视频地址余量
                return {"data": {"remaining_cnt": 10, "target_id_viewable": False}, "st": 0}

        s = _S()
        with mock.patch("app.browser.compass_rank.fetch_fresh_ref", return_value=None), \
                mock.patch("app.storage.latest_video_ref_by_shop", return_value=None), \
                mock.patch("app.storage.latest_video_ref_any",
                           side_effect=AssertionError("不得跨账号借 ref")):
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s, _FakeTab("Profile 3", 0), "318081179")
        self.assertIsNone(rem)
        self.assertEqual(src, "no_ref")
        # 没有可用视频 ref 时不拿任何无关接口数字冒充额度
        self.assertEqual(s.calls, [])


class FreshVideoRotationTest(unittest.TestCase):
    """连续实测必须换不同视频：罗盘按视频缓存，同一视频换 ref 令牌仍返回旧值。"""

    def test_rotation_skips_already_probed_videos_per_profile(self) -> None:
        from pathlib import Path
        import tempfile
        from app.browser import compass_rank

        with tempfile.TemporaryDirectory() as td:
            used_file = Path(td) / "used.json"
            videos = [
                {"video_ref": "r0", "fingerprint": "fp0"},
                {"video_ref": "r1", "fingerprint": "fp1"},
                {"video_ref": "r2", "fingerprint": "fp2"},
            ]
            with mock.patch.object(compass_rank, "_USED_FILE", used_file):
                picked = []
                for _ in range(3):
                    v = compass_rank._pick_unused_video(
                        videos, compass_rank.probe_used_videos("P2"))
                    self.assertIsNotNone(v)
                    picked.append(v["video_ref"])
                    compass_rank._remember_probe_video("P2", v["fingerprint"])
                self.assertEqual(picked, ["r0", "r1", "r2"])
                # 全部用过之后返回 None（不重复拿缓存旧值）
                self.assertIsNone(compass_rank._pick_unused_video(
                    videos, compass_rank.probe_used_videos("P2")))
                # 不同 profile 互不影响
                self.assertEqual(compass_rank.probe_used_videos("P3"), set())


class IdentityCacheIsolationTest(unittest.TestCase):
    """所有 profile 共用 9223 端口：身份缓存必须按 profile 隔离，不能串号。"""

    class _Listen:
        def __init__(self, packets):
            self.packets = packets

        def start(self, *_a, **_kw):
            return None

        def wait(self, **_kw):
            if self.packets:
                return self.packets.pop(0)
            return None

        def stop(self):
            return None

    class _Tab:
        def __init__(self, packets):
            self.listen = IdentityCacheIsolationTest._Listen(packets)

        def get(self, *_a, **_kw):
            return True

    class _Sess:
        def __init__(self, profile, shop_id):
            from types import SimpleNamespace
            self.port = 9223
            self.profile_name = profile
            body = '{"data":{"account_id":"%s","account_name":"店铺%s"}}' % (shop_id, shop_id)
            pkt_acc = SimpleNamespace(
                request=SimpleNamespace(
                    url="https://compass.jinritemai.com/ecomauth/loginv1/"
                        "get_account_info?login_source=compass"),
                response=SimpleNamespace(body=body),
            )
            pkt_login = SimpleNamespace(
                request=SimpleNamespace(
                    url="https://compass.jinritemai.com/ecomauth/loginv1/"
                        "get_login_info?login_strategy=compass"),
                response=SimpleNamespace(body='{"data":{}}'),
            )
            self.tab = IdentityCacheIsolationTest._Tab([[pkt_acc, pkt_login]])

    def test_two_profiles_same_port_do_not_share_cache(self) -> None:
        from app.browser import compass_identity
        compass_identity.clear_cache()
        a = self._Sess("Profile 1", "1001")
        b = self._Sess("Profile 2", "2002")
        ia = compass_identity.resolve_compass_identity(a)
        ib = compass_identity.resolve_compass_identity(b)
        self.assertEqual(ia.get("shop_id"), "1001")
        self.assertEqual(ib.get("shop_id"), "2002")
        # 同一 profile 仍可命中缓存（不重新打开页面）
        a.tab.listen.packets.clear()
        ia2 = compass_identity.resolve_compass_identity(a)
        self.assertEqual(ia2.get("shop_id"), "1001")
        compass_identity.clear_cache()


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

    def test_entity_probe_rejects_placeholder_and_never_calls_competition_quota(self) -> None:
        class _S:
            def __init__(self, payload):
                self.payload = payload
                self.calls = []

            def fetch_json(self, url, **kw):
                self.calls.append(url)
                return self.payload

        # 9999 占位值按未知处理，不编造数字
        s = _S({"remaining_cnt": 9999, "st": 0})
        self.assertIsNone(
            shop_channels._entity_remaining(s, _FakeTab("x", 0), "r", "309413730", "test"))
        # 竞品查看额度 get_view_quota 的 remaining_cnt=10 不是视频地址余量：根本不请求它
        s2 = _S({"data": {"remaining_cnt": 10}, "st": 0})
        with mock.patch("app.browser.compass_rank.fetch_fresh_ref", return_value=None), \
                mock.patch("app.storage.latest_video_ref_by_shop", return_value=None):
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s2, _FakeTab("Profile 1", 0), "409413730")
        self.assertIsNone(rem)
        self.assertEqual(src, "no_ref")
        self.assertEqual(s2.calls, [])

    def test_probe_falls_back_to_single_live_entity_call_with_actual_value(self) -> None:
        class _S:
            def __init__(self):
                self.calls = []

            def fetch_json(self, url, **kw):
                self.calls.append(url)
                return {"remaining_cnt": 173, "status": 0}

        s = _S()
        with mock.patch("app.browser.compass_rank.fetch_fresh_ref", return_value=None), \
                mock.patch("app.storage.latest_video_ref_by_shop", return_value="ref-1"):
            rem, src = shop_channels._probe_remaining_by_cached_ref(
                s, _FakeTab("Profile 1", 0), "309413730")
        self.assertEqual((rem, src), (173, "entity_ref"))
        # 直接真实调用一次 entity_by_ref，返回实际值且只调用一次
        self.assertEqual(len(s.calls), 1)
        self.assertIn("entity_by_ref", s.calls[0])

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

    def test_unknown_probe_overrides_stale_wrong_number(self) -> None:
        # 旧台账被误记成竞品额度 10；一次接口实测未返回实际值后必须清掉旧数字展示
        storage.record_quota("profile:p_unk", 10, kind="preview", note="source=api trigger=scan")
        storage.record_quota_unknown(
            "profile:p_unk", kind="preview",
            note="source=unavailable probe=failed account=p_unk reason=no_actual_value")
        qm = storage.latest_quota_many(["profile:p_unk"], kind="preview")
        self.assertIsNone(qm["profile:p_unk"]["remaining"])
        ids = {"p_unk": {"ok": True, "shop_id": "409413730", "shop_name": "店铺"}}
        views = build_profile_views(
            profile_rows=[{"name": "p_unk"}], identities=ids,
            quota_by_key={"profile:p_unk": {
                "preview_remaining": qm["profile:p_unk"]["remaining"],
                "preview_observed_at": qm["profile:p_unk"]["observed_at"],
                "preview_note": qm["profile:p_unk"]["note"],
            }})
        self.assertIsNone(views[0].preview_remaining)
        self.assertEqual(views[0].quota_source, "unavailable")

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
