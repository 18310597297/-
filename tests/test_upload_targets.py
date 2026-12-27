"""upload_targets 存储 + UploadQueueService 调度测试（unittest，可直接 python 运行）。

运行：python tests/test_upload_targets.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入 app.config 之前设置，保证 storage 默认指向临时库
_TMP_DIR = tempfile.mkdtemp(prefix="juliang_upload_targets_")
_DB_FILE = os.path.join(_TMP_DIR, "test_juliang.db")
os.environ["JULIANG_DB"] = _DB_FILE

from app import storage  # noqa: E402
from app.upload_queue import UploadQueueService, build_product_upload_targets  # noqa: E402


class UploadTargetsTestBase(unittest.TestCase):
    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = _DB_FILE + suffix
            if os.path.exists(p):
                os.remove(p)
        storage.DB_PATH = _DB_FILE
        storage.init_db()

    # ---- 造数工具 ----
    def seed(self, task_id: str = "t1", products=None, plans=None) -> None:
        storage.create_task(task_id, "2026-12-24")
        if products is not None:
            storage.replace_products(task_id, products)
        if plans is not None:
            storage.replace_plans(task_id, plans)


class BuildTargetsTest(UploadTargetsTestBase):
    def test_multi_advertiser_same_product_only_positive_plans(self) -> None:
        """多子账号同商品：两个有单子账号都生成目标；0 单计划不生成。"""
        self.seed(
            "t1",
            products=[
                {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A1",
                 "advertiser_name": "子账号1", "orders": 5},
                {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A2",
                 "advertiser_name": "子账号2", "orders": 3},
            ],
            plans=[
                {"advertiser_id": "A1", "advertiser_name": "子账号1", "ad_id": "ad1",
                 "product_id": "P1", "orders": 4},
                {"advertiser_id": "A1", "advertiser_name": "子账号1", "ad_id": "ad2",
                 "product_id": "P1", "orders": 0},
                {"advertiser_id": "A2", "advertiser_name": "子账号2", "ad_id": "ad3",
                 "product_id": "P1", "orders": 2},
            ],
        )
        videos = [
            {"video_id": "v1", "file_path": "/tmp/v1.mp4"},
            {"video_id": "v2", "file": "/tmp/v2.mp4"},
        ]
        stats = build_product_upload_targets("t1", "P1", videos)
        self.assertEqual(stats["advertisers"], 2)
        self.assertEqual(stats["plans"], 2)
        self.assertEqual(stats["targets"], 4)
        self.assertEqual(stats["pending"], 4)
        self.assertEqual(stats["skipped"], 0)

        rows = storage.list_upload_targets("t1", "P1")
        self.assertEqual(len(rows), 4)
        self.assertEqual({r["ad_id"] for r in rows}, {"ad1", "ad3"})  # ad2(0单) 被排除
        self.assertEqual({r["advertiser_id"] for r in rows}, {"A1", "A2"})
        self.assertEqual(
            {(r["advertiser_id"], r["advertiser_name"]) for r in rows},
            {("A1", "子账号1"), ("A2", "子账号2")},
        )
        self.assertTrue(all(r["status"] == "pending" for r in rows))
        # file_path 兼容 file / file_path 两种键
        by_pair = {(r["ad_id"], r["video_id"]): r for r in rows}
        self.assertEqual(by_pair[("ad1", "v1")]["file_path"], "/tmp/v1.mp4")
        self.assertEqual(by_pair[("ad1", "v2")]["file_path"], "/tmp/v2.mp4")

        # 幂等：重复生成不产生重复行
        stats2 = build_product_upload_targets("t1", "P1", videos)
        self.assertEqual(stats2["targets"], 4)
        self.assertEqual(len(storage.list_upload_targets("t1", "P1")), 4)

    def test_zero_order_advertiser_and_plan_excluded(self) -> None:
        """include_zero_order_plans=False 时不使用 0 单子账号 / 0 单计划。"""
        self.seed(
            "t1",
            products=[
                {"product_id": "P1", "advertiser_id": "A_zero", "advertiser_name": "0单户",
                 "orders": 0},
                {"product_id": "P1", "advertiser_id": "A2", "advertiser_name": "有单户",
                 "orders": 2},
                {"product_id": "P2", "advertiser_id": "A_zero", "orders": 0},
            ],
            plans=[
                # 0 单子账号下有单计划，但 products 订单为 0 → 整户不参与
                {"advertiser_id": "A_zero", "ad_id": "ad_z_adv", "product_id": "P1", "orders": 5},
                # 有单子账号下：一个有单计划 + 一个 0 单计划
                {"advertiser_id": "A2", "ad_id": "ad_pos", "product_id": "P1", "orders": 3},
                {"advertiser_id": "A2", "ad_id": "ad_zero", "product_id": "P1", "orders": 0},
                # P2 只有 0 单子账号
                {"advertiser_id": "A_zero", "ad_id": "ad_z_plan", "product_id": "P2", "orders": 5},
            ],
        )
        videos = [{"video_id": "v1", "file_path": "/tmp/v1.mp4"}]

        stats = build_product_upload_targets("t1", "P1", videos)
        rows = storage.list_upload_targets("t1", "P1")
        self.assertEqual(stats["plans"], 1)
        self.assertEqual({r["ad_id"] for r in rows}, {"ad_pos"})
        self.assertEqual({r["advertiser_id"] for r in rows}, {"A2"})

        # 商品只有 0 单子账号 → 无目标
        stats_p2 = build_product_upload_targets("t1", "P2", videos)
        self.assertEqual(stats_p2["targets"], 0)
        self.assertEqual(storage.list_upload_targets("t1", "P2"), [])

    def test_include_zero_order_plans_fallback(self) -> None:
        """include_zero_order_plans=True：仅有 0 单计划时才回退全部；有有单计划时仍只用有单计划。"""
        self.seed(
            "t1",
            products=[
                {"product_id": "P1", "advertiser_id": "A1", "orders": 1},
                {"product_id": "P2", "advertiser_id": "A1", "orders": 1},
            ],
            plans=[
                {"advertiser_id": "A1", "ad_id": "ad_z1", "product_id": "P1", "orders": 0},
                {"advertiser_id": "A1", "ad_id": "ad_pos", "product_id": "P2", "orders": 2},
                {"advertiser_id": "A1", "ad_id": "ad_z2", "product_id": "P2", "orders": 0},
            ],
        )
        videos = [{"video_id": "v1", "file_path": "/tmp/v1.mp4"}]

        # P1 只有 0 单计划：默认不回退 → 0 目标
        self.assertEqual(build_product_upload_targets("t1", "P1", videos)["targets"], 0)
        # 显式允许回退 → 使用 0 单计划
        stats = build_product_upload_targets(
            "t1", "P1", videos, include_zero_order_plans=True
        )
        self.assertEqual(stats["targets"], 1)
        self.assertEqual(
            [r["ad_id"] for r in storage.list_upload_targets("t1", "P1")], ["ad_z1"]
        )

        # P2 有有单计划：即使允许回退也只用有单计划
        stats_p2 = build_product_upload_targets(
            "t1", "P2", videos, include_zero_order_plans=True
        )
        self.assertEqual(stats_p2["targets"], 1)
        self.assertEqual(
            [r["ad_id"] for r in storage.list_upload_targets("t1", "P2")], ["ad_pos"]
        )


class UpsertAndStorageTest(UploadTargetsTestBase):
    def test_task_account_and_flow_target_stats(self) -> None:
        """任务记录主账号；商品流程返回主账号 + 各子账号目标级最终状态（已传/跳过/失败/待传）。"""
        tid = "t_flow"
        storage.create_task(tid, "2026-12-24", "mainA")
        self.assertEqual(storage.get_task(tid)["account"], "mainA")
        storage.replace_products(tid, [
            {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A1",
             "advertiser_name": "子账号1", "orders": 5},
            {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A2",
             "advertiser_name": "子账号2", "orders": 3},
        ])
        storage.replace_plans(tid, [
            {"advertiser_id": "A1", "advertiser_name": "子账号1", "ad_id": "ad1",
             "product_id": "P1", "orders": 4},
            {"advertiser_id": "A2", "advertiser_name": "子账号2", "ad_id": "ad3",
             "product_id": "P1", "orders": 2},
        ])
        fp1 = os.path.join(_TMP_DIR, "f_v1.mp4")
        fp2 = os.path.join(_TMP_DIR, "f_v2.mp4")
        Path(fp1).write_bytes(b"\x00" * 128)
        Path(fp2).write_bytes(b"\x00" * 128)
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": fp1},
            {"product_id": "P1", "video_id": "v2", "file": fp2},
        ])
        storage.upsert_download(tid, "P1", status="done", download_status="complete",
                                video_count=2, downloaded_videos=2, target_videos=2)
        build_product_upload_targets(tid, "P1", [
            {"video_id": "v1", "file_path": fp1},
            {"video_id": "v2", "file_path": fp2},
        ])
        changed = []
        for r in storage.list_upload_targets(tid, "P1"):
            rr = dict(r)
            if r["advertiser_id"] == "A1" and r["video_id"] == "v1":
                rr["status"] = "uploaded"
            elif r["advertiser_id"] == "A1" and r["video_id"] == "v2":
                rr["status"] = "skipped_already_present"
            elif r["advertiser_id"] == "A2" and r["video_id"] == "v1":
                rr["status"] = "uploaded"
            # A2/v2 保持 pending
            changed.append(rr)
        storage.upsert_upload_targets(changed)

        from app import main as main_mod
        flows = main_mod._build_product_flows(tid)
        self.assertEqual(flows["main_account"], "mainA")
        prod = flows["products"][0]
        self.assertEqual(prod["main_account"], "mainA")
        accounts = {a["advertiser_id"]: a for a in prod["accounts"]}
        t1 = accounts["A1"]["upload_targets"]
        self.assertEqual((t1["total"], t1["uploaded"], t1["skipped"], t1["failed"], t1["pending"]),
                         (2, 1, 1, 0, 0))
        t2 = accounts["A2"]["upload_targets"]
        self.assertEqual((t2["total"], t2["uploaded"], t2["skipped"], t2["failed"], t2["pending"]),
                         (2, 1, 0, 0, 1))

    def test_duplicate_video_rows_merged_for_consistent_counts(self) -> None:
        """不合并跨账号视频行（不同主子账号数据不丢失）；下载去重计数，回传按账号×计划目标统计。"""
        import json
        from unittest import mock
        from app import main as main_mod

        tid = "t_dup"
        storage.create_task(tid, "2026-12-24", "mainA")
        storage.replace_products(tid, [
            {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A1",
             "advertiser_name": "子账号1", "orders": 5},
            {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A2",
             "advertiser_name": "子账号2", "orders": 3},
        ])
        storage.replace_plans(tid, [
            {"advertiser_id": "A1", "advertiser_name": "子账号1", "ad_id": "ad1",
             "product_id": "P1", "orders": 4},
            {"advertiser_id": "A2", "advertiser_name": "子账号2", "ad_id": "ad2",
             "product_id": "P1", "orders": 2},
        ])
        fp = {}
        for vid in ("v1", "v2", "v3"):
            fp[vid] = os.path.join(_TMP_DIR, f"dup_{vid}.mp4")
            Path(fp[vid]).write_bytes(b"\x00" * 128)
        # 历史重复行：同一视频被多子账号/共享重复入库（5 行仅 3 个不同视频）
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": fp["v1"], "size": 128, "advertiser_id": "A1"},
            {"product_id": "P1", "video_id": "v1", "file": fp["v1"], "size": 128, "advertiser_id": "A2"},
            {"product_id": "P1", "video_id": "v2", "file": fp["v2"], "size": 128, "advertiser_id": "A1"},
            {"product_id": "P1", "video_id": "v2", "file": fp["v2"], "size": 128},
            {"product_id": "P1", "video_id": "v3", "file": fp["v3"], "size": 128, "advertiser_id": "A1"},
        ])
        # downloads 表历史重复累计写大了（5），前台应显示去重后的 3
        storage.upsert_download(tid, "P1", status="done", download_status="complete",
                                video_count=5, downloaded_videos=5, video_bytes=640,
                                target_videos=5)
        build_product_upload_targets(tid, "P1", [
            {"video_id": "v1", "file_path": fp["v1"]},
            {"video_id": "v2", "file_path": fp["v2"]},
            {"video_id": "v3", "file_path": fp["v3"]},
        ])
        changed = []
        for r in storage.list_upload_targets(tid, "P1"):
            rr = dict(r)
            if r["advertiser_id"] == "A1" and r["video_id"] in ("v1", "v3"):
                rr["status"] = "uploaded"
            elif r["advertiser_id"] == "A1" and r["video_id"] == "v2":
                rr["status"] = "skipped_already_present"
            elif r["advertiser_id"] == "A2" and r["video_id"] == "v1":
                rr["status"] = "uploaded"
            elif r["advertiser_id"] == "A2" and r["video_id"] == "v3":
                rr["status"] = "rejected_spec"
            changed.append(rr)
        storage.upsert_upload_targets(changed)

        flows = main_mod._build_product_flows(tid)
        prod = flows["products"][0]
        self.assertEqual(flows["main_account"], "mainA")
        # 不同子账号的视频记录行必须保留，不能因去重被合并丢失
        self.assertEqual(len(prod["videos"]), 5)
        self.assertEqual(len({v["advertiser_id"] for v in prod["videos"]}), 3)
        # 下载视频数/字节按 (商品, 视频) 去重
        self.assertEqual(prod["download"]["video_count"], 3)
        self.assertEqual(prod["download"]["downloaded_videos"], 3)
        self.assertEqual(prod["download"]["video_bytes"], 384)
        accounts = {a["advertiser_id"]: a for a in prod["accounts"]}
        t1 = accounts["A1"]["upload_targets"]
        self.assertEqual((t1["total"], t1["uploaded"], t1["skipped"], t1["failed"],
                          t1["rejected_spec"], t1["pending"], t1["missing_videos"]),
                         (3, 2, 1, 0, 0, 0, 0))
        # 跳过原因按目标条数汇总，合计必须等于 skipped，保证前台「跳过 N」与原因明细一致
        self.assertEqual(sum(t1["skip_reasons"].values()), t1["skipped"])
        t2 = accounts["A2"]["upload_targets"]
        self.assertEqual((t2["total"], t2["uploaded"], t2["pending"], t2["rejected_spec"],
                          t2["failed"], t2["missing_videos"]),
                         (3, 1, 1, 1, 0, 0))
        # 异常目标拆分为可自愈/冻结计数（合计等于异常目标数）
        self.assertEqual((t2["self_heal"] + t2["frozen"]), 1)

    def test_old_task_main_account_falls_back_to_roster_other_date(self) -> None:
        """旧任务无 account 且 roster 日期不同，仍用 roster 主账号回填，避免行首显示为空。"""
        import json
        from unittest import mock
        from app import main as main_mod

        tid = "t_roster"
        storage.create_task(tid, "2026-12-24", "")
        roster_dir = Path(_TMP_DIR) / "roster_fallback"
        roster_dir.mkdir(parents=True, exist_ok=True)
        (roster_dir / "account_roster.json").write_text(
            json.dumps({"date": "2026-12-26", "account": "shopA", "accounts": []}),
            encoding="utf-8",
        )
        with mock.patch.object(main_mod.config, "DATA_DIR", roster_dir):
            flows = main_mod._build_product_flows(tid)
        self.assertEqual(flows["main_account"], "shopA")
        self.assertEqual(storage.get_task(tid)["account"], "shopA")

    def test_old_task_main_account_prefers_task_video_evidence(self) -> None:
        """存在多个巨量账号时，旧任务优先用本任务视频归属中的巨量账号，避免被最新 roster 误导。"""
        import json
        from unittest import mock
        from app import main as main_mod

        tid = "t_multi_qc"
        storage.create_task(tid, "2026-12-24", "")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": "/tmp/v1.mp4", "account": "shopA"},
        ])
        cfg = Path(_TMP_DIR) / "qc_multi"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "account_roster.json").write_text(
            json.dumps({"date": "2026-12-26", "account": "shopB", "accounts": []}),
            encoding="utf-8",
        )
        (cfg / "account_classes.json").write_text(
            json.dumps({"shopA": "qianchuan", "shopB": "qianchuan", "Profile 2": "compass"}),
            encoding="utf-8",
        )
        with mock.patch.object(main_mod.config, "DATA_DIR", cfg):
            flows = main_mod._build_product_flows(tid)
        self.assertEqual(flows["main_account"], "shopA")
        self.assertEqual(storage.get_task(tid)["account"], "shopA")

    def test_rerun_backfills_missing_task_account(self) -> None:
        """补跑旧任务时把当前选中的巨量主账号写入任务，防止主账号继续丢失。"""
        from app import main as main_mod

        tid = "t_rerun_acct"
        storage.create_task(tid, "2026-12-24", "")
        storage.replace_products(tid, [
            {"product_id": "P1", "product_name": "商品1", "advertiser_id": "A1", "orders": 1},
        ])
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": "/tmp/v1.mp4"},
        ])
        res = main_mod.api_create_task(main_mod.CreateTaskBody(
            date="2026-12-24", account="shopA", rerun=True, rerun_mode="upload"))
        self.assertEqual(res["task_id"], tid)
        self.assertEqual(storage.get_task(tid)["account"], "shopA")

    def test_each_subaccount_gets_its_own_parent_org(self) -> None:
        """同一商品下不同子账号应各自带出直接上级组织（不回退成多个组织汇总）。"""
        import json
        from unittest import mock
        from app import main as main_mod

        tid = "t_parent_org"
        storage.create_task(tid, "2026-12-24", "")
        storage.replace_products(tid, [
            {"product_id": "P1", "advertiser_id": "A1", "advertiser_name": "子1", "orders": 2},
            {"product_id": "P1", "advertiser_id": "A2", "advertiser_name": "子2", "orders": 1},
        ])
        storage.replace_plans(tid, [
            {"advertiser_id": "A1", "ad_id": "ad1", "product_id": "P1", "orders": 2, "ebpid": "E1"},
            {"advertiser_id": "A2", "ad_id": "ad2", "product_id": "P1", "orders": 1, "ebpid": "E2"},
        ])
        cfg = Path(_TMP_DIR) / "parent_org"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "org_accounts.json").write_text(
            json.dumps({"A1": {"name": "子1", "ebpid": "E1", "org_name": "上级组织A"}}),
            encoding="utf-8",
        )
        (cfg / "account_roster.json").write_text(
            json.dumps({
                "date": "2026-12-24", "account": "shopA",
                "orgs": [{"ebpid": "E2", "org_name": "上级组织B"}],
                "accounts": [{"advertiser_id": "A2", "ebpid": "E2", "org_name": "上级组织B"}],
            }),
            encoding="utf-8",
        )
        with mock.patch.object(main_mod.config, "DATA_DIR", cfg):
            flows = main_mod._build_product_flows(tid)
        prod = flows["products"][0]
        accs = {a["advertiser_id"]: a for a in prod["accounts"]}
        self.assertEqual((accs["A1"]["org_name"], accs["A1"]["ebpid"]), ("上级组织A", "E1"))
        self.assertEqual((accs["A2"]["org_name"], accs["A2"]["ebpid"]), ("上级组织B", "E2"))

    def _row(self, **kw) -> dict:
        base = {
            "task_id": "t1", "product_id": "P1", "advertiser_id": "A1",
            "advertiser_name": "子账号1", "ad_id": "ad1", "video_id": "v1",
            "file_path": "/tmp/v1.mp4", "status": "pending",
        }
        base.update(kw)
        return base

    def test_upsert_idempotent_and_no_downgrade(self) -> None:
        self.seed("t1")
        self.assertEqual(storage.upsert_upload_targets([self._row()]), 1)
        self.assertEqual(storage.upsert_upload_targets([self._row()]), 1)
        rows = storage.list_upload_targets("t1")
        self.assertEqual(len(rows), 1)
        tid = rows[0]["id"]
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual(rows[0]["attempts"], 0)

        # 上传成功 → 终态
        self.assertTrue(storage.mark_upload_target(tid, "uploaded", material_id="m1"))
        # 再次 upsert pending 不降级、不丢 material_id
        storage.upsert_upload_targets([self._row(status="pending")])
        rows = storage.list_upload_targets("t1")
        self.assertEqual(rows[0]["status"], "uploaded")
        self.assertEqual(rows[0]["material_id"], "m1")
        # 进一步写其它状态也被忽略
        storage.upsert_upload_targets([self._row(status="failed", error="x")])
        self.assertEqual(storage.list_upload_targets("t1")[0]["status"], "uploaded")

        # skipped_already_present / verified 同属成功终态
        for st in ("skipped_already_present", "verified"):
            row = self._row(video_id=f"v-{st}", status=st)
            storage.upsert_upload_targets([row])
            storage.upsert_upload_targets([self._row(video_id=f"v-{st}", status="pending")])
            got = storage.list_upload_targets("t1", statuses=[st])
            self.assertEqual(len(got), 1, st)

        # 非成功态可以正常更新（rejected_spec 也是终态，不被 pending 回写）
        rej = self._row(video_id="v-rej", status="rejected_spec", error="规格不符")
        storage.upsert_upload_targets([rej])
        storage.upsert_upload_targets([self._row(video_id="v-rej", status="pending")])
        got = storage.list_upload_targets("t1", statuses=["rejected_spec"])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["error"], "规格不符")

    def test_material_exists_still_generates_pending(self) -> None:
        self.seed(
            "t1",
            products=[{"product_id": "P1", "advertiser_id": "A1", "orders": 2}],
            plans=[{"advertiser_id": "A1", "ad_id": "ad1", "product_id": "P1", "orders": 2}],
        )
        storage.record_uploaded_material(
            "t1", "P1", "/tmp/v1.mp4", video_id="v1", advertiser_id="A1",
            status="uploaded", ad_id="ad1",
        )
        self.assertTrue(storage.material_exists_for_plan("ad1", "v1"))
        stats = build_product_upload_targets(
            "t1", "P1",
            [{"video_id": "v1", "file_path": "/tmp/v1.mp4"},
             {"video_id": "v2", "file_path": "/tmp/v2.mp4"}],
        )
        # 需求：计划素材里已存在该视频也必须再次真实上传，不能预跳过
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["pending"], 2)
        rows = {r["video_id"]: r for r in storage.list_upload_targets("t1")}
        self.assertEqual(rows["v1"]["status"], "pending")
        self.assertEqual(rows["v2"]["status"], "pending")

        # uploaded 为终态：再次生成 pending 不降级
        rows["v1"]["status"] = "uploaded"
        storage.upsert_upload_targets([rows["v1"]])
        build_product_upload_targets(
            "t1", "P1", [{"video_id": "v1", "file_path": "/tmp/v1.mp4"}]
        )
        rows = {r["video_id"]: r for r in storage.list_upload_targets("t1")}
        self.assertEqual(rows["v1"]["status"], "uploaded")

    def test_summary_buckets(self) -> None:
        self.seed("t1")
        rows = [
            self._row(video_id="v1", status="pending"),
            self._row(video_id="v2", status="running"),
            self._row(video_id="v3", status="uploaded"),
            self._row(video_id="v4", status="verified"),
            self._row(video_id="v5", status="skipped_already_present"),
            self._row(video_id="v6", status="rejected_spec"),
            self._row(video_id="v7", status="failed"),
            self._row(video_id="v8", status="no_plan"),
            self._row(product_id="P2", video_id="v9", status="pending"),
        ]
        storage.upsert_upload_targets(rows)
        s = storage.upload_targets_summary("t1")
        self.assertEqual(s, {
            "pending": 2, "running": 1, "uploaded": 2, "skipped": 1,
            "rejected_spec": 1, "failed": 1, "no_plan": 1, "total": 9,
        })
        s1 = storage.upload_targets_summary("t1", "P1")
        self.assertEqual(s1["total"], 8)
        self.assertEqual(s1["pending"], 1)


class UploadQueueServiceTest(UploadTargetsTestBase):
    def _targets(self, rows: list[tuple]) -> None:
        """rows: [(advertiser_id, ad_id, video_id), ...]（product_id 统一 P1）"""
        self.seed("t1")
        storage.upsert_upload_targets([
            {
                "task_id": "t1", "product_id": "P1", "advertiser_id": adv,
                "advertiser_name": f"户-{adv}", "ad_id": ad, "video_id": vid,
                "file_path": f"/tmp/{vid}.mp4", "status": "pending",
            }
            for adv, ad, vid in rows
        ])

    def test_parallel_advertisers_and_batch_per_plan(self) -> None:
        self._targets([
            ("A1", "ad1", "v1"),
            ("A1", "ad1", "v2"),
            ("A2", "ad2", "v3"),
        ])
        lock = threading.Lock()
        state = {"active": 0, "max_active": 0, "calls": []}

        def fake_batch(advertiser_id, ad_id, items):
            with lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
                state["calls"].append(
                    (advertiser_id, ad_id, [it["video_id"] for it in items],
                     [it["file_path"] for it in items], [it["product_id"] for it in items])
                )
            time.sleep(0.2)
            with lock:
                state["active"] -= 1
            return [
                {"video_id": it["video_id"], "status": "uploaded",
                 "message": "ok", "material_id": f"m-{it['video_id']}"}
                for it in items
            ]

        svc = UploadQueueService("t1", fake_batch, max_workers=2, max_attempts=3)
        stats = svc.run_pending()
        self.assertEqual(stats["claimed"], 3)
        self.assertEqual(stats["uploaded"], 3)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(stats["reset"], 0)

        # 两个子账号并行执行
        self.assertGreaterEqual(state["max_active"], 2)
        # 同一子账号同一计划多视频批量一次调用；共 2 次调用
        self.assertEqual(len(state["calls"]), 2)
        calls = {(adv, ad): (vids, fps, pids) for adv, ad, vids, fps, pids in state["calls"]}
        self.assertEqual(calls[("A1", "ad1")][0], ["v1", "v2"])
        self.assertEqual(calls[("A1", "ad1")][1], ["/tmp/v1.mp4", "/tmp/v2.mp4"])
        self.assertEqual(calls[("A1", "ad1")][2], ["P1", "P1"])
        self.assertEqual(calls[("A2", "ad2")][0], ["v3"])

        rows = {r["video_id"]: r for r in storage.list_upload_targets("t1")}
        for vid in ("v1", "v2", "v3"):
            self.assertEqual(rows[vid]["status"], "uploaded")
            self.assertEqual(rows[vid]["attempts"], 1)
            self.assertEqual(rows[vid]["material_id"], f"m-{vid}")
            self.assertEqual(rows[vid]["error"], "")
        summary = stats["summary"]
        self.assertEqual(summary["uploaded"], 3)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(summary["failed"], 0)

        # 无待处理目标时再跑：不调用上传函数
        stats2 = svc.run_pending()
        self.assertEqual(stats2["claimed"], 0)
        self.assertEqual(len(state["calls"]), 2)

    def test_single_plan_many_videos_split_to_fill_workers(self) -> None:
        """只有 1 个计划 6 个视频、并发 3：拆任务填满 3 槽并发，全部成功。"""
        self._targets([("A1", "ad1", f"v{i}") for i in range(1, 7)])
        lock = threading.Lock()
        state = {"active": 0, "max_active": 0, "calls": 0}
        done = {"n": 0}

        def fake_batch(advertiser_id, ad_id, items):
            with lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
                state["calls"] += 1
            time.sleep(0.25)
            with lock:
                state["active"] -= 1
                done["n"] += len(items)
            return [{"video_id": it["video_id"], "status": "uploaded",
                     "message": "ok"} for it in items]

        svc = UploadQueueService("t1", fake_batch, max_workers=3, max_attempts=3)
        stats = svc.run_pending()
        self.assertEqual(stats["claimed"], 6)
        self.assertEqual(stats["uploaded"], 6)
        self.assertEqual(stats["failed"], 0)
        # 拆成 >=3 个任务，峰值并发应达到 3（不会因为只有 1 个计划退化为单并发）
        self.assertGreaterEqual(state["calls"], 3)
        self.assertEqual(state["max_active"], 3)
        self.assertEqual(done["n"], 6)
        rows = storage.list_upload_targets("t1")
        self.assertTrue(all(r["status"] == "uploaded" for r in rows))

    def test_follow_mode_refills_and_starts_next_immediately(self) -> None:
        """动态持续调度：一个槽完成立即接新产生的目标，不等另一槽/不按批等待。"""
        self._targets([
            ("A1", "ad1", "v1"),
            ("A2", "ad2", "v2"),
        ])
        started = {"v1": threading.Event(), "v2": threading.Event(), "v3": threading.Event()}
        release = {"v1": threading.Event(), "v2": threading.Event()}
        finished = {"v3_before_v2_done": False}

        def fake_batch(advertiser_id, ad_id, items):
            vid = items[0]["video_id"]
            started.setdefault(vid, threading.Event()).set()
            if vid in release:
                release[vid].wait(4)
            return [{"video_id": it["video_id"], "status": "uploaded",
                     "material_id": f"m-{it['video_id']}"} for it in items]

        drain = threading.Event()
        svc = UploadQueueService("t1", fake_batch, max_workers=2, max_attempts=3)
        out = {}

        def run() -> None:
            out.update(svc.run_pending(follow=True, drain_event=drain, idle_poll=0.05))

        th = threading.Thread(target=run, daemon=True)
        th.start()
        self.assertTrue(started["v1"].wait(2), "v1 未被并发槽启动")
        self.assertTrue(started["v2"].wait(2), "v2 未被并发槽启动")
        # 模拟下载过程中新商品目标到达（此时 v1/v2 都还在上传中）
        storage.upsert_upload_targets([{
            "task_id": "t1", "product_id": "P1", "advertiser_id": "A3",
            "advertiser_name": "户-A3", "ad_id": "ad3", "video_id": "v3",
            "file_path": "/tmp/v3.mp4", "status": "pending",
        }])
        release["v1"].set()
        self.assertTrue(started["v3"].wait(2), "v1 完成后空闲槽没有立即领取新目标 v3")
        finished["v3_before_v2_done"] = not release["v2"].is_set()
        release["v2"].set()
        drain.set()
        th.join(timeout=5)
        self.assertFalse(th.is_alive(), "drain 后动态调度未退出")
        self.assertTrue(finished["v3_before_v2_done"],
                        "v3 应与其他在途任务并发启动，而不是等 v2 完成后才按批启动")
        self.assertEqual(out.get("claimed"), 3)
        self.assertEqual(out.get("uploaded"), 3)
        rows = {r["video_id"]: r for r in storage.list_upload_targets("t1")}
        self.assertTrue(all(r["status"] == "uploaded" for r in rows.values()))
        self.assertEqual(set(rows), {"v1", "v2", "v3"})

    def test_failed_retry_and_max_attempts(self) -> None:
        self._targets([("A1", "ad1", "v1")])
        calls = {"n": 0}

        def fake_batch(advertiser_id, ad_id, items):
            calls["n"] += 1
            return [{"video_id": "v1", "status": "failed", "message": "boom"}]

        svc = UploadQueueService("t1", fake_batch, max_workers=1, max_attempts=3)
        for attempt in (1, 2, 3):
            stats = svc.run_pending()
            self.assertEqual(stats["claimed"], 1)
            self.assertEqual(stats["failed"], 1)
            row = storage.list_upload_targets("t1")[0]
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["attempts"], attempt)
            self.assertEqual(row["error"], "boom")

        # 达到 max_attempts 后不再领取/调用
        stats = svc.run_pending()
        self.assertEqual(stats["claimed"], 0)
        self.assertEqual(calls["n"], 3)
        row = storage.list_upload_targets("t1")[0]
        self.assertEqual(row["attempts"], 3)
        self.assertEqual(row["status"], "failed")

    def test_failed_then_success_on_retry(self) -> None:
        self._targets([("A1", "ad1", "v1")])
        seq = {"n": 0}

        def fake_batch(advertiser_id, ad_id, items):
            seq["n"] += 1
            if seq["n"] == 1:
                return [{"video_id": "v1", "status": "failed", "message": "临时失败"}]
            return [{"video_id": "v1", "status": "uploaded", "material_id": "m1"}]

        svc = UploadQueueService("t1", fake_batch, max_workers=1, max_attempts=3)
        first = svc.run_pending()
        self.assertEqual(first["failed"], 1)
        second = svc.run_pending()
        self.assertEqual(second["uploaded"], 1)
        row = storage.list_upload_targets("t1")[0]
        self.assertEqual(row["status"], "uploaded")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["material_id"], "m1")
        self.assertEqual(row["error"], "")

    def test_rejected_spec_not_retried(self) -> None:
        self._targets([("A1", "ad1", "v1")])
        calls = {"n": 0}

        def fake_batch(advertiser_id, ad_id, items):
            calls["n"] += 1
            return [{"video_id": "v1", "status": "rejected_spec", "message": "尺寸不符"}]

        svc = UploadQueueService("t1", fake_batch, max_workers=1, max_attempts=3)
        stats = svc.run_pending()
        self.assertEqual(stats["rejected_spec"], 1)
        row = storage.list_upload_targets("t1")[0]
        self.assertEqual(row["status"], "rejected_spec")
        self.assertEqual(row["error"], "尺寸不符")
        self.assertEqual(row["attempts"], 1)

        stats2 = svc.run_pending()
        self.assertEqual(stats2["claimed"], 0)
        self.assertEqual(calls["n"], 1)

    def test_missing_result_and_exception_become_failed(self) -> None:
        self._targets([
            ("A1", "ad_missing", "v1"),
            ("A1", "ad_boom", "v2"),
            ("A1", "ad_skip", "v3"),
        ])

        def fake_batch(advertiser_id, ad_id, items):
            if ad_id == "ad_missing":
                return []  # 结果缺失
            if ad_id == "ad_boom":
                raise RuntimeError("network down")
            return [{"video_id": "v3", "status": "skipped_already_present",
                     "message": "已存在"}]

        svc = UploadQueueService("t1", fake_batch, max_workers=2, max_attempts=3)
        stats = svc.run_pending()  # 不应抛异常
        self.assertEqual(stats["claimed"], 3)
        self.assertEqual(stats["failed"], 2)
        self.assertEqual(stats["skipped"], 1)

        rows = {r["ad_id"]: r for r in storage.list_upload_targets("t1")}
        self.assertEqual(rows["ad_missing"]["status"], "failed")
        self.assertEqual(rows["ad_missing"]["error"], "上传结果缺失")
        self.assertEqual(rows["ad_missing"]["attempts"], 1)
        self.assertEqual(rows["ad_boom"]["status"], "failed")
        self.assertIn("network down", rows["ad_boom"]["error"])
        self.assertEqual(rows["ad_boom"]["attempts"], 1)
        self.assertEqual(rows["ad_skip"]["status"], "skipped_already_present")

    def test_reset_running_recovers_pending(self) -> None:
        self._targets([("A1", "ad1", "v1"), ("A2", "ad2", "v2")])
        rows = {r["advertiser_id"]: r for r in storage.list_upload_targets("t1")}
        t1_id = rows["A1"]["id"]
        t2_id = rows["A2"]["id"]

        # 模拟进程崩溃：目标停在 running、attempts 已 +1
        storage.mark_upload_target(t1_id, "running", update_attempts=True)
        storage.mark_upload_target(t2_id, "running", update_attempts=True)
        running = storage.list_upload_targets("t1", statuses=["running"])
        self.assertEqual(len(running), 2)

        # 按任务重置：running → pending，attempts 保持不变（重置本身不计数）
        n = storage.reset_running_upload_targets("t1")
        self.assertEqual(n, 2)
        self.assertEqual(storage.reset_running_upload_targets("other-task"), 0)
        rows = {r["advertiser_id"]: r for r in storage.list_upload_targets("t1")}
        self.assertEqual(rows["A1"]["status"], "pending")
        self.assertEqual(rows["A2"]["status"], "pending")
        self.assertEqual(rows["A1"]["attempts"], 1)
        self.assertEqual(rows["A2"]["attempts"], 1)

        # 全表重置（task_id=None）
        storage.mark_upload_target(t1_id, "running", update_attempts=True)
        n_all = storage.reset_running_upload_targets()
        self.assertEqual(n_all, 1)
        self.assertEqual(storage.list_upload_targets("t1", statuses=["running"]), [])
        rows = {r["advertiser_id"]: r for r in storage.list_upload_targets("t1")}
        self.assertEqual(rows["A1"]["status"], "pending")
        self.assertEqual(rows["A1"]["attempts"], 2)

        # 重置后服务继续领取：A1(2→3)、A2(1→2)
        def fake_batch(advertiser_id, ad_id, items):
            return [{"video_id": it["video_id"], "status": "uploaded"}
                    for it in items]

        svc = UploadQueueService("t1", fake_batch, max_workers=2, max_attempts=3)
        stats = svc.run_pending()
        self.assertEqual(stats["claimed"], 2)
        rows = {r["advertiser_id"]: r for r in storage.list_upload_targets("t1")}
        self.assertEqual(rows["A1"]["attempts"], 3)
        self.assertEqual(rows["A2"]["attempts"], 2)
        self.assertEqual(rows["A1"]["status"], "uploaded")
        self.assertEqual(rows["A2"]["status"], "uploaded")

    def test_service_resets_stale_running_before_run(self) -> None:
        """服务启动第一件事：把遗留 running 重置为 pending 再领取。"""
        self._targets([("A1", "ad1", "v1")])
        tid = storage.list_upload_targets("t1")[0]["id"]
        storage.mark_upload_target(tid, "running", update_attempts=True)

        def fake_batch(advertiser_id, ad_id, items):
            return [{"video_id": "v1", "status": "uploaded"}]

        svc = UploadQueueService("t1", fake_batch, max_workers=1, max_attempts=3)
        stats = svc.run_pending()
        self.assertEqual(stats["reset"], 1)
        self.assertEqual(stats["claimed"], 1)
        self.assertEqual(stats["uploaded"], 1)
        row = storage.list_upload_targets("t1")[0]
        self.assertEqual(row["status"], "uploaded")
        self.assertEqual(row["attempts"], 2)


class LegacySkipMigrationTest(UploadTargetsTestBase):
    def test_legacy_existing_material_skip_marked_uploaded_plan_unavailable_kept(self) -> None:
        """旧版“素材已存在预跳过”归为已存在上传（不再增加待回传）；计划不可用/授权失效真跳过保留。"""
        self.seed("t_leg")
        storage.upsert_upload_targets([
            {"task_id": "t_leg", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "AD1", "video_id": "v1", "file_path": "/tmp/v1.mp4",
             "status": "skipped_already_present"},
            {"task_id": "t_leg", "product_id": "P1", "advertiser_id": "A1",
             "ad_id": "AD2", "video_id": "v2", "file_path": "/tmp/v2.mp4",
             "status": "skipped_already_present"},
        ])
        storage.record_uploaded_material(
            "t_leg", "P1", "/tmp/v1.mp4", name="v1.mp4", video_id="v1",
            advertiser_id="A1", status="skipped_already_present",
            message="计划素材列表已存在 v1.mp4，跳过", ad_id="AD1")
        storage.record_uploaded_material(
            "t_leg", "P1", "/tmp/v2.mp4", name="v2.mp4", video_id="v2",
            advertiser_id="A1", status="skipped_already_present",
            message="全域投放授权已失效，跳过", ad_id="AD2")

        storage.init_db()  # 启动迁移

        rows = {r["video_id"]: r for r in storage.list_upload_targets("t_leg")}
        self.assertEqual(rows["v1"]["status"], "uploaded")
        self.assertEqual(rows["v2"]["status"], "skipped_already_present")
        with storage.conn() as c:
            mats = {r["video_id"]: dict(r) for r in c.execute(
                "SELECT video_id, status, message FROM materials WHERE task_id='t_leg'"
            ).fetchall()}
        self.assertEqual(set(mats.keys()), {"v1", "v2"})
        self.assertEqual(mats["v1"]["status"], "uploaded")
        self.assertIn("视为已存在上传", mats["v1"]["message"])
        self.assertEqual(mats["v2"]["status"], "skipped_already_present")

    def test_reconcile_pending_target_with_success_material(self) -> None:
        """历史 pending 目标若已有成功素材记录，应自动校准为已上传，不再显示待传。"""
        self.seed("t_rec")
        storage.upsert_upload_targets([{
            "task_id": "t_rec", "product_id": "P1", "advertiser_id": "A1",
            "ad_id": "AD1", "video_id": "v1", "file_path": "/tmp/v1.mp4",
            "status": "pending",
        }])
        storage.record_uploaded_material(
            "t_rec", "P1", "/tmp/v1.mp4", name="v1.mp4", video_id="v1",
            advertiser_id="A1", status="uploaded", message="ok", ad_id="AD1")
        n = storage.reconcile_upload_targets_from_materials("t_rec")
        self.assertEqual(n, 1)
        row = storage.list_upload_targets("t_rec")[0]
        self.assertEqual(row["status"], "uploaded")

    def test_repair_previous_migration_pending_targets(self) -> None:
        """上一版迁移误重置为 pending 的历史目标修复为 uploaded，不增加待回传。"""
        self.seed("t_fix")
        storage.update_task("t_fix", status="done", stage="download_done")
        with storage.conn() as c:
            c.execute("UPDATE tasks SET updated_at=1000 WHERE id='t_fix'")
        storage.upsert_upload_targets([{
            "task_id": "t_fix", "product_id": "P1", "advertiser_id": "A1",
            "ad_id": "AD1", "video_id": "v1", "file_path": "/tmp/v1.mp4",
            "status": "pending",
        }])
        with storage.conn() as c:
            c.execute(
                "UPDATE upload_targets SET attempts=0, material_id='', error='', updated_at=2000 "
                "WHERE task_id='t_fix'")
        storage.init_db()
        row = storage.list_upload_targets("t_fix")[0]
        self.assertEqual(row["status"], "uploaded")
        with storage.conn() as c:
            mats = [dict(r) for r in c.execute(
                "SELECT video_id, status, message FROM materials WHERE task_id='t_fix'"
            ).fetchall()]
        self.assertEqual(len(mats), 1)
        self.assertEqual(mats[0]["status"], "uploaded")
        self.assertIn("视为已存在上传", mats[0]["message"])


def tearDownModule() -> None:
    """全部测试类跑完后清理临时库目录。"""
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
