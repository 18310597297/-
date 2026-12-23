"""业务归属批量回归：集中取数（账号+商品ID）→ 下载继承 → 分批回传匹配。

运行：python -I scripts/test_business_mapping.py

覆盖：
  1. 同一商品在多个千川子账号下：products 保留 (advertiser_id, product_id) 全部映射，
     下载目标按 (子账号×商品) 拆成多条，不做商品级去重；
  2. 同一商品多子账号并行分片下载同一视频：落盘文件名必须唯一（不互相覆盖），
     每条视频保留各自的 advertiser_id 归属；
  3. 下载结果合并入库后按 (advertiser_id, product_id) 统计、回传 dry-run 只匹配同账号同商品计划；
  4. 罗盘只作为下载工具：下载目标/回传归属不依赖罗盘店铺，仅取数映射决定。

不联网、不启动浏览器，数据库使用临时目录。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="bizmap_")
os.environ["JULIANG_DB"] = os.path.join(TMP, "bizmap.db")
os.environ["JULIANG_CHROME_UD"] = os.path.join(TMP, "chrome")
os.environ["JULIANG_AUTO_LOGIN_DETECT"] = "0"

from app import storage  # noqa: E402
from app import main as M  # noqa: E402
from app.workers_py import download_videos as dv  # noqa: E402

PASSED = []


def check(cond, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    PASSED.append(msg)


def _seed_task(tid: str) -> None:
    storage.create_task(tid, "2026-12-21")
    storage.replace_products(tid, [
        {"product_id": "P1", "product_name": "商品1", "account": "accA",
         "advertiser_id": "A", "advertiser_name": "户A", "orders": 3, "cost": 10, "gmv": 20},
        {"product_id": "P1", "product_name": "商品1", "account": "accB",
         "advertiser_id": "B", "advertiser_name": "户B", "orders": 1, "cost": 5, "gmv": 10},
        {"product_id": "P2", "product_name": "商品2", "account": "accA",
         "advertiser_id": "A", "advertiser_name": "户A", "orders": 2, "cost": 6, "gmv": 12},
    ])
    storage.replace_plans(tid, [
        {"advertiser_id": "A", "advertiser_name": "户A", "ad_id": "adA",
         "ad_name": "A计划", "product_id": "P1", "orders": 3},
        {"advertiser_id": "B", "advertiser_name": "户B", "ad_id": "adB",
         "ad_name": "B计划", "product_id": "P1", "orders": 1},
        {"advertiser_id": "A", "advertiser_name": "户A", "ad_id": "adA2",
         "ad_name": "A计划2", "product_id": "P2", "orders": 2},
    ])


def test_fetch_account_product_mapping() -> None:
    """集中取数结果同时保留账号 + 商品ID 映射，下载目标按（子账号×商品）展开。"""
    tid = "biz_map_fetch"
    _seed_task(tid)
    try:
        rows = storage.list_product_advertisers(tid)
        pairs = {(r["advertiser_id"], r["product_id"]) for r in rows}
        check(pairs == {("A", "P1"), ("B", "P1"), ("A", "P2")},
              f"products 必须保留全部账号+商品映射，实际 {pairs}")
        targets = M._dedup_targets(tid)
        tset = {(t["advertiser_id"], t["product_id"]) for t in targets}
        check(tset == pairs, f"下载目标应与取数映射一致，实际 {tset}")
        check(len(targets) == 3, "同商品多子账号各自成目标，不做商品级去重")
        check(M._dedup_pids(tid) == ["P1", "P2"], "商品级阶段应只取商品ID并集去重")
        check(storage.list_products(tid)[0]["product_id"] == "P1",
              "结果表按商品ID聚合展示，不丢失产品行")
    finally:
        storage.delete_task(tid)


def test_parallel_same_product_unique_files() -> None:
    """同商品多子账号并行下载：文件必须唯一落盘，视频归属各自 advertiser_id。"""
    from app.browser import compass_rank as cr

    tid = "biz_map_parallel"
    _seed_task(tid)
    orig = (cr.select_category, cr.search_product_videos,
            cr.collect_product_videos, dv.fetch_bytes)
    barrier = threading.Barrier(2, timeout=10)

    def _videos():
        return {"total": 1, "rows": 1,
                "videos": [{"video_ref": "r1", "video_id": "v1",
                            "video_play_url": "https://x/v1.mp4", "author": "a"}],
                "expected_videos": 1, "truncated": False, "st": 0, "msg": ""}

    def fake_fetch(session, url, headers=None, path=None, tab=None, **kw):
        # 两线程都先选好目标路径再汇合写文件，放大并发撞名场景
        barrier.wait()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42")
        return b"\x00\x00\x00\x18ftypmp42"

    class _Session:
        pass

    out_dir = os.path.join(TMP, "parallel_out")
    results = {}

    def run_target(tag, adv):
        res = dv.download_videos(
            _Session(), [{"product_id": "P1", "advertiser_id": adv,
                          "advertiser_name": "户" + adv}],
            "2026-12-21", "2026-12-21", out_dir,
            os.path.join(TMP, f"parallel_{adv}.json"), per_product=0)
        results[adv] = res

    try:
        cr.select_category = lambda session, **kw: {"query": {"industry_id": "4"}}
        cr.search_product_videos = lambda *a, **kw: _videos()
        cr.collect_product_videos = lambda *a, **kw: _videos()
        dv.fetch_bytes = fake_fetch
        t1 = threading.Thread(target=run_target, args=("A", "A"))
        t2 = threading.Thread(target=run_target, args=("B", "B"))
        t1.start(); t2.start(); t1.join(10); t2.join(10)
        check(not t1.is_alive() and not t2.is_alive(), "并行下载线程应正常结束")

        vA = (results["A"]["results"][0].get("videos") or [])[0]
        vB = (results["B"]["results"][0].get("videos") or [])[0]
        check(results["A"]["results"][0]["advertiser_id"] == "A"
              and results["B"]["results"][0]["advertiser_id"] == "B",
              "并行结果应分别保留子账号归属")
        check(vA["file"] != vB["file"],
              f"同商品多子账号同名视频必须使用不同文件：{vA['file']} vs {vB['file']}")
        check(os.path.exists(vA["file"]) and os.path.exists(vB["file"]),
              "两个唯一文件都应真实落盘")
        check(sorted(os.path.basename(x) for x in (vA["file"], vB["file"]))
              == ["v1.mp4", "v1__2.mp4"],
              "同商品重复视频文件名应按 __2 序号区分")
    finally:
        (cr.select_category, cr.search_product_videos,
         cr.collect_product_videos, dv.fetch_bytes) = orig
        storage.delete_task(tid)


def test_persist_and_upload_mapping() -> None:
    """下载入库保留账号映射，回传 dry-run 按 (账号, 商品) 匹配对应计划。"""
    tid = "biz_map_upload"
    _seed_task(tid)
    try:
        fA = os.path.join(TMP, "vA.mp4")
        fB = os.path.join(TMP, "vB.mp4")
        for f in (fA, fB):
            with open(f, "wb") as fp:
                fp.write(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
        detail = {
            "results": [
                {"product_id": "P1", "advertiser_id": "A", "advertiser_name": "户A",
                 "status": "done", "expected_videos": 1,
                 "videos": [{"video_id": "vA", "file": fA, "size": 80,
                             "author": "a"}]},
                {"product_id": "P1", "advertiser_id": "B", "advertiser_name": "户B",
                 "status": "done", "expected_videos": 1,
                 "videos": [{"video_id": "vB", "file": fB, "size": 80,
                             "author": "b"}]},
            ],
            "quota": {"exhausted": False},
        }
        M._persist_download_detail(tid, detail, M._dedup_targets(tid), "Default",
                                   per_product=1, source="rank",
                                   date_from="2026-12-21", date_to="2026-12-21")
        counts = storage.count_videos_by_product_adv(tid)
        check(counts.get(("A", "P1")) == 1 and counts.get(("B", "P1")) == 1,
              f"入库后应按 (子账号,商品) 各自计数，实际 {counts}")
        vids = [v for v in storage.list_videos(tid) if v["product_id"] == "P1"]
        check({(v["advertiser_id"], v["video_id"]) for v in vids}
              == {("A", "vA"), ("B", "vB")}, "视频记录应保留各自 advertiser_id")

        res = M._upload_plan_material(
            tid, M.UploadBody(dry_run=True, confirmed=False, limit=20, account="default"),
            "Default", TMP)
        got = {(x["advertiser_id"], x["ad_id"], x["video_id"]) for x in res["planned"]}
        check(got == {("A", "adA", "vA"), ("B", "adB", "vB")},
              f"回传必须按账号+商品匹配计划，实际 {got}")
        check(res["would_upload_videos"] == 2, "同商品两个账号的两条视频都应进入回传计划")
    finally:
        storage.delete_task(tid)


def run() -> None:
    storage.init_db()
    test_fetch_account_product_mapping()
    test_parallel_same_product_unique_files()
    test_persist_and_upload_mapping()
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"BUSINESS MAPPING TESTS OK ({len(PASSED)} assertions)")


if __name__ == "__main__":
    run()
