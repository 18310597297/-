"""下载闭环纯逻辑测试（**不启动浏览器、不联网、不消耗罗盘额度**）。

用法（项目根目录）：
  python -I scripts/test_download_closure.py

覆盖：
  - 日期默认（未传 → 昨单单日）与 date_type（单日=1 / 区间=21）
  - remaining_targets（目标 5 / 已下载 2 → 剩余 3）
  - map_download_status（complete / partial / quota_limited / no_data / failed）
  - should_fallback_detail（回退条件 + 详情额度限制）
  - 商品过滤（product_ids）
  - storage 新列与按商品统计（临时 DB）
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

# 1) 隔离模式（python -I）下把项目根加入 sys.path；DB/profile 指向临时目录。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
_TMP = tempfile.mkdtemp(prefix="juliang_closure_")
os.environ["JULIANG_DB"] = os.path.join(_TMP, "closure.db")
os.environ["JULIANG_CHROME_UD"] = os.path.join(_TMP, "chrome")

from app.workers_py.download_videos import (  # noqa: E402
    date_type_for,
    map_download_status,
    remaining_targets,
)


_PASSED = []


def check(cond, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    _PASSED.append(msg)


# ---------------- T005 日期 type ----------------
def test_date_type() -> None:
    check(date_type_for("2026-12-14", "2026-12-14") == 1, "单日 date_type=1")
    check(date_type_for("2026-12-01", "2026-12-14") == 21, "区间 date_type=21")
    check(date_type_for("", "") == 21, "空日期 date_type=21（不误判单日）")
    check(date_type_for("2026-12-14", "") == 21, "缺结束日 date_type=21")


# ---------------- T006 剩余目标 / 状态映射 ----------------
def test_remaining_targets() -> None:
    check(remaining_targets(5, {"A": 2}) == {"A": 3}, "target=5 existing=2 → remaining=3")
    check(remaining_targets(5, {"A": 5}) == {"A": 0}, "target 达成 → remaining=0")
    check(remaining_targets(5, {"A": 7}) == {"A": 0}, "已超出目标 → remaining=0（不为负）")
    check(remaining_targets(5, {}) == {}, "无已下载记录 → 空映射")
    check(remaining_targets(0, {"A": 2}) == {}, "per_product=0（不限）→ 空映射")
    check(remaining_targets(5, {"A": None}) == {"A": 5}, "已下载为空 → 按 0 计")
    check(remaining_targets(5, {"A": 2, "B": 6}) == {"A": 3, "B": 0}, "多商品各自计算剩余")
    check(remaining_targets(-3, {"A": 1}) == {}, "负数 per_product 视为不限")


def test_map_download_status() -> None:
    check(map_download_status(5, target=5) == "complete", "目标 5/下载 5 = complete")
    check(map_download_status(6, target=5) == "complete", "超过目标 = complete")
    check(map_download_status(3, target=5) == "partial", "目标 5/下载 3 = partial")
    check(map_download_status(3, target=5, quota_limited=True) == "quota_limited",
          "额度耗尽未达标 = quota_limited")
    check(map_download_status(0, target=5, no_data=True) == "no_data", "无数据 = no_data")
    check(map_download_status(0, target=5, failed=True) == "failed", "异常 = failed")
    check(map_download_status(5, target=5, failed=True) == "complete",
          "目标已达成优先于 failed")
    check(map_download_status(2, expected=5) == "partial", "per_product=0 按 expected 判定")
    check(map_download_status(5, expected=5) == "complete", "per_product=0 下满 expected = complete")
    check(map_download_status(0, expected=0) == "no_data", "无目标无数据 = no_data")
    check(map_download_status(2, expected=0) == "complete",
          "per_product=0 不限且无 expected：有下载即 complete")
    check(map_download_status(0, target=0, quota_limited=True) == "no_data",
          "0 目标 0 下载额度耗尽不虚构 quota_limited")


# ---------------- T016 默认日期 / 商品过滤 ----------------
def test_default_date_and_filter() -> None:
    from app.main import filter_download_pids, resolve_download_range

    today = date(2026, 12, 15)
    check(resolve_download_range(None, None, today=today) == ("2026-12-14", "2026-12-14"),
          "未传日期 → 默认昨天单日")
    check(resolve_download_range("", "", today=today) == ("2026-12-14", "2026-12-14"),
          "空字符串日期 → 默认昨天单日")
    check(resolve_download_range("2026-12-01", "2026-12-05", today=today)
          == ("2026-12-01", "2026-12-05"), "显式区间保留")
    check(resolve_download_range(None, "2026-12-10", today=today) == ("2026-12-10", "2026-12-10"),
          "仅传结束日 → 单日窗口")
    check(resolve_download_range("2026-12-01", None, today=today) == ("2026-12-01", "2026-12-14"),
          "仅传起始日 → 结束日=昨天")
    try:
        resolve_download_range("2026-12-01", "2026-12-05", today=today)
        _ = date_type_for("2026-12-01", "2026-12-05")
    except Exception as exc:  # pragma: no cover
        raise AssertionError(f"合法日期不应抛异常：{exc}")
    for bad in (("2026/12/01", None), (None, "bad")):
        try:
            resolve_download_range(bad[0], bad[1], today=today)
            raise AssertionError(f"非法日期应抛 ValueError：{bad}")
        except ValueError:
            pass
    try:
        resolve_download_range("2026-12-10", "2026-12-01", today=today)
        raise AssertionError("date_from > date_to 应抛 ValueError")
    except ValueError:
        pass

    all_pids = ["A", "B", "C"]
    check(filter_download_pids(all_pids, None) == (all_pids, []), "未传 product_ids → 全部商品")
    check(filter_download_pids(all_pids, []) == (all_pids, []), "空 product_ids → 全部商品")
    sel, unk = filter_download_pids(all_pids, ["C", "A"])
    check(sel == ["A", "C"] and unk == [], "选中商品按任务顺序过滤")
    sel2, unk2 = filter_download_pids(all_pids, ["A", "X"])
    check(sel2 == ["A"] and unk2 == ["X"], "不在任务中的商品进入 unknown")
    check(filter_download_pids([], ["A"]) == ([], ["A"]), "任务无商品时 unknown 保留")


# ---------------- T021 跨账号累计（目标 5 / 已下载 2 → 剩余 3） ----------------
def test_cross_account_accumulation() -> None:
    from app import storage
    from app.main import _finalize_download_statuses, _pending_pids

    storage.init_db()
    tid = "closure_accum_1"
    try:
        storage.create_task(tid, "2026-12-14")
        storage.replace_videos(tid, [
            {"product_id": "A", "video_id": "a1", "file": "x/a1.mp4", "size": 10},
            {"product_id": "A", "video_id": "a2", "file": "x/a2.mp4", "size": 10},
            {"product_id": "B", "video_id": "b1", "file": "x/b1.mp4", "size": 10},
            {"product_id": "B", "video_id": "b2", "file": "x/b2.mp4", "size": 10},
            {"product_id": "B", "video_id": "b3", "file": "x/b3.mp4", "size": 10},
            {"product_id": "B", "video_id": "b4", "file": "x/b4.mp4", "size": 10},
            {"product_id": "B", "video_id": "b5", "file": "x/b5.mp4", "size": 10},
        ])
        counts = storage.count_videos_by_product(tid)
        check(counts.get("A") == 2, "count_videos_by_product A=2")
        check(counts.get("B") == 5, "count_videos_by_product B=5")
        check(remaining_targets(5, {"A": counts["A"], "B": counts["B"]}) == {"A": 3, "B": 0},
              "目标 5：A 剩 3、B 已达成")
        # 目标已达成（B=5/5）→ 不再处理；A 仍缺 3 → 保留
        check(_pending_pids(tid, ["A", "B"], 5, counts) == ["A"],
              "目标达成后不再下载（pending 仅剩 A）")
        # per_product=0（不限）时没有 done 记录 → 全部保留
        check(_pending_pids(tid, ["A", "B"], 0, counts) == ["A", "B"],
              "per_product=0 且未标记完成 → 全部可继续")

        # 额度中断：A 已有 2 个、目标 5 → quota_limited，记录 downloaded/target/missing
        storage.upsert_download(tid, "A", status="skipped", mode="video")
        states = _finalize_download_statuses(
            tid, ["A"], 5, "rank", "2026-12-14", "2026-12-14", quota_limited=True)
        check(states.get("A") == "quota_limited", "额度耗尽未达标 → quota_limited")
        row = storage.get_download(tid, "A") or {}
        check(row.get("downloaded_videos") == 2, "quota_limited 记录 downloaded=2")
        check(row.get("target_videos") == 5, "quota_limited 记录 target=5")
        check(row.get("missing_videos") == 3, "quota_limited 记录 missing=3")
        check(row.get("download_status") == "quota_limited", "download_status 已落库")
        check(row.get("status") == "skipped", "兼容旧 status=skipped")

        # 目标已达成 → complete
        storage.upsert_download(tid, "B", status="done", mode="video")
        states2 = _finalize_download_statuses(
            tid, ["B"], 5, "rank", "2026-12-14", "2026-12-14", quota_limited=True)
        check(states2.get("B") == "complete", "已下载 5/目标 5 → complete")
        rowb = storage.get_download(tid, "B") or {}
        check(rowb.get("missing_videos") == 0, "complete missing=0")
    finally:
        storage.delete_task(tid)


# ---------------- T026 榜单 URL / 类目参数（页面捕获后复用） ----------------
def test_rank_url_params() -> None:
    from app.browser.compass_rank import _page_url

    q = {"industry_id": "4", "category_id": "1000003282,0",
         "brand_type": "-1", "price_bin": "不限"}
    u_single = _page_url("P1", 1, 10, "2026-12-14", "2026-12-14", q)
    check("date_type=1" in u_single, "单日榜单 URL date_type=1")
    check("industry_id=4" in u_single, "榜单 URL 复用了页面类目 industry_id")
    check("search_info=P1" in u_single, "榜单 URL 带商品搜索词")
    u_range = _page_url("P2", 2, 10, "2026-12-01", "2026-12-14", q)
    check("date_type=21" in u_range, "区间榜单 URL date_type=21")
    check("page_no=2" in u_range, "翻页参数 page_no 生效")


# ---------------- T032 状态映射 / 闭环字段持久化 ----------------
def test_persist_closure_fields() -> None:
    from app import storage
    from app.main import _persist_download_detail

    storage.init_db()
    tid = "closure_persist_1"
    try:
        storage.create_task(tid, "2026-12-14")
        # 第一轮：P1 已有 1 个视频，本轮再下 1 个（目标 5）→ partial 2/5
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v1", "file": "x/v1.mp4", "size": 10},
        ])
        detail = {
            "results": [{
                "product_id": "P1", "status": "done", "message": "",
                "expected_videos": 5, "target_videos": 5,
                "videos": [{"video_id": "v2", "file": "x/v2.mp4", "size": 10,
                            "author": "a", "duration": 1}],
            }],
            "quota": {"exhausted": False},
        }
        _persist_download_detail(tid, detail, ["P1"], "accA", per_product=5, source="rank",
                                 date_from="2026-12-14", date_to="2026-12-14")
        row = storage.get_download(tid, "P1") or {}
        check(row.get("downloaded_videos") == 2, "跨账号累计 downloaded=prior1+new1=2")
        check(row.get("target_videos") == 5, "target_videos=5")
        check(row.get("expected_videos") == 5, "expected_videos=5")
        check(row.get("missing_videos") == 3, "missing=3")
        check(row.get("download_status") == "partial", "2/5 → partial")
        check(row.get("source") == "rank", "source=rank 已落库")
        check(row.get("date_from") == "2026-12-14" and row.get("date_to") == "2026-12-14",
              "date_from/date_to 已落库")

        # 第二轮：同商品再下 3 个 → 累计 5/5 → complete
        detail2 = {
            "results": [{
                "product_id": "P1", "status": "done", "message": "",
                "expected_videos": 5, "videos": [
                    {"video_id": "v3", "file": "x/v3.mp4", "size": 10},
                    {"video_id": "v4", "file": "x/v4.mp4", "size": 10},
                    {"video_id": "v5", "file": "x/v5.mp4", "size": 10},
                ],
            }],
            "quota": {"exhausted": False},
        }
        _persist_download_detail(tid, detail2, ["P1"], "accB", per_product=5,
                                 source="detail", date_from="2026-12-14", date_to="2026-12-14")
        row2 = storage.get_download(tid, "P1") or {}
        check(row2.get("downloaded_videos") == 5, "跨账号累计 downloaded=5")
        check(row2.get("missing_videos") == 0, "达标 missing=0")
        check(row2.get("download_status") == "complete", "5/5 → complete")
        check(row2.get("source") == "detail", "第二轮 source=detail 覆盖")
        vids = [v for v in storage.list_videos(tid) if v.get("product_id") == "P1"]
        check(len(vids) == 5, "videos 表保留历史并追加（1+1+3=5）")

        # 额度耗尽：P2 目标 3、无视频 → quota_limited（不重复下载）
        detail3 = {
            "results": [{"product_id": "P2", "status": "skipped",
                         "message": "额度用尽", "videos": []}],
            "quota": {"exhausted": True},
        }
        _persist_download_detail(tid, detail3, ["P2"], "accB", per_product=3,
                                 source="rank", date_from="2026-12-14",
                                 date_to="2026-12-14", quota_limited=True)
        row3 = storage.get_download(tid, "P2") or {}
        check(row3.get("download_status") == "quota_limited", "额度耗尽未达标 → quota_limited")
        check(row3.get("target_videos") == 3 and row3.get("downloaded_videos") == 0,
              "quota_limited 记录 target/downloaded")

        # 无数据：P3 → no_data
        detail4 = {
            "results": [{"product_id": "P3", "status": "no_data", "message": "", "videos": []}],
            "quota": {"exhausted": False},
        }
        _persist_download_detail(tid, detail4, ["P3"], "accB", per_product=5,
                                 source="rank", date_from="2026-12-14", date_to="2026-12-14")
        row4 = storage.get_download(tid, "P3") or {}
        check(row4.get("download_status") == "no_data", "无视频+no_data → no_data")
    finally:
        storage.delete_task(tid)


def test_select_category_capture() -> None:
    import types
    from urllib.parse import urlparse, parse_qs
    from app.browser.compass_rank import select_category

    api = ("https://compass.jinritemai.com/compass_api/shop/product/"
           "product_rank/video_bring_good?industry_id=4&category_id=1000003282%2C0"
           "&brand_type=-1&price_bin=%E4%B8%8D%E9%99%90&date_type=21")

    class _Listen:
        def __init__(self):
            self.sent = 0

        def start(self, targets):
            self.targets = targets

        def wait(self, count=1, timeout=1, raise_err=False):
            if self.sent >= 1:
                return None
            self.sent += 1
            return types.SimpleNamespace(
                request=types.SimpleNamespace(url=api))

        def stop(self):
            pass

    class _Rect:
        size = (100, 20)

    class _Tab:
        url = ""

        def __init__(self):
            self.listen = _Listen()

        @property
        def rect(self):
            return _Rect()

        def get(self, *a, **k):
            pass

        def run_js(self, *a, **k):
            return True

        def ele(self, *a, **k):
            return self

        def eles(self, *a, **k):
            return [self]

        def click(self):
            pass

    class _Session:
        def __init__(self):
            self.tab = _Tab()

        def text(self):
            return "商品榜单"

    got = select_category(_Session(), path=["服饰内衣"], settle=0, timeout=0)
    q = parse_qs(urlparse(got["url"]).query)
    check(q.get("industry_id") == ["4"], "类目捕获 industry_id 失败")
    check(got["query"].get("category_id") == "1000003282,0", "类目捕获 category_id 失败")
    check(got["brand_type"] == "-1", "类目捕获 brand_type 失败")


def test_skip_before_cap() -> None:
    """状态机制回归：已成功下载的视频不再重复处理，且先剔除再按剩余量截断。

    场景1：目标5已成功3（传入 skip v1-v3）、剩余额度2、榜单8条
          → 跳过 v1-v3（不换地址/不扣额度），补下 v4/v5；累计 3+2=5 → complete。
    场景2：per_product=2、已成功 v1、候选 [v1,v2,v3]
          → 跳过 v1，本轮还需 1 个 → 下 v2；累计 1+1=2 → complete。
    场景3：重复 video_id 不在已成功集合内 → 同轮仍不去重，两个文件都保留。
    场景4：existing_by_target 按 ref 跳过已成功视频。
    """
    import app.workers_py.download_videos as dv
    from app.browser import compass_rank as cr

    class _Session:
        pass

    def _mk_videos(n):
        return [{"video_ref": f"r{i}", "video_id": f"v{i}",
                 "video_play_url": f"https://x/v{i}.mp4", "author": "a"}
                for i in range(1, n + 1)]

    orig = (cr.select_category, cr.collect_product_videos, dv.fetch_bytes)
    tmp = tempfile.mkdtemp(prefix="juliang_skipcap_")
    try:
        cr.select_category = lambda session, **kw: {"query": {"industry_id": "4"}}

        def _collect8(session, pid, begin_date, end_date, **kw):
            return {"total": 1, "rows": 1, "videos": _mk_videos(8),
                    "expected_videos": 8, "truncated": False, "st": 0, "msg": ""}

        cr.collect_product_videos = _collect8

        def _fake_fetch(session, url, headers=None, path=None, **kw):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypmp42")

        dv.fetch_bytes = _fake_fetch

        # ---- 场景1：跳过已成功 v1-v3，补下 v4/v5 ----
        s1 = dv.download_videos(_Session(), ["P1"], "2026-12-14", "2026-12-14",
                                os.path.join(tmp, "s1"), os.path.join(tmp, "s1.json"),
                                per_product=5, skip_video_ids={"v1", "v2", "v3"},
                                remaining_by_product={"P1": 2})
        r1 = (s1["results"] or [{}])[0]
        got1 = [v["video_id"] for v in r1.get("videos") or []]
        check(got1 == ["v4", "v5"], f"场景1 已成功数据跳过：应下 v4/v5，实际 {got1}")
        check(s1["videos_downloaded"] == 2, "场景1 本轮新下载 2 个（remaining=2）")
        check(s1.get("skipped_existing") == 3, "场景1 跳过已成功 3 个")
        check("已存在跳过 3 个" in (r1.get("message") or ""),
              f"场景1 消息应说明已存在跳过：{r1.get('message')}")
        check(r1.get("download_status") == "complete", "场景1 累计 3+2/5 → complete")
        check(not os.path.exists(os.path.join(tmp, "s1", "P1", "v1.mp4")),
              "场景1 已成功 v1 不应重复下载落盘")
        check(os.path.exists(os.path.join(tmp, "s1", "P1", "v4.mp4")), "场景1 v4 已落盘")
        check(os.path.exists(os.path.join(tmp, "s1", "P1", "v5.mp4")), "场景1 v5 已落盘")

        # ---- 场景2：per_product=2 时已成功 v1 占位，本轮只补 1 个 → v2 ----
        def _collect3(session, pid, begin_date, end_date, **kw):
            return {"total": 1, "rows": 1, "videos": _mk_videos(3),
                    "expected_videos": 3, "truncated": False, "st": 0, "msg": ""}

        cr.collect_product_videos = _collect3
        s2 = dv.download_videos(_Session(), ["P2"], "2026-12-14", "2026-12-14",
                                os.path.join(tmp, "s2"), os.path.join(tmp, "s2.json"),
                                per_product=2, skip_video_ids={"v1"})
        r2 = (s2["results"] or [{}])[0]
        got2 = [v["video_id"] for v in r2.get("videos") or []]
        check(got2 == ["v2"], f"场景2 已成功 v1 跳过只补 v2：实际 {got2}")
        check(s2["videos_downloaded"] == 1, "场景2 本轮新下载 1 个")
        check(s2.get("skipped_existing") == 1, "场景2 跳过已成功 1 个")
        check(r2.get("download_status") == "complete", "场景2 累计 1+1/2 → complete")

        # ---- 场景3：同轮重复 video_id 不去重 → 两个文件都保留 ----
        def _collect_dup(session, pid, begin_date, end_date, **kw):
            return {"total": 1, "rows": 1,
                    "videos": [
                        {"video_ref": "r1", "video_id": "v1", "video_play_url": "https://x/a.mp4"},
                        {"video_ref": "r2", "video_id": "v1", "video_play_url": "https://x/b.mp4"},
                    ], "expected_videos": 2, "truncated": False, "st": 0, "msg": ""}

        cr.collect_product_videos = _collect_dup
        s3 = dv.download_videos(_Session(), ["P3"], "2026-12-14", "2026-12-14",
                                os.path.join(tmp, "s3"), os.path.join(tmp, "s3.json"),
                                per_product=0)
        r3 = (s3["results"] or [{}])[0]
        got3 = [v["video_id"] for v in r3.get("videos") or []]
        check(got3 == ["v1", "v1"], f"场景3 重复视频不去重：应下两个，实际 {got3}")
        check(s3["videos_downloaded"] == 2, "场景3 重复视频下载 2 次")
        check(os.path.exists(os.path.join(tmp, "s3", "P3", "v1.mp4")), "场景3 第一个 v1 已落盘")
        check(os.path.exists(os.path.join(tmp, "s3", "P3", "v1__2.mp4")), "场景3 第二个 v1 使用唯一文件名")

        # ---- 场景4：existing_by_target 按 ref 跳过已成功视频 ----
        def _collect4(session, pid, begin_date, end_date, **kw):
            return {"total": 1, "rows": 1, "videos": _mk_videos(2),
                    "expected_videos": 2, "truncated": False, "st": 0, "msg": ""}

        cr.collect_product_videos = _collect4
        s4 = dv.download_videos(_Session(), ["P4"], "2026-12-14", "2026-12-14",
                                os.path.join(tmp, "s4"), os.path.join(tmp, "s4.json"),
                                per_product=0,
                                existing_by_target={"P4": {"refs": ["r1"]}})
        r4 = (s4["results"] or [{}])[0]
        got4 = [v["video_id"] for v in r4.get("videos") or []]
        check(got4 == ["v2"], f"场景4 按 ref 跳过已成功：应只下 v2，实际 {got4}")
        check(s4["videos_downloaded"] == 1, "场景4 本轮新下载 1 个")
        check(s4.get("skipped_existing") == 1, "场景4 按 ref 跳过 1 个")
        check(r4.get("download_status") == "complete", "场景4 累计 1+1/2 → complete")
    finally:
        (cr.select_category, cr.collect_product_videos, dv.fetch_bytes) = orig


def test_non_mp4_compat_and_unsupported() -> None:
    """兼容回归：非 MP4（CTYP 等）自动转换为 MP4；play_url=aigc 终态不支持不重试。"""
    import app.workers_py.download_videos as dv
    from app.browser import compass_rank as cr

    class _Session:
        pass

    orig = (cr.select_category, cr.collect_product_videos, dv.fetch_bytes,
            dv._normalize_to_mp4_inplace)
    tmp = tempfile.mkdtemp(prefix="juliang_compat_")
    try:
        cr.select_category = lambda session, **kw: {"query": {"industry_id": "4"}}

        # ---- 场景A：CTYP 非标准内容 → 兼容转换成功入库 ----
        def _collect_ctyp(session, pid, b, e, **kw):
            return {"videos": [{"video_ref": "r1", "video_id": "v_ctyp",
                                "video_play_url": "https://x/a.mp4", "author": "a",
                                "fingerprint": "fp_ctyp"}],
                    "expected_videos": 1, "st": 0, "msg": ""}

        cr.collect_product_videos = _collect_ctyp

        def _fetch_raw(session, url, headers=None, path=None, **kw):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(b"\x00\x00\x00\x10CTYPxxxx")

        dv.fetch_bytes = _fetch_raw

        def _fake_norm(path):
            with open(path, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypmp42")
            return True, ""

        dv._normalize_to_mp4_inplace = _fake_norm
        sA = dv.download_videos(_Session(), ["PA"], "2026-12-14", "2026-12-14",
                                os.path.join(tmp, "pa"), os.path.join(tmp, "pa.json"),
                                per_product=0)
        rA = (sA["results"] or [{}])[0]
        check(sA["videos_downloaded"] == 1 and rA.get("download_status") == "complete",
              "非 MP4 数据经兼容转换后应成功入库（不再误报非法的 MP4）")

        # ---- 场景B：entity_by_ref 返回 play_url="aigc" → 终态不支持 ----
        def _collect_aigc(session, pid, b, e, **kw):
            return {"videos": [{"video_ref": "r2", "video_id": "",
                                "video_play_url": "", "author": "b",
                                "fingerprint": "fp_aigc"}],
                    "expected_videos": 1, "st": 0, "msg": ""}

        cr.collect_product_videos = _collect_aigc

        class _SessAigc:
            def fetch_json(self, *a, **kw):
                return {"code": 0, "entity": {"video": {
                    "play_url": "aigc", "video_id": "7719673907506171162"}},
                    "remaining_cnt": 10}

        calls = {"fetch": 0}

        def _fetch_should_not(*a, **kw):
            calls["fetch"] += 1
            raise AssertionError("aigc 非 URL 不应调用下载助手")

        dv.fetch_bytes = _fetch_should_not
        dv._normalize_to_mp4_inplace = orig[3]
        sB = dv.download_videos(_SessAigc(), ["PB"], "2026-12-14", "2026-12-14",
                                os.path.join(tmp, "pb"), os.path.join(tmp, "pb.json"),
                                per_product=0)
        rB = (sB["results"] or [{}])[0]
        check(rB.get("unsupported") == 1, "play_url=aigc 应记为终态不支持")
        issue_b = (rB.get("issues") or [{}])[0]
        check(issue_b.get("status") == "unsupported" and "aigc" in (issue_b.get("message") or ""),
              f"不支持项应记录结构化 issue 供前端追溯：{issue_b}")
        check(rB.get("expected_videos") == 0 and rB.get("status") == "done",
              "终态不支持不应让商品永远处于 partial/failed")
        check(sB["videos_downloaded"] == 0 and calls["fetch"] == 0,
              "aigc 不应触发下载请求")

        # ---- 场景C：二次运行按 unsupported_fps 跳过，不再换地址/扣额度 ----
        class _SessFail:
            def fetch_json(self, *a, **kw):
                raise AssertionError("终态不支持视频不应再次换取地址")

        sC = dv.download_videos(_SessFail(), ["PB"], "2026-12-14", "2026-12-14",
                                os.path.join(tmp, "pc"), os.path.join(tmp, "pc.json"),
                                per_product=0,
                                existing_by_target={"PB": {"unsupported_fps": {"fp_aigc"}}})
        rC = (sC["results"] or [{}])[0]
        check(rC.get("skipped_unsupported") == 1, "终态不支持视频二次运行应直接跳过")
        check(sC["videos_downloaded"] == 0, "终态不支持跳过不计入下载数")
    finally:
        (cr.select_category, cr.collect_product_videos, dv.fetch_bytes,
         dv._normalize_to_mp4_inplace) = orig


def test_skip_map_history_and_target() -> None:
    """跳过映射：成功视频同时写入目标键与商品键，历史无子账号视频也不漏跳。"""
    from app import storage
    from app.main import _existing_video_skip_map
    from app.workers_py.download_videos import target_key

    storage.init_db()
    tid = "closure_skipmap_1"
    try:
        storage.create_task(tid, "2026-12-14")
        storage.replace_videos(tid, [
            {"product_id": "P1", "video_id": "v_old", "file": "x/v_old.mp4", "size": 10,
             "video_fp": "fp_old"},
            {"product_id": "P1", "video_id": "v_new", "file": "x/v_new.mp4", "size": 10,
             "advertiser_id": "ADV1", "video_fp": "fp_new"},
        ])
        skip = _existing_video_skip_map(tid)
        pid_slot = skip.get("P1") or {}
        adv_slot = skip.get(target_key("ADV1", "P1")) or {}
        check("v_old" in (pid_slot.get("video_ids") or set()), "商品键含历史视频 video_id")
        check("fp_old" in (pid_slot.get("fps") or set()), "商品键含历史视频 video_fp")
        check("v_new" in (adv_slot.get("video_ids") or set()), "目标键含子账号视频 video_id")
        check("fp_new" in (adv_slot.get("fps") or set()), "目标键含子账号视频 video_fp")
        check("v_new" in (pid_slot.get("video_ids") or set()),
              "目标键成功视频同时写入商品键（跨子账号不重复下载）")
        check("fp_new" in (pid_slot.get("fps") or set()),
              "目标键成功指纹同时写入商品键")
    finally:
        storage.delete_task(tid)


def test_stream_download_atomic() -> None:
    """流式落盘：正常原子替换、失败清理 .part，不留半截文件。"""
    from app.browser import download as dl

    tmp = tempfile.mkdtemp(prefix="juliang_stream_")
    try:
        p = Path(tmp) / "ok.mp4"
        n = dl._stream_to_path(iter([b"\x00\x00\x00\x18ftyp", b"data"]), p, 5, "test")
        check(n == 12 and p.exists(), "流式写盘应产出完整文件")
        check(not (Path(str(p) + ".part")).exists(), "成功后不应残留 .part 临时文件")

        p2 = Path(tmp) / "bad.mp4"

        def _bad():
            yield b"abc"
            raise RuntimeError("模拟中断")

        failed = False
        try:
            dl._stream_to_path(_bad(), p2, 5, "test")
        except RuntimeError:
            failed = True
        check(failed, "下载中断应抛出异常")
        check(not p2.exists() and not (Path(str(p2) + ".part")).exists(),
              "失败后不应留下目标或 .part 半截文件")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def run() -> None:
    test_date_type()
    test_remaining_targets()
    test_map_download_status()
    test_default_date_and_filter()
    test_cross_account_accumulation()
    test_rank_url_params()
    test_select_category_capture()
    test_persist_closure_fields()
    test_skip_before_cap()
    test_non_mp4_compat_and_unsupported()
    test_skip_map_history_and_target()
    test_stream_download_atomic()
    print(f"TEST OK ({len(_PASSED)} assertions)")


if __name__ == "__main__":
    run()
