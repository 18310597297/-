"""登录检测自动识别千川主体账号（组织）测试。

同名千川用户可能对应多个主体，检测结果必须带出全部主体并按真实组织自动选定 ebpid，
不能沿用不属于当前登录主体的旧 ebpid。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app.workers_py.check_login import check_login  # noqa: E402


class _FakeSession:
    def __init__(self, orgs: list[dict], user: str = "兔兔") -> None:
        self.orgs = orgs
        self.user = user
        self.urls: list[str] = []

    def goto(self, url: str, timeout: int = 0) -> None:
        self.urls.append(url)

    def fetch_json(self, url: str, **_kw) -> dict:
        if "get_root_ebp" in url:
            return {"code": 0, "data": self.orgs}
        if "get_global_info" in url:
            return {"code": 0, "data": {"coreUser": {"name": self.user}}}
        return {"code": 0}

    def text(self) -> str:
        return "商品卡列表 千川 工作台"


class CheckLoginOrgsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="jl_login_orgs_")
        self.out = os.path.join(self.tmp, "login_check_Default.json")
        self.orgs = [
            {"rootId": "111", "rootName": "主体甲", "roleName": "管理员"},
            {"rootId": "222", "rootName": "主体乙", "roleName": "优化师"},
        ]

    def test_auto_detect_all_orgs_and_ignore_stale_ebpid(self) -> None:
        s = _FakeSession(self.orgs)
        with mock.patch.object(config, "EBP_ROOT_NAME", None):
            out = check_login(s, "999", self.out)
        qc = out["qianchuan"]
        self.assertTrue(qc["ok"])
        self.assertEqual(qc["user"], "兔兔")
        self.assertEqual(len(qc["orgs"]), 2)
        self.assertEqual({o["ebpid"] for o in qc["orgs"]}, {"111", "222"})
        # 传入的 999 不属于当前登录主体 → 自动改用真实主体
        self.assertEqual(qc["ebpid"], "111")
        self.assertEqual(qc["org_name"], "主体甲")
        saved = json.loads(Path(self.out).read_text(encoding="utf-8"))
        self.assertEqual(len(saved["qianchuan"]["orgs"]), 2)
        self.assertEqual(saved["qianchuan"]["ebpid"], "111")

    def test_configured_org_name_wins_and_existing_ebpid_kept(self) -> None:
        with mock.patch.object(config, "EBP_ROOT_NAME", "主体乙"):
            out = check_login(_FakeSession(self.orgs), "999", self.out)
        self.assertEqual(out["qianchuan"]["ebpid"], "222")
        self.assertEqual(out["qianchuan"]["org_name"], "主体乙")

        with mock.patch.object(config, "EBP_ROOT_NAME", None):
            out2 = check_login(_FakeSession(self.orgs), "222", self.out)
        self.assertEqual(out2["qianchuan"]["ebpid"], "222")
        self.assertEqual(out2["qianchuan"]["org_name"], "主体乙")

    def test_skip_compass_probe_keeps_cached_state(self) -> None:
        # 先写一份已登录罗盘的缓存
        Path(self.out).write_text(json.dumps({
            "qianchuan": {}, "compass": {"ok": True, "shop_id": "S1"},
        }, ensure_ascii=False), encoding="utf-8")
        s = _FakeSession(self.orgs)
        with mock.patch.object(config, "EBP_ROOT_NAME", None):
            out = check_login(s, "", self.out, check_compass=False)
        self.assertTrue(out["qianchuan"]["ok"])
        # 不访问罗盘地址，且沿用缓存结论
        self.assertFalse(any("compass.jinritemai.com" in u for u in s.urls))
        self.assertTrue(out["compass"].get("ok"))
        self.assertEqual(out["compass"].get("shop_id"), "S1")


if __name__ == "__main__":
    unittest.main()
