"""罗盘身份/额度池键测试：按用户(profile)登录态独立，同名/同店不得合并或跳过。

运行：python tests/test_compass_identity_keys.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.auto_collect import _identity_key as snapshot_key  # noqa: E402
from app.browser import shop_channels as sc  # noqa: E402
from app.browser.compass_accounts import quota_key_for  # noqa: E402
from app.browser.compass_identity import identity_key  # noqa: E402
from app.browser.shop_channels import ShopChannel  # noqa: E402


class CompassIdentityKeyTests(unittest.TestCase):
    def test_same_shop_name_or_id_different_users_not_merged(self):
        ids = {
            "p1": {"ok": True, "shop_id": "1001", "shop_name": "同名店铺"},
            "p2": {"ok": True, "shop_id": "1001", "shop_name": "同名店铺"},
        }
        with mock.patch("app.browser.compass_identity.get_identity",
                        side_effect=lambda acc: ids.get(acc)):
            k1 = identity_key("p1")
            k2 = identity_key("p2")
        self.assertEqual(k1, "profile:p1")
        self.assertEqual(k2, "profile:p2")
        self.assertNotEqual(k1, k2)
        self.assertEqual(quota_key_for("p1", ids), "profile:p1")
        self.assertEqual(quota_key_for("p2", ids), "profile:p2")
        self.assertEqual(snapshot_key(ids["p1"], "p1"), "profile:p1")
        self.assertEqual(snapshot_key(ids["p2"], "p2"), "profile:p2")

    def test_missing_shop_id_isolated_without_shop_name(self):
        ids = {
            "p1": {"ok": True, "shop_id": None, "shop_name": "同名店铺"},
            "p2": {"ok": True, "shop_id": None, "shop_name": "同名店铺"},
        }
        with mock.patch("app.browser.compass_identity.get_identity",
                        side_effect=lambda acc: ids.get(acc)):
            k1 = identity_key("p1")
            k2 = identity_key("p2")
        self.assertEqual(k1, "profile:p1")
        self.assertEqual(k2, "profile:p2")
        self.assertNotEqual(k1, k2)
        self.assertEqual(quota_key_for("p1", ids), "profile:p1")
        self.assertEqual(snapshot_key(ids["p1"], "p1"), "profile:p1")

    def test_channel_key_per_profile_even_same_shop(self):
        a = ShopChannel(profile="p1", shop_id="1001", shop_name="同名店铺", tab_id="tab-a")
        b = ShopChannel(profile="p2", shop_id="1001", shop_name="同名店铺", tab_id="tab-b")
        c = ShopChannel(profile="", shop_id="1001", shop_name="同名店铺", tab_id="tab-c")
        self.assertEqual(a.key, "profile:p1")
        self.assertEqual(b.key, "profile:p2")
        self.assertNotEqual(a.key, b.key)
        self.assertEqual(c.key, "tab:tab-c")


class DiscoveryProbeGateTests(unittest.TestCase):
    """按需单用户探测：只用权威 profile→tab 映射，额度未知时保留通道由下载接口实测。"""

    def _discover(self, probe_ret, ident=None):
        sess = mock.Mock()
        sess.page = object()
        targets = [
            {"tab_id": "tab1", "url": "https://compass.jinritemai.com/x",
             "browserContextId": "ctx-ignored"},
            {"tab_id": "tab2", "url": "https://compass.jinritemai.com/y",
             "browserContextId": "ctx-ignored"},
        ]
        ident = ident or {"ok": True, "shop_id": "309413730", "shop_name": "同名店铺"}
        with mock.patch.object(sc, "list_page_targets", return_value=targets), \
                mock.patch.object(sc, "_get_tab_retry", return_value=object()), \
                mock.patch.object(sc, "identify_tab_shop", return_value=ident), \
                mock.patch.object(sc, "_tab_permission_blocked", return_value=""), \
                mock.patch.object(sc, "_read_tab_remaining", return_value=None), \
                mock.patch.object(sc, "_probe_remaining_by_cached_ref",
                                  return_value=probe_ret), \
                mock.patch("time.sleep", return_value=None):
            return sc._discover_shop_channels_once(
                sess, only_tab_ids=["tab1"],
                profile_by_tab={"tab1": "Profile 3"})

    def test_failed_probe_kept_usable_for_live_download_probe(self):
        res = self._discover((None, ""))
        self.assertEqual(res.total_tabs, 1)
        self.assertEqual(len(res.channels), 1)
        ch = res.channels[0]
        self.assertEqual(ch.profile, "Profile 3")
        self.assertIsNone(ch.remaining)
        self.assertTrue(ch.usable)
        self.assertIn("下载接口首次实测", ch.reason)
        self.assertEqual([c.profile for c in res.usable], ["Profile 3"])

    def test_not_logged_in_tab_skipped_silently(self):
        res = self._discover((None, ""), ident={"ok": False, "error": "未登录罗盘"})
        self.assertEqual(res.channels, [])
        self.assertEqual(res.ignored, [])

    def test_probe_success_keeps_channel_usable_with_known_quota(self):
        res = self._discover((150, "entity_ref"))
        ch = res.channels[0]
        self.assertEqual(ch.profile, "Profile 3")
        self.assertEqual(ch.remaining, 150)
        self.assertEqual(ch.remaining_source, "entity_ref")
        self.assertTrue(ch.usable)
        self.assertEqual([c.profile for c in res.usable], ["Profile 3"])


if __name__ == "__main__":
    unittest.main()
