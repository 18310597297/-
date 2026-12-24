"""罗盘商品卡指标取数 worker（Python + DrissionPage 版）。

对照 app/workers/download_compass.mjs 迁移：按商品ID调「商品卡列表」数据接口，
拿到结构化 JSON 指标并落盘（不下载文件）。

与 .mjs 的差异：
  - .mjs 开多个页面并发 fetch；Python 版**串行**处理（同一个 Chrome page 不能并发 fetch），
    逻辑与产出结构不变。
  - 整店模式沿用 .mjs 的逐页拉取（分页上限 50 页）。

调用方传入已登录罗盘的 session（app.browser.driver.BrowserSession），本模块不建浏览器。
"""
from __future__ import annotations

import json
import os
import time
from urllib.parse import urlencode

LIST_PAGE = "https://compass.jinritemai.com/shop/merchandise-traffic"
API = "/compass_api/shop/product_card/channel_product/channel_product_card_list"

# 登录判定：页面含「商品卡列表」且首屏不含登录文案（同 .mjs）
_LOGIN_TEXT = "商品卡列表"
_LOGIN_NEG = ("扫码登录", "请登录", "验证码")


def _d2c(s: str) -> str:
    """YYYY-MM-DD -> YYYY/MM/DD 00:00:00（同 .mjs 的 d2c）。"""
    y, m, d = s.split("-")
    return f"{y}/{m}/{d} 00:00:00"


def _joinp(*parts: str) -> str:
    """正斜杠拼接路径（同 .mjs 的字符串拼接风格），保证 file 字段斜杠风格一致。"""
    p = "/".join(str(x).replace("\\", "/") for x in parts)
    while "//" in p:
        p = p.replace("//", "/")
    return p


def _decode_value(v):
    """对应 .mjs decodeValue：value_str 优先；unit=3 除以 100，unit=4 取原值。"""
    if v is None:
        return None
    if isinstance(v, dict):
        if v.get("value_str") is not None:
            return v.get("value_str")
        unit = v.get("unit")
        raw = v.get("value")
        if unit == 3:
            try:
                return raw / 100
            except TypeError:
                return raw
        if unit == 4:
            return raw
        return raw
    return v


def _extract_row(row: dict) -> dict:
    """对应 .mjs extractRow：遍历 cell_info 分组，填充 metrics/ratios/extra，再取 product 信息。"""
    ci = (row or {}).get("cell_info") or {}
    out = {"metrics": {}, "ratios": {}, "extra": {}}
    for _group_key, group in ci.items():
        if not isinstance(group, dict):
            continue
        for k, cell in group.items():
            if not isinstance(cell, dict):
                continue
            iv = cell.get("index_values")
            # 用「is not None」而非真值判断：值为 0 / 空串时也算有效指标，
            # 避免把真实的 0 误判为缺失。键名统一去掉 `_index_values` 后缀。
            if isinstance(iv, dict) and (
                iv.get("value") is not None or iv.get("out_period_ratio") is not None
            ):
                name = k[:-len("_index_values")] if k.endswith("_index_values") else k
                out["metrics"][name] = _decode_value(iv.get("value"))
                # 同比/环比等比率键沿用同一 name（后缀已剥离），供 storage 回落读取
                if iv.get("out_period_ratio") is not None:
                    out["ratios"][name] = _decode_value(iv.get("out_period_ratio"))
                continue
            if isinstance(cell.get("value"), dict):
                out["extra"][k] = _decode_value(cell.get("value"))

    prod = ci.get("product") or {}

    def _str_of(field: str) -> str:
        node = prod.get(field)
        try:
            return node["value"]["value_str"]
        except (KeyError, TypeError):
            return ""

    out["product_id"] = _str_of("product_id_value")
    out["product_name"] = _str_of("product_name_value")
    ppv = prod.get("product_price_value")
    out["price"] = _decode_value(ppv.get("value")) if isinstance(ppv, dict) else None
    out["detail_url"] = _str_of("product_detail_h5_url_value")
    return out


def _build_url(begin: str, end: str, search_word: str, page_no: int, page_size: int) -> str:
    """对应 .mjs buildUrl；参数顺序保持一致。"""
    # urlencode 用 quote_plus，空格编码为 "+"，与 JS URLSearchParams 一致
    qs = urlencode(
        [
            ("date_type", "21"),
            ("end_date", end),
            ("begin_date", begin),
            ("activity_id", ""),
            ("is_activity", "false"),
            ("category_code", ""),
            ("product_status", "0"),
            ("search_word", search_word or ""),
            ("is_asc", "false"),
            ("channel", "all"),
            ("product_tab", "0"),
            ("only_abnormal", "false"),
            ("page_no", str(page_no)),
            ("page_size", str(page_size)),
        ]
    )
    return API + "?" + qs


def _fetch_on(session, begin: str, end: str, search_word: str, page_no: int, page_size: int):
    """单次 fetch 商品卡列表接口，返回 (rows, total)。对应 .mjs fetchOn。"""
    url = _build_url(begin, end, search_word, page_no, page_size)
    j = session.fetch_json(url, timeout=30000)
    if not isinstance(j, dict):
        raise RuntimeError("接口返回非 JSON 对象")
    if j.get("st") != 0:
        raise RuntimeError(f"接口 st={j.get('st')} msg={j.get('msg', '')}")
    rows = j.get("data") or []
    page_result = j.get("page_result") or {}
    total = page_result.get("total") or 0
    return rows, total


# 单次 fetch 的最多重试次数（不含首次）与退避基数（秒）
_FETCH_RETRIES = 2
_FETCH_BACKOFF = 1.0


def _fetch_with_retry(session, begin: str, end: str, search_word: str,
                      page_no: int, page_size: int,
                      retries: int = _FETCH_RETRIES, on_retry=None):
    """带重试地调用 `_fetch_on`，返回 (rows, total)。

    网络抖动 / 接口偶发非 0 状态码会抛异常；这里做**有限次重试**并短暂退避，
    避免单次瞬时失败就把商品直接标成 failed。若全部重试仍失败，最后一次
    异常照常向上抛出（调用方据此记 failed，状态字符串语义保持不变）。
    on_retry(attempt, total_retries, error) 用于向界面透出“正在重试”。
    """
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return _fetch_on(session, begin, end, search_word, page_no, page_size)
        except Exception as e:  # noqa: BLE001 - 任何瞬时错误都可重试
            last_exc = e
            if attempt < retries:
                if callable(on_retry):
                    try:
                        on_retry(attempt + 1, retries, e)
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(_FETCH_BACKOFF * (attempt + 1))  # 线性退避：1s, 2s
    assert last_exc is not None
    raise last_exc


def _emit_progress(progress, **ev) -> None:
    """安全回调进度；前端展示用，回调异常不影响取数。"""
    if callable(progress):
        try:
            progress(ev)
        except Exception:  # noqa: BLE001
            pass


def _result_summary(rec: dict) -> str:
    """给进度消息用的一句话结果。"""
    st = str(rec.get("status") or "")
    if st == "done":
        return str(rec.get("message") or "成功")
    if st == "no_data":
        return "无数据（跨店铺不可见）"
    return str(rec.get("message") or "查询失败")[:120]


def download_compass(
    session,
    product_ids: list[str],
    begin_date: str,
    end_date: str,
    out_dir: str,
    out_json: str,
    progress=None,
) -> dict:
    """按商品ID拉取罗盘商品卡指标并落盘。

    参数
    ----
    session     : BrowserSession（已登录罗盘，由调用方提供）
    product_ids : 千川商品ID列表；为空表示整店
    begin_date  : YYYY-MM-DD
    end_date    : YYYY-MM-DD
    out_dir     : 落盘目录（每个商品一个 商品卡数据_<pid>.json）
    out_json    : 汇总 JSON 输出路径

    返回
    ----
    dict: {ok, done, no_data, failed, results:[{product_id,status,file,size,message}], ...}
    """
    product_ids = [str(p) for p in (product_ids or [])]
    begin = _d2c(begin_date)
    end = _d2c(end_date)

    # 打开商品卡列表页并等待，判断登录
    session.goto(LIST_PAGE, timeout=60000)
    time.sleep(4)  # 对应 waitForTimeout(4000)
    body_text = session.text() or ""
    login_ok = _LOGIN_TEXT in body_text and not any(
        w in body_text[:400] for w in _LOGIN_NEG
    )
    if not login_ok:
        raise RuntimeError("NOT_LOGGED_IN: 罗盘未登录或已过期")

    os.makedirs(out_dir, exist_ok=True)
    results: list[dict] = []

    if not product_ids:
        # 整店：逐页拉取（单页也能用，这里分页更稳，同 .mjs）
        rec = {"product_id": "*", "status": "running"}
        try:
            page_size = 100
            page_no = 1
            all_rows: list = []
            total = None
            # 分页健壮性：
            #   - total 可能为 None/0（接口未给出或空店），统一按 0 处理，
            #     为空时首轮即退出，不会去翻空页。
            #   - 任一页返回 0 行即停止：防止接口异常时 total 偏大导致空翻
            #     （继续翻下去只会拿到重复空页）而陷入无意义的循环。
            #   - 硬上限 50 页（同 .mjs），兜底避免无限循环。
            while page_no <= 50:
                rows, t = _fetch_with_retry(session, begin, end, "", page_no, page_size)
                total = t
                if not rows:  # 空页：无论 total 如何都停止
                    break
                all_rows.extend(rows)
                if len(all_rows) >= (total or 0):  # total 为 None/0 时不越界
                    break
                page_no += 1
            items = [_extract_row(r) for r in all_rows]
            p = _joinp(out_dir, "商品卡数据_整店.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(
                    {"scope": "shop", "total": total, "count": len(items), "items": items},
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
            rec["status"] = "done"
            rec["file"] = p
            rec["size"] = os.path.getsize(p)
            rec["message"] = f"整店 {len(items)} 件"
        except Exception as e:  # noqa: BLE001
            rec["status"] = "failed"
            rec["message"] = str(e)[:200]
        results.append(rec)
    else:
        # 串行处理每个商品（同一 page 不能并发 fetch，故不做页面池）
        total_n = len(product_ids)
        for idx, pid in enumerate(product_ids, 1):
            rec = {"product_id": pid, "status": "pending", "file": "", "size": 0, "message": ""}
            _emit_progress(progress, phase="start", index=idx, total=total_n,
                           product_id=pid, status="running")
            try:
                # 单商品带重试：瞬时失败（网络抖动等）重试后再判定，避免误标 failed
                def _on_retry(attempt, retries, err):
                    _emit_progress(progress, phase="retry", index=idx, total=total_n,
                                   product_id=pid, attempt=attempt, retries=retries,
                                   error=str(err)[:160])
                rows, total = _fetch_with_retry(session, begin, end, pid, 1, 10,
                                                on_retry=_on_retry)
                if (total or 0) == 0 or len(rows) == 0:
                    rec["status"] = "no_data"
                    rec["message"] = "该店铺无此商品（跨店铺不可见）"
                else:
                    item = _extract_row(rows[0])
                    payload = {
                        "product_id": pid,
                        "begin_date": begin_date,
                        "end_date": end_date,
                        "item": item,
                    }
                    p = _joinp(out_dir, f"商品卡数据_{pid}.json")
                    with open(p, "w", encoding="utf-8") as f:
                        json.dump(payload, f, ensure_ascii=False, indent=2)
                    rec["status"] = "done"
                    rec["file"] = p
                    rec["size"] = os.path.getsize(p)
                    metrics = item.get("metrics") or {}
                    rec["message"] = (
                        f"pay_cnt={metrics.get('pay_cnt', '-')} "
                        f"pay_amt={metrics.get('pay_amt', '-')}"
                    )
            except Exception as e:  # noqa: BLE001
                rec["status"] = "failed"
                rec["message"] = str(e)[:200]
            results.append(rec)
            _emit_progress(progress, phase="result", index=idx, total=total_n,
                           product_id=pid, status=rec["status"],
                           message=_result_summary(rec),
                           done=len(results),
                           done_count=sum(1 for r in results if r["status"] == "done"),
                           no_data_count=sum(1 for r in results if r["status"] == "no_data"),
                           failed_count=sum(1 for r in results if r["status"] == "failed"))

    summary = {
        "ok": all(r["status"] in ("done", "no_data") for r in results),
        "done": sum(1 for r in results if r["status"] == "done"),
        "no_data": sum(1 for r in results if r["status"] == "no_data"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "concurrency": 1,  # Python 版串行；保留字段以对齐 .mjs 结构
        "results": results,
    }

    parent = os.path.dirname(out_json)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary
