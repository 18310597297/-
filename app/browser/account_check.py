"""账户级执行校验：从 ebp 账户中心「访问」SSO 进入指定广告户，
打开它自己的千川「全域投放」页，读取该户是否能投全域、有没有计划。只读。

用途：组织级取数接口只返回"有计划"的户；对没出现的户（0 计划），
用本模块逐户进入核实（暂不支持 / 无计划 / 无余额），保证「账户信息里的全部账号都执行/核对过」。
"""
from __future__ import annotations

import json
import time

ACCOUNT_URL_TMPL = "https://business.oceanengine.com/ebp/manage/account?ebpid={ebpid}&appKey=80"
UNI_PROM_URL_TMPL = "https://qianchuan.jinritemai.com/uni-prom?aavid={aavid}&ct=1&dr={begin}%2C{end}"

_CLICK_JS = """
var target=%s;var row=null;
document.querySelectorAll('tr').forEach(function(e){
  if((e.innerText||'').indexOf(target)>=0) row=e;
});
if(!row) return false;
var btn=null;
row.querySelectorAll('span,a,button,div').forEach(function(e){
  if(btn) return;
  if((e.innerText||'').trim()==='访问') btn=e;
});
if(!btn) return false;
btn.click(); return true;
"""


def check_account_uni(session, ebpid: str, aavid: str, day: str,
                      settle: float = 5.0, ebp_tab=None) -> dict:
    """SSO 进入该户 → /uni-prom → 读页面文本。

    返回 {"ok":bool, "reached":bool, "unsupported":bool, "no_data":bool,
          "no_balance":bool, "message":str}
    任何异常都返回 ok=False，不抛。
    """
    ebpid, aavid = str(ebpid or ""), str(aavid or "")
    own_ebp_tab = ebp_tab is None
    if not ebpid or not aavid:
        return {"ok": False, "reached": False, "message": "缺少 ebpid/aavid"}
    page = session.page
    before = {t.tab_id for t in page.get_tabs()}
    et = qt = None
    try:
        et = ebp_tab if ebp_tab is not None else (
            session.new_tab() if hasattr(session, "new_tab") else page.new_tab())
        et.get(ACCOUNT_URL_TMPL.format(ebpid=ebpid), timeout=45)
        time.sleep(3.5)
        clicked = et.run_js(_CLICK_JS % json.dumps(aavid), timeout=12)
        if not clicked:
            return {"ok": False, "reached": False, "message": "账户中心未找到该户的『访问』入口"}
        for _ in range(15):
            time.sleep(2)
            for t in page.get_tabs():
                u = t.url or ""
                if t.tab_id not in before and aavid in u and "qianchuan" in u:
                    qt = t
                    break
            if qt is not None:
                break
        if qt is None:
            return {"ok": False, "reached": False, "message": "SSO 未打开该户千川"}
        qt.get(UNI_PROM_URL_TMPL.format(aavid=aavid, begin=day, end=day), timeout=45)
        time.sleep(settle)
        txt = qt.run_js("return document.body.innerText") or ""
        unsupported = ("暂不支持" in txt) and ("全域投放" in txt)
        no_data = ("暂无计划" in txt) or ("暂无数据" in txt) or ("去新建" in txt and "合计" not in txt)
        msg = ("该户暂不支持商品全域投放" if unsupported
               else ("该户全域投放无计划" if no_data else "该户全域投放页已打开"))
        return {"ok": True, "reached": True, "unsupported": unsupported,
                "no_data": bool(no_data), "no_balance": ("无可用余额" in txt),
                "message": msg}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reached": False, "message": f"{type(e).__name__}: {str(e)[:120]}"}
    finally:
        if qt is not None:
            try:
                qt.close()
            except Exception:
                pass
        if own_ebp_tab and et is not None:
            try:
                et.close()
            except Exception:
                pass
