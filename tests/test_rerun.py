"""过去日期「补跑」存储逻辑测试：复用任务、重置未完成下载/异常回传、幂等跳过已成功项。

运行：python tests/test_rerun.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入 app.config 之前设置，保证 storage 默认指向临时库
_TMP_DIR = tempfile.mkdtemp(prefix="juliang_rerun_")
_DB_FILE = os.path.join(_TMP_DIR, "test_juliang.db")
os.environ["JULIANG_DB"] = _DB_FILE

from app import storage  # noqa: E402


class RerunStorageTest(unittest.TestCase):
    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = _DB_FILE + suffix
            if os.path.exists(p):
                os.remove(p)
        storage.DB_PATH = _DB_FILE
        storage.init_db()

    def _task(self, task_id: str, date: str = "2026-12-24", products=None) -> None:
        storage.create_task(task_id, date)
        if products is not None:
            storage.replace_products(task_id, products)
        else:
            storage.replace_products(task_id, [
                {"product_id": "P1", "advertiser_id": "A1", "orders": 1},
            ])

    def test_find_rerun_allows_failed_with_products_and_prefers_media(self) -> None:
        # 没有取数商品的任务不参与补跑复用
        storage.create_task("t_empty", "2026-12-24")
        storage.update_task("t_empty", status="failed")
        self.assertIsNone(storage.find_rerun_task_by_date("2026-12-24"))

        # failed 但有取数商品的任务可以被复用补跑
        self._task("t_failed", "2026-12-24")
        storage.update_task("t_failed", status="failed")
        t = storage.find_rerun_task_by_date("2026-12-24")
        self.assertIsNotNone(t)
        self.assertEqual(t["id"], "t_failed")

        # 同日期有视频记录的任务优先于更新的无媒体任务
        self._task("t_plain", "2026-12-24")
        self._task("t_media", "2026-12-24")
        storage.replace_videos("t_media", [
            {"product_id": "P1", "video_id": "v1", "file": "/tmp/v1.mp4"},
        ])
        with storage.conn() as c:
            c.execute("UPDATE tasks SET created_at=? WHERE id=?", (100, "t_media"))
            c.execute("UPDATE tasks SET created_at=? WHERE id=?", (200, "t_plain"))
        t = storage.find_rerun_task_by_date("2026-12-24")
        self.assertEqual(t["id"], "t_media")

    def test_prepare_downloads_resets_incomplete_only(self) -> None:
        self._task("t1")
        v1 = os.path.join(_TMP_DIR, "v1.mp4")
        v5 = os.path.join(_TMP_DIR, "v5.mp4")
        v7 = os.path.join(_TMP_DIR, "v7.mp4")
        for p in (v1, v5, v7):
            Path(p).write_bytes(b"x")
        storage.replace_videos("t1", [
            {"product_id": "P1", "video_id": "v1", "file": v1},
            {"product_id": "P5", "video_id": "v5", "file": v5},
            {"product_id": "P7", "video_id": "v7", "file": v7},
        ])
        storage.upsert_download("t1", "P1", status="done", download_status="complete")
        storage.upsert_download("t1", "P2", status="done", download_status="quota_limited")
        storage.upsert_download("t1", "P3", status="done", download_status="no_data")
        storage.upsert_download("t1", "P4", status="failed", download_status="failed")
        storage.upsert_download("t1", "P5", status="done", download_status="")
        storage.upsert_download("t1", "P6", status="done", download_status="complete")
        storage.upsert_download("t1", "P7", status="done", download_status="partial")

        reset = storage.prepare_downloads_for_rerun("t1")
        self.assertEqual(reset, 5)  # P2/P3/P4/P6(无视频)/P7

        self.assertEqual(storage.get_download("t1", "P1")["download_status"], "complete")
        self.assertEqual(storage.get_download("t1", "P5")["status"], "done")
        for pid in ("P2", "P3", "P4", "P6", "P7"):
            d = storage.get_download("t1", pid)
            self.assertEqual(d["status"], "pending", pid)
            self.assertEqual(d["download_status"], "", pid)
        # 已下载视频记录保留（重新下载按已有数量补差）
        self.assertEqual(len(storage.list_videos("t1")), 3)

    def test_prepare_downloads_clears_missing_files_and_resets(self) -> None:
        self._task("t1")
        ok_file = os.path.join(_TMP_DIR, "exists.mp4")
        Path(ok_file).write_bytes(b"x")
        storage.replace_videos("t1", [
            {"product_id": "P1", "video_id": "v1", "file": ok_file},
            {"product_id": "P2", "video_id": "v2", "file": os.path.join(_TMP_DIR, "missing.mp4")},
        ])
        storage.upsert_download("t1", "P1", status="done", download_status="complete")
        storage.upsert_download("t1", "P2", status="done", download_status="complete")
        reset = storage.prepare_downloads_for_rerun("t1")
        self.assertEqual(reset, 1)
        self.assertEqual(storage.get_download("t1", "P1")["download_status"], "complete")
        self.assertEqual(storage.get_download("t1", "P2")["status"], "pending")
        self.assertEqual(storage.get_download("t1", "P2")["download_status"], "")
        vids = storage.list_videos("t1")
        self.assertEqual([v["video_id"] for v in vids], ["v1"])

    def test_task_material_dedup_requires_current_task_record(self) -> None:
        # 跨任务已有成功素材，但当前任务还没有记录时，应视为当前任务待处理一次
        storage.record_uploaded_material(
            "other_task", "P1", "/tmp/v1.mp4", name="v1.mp4", video_id="v1",
            advertiser_id="A1", status="uploaded", ad_id="AD1",
            target_kind="plan_creative", message="ok",
        )
        self.assertTrue(storage.material_exists_for_plan("AD1", "v1"))
        self.assertFalse(storage.material_exists_for_plan_in_task("t1", "AD1", "v1"))
        storage.record_uploaded_material(
            "t1", "P1", "/tmp/v1.mp4", name="v1.mp4", video_id="v1",
            advertiser_id="A1", status="skipped_already_present", ad_id="AD1",
            target_kind="plan_creative", message="同计划已存在",
        )
        self.assertTrue(storage.material_exists_for_plan_in_task("t1", "AD1", "v1"))

    def test_clear_same_date_blocking_downloads_keeps_complete(self) -> None:
        self._task("t1", "2026-12-24")
        self._task("t2", "2026-12-24")
        self._task("t3", "2026-12-23")
        storage.upsert_download("t1", "P1", status="done", download_status="no_data")
        storage.upsert_download("t2", "P1", status="failed", download_status="failed")
        storage.upsert_download("t2", "P2", status="done", download_status="complete")
        storage.upsert_download("t2", "P3", status="done", download_status="no_data")
        storage.upsert_download("t3", "P1", status="done", download_status="no_data")

        cleared = storage.clear_same_date_blocking_downloads("2026-12-24", "t1")
        self.assertEqual(cleared, 2)
        # 保留当前补跑任务、其它日期、complete 终态
        self.assertEqual(storage.get_download("t1", "P1")["download_status"], "no_data")
        self.assertEqual(storage.get_download("t3", "P1")["download_status"], "no_data")
        self.assertEqual(storage.get_download("t2", "P2")["download_status"], "complete")
        self.assertEqual(storage.get_download("t2", "P1")["download_status"], "")
        self.assertEqual(storage.get_download("t2", "P3")["download_status"], "")

    def test_rerun_resets_upload_issues_but_keeps_success(self) -> None:
        self._task("t1")
        storage.upsert_upload_targets([
            {"task_id": "t1", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "ad1", "video_id": "v_ok", "status": "uploaded"},
            {"task_id": "t1", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "ad1", "video_id": "v_failed", "status": "failed", "attempts": 3},
            {"task_id": "t1", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "ad1", "video_id": "v_spec", "status": "rejected_spec"},
            {"task_id": "t1", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "ad1", "video_id": "v_noplan", "status": "no_plan"},
            {"task_id": "t1", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "ad1", "video_id": "v_running", "status": "running"},
            {"task_id": "t1", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "ad1", "video_id": "v_verified", "status": "verified"},
            # 无计划占位行（ad_id 为空）
            {"task_id": "t1", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "", "video_id": "v_placeholder", "status": "no_plan"},
        ])

        self.assertEqual(storage.reset_running_upload_targets("t1"), 1)
        self.assertEqual(storage.reset_upload_issue_targets("t1", include_failed=True), 4)
        rows = {r["video_id"]: r for r in storage.list_upload_targets("t1", "P1")}
        self.assertNotIn("v_placeholder", rows)  # 空计划占位被删除
        self.assertEqual(rows["v_ok"]["status"], "uploaded")
        self.assertEqual(rows["v_verified"]["status"], "verified")
        for vid in ("v_failed", "v_spec", "v_noplan", "v_running"):
            self.assertEqual(rows[vid]["status"], "pending", vid)
            self.assertEqual(int(rows[vid]["attempts"] or 0), 0, vid)

        # materials：failed/rejected_spec/no_plan 重置为 empty，成功态不动
        with storage.conn() as c:
            for st in ("uploaded", "failed", "rejected_spec", "no_plan", "empty"):
                c.execute(
                    "INSERT INTO materials(task_id,product_id,file_path,created_at,status) "
                    "VALUES(?,?,?,?,?)",
                    ("t1", "P1", f"/tmp/{st}.mp4", 1, st),
                )
        self.assertEqual(storage.reset_upload_issue_materials("t1"), 3)
        with storage.conn() as c:
            rows = {r["file_path"]: r["status"] for r in c.execute(
                "SELECT file_path, status FROM materials WHERE task_id='t1'").fetchall()}
        self.assertEqual(rows["/tmp/uploaded.mp4"], "uploaded")
        for st in ("failed", "rejected_spec", "no_plan"):
            self.assertEqual(rows[f"/tmp/{st}.mp4"], "empty")


if __name__ == "__main__":
    unittest.main()
