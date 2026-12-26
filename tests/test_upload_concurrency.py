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
            return {"status": "uploaded", "ad_id": str(plan_id),
                    "video_id": Path(video_path).stem,
                    "material_id": "m_" + Path(video_path).stem, "message": "ok"}

        body = self.main.UploadBody(confirmed=True, dry_run=False, limit=20, account="acc")
        orig_video = up_mod.upload_plan_video
        up_mod.upload_plan_video = fake_single
        try:
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        finally:
            up_mod.upload_plan_video = orig_video

        self.assertEqual(int(res.get("uploaded") or 0), 6)
        self.assertEqual(int(res.get("failed") or 0), 0)
        # 并发 3：固定 3 个标签槽复用跑完 6 个任务（只开 3 个标签，不在任务间反复开关）
        self.assertEqual(active["max"], 3)
        self.assertEqual(tracker["opened"], 3)
        self.assertEqual(tracker["max_open"], 3)
        self.assertEqual(tracker["open_now"], 0)

    def test_single_plan_many_videos_split_tasks_use_all_tabs(self) -> None:
        """只有 1 个计划但视频多：拆任务填满 3 个并发槽，并复用 3 个标签完成。"""
        tid = "t_conc_single_plan"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A1",
             "advertiser_name": "子账号1", "orders": 6},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "ad_name": "计划1", "advertiser_id": "A1",
             "product_id": "P1", "orders": 6},
        ])
        vids = []
        for i in range(1, 7):
            fp = self._mkv(f"v{i}.mp4")
            vids.append({"product_id": "P1", "video_id": f"v{i}", "file": fp})
        storage.replace_videos(tid, vids)

        tracker = {"lock": threading.Lock(), "opened": 0, "open_now": 0, "max_open": 0}
        active = {"n": 0, "max": 0}
        active_lock = threading.Lock()
        fake_session = _FakeSession(tracker)
        self.main._get_session = lambda account=None: fake_session
        self.main._live_subaccounts = lambda session: (set(), {}, "")
        self.main.config.UPLOAD_CONCURRENCY = 3

        from app.workers_py import upload_plan as up_mod

        def _track():
            with active_lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            time.sleep(0.3)
            with active_lock:
                active["n"] -= 1

        def fake_single(session, advertiser_id, plan_id, video_path, tab=None, task_id=""):
            _track()
            stem = Path(video_path).stem
            return {"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                    "material_id": "m_" + stem, "message": "ok"}

        def fake_batch(session, advertiser_id, plan_id, video_paths, tab=None, task_id=""):
            _track()
            return [{"status": "uploaded", "ad_id": str(plan_id),
                     "video_id": Path(p).stem, "material_id": "m_" + Path(p).stem,
                     "message": "ok"} for p in video_paths]

        body = self.main.UploadBody(confirmed=True, dry_run=False, limit=20, account="acc")
        orig_video, orig_batch = up_mod.upload_plan_video, up_mod.upload_plan_batch
        up_mod.upload_plan_video, up_mod.upload_plan_batch = fake_single, fake_batch
        try:
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        finally:
            up_mod.upload_plan_video, up_mod.upload_plan_batch = orig_video, orig_batch

        self.assertEqual(int(res.get("uploaded") or 0), 6)
        self.assertEqual(int(res.get("failed") or 0), 0)
        # 任务数被拆分到 3 槽；标签只开 3 个并复用，峰值并发 3
        self.assertEqual(tracker["opened"], 3)
        self.assertEqual(tracker["max_open"], 3)
        self.assertEqual(active["max"], 3)
        self.assertEqual(tracker["open_now"], 0)


class AutoUploadTabSelectionTest(unittest.TestCase):
    """自动回传并发槽选标签：本次新建的标签不得被第二个槽再次复用。"""

    def test_created_tab_excluded_from_reuse(self) -> None:
        from app import main as main_mod
        infos = [
            {"type": "page", "targetId": "t1", "browserContextId": "ctx1",
             "url": "https://qianchuan.jinritemai.com/uni-prom"},
        ]
        # 首个槽可以复用用户早已打开的千川工作标签
        self.assertEqual(
            main_mod._pick_reusable_qianchuan_tab(infos, "ctx1", set()), "t1")
        # 后续槽排除本次并发池新建的 t1，必须重新建独立标签（否则并发 2 只有 1 个标签）
        self.assertEqual(
            main_mod._pick_reusable_qianchuan_tab(infos, "ctx1", {"t1"}), "")
        # 其它 browserContext / 非千川标签都不复用
        self.assertEqual(
            main_mod._pick_reusable_qianchuan_tab(
                [{"type": "page", "targetId": "t2", "browserContextId": "ctx2",
                  "url": "https://qianchuan.jinritemai.com/uni-prom"}], "ctx1", set()), "")
        self.assertEqual(
            main_mod._pick_reusable_qianchuan_tab(
                [{"type": "page", "targetId": "t3", "browserContextId": "ctx1",
                  "url": "https://compass.jinritemai.com/"}], "ctx1", set()), "")


if __name__ == "__main__":
    unittest.main()
