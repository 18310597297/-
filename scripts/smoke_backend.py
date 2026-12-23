"""后端冒烟测试（**不启动任何浏览器**）。

用法（项目根目录）：
  python -I scripts/smoke_backend.py

要点
----
- `python -I` 是隔离模式：脚本目录不会自动进 sys.path，这里手动把项目根加入。
- 必须在 import app 之前设置 JULIANG_DB 指向临时库：config/storage 在 import 时就绑定了 DB_PATH。
- 只测试「不会拉起 Chrome」的端点/逻辑：
    GET  /api/status, /api/accounts, /api/quota, /api/tasks, /api/tasks/{id}, result, videos, upload(428/501)
- `POST /api/tasks/{id}/download` 只做**参数契约**校验：后台线程 `_run_download` 被
  mock 成空实现，绝不真正启动浏览器 / 消耗罗盘额度。
- 严禁调用会启动真实浏览器的接口：
    POST /api/tasks（取数线程）、GET /api/login-check。
- 全部断言通过后打印 SMOKE OK。
"""
import os
import sys
import tempfile
from pathlib import Path

# 1) 隔离模式下把项目根加入 sys.path，并设置临时库（务必在 import app 之前）。
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp_dir = tempfile.mkdtemp(prefix="juliang_smoke_")
os.environ["JULIANG_DB"] = os.path.join(_tmp_dir, "smoke.db")
# 账号/profile（user-data-dir）指向临时目录，避免污染真实数据或桌面登录态。
os.environ["JULIANG_CHROME_UD"] = os.path.join(_tmp_dir, "chrome")
# 关闭启动自动识别（冒烟只验证契约，绝不启动后台扫描/浏览器）。
os.environ["JULIANG_AUTO_LOGIN_DETECT"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import config, storage  # noqa: E402
from app.main import app  # noqa: E402


def _ok(cond, msg):
    assert cond, msg


def main() -> int:
    # 额外自检：确认 DB 确实指向临时库，避免误写真实库。
    _ok(str(config.DB_PATH).startswith(_tmp_dir), f"DB_PATH 未指向临时库：{config.DB_PATH}")

    with TestClient(app) as client:  # with 块内触发 startup（建表）/shutdown
        # ---------- 纯 GET：不启动浏览器 ----------
        r = client.get("/api/status")
        _ok(r.status_code == 200, f"/api/status 状态码 {r.status_code}")
        js = r.json()
        _ok("driver" in js, "/api/status 缺 driver 字段")
        _ok(js["driver"] == "drissionpage", f"driver 期望 drissionpage，实为 {js.get('driver')}")
        for k in ("browser_available", "headless", "ebpid"):
            _ok(k in js, f"/api/status 缺字段 {k}")

        r = client.get("/api/accounts")
        _ok(r.status_code == 200, f"/api/accounts 状态码 {r.status_code}")
        ja = r.json()
        _ok(isinstance(ja.get("accounts"), list), "/api/accounts accounts 非列表")
        for k in ("default_account", "port", "user_data", "note"):
            _ok(k in ja, f"/api/accounts 顶层缺字段 {k}")
        _ok(ja["port"] == config.CHROME_PORT, "/api/accounts port 与配置不符")

        r = client.get("/api/quota")
        _ok(r.status_code == 200, f"/api/quota 状态码 {r.status_code}")
        jq = r.json()
        for k in ("login_name", "remaining", "history", "daily_limit", "note"):
            _ok(k in jq, f"/api/quota 缺字段 {k}")
        _ok(isinstance(jq["history"], list), "/api/quota history 非列表")
        # 新契约：以 profile 为主体的 accounts[] 与按额度键聚合的 pools[]
        _ok(isinstance(jq.get("accounts"), list), "/api/quota 缺 accounts[]")
        _ok(isinstance(jq.get("pools"), list), "/api/quota 缺 pools[]")
        for a in jq["accounts"]:
            for k in ("profile", "compass_logged_in", "quota_key", "preview_remaining",
                      "detail_remaining", "switchable"):
                _ok(k in a, f"/api/quota accounts[] 缺字段 {k}")
        for p in jq["pools"]:
            for k in ("quota_key", "profiles", "preview_remaining", "detail_remaining"):
                _ok(k in p, f"/api/quota pools[] 缺字段 {k}")

        r = client.get("/api/tasks")
        _ok(r.status_code == 200, f"/api/tasks 状态码 {r.status_code}")
        _ok(isinstance(r.json(), list), "/api/tasks 应返回列表")

        # ---------- GET /api/login-detect/auto（自动识别状态契约，不启动扫描） ----------
        r = client.get("/api/login-detect/auto")
        _ok(r.status_code == 200, f"/api/login-detect/auto 状态码 {r.status_code}")
        jl = r.json()
        for k in ("enabled", "state", "reason", "attempts", "next_at",
                  "last_run_at", "last_result_at"):
            _ok(k in jl, f"/api/login-detect/auto 缺字段 {k}")
        _ok(isinstance(jl["enabled"], bool), "auto.enabled 应为布尔")
        _ok(jl["state"] in ("disabled", "waiting", "delayed", "running", "done", "exhausted"),
            f"auto.state 非法值 {jl.get('state')}")
        _ok(isinstance(jl["attempts"], int), "auto.attempts 应为整数")
        _ok(isinstance(jl["reason"], str), "auto.reason 应为字符串")
        # 冒烟环境已关闭自动识别：应处于 disabled 或未被触发
        _ok(jl["state"] in ("disabled", "waiting"), f"关闭自动识别后 state 应为 disabled，实为 {jl['state']}")

        # ---------- POST /api/profiles/scan：trigger 透传 + 自动/手动互斥（不启动浏览器） ----------
        from unittest import mock

        from app import login_detect as _ld
        from app import profile_scan as _ps

        _calls = {}

        def _fake_start(names=None, capture=False, on_done=None, trigger="manual"):
            _calls["trigger"] = trigger
            if on_done:
                on_done()  # 模拟扫描结束释放浏览器锁
            return {"ok": True, "profiles": ["Default"], "trigger": trigger}

        with mock.patch.object(_ps, "start_scan", _fake_start):
            r = client.post("/api/profiles/scan", json={})
            _ok(r.status_code == 200, f"手动扫描（mock）状态码 {r.status_code}")
            _ok(_calls.get("trigger") == "manual", "手动扫描应透传 trigger=manual")
            _ok(r.json().get("trigger") == "manual", "扫描响应应带 trigger 字段")

        # 自动识别进行中 → 手动扫描 409「识别进行中」（互斥）
        with mock.patch.object(_ld, "is_running", lambda: True):
            r = client.post("/api/profiles/scan", json={})
            _ok(r.status_code == 409, f"自动识别中手动扫描应 409，实为 {r.status_code}")
            _ok("识别进行中" in (r.json().get("detail") or ""), "409 应提示「识别进行中」")

        # ---------- 单 Chrome 多 profile：验证 chrome_profiles 读 Local State ----------
        from app import chrome_profiles as profiles
        # 空 user-data 下列 profile 应为空且有默认兜底逻辑
        profs = profiles.list_profiles()
        _ok(isinstance(profs, list), "list_profiles 应返回列表")
        # forget_profile 对不存在的 profile 应安全无副作用
        profiles.forget_profile("not_exist_profile")
        # 造一个假 Local State 验证「获取账号」能从 info_cache 读出
        import json as _json
        ud = profiles.user_data_dir(); ud.mkdir(parents=True, exist_ok=True)
        (ud / "Local State").write_text(_json.dumps({"profile": {"info_cache": {
            "Default": {"name": "rui", "user_name": "a@b.com"},
            "Profile 2": {"name": "用户1"}}}, "last_used": "Default"}), encoding="utf-8")
        got = {p["name"]: p for p in profiles.list_profiles()}
        _ok("Default" in got and "Profile 2" in got, "从 Local State 读取 profile 失败")
        _ok(got["Default"]["user_name"] == "a@b.com", "profile user_name 解析错误")
        _ok(got["Default"]["display_name"] == "rui", "profile display_name 解析错误")
        # 删除登记
        profiles.forget_profile("Profile 2")
        _ok("Profile 2" not in {p["name"] for p in profiles.list_profiles()}, "forget_profile 未移除登记")
        names = {a["account"] for a in client.get("/api/accounts").json()["accounts"]}
        _ok("smokeA" not in names, "smokeA 删除后仍在列表")

        # ---------- 造数据（直接走 storage，绕过浏览器线程） ----------
        tid = "smoketest0001"
        biz_date = "2025-01-02"
        storage.create_task(tid, biz_date)
        storage.replace_products(tid, [
            {"product_id": "P001", "product_name": "商品一", "account": "账号A",
             "advertiser_id": "ADV1", "orders": 5, "cost": 12.5, "gmv": 99.0},
            {"product_id": "P002", "product_name": "商品二", "account": "账号B",
             "advertiser_id": "ADV2", "orders": 3, "cost": 8.0, "gmv": 45.0},
        ])
        # P001：2 个视频；P002：1 个视频
        storage.upsert_download(tid, "P001", status="done", mode="video",
                                file_path="files/x/P001/v1.mp4", file_size=200,
                                message="已下 2 个视频", video_count=2, video_bytes=200, quota_last=198)
        storage.upsert_download(tid, "P002", status="done", mode="video",
                                file_path="files/x/P002/v3.mp4", file_size=100,
                                message="已下 1 个视频", video_count=1, video_bytes=100, quota_last=197)
        storage.replace_videos(tid, [
            {"product_id": "P001", "video_id": "v1", "author": "作者A", "file": "files/x/P001/v1.mp4",
             "size": 120, "remaining_after": 199, "watch_cnt": 1000, "duration": 15},
            {"product_id": "P001", "video_id": "v2", "author": "作者B", "file": "files/x/P001/v2.mp4",
             "size": 80, "remaining_after": 198, "watch_cnt": 900, "duration": 20},
            {"product_id": "P002", "video_id": "v3", "author": "作者C", "file": "files/x/P002/v3.mp4",
             "size": 100, "remaining_after": 197, "watch_cnt": 500, "duration": 12},
        ])
        # 前一日出单，用于验证日环比 prev_orders / orders_dod
        storage.upsert_daily("2025-01-01", "P001", orders=2, cost=5.0, gmv=30.0)

        # 商品卡指标：验证 compass_cards 落表 + /result 透出 + 重跑幂等
        card_item = {"product_name": "商品一", "detail_url": "https://x/p/P001",
                     "metrics": {"pay_cnt": 7, "pay_amt": 123.45, "pay_ucnt": 6,
                                 "product_show_ucnt": 1000, "product_click_ucnt": 88,
                                 "product_click_ucnt_rate": 8.8},
                     "ratios": {}}
        storage.upsert_compass_card(tid, "P001", card_item, file_path="data/compass/x/P001.json")
        storage.upsert_compass_card(tid, "P001", card_item)  # 重跑一次验证幂等
        cards = storage.list_compass_cards(tid)
        _ok(len(cards) == 1, f"compass_cards 期望 1 行，实为 {len(cards)}")
        _ok(cards[0]["pay_cnt"] == 7 and abs((cards[0]["pay_amt"] or 0) - 123.45) < 1e-6,
            "compass_cards 指标落库错误")

        # ---------- GET /api/tasks/{id} ----------
        r = client.get(f"/api/tasks/{tid}")
        _ok(r.status_code == 200, f"/api/tasks/{{id}} 状态码 {r.status_code}")
        jt = r.json()
        for k in ("task", "products", "downloads", "job"):
            _ok(k in jt, f"/api/tasks/{{id}} 缺字段 {k}")
        _ok(jt["task"]["id"] == tid, "task.id 不匹配")
        _ok(len(jt["products"]) == 2, f"products 期望 2，实为 {len(jt['products'])}")

        # ---------- GET /api/tasks/{id}/result ----------
        r = client.get(f"/api/tasks/{tid}/result")
        _ok(r.status_code == 200, f"/result 状态码 {r.status_code}")
        jr = r.json()
        for k in ("task", "rows", "quota"):
            _ok(k in jr, f"/result 缺字段 {k}")
        _ok(len(jr["rows"]) == 2, f"/result rows 期望 2，实为 {len(jr['rows'])}")
        rows = {row["product_id"]: row for row in jr["rows"]}
        r1 = rows["P001"]
        _ok(r1["video_count"] == 2, f"P001 video_count 期望 2，实为 {r1.get('video_count')}")
        _ok(r1["video_bytes"] == 200, f"P001 video_bytes 期望 200，实为 {r1.get('video_bytes')}")
        _ok(r1["quota_last"] == 198, f"P001 quota_last 期望 198，实为 {r1.get('quota_last')}")
        _ok(len(r1["videos"]) == 2, f"P001 videos 期望 2，实为 {len(r1.get('videos') or [])}")
        v0 = r1["videos"][0]
        for k in ("video_id", "author", "size", "watch_cnt", "duration", "remaining_after"):
            _ok(k in v0, f"P001 videos[0] 缺字段 {k}")
        _ok(v0["video_id"] == "v1" and v0["size"] == 120, "P001 首个视频映射错误")
        _ok(r1["prev_orders"] == 2, f"P001 prev_orders 期望 2，实为 {r1.get('prev_orders')}")
        _ok(r1["orders_dod"] == 3, f"P001 orders_dod 期望 5-2=3，实为 {r1.get('orders_dod')}")
        # compass 字段：P001 有商品卡，P002 无
        _ok(r1.get("compass") and r1["compass"]["pay_cnt"] == 7,
            f"P001 compass 未透出，实为 {r1.get('compass')}")
        _ok(rows["P002"].get("compass") is None, "P002 compass 应为 None")
        r2 = rows["P002"]
        _ok(r2["video_count"] == 1, f"P002 video_count 期望 1，实为 {r2.get('video_count')}")
        _ok(r2["prev_orders"] == 0, f"P002 prev_orders 期望 0，实为 {r2.get('prev_orders')}")
        # 下载闭环字段契约（老库无新列时安全回退）
        for k in ("download_status", "target_videos", "expected_videos",
                  "downloaded_videos", "missing_videos", "download_source",
                  "download_date_from", "download_date_to", "legacy_status"):
            _ok(k in r2, f"/result 缺下载闭环字段 {k}")
        _ok(r2["downloaded_videos"] == 1, f"P002 downloaded_videos 回退为视频数 1，实为 {r2.get('downloaded_videos')}")

        # ---------- GET /api/tasks/{id}/videos ----------
        r = client.get(f"/api/tasks/{tid}/videos")
        _ok(r.status_code == 200, f"/videos 状态码 {r.status_code}")
        jv = r.json()
        _ok(isinstance(jv.get("videos"), list), "/videos videos 非列表")
        _ok(len(jv["videos"]) == 3, f"/videos 期望 3，实为 {len(jv['videos'])}")
        _ok({v["video_id"] for v in jv["videos"]} == {"v1", "v2", "v3"}, "/videos video_id 集合不符")

        # ---------- POST /api/tasks/{id}/compass（会起浏览器：只验未知任务 404） ----------
        _ok(client.post("/api/tasks/nope/compass", json={}).status_code == 404,
            "未知任务 compass 应 404")

        # ---------- POST /api/tasks/{id}/download 参数契约（替换后台线程，不启动浏览器） ----------
        import datetime as _dt
        from unittest import mock

        from app import main as _main

        with mock.patch.object(_main, "_run_download", lambda *a, **k: None), \
                mock.patch("app.chrome_profiles.list_profiles",
                           return_value=[{"name": "Default"}]), \
                mock.patch("app.chrome_profiles.profile_exists", return_value=True):
            # 未传任何参数 → 默认昨天单日、全部商品
            r = client.post(f"/api/tasks/{tid}/download", json={})
            _ok(r.status_code == 200, f"download 默认参数状态码 {r.status_code}")
            jd = r.json()
            yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
            _ok(jd.get("begin") == yesterday and jd.get("end") == yesterday,
                f"download 默认日期应为昨天单日，实为 {jd.get('begin')}~{jd.get('end')}")
            dr = jd.get("download_range") or {}
            _ok(dr.get("date_type") == 1, "download_range.date_type 单日应为 1")
            _ok(dr.get("product_ids") == ["P001", "P002"],
                f"未传 product_ids 应为任务全部商品，实为 {dr.get('product_ids')}")
            for k in ("per_product", "source", "category_path"):
                _ok(k in dr, f"download_range 缺字段 {k}")
            job = _main._get_job(tid) or {}
            _ok((job.get("download_range") or {}).get("date_from") == yesterday,
                "job.download_range 未写入默认日期")
            _main._set_job(tid, running=False)  # 后台线程被 mock，手动结束运行态

            # 选中商品 + 每商品目标数 + 日期
            body = {"product_ids": ["P002"], "per_product": 2,
                    "date_from": "2025-01-01", "date_to": "2025-01-05"}
            r = client.post(f"/api/tasks/{tid}/download", json=body)
            _ok(r.status_code == 200, f"download 完整参数状态码 {r.status_code}")
            jd2 = r.json()
            dr2 = jd2.get("download_range") or {}
            _ok(jd2.get("product_ids") == ["P002"], "product_ids 过滤后只含选中商品")
            _ok(jd2.get("begin") == "2025-01-01" and jd2.get("end") == "2025-01-05",
                "显式日期范围未生效")
            _ok(dr2.get("date_type") == 21, "区间 date_type 应为 21")
            _ok(dr2.get("category_path") == ["服饰内衣", "服装", "全部"],
                "download_range 类目必须固定为服饰内衣/服装/全部")
            _ok(dr2.get("source") == "rank", "download_range 来源应为 rank")
            _main._set_job(tid, running=False)

            # 选中不存在的商品 → 400
            r = client.post(f"/api/tasks/{tid}/download", json={"product_ids": ["NOPE"]})
            _ok(r.status_code == 400, "选中商品不在任务中应 400")
            # 非法 per_product / 日期 → 400
            _ok(client.post(f"/api/tasks/{tid}/download",
                            json={"per_product": 101}).status_code == 400,
                "per_product 越界应 400")
            _ok(client.post(f"/api/tasks/{tid}/download",
                            json={"date_from": "2025-02-01", "date_to": "2025-01-01"}).status_code == 400,
                "date_from 晚于 date_to 应 400")

        # ---------- POST /api/tasks/{id}/upload（受控小范围；以下均不启动浏览器） ----------
        # 真实提交未确认 → 428（dry_run=false 且 confirmed=false）
        r = client.post(f"/api/tasks/{tid}/upload", json={"dry_run": False, "confirmed": False})
        _ok(r.status_code == 428, f"upload 未确认真实提交期望 428，实为 {r.status_code}")
        # limit 超范围 → 400（硬上限 QC_UPLOAD_MAX ≤100，在打开浏览器之前拦截）
        r = client.post(f"/api/tasks/{tid}/upload", json={"confirmed": True, "dry_run": True, "limit": 101})
        _ok(r.status_code == 400, f"upload limit>JULIANG_QC_UPLOAD_MAX 期望 400，实为 {r.status_code}")
        ju = client.post(f"/api/tasks/{tid}/upload", json={"confirmed": True, "limit": 101}).json()
        _ok("limit" in ju.get("detail", ""), "limit 400 应说明范围")

        # 未知任务：result / upload 均 404
        _ok(client.get("/api/tasks/nope/result").status_code == 404, "未知任务 result 应 404")
        _ok(client.post("/api/tasks/nope/upload", json={"confirmed": True, "dry_run": False}).status_code == 404,
            "未知任务 upload 应 404")

        # ---------- GET /api/tasks/{id}/switches（新增：切换事件，重启后仍可查） ----------
        r = client.get(f"/api/tasks/{tid}/switches")
        _ok(r.status_code == 200, f"/switches 状态码 {r.status_code}")
        js_sw = r.json()
        _ok(isinstance(js_sw.get("switches"), list), "/switches 应返回 switches 列表")

        # ---------- POST /api/identities/cleanup（dry_run，临时身份文件，绝不动真实 data/） ----------
        import json as _json2
        _orig_data_dir = config.DATA_DIR
        _tmp_data = Path(_tmp_dir) / "cleanup_data"
        _tmp_data.mkdir(parents=True, exist_ok=True)
        (_tmp_data / "compass_identities.json").write_text(_json2.dumps({
            "Default": {"ok": True, "shop_id": "1"},
            "ghostA": {"ok": True},
        }, ensure_ascii=False), encoding="utf-8")
        (_tmp_data / "login_check_ghostA.json").write_text("{}", encoding="utf-8")
        try:
            config.DATA_DIR = _tmp_data  # 让清理接口指向临时目录
            r = client.post("/api/identities/cleanup", json={"dry_run": True})
            _ok(r.status_code == 200, f"/api/identities/cleanup 状态码 {r.status_code}")
            jc = r.json()
            _ok(jc.get("ok") is True and jc.get("dry_run") is True, "清理接口 dry_run 标志错误")
            _ok("ghostA" in jc.get("removed_identity_keys", []), "清理未列出孤儿身份键 ghostA")
            _ok(any("login_check_ghostA.json" in f for f in jc.get("removed_files", [])),
                "清理未列出孤儿检测文件")
            _ok("Default" not in jc.get("removed_identity_keys", []), "清理误删在用身份 Default")
            _ok((_tmp_data / "compass_identities.json").exists(), "dry_run 不应落盘")
        finally:
            config.DATA_DIR = _orig_data_dir

    # ---------- plans 表 + 计划明细往返（临时 task_id，finally 清理） ----------
    with storage.conn() as _c:
        _ok(_c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plans'"
        ).fetchone() is not None, "init_db 后 plans 表不存在")
    _ptid = "smokeplans0001"
    try:
        storage.replace_plans(_ptid, [
            {"ad_id": "AD_SMOKE", "product_id": "P_SMOKE", "advertiser_id": "ADV_SMOKE",
             "net_orders": 6, "orders": 8, "goods_len": 2, "cost": 33.3},
        ])
        _pr = storage.list_plans(_ptid)
        _ok(len(_pr) == 1, f"plans 期望 1 行，实为 {len(_pr)}")
        _ok(_pr[0]["ad_id"] == "AD_SMOKE" and _pr[0]["product_id"] == "P_SMOKE"
            and _pr[0]["net_orders"] == 6 and _pr[0]["goods_len"] == 2,
            "plans 字段往返错误")
    finally:
        with storage.conn() as _c:
            _c.execute("DELETE FROM plans WHERE task_id=?", (_ptid,))

    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as e:
        print(f"SMOKE FAILED: {e}")
        raise
