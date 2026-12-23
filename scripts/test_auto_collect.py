"""启动自动采集 纯逻辑测试（不启动任何浏览器）。

用法（项目根目录）：
  python -I scripts/test_auto_collect.py
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = tempfile.mkdtemp(prefix="juliang_auto_")
os.environ["JULIANG_DB"] = os.path.join(_tmp, "test.db")
os.environ.setdefault("JULIANG_CHROME_UD", os.path.join(_tmp, "chrome"))
os.environ["JULIANG_STARTUP_QUOTA_SCAN"] = "0"

from app import auto_collect as ac  # noqa: E402
from app import chrome_profiles, storage  # noqa: E402
from app.browser import compass_identity  # noqa: E402


def _ok(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _install_fakes():
    rows = [
        {"name": "Default", "display_name": "店铺A"},
        {"name": "Profile 2", "display_name": "用户1"},
    ]
    identities = {
        "Default": {"ok": True, "shop_id": "111", "shop_name": "店铺A"},
    }
    preview = {"shop:111": {"remaining": 150, "observed_at": 999, "note": "source=page"}}

    def fake_many(keys, kind="preview"):
        src = preview
        keys = {str(k) for k in (keys or [])}
        return {k: v for k, v in src.items() if k in keys}

    chrome_profiles.list_profiles = lambda: rows
    chrome_profiles.has_login_cookie = lambda name: name == "Default"
    compass_identity.load_map = lambda: identities
    storage.latest_quota_many = fake_many
    storage.latest_quota_meta = lambda key, kind="preview": None


def test_snapshot_merge():
    _install_fakes()
    snap = ac.snapshot()

    _ok(isinstance(snap.get("generated_at"), int), "generated_at 应为 int")
    _ok(len(snap["profiles"]) == 2, "profiles 数量应为 2")
    _ok(len(snap["pools"]) == 1, "pools 数量应为 1")
    _ok(snap["counts"] == {"profiles": 2, "pools": 1},
        "counts 应为 {profiles:2,pools:1}，实际 %r" % (snap["counts"],))

    by = {p["profile"]: p for p in snap["profiles"]}
    d = by["Default"]
    _ok(d["display_name"] == "店铺A", "Default display_name 错误")
    _ok(d["has_login"] is True, "Default 应已登录")
    _ok(d["shop_id"] == "111" and d["shop_name"] == "店铺A", "Default 店铺信息错误")
    _ok(d["preview_remaining"] == 150, "Default 额度合并错误")
    _ok(d["observed_at"] == 999, "Default 观测时间应取最近一次")
    _ok(d["source"] == "page", "Default 来源应为 page")

    p2 = by["Profile 2"]
    _ok(p2["has_login"] is False, "Profile 2 不应登录")
    _ok(p2["shop_id"] is None and p2["shop_name"] is None, "无身份 profile 店铺应为空")
    _ok(p2["preview_remaining"] is None,
        "无身份 profile 不应有额度")
    _ok(p2["observed_at"] is None and p2["source"] == "", "无身份 profile 无观测时间/来源")

    pool = snap["pools"][0]
    _ok(pool["quota_key"] == "shop:111", "pool quota_key 错误")
    _ok(pool["shop_id"] == "111" and pool["shop_name"] == "店铺A", "pool 店铺信息错误")
    _ok(pool["profiles"] == ["Default"], "pool profiles 错误：%r" % (pool["profiles"],))
    _ok(pool["preview_remaining"] == 150,
        "pool 额度合并错误")
    _ok(pool["last_observed_at"] == 999, "pool last_observed_at 错误")
    _ok(pool["source"] == "page", "pool source 错误")


def test_probe_disabled():
    os.environ["JULIANG_STARTUP_QUOTA_SCAN"] = "0"
    res = ac.start_background_probe()
    _ok(res == {"ok": True, "started": False, "reason": "disabled"},
        "开关关闭时应返回 disabled，实际 %r" % (res,))
    _ok(ac._probe_thread is None, "开关关闭时不应启动线程")
    st = ac.probe_status()
    _ok(st["running"] is False and st["total"] == 0, "关闭状态下 status 不应运行")


def main():
    test_snapshot_merge()
    test_probe_disabled()
    print("TEST OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as e:
        print("TEST FAILED: %s" % e)
        raise
