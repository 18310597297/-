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


if __name__ == "__main__":
    unittest.main()
