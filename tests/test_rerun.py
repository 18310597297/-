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


class UploadProgressConsistencyTest(unittest.TestCase):
    """前端待回传口径与服务端回传判定一致：不因跨商品同名素材/缺文件/无计划而永久滞留。"""

    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = _DB_FILE + suffix
            if os.path.exists(p):
                os.remove(p)
        storage.DB_PATH = _DB_FILE
        storage.init_db()
        self._vid_dir = os.path.join(_TMP_DIR, "vids")
        os.makedirs(self._vid_dir, exist_ok=True)
        os.environ["JULIANG_DB"] = _DB_FILE
        from app import main as main_mod
        self.main = main_mod
        self._orig_session = main_mod._get_session
        main_mod._get_session = lambda account=None: object()

    def tearDown(self) -> None:
        self.main._get_session = self._orig_session

    def _mkv(self, name: str, sub: str = "") -> str:
        d = os.path.join(self._vid_dir, sub)
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        Path(p).write_bytes(b"\x00" * 2048)
        return p

    def _pending_count(self, tid: str) -> int:
        flows = self.main._build_product_flows(tid)
        sts = {"pending", "planned", "failed", "rejected_spec"}
        return sum(1 for f in flows["products"] for v in f["videos"]
                   if v["upload_status"] in sts)

    def _mock_upload_ok(self):
        from app.workers_py import upload_plan as up_mod
        calls = []

        def fake_batch(session, advertiser_id, plan_id, video_paths, tab=None, task_id=""):
            out = []
            for p in video_paths:
                stem = Path(p).stem
                calls.append((advertiser_id, plan_id, stem))
                out.append({"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                            "material_id": "m_" + stem, "message": "ok"})
            return out

        def fake_single(session, advertiser_id, plan_id, video_path, tab=None, task_id=""):
            stem = Path(video_path).stem
            calls.append((advertiser_id, plan_id, stem))
            return {"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                    "material_id": "m_" + stem, "message": "ok"}

        orig_b, orig_s = up_mod.upload_plan_batch, up_mod.upload_plan_video
        up_mod.upload_plan_batch, up_mod.upload_plan_video = fake_batch, fake_single
        return calls, (up_mod, orig_b, orig_s)

    def _restore_upload(self, saved) -> None:
        up_mod, orig_b, orig_s = saved
        up_mod.upload_plan_batch, up_mod.upload_plan_video = orig_b, orig_s

    def test_cross_product_same_video_same_plan_not_masked(self) -> None:
        # 两个商品共用同一多商品计划，且短视频榜单返回了同一 video_id（文件名相同）
        tid = "t_cross"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "orders": 5},
            {"product_id": "P1", "advertiser_id": "A2", "orders": 3},
            {"product_id": "P2", "advertiser_id": "A1", "orders": 2},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 5},
            {"ad_id": "AD2", "advertiser_id": "A2", "product_id": "P1", "orders": 3},
            {"ad_id": "AD_SHARED", "advertiser_id": "A1", "product_id": "P1", "orders": 4},
            {"ad_id": "AD_SHARED", "advertiser_id": "A1", "product_id": "P2", "orders": 2},
        ])
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v_same", "file": self._mkv("v_same.mp4", "P1")},
            {"product_id": "P1", "video_id": "v_p1", "file": self._mkv("v_p1.mp4", "P1")},
            {"product_id": "P2", "video_id": "v_same", "file": self._mkv("v_same.mp4", "P2")},
        ])
        for pid in ("P1", "P2"):
            storage.upsert_download(tid, pid, status="done", download_status="complete")
        calls, saved = self._mock_upload_ok()
        try:
            body = self.main.UploadBody(confirmed=True, dry_run=False, limit=1, account="acc")
            for _ in range(4):
                res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
                if not res.get("remaining_keys") and not res.get("pending_keys_total"):
                    break
            # P2 的同名视频也必须真实回传（即使同计划已存在同名素材也不预跳过）
            self.assertTrue(storage.material_ok_for_target(
                tid, "P2", "A1", "AD_SHARED", "v_same",
                os.path.join(self._vid_dir, "P2", "v_same.mp4")))
        finally:
            self._restore_upload(saved)
        self.assertEqual(self._pending_count(tid), 0)
        flows = {f["product_id"]: f for f in self.main._build_product_flows(tid)["products"]}
        self.assertEqual(flows["P2"]["videos"][0]["upload_status"], "uploaded")

    def test_drain_all_plans_all_pending_and_progress_total_consistent(self) -> None:
        """补跑 drain_all：一次任务处理全部待回传组合，进度分母=全部待回传目标数（不再 20/84 vs 304）。"""
        tid = "t_drain_all"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "advertiser_name": "子1", "orders": 5},
            {"product_id": "P2", "advertiser_id": "A2", "advertiser_name": "子2", "orders": 4},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 5},
            {"ad_id": "AD2", "advertiser_id": "A2", "product_id": "P2", "orders": 4},
        ])
        f1 = self._mkv("v1.mp4", "drain")
        f2 = self._mkv("v2.mp4", "drain")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": f1, "advertiser_id": "A1"},
            {"product_id": "P2", "video_id": "v2", "file": f2, "advertiser_id": "A2"},
        ])
        for pid in ("P1", "P2"):
            storage.upsert_download(tid, pid, status="done", download_status="complete")
        storage.upsert_upload_targets([
            {"task_id": tid, "product_id": "P1", "advertiser_id": "A1",
             "advertiser_name": "子1", "ad_id": "AD1", "video_id": "v1",
             "file_path": f1, "status": "pending"},
            {"task_id": tid, "product_id": "P2", "advertiser_id": "A2",
             "advertiser_name": "子2", "ad_id": "AD2", "video_id": "v2",
             "file_path": f2, "status": "pending"},
        ])
        calls, saved = self._mock_upload_ok()
        self.main._JOBS.pop(tid, None)
        try:
            # limit=1 但 drain_all=True：必须在同一次后台任务里处理完 2 个组合
            body = self.main.UploadBody(confirmed=True, dry_run=False, limit=1,
                                        drain_all=True, account="acc")
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        finally:
            self._restore_upload(saved)
        self.assertEqual(sorted(c[2] for c in calls), ["v1", "v2"])
        self.assertEqual(res.get("remaining_keys"), 0)
        self.assertEqual(res.get("batch_keys"), 2)
        self.assertEqual(res.get("pending_keys_total"), 2)
        job = self.main._get_job(tid) or {}
        self.assertIn("/2 条视频", str(job.get("message") or ""))
        self.assertEqual(self._pending_count(tid), 0)
        summary = storage.upload_targets_summary(tid)
        self.assertEqual(int(summary.get("uploaded") or 0), 2)
        self.assertEqual(int(summary.get("pending") or 0), 0)

    def test_duplicate_video_rows_do_not_block_upload(self) -> None:
        """同任务内重复视频行：上传前按视频ID去重，之前下载的唯一视频都能上传完成。"""
        from app.workers_py import upload_plan as up_mod

        tid = "t_dup_rows"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "advertiser_name": "子1", "orders": 5},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 5},
        ])
        f1 = self._mkv("v1.mp4")
        f2 = self._mkv("v2.mp4")
        # 模拟历史重复入库：v1/v2 各有两条记录
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": f1, "advertiser_id": "A1"},
            {"product_id": "P1", "video_id": "v1", "file": f1, "advertiser_id": "A1"},
            {"product_id": "P1", "video_id": "v2", "file": f2, "advertiser_id": "A1"},
            {"product_id": "P1", "video_id": "v2", "file": f2, "advertiser_id": "A1"},
        ])
        calls = []

        def fake_batch(session, advertiser_id, plan_id, video_paths, tab=None, task_id=""):
            out = []
            for p in video_paths:
                stem = Path(p).stem
                calls.append(stem)
                out.append({"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                            "material_id": "m_" + stem, "message": "ok"})
            return out

        def fake_single(session, advertiser_id, plan_id, video_path, tab=None, task_id=""):
            stem = Path(video_path).stem
            calls.append(stem)
            return {"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                    "material_id": "m_" + stem, "message": "ok"}

        orig_batch, orig_single = up_mod.upload_plan_batch, up_mod.upload_plan_video
        up_mod.upload_plan_batch, up_mod.upload_plan_video = fake_batch, fake_single
        try:
            body = self.main.UploadBody(confirmed=True, dry_run=False, limit=1, account="acc")
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        finally:
            up_mod.upload_plan_batch, up_mod.upload_plan_video = orig_batch, orig_single
        # 每个唯一视频只提交一次，不会把重复文件塞进批量上传
        self.assertEqual(sorted(calls), ["v1", "v2"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(res.get("remaining_keys"), 0)
        self.assertEqual(self._pending_count(tid), 0)
        for vid, fp in (("v1", f1), ("v2", f2)):
            self.assertTrue(storage.material_ok_for_target(tid, "P1", "A1", "AD1", vid, fp))
        flows = {f["product_id"]: f for f in self.main._build_product_flows(tid)["products"]}
        vst = {v["video_id"]: v["upload_status"] for v in flows["P1"]["videos"]}
        self.assertEqual(vst, {"v1": "uploaded", "v2": "uploaded"})

    def test_shared_product_videos_fan_out_to_all_owners_across_orgs(self) -> None:
        """同一商品只下载一份视频：不同组织/子账号都回传该商品的全部视频，不因视频归属标签漏传。"""
        from app.workers_py import upload_plan as up_mod

        tid = "t_shared_owners"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "advertiser_name": "子1", "orders": 3},
            {"product_id": "P1", "advertiser_id": "A2", "advertiser_name": "子2", "orders": 2},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 3,
             "ebpid": "ORG1"},
            {"ad_id": "AD2", "advertiser_id": "A2", "product_id": "P1", "orders": 2,
             "ebpid": "ORG2"},
        ])
        f1 = self._mkv("v1.mp4", "shared")
        f2 = self._mkv("v2.mp4", "shared")
        # 历史数据：视频只记录了其中一个子账号归属，仍应共享给该商品全部归属子账号
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": f1, "advertiser_id": "A1"},
            {"product_id": "P1", "video_id": "v2", "file": f2, "advertiser_id": "A1"},
        ])
        calls = []

        def fake_single(session, advertiser_id, plan_id, video_path, tab=None, task_id=""):
            stem = Path(video_path).stem
            calls.append((str(advertiser_id), str(plan_id), stem))
            return {"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                    "material_id": "m_" + stem, "message": "ok"}

        def fake_batch_rec(session, advertiser_id, plan_id, video_paths, tab=None, task_id=""):
            for p in video_paths:
                calls.append((str(advertiser_id), str(plan_id), Path(p).stem))
            return [{"status": "uploaded", "ad_id": str(plan_id), "video_id": Path(p).stem,
                     "material_id": "m_" + Path(p).stem, "message": "ok"}
                    for p in video_paths]

        orig_batch, orig_single = up_mod.upload_plan_batch, up_mod.upload_plan_video
        up_mod.upload_plan_batch, up_mod.upload_plan_video = fake_batch_rec, fake_single
        try:
            body = self.main.UploadBody(confirmed=True, dry_run=False, limit=10, account="acc")
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        finally:
            up_mod.upload_plan_batch, up_mod.upload_plan_video = orig_batch, orig_single
        self.assertEqual(sorted(calls), [
            ("A1", "AD1", "v1"), ("A1", "AD1", "v2"),
            ("A2", "AD2", "v1"), ("A2", "AD2", "v2"),
        ])
        self.assertEqual(res.get("remaining_keys"), 0)
        flows = {f["product_id"]: f for f in self.main._build_product_flows(tid)["products"]}
        for adv in ("A1", "A2"):
            vst = [v["upload_status"] for v in flows["P1"]["videos"]
                   if v.get("account_upload", {}).get(adv, {}).get("status") == "uploaded"]
            self.assertEqual(len(vst), 2)

    def test_upload_skips_already_success_targets_in_pending_key(self) -> None:
        """同一子账号×商品存在待回传时，已成功的目标不重复进入本批上传（计划条数=真实待回传）。"""
        from app.workers_py import upload_plan as up_mod

        tid = "t_pending_only"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "advertiser_name": "子1", "orders": 3},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 3},
        ])
        f1 = self._mkv("v1.mp4", "pending")
        f2 = self._mkv("v2.mp4", "pending")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": f1, "advertiser_id": "A1"},
            {"product_id": "P1", "video_id": "v2", "file": f2, "advertiser_id": "A1"},
        ])
        # v1 已成功（应跳过），v2 尚未上传（应进入本批）
        storage.record_uploaded_material(
            tid, "P1", f1, name="v1.mp4", video_id="v1", advertiser_id="A1",
            status="uploaded", message="ok", ad_id="AD1")
        calls = []

        def fake_single(session, advertiser_id, plan_id, video_path, tab=None, task_id=""):
            stem = Path(video_path).stem
            calls.append(stem)
            return {"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                    "material_id": "m_" + stem, "message": "ok"}

        orig_single = up_mod.upload_plan_video
        up_mod.upload_plan_video = fake_single
        try:
            body = self.main.UploadBody(confirmed=True, dry_run=False, limit=10, account="acc")
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        finally:
            up_mod.upload_plan_video = orig_single
        self.assertEqual(calls, ["v2"])
        self.assertEqual((res.get("planned_count") or 0), 1)

    def test_platform_duplicate_still_recorded_uploaded(self) -> None:
        """跨任务/跨商品同计划已有同名视频（平台去重）：当前任务仍记为已回传，不遗留待传。"""
        from app.workers_py import upload_plan as up_mod
        from app.upload_queue import build_product_upload_targets

        tid = "t_dup_platform"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "advertiser_name": "子1", "orders": 2},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 2},
        ])
        f1 = self._mkv("v1.mp4", "platform")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": f1, "advertiser_id": "A1"},
        ])
        build_product_upload_targets(tid, "P1", [{"video_id": "v1", "file": f1}])
        # 其它任务此前已把同视频传到同计划（平台侧已存在同名素材）
        storage.record_uploaded_material(
            "other_task", "P1", f1, name="v1.mp4", video_id="v1",
            advertiser_id="A1", status="uploaded", message="ok", ad_id="AD1")

        calls = []

        def fake_batch(session, advertiser_id, plan_id, video_paths, tab=None, task_id=""):
            out = []
            for p in video_paths:
                stem = Path(p).stem
                calls.append(stem)
                # 平台对重复素材会去重：不新增素材ID，但素材列表里已有该文件
                out.append({"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                            "material_id": "",
                            "message": f"计划素材已包含该视频：{p.name}（平台去重未重复新增，视为已存在）"})
            return out

        def fake_single(session, advertiser_id, plan_id, video_path, tab=None, task_id=""):
            stem = Path(video_path).stem
            calls.append(stem)
            return {"status": "uploaded", "ad_id": str(plan_id), "video_id": stem,
                    "material_id": "",
                    "message": f"计划素材已包含该视频：{Path(video_path).name}（平台去重未重复新增，视为已存在）"}

        orig_batch, orig_single = up_mod.upload_plan_batch, up_mod.upload_plan_video
        up_mod.upload_plan_batch, up_mod.upload_plan_video = fake_batch, fake_single
        try:
            body = self.main.UploadBody(confirmed=True, dry_run=False, limit=1, account="acc")
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        finally:
            up_mod.upload_plan_batch, up_mod.upload_plan_video = orig_batch, orig_single
        self.assertEqual(calls, ["v1"])
        self.assertEqual(res.get("remaining_keys"), 0)
        self.assertEqual(self._pending_count(tid), 0)
        targets = storage.list_upload_targets(tid)
        self.assertEqual([(r["video_id"], r["status"]) for r in targets], [("v1", "uploaded")])
        flows = {f["product_id"]: f for f in self.main._build_product_flows(tid)["products"]}
        self.assertEqual(flows["P1"]["videos"][0]["upload_status"], "uploaded")
        self.assertEqual(flows["P1"]["accounts"][0]["upload_targets"]["uploaded"], 1)

    def test_missing_file_and_no_plan_do_not_stay_pending(self) -> None:
        tid = "t_miss"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "orders": 3},
            {"product_id": "P2", "advertiser_id": "A1", "orders": 2},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 3},
            {"ad_id": "AD2", "advertiser_id": "A1", "product_id": "P2", "orders": 0},
        ])
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "ok", "file": self._mkv("ok.mp4")},
            {"product_id": "P1", "video_id": "gone", "file": os.path.join(self._vid_dir, "missing.mp4")},
            {"product_id": "P2", "video_id": "noplan", "file": self._mkv("noplan.mp4")},
        ])
        calls, saved = self._mock_upload_ok()
        try:
            body = self.main.UploadBody(confirmed=True, dry_run=False, limit=1, account="acc")
            res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
            # 无有单计划项一次性记录原因后剩余待处理归零，不再空转
            self.assertEqual(res.get("remaining_keys"), 0)
            self.assertGreaterEqual(res.get("failed"), 1)
        finally:
            self._restore_upload(saved)
        flows = {f["product_id"]: f for f in self.main._build_product_flows(tid)["products"]}
        v_map = {v["video_id"]: v for f in flows.values() for v in f["videos"]}
        self.assertEqual(v_map["ok"]["upload_status"], "uploaded")
        self.assertEqual(v_map["gone"]["upload_status"], "failed")
        self.assertIn("补跑下载", v_map["gone"]["upload_message"])
        self.assertEqual(v_map["noplan"]["upload_status"], "failed")
        # 待回传视频数归零（异常项进入需处理）
        pend = {"pending", "planned"}
        self.assertEqual(sum(1 for v in v_map.values() if v["upload_status"] in pend), 0)

    def test_orphan_pending_target_marked_failed_not_stuck(self) -> None:
        """视频文件缺失导致规划器覆盖不到的历史 pending 目标，不能永远滞留待回传。"""
        tid = "t_orphan_pending"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "orders": 5},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 5},
        ])
        missing_fp = os.path.join(self._vid_dir, "不存在.mp4")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "lost", "file": missing_fp},
        ])
        storage.upsert_download(tid, "P1", status="done", download_status="complete")
        storage.upsert_upload_targets([{
            "task_id": tid, "product_id": "P1", "advertiser_id": "A1",
            "advertiser_name": "子1", "ad_id": "AD1", "video_id": "lost",
            "file_path": missing_fp, "status": "pending",
        }])
        body = self.main.UploadBody(confirmed=True, dry_run=False, limit=5, account="acc")
        res = self.main._upload_plan_material(tid, body, "acc", str(_TMP_DIR))
        self.assertEqual(res.get("failed"), 1)
        targets = storage.list_upload_targets(tid)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["status"], "failed")
        self.assertIn("补跑下载", targets[0]["error"])
        self.assertEqual(targets[0]["attempts"], 1)
        summary = storage.upload_targets_summary(tid)
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(summary["failed"], 1)

    def test_repair_video_paths_after_storage_root_moved(self) -> None:
        # 视频存储目录从旧根迁移到新根：旧路径失效行应自动修复/去重，避免虚增并永久待回传
        tid = "t_move"
        storage.create_task(tid, "2026-12-24")
        new_root = Path(_TMP_DIR) / "新视频存储"
        storage.update_task(tid, download_dir=str(new_root))
        p1 = new_root / tid / "P1"
        p1.mkdir(parents=True, exist_ok=True)
        f_v1 = p1 / "v1.mp4"
        f_v1.write_bytes(b"\x00" * 2048)
        f_v2 = p1 / "v2.mp4"
        f_v2.write_bytes(b"\x00" * 2048)
        old_root = Path(_TMP_DIR) / "旧视频存储"
        storage.replace_videos(tid, [
            # 失效重复行：同视频已有有效行（v1）→ 应删除旧行
            {"product_id": "P1", "video_id": "v1", "file": str(old_root / tid / "P1" / "v1.mp4")},
            {"product_id": "P1", "video_id": "v1", "file": str(f_v1)},
            # 仅失效行但新目录能找到同名文件（v2）→ 应回写新路径
            {"product_id": "P1", "video_id": "v2", "file": str(old_root / tid / "P1" / "v2.mp4")},
        ])
        storage.upsert_download(tid, "P1", status="done", download_status="complete",
                                video_count=3, downloaded_videos=3, target_videos=3)
        n = self.main._repair_video_paths(tid)
        self.assertEqual(n, 2)
        rows = storage.list_videos(tid)
        self.assertEqual(len(rows), 2)
        by_vid = {str(r["video_id"]): str(r["file_path"]) for r in rows}
        self.assertEqual(os.path.normcase(by_vid["v1"]), os.path.normcase(str(f_v1)))
        self.assertEqual(os.path.normcase(by_vid["v2"]), os.path.normcase(str(f_v2)))
        flows = self.main._build_product_flows(tid)
        vids = [v for f in flows["products"] for v in f["videos"]]
        self.assertEqual(len(vids), 2)
        self.assertTrue(all(v["file_exists"] for v in vids))
        # 去重后已下载计数同步为真实有效条数，避免与已回传/待回传对不上
        self.assertEqual(flows["products"][0]["download"]["video_count"], 2)

    def test_write_upload_diagnostics_handles_blank_error(self) -> None:
        # 目标错误信息为空白时，诊断分组不能再抛 list index out of range
        tid = "t_diag"
        storage.create_task(tid, "2026-12-24")
        storage.upsert_upload_targets([{
            "task_id": tid, "product_id": "P1", "advertiser_id": "A1",
            "advertiser_name": "户1", "ad_id": "AD1", "video_id": "v1",
            "file_path": "/tmp/v1.mp4", "status": "failed", "error": "   \n  ",
        }])
        path = self.main.write_upload_diagnostics(tid, "test")
        self.assertTrue(path and os.path.exists(path))

    def test_reset_issue_materials_not_shown_as_issues(self) -> None:
        # 「重置异常回传项」写回的 empty 占位记录不能再被当成失败说明展示
        tid = "t_issue_reset"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "orders": 3},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 3},
        ])
        f_ok = self._mkv("v_issue.mp4")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v_issue", "file": f_ok},
        ])
        storage.upsert_download(tid, "P1", status="done", download_status="complete")
        storage.record_uploaded_material(
            tid, "P1", f_ok, name=os.path.basename(f_ok), video_id="v_issue",
            advertiser_id="A1", status="failed", message="计划已暂停", ad_id="AD1",
        )
        flows1 = self.main._build_product_flows(tid)
        f1 = flows1["products"][0]
        self.assertEqual(len(f1["upload"]["issues"]), 1)
        self.assertEqual(f1["videos"][0]["upload_status"], "failed")
        storage.reset_upload_issue_materials(tid)
        flows2 = self.main._build_product_flows(tid)
        f2 = flows2["products"][0]
        self.assertEqual(len(f2["upload"]["issues"]), 0)
        self.assertEqual(f2["videos"][0]["upload_status"], "pending")

    def test_rerun_issues_marks_corrupt_video_for_redownload(self) -> None:
        # 异常项一键重跑：损坏源视频转存备份并移出记录，对应商品重置为待下载；其它失败项重置为待回传
        from unittest import mock
        tid = "t_rerun_issues"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "orders": 2},
        ])
        storage.replace_plans(tid, [
            {"ad_id": "AD1", "advertiser_id": "A1", "product_id": "P1", "orders": 2},
        ])
        f_bad = self._mkv("bad.mp4")
        f_ok = self._mkv("ok.mp4")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "bad", "file": f_bad},
            {"product_id": "P1", "video_id": "ok", "file": f_ok},
        ])
        storage.upsert_download(tid, "P1", status="done", download_status="complete",
                                video_count=2, downloaded_videos=2, target_videos=2)
        storage.record_uploaded_material(
            tid, "P1", f_bad, name="bad.mp4", video_id="bad", advertiser_id="A1",
            status="rejected_spec", ad_id="AD1",
            message="本地预处理失败，未上传：源视频文件不完整：标称 74.6s，实际仅能解码 2.5s",
        )
        storage.record_uploaded_material(
            tid, "P1", f_ok, name="ok.mp4", video_id="ok", advertiser_id="A1",
            status="failed", ad_id="AD1", message="上传超时：TimeoutError",
        )
        backup_root = Path(self._vid_dir) / "data"
        with mock.patch.object(self.main.config, "DATA_DIR", backup_root):
            out = self.main.api_rerun_issues(tid)
        self.assertEqual(out["corrupt_videos_removed"], 1)
        self.assertTrue(out["redownload_required"])
        self.assertEqual(out["redownload_pids"], ["P1"])
        # 明细必须精确到商品ID/子账号/视频ID，便于前端与日志定位
        self.assertEqual(len(out["corrupt_videos"]), 1)
        cv = out["corrupt_videos"][0]
        self.assertEqual(cv["product_id"], "P1")
        self.assertEqual(cv["advertiser_id"], "A1")
        self.assertEqual(cv["video_id"], "bad")
        self.assertEqual(cv["file"], "bad.mp4")
        self.assertTrue(bool(cv["backup_path"]))
        self.assertEqual(len(out["corrupt_products"]), 1)
        cp = out["corrupt_products"][0]
        self.assertEqual(cp["product_id"], "P1")
        self.assertEqual(cp["removed_video_ids"], ["bad"])
        self.assertEqual(cp["missing_videos"], 1)
        self.assertEqual(len(out["issue_products"]), 1)
        ip = out["issue_products"][0]
        self.assertEqual(ip["product_id"], "P1")
        self.assertEqual(ip["advertiser_id"], "A1")
        self.assertEqual(ip["failed"], 1)
        self.assertEqual(ip["rejected_spec"], 1)
        # 坏文件已移出下载目录（转存备份），好文件保留；videos 表只剩好视频
        self.assertFalse(os.path.exists(f_bad))
        self.assertTrue(os.path.exists(f_ok))
        backups = list((backup_root / "corrupt_backup" / tid).rglob("bad.mp4"))
        self.assertEqual(len(backups), 1)
        rows = storage.list_videos(tid)
        self.assertEqual([str(r["video_id"]) for r in rows], ["ok"])
        # 对应商品下载状态重置为待下载，且仍保留目标数以便只补缺失的 1 支
        d = storage.get_download(tid, "P1")
        self.assertEqual(str(d.get("status") or ""), "pending")
        self.assertEqual(str(d.get("download_status") or ""), "")
        self.assertEqual(int(d.get("target_videos") or 0), 2)
        self.assertEqual(int(d.get("video_count") or 0), 1)
        # 其它失败项也被重置为待回传
        flows = self.main._build_product_flows(tid)
        vs = {v["video_id"]: v["upload_status"] for v in flows["products"][0]["videos"]}
        self.assertEqual(vs.get("ok"), "pending")
        self.assertNotIn("bad", vs)

    def test_recover_keeps_pending_redownload_and_video_ids(self) -> None:
        # 补录扫描不能把「待补下缺失视频」的商品改回完成，也不能整表重写导致记录ID/条数抖动
        tid = "t_recover_stable"
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "orders": 2},
        ])
        f1 = self._mkv("r1.mp4")
        f2 = self._mkv("r2.mp4")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "r1", "file": f1},
            {"product_id": "P1", "video_id": "r2", "file": f2},
        ])
        rows0 = storage.list_videos(tid)
        ids0 = [int(r["id"]) for r in rows0]
        out_dir = os.path.join(self._vid_dir, tid)
        os.makedirs(os.path.join(out_dir, "P1"), exist_ok=True)
        # 指向任务目录里的文件，确保扫描不会因路径问题误判
        Path(os.path.join(out_dir, "P1", "r1.mp4")).write_bytes(b"\x00" * 2048)
        Path(os.path.join(out_dir, "P1", "r2.mp4")).write_bytes(b"\x00" * 2048)
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "r1", "file": os.path.join(out_dir, "P1", "r1.mp4")},
            {"product_id": "P1", "video_id": "r2", "file": os.path.join(out_dir, "P1", "r2.mp4")},
        ])
        ids0 = [int(r["id"]) for r in storage.list_videos(tid)]
        storage.upsert_download(tid, "P1", status="done", download_status="complete",
                                video_count=2, downloaded_videos=2, target_videos=2)
        self.main._recover_local_videos(tid)
        self.assertEqual([int(r["id"]) for r in storage.list_videos(tid)], ids0)
        # 模拟损坏视频被移除后：只剩 1 个有效视频、目标仍 2（缺 1 支待补下）
        storage.delete_video_rows_by_ids(tid, [ids0[0]])
        storage.upsert_download(tid, "P1", status="pending", download_status="",
                                video_count=1, downloaded_videos=1,
                                target_videos=2, missing_videos=1)
        self.main._recover_local_videos(tid)
        d = storage.get_download(tid, "P1")
        self.assertEqual(str(d.get("status") or ""), "pending")
        self.assertNotEqual(str(d.get("download_status") or ""), "complete")
        # 再跑一次不应新增重复记录
        self.main._recover_local_videos(tid)
        self.assertEqual(len(storage.list_videos(tid)), 1)


if __name__ == "__main__":
    unittest.main()
