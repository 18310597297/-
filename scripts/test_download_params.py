"""下载日期范围/每商品数量参数校验 + 按账号统计接口。

不启动浏览器：TestClient 直接打接口，后台下载线程被替换为空实现。
运行：python -I scripts/test_download_params.py
"""
from __future__ import annotations

import os
import sys

# -I 隔离模式下脚本目录不入 sys.path，显式加入项目根。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from unittest import mock

from fastapi.testclient import TestClient

from app import main, storage


def run() -> None:
    storage.init_db()
    tid = f"test_dlparam_{os.getpid()}"
    storage.create_task(tid, "2026-12-10")
    client = TestClient(main.app)
    tests = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            raise AssertionError(msg)
        tests.append(msg)

    try:
        # 运维健康检查：轻量返回 DB/磁盘/活跃任务/运行时长
        rh = client.get("/api/health")
        check(rh.status_code == 200, "/api/health 返回 200")
        hb = rh.json()
        check(hb.get("ok") is True and hb.get("db") == "ok", "health DB 检查通过")
        check("disk_free_mb" in hb and "active_jobs" in hb and "uptime_seconds" in hb,
              "health 含磁盘/活跃任务/运行时长字段")
        check(str(hb.get("log_file") or "").endswith("app.log"), "health 返回日志文件路径")

        with mock.patch.object(main, "_run_download", lambda *a, **k: None), \
                mock.patch("app.chrome_profiles.list_profiles",
                           return_value=[{"name": "Default"}]), \
                mock.patch("app.chrome_profiles.profile_exists", return_value=True):
            # 非法日期格式
            r = client.post(f"/api/tasks/{tid}/download", json={"date_from": "2026/12/01"})
            check(r.status_code == 400, "非法 date_from 返回 400")
            r = client.post(f"/api/tasks/{tid}/download", json={"date_to": "bad"})
            check(r.status_code == 400, "非法 date_to 返回 400")
            # date_from > date_to
            r = client.post(f"/api/tasks/{tid}/download",
                            json={"date_from": "2026-12-10", "date_to": "2026-12-01"})
            check(r.status_code == 400, "date_from > date_to 返回 400")
            # per_product 越界
            r = client.post(f"/api/tasks/{tid}/download", json={"per_product": 101})
            check(r.status_code == 400, "per_product 越界返回 400")
            r = client.post(f"/api/tasks/{tid}/download", json={"per_product": -1})
            check(r.status_code == 400, "per_product 负数返回 400")

            # 合法：显式范围 + 数量
            r = client.post(f"/api/tasks/{tid}/download",
                            json={"date_from": "2026-12-01", "date_to": "2026-12-05",
                                  "per_product": 5})
            check(r.status_code == 200, "合法参数返回 200")
            body = r.json()
            check(body.get("begin") == "2026-12-01", "返回 begin 正确")
            check(body.get("end") == "2026-12-05", "返回 end 正确")
            check(body.get("per_product") == 5, "返回 per_product 正确")
            job = main._get_job(tid) or {}
            _dr = job.get("download_range") or {}
            check(_dr.get("begin") == "2026-12-01" and _dr.get("end") == "2026-12-05"
                  and _dr.get("per_product") == 5,
                  "job.download_range 写入正确")
            check(_dr.get("date_type") == 21, "区间 date_type=21")
            main._set_job(tid, running=False)  # 模拟后台线程已结束，便于下一次调用

            # 合法：仅 per_product=0（不限）
            r = client.post(f"/api/tasks/{tid}/download", json={"per_product": 0})
            check(r.status_code == 200, "per_product=0 返回 200")

        # ---- stats_by_account 往返（临时 task_id，先插假数据后清理）----
        storage.upsert_download(tid, "p1", status="done", account="A", shop_id="s1",
                                file_size=100)
        storage.upsert_download(tid, "p2", status="failed", account="A", shop_id="s1")
        storage.upsert_download(tid, "p3", status="done", account="", shop_id="")
        storage.replace_videos(tid, [
            {"product_id": "p1", "video_id": "v1", "file": "x", "size": 10,
             "account": "A", "shop_id": "s1"},
            {"product_id": "p1", "video_id": "v2", "file": "y", "size": 20,
             "account": "A", "shop_id": "s1"},
            {"product_id": "p3", "video_id": "v3", "file": "z", "size": 5},
        ])

        direct = {a["account"]: a for a in storage.stats_by_account(tid)}
        check("A" in direct and "" in direct, "stats 含账号 A 与空账号")
        check(direct["A"]["videos"] == 2, "A videos=2")
        check(direct["A"]["bytes"] == 30, "A bytes=30")
        check(direct["A"]["products"] == 2, "A products=2")
        check(direct["A"]["done_downloads"] == 1, "A done_downloads=1")
        check(direct["A"]["failed_downloads"] == 1, "A failed_downloads=1")
        check(direct[""]["videos"] == 1, "空账号 videos=1")
        check(direct[""]["done_downloads"] == 1, "空账号 done_downloads=1")
        check(direct[""]["products"] == 1, "空账号 products=1")

        r = client.get(f"/api/tasks/{tid}/stats/by-account")
        check(r.status_code == 200, "stats 接口返回 200")
        payload = r.json()
        check(payload.get("task_id") == tid, "stats 接口 task_id 正确")
        api_accs = {a["account"]: a for a in payload.get("accounts", [])}
        check(api_accs["A"]["bytes"] == 30, "stats 接口 A bytes=30")
    finally:
        storage.delete_task(tid)
        with main._JOBS_LOCK:
            main._JOBS.pop(tid, None)

    print(f"TEST OK ({len(tests)} assertions)")


if __name__ == "__main__":
    run()
