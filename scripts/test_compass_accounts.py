"""罗盘账号规划/额度合并/清理范围 纯逻辑测试（不启动任何浏览器）。

用法（项目根目录）：
  python -I scripts/test_compass_accounts.py

覆盖：额度文案解析、profile 视图合并、切换计划过滤/排序/同池去重、同店铺判定、
陈旧身份清理范围（临时目录、dry_run）、下载编排纯逻辑辅助（跨账号去重/剩余商品/视频预算）。
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 指向临时库，避免任何 storage 调用意外写真实库（本测试正常不会写）。
_tmp_db_dir = tempfile.mkdtemp(prefix="juliang_test_")
os.environ["JULIANG_DB"] = os.path.join(_tmp_db_dir, "test.db")
os.environ.setdefault("JULIANG_CHROME_UD", os.path.join(_tmp_db_dir, "chrome"))

from app.browser import compass_accounts as ca  # noqa: E402


def _ok(cond, msg):
    assert cond, msg


def test_parse_preview_remaining():
    _ok(ca.parse_preview_remaining("今日剩余可预览视频数量：198") == 198, "半角冒号解析失败")
    _ok(ca.parse_preview_remaining("今日剩余可预览视频数量: 95") == 95, "半角冒号+空格解析失败")
    _ok(ca.parse_preview_remaining("今日剩余可预览视频数量　１９８") == 198, "全角数字解析失败")
    _ok(ca.parse_preview_remaining("剩余可预览视频数量：0") == 0, "0 值应解析为 0 而不是 None")
    _ok(ca.parse_preview_remaining("可预览视频数量：30") == 30, "宽松文案解析失败")
    _ok(ca.parse_preview_remaining("页面没有相关文案") is None, "缺失文案应返回 None")
    _ok(ca.parse_preview_remaining("") is None and ca.parse_preview_remaining(None) is None,
        "空文本应返回 None")


def test_build_profile_views():
    rows = [
        {"name": "Default", "display_name": "shopA"},
        {"name": "Profile 2", "display_name": "用户1"},
        {"name": "Profile 3", "display_name": "用户2"},
    ]
    identities = {
        "Default": {"ok": True, "shop_id": "98998090", "shop_name": "山创优选"},
        "Profile 2": {"ok": True, "shop_id": "98998090", "shop_name": "山创优选"},  # 同店铺
        "Profile 3": {"ok": False},  # 未登录
    }
    quota = {
        "shop:98998090": {
            "preview_remaining": 150,
            "preview_observed_at": 200,
            "preview_note": "source=page account=Default",
        },
    }
    views = ca.build_profile_views(profile_rows=rows, identities=identities,
                                   quota_by_key=quota, switch_current="Default")
    by = {v.profile: v for v in views}
    _ok(len(views) == 3, f"视图数量期望 3，实为 {len(views)}")
    d = by["Default"]
    _ok(d.compass_logged_in and d.quota_key == "shop:98998090", "Default 登录/额度键错误")
    _ok(d.preview_remaining == 150, "Default 额度合并错误")
    _ok(d.quota_source == "page", f"Default 来源期望 page，实为 {d.quota_source}")
    _ok(d.last_observed_at == 200, "Default 最后观测时间取最近一次错误")
    _ok(d.switchable is False and "当前" in d.switch_block_reason, "当前 profile 应不可切到自己")
    # 同店铺 profile 共享同一额度池
    _ok(by["Profile 2"].quota_key == d.quota_key, "同店铺 profile 额度键应相同")
    _ok(by["Profile 2"].preview_remaining == 150, "同店铺 profile 应显示同一额度")
    # 未登录 profile
    p3 = by["Profile 3"]
    _ok(p3.compass_logged_in is False and p3.switchable is False, "未登录 profile 不应可切换")
    _ok("未登录" in p3.switch_block_reason, "未登录 profile 应给阻断原因")


def test_build_switch_plan():
    views = [
        ca.CompassProfileView(profile="Default", compass_logged_in=True, quota_key="shop:A"),
        ca.CompassProfileView(profile="Profile 2", compass_logged_in=True, quota_key="shop:B"),
        ca.CompassProfileView(profile="Profile 3", compass_logged_in=True, quota_key="shop:B"),  # 同池重复
        ca.CompassProfileView(profile="Profile 4", compass_logged_in=False, quota_key=None),  # 未登录
        ca.CompassProfileView(profile="Profile 5", compass_logged_in=True, quota_key="shop:C"),
    ]
    plan = ca.build_switch_plan("Default", views)
    names = [p.profile for p in plan]
    _ok("Default" not in names, "当前 profile 不应出现在切换计划")
    _ok("Profile 4" not in names, "未登录 profile 不应出现在切换计划")
    _ok("Profile 2" in names and "Profile 5" in names, "不同店铺 profile 应进入计划")
    b_count = sum(1 for p in plan if p.quota_key == "shop:B")
    _ok(b_count == 1, f"同店铺额度池只应保留 1 个候选，实为 {b_count}")
    # 配置顺序：Profile 5 优先
    plan2 = ca.build_switch_plan("Default", views, switch_order=["Profile 5", "Profile 2", "Profile 3"])
    _ok(plan2[0].profile == "Profile 5", f"按 switch_order 排序失败：{plan2[0].profile}")


def test_same_quota_pool():
    a = ca.CompassProfileView(profile="A", quota_key="shop:1")
    b = ca.CompassProfileView(profile="B", quota_key="shop:1")
    c = ca.CompassProfileView(profile="C", quota_key="shop:2")
    _ok(ca.same_quota_pool(a, b) is True, "同键应判为同池")
    _ok(ca.same_quota_pool(a, c) is False, "不同键不应判为同池")
    _ok(ca.same_quota_pool("shop:1", "shop:1") is True, "字符串额度键同池判定失败")
    _ok(ca.same_quota_pool(None, "shop:1") is False, "空键不应判为同池")


def test_cleanup_stale_identities():
    import json
    base = Path(tempfile.mkdtemp(prefix="juliang_cleanup_"))
    (base / "compass_identities.json").write_text(json.dumps({
        "shopA": {"ok": True, "shop_id": "1"},
        "A": {"ok": True},
        "B": {"ok": True},
    }, ensure_ascii=False), encoding="utf-8")
    (base / "login_check_shopA.json").write_text("{}", encoding="utf-8")
    (base / "login_check_default.json").write_text("{}", encoding="utf-8")
    (base / "login_check_probe.json").write_text("{}", encoding="utf-8")
    (base / "unrelated.json").write_text("{}", encoding="utf-8")

    # dry_run：只返回清单，不落盘
    res = ca.cleanup_stale_identities(dry_run=True, data_dir=base, profile_names=["shopA", "Default"])
    _ok(res.removed_identity_keys == ["A", "B"], f"身份键删除清单错误：{res.removed_identity_keys}")
    _ok(any("login_check_probe.json" in f for f in res.removed_files), "孤儿检测文件未列入清单")
    _ok(not any("login_check_shopA.json" in f for f in res.removed_files), "有效 profile 检测文件误入清单")
    _ok(not any("login_check_default.json" in f for f in res.removed_files), "Default 大小写不同的检测文件被误判为孤儿")
    _ok((base / "compass_identities.json").exists() and "A" in json.loads(
        (base / "compass_identities.json").read_text(encoding="utf-8")), "dry_run 不应落盘")

    # 真实执行：删除孤儿，保留 shopA 与无关文件
    res2 = ca.cleanup_stale_identities(dry_run=False, data_dir=base, profile_names=["shopA", "Default"])
    left = json.loads((base / "compass_identities.json").read_text(encoding="utf-8"))
    _ok(set(left.keys()) == {"shopA"}, f"清理后应只剩 shopA，实为 {list(left.keys())}")
    _ok((base / "login_check_shopA.json").exists(), "有效登录检测文件被误删")
    _ok((base / "login_check_default.json").exists(), "Default 有效登录检测文件被误删")
    _ok(not (base / "login_check_probe.json").exists(), "孤儿登录检测文件未删除")
    _ok((base / "unrelated.json").exists(), "非白名单文件不应被清理")
    _ok(res2.removed_identity_keys == ["A", "B"], "真实执行删除清单错误")
    _ok("shopA" in res2.kept_profiles, "kept_profiles 应包含 shopA")


def test_orchestration_helpers():
    all_pids = ["P1", "P2", "P3", "P4"]
    _ok(ca.products_to_process(all_pids, {"P2"}) == ["P1", "P3", "P4"],
        "已完成商品剔除错误")
    results = [
        {"product_id": "P1", "status": "done"},
        {"product_id": "P2", "status": "skipped"},
        {"product_id": "P3", "status": "failed"},
        {"product_id": "P4", "status": "done", "partial": True},
        {"product_id": "P5", "status": "no_data"},
    ]
    done = ca.collect_done_product_ids(results)
    _ok(done == {"P1"}, f"完成商品集合期望 {{P1}}，实为 {done}")
    retry = ca.collect_retry_product_ids(results)
    _ok(retry == ["P2", "P3", "P4"], f"重试商品期望 [P2,P3,P4]，实为 {retry}")
    _ok(ca.remaining_video_budget(200, 30) == 170, "全局视频预算累计错误")
    _ok(ca.remaining_video_budget(200, 250) == 0, "超出预算应归零")

    # ---- 方案C：未达目标数的商品必须带入下一个罗盘账号继续下载 ----
    # 目标 5：P1 累计 3（榜单耗尽未达标 done）、P2 累计 0（no_data）、
    #        P3 累计 5（达标）、P4 累计 2（额度跳过 partial）
    # → P1/P2/P4 全部续跑下一个账号（不再依赖 retry 口径），P3 达标出队
    nxt = ca.pending_after_round(
        ["P1", "P2", "P3", "P4"],
        {"P1": 3, "P2": 0, "P3": 5, "P4": 2},
        per_product=5, retry_ids=["P4"])
    _ok(nxt == ["P1", "P2", "P4"],
        f"未达标商品应全部续跑下一账号（期望 [P1,P2,P4]），实为 {nxt}")
    _ok("P3" not in nxt, "达标商品不得重复进入下一账号")
    # 商品不在累计映射中视为 0 → 未达标 → 继续
    nxt2 = ca.pending_after_round(["P9"], {}, per_product=3)
    _ok(nxt2 == ["P9"], f"无累计记录的商品应按 0 处理并续跑，实为 {nxt2}")
    # per_product=0（不限）：沿用 retry 口径
    nxt0 = ca.pending_after_round(["P1", "P2"], {}, per_product=0, retry_ids=["P2"])
    _ok(nxt0 == ["P2"], f"per=0 时沿用 retry 口径（期望 [P2]），实为 {nxt0}")


def test_multi_account_continuation():
    """方案C 端到端编排模拟：商品未达标 → 自动切下一个罗盘账号续跑，达标即停、不重复下载。

    - P1 目标 5；账号 A 可下 3 个、B 可下 4 个（与 A 不重叠）、C 可下 5 个。
    - 期望：A 下 3（未达标）→ 切 B 只补剩余 2 → 达标即停，C 不再使用。
    """
    target = 5
    available = {
        "A": [f"a{i}" for i in range(1, 4)],   # 3 个
        "B": [f"b{i}" for i in range(1, 5)],   # 4 个
        "C": [f"c{i}" for i in range(1, 6)],   # 5 个
    }
    pending = ["P1"]
    downloaded: list = []
    used: list = []
    for acc in ["A", "B", "C"]:
        if not pending:
            break
        used.append(acc)
        # 与 main.py 编排一致：remaining = 目标 - 已下载；worker 先剔已下载再按剩余量截断
        remaining = max(0, target - len(downloaded))
        fresh = [v for v in available[acc] if v not in downloaded]
        downloaded.extend(fresh[:remaining])
        pending = ca.pending_after_round(pending, {"P1": len(downloaded)}, target, [])

    _ok(used == ["A", "B"], f"应在 A 下 3 未达标后切 B 即达标停止（实为 {used}）")
    _ok(len(downloaded) == 5, f"跨账号累计应达 5，实为 {len(downloaded)}")
    _ok(len(set(downloaded)) == 5, f"跨账号不得重复下载同一视频，实为 {downloaded}")
    _ok(pending == [], "达标后不应再有待处理商品")

    # 额度提前耗尽：A 只能下 2 个就耗尽 → 仍应切 B 补足剩余 3（不重复）
    pending = ["P1"]
    downloaded2: list = []
    used2: list = []
    quota = {"A": 2, "B": 99}
    for acc in ["A", "B"]:
        if not pending:
            break
        used2.append(acc)
        remaining = max(0, target - len(downloaded2))
        fresh = [v for v in available[acc] if v not in downloaded2]
        downloaded2.extend(fresh[:min(remaining, quota[acc])])
        pending = ca.pending_after_round(pending, {"P1": len(downloaded2)}, target, [])

    _ok(used2 == ["A", "B"], f"额度耗尽后应切换 B 续跑（实为 {used2}）")
    _ok(len(downloaded2) == 5 and len(set(downloaded2)) == 5,
        f"额度耗尽续跑后应无重复且达 5，实为 {downloaded2}")


def main() -> int:
    test_parse_preview_remaining()
    test_build_profile_views()
    test_build_switch_plan()
    test_same_quota_pool()
    test_cleanup_stale_identities()
    test_orchestration_helpers()
    test_multi_account_continuation()
    print("TEST OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as e:
        print(f"TEST FAILED: {e}")
        raise
