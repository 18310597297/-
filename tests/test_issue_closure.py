"""异常闭环补全：下载阶段坏片校验/冻结、计划不可用快速判定、复查/忽略归档。

运行：python tests/test_issue_closure.py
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

_TMP_DIR = tempfile.mkdtemp(prefix="juliang_closure_")
_DB_FILE = os.path.join(_TMP_DIR, "test_juliang.db")
os.environ["JULIANG_DB"] = _DB_FILE

from app import issue_rules, storage  # noqa: E402
from app.workers_py import download_videos, upload_plan  # noqa: E402


class ClosureTestBase(unittest.TestCase):
    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = _DB_FILE + suffix
            if os.path.exists(p):
                os.remove(p)
        storage.DB_PATH = _DB_FILE
        storage.init_db()
        os.environ["JULIANG_DB"] = _DB_FILE
        self._vid_dir = os.path.join(_TMP_DIR, "vids")
        os.makedirs(self._vid_dir, exist_ok=True)
        from app import main as main_mod
        self.main = main_mod
        self._orig_session = main_mod._get_session
        self._orig_resolve = main_mod._resolve_upload_account
        main_mod._get_session = lambda account=None: object()
        main_mod._resolve_upload_account = lambda account=None: ("", "")
        self._backup = os.path.join(_TMP_DIR, "data_backup")
        os.makedirs(self._backup, exist_ok=True)
        self._data_patch = mock.patch.object(main_mod.config, "DATA_DIR", Path(self._backup))
        self._data_patch.start()

    def tearDown(self) -> None:
        self._data_patch.stop()
        self.main._get_session = self._orig_session
        self.main._resolve_upload_account = self._orig_resolve

    def _mkv(self, name: str) -> str:
        p = os.path.join(self._vid_dir, name)
        Path(p).write_bytes(b"\x00" * 2048)
        return p

    def _seed(self, tid: str, videos: list[dict], plans: list[dict] | None = None) -> None:
        storage.create_task(tid, "2026-12-24")
        storage.replace_products(tid, [
            {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A1",
             "advertiser_name": "子账号1", "orders": 5},
        ])
        storage.replace_plans(tid, plans or [
            {"ad_id": "AD1", "ad_name": "计划一", "advertiser_id": "A1",
             "product_id": "P1", "orders": 5},
        ])
        storage.replace_videos(tid, videos)
        storage.upsert_download(tid, "P1", status="done", download_status="complete",
                                video_count=len(videos), downloaded_videos=len(videos),
                                target_videos=len(videos))

    def _mat(self, tid: str, vid: str, fp: str, status: str, msg: str,
             adv: str = "A1", ad_id: str = "AD1") -> None:
        storage.record_uploaded_material(
            tid, "P1", fp, name=os.path.basename(fp), video_id=vid, advertiser_id=adv,
            status=status, message=msg, ad_id=ad_id,
        )

    def _tgt(self, tid: str, vid: str, fp: str, status: str, err: str,
             adv: str = "A1", ad_id: str = "AD1") -> None:
        storage.upsert_upload_targets([{
            "task_id": tid, "product_id": "P1", "advertiser_id": adv,
            "advertiser_name": "子账号1", "ad_id": ad_id, "video_id": vid,
            "file_path": fp, "status": status, "error": err,
        }])


class DownloadIntegrityTest(ClosureTestBase):
    def _fake_run(self, stderr: str, rc: int = 0):
        m = mock.Mock()
        m.returncode = rc
        m.stderr = stderr.encode("utf-8")
        return m

    def test_validate_mp4_integrity_detects_truncated_and_ok(self) -> None:
        fp = os.path.join(_TMP_DIR, "probe.mp4")
        Path(fp).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 4096)
        with mock.patch.object(upload_plan, "_mp4_duration", return_value=74.6), \
                mock.patch.object(upload_plan, "_ffmpeg_lookup", return_value="ffmpeg"), \
                mock.patch.object(download_videos.subprocess, "run",
                                  return_value=self._fake_run(
                                      "frame= 10 fps=0 time=00:00:03.40 bitrate=1kbits/s")):
            ok, err = download_videos.validate_mp4_integrity(fp)
        self.assertFalse(ok)
        self.assertIn("源视频文件不完整", err)
        self.assertIn("74.6", err)
        self.assertIn("3.4", err)
        with mock.patch.object(upload_plan, "_mp4_duration", return_value=74.6), \
                mock.patch.object(upload_plan, "_ffmpeg_lookup", return_value="ffmpeg"), \
                mock.patch.object(download_videos.subprocess, "run",
                                  return_value=self._fake_run(
                                      "frame= 200 fps=0 time=00:01:14.60 bitrate=1kbits/s")):
            ok2, err2 = download_videos.validate_mp4_integrity(fp)
        self.assertTrue(ok2, err2)

    def test_validate_mp4_integrity_rejects_non_ftyp(self) -> None:
        fp = os.path.join(_TMP_DIR, "bad.mp4")
        Path(fp).write_bytes(b"\x00\x00\x00\x08CTYPxxxx")
        ok, err = download_videos.validate_mp4_integrity(fp)
        self.assertFalse(ok)
        self.assertIn("非 MP4", err)

    def test_persist_corrupt_source_freezes_and_shows_in_issues(self) -> None:
        tid = "t_dl_corrupt"
        fp = self._mkv("bad.mp4")
        self._seed(tid, [{"product_id": "P1", "video_id": "V1", "file": fp}])
        # 模拟下载阶段已自动补下 1 次（台账记 1 次）
        storage.bump_issue_retry_count(tid, "P1", "V1", "redownload")
        msg = ("源视频文件不完整：标称 74.6s，实际仅能解码 3.4s"
               "（已自动补下 1 次仍不完整，已移除坏文件并冻结该视频）")
        download_videos._persist_corrupt_source(
            tid, "P1", "A1", "子账号1", "V1", fp, msg)
        self.assertTrue(storage.is_source_video_frozen(tid, "P1", "V1"))
        rows = storage.list_upload_targets(tid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["issue_type"], "D")
        self.assertEqual(rows[0]["issue_code"], "D_CORRUPT_REPEAT")
        self.assertGreater(int(rows[0]["frozen_at"] or 0), 0)
        self.assertEqual(str(rows[0]["ad_id"] or ""), "")
        entries = self.main._diagnose_upload_issues(tid, self.main._build_product_flows(tid))
        frozen = [e for e in entries if e.get("frozen")]
        self.assertEqual(len(frozen), 1)
        self.assertEqual(frozen[0]["video_id"], "V1")
        self.assertEqual(frozen[0]["issue_code"], "D_CORRUPT_REPEAT")


class PlanFailFastTest(ClosureTestBase):
    def test_plan_unavailable_result_marks_and_skips_rest(self) -> None:
        r = {"status": "failed", "ad_id": "AD1", "video_id": None,
             "message": "计划 AD1 当前为已暂停/已删除，请先启用计划再上传素材",
             "plan_unavailable": True, "issue_code": "C_PLAN_UNAVAILABLE"}
        self.assertTrue(self.main._plan_unavailable_message(r))
        cls = issue_rules.classify_upload_result(r)
        self.assertEqual(cls["issue_code"], "C_PLAN_UNAVAILABLE")
        self.assertTrue(cls["frozen"])
        # 同计划其余视频直接复用结果，不重复尝试
        r2 = self.main._skip_plan_result({"ad_id": "AD1", "video_id": "V2"}, r)
        self.assertEqual(r2["status"], "failed")
        self.assertEqual(r2["video_id"], "V2")
        self.assertEqual(r2["issue_code"], "C_PLAN_UNAVAILABLE")
        self.assertTrue(r2.get("plan_unavailable"))
        # 落库直接冻结 C 类（消息文本亦可判定）
        tid = "t_plan_freeze"
        f1 = self._mkv("p1.mp4")
        f2 = self._mkv("p2.mp4")
        self._seed(tid, [
            {"product_id": "P1", "video_id": "V1", "file": f1},
            {"product_id": "P1", "video_id": "V2", "file": f2},
        ])
        self._tgt(tid, "V1", f1, "failed", r["message"])
        self._tgt(tid, "V2", f2, "failed", r["message"])
        rows = {x["video_id"]: x for x in storage.list_upload_targets(tid)}
        for vid in ("V1", "V2"):
            self.assertEqual(rows[vid]["issue_type"], "C")
            self.assertEqual(rows[vid]["issue_code"], "C_PLAN_UNAVAILABLE")
            self.assertGreater(int(rows[vid]["frozen_at"] or 0), 0)

    def test_not_found_result_shape(self) -> None:
        r = {"status": "failed", "ad_id": "AD9", "video_id": "v.mp4",
             "message": "搜索不到计划 AD9 的结果行（计划可能已删除或无权限），无法进入素材列表",
             "plan_unavailable": True, "issue_code": "C_PLAN_NOT_FOUND"}
        cls = issue_rules.classify_upload_result(r)
        self.assertEqual(cls["issue_code"], "C_PLAN_NOT_FOUND")
        self.assertTrue(cls["frozen"])
        self.assertTrue(self.main._plan_unavailable_message(r))


class RecheckAndDismissTest(ClosureTestBase):
    def _seed_plan_frozen(self, tid: str, n_videos: int = 2, plan: str = "AD1",
                          code: str = "C_PLAN_UNAVAILABLE") -> list[str]:
        msgs = {
            "C_PLAN_UNAVAILABLE": f"计划 {plan} 当前为已暂停/已删除，请先启用计划再上传素材",
            "C_PLAN_NOT_FOUND": f"搜索不到计划 {plan} 的结果行（计划可能已删除或无权限），无法进入素材列表",
        }
        vids: list[str] = []
        videos = []
        for i in range(n_videos):
            fp = self._mkv(f"{plan}_{i}.mp4")
            vid = f"V{i}"
            vids.append(vid)
            videos.append({"product_id": "P1", "video_id": vid, "file": fp})
        self._seed(tid, videos, [
            {"ad_id": plan, "ad_name": "计划一", "advertiser_id": "A1",
             "product_id": "P1", "orders": 5},
        ])
        for i, vid in enumerate(vids):
            fp = videos[i]["file"]
            self._mat(tid, vid, fp, "failed", msgs[code], ad_id=plan)
            self._tgt(tid, vid, fp, "failed", msgs[code], ad_id=plan)
        return vids

    def test_recheck_recovers_plan_once_and_unfreezes_all(self) -> None:
        tid = "t_recheck_ok"
        self._seed_plan_frozen(tid, n_videos=2)
        calls = []

        def _fake_check(session, adv, ad_id, tab=None, task_id=""):
            calls.append((adv, ad_id))
            return {"status": "available", "message": "ok"}

        with mock.patch.object(upload_plan, "check_plan_status", side_effect=_fake_check):
            res = self.main.api_recheck_plan_issues(tid)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["checked_plans"], 1)
        self.assertEqual(len(calls), 1)  # 同一计划只检查一次
        self.assertEqual(res["recovered_targets"], 2)
        rows = storage.list_upload_targets(tid)
        for r in rows:
            self.assertEqual(r["status"], "pending")
            self.assertEqual(int(r["frozen_at"] or 0), 0)
            self.assertEqual(r["issue_code"], "")
        flows = self.main._build_product_flows(tid)
        for v in [v for f in flows["products"] for v in f["videos"]]:
            self.assertEqual(v["upload_status"], "pending")

    def test_recheck_skips_paused_deleted_stopped_plan_as_not_failed(self) -> None:
        """计划已暂停/已删除/已停止全域投放：标记已跳过（不计失败），不再保留冻结失败。"""
        for idx, st in enumerate(("deleted", "paused", "stopped")):
            tid = f"t_recheck_skip_{st}"
            self._seed_plan_frozen(tid, n_videos=1, plan="AD9", code="C_PLAN_NOT_FOUND")
            with mock.patch.object(upload_plan, "check_plan_status",
                                   return_value={"status": st, "message": st}):
                res = self.main.api_recheck_plan_issues(tid)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["checked_plans"], 1)
            self.assertEqual(res["recovered_targets"], 0)
            self.assertEqual(res["still_frozen"], [])
            self.assertEqual(res["skipped_targets"], 1)
            self.assertEqual(len(res["skipped_plans"]), 1)
            self.assertEqual(res["skipped_plans"][0]["status"], st)
            rows = storage.list_upload_targets(tid)
            self.assertEqual(rows[0]["status"], "skipped_already_present")
            self.assertEqual(int(rows[0]["frozen_at"] or 0), 0)
            self.assertEqual(rows[0]["issue_code"], "")
            flows = self.main._build_product_flows(tid)
            v = [x for f in flows["products"] for x in f["videos"]][0]
            self.assertEqual(v["upload_status"], "skipped_already_present")
            self.assertIn("已跳过", v["upload_message"])
            s = storage.upload_targets_summary(tid)
            self.assertEqual(s["failed"], 0)
            self.assertEqual(s["skipped"], 1)

    def test_plan_skip_kind_detects_stopped_label(self) -> None:
        self.assertEqual(upload_plan._plan_skip_kind("计划已暂停 188"), "已暂停/已删除")
        self.assertEqual(upload_plan._plan_skip_kind("计划已删除 188"), "已暂停/已删除")
        # 已停止全域投放标签（无投放中）：跳过
        self.assertEqual(upload_plan._plan_skip_kind("188 停止全域投放 查看素材"),
                         "已停止全域投放")
        # 活跃计划行里带「停止全域投放」操作按钮且显示投放中：不能误判为已停止
        self.assertEqual(upload_plan._plan_skip_kind("188 投放中 停止全域投放"), "")

    def test_dismiss_archives_plan_frozen_only_and_hides_everywhere(self) -> None:
        tid = "t_dismiss"
        vids = self._seed_plan_frozen(tid, n_videos=2)
        # 额外一类规格冻结：默认归档不应影响它
        f_spec = self._mkv("spec.mp4")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "V1", "file": self._mkv("d0.mp4")},
            {"product_id": "P1", "video_id": "V2", "file": self._mkv("d1.mp4")},
            {"product_id": "P1", "video_id": "VS", "file": f_spec},
        ])
        msg_spec = "平台判定规格不符 540x960"
        self._mat(tid, "VS", f_spec, "rejected_spec", msg_spec)
        self._tgt(tid, "VS", f_spec, "rejected_spec", msg_spec)
        res = self.main.api_dismiss_upload_issues(tid)
        self.assertEqual(res["dismissed_targets"], 2)
        rows = {r["video_id"]: r for r in storage.list_upload_targets(tid)}
        for vid in vids:
            self.assertGreater(int(rows[vid]["ignored_at"] or 0), 0)
        self.assertEqual(int(rows["VS"]["ignored_at"] or 0), 0)
        # 忽略后不再出现在异常清单/诊断文件/待回传
        entries = self.main._diagnose_upload_issues(tid, self.main._build_product_flows(tid))
        frozen = [e for e in entries if e.get("frozen")]
        self.assertEqual(len(frozen), 1)
        self.assertEqual(frozen[0]["video_id"], "VS")
        path = self.main.write_upload_diagnostics(tid, "test")
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(payload["frozen_count"], 1)
        flows = self.main._build_product_flows(tid)
        vmap = {v["video_id"]: v for f in flows["products"] for v in f["videos"]}
        self.assertEqual(vmap["V1"]["upload_status"], "ignored")
        self.assertFalse(vmap["V1"]["issue_frozen"])
        self.assertTrue(vmap["VS"]["issue_frozen"])
        # 解除冻结不会复活已归档项
        self.assertFalse(storage.unfreeze_upload_targets(tid, [{
            "product_id": "P1", "advertiser_id": "A1", "ad_id": "AD1",
            "video_id": "V1",
        }]))
        self.assertGreater(int(
            {r["video_id"]: r for r in storage.list_upload_targets(tid)}["V1"]["ignored_at"] or 0), 0)


class AuthExpiredSkipTest(ClosureTestBase):
    def test_body_auth_expired_detection(self) -> None:
        self.assertTrue(upload_plan._body_auth_expired(
            "以下全域投放授权已失效，相关全域投放不可用"))
        self.assertTrue(upload_plan._body_auth_expired("全域投放 授权已失效"))
        self.assertFalse(upload_plan._body_auth_expired("视频列表 共30个视频 审核通过"))

    def test_auth_popup_sets_skip_mark(self) -> None:
        class FakeTab:
            def __init__(self, hit: bool) -> None:
                self.hit = hit

            def run_js(self, js, timeout=8):
                return self.hit

        t1 = FakeTab(True)
        with mock.patch.object(upload_plan.time, "sleep", lambda *_a: None):
            self.assertTrue(upload_plan._auth_expired_popup(t1))
        self.assertTrue(upload_plan._auth_expired_skip_hit(t1))
        t2 = FakeTab(False)
        self.assertFalse(upload_plan._auth_expired_popup(t2))
        self.assertFalse(upload_plan._auth_expired_skip_hit(t2))

    def test_auth_popup_matches_real_modal_dom_and_slots_tab(self) -> None:
        captured = {}

        class SlottedTab:
            __slots__ = ("url",)

            def __init__(self) -> None:
                self.url = ""

            def run_js(self, js, timeout=8):
                captured["js"] = js
                return True

        tab = SlottedTab()
        with mock.patch.object(upload_plan.time, "sleep", lambda *_a: None):
            self.assertTrue(upload_plan._auth_expired_popup(tab))
        # 真实弹窗 DOM：.tools-vmok-plugin-modal__body 内的 div.operate-button 我知道了
        self.assertIn(".tools-vmok-plugin-modal__body", captured["js"])
        self.assertIn("operate-button", captured["js"])
        # 标签对象不可 setattr 时也要能命中跳过标记（全局表兜底）
        self.assertTrue(upload_plan._auth_expired_skip_hit(tab))
        upload_plan._clear_auth_expired(tab)
        self.assertFalse(upload_plan._auth_expired_skip_hit(tab))

    def test_upload_plan_video_skips_on_auth_popup(self) -> None:
        class FakeSet:
            def activate(self):
                pass

        class FakeTab:
            url = ""
            set = FakeSet()

            def get(self, url, timeout=60):
                self.url = url

            def run_js(self, js, timeout=8):
                # 模拟导航后页面出现「全域投放授权已失效」弹窗
                return True

        fp = self._mkv("auth_skip.mp4")
        tab = FakeTab()
        with mock.patch.object(upload_plan, "_prepare_upload_source",
                               return_value=(Path(fp), "", "")), \
                mock.patch.object(upload_plan.time, "sleep", lambda *_a: None):
            res = upload_plan.upload_plan_video(
                object(), "A1", "AD1", fp, tab=tab, task_id="t_auth_video")
        self.assertEqual(res["status"], "skipped_already_present")
        self.assertEqual(res["ad_id"], "AD1")
        self.assertEqual(res["video_id"], "auth_skip")
        self.assertIn("全域投放授权已失效", res["message"])
        self.assertIn("正常结束", res["message"])
        self.assertIn("不计入未完成上传", res["message"])
        self.assertNotIn("plan_unavailable", res)

    def test_auth_skip_counts_as_normal_completion(self) -> None:
        tid = "t_auth_skip_flow"
        fp = self._mkv("auth_ok.mp4")
        self._seed(tid, [{"product_id": "P1", "video_id": "auth_ok", "file": fp}])
        msg = upload_plan._AUTH_EXPIRED_SKIP_MSG
        self._mat(tid, "auth_ok", fp, "skipped_already_present", msg)
        self._tgt(tid, "auth_ok", fp, "skipped_already_present", msg)
        flows = self.main._build_product_flows(tid)
        prod = flows["products"][0]
        v = prod["videos"][0]
        self.assertEqual(v["upload_status"], "skipped_already_present")
        self.assertFalse(v["issue_frozen"])
        self.assertIn("全域投放授权已失效", v["upload_message"])
        self.assertEqual(prod["upload"]["issues"], [])
        self.assertEqual(prod["upload"]["status"], "done")
        self.assertEqual(prod["upload"]["pending"], 0)
        entries = self.main._diagnose_upload_issues(tid, flows)
        self.assertEqual(entries, [])
        payload = json.loads(Path(self.main.write_upload_diagnostics(tid, "test")).read_text(
            encoding="utf-8"))
        self.assertEqual(payload["non_success_count"], 0)
        self.assertEqual(payload["issue_type_counts"], {})

    def test_quota_ledger_sentinel_9999_ignored(self) -> None:
        storage.record_quota("profile:P1", 199, kind="preview", note="source=api")
        storage.record_quota("profile:P1", 9999, kind="preview", note="live refresh account=P1")
        # 模拟旧版本已入库的 9999 记录：读取时也要被过滤，不能覆盖 199
        with storage.conn() as c:
            c.execute(
                "INSERT INTO quota_ledger(login_name,kind,remaining,observed_at,note) "
                "VALUES(?,?,?,?,?)",
                ("profile:P1", "preview", 9999, int(storage._now()) + 5, "旧占位"),
            )
        self.assertEqual(storage.latest_quota("profile:P1", kind="preview"), 199)
        got = storage.latest_quota_many(["profile:P1"], kind="preview")
        self.assertEqual(got["profile:P1"]["remaining"], 199)
        self.assertEqual(
            storage.quota_history("profile:P1", kind="preview")[0]["remaining"], 199)

    def test_auto_upload_concurrency_reads_runtime_setting(self) -> None:
        orig = self.main.config.UPLOAD_CONCURRENCY
        try:
            self.main.config.UPLOAD_CONCURRENCY = 4
            self.assertEqual(self.main._auto_upload_concurrency(), 4)
            self.main.config.UPLOAD_CONCURRENCY = 1
            self.assertEqual(self.main._auto_upload_concurrency(), 1)
            self.main.config.UPLOAD_CONCURRENCY = 99
            self.assertEqual(self.main._auto_upload_concurrency(),
                             int(self.main.config.UPLOAD_CONCURRENCY_MAX))
        finally:
            self.main.config.UPLOAD_CONCURRENCY = orig


class AutoRerunAllTest(ClosureTestBase):
    def test_auto_rerun_self_heal_recheck_archive_and_unfreeze(self) -> None:
        tid = "t_auto_rerun"
        f1 = self._mkv("a1.mp4")
        f2 = self._mkv("a2.mp4")
        f3 = self._mkv("a3.mp4")
        self._seed(tid, [
            {"product_id": "P1", "video_id": "V1", "file": f1},
            {"product_id": "P1", "video_id": "V2", "file": f2},
            {"product_id": "P1", "video_id": "V3", "file": f3},
        ])
        # B 临时失败
        self._tgt(tid, "V1", f1, "failed", "切换超时，请重试")
        # C 计划不可用
        self._tgt(tid, "V2", f2, "failed",
                  "计划 AD1 当前为已暂停/已删除，请先启用计划再上传素材", adv="A1", ad_id="AD1")
        # D 页面结构异常
        self._tgt(tid, "V3", f3, "failed", "未找到『添加视频』按钮", adv="A1", ad_id="AD2")
        recheck_ret = {
            "ok": True, "checked_plans": 1, "recovered_plans": [],
            "recovered_targets": 0, "recovered_items": [], "still_frozen": [
                {"advertiser_id": "A1", "ad_id": "AD1", "status": "unavailable"}],
            "summary": "已复查 1 个计划：仍不可用",
        }
        with mock.patch.object(self.main, "api_recheck_plan_issues",
                               return_value=recheck_ret) as m_recheck:
            r = self.main.api_auto_rerun_issues(tid)
        m_recheck.assert_called_once()
        self.assertTrue(r["ok"])
        self.assertGreaterEqual(r["reset_uploads"], 1)      # B 自愈
        self.assertGreaterEqual(r["dismissed_targets"], 1)  # C 不可用计划自动归档
        self.assertGreaterEqual(r["unfrozen_targets"], 1)   # D 自动解除冻结重试
        rows = {x["video_id"]: x for x in storage.list_upload_targets(tid)}
        self.assertEqual(rows["V1"]["status"], "pending")               # B 已重置待重试
        self.assertGreater(int(rows["V2"].get("ignored_at") or 0), 0)   # C 已归档
        self.assertEqual(rows["V3"]["status"], "pending")               # D 已解冻待重试
        self.assertEqual(int(rows["V3"].get("frozen_at") or 0), 0)
        self.assertIn("自动归档不可用计划", r["summary"])
        self.assertIn("解除冻结并重试", r["summary"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
