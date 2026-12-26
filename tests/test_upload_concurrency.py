"""手动回传并发：同一子账号下多计划也应开满并发标签，不退化为单标签串行。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DIR = tempfile.mkdtemp(prefix="juliang_upload_conc_")
_DB_FILE = os.path.join(_TMP_DIR, "test_upload_conc.db")
os.environ["JULIANG_DB"] = _DB_FILE

from app import storage  # noqa: E402


class _FakeTab:
    def __init__(self, tracker: dict) -> None:
        self.tracker = tracker
        self.closed = False
        with tracker["lock"]:
            tracker["opened"] += 1
            tracker["open_now"] += 1
            tracker["max_open"] = max(tracker["max_open"], tracker["open_now"])

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with self.tracker["lock"]:
            self.tracker["open_now"] -= 1


class _FakeSession:
    def __init__(self, tracker: dict) -> None:
        self.tracker = tracker

    def new_tab(self, url: str = "about:blank") -> _FakeTab:
        return _FakeTab(self.tracker)


class UploadPlanConcurrencyTest(unittest.TestCase):
    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = _DB_FILE + suffix
            if os.path.exists(p):
                os.remove(p)
        storage.DB_PATH = _DB_FILE
        storage.init_db()
        os.environ["JULIANG_DB"] = _DB_FILE
        from app import main as main_mod
        self.main = main_mod
        self._orig_session = main_mod._get_session
        self._orig_live = main_mod._live_subaccounts
        self._orig_conc = main_mod.config.UPLOAD_CONCURRENCY

    def tearDown(self) -> None:
        self.main._get_session = self._orig_session
        self.main._live_subaccounts = self._orig_live
        self.main.config.UPLOAD_CONCURRENCY = self._orig_conc

    def _mkv(self, name: str) -> str:
        d = os.path.join(_TMP_DIR, "vids")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        Path(p).write_bytes(b"\x00" * 2048)
        return p

    def test_same_advertiser_multiple_plans_use_full_concurrency(self) -> None:
        tid = "t_conc_same_adv"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A1",
             "advertiser_name": "子账号1", "orders": 6},
        ])
        plans = [
            {"ad_id": f"AD{i}", "ad_name": f"计划{i}", "advertiser_id": "A1",
             "product_id": "P1", "orders": 6}
            for i in range(1, 7)
        ]
        storage.replace_plans(tid, plans)
        fp = self._mkv("v1.mp4")
        storage.replace_videos(tid, [{"product_id": "P1", "video_id": "v1", "file": fp}])

        tracker = {"lock": threading.Lock(), "opened": 0, "open_now": 0, "max_open": 0}
        active = {"n": 0, "max": 0}
        active_lock = threading.Lock()
        fake_session = _FakeSession(tracker)
        self.main._get_session = lambda account=None: fake_session
        self.main._live_subaccounts = lambda session: (set(), {}, "")
        self.main.config.UPLOAD_CONCURRENCY = 3

        from app.workers_py import upload_plan as up_mod

        def fake_single(session, advertiser_id, plan_id, video_path, tab=None, task_id=""):
            with active_lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            time.sleep(0.35)
            with active_lock:
                active["n"] -= 1
            return {"status": "uploaded", "ad_id": str(plan_id), "video_id": "v1",
                    "material_id": "m_" + str(plan_id), "message": "ok"}

        body = self.main.UploadBody(confirmed=True, dry_run=False, limit=20, account="acc")
        orig_video = up_mod.upload_plan_video
        up_mod.upload_plan_video = fake_single
        try:
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        finally:
            up_mod.upload_plan_video = orig_video

        self.assertEqual(int(res.get("uploaded") or 0), 6)
        self.assertEqual(int(res.get("failed") or 0), 0)
        # 并发 3：6 个计划任务同时在池中，峰值并发应为 3，打开标签数 6、同时最多 3 个
        self.assertEqual(active["max"], 3)
        self.assertEqual(tracker["opened"], 6)
        self.assertEqual(tracker["max_open"], 3)
        self.assertEqual(tracker["open_now"], 0)


if __name__ == "__main__":
    unittest.main()
