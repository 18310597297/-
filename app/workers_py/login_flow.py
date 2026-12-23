"""可复用的登录流程：为某个账号拉起可见 Chrome，等待人工登录千川+罗盘，登录态写入 profile。

供 `/api/accounts/{account}/login` 端点与命令行共用。返回 {ok, compass, qianchuan, user, checkedAt}。
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

COMPASS = "https://compass.jinritemai.com/shop/merchandise-traffic"
LOGIN_NEG = ("扫码登录", "请登录", "登录已过期", "手机登录", "邮箱登录", "发送验证码")


def _qc_url(ebpid: str) -> str:
    return ("https://business.oceanengine.com/ebp/account-manage/ecp/bidding/universe/uni"
            f"?ebpid={ebpid}")


def _text(pp) -> str:
    try:
        return pp.run_js("return document.body?document.body.innerText:''") or ""
    except Exception:
        return ""


def _compass_ok(pp) -> bool:
    t = _text(pp)
    return ("商品卡列表" in t) and not any(w in t[:500] for w in LOGIN_NEG)


def _qianchuan(pp):
    try:
        # 用 XHR 而非 fetch：站点安全 SDK 挂在 XHR 上自动补签名（罗盘 a_bogus / 千川 csrf）
        raw = pp.run_js(
            "return new Promise(function(res){try{var x=new XMLHttpRequest();"
            "x.open('GET','/api/ebp/ebp_info/get_global_info',true);x.timeout=15000;"
            "x.onload=function(){res(x.responseText||'ERR')};"
            "x.onerror=function(){res('ERR')};x.ontimeout=function(){res('ERR')};x.send(null);"
            "}catch(e){res('ERR')}})"
        )
        j = json.loads(raw)
        cu = (j.get("data") or {}).get("coreUser")
        return bool(j.get("code") == 0 and cu), (cu or {}).get("name")
    except Exception:
        return False, None


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def login_account(session, ebpid: str, timeout: int = 300) -> dict:
    """拉起可见会话并等待登录（阻塞）。调用方需保证 session 为 headless=False。

    返回 {ok, compass, qianchuan:{ok,user}, checkedAt}
    """
    page = session.start().page
    page.get(COMPASS, timeout=45)
    try:
        new_tab = getattr(session, "new_tab", None)
        qtab = new_tab(_qc_url(ebpid)) if callable(new_tab) else page.new_tab(_qc_url(ebpid))
    except Exception:
        qtab = page

    deadline = time.time() + max(30, int(timeout))
    while time.time() < deadline:
        time.sleep(4)
        try:
            c_ok = _compass_ok(page)
            q_ok, q_user = _qianchuan(qtab)
        except Exception:
            continue
        if c_ok and q_ok:
            return {
                "ok": True,
                "compass": True,
                "qianchuan": {"ok": True, "user": q_user},
                "checkedAt": _now(),
            }
    return {
        "ok": False,
        "compass": _compass_ok(page),
        "qianchuan": dict(zip(("ok", "user"), _qianchuan(qtab))),
        "checkedAt": _now(),
        "timeout": True,
    }
