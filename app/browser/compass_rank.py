"""罗盘「短视频榜」取数（分页）。

页面：/shop/chance/merchandise-product-rank
接口：GET /compass_api/shop/product/product_rank/video_bring_good

类目固定为「服饰内衣/服装/全部」：页面必须按这三层点选，再读取实际发出的
video_bring_good 请求参数；后续所有商品 ID 搜索复用该参数，禁止改成其它格式。

本模块只做**列表取数**（不调用 entity_by_ref、不消耗视频地址额度）。
"""
from __future__ import annotations

import hashlib
import json
import time
from urllib.parse import parse_qs, urlencode, urlsplit

try:
    from app import config
except ImportError:  # 兼容被当作顶层模块导入
    import config  # type: ignore

RANK_PAGE_URL = "https://compass.jinritemai.com/shop/chance/merchandise-product-rank"
RANK_API = "https://compass.jinritemai.com/compass_api/shop/product/product_rank/video_bring_good"

# 唯一合法格式：服饰内衣/服装/全部。不得编辑、不得被环境变量覆盖。
DEFAULT_CATEGORY_PATH = ("服饰内衣", "服装", "全部")

_CLICK_JS = """
return (function(target, rootSel){
  var root = rootSel ? document.querySelector(rootSel) : document;
  if(!root) return false;
  var all=root.querySelectorAll('div,span,li,button,a,label,p,em,strong');
  var best=null,bestArea=0;
  for(var i=0;i<all.length;i++){
    var e=all[i];
    var s=(e.innerText||'').replace(/\\s+/g,' ').trim();
    if(s!==target) continue;
    var r=e.getBoundingClientRect();
    if(!r || r.width<=0 || r.height<=0) continue;
    var st=getComputedStyle(e);
    if(st.visibility==='hidden' || st.display==='none') continue;
    var area=r.width*r.height;
    if(best===null || area<bestArea){best=e;bestArea=area;}
  }
  if(!best) return false;
  try{best.scrollIntoView({block:'center'});}catch(e){}
  try{
    ['mouseover','mousedown','mouseup','click'].forEach(function(t){
      best.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window}));
    });
  }catch(e){ best.click(); }
  return true;
})(%s, %s)
"""

_DUMP_JS = """
return (function(labels){
  var out=[];
  document.querySelectorAll('div,span,li,button,a,label,p,em,strong').forEach(function(e){
    var s=(e.innerText||'').replace(/\\s+/g,' ').trim();
    if(!s) return;
    for(var i=0;i<labels.length;i++){
      if(s.indexOf(labels[i])>=0){
        var r=e.getBoundingClientRect();
        out.push({tag:e.tagName,cls:e.className,text:s.slice(0,80),
                  x:Math.round(r.x),y:Math.round(r.y),
                  w:Math.round(r.width),h:Math.round(r.height)});
        break;
      }
    }
  });
  return out.slice(0,120);
})(%s)
"""


def _click_text(tab, text: str, root: str | None = None) -> bool:
    try:
        js = _CLICK_JS % (json.dumps(text, ensure_ascii=False),
                          json.dumps(root or "", ensure_ascii=False))
        return bool(tab.run_js(js, timeout=8))
    except Exception:  # noqa: BLE001
        return False


def _click_text_wait(tab, text: str, timeout: float = 8.0,
                     root: str | None = None) -> bool:
    """等待元素出现并点击（类目层级展开有渲染延迟）。"""
    end = time.time() + max(1.0, timeout)
    while time.time() < end:
        if _click_text(tab, text, root=root):
            return True
        time.sleep(0.5)
    return False


def _open_cascader(tab) -> bool:
    """打开罗盘类目级联选择器（aurora-cascader）。

    页面上有两个同名级的隐藏副本，必须用原生点击（CDP 鼠标事件）才能触发
    下拉面板；纯 JS click 实测不会展开。
    """
    try:
        dd = tab.ele("css:.aurora-cascader-dropdown", timeout=0.5)
        if dd:
            size = dd.rect.size
            if size[0] > 0 and size[1] > 0:
                return True
    except Exception:  # noqa: BLE001
        pass
    for sel in (".aurora-cascader", ".aurora-select-content-value"):
        try:
            els = tab.eles(f"css:{sel}")
        except Exception:  # noqa: BLE001
            continue
        for el in els:
            try:
                size = el.rect.size
            except Exception:  # noqa: BLE001
                continue
            if size[0] <= 0 or size[1] <= 0:
                continue
            try:
                el.click()
                time.sleep(1.2)
                return True
            except Exception:  # noqa: BLE001
                continue
    return False


def _dump_debug(tab, labels, reason: str) -> None:
    """类目选择失败时落一份页面候选元素，便于按实际 DOM 调整。"""
    try:
        cands = tab.run_js(_DUMP_JS % json.dumps(list(labels), ensure_ascii=False), timeout=8) or []
    except Exception:  # noqa: BLE001
        cands = []
    try:
        path = (config.DATA_DIR / "rank_category_debug.json").resolve()
        path.write_text(
            json.dumps({"reason": reason, "url": getattr(tab, "url", ""),
                        "labels": list(labels), "candidates": cands},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001
        pass


def _category_path() -> list[str]:
    """始终返回「服饰内衣/服装/全部」，不读取环境变量，避免类目被篡改。"""
    return list(DEFAULT_CATEGORY_PATH)


def date_type_for(begin_date: str, end_date: str) -> int:
    return 1 if str(begin_date) == str(end_date) else 21


def _page_date(value: str) -> str:
    """统一成罗盘页面真实请求的日期格式：YYYY/MM/DD 00:00:00。"""
    s = str(value or "").strip()
    if not s:
        return s
    if "/" in s:
        return s if ":" in s else s + " 00:00:00"
    parts = s.split("-")
    if len(parts) == 3:
        return f"{parts[0]}/{parts[1]}/{parts[2]} 00:00:00"
    return s


def select_category(session, path=None, timeout: int = 30,
                    settle: float = 6.0, tab=None) -> dict:
    """返回短视频榜请求参数；默认类目为主类目「服饰内衣/服装/全部」。

    实测（CDP 真实 Chrome）：
    - 必须切到「短视频榜」才会发 video_bring_good；
    - 类目是 aurora-cascader，需原生点击展开，JS click 不生效；
    - 按三层点选（主类目「服饰内衣 → 服装 → 全部」；调用方可在主类目查不到
      商品视频时传入其它三层类目兜底，如鞋靴「鞋靴箱包 → 鞋靴 → 全部」），
      最后捕获页面实际请求参数，industry_id/category_id 一律不硬编码。

    返回 {"query": {...}, "industry_id": ..., "category_id": ...,
          "brand_type": ..., "price_bin": ..., "url": <完整URL>}
    失败抛 RuntimeError（登录失效抛 NOT_LOGGED_IN）。

    tab：可选，指定在哪个标签页操作（多店铺并行时每店铺用自己的标签）。
         不传 = 会话默认工作标签（旧行为）。
    """
    labels = [str(x) for x in (path or DEFAULT_CATEGORY_PATH)]
    if len(labels) != 3:
        raise RuntimeError(f"类目路径必须为三层：{labels}")
    tab = tab if tab is not None else session.tab
    tab.listen.start(["video_bring_good"])
    try:
        tab.get(RANK_PAGE_URL, timeout=60000)
        time.sleep(settle)
        # 并发多窗口时新标签页可能仍在加载，等待页面真正渲染出罗盘榜单/类目控件；
        # 否则会误报“未能打开罗盘类目选择器”。
        _deadline = time.time() + 15.0
        while time.time() < _deadline:
            try:
                _ready = tab.run_js(
                    "return {state: document.readyState, cascader: "
                    "!!document.querySelector('.aurora-cascader,.aurora-select-content-value'), "
                    "text: document.body ? document.body.innerText.slice(0,400) : ''}"
                ) or {}
            except Exception:  # noqa: BLE001
                _ready = {}
            _txt = str(_ready.get("text") or "")
            if any(w in _txt for w in ("扫码登录", "请登录", "登录已过期")):
                raise RuntimeError("NOT_LOGGED_IN: 罗盘未登录或已过期")
            if _ready.get("cascader") or "短视频榜" in _txt:
                break
            time.sleep(0.5)
        body = str(tab.run_js("return document.body ? document.body.innerText : ''") or "")
        if any(w in body[:400] for w in ("扫码登录", "请登录", "登录已过期")):
            raise RuntimeError("NOT_LOGGED_IN: 罗盘未登录或已过期")
        # 关闭可能遮挡类目控件的公告弹窗（例如“我知道了/知道了”）。
        for _btn in ("我知道了", "知道了"):
            try:
                if _click_text(tab, _btn):
                    time.sleep(0.4)
                    break
            except Exception:  # noqa: BLE001
                pass

        def _drain(budget: float) -> str:
            last = ""
            end = time.time() + max(0.0, budget)
            while time.time() < end:
                pkt = tab.listen.wait(count=1, timeout=0.3, raise_err=False)
                if not pkt:
                    continue
                packets = pkt if isinstance(pkt, list) else [pkt]
                for p in packets:
                    url = getattr(getattr(p, "request", None), "url", "") or ""
                    if "video_bring_good" in url:
                        last = url
            return last

        initial_url = _drain(2.0)

        # 切到「短视频榜」：video_bring_good 只有在这个榜单下才会发请求。
        try:
            el = tab.ele("text:短视频榜", timeout=3)
            if el and el.rect.size[0] > 0 and el.rect.size[1] > 0:
                el.click()
                time.sleep(1.5)
        except Exception:  # noqa: BLE001
            _click_text_wait(tab, "短视频榜", timeout=2)
        tab_url = _drain(3.0)
        initial_url = tab_url or initial_url

        # 固定三层类目：服饰内衣 → 服装 → 全部。缺一层都不允许。
        _opened = _open_cascader(tab)
        if not _opened:
            # 页面刚切换/公告关闭后控件可能延迟渲染，重新等待后重试一次。
            time.sleep(2.0)
            _opened = _open_cascader(tab)
        if not _opened:
            _dump_debug(tab, labels, "类目级联选择器未打开")
            raise RuntimeError("类目选择失败：未能打开罗盘类目选择器")

        for label in labels:
            if not _click_text_wait(tab, label, timeout=6,
                                    root=".aurora-cascader-dropdown"):
                _dump_debug(tab, labels, "找不到类目：" + label)
                raise RuntimeError(f"类目选择失败：页面找不到「{label}」")
            time.sleep(1.2)

        # 点选/切榜已经会发请求；不再点顶部「搜索」菜单（会跳到搜索概况）。
        clicked_url = _drain(max(5, int(timeout)))
        last_url = clicked_url or initial_url
        if not last_url:
            last_url = getattr(tab, "url", "") or ""
        # keep_blank_values：页面真实请求带 activity_id=（空值），保留以保持参数一致
        q = {k: v[-1] for k, v in parse_qs(
            urlsplit(last_url).query, keep_blank_values=True).items()}
        # 默认/兜底保证带 rank_data_type=1（短视频榜），否则接口返回空数据
        if not str(q.get("rank_data_type") or "").strip():
            q["rank_data_type"] = "1"
        if not q.get("industry_id") or not q.get("category_id"):
            _dump_debug(tab, labels, "未捕获到榜单接口参数")
            raise RuntimeError("类目选择后未捕获到榜单接口参数（industry_id/category_id）")
        return {
            "query": q,
            "industry_id": q.get("industry_id"),
            "category_id": q.get("category_id"),
            "brand_type": q.get("brand_type"),
            "price_bin": q.get("price_bin"),
            "url": last_url,
        }
    finally:
        try:
            tab.listen.stop()
        except Exception:  # noqa: BLE001
            pass


def search_product_videos(session, product_id: str, page_size: int = 10,
                          timeout: int = 12, dedup: bool = True, tab=None) -> dict:
    """在短视频榜页面搜索商品ID，抓取页面实际返回的 video_bring_good 数据。

    业务要求：短视频榜页面是下载的核心入口；必须通过页面搜索框输入商品ID并回车，
    后台捕获页面实际发出的请求，再解析返回的视频列表。
    返回结构同 collect_product_videos；找不到搜索框/未触发请求时返回 {"error": ...}。

    tab：可选，指定在哪个标签页操作（多店铺并行时每店铺用自己的标签）。
    """
    from DrissionPage.common import Keys

    tab = tab if tab is not None else session.tab
    try:
        inp = tab.ele('xpath://input[contains(@placeholder,"可搜索")]', timeout=5)
    except Exception:  # noqa: BLE001
        inp = None
    if not inp:
        return {"error": "短视频榜页面未找到商品搜索框"}

    search_url = ""
    tab.listen.start(["video_bring_good"])
    try:
        inp.input(str(product_id), clear=True)
        time.sleep(0.4)
        inp.input(Keys.ENTER)
        end = time.time() + max(3, int(timeout))
        needle = f"search_info={product_id}"
        while time.time() < end:
            pkt = tab.listen.wait(count=1, timeout=0.5, raise_err=False)
            if not pkt:
                continue
            packets = pkt if isinstance(pkt, list) else [pkt]
            for p in packets:
                url = getattr(getattr(p, "request", None), "url", "") or ""
                if "video_bring_good" in url and needle in url:
                    search_url = url
                    break
            if search_url:
                break
    finally:
        try:
            tab.listen.stop()
        except Exception:  # noqa: BLE001
            pass

    if not search_url:
        return {"error": "搜索商品ID后未捕获到 video_bring_good 请求"}

    j = fetch_rank_page(session, search_url, tab=tab)
    data = (j or {}).get("data") or {}
    rows = data.get("data_result") or []
    total = int((data.get("page_result") or {}).get("total") or 0)
    videos: list[dict] = []
    seen_ref: set[str] = set()
    expected_total = None
    for r in rows:
        cnt = _parse_count(r.get("video_cnt"))
        if cnt is not None:
            expected_total = max(expected_total or 0, cnt)
        for v in _videos_from_row(r):
            if dedup:
                if v["video_ref"] in seen_ref:
                    continue
                seen_ref.add(v["video_ref"])
            videos.append(v)
    _sensitive = {"a_bogus", "msToken", "verifyFp", "fp", "_lid", "query", "url"}
    request_query = {k: v for k, v in parse_qs(
        urlsplit(search_url).query, keep_blank_values=True).items() if k not in _sensitive}
    return {
        "total": total,
        "rows": len(rows),
        "videos": videos,
        "pages": 1,
        "expected_videos": expected_total,
        "truncated": bool(expected_total and len(videos) < expected_total),
        "st": (j or {}).get("st"),
        "msg": (j or {}).get("msg") or "",
        "request_query": request_query,
    }


def video_fingerprint(v: dict) -> str:
    """构造视频稳定指纹：作者 + 发布时间 + 视频文案的 SHA1。

    为什么不用 video_ref：罗盘每次查询返回的 ref 都是新的临时令牌，无法跨轮次识别
    已成功下载的视频；而作者/发布时间/文案对同一视频稳定，可用于「已成功不重复处理」。
    缺关键字段时返回空串（不参与跳过，避免误伤不同视频）。
    """
    author = str(v.get("author_name") or v.get("author") or v.get("author_id") or "").strip()
    pts = str(v.get("publish_ts") or "").strip()
    name = str(v.get("video_name") or "").strip()
    if not (author and (pts or name)):
        return ""
    base = f"{author}|{pts}|{name}"
    return "fp1:" + hashlib.sha1(base.encode("utf-8")).hexdigest()


def _videos_from_payload(j) -> list[dict]:
    """从 video_bring_good 响应体里提取视频（每条带 video_ref）。"""
    data = (j or {}).get("data") or {}
    out: list[dict] = []
    for r in data.get("data_result") or []:
        if isinstance(r, dict):
            out.extend(_videos_from_row(r))
    return out


_USED_FILE = config.DATA_DIR / "quota_probe_used.json"


def _used_file_load() -> dict:
    try:
        j = json.loads(_USED_FILE.read_text(encoding="utf-8"))
        return j if isinstance(j, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _used_file_save(data: dict) -> None:
    try:
        _USED_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _probe_video_key(v: dict) -> str:
    fp = str(v.get("fingerprint") or "").strip()
    if fp:
        return fp
    name = str(v.get("video_name") or "").strip()
    author = str(v.get("author") or "").strip()
    if not (name or author):
        return ""
    pts = str(v.get("publish_ts") or "").strip()
    return f"na:{author}|{pts}|{name}"


def probe_used_videos(profile: str) -> set[str]:
    """当天该 profile 已用于实测的 video 指纹集合（避免重复选同一个视频拿缓存旧值）。"""
    today = time.strftime("%Y-%m-%d")
    day = _used_file_load().get(today)
    if not isinstance(day, dict):
        return set()
    vals = day.get(str(profile or ""))
    return set(str(x) for x in vals) if isinstance(vals, list) else set()


def _remember_probe_video(profile: str, key: str) -> None:
    if not key:
        return
    today = time.strftime("%Y-%m-%d")
    day = _used_file_load().get(today)
    day = day if isinstance(day, dict) else {}
    prof = str(profile or "")
    vals = day.get(prof)
    vals = list(vals) if isinstance(vals, list) else []
    if key not in vals:
        vals.append(key)
    day[prof] = vals
    # 只保留当天，避免文件无限增长
    _used_file_save({today: day})


def _pick_unused_video(videos: list[dict], used: set[str]) -> dict | None:
    for v in videos or []:
        ref = str(v.get("video_ref") or "")
        if not ref:
            continue
        key = _probe_video_key(v)
        if key and key in used:
            continue
        return v
    return None


def fetch_fresh_ref(session, tab=None, timeout: float = 12.0) -> str | None:
    """取一条当前登录账号下**当天未实测过**的视频 ref（查榜不消耗视频地址额度）。

    为什么要「全新视频」的 ref：罗盘按视频内容缓存 entity_by_ref 结果——即使每次榜单
    返回的 ref 令牌字符串不同，只要还是同一条视频，再查都直接返回旧缓存的
    remaining_cnt（不扣次数也不更新）。因此这里按视频指纹记录当天已实测过的视频，
    每次换一条未实测过的视频，真实调用一次 entity_by_ref 才能拿到当前真实剩余
    （正常 200→199）。取不到返回 None（不编造）。
    """
    tab = tab if tab is not None else session.tab
    profile = str(getattr(session, "profile_name", "") or "")
    used = probe_used_videos(profile)
    captured_url = ""
    captured_videos: list[dict] = []
    try:
        tab.listen.start(["video_bring_good"])
    except Exception:
        return None
    try:
        try:
            tab.get(RANK_PAGE_URL, timeout=45000)
        except Exception:
            return None
        end = time.time() + max(3.0, float(timeout))
        while time.time() < end:
            try:
                pkt = tab.listen.wait(count=1, timeout=0.5, raise_err=False)
            except Exception:  # noqa: BLE001
                pkt = None
            if not pkt:
                continue
            for p in (pkt if isinstance(pkt, list) else [pkt]):
                url = getattr(getattr(p, "request", None), "url", "") or ""
                if "video_bring_good" not in url:
                    continue
                captured_url = url
                try:
                    body = p.response.body
                    j = json.loads(body) if isinstance(body, (str, bytes)) else body
                    vs = _videos_from_payload(j)
                    if vs:
                        captured_videos = vs
                except Exception:  # noqa: BLE001
                    pass
                break
            if captured_url:
                break
    finally:
        try:
            tab.listen.stop()
        except Exception:  # noqa: BLE001
            pass
    picked = _pick_unused_video(captured_videos, used)
    if picked:
        _remember_probe_video(profile, _probe_video_key(picked))
        return str(picked.get("video_ref") or "") or None
    videos: list[dict] = []
    if captured_url:
        try:
            q = {k: (v[0] if isinstance(v, list) and v else v)
                 for k, v in parse_qs(urlsplit(captured_url).query).items()}
            today = time.strftime("%Y-%m-%d")
            url = _url_from_query(q, "", 1, 20, today, today)
            videos = _videos_from_payload(fetch_rank_page(session, url, tab=tab))
        except Exception:  # noqa: BLE001
            videos = []
    if not videos:
        # 兜底：页面默认榜单无数据时按固定类目捕获请求参数，再取榜单未实测过的视频
        try:
            info = select_category(session, timeout=20, tab=tab)
            today = time.strftime("%Y-%m-%d")
            url = _url_from_query(info.get("query") or {}, "", 1, 20, today, today)
            videos = _videos_from_payload(fetch_rank_page(session, url, tab=tab))
        except Exception:  # noqa: BLE001
            videos = []
    picked = _pick_unused_video(videos, used)
    if picked:
        _remember_probe_video(profile, _probe_video_key(picked))
        return str(picked.get("video_ref") or "") or None
    return None


def _videos_from_row(row: dict) -> list[dict]:
    out: list[dict] = []
    for v in row.get("video_list") or []:
        ref = v.get("video_ref") or ""
        if not ref:
            continue
        out.append({
            "video_ref": ref,
            "video_id": v.get("video_id") or "",
            # data 里已带可播放地址时直接用，避免再调 entity_by_ref（不扣视频地址额度）
            "video_play_url": v.get("video_play_url") or "",
            "video_jump_url": v.get("video_jump_url") or "",
            "author": v.get("author_name") or v.get("author_id") or "",
            "author_id": v.get("author_id") or "",
            "publish_ts": v.get("publish_ts") or 0,
            "video_img": v.get("video_img") or "",
            "video_name": v.get("video_name") or "",
            "fingerprint": video_fingerprint(v),
        })
    return out


_VOLATILE_QUERY_KEYS = {
    "_lid", "verifyFp", "fp", "msToken", "a_bogus",
    "page_no", "page_size", "search_info", "begin_date", "end_date",
}

# 页面真实请求的参数顺序（实测）：保持同序，避免签名/服务端校验因顺序差异失败
_QUERY_ORDER = (
    "page_no", "page_size", "industry_id", "category_id", "brand_type",
    "price_bin", "search_info", "rank_data_type", "begin_date", "end_date",
    "date_type", "activity_id",
)


def _url_from_query(query: dict, product_id: str, page_no: int, page_size: int,
                    begin_date: str, end_date: str) -> str:
    q = {k: v for k, v in (query or {}).items() if k not in _VOLATILE_QUERY_KEYS}
    if product_id:
        q["search_info"] = str(product_id)
    q.update({
        "page_no": str(page_no),
        "page_size": str(page_size),
        "begin_date": _page_date(begin_date),
        "end_date": _page_date(end_date),
    })
    q["date_type"] = str(date_type_for(begin_date, end_date))
    # 页面真实请求固定带空值 activity_id，补齐以保持一致
    q.setdefault("activity_id", "")
    # 短视频榜参数：页面偶发补发不带 rank_data_type 的旧请求，缺失时会导致接口返回空列表
    if not str(q.get("rank_data_type") or "").strip():
        q["rank_data_type"] = "1"
    ordered = [(k, q[k]) for k in _QUERY_ORDER if k in q]
    ordered += [(k, v) for k, v in q.items() if k not in _QUERY_ORDER]
    return RANK_API + "?" + urlencode(ordered)


def _page_url(product_id: str, page_no: int, page_size: int,
              begin_date: str, end_date: str, query: dict) -> str:
    return _url_from_query(query, str(product_id or ""), page_no, page_size,
                           begin_date, end_date)


def fetch_rank_page(session, url: str, tab=None) -> dict:
    # 与页面真实请求头保持一致（实测页面会带这两个自定义头）
    headers = {
        "Accept": "application/json, text/plain, */*",
        "x-e2e-platform": "compass",
        "Agw-Js-Conv": "str",
    }
    j = session.fetch_json(url, headers=headers, timeout=30000, tab=tab)
    return j or {}


def _parse_count(v) -> int | None:
    """解析 video_cnt（可能是数字/字符串区间/字典）。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        nums = [int(x) for x in __import__("re").findall(r"[0-9]+", v)]
        return max(nums) if nums else None
    if isinstance(v, dict):
        for key in ("value", "max", "upper", "cnt"):
            if key in v:
                got = _parse_count(v.get(key))
                if got is not None:
                    return got
    return None


def collect_product_videos(session, product_id: str, begin_date: str, end_date: str,
                           page_size: int = 10, max_pages: int = 20,
                           query: dict | None = None, dedup: bool = True,
                           tab=None) -> dict:
    """按商品ID搜索并**翻页取完全部**匹配行/视频（按 video_ref 去重）。

    query：select_category() 返回的页面实际请求参数；为空时仅用基础参数。
    tab  ：可选，指定用哪个标签页发请求（多店铺并行时每店铺自己的标签）。
    返回 {total, rows, videos[], pages}
    """
    rows: list[dict] = []
    videos: list[dict] = []
    seen_ref: set[str] = set()
    total = None
    expected_total = None
    page = 1
    last_st = None
    last_msg = ""
    last_query: dict = {}
    while page <= max_pages:
        url = _page_url(product_id, page, page_size, begin_date, end_date, query or {})
        # 诊断用：保留实际类目/搜索/日期参数，剔除签名等敏感字段。
        _sensitive = {"a_bogus", "msToken", "verifyFp", "fp", "_lid", "query", "url"}
        last_query = {k: v for k, v in parse_qs(
            urlsplit(url).query, keep_blank_values=True).items() if k not in _sensitive}
        j = fetch_rank_page(session, url, tab=tab)
        data = (j or {}).get("data") or {}
        last_st = (j or {}).get("st")
        last_msg = (j or {}).get("msg") or ""
        if last_st not in (0, None):
            break
        page_rows = data.get("data_result") or []
        page_result = data.get("page_result") or {}
        if total is None:
            total = int(page_result.get("total") or 0)
        for r in page_rows:
            rows.append(r)
            cnt = _parse_count(r.get("video_cnt"))
            if cnt is not None:
                expected_total = max(expected_total or 0, cnt)
            for v in _videos_from_row(r):
                if dedup:
                    if v["video_ref"] in seen_ref:
                        continue
                    seen_ref.add(v["video_ref"])
                videos.append(v)
        if not page_rows:
            break
        # 搜索单商品时 total 通常为 1；榜单浏览时按 total 翻页
        if total and len(rows) >= total:
            break
        if len(page_rows) < page_size:
            break
        page += 1
    return {"total": total if total is not None else len(rows),
            "rows": len(rows), "videos": videos, "pages": page,
            "expected_videos": expected_total,
            "truncated": bool(expected_total and len(videos) < expected_total),
            "st": last_st, "msg": last_msg,
            "request_query": last_query}
