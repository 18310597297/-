"""商品全流程前端数据回归：每个商品ID一条、覆盖四阶段、包含全部视频与预览 URL。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="pflows_")
os.environ["JULIANG_DB"] = os.path.join(TMP, "pflows.db")
os.environ["JULIANG_CHROME_UD"] = os.path.join(TMP, "chrome")
os.environ["JULIANG_AUTO_LOGIN_DETECT"] = "0"

from app import storage  # noqa: E402
from app import main as M  # noqa: E402

PASS = []


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    PASS.append(msg)


def run():
    storage.init_db()
    tid = "flow_test"
    storage.create_task(tid, "2026-12-21")
    storage.replace_products(tid, [
        {"product_id": "P1", "product_name": "商品一", "account": "accA",
         "advertiser_id": "A", "advertiser_name": "户A", "orders": 3, "cost": 10, "gmv": 20},
        {"product_id": "P1", "product_name": "商品一", "account": "accB",
         "advertiser_id": "B", "advertiser_name": "户B", "orders": 1, "cost": 5, "gmv": 10},
        {"product_id": "P2", "product_name": "商品二", "account": "accA",
         "advertiser_id": "A", "advertiser_name": "户A", "orders": 0, "cost": 2, "gmv": 0},
    ])
    storage.replace_plans(tid, [
        {"advertiser_id": "A", "advertiser_name": "户A", "ad_id": "adA", "ad_name": "计划A",
         "product_id": "P1", "product_name": "商品一", "orders": 3, "cost": 10, "gmv": 20},
        {"advertiser_id": "B", "advertiser_name": "户B", "ad_id": "adB", "ad_name": "计划B",
         "product_id": "P1", "product_name": "商品一", "orders": 1, "cost": 5, "gmv": 10},
        {"advertiser_id": "A", "advertiser_name": "户A", "ad_id": "adA2", "ad_name": "计划A2",
         "product_id": "P2", "product_name": "商品二", "orders": 0, "cost": 2, "gmv": 0},
    ])
    f1 = os.path.join(TMP, "v1.mp4")
    f2 = os.path.join(TMP, "v2.mp4")
    for f in (f1, f2):
        with open(f, "wb") as fp:
            fp.write(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
    storage.replace_videos(tid, [
        {"product_id": "P1", "video_id": "v1", "author": "作者1", "file": f1, "size": 80,
         "duration": 12, "watch_cnt": 5, "advertiser_id": "A", "advertiser_name": "户A", "account": "accA"},
        {"product_id": "P1", "video_id": "v2", "author": "作者2", "file": f2, "size": 90,
         "duration": 15, "watch_cnt": 6, "advertiser_id": "B", "advertiser_name": "户B", "account": "accB"},
    ])
    storage.upsert_download(tid, "P1", download_status="complete", expected_videos=2,
                            downloaded_videos=2, missing_videos=0, message="ok",
                            issues_json=json.dumps([{
                                "video_id": "v9", "author": "作者9", "video_fp": "fp_unsup",
                                "status": "unsupported",
                                "message": "平台未提供可下载地址（play_url='aigc'）",
                            }], ensure_ascii=False))
    storage.upsert_download(tid, "P2", download_status="no_data", expected_videos=0,
                            downloaded_videos=0, missing_videos=0, message="短视频榜无数据")
    storage.record_uploaded_material(tid, "P1", f1, name="v1.mp4", video_id="v1",
                                     advertiser_id="A", status="uploaded", ad_id="adA")
    # 模拟千川未搜索到计划的上传结果（无 video_id/file），前端必须能追溯
    M._set_job(tid, upload={"results": [{
        "product_id": "P2", "advertiser_id": "A", "ad_id": "", "video_id": "", "file": "",
        "status": "failed", "message": "未找到该商品在该子账号下的计划",
    }], "message": ""})
    try:
        res = M._build_product_flows(tid)
        check(res["product_count"] == 2, "应包含取数里全部商品ID（P1 + 0视频的 P2）")
        by_pid = {p["product_id"]: p for p in res["products"]}
        check(set(by_pid) == {"P1", "P2"}, f"商品集合错误：{set(by_pid)}")
        p1, p2 = by_pid["P1"], by_pid["P2"]
        check({a["advertiser_id"] for a in p1["accounts"]} == {"A", "B"},
              "同商品多子账号应全部列出")
        check(p1["fetch"]["orders"] == 4 and p1["fetch"]["plan_count"] == 2,
              "取数订单/计划聚合错误")
        check(len(p1["videos"]) == 2, "必须返回该商品全部视频")
        check({v["id"] for v in p1["videos"]} == {v["id"] for v in storage.list_videos(tid)},
              "视频记录应与 videos 表一致")
        check(all(v["preview_url"].startswith(f"/api/tasks/{tid}/videos/record/")
                  and v["file_exists"] for v in p1["videos"]),
              "每个视频必须带可播放的预览 URL 且文件存在")
        check(p1["stages"] == {"fetch": "done", "compass": "empty",
                               "download": "complete", "upload": "partial"},
              f"P1 全流程阶段错误：{p1['stages']}")
        check(p1["upload"]["uploaded"] == 1 and p1["upload"]["pending"] == 1,
              "P1 回传应按视频统计已传/待传")
        check(p2["download"]["status"] == "no_data" and p2["videos"] == [],
              "无视频商品也必须出现在全流程中")
        check(p2["download"]["not_found"] is True and p1["download"]["not_found"] is False,
              "未搜索到视频的商品应明确标记 not_found 供前端展示")
        check(p2["upload"]["issues_count"] == 1
              and p2["upload"]["issues"][0]["message"] == "未找到该商品在该子账号下的计划",
              "未搜索到计划的上传失败记录必须透出给前端追溯")
        check(p2["fetch"]["plan_count"] == 1, "P2 计划也应计入")

        # 状态机制：已进入 videos 表的视频标记为已下载成功（后续不再重复处理）
        check(all(v.get("download_status") == "downloaded" for v in p1["videos"]),
              "视频应带 download_status=downloaded 供前端展示已下载状态")

        # 下载异常/不支持项：结构化透出前端，并在下次下载作为终态跳过（不再耗额度）
        check(p1["download"]["issues_count"] == 1
              and p1["download"]["issues"][0]["status"] == "unsupported",
              "平台不支持下载（如 play_url=aigc）应进入 download.issues 供前端展示")
        skip_map = M._existing_video_skip_map(tid)
        check("P1" in skip_map and "fp_unsup" in (skip_map["P1"].get("unsupported_fps") or set()),
              f"终态不支持视频指纹应进入跳过映射：{skip_map}")
        check("v1" in (skip_map.get("A|P1", {}).get("video_ids") or set())
              or "v1" in (skip_map.get("A|P1", {}).get("video_ids") or []),
              "已成功视频应进入跳过映射")

        # 子账号视图也要包含 0 视频商品
        advs = M._advertiser_summary(tid, None)
        a_row = next(x for x in advs if x["advertiser_id"] == "A")
        check({p["product_id"] for p in a_row["products"]} == {"P1", "P2"},
              "子账号视图应包含该子账号的全部商品（含0视频商品）")

        # ---- 上传状态机：rejected_spec 可重试更新；成功态为终态不降级/不再处理 ----
        storage.record_uploaded_material(
            tid, "P1", f2, name="v2.mp4", video_id="v2", advertiser_id="B",
            status="rejected_spec", message="平台拒绝该素材（不符合规范）", ad_id="adB")
        check(storage.material_exists_for_plan("adB", "v2") is False,
              "rejected_spec 不应视为已成功（允许修复后重试）")
        r_rej = M._build_product_flows(tid)
        p1_rej = next(p for p in r_rej["products"] if p["product_id"] == "P1")
        v2_rej = next(v for v in p1_rej["videos"] if v["video_id"] == "v2")
        check(v2_rej["upload_status"] == "rejected_spec",
              f"视频应展示规格不符状态，实际 {v2_rej['upload_status']}")
        check(p1_rej["upload"]["rejected_spec"] == 1, "回传统计应单独返回规格不符数量")
        rej_issue = next((i for i in p1_rej["upload"]["issues"]
                          if i["status"] == "rejected_spec"), None)
        check(rej_issue is not None and rej_issue["advertiser_name"] == "户B",
              f"规格不符问题应进入 issues 且补全子账号名称：{rej_issue}")

        # 服务重启（job 结果清空）后，materials 持久化状态仍要展示问题
        M._set_job(tid, upload={"results": [], "message": ""})
        r_persist = M._build_product_flows(tid)
        p1_p = next(p for p in r_persist["products"] if p["product_id"] == "P1")
        check(any(i["status"] == "rejected_spec" for i in p1_p["upload"]["issues"]),
              "服务重启后规格不符(issues)应仍可从持久化状态追溯")

        # 同计划同视频重试：rejected 更新原因（不产生重复行），成功后升级为 uploaded
        storage.record_uploaded_material(
            tid, "P1", f2, name="v2.mp4", video_id="v2", advertiser_id="B",
            status="rejected_spec", message="规范化后仍不符合比例", ad_id="adB")
        ms_v2 = [m for m in storage.list_materials(tid)
                 if m.get("ad_id") == "adB" and m.get("video_id") == "v2"]
        check(len(ms_v2) == 1 and ms_v2[0]["message"] == "规范化后仍不符合比例",
              f"失败态重试应更新原因而非重复插入：{ms_v2}")
        storage.record_uploaded_material(
            tid, "P1", f2, name="v2.mp4", video_id="v2", advertiser_id="B",
            status="uploaded", message="ok", ad_id="adB", creative_id="M2", item_id="M2")
        check(storage.material_exists_for_plan("adB", "v2") is True,
              "修复后上传成功应进入成功态")
        # 已成功为终态：后续失败结果不能降级、也不会再被处理
        storage.record_uploaded_material(
            tid, "P1", f2, name="v2.mp4", video_id="v2", advertiser_id="B",
            status="failed", message="不应覆盖成功", ad_id="adB")
        ms_v2b = [m for m in storage.list_materials(tid)
                  if m.get("ad_id") == "adB" and m.get("video_id") == "v2"]
        check(len(ms_v2b) == 1 and ms_v2b[0]["status"] == "uploaded",
              f"已成功数据为终态，不应被失败结果降级：{ms_v2b}")
        check(storage.material_exists_for_plan("adB", "v2") is True,
              "已成功数据后续执行不再处理")

        # 已存在跳过 = 成功态（下次不再重复检查/上传）
        storage.record_uploaded_material(
            tid, "P1", f1, name="v1.mp4", video_id="v1", advertiser_id="A",
            status="skipped_already_present", message="同计划已存在该视频", ad_id="adA2")
        check(storage.material_exists_for_plan("adA2", "v1") is True,
              "已存在跳过应视为成功态，后续不再重复处理")

        r_done = M._build_product_flows(tid)
        p1_done = next(p for p in r_done["products"] if p["product_id"] == "P1")
        check(p1_done["upload"]["uploaded"] == 2 and p1_done["stages"]["upload"] == "done",
              f"P1 两个视频均成功回传后阶段应为 done：{p1_done['stages']}")

        # 规格判定：722x1280（旧转码产物比例偏差）必须判定不合规并规范化到精确 720x1280
        from app.workers_py import upload_plan as up
        check(up._spec_problem(720, 1280) == "" and up._spec_problem(1080, 1920) == "",
              "标准竖版 9:16 应判合规")
        check(up._spec_problem(720, 1276) != "" and up._spec_problem(722, 1280) != "",
              "比例偏差（720x1276 / 722x1280）应判不合规并走规范化转码")

        # 上传预处理缓存按源文件指纹隔离：不同任务同名文件不互相覆盖，产物名保持不变
        fa = Path(TMP) / "taskA" / "same.mp4"
        fb = Path(TMP) / "taskB" / "same.mp4"
        fa.parent.mkdir(parents=True, exist_ok=True)
        fb.parent.mkdir(parents=True, exist_ok=True)
        fa.write_bytes(b"aaa")
        fb.write_bytes(b"bbbb")
        ca, cb = up._cache_dir_for(fa), up._cache_dir_for(fb)
        check(ca != cb, "不同源文件同名素材应使用不同缓存目录")
        check((ca / fa.name).name == "same.mp4", "缓存目录内仍保留原文件名（平台素材名不变）")
    finally:
        storage.delete_task(tid)
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"PRODUCT FLOWS TESTS OK ({len(PASS)} assertions)")


if __name__ == "__main__":
    run()
