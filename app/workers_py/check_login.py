"""登录状态检测 worker（Python + DrissionPage 版）。

对照 app/workers/check_login.mjs 迁移：在同一个 session 里依次检查千川工作台与罗盘是否已登录。

返回 / 写盘结构：
    { qianchuan:{ok,user,error?}, compass:{ok,error?}, checkedAt }
（compass 仅判 ok；对齐任务规范，如需店铺名可后续扩展 shop 字段）
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

from app import config

COMPASS_URL = "https://compass.jinritemai.com/shop/merchandise-traffic"

# 罗盘登录判定文案（同 .mjs）
_LOGIN_TEXT = "商品卡列表"
_LOGIN_NEG = ("扫码登录", "请登录", "验证码")


def _qc_url(ebpid: str) -> str:
    return (
        "https://business.oceanengine.com/ebp/account-manage/ecp/bidding/universe/uni"
        f"?ebpid={ebpid}"
    )


def check_login(session, ebpid: str, out_json: str, check_compass: bool = True) -> dict:
    """检测千川与罗盘登录状态。

    参数
    ----
    session  : BrowserSession（由调用方提供；会被导航到两个站点）
    ebpid    : EBP 组织 ID（千川工作台地址用）
    out_json : 结果 JSON 输出路径
    check_compass : 是否同时打开罗盘页面检测登录；补跑回传等只涉及千川的流程传 False，
                    避免无意义地跳转罗盘/触发罗盘登录页

    返回
    ----
    dict: {qianchuan:{ok,user}, compass:{ok}, checkedAt}
    """
    ebpid = str(ebpid or "")
    out_json = str(out_json or "")
    if not out_json:
        raise ValueError("out_json 必填")
    cached_compass: dict = {"ok": False}
    if not check_compass:
        # 不访问罗盘时保留上次缓存结论，不能被本次未检测覆盖成未登录
        try:
            if os.path.isfile(out_json):
                old = json.loads(open(out_json, encoding="utf-8").read())
                if isinstance(old.get("compass"), dict):
                    cached_compass = old["compass"]
        except Exception:  # noqa: BLE001
            cached_compass = {"ok": False}

    # ---- 千川 ----
    qianchuan = {"ok": False, "user": "", "orgs": [], "ebpid": "", "org_name": ""}
    root_ok = False
    fallback_user = ""
    orgs: list[dict] = []
    primary_org_name = ""
    try:
        # 先自动识别当前登录用户名下的全部主体账号（组织/ebpid）。
        # 同名千川用户可能对应不同主体，不能只看用户名或固定组织号。
        try:
            session.goto("https://business.oceanengine.com/org-select", timeout=45000)
            time.sleep(1.8)
            rj = session.fetch_json("/api/ebp/ebp_info/get_root_ebp", timeout=15000)
            if isinstance(rj, dict) and rj.get("code") == 0:
                arr = rj.get("data") or []
                if isinstance(arr, list):
                    for x in arr:
                        if not isinstance(x, dict):
                            continue
                        rid = str(x.get("rootId") or "").strip()
                        if not rid:
                            continue
                        orgs.append({
                            "ebpid": rid,
                            "org_name": str(x.get("rootName") or x.get("name") or ""),
                            "role": str(x.get("roleName") or x.get("role") or ""),
                        })
        except Exception:  # noqa: BLE001
            orgs = []
        if orgs:
            root_ok = True
            want = str(getattr(config, "EBP_ROOT_NAME", "") or "").strip()
            match = next((o for o in orgs if want and o["org_name"] == want), None)
            ids = {o["ebpid"] for o in orgs}
            if match is not None:
                ebpid = match["ebpid"]
            elif not ebpid or ebpid not in ids:
                # 传入的 ebpid 不属于当前登录主体（可能是上一个账号遗留）→ 按真实主体重选
                ebpid = orgs[0]["ebpid"]
            primary_org_name = next(
                (o["org_name"] for o in orgs if o["ebpid"] == ebpid), "") or ""
            fallback_user = fallback_user or primary_org_name
        if ebpid:
            session.goto(_qc_url(ebpid), timeout=45000)
        else:
            session.goto("https://business.oceanengine.com/", timeout=45000)
        time.sleep(2.5)  # 对应 waitForTimeout(2500)
        j = session.fetch_json("/api/ebp/ebp_info/get_global_info", timeout=15000)
        if isinstance(j, dict) and j.get("code") == 0:
            data = j.get("data") or {}
            core_user = data.get("coreUser")
            if core_user:
                qianchuan = {"ok": True, "user": (core_user.get("name") or "")}
        if not qianchuan.get("ok") and root_ok:
            qianchuan = {"ok": True, "user": fallback_user}
        # 接口都未判定成功时，再直接看千川页面是否为登录态（排除登录/扫码文案）
        if not qianchuan.get("ok"):
            try:
                session.goto("https://qianchuan.jinritemai.com/", timeout=45000)
                time.sleep(2.5)
                txt = str(session.text() or "")
                head = txt[:800]
                neg = ("扫码登录", "请登录", "验证码", "立即登录", "账号登录")
                pos = ("千川", "推广", "工作台", "计划", "广告")
                if txt and not any(w in head for w in neg) and any(w in txt for w in pos):
                    qianchuan = {"ok": True, "user": fallback_user}
            except Exception:
                pass
    except Exception as e:  # noqa: BLE001
        qianchuan["error"] = str(e)[:160]
    # 主体账号信息随登录结果一并返回/落盘（即使未登录也记录识别到的组织，便于判断）
    qianchuan["orgs"] = orgs
    qianchuan["ebpid"] = ebpid
    qianchuan["org_name"] = primary_org_name or (orgs[0]["org_name"] if orgs else "")

    # ---- 罗盘 ----
    compass = {"ok": False}
    if check_compass:
        try:
            session.goto(COMPASS_URL, timeout=45000)
            time.sleep(4)  # 对应 waitForTimeout(4000)
            t = session.text() or ""
            compass["ok"] = _LOGIN_TEXT in t and not any(w in t[:400] for w in _LOGIN_NEG)
        except Exception as e:  # noqa: BLE001
            compass["error"] = str(e)[:160]
    else:
        compass = dict(cached_compass)

    out = {
        "qianchuan": qianchuan,
        "compass": compass,
        "checkedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        ),
    }

    parent = os.path.dirname(out_json)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return out


def probe_login(session) -> dict:
    """只读登录探针：**不打开任何页面、不导航**，仅读取浏览器当前 cookie 罐判断登录态。

    供后台监控循环调用。返回 {compass:bool, qianchuan:bool, user:str, error:str}。
    零副作用：不会刷新/新开标签页，绝不打断用户操作。

    判定依据（cookie 名）：
      - 罗盘 compass：存在 jinritemai 域的登录会话 cookie（sessionid / sid_guard 等）
      - 千川 qianchuan：存在 oceanengine / byte 域的登录 cookie（sessionid / sid 等）
    """
    result = {"compass": False, "qianchuan": False, "user": "", "error": ""}
    try:
        # 读浏览器当前 cookie 罐。因为同一时刻只有一个 profile 在前台（单 Chrome 串行），
        # 这里读到的就是当前账户的登录态，无需按 contextId 区分。
        cookies = session.page.cookies(all_domains=True) or []
    except Exception as e:
        result["error"] = "读 cookie 失败:" + str(e)[:100]
        return result

    # 只认「真正的登录会话」cookie。注意 ttwid / s_v_web_id / csrf / bd_ticket 等都是
    # 游客态也会有的防伪 cookie，绝不能当登录依据——否则未登录也会误判为已登录。
    _LOGIN_COOKIES = ("sessionid", "sessionid_ss", "sid_guard", "sid_tt",
                      "passport_auth_status", "passport_auth_status_ss", "sessionid_guard",
                      "sso_uid_tt", "sso_uid_tt_ss", "uid_tt", "uid_tt_ss")
    compass_hosts = ("jinritemai.com",)
    qc_hosts = ("oceanengine.com", "bytedance.com", "toutiao.com")

    def _hit(hosts):
        found = set()
        for c in cookies:
            dom = (c.get("domain") or "").lower()
            nm = (c.get("name") or "").lower()
            val = str(c.get("value") or "")
            if not val:
                continue
            # 精确匹配登录 cookie 名（nm 可能带前缀，用 endswith/包含判断）
            if any(h in dom for h in hosts) and any(t == nm or t in nm for t in _LOGIN_COOKIES):
                found.add(nm)
        return len(found) >= 1, found

    try:
        ok_c, found_c = _hit(compass_hosts)
        result["compass"] = ok_c
        ok_q, found_q = _hit(qc_hosts)
        result["qianchuan"] = ok_q
        # 无法从 cookie 直接拿用户名；留空，前端显示已登录即可
        if not ok_c and not ok_q:
            result["error"] = ""  # 未登录不是错误
        result["detail"] = {"compass": sorted(found_c), "qianchuan": sorted(found_q)}
    except Exception as e:
        result["error"] = str(e)[:120]
    return result
