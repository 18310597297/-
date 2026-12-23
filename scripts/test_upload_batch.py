"""离线验证：千川素材回传「按子账号批次聚合」+「进页子账号校验」。

运行：python -I scripts/test_upload_batch.py

约束：
- 不联网、不启动任何浏览器：session / 标签 / 上传函数全部用假对象顶替。
- `python -I` 是隔离模式：脚本目录不会自动进 sys.path，这里手动把项目根加入；
  数据库指向临时库，绝不写真实 data/。
- 覆盖：
    a) 2 个子账号 × 各 2 个计划 → 并发槽按子账号数（2，而非计划数 4），同户内串行
    b) 同户多计划复用同一个标签，且标签最后被关闭
    c) 当前子账号与目标不一致 → 触发切换并二次校验；两次都失败 → failed 且 message 含「当前/目标」
    d) 页面读不到当前子账号 → 不误判失败，按原流程继续
    e) 运行时清单里缺失的子账号 → 其计划逐条 failed 且 message 可读
    f) dry_run 不产生任何页面操作

全部通过后打印 UPLOAD BATCH TESTS OK。
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="upbatch_")
os.environ["JULIANG_DB"] = os.path.join(_TMP, "batch.db")
os.environ["JULIANG_CHROME_UD"] = os.path.join(_TMP, "chrome")
os.environ["JULIANG_AUTO_LOGIN_DETECT"] = "0"

from unittest import mock  # noqa: E402

from app import config, storage  # noqa: E402
from app import main as M  # noqa: E402
from app.workers_py import upload_plan as up  # noqa: E402


def _ok(cond, msg):
    if not cond:
        raise AssertionError(msg)


# --------------------------------------------------------------------------
# 假 session / 假标签
# --------------------------------------------------------------------------
class FakeTab:
    """只记录 new_tab / close，不上传任何东西（用于验证分组与标签复用）。"""

    def __init__(self, idx):
        self.idx = idx
        self.closed = False

    def close(self):
        self.closed = True


class FakePage:
    def __init__(self):
        self.tabs = []

    def new_tab(self):
        t = FakeTab(len(self.tabs) + 1)
        self.tabs.append(t)
        return t


class FakeSession:
    def __init__(self):
        self.page = FakePage()


class CheckTab:
    """进页子账号校验用的假标签：按 reads 序列返回"页面当前子账号"。"""

    def __init__(self, reads, url="https://qianchuan.jinritemai.com/uni-prom"):
        self.reads = list(reads)
        self.url = url
        self.navs = []
        self.opens = 0
        self.picks = 0
        self.body = ""
        self.ele_calls = 0
        self.set = types.SimpleNamespace(activate=lambda: None)

    def get(self, url, timeout=0, **_kw):
        self.navs.append(url)
        self.url = url

    def ele(self, *_a, **_k):
        self.ele_calls += 1
        return None  # 校验通过后才会走到这里（用来证明"没被校验拦住"）

    def run_js(self, js, timeout=0):
        if "out.aid" in js:  # 读当前子账号
            aid = self.reads.pop(0) if self.reads else ""
            return json.dumps({"aid": aid, "name": "", "src": "dom_id" if aid else ""})
        if "(function(tags, text)" in js:  # 按文案点「切换账户」
            self.opens += 1
            return True
        if "r.top>160" in js:  # 顶部账户区点开切换浮层
            self.opens += 1
            return "账户名"
        if "(function(aid)" in js:  # 在账户列表里按 advertiser_id 点选
            self.picks += 1
            return True
        return self.body  # 其余（读 body 文本）


class NoSleep:
    """把 upload_plan 的 time.sleep 变成空操作，time.time 保持真实（循环靠它退出）。"""

    def __init__(self, module):
        self.module = module

    def __enter__(self):
        self.orig = self.module.time
        self.module.time = types.SimpleNamespace(sleep=lambda *_a, **_k: None,
                                                 time=time.time)
        return self

    def __exit__(self, *_exc):
        self.module.time = self.orig


# --------------------------------------------------------------------------
# 造数据：每个子账号 1 个商品 + N 个计划（同商品），每个商品 1 个视频文件
# --------------------------------------------------------------------------
def _seed(tid, specs):
    """specs: [(advertiser_id, advertiser_name, product_id, [ad_id, ...])]"""
    storage.create_task(tid, "2025-01-02")
    products, videos, plans = [], [], []
    for adv, name, pid, ads in specs:
        fp = Path(_TMP) / f"{tid}_{pid}_{adv}.mp4"
        fp.write_bytes(b"dummy-not-mp4")  # 解析不出分辨率 → 不触发放大转码
        products.append({"product_id": pid, "product_name": "商品" + pid,
                         "account": "acc", "advertiser_id": adv,
                         "advertiser_name": name, "orders": 5, "cost": 1.0, "gmv": 9.0})
        videos.append({"product_id": pid, "video_id": "VID_" + pid, "author": "a",
                       "file": str(fp), "size": 5, "remaining_after": 1, "watch_cnt": 1,
                       "duration": 9, "advertiser_id": adv, "advertiser_name": name})
        for ad in ads:
            plans.append({"ad_id": ad, "product_id": pid, "advertiser_id": adv,
                          "advertiser_name": name, "orders": 5, "net_orders": 5})
    storage.replace_products(tid, products)
    storage.replace_videos(tid, videos)
    storage.replace_plans(tid, plans)


# --------------------------------------------------------------------------
# a) + b)：按子账号分组 / 并发槽数 / 同户复用标签 / 标签最终关闭
# --------------------------------------------------------------------------
def test_group_by_advertiser():
    tid = "TUP-GROUP"
    _seed(tid, [("ADV_A", "户A", "PA", ["ADA1", "ADA2"]),
                ("ADV_B", "户B", "PB", ["ADB1", "ADB2"])])
    calls = []
    state = {"active": set(), "peak": 0}
    lock = threading.Lock()

    def fake_upload(session, advertiser_id, plan_id, video_path, tab=None):
        name = threading.current_thread().name
        with lock:
            calls.append({"adv": advertiser_id, "ad": plan_id, "thread": name,
                          "tab": getattr(tab, "idx", None)})
            state["active"].add(name)
            state["peak"] = max(state["peak"], len(state["active"]))
        try:
            time.sleep(0.05)  # 让两个子账号的槽真正重叠
        finally:
            with lock:
                state["active"].discard(name)
        return {"status": "uploaded", "ad_id": plan_id,
                "video_id": "VID", "material_id": "M-" + plan_id,
                "message": "ok"}

    sess = FakeSession()
    with mock.patch.object(M, "_get_session", lambda acc=None: sess), \
            mock.patch.object(M, "_live_subaccounts",
                              lambda s: ({"ADV_A", "ADV_B"}, {}, "运行时子账号清单 2 户")), \
            mock.patch.object(up, "upload_plan_video", fake_upload), \
            mock.patch.object(config, "UPLOAD_CONCURRENCY", 4):
        res = M._upload_plan_material(tid, M.UploadBody(dry_run=False, confirmed=True, limit=20),
                                      "Default", str(_TMP))

    tabs = sess.page.tabs
    by_adv = {}
    for c in calls:
        by_adv.setdefault(c["adv"], []).append(c)
    a_tabs = {c["tab"] for c in by_adv["ADV_A"]}
    b_tabs = {c["tab"] for c in by_adv["ADV_B"]}
    a_threads = {c["thread"] for c in by_adv["ADV_A"]}
    b_threads = {c["thread"] for c in by_adv["ADV_B"]}

    _ok(len(calls) == 4, f"应上传 4 条，实为 {len(calls)}")
    _ok(len(tabs) == 2, f"标签数应等于子账号数 2（不是计划数 4），实为 {len(tabs)}")
    _ok(len(a_threads) == 1 and len(b_threads) == 1,
        f"同一子账号必须只由一个 worker 串行处理，实为 A{len(a_threads)}/B{len(b_threads)}")
    _ok(a_threads != b_threads, "两个子账号应由不同 worker 处理")
    _ok(len(a_tabs) == 1 and len(b_tabs) == 1,
        f"同户多计划必须复用同一标签，实为 A{len(a_tabs)}/B{len(b_tabs)}")
    _ok([c["ad"] for c in by_adv["ADV_A"]] == ["ADA1", "ADA2"],
        f"同户内计划应保持顺序串行，实为 {[c['ad'] for c in by_adv['ADV_A']]}")
    _ok(all(t.closed for t in tabs), "并发槽结束后标签必须全部关闭")
    _ok(res["uploaded"] == 4 and res["failed"] == 0,
        f"计数错误 uploaded={res['uploaded']} failed={res['failed']}")
    _ok(res["page_note"] == "运行时子账号清单 2 户", f"page_note 未透出：{res['page_note']}")
    print(f"[a/b] 计划 4 条 / 子账号 2 个 → 标签数 {len(tabs)}、并发 worker "
          f"{len(a_threads | b_threads)} 个、并发峰值 {state['peak']}、"
          f"同户标签复用 A={len(a_tabs)}/B={len(b_tabs)}、标签已关闭="
          f"{all(t.closed for t in tabs)}、uploaded={res['uploaded']}")


# --------------------------------------------------------------------------
# e) 运行时子账号清单对账：缺失的子账号逐条 failed
# --------------------------------------------------------------------------
def test_missing_subaccount():
    tid = "TUP-MISS"
    # 注意：素材记账是跨任务去重的（ad_id + video_id），各用例用不同 ID 互不干扰
    _seed(tid, [("ADV_C", "户C", "PC", ["ADC1"]),
                ("ADV_D", "户D", "PD", ["ADD1"])])
    calls = []

    def fake_upload(session, advertiser_id, plan_id, video_path, tab=None):
        calls.append(advertiser_id)
        return {"status": "uploaded", "ad_id": plan_id, "video_id": "VID",
                "material_id": "M", "message": "ok"}

    sess = FakeSession()
    with mock.patch.object(M, "_get_session", lambda acc=None: sess), \
            mock.patch.object(M, "_live_subaccounts",
                              lambda s: ({"ADV_C"}, {"ADV_C": "户C"}, "运行时子账号清单 1 户")), \
            mock.patch.object(up, "upload_plan_video", fake_upload):
        res = M._upload_plan_material(tid, M.UploadBody(dry_run=False, confirmed=True, limit=20),
                                      "Default", str(_TMP))

    failed = [r for r in res["results"] if r["status"] == "failed"]
    _ok(calls == ["ADV_C"], f"清单外的子账号不应执行上传，实际调用 {calls}")
    _ok(len(failed) == 1, f"缺失子账号下应有 1 条 failed，实为 {len(failed)}")
    _ok("未找到子账号" in failed[0]["message"] and "户D" in failed[0]["message"],
        f"failed 说明不可读：{failed[0]['message']}")
    _ok(res["failed"] == 1 and res["uploaded"] == 1,
        f"计数错误 uploaded={res['uploaded']} failed={res['failed']}")
    print(f"[e] 清单(1 户) 与 jobs(2 户) 对账 → 实际执行 {calls}、"
          f"failed={res['failed']}、message={failed[0]['message']}")

    # 枚举失败（返回空集合）→ 不阻断，按 jobs 原样执行
    tid2 = "TUP-MISS2"
    _seed(tid2, [("ADV_E", "户E", "PE", ["ADE1"]),
                 ("ADV_F", "户F", "PF", ["ADF1"])])
    calls2 = []

    def fake_upload2(session, advertiser_id, plan_id, video_path, tab=None):
        calls2.append(advertiser_id)
        return {"status": "uploaded", "ad_id": plan_id, "video_id": "VID",
                "material_id": "M2", "message": "ok"}

    with mock.patch.object(M, "_get_session", lambda acc=None: FakeSession()), \
            mock.patch.object(M, "_live_subaccounts",
                              lambda s: (set(), {}, "子账号清单枚举失败：模拟接口变动")), \
            mock.patch.object(up, "upload_plan_video", fake_upload2):
        res2 = M._upload_plan_material(tid2, M.UploadBody(dry_run=False, confirmed=True, limit=20),
                                       "Default", str(_TMP))
    _ok(sorted(calls2) == ["ADV_E", "ADV_F"], f"枚举失败时应照常执行，实际 {calls2}")
    _ok(res2["failed"] == 0, f"枚举失败不应产生 failed，实为 {res2['failed']}")
    _ok("枚举失败" in res2["page_note"], f"枚举失败说明未记录：{res2['page_note']}")
    print(f"[e] 枚举失败降级 → 实际执行 {sorted(calls2)}、failed={res2['failed']}、"
          f"note={res2['page_note']}")


# --------------------------------------------------------------------------
# f) dry_run 不产生任何页面操作
# --------------------------------------------------------------------------
def test_dry_run_no_page_ops():
    tid = "TUP-DRY"
    _seed(tid, [("ADV_G", "户G", "PG", ["ADG1", "ADG2"])])

    def _boom(*_a, **_k):
        raise AssertionError("dry_run 不允许打开标签/会话/上传")

    with mock.patch.object(M, "_get_session", _boom), \
            mock.patch.object(M, "_live_subaccounts", _boom), \
            mock.patch.object(up, "upload_plan_video", _boom):
        res = M._upload_plan_material(tid, M.UploadBody(dry_run=True, limit=20),
                                      "Default", str(_TMP))

    statuses = {r["status"] for r in res["results"]}
    _ok(statuses == {"planned"}, f"dry_run 结果应全为 planned，实为 {statuses}")
    _ok(res["uploaded"] == 0 and res["failed"] == 0 and res["skipped"] == 0,
        f"dry_run 不应改变计数：{res['uploaded']}/{res['failed']}/{res['skipped']}")
    _ok(res["page_note"] == "", f"dry_run 不应做清单对账，实为 {res['page_note']}")
    print(f"[f] dry_run → 计划 {res['planned_count']} 条，状态 {statuses}，"
          f"页面操作 0 次，uploaded={res['uploaded']} failed={res['failed']}")


# --------------------------------------------------------------------------
# c) 不一致 → 切换 + 二次校验；两次都失败 → failed
# d) 读不到当前子账号 → 降级
# --------------------------------------------------------------------------
def test_switch_and_recheck():
    target = "ADV_TARGET"
    url = up.QC_UNI_PROM.format(aavid=target)

    # c1：当前是别的户 → 切换并二次校验通过
    tab = CheckTab(["ADV_OTHER", target])
    with NoSleep(up):
        r = up._ensure_target_advertiser(tab, target, url)
    _ok(r["ok"] is True, f"切换成功应 ok=True，实为 {r}")
    _ok(tab.opens >= 1, "应打开过账户切换入口")
    _ok(tab.picks == 1, f"应按 advertiser_id 点选一次，实为 {tab.picks}")
    _ok(len(tab.navs) == 1 and target in tab.navs[0], f"切换后应重新进入目标页，实为 {tab.navs}")

    # c2：两次都还是别的户 → 明确失败
    tab2 = CheckTab(["ADV_OTHER", "ADV_OTHER"])
    with NoSleep(up):
        r2 = up._ensure_target_advertiser(tab2, target, url)
    _ok(r2["ok"] is False, f"两次都不一致应失败，实为 {r2}")
    _ok("当前" in r2["message"] and "目标" in r2["message"],
        f"失败说明应含「当前/目标」：{r2['message']}")
    _ok("ADV_OTHER" in r2["message"] and target in r2["message"],
        f"失败说明应含实际 ID：{r2['message']}")

    # c2 端到端：upload_plan_video 必须把该条记成 failed，不带着错误账号继续
    flow_tab = CheckTab(["ADV_OTHER", "ADV_OTHER"])
    flow_tab.body = ""
    vid = Path(_TMP) / "flow.mp4"
    vid.write_bytes(b"dummy-not-mp4")
    with NoSleep(up):
        res = up.upload_plan_video(None, target, "AD_PLAN_1", str(vid), tab=flow_tab)
    _ok(res["status"] == "failed", f"串户应失败，实为 {res}")
    _ok("当前" in res["message"] and "目标" in res["message"],
        f"结果 message 应含「当前/目标」：{res['message']}")
    _ok(flow_tab.ele_calls == 0, "串户时不应继续搜索计划/点素材")
    print(f"[c] 切换+二次校验 ok={r['ok']}（点选 {tab.picks} 次、重进页 {len(tab.navs)} 次）"
          f"；两次不一致 → ok={r2['ok']}、upload_plan_video.status={res['status']}、"
          f"message={res['message']}")

    # d：页面完全读不到当前子账号 → 降级（ok=True + note），不误判失败
    tab3 = CheckTab([""], url="https://qianchuan.jinritemai.com/uni-prom")
    with NoSleep(up):
        r3 = up._ensure_target_advertiser(tab3, target, url)
    _ok(r3["ok"] is True, f"读不到当前子账号应降级为 ok=True，实为 {r3}")
    _ok("读不到" in r3["note"] or "跳过子账号校验" in r3["note"],
        f"降级应留说明：{r3.get('note')}")
    _ok(tab3.picks == 0 and not tab3.navs, "降级时不应尝试切换/重新导航")
    print(f"[d] 读不到当前子账号 → ok={r3['ok']}、未切换={tab3.picks == 0 and not tab3.navs}、"
          f"note={r3['note']}")

    # d 端到端：读不到时流程继续（失败原因不是子账号校验，而是后面的页面元素）
    tab4 = CheckTab([""])
    tab4.body = ""
    with NoSleep(up):
        res4 = up.upload_plan_video(None, target, "AD_PLAN_2", str(vid), tab=tab4)
    _ok("子账号" not in str(res4.get("message") or ""),
        f"降级后不应被子账号校验拦住，实为 {res4}")
    _ok(tab4.ele_calls >= 1, "降级后应继续走到计划搜索框")
    print(f"[d] 降级后继续原流程 → status={res4['status']}、message={res4['message']}")


# --------------------------------------------------------------------------
# g) 批量上传按批上限拆分 + 批量异常逐条回退
# --------------------------------------------------------------------------
def test_batch_split_and_fallback():
    tid = "TUP-SPLIT"
    _seed(tid, [("ADV_S", "户S", "PS", ["ADS1"])])
    videos = []
    for i in range(10):
        fp = Path(_TMP) / f"{tid}_v{i}.mp4"
        fp.write_bytes(b"dummy-not-mp4")
        videos.append({"product_id": "PS", "video_id": f"VS{i}", "author": "a",
                       "file": str(fp), "size": 5, "remaining_after": 1, "watch_cnt": 1,
                       "duration": 9, "advertiser_id": "ADV_S", "advertiser_name": "户S"})
    storage.replace_videos(tid, videos)

    calls = {"batch": [], "single": []}

    def fake_batch(session, advertiser_id, plan_id, video_paths, tab=None):
        calls["batch"].append(len(video_paths))
        if len(calls["batch"]) == 2:  # 第二批模拟批量异常 → 回退逐条
            raise RuntimeError("模拟批量异常")
        return [{"status": "uploaded", "ad_id": plan_id,
                 "video_id": Path(p).stem, "material_id": "M" + Path(p).stem,
                 "message": "ok"} for p in video_paths]

    def fake_single(session, advertiser_id, plan_id, video_path, tab=None):
        calls["single"].append(str(video_path))
        return {"status": "uploaded", "ad_id": plan_id, "video_id": Path(video_path).stem,
                "material_id": "M" + Path(video_path).stem, "message": "ok"}

    # 让主流程误以为这是真实 upload_plan 单条函数，从而进入批量分支
    fake_single.__module__ = "app.workers_py.upload_plan"

    sess = FakeSession()
    with mock.patch.dict(os.environ, {"JULIANG_UPLOAD_BATCH_SIZE": "3"}), \
            mock.patch.object(M, "_get_session", lambda acc=None: sess), \
            mock.patch.object(M, "_live_subaccounts",
                              lambda s: ({"ADV_S"}, {"ADV_S": "户S"}, "运行时子账号清单 1 户")), \
            mock.patch.object(up, "upload_plan_batch", fake_batch), \
            mock.patch.object(up, "upload_plan_video", fake_single):
        res = M._upload_plan_material(tid, M.UploadBody(dry_run=False, confirmed=True, limit=20),
                                      "Default", str(_TMP))

    # 10 条按上限 3 拆批：3+3+3+1；第 2 批异常回退 3 条单条，余数 1 条走单条 → 共 4 条单条
    _ok(calls["batch"] == [3, 3, 3], f"批量调用批次应为 [3,3,3]，实为 {calls['batch']}")
    _ok(len(calls["single"]) == 4,
        f"异常批(3)+余数(1) 应回退 4 条单条，实为 {len(calls['single'])}")
    _ok(res["uploaded"] == 10 and res["failed"] == 0,
        f"全部 10 条应成功，实为 uploaded={res['uploaded']} failed={res['failed']}")
    print(f"[g] 10 条按上限 3 拆批 → 批量批次 {calls['batch']}、同批异常回退单条 "
          f"{len(calls['single'])} 条、uploaded={res['uploaded']}")


def main() -> int:
    storage.init_db()
    test_group_by_advertiser()
    test_missing_subaccount()
    test_dry_run_no_page_ops()
    test_switch_and_recheck()
    test_batch_split_and_fallback()
    print("UPLOAD BATCH TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
