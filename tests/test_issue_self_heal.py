"""异常闭环自愈：分类 A/B/C/D、冻结不重试、重试上限、坏片重下一次、解除冻结与诊断清单。

运行：python tests/test_issue_self_heal.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DIR = tempfile.mkdtemp(prefix="juliang_selfheal_")
_DB_FILE = os.path.join(_TMP_DIR, "test_juliang.db")
os.environ["JULIANG_DB"] = _DB_FILE

from app import issue_rules, storage  # noqa: E402


class IssueRulesTest(unittest.TestCase):
    def test_classify_abcd(self) -> None:
        a = issue_rules.classify_upload_issue(
            "rejected_spec", "本地预处理失败，未上传：源视频文件不完整：标称 74.6s，实际仅能解码 2.5s")
        self.assertEqual(a["issue_type"], "A")
        self.assertEqual(a["issue_code"], "A_CORRUPT")
        self.assertFalse(a["frozen"])
        self.assertEqual(a["action"], issue_rules.ACTION_REDOWNLOAD)

        a_miss = issue_rules.classify_upload_issue(
            "failed", "本地视频文件不存在，需点击「补跑下载」重新下载：x.mp4")
        self.assertEqual(a_miss["issue_code"], "A_MISSING_FILE")
        self.assertFalse(a_miss["frozen"])

        # 坏片已自动重下 1 次仍不完整 → D 冻结
        d_rep = issue_rules.classify_upload_issue(
            "rejected_spec", "源视频文件不完整：标称 10s", redownload_count=1)
        self.assertEqual(d_rep["issue_type"], "D")
        self.assertEqual(d_rep["issue_code"], "D_CORRUPT_REPEAT")
        self.assertTrue(d_rep["frozen"])

        b = issue_rules.classify_upload_issue("failed", "批量上传异常: TimeoutError")
        self.assertEqual(b["issue_type"], "B")
        self.assertEqual(b["issue_code"], "B_TEMP")
        self.assertFalse(b["frozen"])
        b_ex = issue_rules.classify_upload_issue("failed", "批量上传异常: TimeoutError", retry_count=3)
        self.assertEqual(b_ex["issue_type"], "D")
        self.assertEqual(b_ex["issue_code"], "D_RETRY_EXHAUSTED")
        self.assertTrue(b_ex["frozen"])

        c1 = issue_rules.classify_upload_issue(
            "failed", "计划 1884 当前为已暂停/已删除，请先启用计划再上传素材")
        self.assertEqual(c1["issue_type"], "C")
        self.assertEqual(c1["issue_code"], "C_PLAN_UNAVAILABLE")
        self.assertTrue(c1["frozen"])
        c2 = issue_rules.classify_upload_issue(
            "failed", "搜索不到计划 1885 的结果行（计划可能已删除或无权限），无法进入素材列表")
        self.assertEqual(c2["issue_code"], "C_PLAN_NOT_FOUND")
        self.assertTrue(c2["frozen"])
        c3 = issue_rules.classify_upload_issue("no_plan", "未找到该商品在该子账号下的有单计划")
        self.assertEqual(c3["issue_code"], "C_NO_PLAN")
        self.assertTrue(c3["frozen"])

        d1 = issue_rules.classify_upload_issue(
            "failed", "找到计划 1 但未找到/点不开『素材』入口（页面结构变化），无法进入素材列表")
        self.assertEqual(d1["issue_type"], "D")
        self.assertEqual(d1["issue_code"], "D_MATERIAL_ENTRY")
        self.assertTrue(d1["frozen"])
        d2 = issue_rules.classify_upload_issue(
            "failed", "当前主账号下未找到子账号 户1（A1），该计划未执行回传")
        self.assertEqual(d2["issue_code"], "D_SUBACCOUNT")
        self.assertTrue(d2["frozen"])
        d3 = issue_rules.classify_upload_issue("rejected_spec", "平台判定规格不符 540x960")
        self.assertEqual(d3["issue_code"], "D_SPEC")
        self.assertTrue(d3["frozen"])


class IssueSelfHealTestBase(unittest.TestCase):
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
        main_mod._get_session = lambda account=None: object()
        self._backup = os.path.join(_TMP_DIR, "data_backup")
        os.makedirs(self._backup, exist_ok=True)
        self._data_patch = mock.patch.object(main_mod.config, "DATA_DIR", Path(self._backup))
        self._data_patch.start()

    def tearDown(self) -> None:
        self._data_patch.stop()
        self.main._get_session = self._orig_session

    def _mkv(self, name: str, sub: str = "") -> str:
        d = os.path.join(self._vid_dir, sub)
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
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


class FreezeStorageTest(IssueSelfHealTestBase):
    def test_freeze_excluded_from_claim_and_reset(self) -> None:
        tid = "t_freeze"
        v1 = self._mkv("v1.mp4")
        v2 = self._mkv("v2.mp4")
        v3 = self._mkv("v3.mp4")
        self._seed(tid, [
            {"product_id": "P1", "video_id": "v1", "file": v1},
            {"product_id": "P1", "video_id": "v2", "file": v2},
            {"product_id": "P1", "video_id": "v3", "file": v3},
        ])
        self._tgt(tid, "v1", v1, "failed",
                  "计划 AD1 当前为已暂停/已删除，请先启用计划再上传素材")
        self._tgt(tid, "v2", v2, "failed", "批量上传异常: TimeoutError")
        self._tgt(tid, "v3", v3, "pending", "")
        rows = {r["video_id"]: r for r in storage.list_upload_targets(tid)}
        self.assertEqual(rows["v1"]["issue_type"], "C")
        self.assertGreater(int(rows["v1"]["frozen_at"] or 0), 0)
        self.assertEqual(rows["v2"]["issue_type"], "B")
        self.assertEqual(int(rows["v2"]["frozen_at"] or 0), 0)

        # 正常「补跑」重置失败项时跳过冻结项（v2 为 B 临时失败可重置，v1 冻结不动）
        n = storage.reset_failed_upload_targets(tid)
        self.assertEqual(n, 1)
        rows = {r["video_id"]: r for r in storage.list_upload_targets(tid)}
        self.assertEqual(rows["v1"]["status"], "failed")
        self.assertGreater(int(rows["v1"]["frozen_at"] or 0), 0)
        self.assertEqual(rows["v2"]["status"], "pending")

        # 冻结项不被领取；未冻结的 pending/failed 可领取
        claimed = storage.claim_upload_targets(tid, limit=100, max_attempts=3)
        claimed_ids = [r["video_id"] for r in claimed]
        self.assertNotIn("v1", claimed_ids)
        self.assertIn("v2", claimed_ids)
        self.assertIn("v3", claimed_ids)

        # upsert 回写 pending 也不能把冻结项解冻
        self._tgt(tid, "v1", v1, "pending", "")
        rows = {r["video_id"]: r for r in storage.list_upload_targets(tid)}
        self.assertEqual(rows["v1"]["status"], "failed")
        self.assertGreater(int(rows["v1"]["frozen_at"] or 0), 0)


class RerunIssuesSelfHealTest(IssueSelfHealTestBase):
    def test_rerun_self_heals_ab_freezes_cd_and_outputs_action_list(self) -> None:
        tid = "t_mix"
        f_corrupt = self._mkv("corrupt.mp4")
        f_pause = self._mkv("pause.mp4")
        f_temp = self._mkv("temp.mp4")
        self._seed(tid, [
            {"product_id": "P1", "video_id": "corrupt", "file": f_corrupt},
            {"product_id": "P1", "video_id": "pause", "file": f_pause},
            {"product_id": "P1", "video_id": "temp", "file": f_temp},
        ])
        corrupt_msg = "本地预处理失败，未上传：源视频文件不完整：标称 74.6s，实际仅能解码 2.5s"
        pause_msg = "计划 AD1 当前为已暂停/已删除，请先启用计划再上传素材"
        temp_msg = "批量上传异常: TimeoutError"
        self._mat(tid, "corrupt", f_corrupt, "rejected_spec", corrupt_msg)
        self._mat(tid, "pause", f_pause, "failed", pause_msg)
        self._mat(tid, "temp", f_temp, "failed", temp_msg)
        self._tgt(tid, "corrupt", f_corrupt, "rejected_spec", corrupt_msg)
        self._tgt(tid, "pause", f_pause, "failed", pause_msg)
        self._tgt(tid, "temp", f_temp, "failed", temp_msg)

        out = self.main.api_rerun_issues(tid)
        self.assertEqual(out["corrupt_videos_removed"], 1)
        self.assertEqual(out["redownload_pids"], ["P1"])
        self.assertTrue(out["redownload_required"])
        self.assertEqual(out["frozen_count"], 1)
        self.assertEqual(out["self_heal_count"], 2)
        self.assertEqual(out["issue_type_counts"].get("A"), 1)
        self.assertEqual(out["issue_type_counts"].get("B"), 1)
        self.assertEqual(out["issue_type_counts"].get("C"), 1)
        # 待人工清单精确到商品/子账号/计划/视频/动作
        self.assertEqual(len(out["frozen_items"]), 1)
        fz = out["frozen_items"][0]
        self.assertEqual(fz["product_id"], "P1")
        self.assertEqual(fz["advertiser_id"], "A1")
        self.assertEqual(fz["ad_id"], "AD1")
        self.assertEqual(fz["ad_name"], "计划一")
        self.assertEqual(fz["video_id"], "pause")
        self.assertEqual(fz["issue_type"], "C")
        self.assertEqual(fz["issue_code"], "C_PLAN_UNAVAILABLE")
        self.assertEqual(fz["action"], issue_rules.ACTION_FIX_PLAN)
        actions = {a["action"]: a for a in out["action_list"]}
        self.assertIn(issue_rules.ACTION_FIX_PLAN, actions)
        self.assertIn(issue_rules.ACTION_REDOWNLOAD, actions)
        self.assertIn(issue_rules.ACTION_RETRY, actions)
        t_fix = actions[issue_rules.ACTION_FIX_PLAN]["targets"][0]
        self.assertEqual(t_fix["product_id"], "P1")
        self.assertEqual(t_fix["advertiser_id"], "A1")
        self.assertEqual(t_fix["ad_id"], "AD1")
        self.assertEqual(t_fix["ad_name"], "计划一")
        self.assertIn("pause", t_fix["video_ids"])
        self.assertIn("已暂停", t_fix["error"])
        self.assertEqual(actions[issue_rules.ACTION_FIX_PLAN]["group"], "manual")

        # 损坏视频已移出并转存备份，目标行删除
        self.assertFalse(os.path.exists(f_corrupt))
        self.assertEqual([str(v["video_id"]) for v in storage.list_videos(tid)],
                         ["pause", "temp"])
        rows = {r["video_id"]: r for r in storage.list_upload_targets(tid)}
        self.assertNotIn("corrupt", rows)
        # C 冻结保留失败状态且未清素材
        self.assertEqual(rows["pause"]["status"], "failed")
        self.assertEqual(rows["pause"]["issue_type"], "C")
        self.assertGreater(int(rows["pause"]["frozen_at"] or 0), 0)
        # B 重置为 pending 且重试次数 +1
        self.assertEqual(rows["temp"]["status"], "pending")
        self.assertEqual(int(rows["temp"]["retry_count"] or 0), 1)
        self.assertEqual(int(rows["temp"]["frozen_at"] or 0), 0)
        # 流程：冻结视频仍显示 failed 且标记冻结；自愈视频回 pending
        flows = self.main._build_product_flows(tid)
        vmap = {v["video_id"]: v for f in flows["products"] for v in f["videos"]}
        self.assertEqual(vmap["pause"]["upload_status"], "failed")
        self.assertTrue(vmap["pause"]["issue_frozen"])
        self.assertEqual(vmap["pause"]["issue_code"], "C_PLAN_UNAVAILABLE")
        self.assertEqual(vmap["temp"]["upload_status"], "pending")
        self.assertNotIn("corrupt", vmap)
        # 待上传视图拆出可自愈/冻结计数
        pu = self.main.api_pending_uploads(tid)
        self.assertEqual(pu.get("frozen_count"), 1)

    def test_corrupt_redownload_only_once_then_frozen(self) -> None:
        tid = "t_rep"
        f_bad = self._mkv("bad.mp4")
        bad_msg = "本地预处理失败，未上传：源视频文件不完整：标称 9s，实际仅能解码 1s"
        self._seed(tid, [{"product_id": "P1", "video_id": "bad", "file": f_bad}])
        self._mat(tid, "bad", f_bad, "rejected_spec", bad_msg)
        self._tgt(tid, "bad", f_bad, "rejected_spec", bad_msg)
        out1 = self.main.api_rerun_issues(tid)
        self.assertEqual(out1["corrupt_videos_removed"], 1)
        self.assertEqual(storage.get_issue_retry_count(tid, "P1", "bad", "redownload"), 1)

        # 模拟重下后同一视频仍然不完整（再次上传失败）
        f_bad2 = self._mkv("bad.mp4", "P1")
        Path(f_bad2).write_bytes(b"\x00" * 2048)
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "bad", "file": f_bad2},
        ])
        self._mat(tid, "bad", f_bad2, "rejected_spec", bad_msg)
        self._tgt(tid, "bad", f_bad2, "rejected_spec", bad_msg)
        rows = {r["video_id"]: r for r in storage.list_upload_targets(tid)}
        self.assertEqual(rows["bad"]["issue_type"], "D")
        self.assertEqual(rows["bad"]["issue_code"], "D_CORRUPT_REPEAT")
        self.assertGreater(int(rows["bad"]["frozen_at"] or 0), 0)

        # 第二次异常自愈重跑：不再自动重下/移动文件，快速返回待人工清单
        out2 = self.main.api_rerun_issues(tid)
        self.assertEqual(out2["corrupt_videos_removed"], 0)
        self.assertFalse(out2["redownload_required"])
        self.assertEqual(out2["reset_uploads"], 0)
        self.assertEqual(out2["frozen_count"], 1)
        self.assertTrue(os.path.exists(f_bad2))
        self.assertEqual(storage.get_issue_retry_count(tid, "P1", "bad", "redownload"), 1)
        self.assertIn("没有可自愈项", out2["summary"])
        row2 = {r["video_id"]: r for r in storage.list_upload_targets(tid)}["bad"]
        self.assertEqual(row2["issue_code"], "D_CORRUPT_REPEAT")
        self.assertGreater(int(row2["frozen_at"] or 0), 0)

    def test_temp_failure_retry_capped_at_three_then_frozen(self) -> None:
        tid = "t_retry"
        f1 = self._mkv("t1.mp4")
        msg = "批量上传异常: TimeoutError"
        self._seed(tid, [{"product_id": "P1", "video_id": "t1", "file": f1}])
        self._tgt(tid, "t1", f1, "failed", msg)
        self._mat(tid, "t1", f1, "failed", msg)
        row = {r["video_id"]: r for r in storage.list_upload_targets(tid)}["t1"]
        rid = int(row["id"])
        for i in (1, 2, 3):
            out = self.main.api_rerun_issues(tid)
            self.assertGreaterEqual(out["reset_uploads"], 1, i)
            row = {r["video_id"]: r for r in storage.list_upload_targets(tid)}["t1"]
            self.assertEqual(row["status"], "pending")
            self.assertEqual(int(row["retry_count"] or 0), i)
            self.assertEqual(int(row["frozen_at"] or 0), 0)
            # 再次失败（保持 materials 与目标一致）
            storage.mark_upload_target(rid, "failed", error=msg)
            storage.record_uploaded_material(
                tid, "P1", f1, name="t1.mp4", video_id="t1", advertiser_id="A1",
                status="failed", message=msg, ad_id="AD1",
            )
        row = {r["video_id"]: r for r in storage.list_upload_targets(tid)}["t1"]
        self.assertEqual(row["issue_type"], "D")
        self.assertEqual(row["issue_code"], "D_RETRY_EXHAUSTED")
        self.assertGreater(int(row["frozen_at"] or 0), 0)
        out = self.main.api_rerun_issues(tid)
        self.assertEqual(out["reset_uploads"], 0)
        self.assertEqual(out["frozen_count"], 1)
        row = {r["video_id"]: r for r in storage.list_upload_targets(tid)}["t1"]
        self.assertEqual(row["status"], "failed")
        flows = self.main._build_product_flows(tid)
        vid = [v for f in flows["products"] for v in f["videos"]][0]
        self.assertTrue(vid["issue_frozen"])
        self.assertEqual(vid["issue_code"], "D_RETRY_EXHAUSTED")


class DiagnosticsAndUnfreezeTest(IssueSelfHealTestBase):
    def test_diagnostics_groups_and_action_list(self) -> None:
        tid = "t_diag2"
        f1 = self._mkv("d1.mp4")
        f2 = self._mkv("d2.mp4")
        self._seed(tid, [
            {"product_id": "P1", "video_id": "d1", "file": f1},
            {"product_id": "P1", "video_id": "d2", "file": f2},
        ])
        self._tgt(tid, "d1", f1, "failed",
                  "计划 AD1 当前为已暂停/已删除，请先启用计划再上传素材")
        self._tgt(tid, "d2", f2, "failed", "批量上传异常: TimeoutError")
        path = self.main.write_upload_diagnostics(tid, "test")
        self.assertTrue(path and os.path.exists(path))
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(payload["issue_type_counts"].get("C"), 1)
        self.assertEqual(payload["issue_type_counts"].get("B"), 1)
        self.assertEqual(payload["frozen_count"], 1)
        self.assertEqual(payload["self_heal_count"], 1)
        actions = {a["action"]: a for a in payload["action_list"]}
        self.assertIn(issue_rules.ACTION_FIX_PLAN, actions)
        tgt = actions[issue_rules.ACTION_FIX_PLAN]["targets"][0]
        self.assertEqual(tgt["product_id"], "P1")
        self.assertEqual(tgt["advertiser_id"], "A1")
        self.assertEqual(tgt["ad_name"], "计划一")
        self.assertEqual(tgt["ad_id"], "AD1")
        self.assertEqual(tgt["video_ids"], ["d1"])
        self.assertIn("已暂停", tgt["error"])

    def test_unfreeze_platform_issue_resets_and_retries(self) -> None:
        tid = "t_unfreeze"
        f1 = self._mkv("u1.mp4")
        msg = "计划 AD1 当前为已暂停/已删除，请先启用计划再上传素材"
        self._seed(tid, [{"product_id": "P1", "video_id": "u1", "file": f1}])
        self._mat(tid, "u1", f1, "failed", msg)
        self._tgt(tid, "u1", f1, "failed", msg)
        out = self.main.api_rerun_issues(tid)
        self.assertEqual(out["frozen_count"], 1)
        res = self.main.api_unfreeze_upload_issues(tid)
        self.assertEqual(res["unfrozen_targets"], 1)
        self.assertFalse(res["redownload_required"])
        rows = {r["video_id"]: r for r in storage.list_upload_targets(tid)}
        self.assertEqual(rows["u1"]["status"], "pending")
        self.assertEqual(int(rows["u1"]["frozen_at"] or 0), 0)
        self.assertEqual(rows["u1"]["issue_type"], "")
        self.assertEqual(rows["u1"]["issue_code"], "")
        self.assertEqual(int(rows["u1"]["retry_count"] or 0), 0)
        flows = self.main._build_product_flows(tid)
        vid = [v for f in flows["products"] for v in f["videos"]][0]
        self.assertEqual(vid["upload_status"], "pending")
        self.assertFalse(vid["issue_frozen"])

    def test_unfreeze_repeat_corrupt_triggers_manual_redownload(self) -> None:
        tid = "t_unfreeze_bad"
        f_bad = self._mkv("ub.mp4")
        bad_msg = "本地预处理失败，未上传：源视频文件不完整：标称 8s，实际仅能解码 1s"
        self._seed(tid, [{"product_id": "P1", "video_id": "ub", "file": f_bad}])
        # 台账已自动重下 1 次：判定 D 冻结
        storage.bump_issue_retry_count(tid, "P1", "ub", "redownload")
        self._mat(tid, "ub", f_bad, "rejected_spec", bad_msg)
        self._tgt(tid, "ub", f_bad, "rejected_spec", bad_msg)
        rows = {r["video_id"]: r for r in storage.list_upload_targets(tid)}
        self.assertEqual(rows["ub"]["issue_code"], "D_CORRUPT_REPEAT")
        self.assertGreater(int(rows["ub"]["frozen_at"] or 0), 0)
        res = self.main.api_unfreeze_upload_issues(tid)
        self.assertEqual(res["unfrozen_targets"], 1)
        self.assertTrue(res["redownload_required"])
        self.assertEqual(res["corrupt_videos_removed"], 1)
        self.assertFalse(os.path.exists(f_bad))
        self.assertEqual(storage.list_videos(tid), [])
        d = storage.get_download(tid, "P1")
        self.assertEqual(str(d.get("status") or ""), "pending")
        self.assertEqual(str(d.get("download_status") or ""), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
