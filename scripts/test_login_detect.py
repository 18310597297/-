"""登录态自动识别 · 纯逻辑测试（**不启动浏览器、不联网、不消耗任何额度**）。

用法（项目根目录）：
  python -I scripts/test_login_detect.py

覆盖：
  - 避让判定 should_defer：端口未开 / 忙锁占用 / 近期人工操作 / 允许通过
  - recent_activity_seconds：空目录返回 None、写文件后返回较小秒数
  - usable_for_switch 计算 与 _summary 摘要字段完整性（不含 cookie 值）
  - 重试计划 retry_plan：推迟原因优先级、attempts 达上限转 exhausted、next_at 计算
  - 同店铺多 profile 合并同一额度池 + 可切换性判定（复用 compass_accounts 纯函数）
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

# 1) 隔离模式（python -I）下把项目根加入 sys.path；DB/profile 指向临时目录。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
_TMP = tempfile.mkdtemp(prefix="juliang_logindetect_")
os.environ["JULIANG_DB"] = os.path.join(_TMP, "logindetect.db")
os.environ["JULIANG_CHROME_UD"] = os.path.join(_TMP, "chrome")
# 不启动自动识别后台线程（本测试只验证纯逻辑）
os.environ["JULIANG_AUTO_LOGIN_DETECT"] = "0"

from app import login_detect as ld  # noqa: E402
from app import profile_scan  # noqa: E402
from app.browser import compass_accounts as ca  # noqa: E402
from app.browser import session_factory as sf  # noqa: E402

_PASSED = []


def check(cond, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    _PASSED.append(msg)


# ---------------- recent_activity_seconds ----------------
def test_recent_activity() -> None:
    empty = Path(_TMP) / "ud_empty"
    empty.mkdir(parents=True, exist_ok=True)
    check(ld.recent_activity_seconds(["Default"], base_dir=empty) is None,
          "空目录（无关键文件）→ None")
    check(ld.recent_activity_seconds([], base_dir=empty) is None,
          "空 profile 列表 → None")

    ud = Path(_TMP) / "ud_active"
    pdir = ud / "Profile 1"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "Cookies").write_bytes(b"x")
    sec = ld.recent_activity_seconds(["Profile 1"], base_dir=ud)
    check(sec is not None and sec < 60, "刚写入 Cookies → 距今秒数较小")
    # Network/Cookies 等嵌套路径也要能识别
    net = pdir / "Network"
    net.mkdir(exist_ok=True)
    (net / "Cookies").write_bytes(b"y")
    check(ld.recent_activity_seconds(["Profile 1"], base_dir=ud) is not None,
          "Network/Cookies 参与活动判定")


# ---------------- should_defer ----------------
def test_should_defer() -> None:
    import app.main as m  # 惰性导入：拿 _BROWSER_BUSY

    orig_port = sf.port_alive
    orig_lock = m._BROWSER_BUSY
    empty = Path(_TMP) / "ud_empty"
    try:
        # 1) 端口未开 → browser_not_running
        sf.port_alive = lambda *a, **k: False
        defer, reason = ld.should_defer(["Default"], base_dir=empty)
        check(defer and reason == "browser_not_running", "端口未开 → browser_not_running")

        # 2) 端口存活 + 忙锁被占 → task_busy（优先于人工活动）
        sf.port_alive = lambda *a, **k: True
        busy = threading.Lock()
        busy.acquire()
        m._BROWSER_BUSY = busy
        try:
            defer, reason = ld.should_defer(["Default"], base_dir=empty)
            check(defer and reason == "task_busy", "忙锁被占 → task_busy")
        finally:
            busy.release()

        # 3) 近期人工操作 → recent_activity
        ud = Path(_TMP) / "ud_active"
        defer, reason = ld.should_defer(["Profile 1"], base_dir=ud)
        check(defer and reason == "recent_activity", "近期修改 Cookies → recent_activity")

        # 4) 无占用、无活动 → 允许识别
        defer, reason = ld.should_defer(["Default"], base_dir=empty)
        check((not defer) and reason == "", "无占用无活动 → 允许识别")
    finally:
        sf.port_alive = orig_port
        m._BROWSER_BUSY = orig_lock


# ---------------- 重试计划 ----------------
def test_retry_plan() -> None:
    # 推迟原因优先级
    check(ld.resolve_defer_reason(False, True, 0, 60) == "browser_not_running",
          "优先级：端口 > 忙锁 > 人工活动")
    check(ld.resolve_defer_reason(True, True, 0, 60) == "task_busy",
          "优先级：忙锁 > 人工活动")
    check(ld.resolve_defer_reason(True, False, 10, 60) == "recent_activity",
          "近期活动（<空闲阈值）→ recent_activity")
    check(ld.resolve_defer_reason(True, False, 120, 60) == "",
          "活动已超过阈值 → 允许识别")
    check(ld.resolve_defer_reason(True, False, None, 60) == "",
          "无活动数据 → 允许识别")

    # delayed + next_at
    plan = ld.retry_plan(0, "task_busy", 1000, 120, 5)
    check(plan["state"] == "delayed" and not plan["exhausted"], "首次推迟 → delayed")
    check(plan["attempts"] == 1, "推迟后 attempts 自增")
    check(plan["next_at"] == 1120, "next_at = now + interval")
    # 达到上限前仍 delayed
    plan = ld.retry_plan(4, "recent_activity", 1000, 120, 5)
    check(plan["state"] == "delayed" and plan["attempts"] == 5, "第 5 次仍 delayed")
    # 超过上限 → exhausted
    plan = ld.retry_plan(5, "recent_activity", 1000, 120, 5)
    check(plan["state"] == "exhausted" and plan["exhausted"], "超过上限 → exhausted")
    check(plan["next_at"] is None, "exhausted 不再登记下次重试")
    check(ld.retry_plan(0, "x", 0, 60, 0)["state"] == "exhausted",
          "RETRY_MAX=0 → 首次推迟即 exhausted")


# ---------------- usable_for_switch / _summary ----------------
def test_summary_fields() -> None:
    r = {
        "profile": "P1",
        "ok": True,
        "qianchuan": {"ok": True, "user": "u1"},
        "compass": {"ok": True, "shop": {"shop_id": "S1", "shop_name": "山创优选"}},
        "quota": {"preview_remaining": 198, "source": "page", "observed_at": 1700000000},
        "quota_key": "shop:S1",
        "usable_for_switch": True,
        "orgs": [],
        "accounts": [{"advertiser_id": "A1", "name": "户1"}],
        "error": "",
        "scanned_at": "2026-12-16T00:00:00Z",
    }
    s = profile_scan._summary(r)
    for k in ("shop", "shop_name", "quota", "quota_key", "usable_for_switch"):
        check(k in s, f"_summary 缺字段 {k}")
    check(s["shop"] == "S1" and s["shop_name"] == "山创优选", "_summary 店铺字段映射错误")
    check(s["quota"]["preview_remaining"] == 198 and s["quota"]["source"] == "page",
          "_summary 额度字段映射错误")
    check(s["usable_for_switch"] is True, "已登录罗盘且有店铺 → 可用于切换")
    check("cookies" not in s, "_summary 不得包含 cookie 值")
    check(s["capture"] is None, "_summary 未采集时 capture 为 None")

    # 未登录罗盘 → 不可切换；额度未知不虚构
    r2 = {"profile": "P2", "ok": False,
          "qianchuan": {"ok": False, "user": ""},
          "compass": {"ok": False, "shop": None},
          "quota": {"preview_remaining": None, "source": "unknown", "observed_at": None},
          "quota_key": None, "orgs": [], "accounts": [], "error": "", "scanned_at": "t"}
    s2 = profile_scan._summary(r2)
    check(s2["usable_for_switch"] is False, "未登录罗盘 → 不可用于切换")
    check(s2["quota"]["preview_remaining"] is None and s2["quota"]["source"] == "unknown",
          "额度读取失败 → 未知（不虚构）")
    check(s2["shop"] is None and s2["shop_name"] is None, "未登录店铺字段为空")


# ---------------- 同店铺多 profile 合并 + 可切换性 ----------------
def test_same_shop_pool() -> None:
    views = ca.build_profile_views(
        profile_rows=[{"name": "P1"}, {"name": "P2"}, {"name": "P3"}],
        identities={
            "P1": {"ok": True, "shop_id": "S1", "shop_name": "店A"},
            "P2": {"ok": True, "shop_id": "S1", "shop_name": "店A"},
            "P3": {"ok": False},
        },
        quota_by_key={
            "shop:S1": {"preview_remaining": 198, "preview_observed_at": 1700000000,
                        "preview_note": "source=page trigger=scan profile=P1"},
        },
    )
    d = {v.profile: v for v in views}
    check(d["P1"].quota_key == "shop:S1", "已登录店铺 → quota_key=shop:<id>")
    check(d["P1"].quota_key == d["P2"].quota_key, "同店铺两个 profile → 同一额度池键")
    check(d["P1"].preview_remaining == 198 and d["P1"].quota_source == "page",
          "同池 profile 共享同一额度与来源")
    check(ca.same_quota_pool(d["P1"], d["P2"]), "同店铺 profile 判定为同池")
    check(not ca.same_quota_pool(d["P1"], d["P3"]), "未识别店铺不与池合并")
    check(d["P1"].switchable and d["P2"].switchable, "同池两个 profile 均可切换")
    check(not d["P3"].switchable and not d["P3"].compass_logged_in, "未登录 → 不可切换")

    plan = ca.build_switch_plan(None, views)
    check(len(plan) == 1 and plan[0].quota_key == "shop:S1",
          "同店铺只保留一个切换候选（不重复）")


def main() -> int:
    test_recent_activity()
    test_should_defer()
    test_retry_plan()
    test_summary_fields()
    test_same_shop_pool()
    print(f"通过 {len(_PASSED)} 项断言")
    print("TEST OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as e:
        print(f"TEST FAILED: {e}")
        raise
