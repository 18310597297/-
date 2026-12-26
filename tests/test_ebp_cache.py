"""千川组织/ebpid 缓存按 Chrome 用户(profile)隔离测试。

同一 9223 Chrome 下切换 profile 时不得复用上一个账号的组织 ID。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.browser import ebp  # noqa: E402


class _FakeSession:
    def __init__(self, profile: str, root_id: str) -> None:
        self.port = 9223
        self.profile_name = profile
        self.root_id = root_id
        self.goto_calls = 0

    def goto(self, *_a, **_kw) -> bool:
        self.goto_calls += 1
        return True

    def fetch_json(self, *_a, **_kw) -> dict:
        return {"code": 0, "data": [{"rootId": self.root_id, "rootName": f"org-{self.root_id}"}]}


class EbpProfileCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        ebp.clear_cache()

    def tearDown(self) -> None:
        ebp.clear_cache()

    def test_same_port_different_profile_not_shared(self) -> None:
        s1 = _FakeSession("Default", "111")
        s2 = _FakeSession("Profile 1", "222")
        with mock.patch.object(ebp.config, "EBP_ROOT_NAME", None):
            self.assertEqual(ebp.resolve_ebpid(s1), "111")
            self.assertEqual(ebp.resolve_ebpid(s2), "222")
            # 各自按 profile 命中缓存，不再重复请求组织列表
            self.assertEqual(ebp.resolve_ebpid(s1), "111")
            self.assertEqual(ebp.resolve_ebpid(s2), "222")
            self.assertEqual(s1.goto_calls, 1)
            self.assertEqual(s2.goto_calls, 1)

            # clear_cache(port) 清掉该端口下的全部 profile 缓存
            ebp.clear_cache(9223)
            self.assertEqual(ebp.resolve_ebpid(s1), "111")
            self.assertEqual(s1.goto_calls, 2)


if __name__ == "__main__":
    unittest.main()
