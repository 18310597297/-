"""按商品ID收集罗盘短视频榜的全部视频（只读，不换播放地址）。

用法:
    python scripts/collect_rank_videos.py --product-id 3848049363179929887
    python scripts/collect_rank_videos.py --product-id id1,id2 --begin 2026/12/07 --end 2026/12/13

说明:
  - 默认窗口：昨天往前 7 天（end=昨天，begin=end-6），与罗盘「近7天」一致。
  - 会翻页取完全部匹配行；按 video_ref 去重。
  - 不调用 entity_by_ref，不消耗视频地址额度。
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


def _fmt(d: datetime) -> str:
    return d.strftime("%Y/%m/%d 00:00:00")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="shopA")
    ap.add_argument("--product-id", required=True, help="商品ID，逗号分隔")
    ap.add_argument("--begin", default="", help="YYYY/MM/DD")
    ap.add_argument("--end", default="", help="YYYY/MM/DD")
    ap.add_argument("--page-size", type=int, default=10)
    ap.add_argument("--max-pages", type=int, default=20)
    args = ap.parse_args()

    if args.end:
        end = datetime.strptime(args.end, "%Y/%m/%d")
    else:
        end = datetime.now() - timedelta(days=1)
    if args.begin:
        begin = datetime.strptime(args.begin, "%Y/%m/%d")
    else:
        begin = end - timedelta(days=6)

    pids = [p.strip() for p in args.product_id.split(",") if p.strip()]
    s = sf.get_session(args.profile, headless=False)
    s.start()
    # 确保在罗盘同源上下文
    s.goto("https://compass.jinritemai.com/shop/chance/merchandise-product-rank", timeout=60000)
    time.sleep(3)

    result = []
    for pid in pids:
        r = collect_product_videos(
            s, pid, _fmt(begin), _fmt(end),
            page_size=args.page_size, max_pages=args.max_pages,
        )
        result.append({
            "product_id": pid,
            "total": r["total"],
            "rows": r["rows"],
            "pages": r["pages"],
            "videos": r["videos"],
        })

    out_path = ROOT / "probe" / ("rank_collect_%s.json" % time.strftime("%Y%m%d_%H%M%S"))
    out_path.write_text(json.dumps({
        "profile": args.profile,
        "begin": _fmt(begin),
        "end": _fmt(end),
        "items": result,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({
        "saved": str(out_path),
        "items": [{"product_id": x["product_id"], "total": x["total"],
                   "rows": x["rows"], "pages": x["pages"],
                   "videos": len(x["videos"])} for x in result],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
