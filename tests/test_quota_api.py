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


if __name__ == "__main__":
    unittest.main()
