"""罗盘视频地址额度递减探针（会消耗额度，手动执行）。

目的：验证连续换取 10 个**不同** video_ref 时 entity_by_ref 返回的
`remaining_cnt` 的递减步长与下限，不下载任何文件。

用法:
    python scripts/probe_rank_quota.py --product-id 3848049363179929887
    python scripts/probe_rank_quota.py --profile shopA --product-id <id> --max 10 \
        --begin 2026/12/07 --end 2026/12/13

说明:
  - 默认窗口：昨天往前 7 天（end=昨天，begin=end-6）。
  - 从短视频榜取 ref（去重），取前 --max 个，逐个调 entity_by_ref 换取 play_url。
  - 每个**不同** ref 扣 1 次视频地址日额度（约 200/账号/天）。
  - 只记录 remaining_cnt 与是否返回 play_url，**不下载**文件。
  - 结果打印并保存到 probe/rank_quota_<时间>.json。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.browser import session_factory as sf  # noqa: E402
from app.browser.compass_rank import collect_product_videos  # noqa: E402

RANK_PAGE = "https://compass.jinritemai.com/shop/chance/merchandise-product-rank"
ENTITY_API = "/compass_api/shop/common/market/entity_by_ref"


def _fmt(d: datetime) -> str:
    return d.strftime("%Y/%m/%d 00:00:00")


def _parse_date(s: str) -> datetime:
    """接受 YYYY/MM/DD 或 YYYY-MM-DD（可带时间），返回当天 00:00。"""
    s = (s or "").strip()
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法解析日期：{s!r}（支持 YYYY/MM/DD 或 YYYY-MM-DD）")


def _call_entity(session, ref: str) -> dict:
    """调用 entity_by_ref，返回原始 JSON（不下载）。"""
    return session.fetch_json(
        ENTITY_API,
        method="POST",
        body={"ref": ref, "access_type": 1},
        headers={"content-type": "application/json"},
        timeout=25000,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="罗盘视频地址额度递减探针（会消耗额度）")
    ap.add_argument("--profile", default="shopA")
    ap.add_argument("--product-id", required=True, help="商品ID")
    ap.add_argument("--max", type=int, default=10, help="最多换取多少个不同 ref（默认 10）")
    ap.add_argument("--begin", default="", help="YYYY/MM/DD 或 YYYY-MM-DD")
    ap.add_argument("--end", default="", help="YYYY/MM/DD 或 YYYY-MM-DD")
    ap.add_argument("--page-size", type=int, default=10)
    ap.add_argument("--max-pages", type=int, default=20)
    args = ap.parse_args()

    if args.end:
        end = _parse_date(args.end)
    else:
        end = (datetime.now() - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if args.begin:
        begin = _parse_date(args.begin)
    else:
        begin = end - timedelta(days=6)

    max_n = max(1, int(args.max))

    # 醒目提示：运行前告知将消耗多少额度
    print("=" * 64)
    print(f"!! 警告：本脚本将消耗最多 {max_n} 次视频地址额度（200/账号/天口径）")
    print(f"!! profile={args.profile} product_id={args.product_id}")
    print(f"!! 窗口 {_fmt(begin)} ~ {_fmt(end)}；不会下载文件")
    print("=" * 64)
    sys.stdout.flush()
    time.sleep(1)

    s = sf.get_session(args.profile, headless=False)
    s.start()
    s.goto(RANK_PAGE, timeout=60000)
    time.sleep(3)

    coll = collect_product_videos(
        s, args.product_id, _fmt(begin), _fmt(end),
        page_size=args.page_size, max_pages=args.max_pages,
    )
    refs: list[dict] = []
    seen: set[str] = set()
    for v in coll.get("videos") or []:
        ref = v.get("video_ref") or ""
        if not ref or ref in seen:
            continue
        seen.add(ref)
        refs.append(v)
        if len(refs) >= max_n:
            break

    print(f"榜单取到 {len(coll.get('videos') or [])} 个去重视频，本次换取 {len(refs)} 个不同 ref")
    sys.stdout.flush()

    records: list[dict] = []
    first_remaining = None
    last_remaining = None
    known_remaining = None  # 上一次已知余量；None 表示尚不知道
    abnormal = False

    for idx, v in enumerate(refs, start=1):
        ref = v["video_ref"]
        video_id = v.get("video_id") or ""
        pred_unknown = known_remaining is None
        try:
            j = _call_entity(s, ref)
        except Exception as e:  # noqa: BLE001
            records.append({
                "index": idx,
                "video_id": video_id,
                "st": None,
                "msg": f"EXCEPTION: {e}",
                "has_play_url": False,
                "remaining_before_unknown": pred_unknown,
                "remaining_cnt": None,
            })
            abnormal = True
            print(f"[{idx:>2}] {video_id or ref[:12]} -> 异常：{e}")
            sys.stdout.flush()
            continue

        j = j if isinstance(j, dict) else {}
        st = j.get("st")
        msg = j.get("msg") or ""
        code = j.get("code")
        if st is None and code is not None:
            st = code
        entity = (j.get("entity") or {}) if isinstance(j.get("entity"), dict) else {}
        video = (entity.get("video") or {}) if isinstance(entity.get("video"), dict) else {}
        play_url = video.get("play_url") or ""
        resp_video_id = video.get("video_id") or video_id
        remaining = j.get("remaining_cnt")
        if not isinstance(remaining, (int, float)):
            remaining = None

        if (st not in (0, None)) or (code is not None and code != 0):
            abnormal = True

        if remaining is not None:
            if first_remaining is None:
                first_remaining = remaining
            last_remaining = remaining
            known_remaining = remaining
            if remaining <= 0:
                abnormal = True

        records.append({
            "index": idx,
            "video_id": resp_video_id,
            "st": st,
            "msg": msg,
            "has_play_url": bool(play_url),
            "remaining_before_unknown": pred_unknown,
            "remaining_cnt": remaining,
        })
        print(f"[{idx:>2}] {resp_video_id or ref[:12]} st={st} remaining={remaining} "
              f"play_url={'Y' if play_url else 'N'} msg={msg[:60]}")
        sys.stdout.flush()

    # 汇总
    known = [r["remaining_cnt"] for r in records if r["remaining_cnt"] is not None]
    decrement_steps = [known[i] - known[i + 1] for i in range(len(known) - 1)]
    summary = {
        "calls": len(records),
        "first_remaining": first_remaining,
        "last_remaining": last_remaining,
        "decrement_steps": decrement_steps,
        "hit_zero": any((x == 0) for x in known),
        "has_abnormal_st": abnormal,
        "strictly_decreasing": all(d == 1 for d in decrement_steps) if decrement_steps else None,
        "consistent_minus_one": (
            bool(decrement_steps) and all(d == 1 for d in decrement_steps)
        ),
    }

    payload = {
        "profile": args.profile,
        "product_id": args.product_id,
        "begin": _fmt(begin),
        "end": _fmt(end),
        "max": max_n,
        "rank_videos": len(coll.get("videos") or []),
        "refs_used": len(refs),
        "summary": summary,
        "records": records,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    out_path = ROOT / "probe" / ("rank_quota_%s.json" % time.strftime("%Y%m%d_%H%M%S"))
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        print(f"保存失败：{e}")

    print("-" * 64)
    print(json.dumps({"saved": str(out_path), "summary": summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
