"""并行分片下载：商品中途额度不足（已下几个）剩余目标必须进入 pending 继续换用户补下。"""
from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace

from app.workers_py.download_shards import run_shop_shards


class ShardPartialPendingTest(unittest.TestCase):
    def test_partial_product_is_carried_to_next_round(self) -> None:
        ch = SimpleNamespace(
            usable=True, profile="Profile 1", shop_id="409413730", shop_name="店铺",
            key="profile:Profile 1", tab_id="t1", remaining=5, tab=None,
        )
        targets = [
            {"advertiser_id": "adv1", "product_id": "p1"},
            {"advertiser_id": "adv1", "product_id": "p2"},
        ]

        def fake_run(session, shard, bd, ed, out_dir, out_json, **kw):
            # p1 只下了 2 个（目标 5）中途额度耗尽 → partial；p2 已达成 → done 不进入 pending
            return {
                "results": [
                    {"advertiser_id": "adv1", "product_id": "p1",
                     "status": "done", "partial": True,
                     "download_status": "quota_limited", "videos": [{"video_id": "v1"}]},
                    {"advertiser_id": "adv1", "product_id": "p2",
                     "status": "done", "partial": False,
                     "download_status": "complete", "videos": [{"video_id": "v2"}]},
                ],
                "done": 2, "no_data": 0, "failed": 0, "skipped": 0,
                "videos_downloaded": 2, "skipped_existing": 0, "bytes": 0, "ok": True,
                "quota": {"last_remaining": 0, "exhausted": True},
                "partial_products": [{"product_id": "p1", "advertiser_id": "adv1"}],
            }

        with tempfile.TemporaryDirectory() as td:
            summary = run_shop_shards(
                None, [ch], targets, "2026-12-26", "2026-12-26",
                td, os.path.join(td, "out.json"),
                per_product=5, runner=fake_run,
            )
        pending = [t["product_id"] for t in summary.get("pending_targets") or []]
        self.assertEqual(pending, ["p1"])
        # 已达成目标的不会误带入下一轮
        self.assertNotIn("p2", pending)


class ShardRoundTargetsTest(unittest.TestCase):
    def test_cumulative_below_target_stays_pending_even_if_done_without_partial_flag(self) -> None:
        """真实场景：商品目标3条，已下2条（其中一条候选损坏失败），累计不足仍要继续换用户补。"""
        from app import main as main_mod

        round_targets = [
            {"advertiser_id": "adv1", "product_id": "p1"},
            {"advertiser_id": "adv1", "product_id": "p2"},
            {"advertiser_id": "adv1", "product_id": "p3"},
        ]
        detail = {
            "results": [
                {"advertiser_id": "adv1", "product_id": "p1", "status": "done"},
                {"advertiser_id": "adv1", "product_id": "p2", "status": "done"},
                {"advertiser_id": "adv1", "product_id": "p3", "status": "no_data"},
            ],
            "pending_targets": [],
        }
        out = main_mod._pending_targets_after_shards_round(
            round_targets, detail, {("adv1", "p1"): 2, ("adv1", "p2"): 3}, {},
            per_product=3, no_data_ids={"p3"},
        )
        self.assertEqual([t["product_id"] for t in out], ["p1"])


if __name__ == "__main__":
    unittest.main()
