"""FastAPI 应用：任务编排 + 静态前端 + 结果查询。

阶段：fetch(千川取数) → download(罗盘下载) → upload(千川上传，需人工确认)。
浏览器操作由主进程内的 DrissionPage 直接驱动 Chrome（app/browser）。
旧的 ego-browser nodejs 子进程 worker（app/workers/*.mjs + runner.py）保留作回退。
"""
import json
import logging
import os
import queue
import shutil
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date as date_cls, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from typing import Dict, List, Optional, Set, Tuple

from pydantic import BaseModel

from . import config, issue_rules, storage
from .runner import new_task_id  # 旧 ego 回退路径仍用 new_task_id

app = FastAPI(title="巨量引擎自动化")

# 运行日志：data/logs/app.log（5MB×3 轮转），控制台输出不受影响。
_LOG = logging.getLogger("juliang")
_APP_STARTED_AT = time.time()


def _setup_file_logging() -> None:
    """挂载轮转文件日志处理器（5MB×3）；重复导入/调用不会重复添加。

    只创建一个 handler 并挂到 root（应用日志经 propagate 进入）与 uvicorn 各 logger
    （其 propagate=False），避免同一记录写多遍或日志轮转时多句柄冲突。
    """
    try:
        log_dir = config.DATA_DIR / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = str((log_dir / "app.log").resolve())
        names = ("", "uvicorn", "uvicorn.error", "uvicorn.access")
        for name in names:
            lg = logging.getLogger(name)
            if any(
                isinstance(h, RotatingFileHandler)
                and str(getattr(h, "baseFilename", "")) == log_path
                for h in lg.handlers
            ):
                _LOG.setLevel(logging.INFO)
                return
        # 详细诊断日志量较大：20MB × 5 轮转，保留最近约 100MB 日志
        fh = RotatingFileHandler(
            log_path, maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s"))
        for name in names:
            logging.getLogger(name).addHandler(fh)
        _LOG.setLevel(logging.INFO)
    except Exception:  # noqa: BLE001 - 日志失败绝不能影响服务主流程
        pass


_setup_file_logging()

# Vue 前端（Vite 构建产物）：/ 为默认入口，同时保留 /vue/。
_vue_dir = config.VUE_DIR
_vue_dir.mkdir(exist_ok=True)
app.mount("/vue", StaticFiles(directory=str(_vue_dir), html=True), name="vue")

# 运行中的后台任务：task_id -> 状态摘要（内存，前端轮询）
_JOBS: Dict[str, dict] = {}
# 启动时的零浏览器快照（accounts/quota 缓存视图）
_AUTO_SNAPSHOT: Dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()

# DrissionPage 单例 session 的创建锁：同一时刻只允许一个后台任务占用浏览器。
_SESSION_LOCK = threading.Lock()
_BROWSER_BUSY = threading.Lock()


def _close_chrome_after_probe(reason: str = "") -> None:
    """账号/罗盘探测或任务收尾：关闭本次程序使用的 Chrome（登录态已落盘保留），不残留窗口。

    程序启动的 Chrome（含后端重启前由程序启动、PID 落盘可识别的遗留 Chrome）一律立即关闭；
    若是用户手动启动的 Chrome，则只释放本次探测创建的工作标签，不关闭用户浏览器。
    """
    try:
        from .browser.session_factory import close_chrome, detach_current, is_program_owned
        if not is_program_owned():
            try:
                detach_current()
            except Exception:  # noqa: BLE001
                pass
            _LOG.info("[探测收尾] %s 结束：Chrome 非本次启动（或用户原有），已释放工作标签", reason)
            return
        res = close_chrome()
        _LOG.info("[探测收尾] %s 已关闭本次启动的 Chrome: %s", reason, res)
    except Exception as e:  # noqa: BLE001
        _LOG.warning("[探测收尾] %s 关闭 Chrome 失败: %s", reason, str(e)[:160])


def write_upload_diagnostics(task_id: str, stage: str = "") -> str:
    """写出某任务回传诊断文件并把失败分组/明细摘要写入 app.log。

    推翻待回传/失败的 upload_targets（状态、尝试次数、错误信息）与最近非成功素材记录，
    写到 data/logs/diagnostics/upload_diag_<task_id>.json，便于只凭日志定位失败原因。
    """
    try:
        from collections import Counter
        summary = {}
        try:
            summary = storage.upload_targets_summary(task_id)
        except Exception:  # noqa: BLE001
            summary = {}
        with storage.conn() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT id, product_id, advertiser_id, advertiser_name, ad_id, video_id, "
                "file_path, status, attempts, error, material_id, updated_at, "
                "issue_type, issue_code, issue_action, frozen_reason, frozen_at, retry_count, "
                "ignored_at FROM upload_targets WHERE task_id=? ORDER BY id",
                (task_id,),
            ).fetchall()]
            # 已忽略/归档的冻结项（如已删除计划）不再计入非成功与异常清单
            rows = [r for r in rows if int(r.get("ignored_at") or 0) <= 0]
            mrows = [dict(r) for r in c.execute(
                "SELECT id, product_id, advertiser_id, ad_id, video_id, file_path, "
                "status, message, created_at FROM materials WHERE task_id=? "
                "ORDER BY id DESC LIMIT 3000",
                (task_id,),
            ).fetchall()]
            plan_names = {
                str(r["ad_id"] or ""): str(r["ad_name"] or "")
                for r in c.execute(
                    "SELECT ad_id, ad_name FROM plans WHERE task_id=?", (task_id,)
                ).fetchall()
            }
            prod_names = {
                str(r["product_id"] or ""): str(r["product_name"] or "")
                for r in c.execute(
                    "SELECT product_id, product_name FROM products WHERE task_id=?", (task_id,)
                ).fetchall()
            }
        ok_statuses = {"uploaded", "verified", "skipped_already_present", "skipped"}
        non_ok = [r for r in rows if str(r.get("status") or "") not in ok_statuses]
        # 失败/异常优先排前，便于直接看最关键的
        prio = {"rejected_spec": 0, "failed": 1, "no_plan": 2, "running": 3, "pending": 4}
        non_ok.sort(key=lambda r: (prio.get(str(r.get("status") or ""), 9), int(r.get("id") or 0)))
        status_counts = dict(Counter(str(r.get("status") or "") for r in rows))
        err_groups = Counter(
            (str(r.get("status") or ""),
             ((str(r.get("error") or "").strip().splitlines() or ["(无错误信息)"])[0][:160]
              or "(无错误信息)"))
            for r in non_ok
        )
        non_ok_mats = [m for m in mrows
                       if str(m.get("status") or "") not in ok_statuses
                       and str(m.get("status") or "") != "empty"][:1000]
        # 异常分组计数与按动作聚合清单（旧数据缺 issue_type 时按状态+错误信息现算）
        retries_map = {}
        try:
            retries_map = storage.list_issue_retries(task_id)
        except Exception:  # noqa: BLE001
            retries_map = {}
        issue_type_counts: Dict[str, int] = {}
        action_items: List[dict] = []
        frozen_count = 0
        for r in non_ok:
            st = str(r.get("status") or "")
            if st in ("pending", "running"):
                continue
            err = str(r.get("error") or "")
            itype = str(r.get("issue_type") or "")
            icode = str(r.get("issue_code") or "")
            iaction = str(r.get("issue_action") or "")
            freason = str(r.get("frozen_reason") or "")
            if not itype or not icode:
                rc = int(retries_map.get(
                    (str(r.get("product_id") or ""), str(r.get("video_id") or ""), "redownload"), 0))
                cls = issue_rules.classify_upload_issue(
                    st, err,
                    file_exists=bool(r.get("file_path") and os.path.exists(str(r.get("file_path")))),
                    redownload_count=rc, retry_count=int(r.get("retry_count") or 0),
                )
                itype = itype or str(cls.get("issue_type") or "")
                icode = icode or str(cls.get("issue_code") or "")
                iaction = iaction or str(cls.get("action") or "")
                freason = freason or str(cls.get("frozen_reason") or "")
                r["issue_type"], r["issue_code"], r["issue_action"] = itype, icode, iaction
                if not freason and cls.get("frozen"):
                    r["frozen_reason"] = str(cls.get("frozen_reason") or "")
            fz = bool(int(r.get("frozen_at") or 0) > 0) or itype in (
                issue_rules.ISSUE_C, issue_rules.ISSUE_D)
            r["frozen"] = fz
            if fz:
                frozen_count += 1
            issue_type_counts[itype or "未分类"] = issue_type_counts.get(itype or "未分类", 0) + 1
            action_items.append({
                "product_id": str(r.get("product_id") or ""),
                "product_name": prod_names.get(str(r.get("product_id") or ""), ""),
                "advertiser_id": str(r.get("advertiser_id") or ""),
                "advertiser_name": str(r.get("advertiser_name") or ""),
                "ad_id": str(r.get("ad_id") or ""),
                "ad_name": plan_names.get(str(r.get("ad_id") or ""), ""),
                "video_id": str(r.get("video_id") or ""),
                "issue_type": itype,
                "issue_code": icode,
                "action": iaction or issue_rules.ACTION_MANUAL,
                "action_text": issue_rules.ACTION_TEXT.get(
                    iaction or issue_rules.ACTION_MANUAL, ""),
                "group": (issue_rules.GROUP_MANUAL if fz else issue_rules.GROUP_SELF_HEAL),
                "frozen": fz,
                "frozen_reason": str(r.get("frozen_reason") or ""),
                "error": err[:300],
            })
        action_list = issue_rules.build_action_list(action_items)
        payload = {
            "task_id": task_id,
            "stage": stage,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "summary": summary,
            "status_counts": status_counts,
            "non_success_count": len(non_ok),
            "issue_type_counts": issue_type_counts,
            "frozen_count": frozen_count,
            "self_heal_count": max(0, sum(issue_type_counts.values()) - frozen_count),
            "action_list": action_list,
            "error_groups": [
                {"status": st, "count": n, "error": err}
                for (st, err), n in err_groups.most_common(80)
            ],
            "non_success_targets": non_ok[:3000],
            "recent_materials_non_success": non_ok_mats,
        }
        out_dir = config.DATA_DIR / "logs" / "diagnostics"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"upload_diag_{task_id}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        _LOG.info(
            "[回传诊断汇总] task=%s stage=%s summary=%s 非成功目标=%d 诊断文件=%s",
            task_id, stage, json.dumps(summary, ensure_ascii=False), len(non_ok), path,
        )
        for g in payload["error_groups"][:20]:
            _LOG.warning(
                "[回传诊断分组] task=%s status=%s count=%d error=%s",
                task_id, g["status"], g["count"], g["error"],
            )
        _LOG.info(
            "[回传诊断异常分类] task=%s issue_type_counts=%s 冻结=%d 可自愈=%d 动作=%s",
            task_id, json.dumps(issue_type_counts, ensure_ascii=False), frozen_count,
            payload["self_heal_count"],
            json.dumps([
                {"action": a["action"], "group": a["group"], "count": a["count"],
                 "targets": len(a["targets"])}
                for a in action_list
            ], ensure_ascii=False),
        )
        for r in non_ok[:40]:
            _LOG.warning(
                "[回传诊断明细] task=%s pid=%s adv=%s adv_name=%s ad=%s video=%s "
                "status=%s attempts=%s file=%s error=%s",
                task_id, r.get("product_id"), r.get("advertiser_id"),
                r.get("advertiser_name"), r.get("ad_id"), r.get("video_id"),
                r.get("status"), r.get("attempts"),
                os.path.basename(str(r.get("file_path") or "")),
                str(r.get("error") or "")[:500],
            )
        return str(path)
    except Exception as e:  # noqa: BLE001 - 诊断日志失败不能影响主流程
        _LOG.warning("[回传诊断] 写入失败 task=%s err=%s", task_id, str(e)[:200])
        return ""


def _task_out_dir(task_id: str) -> Path:
    """任务下载根目录：任务自定义目录 > 全局视频保存路径 > 默认 files/<task_id>。"""
    t = storage.get_task(task_id) or {}
    base = str(t.get("download_dir") or "").strip()
    if not base:
        base = str(getattr(config, "VIDEO_SAVE_DIR", "") or "").strip()
    root = Path(base).expanduser() if base else (config.FILES_DIR / task_id)
    if base and root.name != str(task_id):
        root = root / str(task_id)
    return root.resolve()


def _normalize_dir(raw: str) -> Path:
    """校验/创建用户选择的下载文件夹（绝对路径或相对当前项目路径）。"""
    txt = str(raw or "").strip()
    if not txt:
        raise ValueError("目录为空")
    p = Path(txt).expanduser()
    if not p.is_absolute():
        p = (Path.cwd() / p)
    p = p.resolve()
    p.mkdir(parents=True, exist_ok=True)
    if not os.access(p, os.W_OK):
        raise ValueError(f"目录不可写：{p}")
    return p


def _get_session(account: Optional[str] = None):
    """取得会话执行取数/下载/检测。

    默认 attach：若 9223 已有你在用的浏览器，就直接连它用当前账户的登录态，**不关闭**。
    若指定了具体账户且 9223 当前正在用的正是该 profile（含无 --profile-directory 的
    Default），则直接 attach 复用、不重启，保护当前登录态；否则按账户切换（会优雅重开）。
    """
    from .browser.session_factory import get_session
    # allow_attach=True：目标 profile == 当前 9223 实际在用的 profile 时，复用不重启。
    return get_session(account, headless=config.DP_HEADLESS, allow_attach=True)


def _account_name(account: Optional[str]) -> str:
    """实际账号名：显式指定优先；否则从 Chrome profile 动态选择可用的已登录账号。

    不写死账号名，也不使用虚构的默认账号；确实识别不到时返回空串。
    """
    if account:
        return str(account)
    try:
        from .browser.compass_accounts import build_profile_views
        rows = [v.to_dict() for v in build_profile_views()]
        return _default_profile_name(
            [a.get("name") for a in rows], accounts=rows) or ""
    except Exception:
        pass
    try:
        from . import chrome_profiles as profiles
        rows = profiles.list_profiles()
        if rows:
            return str(rows[0].get("name") or "")
    except Exception:
        pass
    return ""


def _qianchuan_cached(account: str) -> dict:
    """读取最近一次 /api/login-check/{account} 的千川结果（仅作默认账号排序，不冒充实时）。"""
    try:
        p = config.DATA_DIR / f"login_check_{account}.json"
        if not p.exists():
            return {}
        import json
        j = json.loads(p.read_text(encoding="utf-8"))
        qc = j.get("qianchuan") or {}
        orgs = []
        for o in (qc.get("orgs") or []):
            if not isinstance(o, dict):
                continue
            rid = str(o.get("ebpid") or o.get("rootId") or "").strip()
            if not rid:
                continue
            orgs.append({"ebpid": rid,
                         "org_name": str(o.get("org_name") or o.get("rootName") or ""),
                         "role": str(o.get("role") or o.get("roleName") or "")})
        return {"ok": bool(qc.get("ok")), "user": str(qc.get("user") or ""),
                "orgs": orgs,
                "ebpid": str(qc.get("ebpid") or ""),
                "org_name": str(qc.get("org_name") or (orgs[0]["org_name"] if orgs else "")),
                "checked_at": str(j.get("checkedAt") or "")}
    except Exception:
        return {}


def _default_profile_name(names, accounts=None) -> Optional[str]:
    """默认账号 = 当前实际且已登录的 profile；否则第一个已登录；否则当前/第一个。"""
    names = [str(n) for n in (names or []) if n]
    if not names:
        return None
    try:
        from .browser.session_factory import current_live_profile
        live = current_live_profile()
    except Exception:
        live = None
    rows = accounts or []
    if rows:
        def _key(a):
            return str(a.get("account") or a.get("name") or a.get("profile") or "")
        def _logged(a):
            return bool(a.get("compass_logged_in") or a.get("has_login"))
        def _full(a):
            # 全流程需要千川 + 罗盘；优先选最近登录检查中千川可用的账号。
            return bool(a.get("qianchuan_logged_in")) and _logged(a)
        def _reliable(a):
            # 店铺名/店铺ID已知，且额度已读到，避免默认选到未知额度/未知店铺的账号
            return bool(a.get("shop_name") or a.get("shop_id")) and \
                a.get("preview_remaining") is not None
        live_row = next((a for a in rows if _key(a) == live), None)
        if live_row and _full(live_row):
            return live or ""
        for a in rows:
            if _full(a):
                return _key(a)
        if live_row and _logged(live_row) and _reliable(live_row):
            return live or ""
        for a in rows:
            if _logged(a) and _reliable(a):
                return _key(a)
        if live_row and _logged(live_row):
            return live or ""
        for a in rows:
            if _logged(a) and (a.get("shop_name") or a.get("shop_id")):
                return _key(a)
        for a in rows:
            if _logged(a):
                return _key(a)
        if live and live in names:
            return live
    elif live and live in names:
        return live
    return names[0]


def _quota_key(account_name: str) -> str:
    """额度台账键：按 Chrome 用户(profile)独立记账，不按店铺名/店铺ID合并。"""
    try:
        from .browser.compass_identity import identity_key
        return identity_key(account_name) or ("profile:" + str(account_name))
    except Exception:
        return "profile:" + str(account_name)


def _shop_id_for(account: Optional[str]) -> str:
    """取某账号已识别的罗盘店铺ID；未识别返回空串。"""
    try:
        from .browser.compass_identity import get_identity
        name = _account_name(account) if account else ""
        ident = get_identity(name) or {}
        return str(ident.get("shop_id") or "")
    except Exception:
        return ""


def _ebpid_for(session) -> str:
    """按当前 Chrome 会话解析 ebpid；不使用固定组织号，解析不到返回空串。"""
    if not getattr(config, "EBP_AUTO", True):
        return config.DEFAULT_EBPID
    try:
        from .browser.ebp import resolve_ebpid
        return resolve_ebpid(session)
    except Exception:
        return config.DEFAULT_EBPID


def _set_job(task_id: str, **kw) -> None:
    with _JOBS_LOCK:
        job = _JOBS.setdefault(task_id, {})
        job.update(kw)
        # 新一轮任务开始（running=True）时清掉上一轮遗留的 error/trace，
        # 否则补跑成功后前端仍会读到旧 error 误判为再次失败。
        if kw.get("running") is True and "error" not in kw:
            job["error"] = ""
            job.pop("trace", None)
        job["updated_at"] = time.time()


def _get_job(task_id: str) -> Optional[dict]:
    with _JOBS_LOCK:
        return dict(_JOBS[task_id]) if task_id in _JOBS else None


def has_running_job() -> bool:
    """是否有后台任务（取数/下载/上传/商品卡等）在运行；供自动登录识别避让。"""
    with _JOBS_LOCK:
        return any(bool(j.get("running")) for j in _JOBS.values())


def _start_background(task_id: str, name: str, target, *args) -> None:
    """统一启动后台任务线程：捕获未处理异常写入日志并复位 job，避免线程静默死亡。

    各任务函数内部已有兜底；这里只处理意外逃逸异常，保证前端不会一直卡在「执行中」。
    """
    def _runner() -> None:
        try:
            target(*args)
        except Exception as e:  # noqa: BLE001
            _LOG.exception("后台任务异常 task=%s name=%s", task_id, name)
            try:
                storage.update_task(task_id, status="failed",
                                    message=f"后台任务异常：{str(e).splitlines()[0][:240]}")
            except Exception:  # noqa: BLE001
                pass
            _set_job(task_id, running=False, error=f"{type(e).__name__}: {str(e)[:300]}",
                     message=f"后台任务异常：{str(e).splitlines()[0][:160]}")

    threading.Thread(target=_runner, name=name, daemon=True).start()


def _source_label(source: Optional[str] = None) -> str:
    """下载来源中文标签，用于任务进度/消息前缀。"""
    return "[短视频榜]"


# ---------------- 下载闭环：日期范围 / 商品过滤（纯函数，便于测试） ----------------
def resolve_download_range(date_from: Optional[str] = None, date_to: Optional[str] = None,
                           today: Optional[date_cls] = None,
                           default_date: Optional[str] = None) -> Tuple[str, str]:
    """解析下载日期范围（YYYY-MM-DD）。

    - 前端传入的 `date_from` / `date_to` 始终优先（有 `date_from` 时下界按它，否则跟随 `date_to`）；
    - 未传时默认使用 `default_date`（任务的业务日期 task.date）作为单日范围；
    - 只有 `default_date` 也没传/非法时才退回昨天（业务日期单日）。
    格式非法抛 ValueError（调用方转 400）。
    """
    base = today or date_cls.today()
    yesterday = base - timedelta(days=1)

    def _parse(value: Optional[str], field_name: str) -> Optional[date_cls]:
        if value is None or str(value).strip() == "":
            return None
        try:
            return date_cls.fromisoformat(str(value).strip())
        except ValueError:
            raise ValueError(f"{field_name} 格式应为 YYYY-MM-DD")

    try:
        d_default = _parse(default_date, "default_date") or yesterday
    except ValueError:
        d_default = yesterday
    d_to = _parse(date_to, "date_to") or d_default
    d_from = _parse(date_from, "date_from") or d_to
    if d_from > d_to:
        raise ValueError("date_from 不能晚于 date_to")
    return d_from.strftime("%Y-%m-%d"), d_to.strftime("%Y-%m-%d")


def _upload_target_plans(plans: List[dict]) -> List[dict]:
    """回传目标计划：默认只取有单计划（plans.orders>0）。

    只有 config.UPLOAD_INCLUDE_ZERO_ORDER_PLANS=True 且没有有单计划时，
    才允许回退到传入的全部计划；否则返回空列表（调用方据此记录失败/no_plan 原因）。
    """
    plist = list(plans or [])
    with_orders = [p for p in plist if int(p.get("orders") or 0) > 0]
    if with_orders:
        return with_orders
    if bool(getattr(config, "UPLOAD_INCLUDE_ZERO_ORDER_PLANS", False)):
        return plist
    return []


def _upload_state_for_video(ms_list: List[dict], rs_list: List[dict],
                            target_ads: List[str]) -> str:
    """按目标计划集合逐计划校验单条视频的回传状态（失败优先展示）。

    - 任一目标计划（或 ad_id 为空的商品级记录）出现 rejected_spec/failed → 失败态；
    - 仅当所有目标计划都存在成功素材（uploaded/verified/skipped_already_present）才算完成；
    - 目标计划未全部成功时，有 planned/dry_run → planned，否则 pending；
    - 没有目标计划（无有单计划）时，按现有素材/结果状态回退判定。
    """
    xs = list(ms_list or []) + list(rs_list or [])
    tset = {str(a) for a in (target_ads or []) if str(a)}

    def _relevant(x: dict) -> bool:
        if not tset:
            return True
        ad = str(x.get("ad_id") or "")
        return (not ad) or (ad in tset)

    sts = [str(x.get("status") or "") for x in xs if _relevant(x)]
    if any(x == "rejected_spec" for x in sts):
        return "rejected_spec"
    if any(x == "failed" for x in sts):
        return "failed"
    ok_statuses = ("uploaded", "verified", "skipped_already_present", "skipped")
    if tset:
        ok_ads = {str(x.get("ad_id") or "") for x in xs
                  if str(x.get("status") or "") in ok_statuses and str(x.get("ad_id") or "")}
        if all(a in ok_ads for a in tset):
            has_up = any(str(x.get("status") or "") in ("uploaded", "verified")
                         and str(x.get("ad_id") or "") in tset for x in xs)
            return "uploaded" if has_up else "skipped_already_present"
        if any(x in ("planned", "dry_run") for x in sts):
            return "planned"
        return "pending"
    if any(x in ("uploaded", "verified") for x in sts):
        return "uploaded"
    if any(x in ("skipped_already_present", "skipped") for x in sts):
        return "skipped_already_present"
    if any(x in ("planned", "dry_run") for x in sts):
        return "planned"
    return "pending"


def filter_download_pids(all_pids: List[str], requested: Optional[List[str]]) -> Tuple[List[str], List[str]]:
    """按前端选中的 product_ids 过滤（保持任务商品顺序）。

    返回 (selected, unknown)：
      - `requested` 为空/None → 全部商品（selected = all_pids）；
      - unknown 为请求了但不在任务里的商品 ID（调用方据此 400）。
    """
    base: List[str] = []
    seen: Set[str] = set()
    for p in all_pids or []:
        pid = str(p or "")
        if not pid or pid in seen:
            continue
        seen.add(pid)
        base.append(pid)
    wanted = [str(x).strip() for x in (requested or []) if str(x or "").strip()]
    if not wanted:
        return base, []
    wanted_set = set(wanted)
    selected = [p for p in base if p in wanted_set]
    unknown = [p for p in wanted if p not in seen]
    return selected, unknown


# ---------------- 账户/账号总览（取数时落盘，供前端展示） ----------------
def _roster_path() -> Path:
    return (config.DATA_DIR / "account_roster.json").resolve()


def _qianchuan_profiles() -> List[str]:
    """人工分类为「巨量(qianchuan)」的主账号 profile 名列表。"""
    try:
        cp = (config.DATA_DIR / "account_classes.json").resolve()
        if cp.exists():
            classes = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(classes, dict):
                return [str(k).strip() for k, v in classes.items()
                        if str(v) == "qianchuan" and str(k or "").strip()]
    except Exception:  # noqa: BLE001
        pass
    return []


def _infer_task_main_account(task_id: str, task_row: Optional[dict] = None,
                             job: Optional[dict] = None) -> str:
    """判断任务对应的巨量主账号，用于旧任务主账号丢失时的证据回填。

    证据优先级：
    1. tasks.account 已落库值 / 当前内存 job.account；
    2. 同业务日期 account_roster.json 记录的主账号（最可靠）；
    3. 本任务视频记录里出现过、且人工分类为「巨量(qianchuan)」的唯一账号
       （videos.account 保存了执行下载时的账号，可还原历史任务）；
    4. account_roster.json 最近一次主账号（roster 只保留最新一次，仅作兜底）；
    5. 人工只配置了一个巨量账号时使用该账号。
    多个巨量账号且无任何任务级证据时返回空串，不随意猜测。
    """
    row = task_row if isinstance(task_row, dict) else (storage.get_task(task_id) or {})
    raw_acc = str((row or {}).get("account") or "").strip()
    if raw_acc:
        return raw_acc
    if isinstance(job, dict):
        jacc = str(job.get("account") or "").strip()
        if jacc:
            return jacc
    task_date = str((row or {}).get("date") or "")
    roster = load_account_roster()
    roster_acc = str((roster or {}).get("account") or "").strip() if isinstance(roster, dict) else ""
    if roster_acc and task_date and str((roster or {}).get("date") or "") == task_date:
        return roster_acc
    qc = _qianchuan_profiles()
    qc_set = set(qc)
    try:
        seen = {str(v.get("account") or "").strip()
                for v in storage.list_videos(task_id)
                if str(v.get("account") or "").strip()}
        hit = sorted(seen & qc_set)
        if len(hit) == 1:
            return hit[0]
    except Exception:  # noqa: BLE001
        pass
    if roster_acc and (roster_acc in qc_set or not qc):
        return roster_acc
    if len(qc) == 1:
        return qc[0]
    return ""


def load_account_roster() -> Optional[dict]:
    p = _roster_path()
    if not p.exists():
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_account_roster(account: Optional[str], biz_date: str,
                         org_summaries: List[dict], org_accounts: List[dict],
                         account_scan: Dict[str, dict]) -> None:
    """把「主体 → 全部广告户 → 计划/有单」落盘，前端据此展示每个账号的执行覆盖情况。"""
    rows: List[dict] = []
    seen: Set[str] = set()
    for a in org_accounts:
        aid = str(a.get("advertiser_id") or "")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        sc = account_scan.get(aid) or {}
        rows.append({
            "name": a.get("name") or sc.get("name") or "",
            "advertiser_id": aid,
            "subject": a.get("subject") or "",
            "ebpid": str(a.get("ebpid") or ""),
            "org_name": a.get("org_name") or "",
            "plans": int(sc.get("plans") or 0),
            "with_orders": int(sc.get("with_orders") or 0),
            "orders": int(a.get("orders") or 0),
            "net_orders": int(a.get("net_orders") or 0),
            "cost": float(a.get("cost") or 0),
            "source": a.get("source") or "",
            "check": a.get("check"),
        })
    # 组织接口出现过、但账户中心未列出的户（口径差异）也补进来
    for aid, sc in (account_scan or {}).items():
        if aid in seen:
            continue
        seen.add(aid)
        rows.append({
            "name": sc.get("name") or "",
            "advertiser_id": aid,
            "subject": "",
            "ebpid": str(sc.get("ebpid") or ""),
            "org_name": sc.get("org_name") or "",
            "plans": int(sc.get("plans") or 0),
            "with_orders": int(sc.get("with_orders") or 0),
            "check": None,
        })
    orgs = []
    for o in org_summaries or []:
        orgs.append({"ebpid": str(o.get("ebpid") or ""),
                     "org_name": o.get("org_name") or "",
                     "error": o.get("error") or ""})
    data = {
        "updated_at": int(time.time()),
        "date": biz_date,
        "account": account or "",
        "orgs": orgs,
        "accounts": rows,
    }
    try:
        with open(_roster_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


@app.get("/api/account-roster")
def api_account_roster():
    """前端「账户/账号」总览：最近一次取数的全部主体+广告户，以及最近一次 profile 扫描摘要。"""
    from . import profile_scan
    roster = load_account_roster()
    rep = profile_scan.load_report() or {}
    scans = []
    for r in rep.get("profiles") or []:
        scans.append(profile_scan._summary(r))
    return {
        "roster": roster,
        "profiles_scan": scans,
        "scan_scanned_at": rep.get("scanned_at"),
    }


@app.get("/api/auto-collect/snapshot")
def api_auto_collect_snapshot():
    """零浏览器快照：profile 清单、登录粗判、店铺身份、额度台账。"""
    from . import auto_collect
    return auto_collect.snapshot()


@app.post("/api/auto-collect/probe")
def api_auto_collect_probe():
    """启动后台 preview 额度探测（默认受 JULIANG_STARTUP_QUOTA_SCAN 控制）。"""
    from . import auto_collect
    return auto_collect.start_background_probe()


@app.get("/api/auto-collect/probe/status")
def api_auto_collect_probe_status():
    from . import auto_collect
    return auto_collect.probe_status()


# 启动终端 PID：终端断开（父进程退出）时用于自动停止全部后台任务/浏览器并退出
_TERMINAL_PARENT_PID = 0


def _pid_alive(pid: int) -> bool:
    """判断指定 PID 是否仍存活（终端断开检测；无法判断时按存活处理避免误杀）。"""
    if not pid or int(pid) <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return True
                return int(code.value) == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _terminal_watchdog(parent_pid: int) -> None:
    """监控启动终端：一旦终端断开/父进程消失，立即停止任务与浏览器并退出进程。

    配合启动器的 Windows Job Object（终端关闭时系统直接回收子进程），
    这里覆盖直接命令行启动 uvicorn 的场景，保证终端断开后不继续执行。
    """
    while True:
        time.sleep(1.0)
        if _pid_alive(parent_pid):
            continue
        try:
            _LOG.warning(
                "[终端断开] 启动终端已断开（parent=%s），停止全部任务/浏览器并退出", parent_pid)
        except Exception:  # noqa: BLE001
            pass
        try:
            with _JOBS_LOCK:
                for _jid, _j in list(_JOBS.items()):
                    if isinstance(_j, dict):
                        _j["running"] = False
                        _j["stop_requested"] = True
                        _j["message"] = "终端已断开，任务已停止"
        except Exception:  # noqa: BLE001
            pass
        try:
            from .browser.session_factory import close_chrome as _close_chrome
            _close_chrome()
        except Exception:  # noqa: BLE001
            pass
        try:
            from . import scheduler as _sched
            _sched.stop_scheduler()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)


@app.on_event("startup")
def _startup() -> None:
    global _TERMINAL_PARENT_PID
    storage.init_db()
    # 终端断开保护：父进程（启动终端/启动器）消失即停止所有任务与浏览器并退出
    try:
        if os.environ.get("JULIANG_DISABLE_TERMINAL_WATCH", "").strip().lower() not in (
            "1", "true", "yes", "on",
        ):
            _TERMINAL_PARENT_PID = int(os.getppid() or 0)
            if _TERMINAL_PARENT_PID > 0:
                threading.Thread(
                    target=_terminal_watchdog, args=(_TERMINAL_PARENT_PID,),
                    daemon=True, name="terminal-watchdog",
                ).start()
    except Exception as e:  # noqa: BLE001
        print("[startup] terminal_watchdog 启动异常:", e)
    # 启动自动采集：零浏览器快照 + 可选后台额度探测（默认关闭，JULIANG_STARTUP_QUOTA_SCAN=1 开启）
    try:
        from . import auto_collect
        global _AUTO_SNAPSHOT
        _AUTO_SNAPSHOT = auto_collect.snapshot()
        auto_collect.start_background_probe()
    except Exception as e:
        print("[startup] auto_collect 异常:", e)
    # 自动创建 9223 Chrome 快捷方式（已存在则跳过）
    try:
        from . import chrome_profiles as profiles
        r = profiles.ensure_chrome_shortcut()
        if not r.get("ok"):
            print("[startup] 创建 9223 快捷方式失败:", r.get("error"))
    except Exception as e:
        print("[startup] ensure_chrome_shortcut 异常:", e)
    # 每日定时调度（默认关闭，见 config.DAILY_AUTO；置 JULIANG_DAILY_AUTO=1 启用）
    try:
        from . import scheduler
        scheduler.start_scheduler()
    except Exception as e:
        print("[startup] scheduler 启动异常:", e)
    # 启动后自动识别全部 profile 登录态（延迟 + 避让 + 退避重试；异常隔离，不影响启动）
    try:
        from . import login_detect
        r = login_detect.start_auto()
        print("[startup] 登录态自动识别:", r)
    except Exception as e:
        print("[startup] login_detect 启动异常:", e)


@app.on_event("shutdown")
def _shutdown() -> None:
    try:
        from . import scheduler
        scheduler.stop_scheduler()
    except Exception:
        pass
    try:
        from .browser.session_factory import shutdown_all
        shutdown_all()
    except Exception:
        pass


# ---------------- models ----------------
class CreateTaskBody(BaseModel):
    date: Optional[str] = None  # YYYY-MM-DD，默认昨天
    account: Optional[str] = None  # 用哪个账户(profile)的登录态取数；None=默认账户
    rerun: bool = False  # 补跑：复用该日期任务并重置未完成下载/异常回传（含 failed 任务）
    rerun_mode: Optional[str] = None  # 补跑范围：all（默认）| download（只补下载）| upload（只补回传）


class UploadBody(BaseModel):
    confirmed: bool = False   # 人工确认开关
    dry_run: bool = True      # 默认只规划不提交；真实提交须显式 dry_run=false
    limit: int = 20           # 单批回传的（子账号×商品）组合上限，1..QC_UPLOAD_MAX
    drain_all: bool = False   # True=本次后台任务持续处理全部待回传组合（补跑/一键回传使用），不按 limit 分批
    account: Optional[str] = None
    aavid: Optional[str] = None  # 目标广告户；None=用报表里的 advertiser_id，缺失时 config.DEFAULT_AAVID 兜底


class SettingsBody(BaseModel):
    """运行设置（data/settings.json）：并发度与视频保存路径，None/未传表示保持不变。"""
    upload_concurrency: Optional[int] = None    # 上传并发 1..6
    download_concurrency: Optional[int] = None  # 下载并发 1..8
    video_save_dir: Optional[str] = None        # 视频保存根目录；空串=恢复默认 files/<task_id>


# ---------------- 页面（多页面应用，按功能拆分） ----------------
def _new_ui_response():
    """返回 Vue 构建产物；缺失时提示先构建前端。"""
    vue_index = _vue_dir / "index.html"
    if vue_index.exists():
        return FileResponse(str(vue_index))
    raise HTTPException(503, "前端未构建：请在 frontend 目录执行 npm run build")


@app.get("/")
def index():
    return _new_ui_response()


@app.get("/history")
def history_page():
    return RedirectResponse("/#/history", status_code=307)


@app.get("/config")
def config_page():
    return RedirectResponse("/#/settings", status_code=307)


@app.get("/workflow")
def workflow_page():
    return RedirectResponse("/#/task", status_code=307)


@app.get("/task/{task_id}")
def task_page(task_id: str):
    """任务深链 → 新版结果页。"""
    return RedirectResponse(f"/#/result?task={task_id}", status_code=307)


# ---------------- 设备/会话状态 ----------------
@app.get("/api/status")
def status():
    from . import chrome_profiles as profiles
    ego_ok = os.path.exists(config.EGO_BROWSER)
    q = storage.latest_quota(config.QUOTA_LOGIN_NAME)
    profs = profiles.list_profiles()
    try:
        from .browser.compass_accounts import build_profile_views
        _views = [v.to_dict() for v in build_profile_views()]
        for _v in _views:
            _qc = _qianchuan_cached(str(_v.get("name") or ""))
            _v["qianchuan_logged_in"] = bool(_qc.get("ok"))
            _v["qianchuan_user"] = _qc.get("user") or ""
    except Exception:
        _views = []
    return {
        "driver": "drissionpage",
        "browser_path": config.DP_BROWSER_PATH,
        "browser_available": os.path.exists(config.DP_BROWSER_PATH),
        "user_data": str(profiles.user_data_dir()),
        "chrome_port": config.CHROME_PORT,
        "profile_count": len(profs),
        "headless": config.DP_HEADLESS,
        "ego_browser": config.EGO_BROWSER,
        "ego_available": ego_ok,
        "ebpid": config.DEFAULT_EBPID,
        "concurrency": config.DOWNLOAD_CONCURRENCY,
        "upload_concurrency": int(getattr(config, "UPLOAD_CONCURRENCY", 2)),
        "videos_per_product": config.VIDEOS_PER_PRODUCT,
        "videos_max": config.VIDEOS_MAX_PER_TASK,
        "default_download_dir": str(config.FILES_DIR.resolve()),
        "video_days": getattr(config, "VIDEO_DAYS", 7),
        # 下载闭环默认值（前端展示用；实际以后端请求参数为准）
        "download_default_single_day": bool(getattr(config, "DOWNLOAD_DEFAULT_SINGLE_DAY", True)),
        "download_per_product_max": int(getattr(config, "DOWNLOAD_PER_PRODUCT_MAX", 100)),
        "rank_category_path": getattr(config, "RANK_CATEGORY_PATH", ""),
        "rank_category_fallbacks": list(getattr(config, "RANK_CATEGORY_FALLBACKS", []) or []),
        "upload_max": int(getattr(config, "QC_UPLOAD_MAX", 20)),
        "upload_batch": int(getattr(config, "QC_UPLOAD_BATCH", 20)),
        "quota_login": config.QUOTA_LOGIN_NAME,
        "quota_remaining": q,
        "default_account": _default_profile_name([p.get("name") for p in profs], accounts=_views),
        "today": datetime.now().strftime("%Y-%m-%d"),
        "note": "浏览器由 DrissionPage 直接驱动 Chrome，登录态走持久化 profile。可在「账号」里新建账号并单独登录。",
    }


@app.get("/api/health")
def health():
    """轻量健康检查（供运维/监控探活）：DB、磁盘、活跃任务、运行时长与日志位置。

    不访问浏览器、不触发任何额度消耗；DB 异常时返回 503。
    """
    checks: Dict[str, object] = {}
    ok = True
    try:
        with storage.conn() as c:
            c.execute("SELECT 1").fetchone()
        checks["db"] = "ok"
    except Exception as e:  # noqa: BLE001
        checks["db"] = f"error: {str(e).splitlines()[0][:120]}"
        ok = False
    try:
        usage = shutil.disk_usage(str(config.DATA_DIR))
        free_mb = int(usage.free / (1024 * 1024))
        checks["disk_free_mb"] = free_mb
        if free_mb < 200:
            ok = False
            checks["disk_warning"] = "可用磁盘低于 200MB"
    except Exception as e:  # noqa: BLE001
        checks["disk_free_mb"] = None
        checks["disk_error"] = str(e)[:120]
    try:
        with _JOBS_LOCK:
            running_jobs = [tid for tid, j in _JOBS.items() if j.get("running")]
            job_count = len(_JOBS)
        checks["active_jobs"] = running_jobs
        checks["job_count"] = job_count
    except Exception as e:  # noqa: BLE001
        checks["active_jobs"] = []
        checks["jobs_error"] = str(e)[:120]
    checks["uptime_seconds"] = int(time.time() - _APP_STARTED_AT)
    checks["now"] = datetime.now().isoformat(timespec="seconds")
    checks["log_file"] = str((config.DATA_DIR / "logs" / "app.log").resolve())
    body = {"ok": ok, "status": ("ok" if ok else "degraded"), **checks}
    return JSONResponse(body, status_code=200 if ok else 503)


@app.get("/api/settings")
def api_get_settings():
    """读取运行设置（data/settings.json 不存在时返回 env 默认值）。"""
    return {"ok": True, **config.load_settings()}


@app.post("/api/settings")
def api_post_settings(body: SettingsBody):
    """保存运行设置：原子写 data/settings.json，并即时写回运行期配置。"""
    patch: Dict[str, object] = {}
    if body.upload_concurrency is not None:
        patch["upload_concurrency"] = body.upload_concurrency
    if body.download_concurrency is not None:
        patch["download_concurrency"] = body.download_concurrency
    if body.video_save_dir is not None:
        raw = str(body.video_save_dir or "").strip()
        if raw:
            try:
                patch["video_save_dir"] = str(_normalize_dir(raw))
            except ValueError as e:
                raise HTTPException(400, f"视频保存路径无效：{e}")
        else:
            patch["video_save_dir"] = ""
    saved = config.save_settings(patch)
    return {"ok": True, **config.apply_settings(saved)}


@app.get("/api/system/select-folder")
def api_select_folder():
    """弹出系统文件夹选择框，返回绝对路径（本地桌面应用场景）。"""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        root.update()
        path = filedialog.askdirectory(parent=root, title="选择下载文件夹")
        root.destroy()
        if not path:
            return {"ok": False, "cancelled": True}
        p = _normalize_dir(path)
        return {"ok": True, "path": str(p)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"无法打开文件夹选择框：{str(e)[:200]}")


@app.get("/api/system/open-folder")
def api_open_folder(path: str):
    """在资源管理器中打开目录（仅允许已存在的绝对目录）。"""
    try:
        p = _normalize_dir(path)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e))
    try:
        os.startfile(str(p))  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"无法打开目录：{str(e)[:160]}")
    return {"ok": True, "path": str(p)}


# ---------------- 账号分类（巨量 / 罗盘）持久化 ----------------
# 完全人工分配：用户必须在配置页把每个 Chrome profile 手动归类为「巨量」（取数/回传，含名下全部子账号）
# 或「罗盘」（视频下载时自动轮换的账号）；未手动归类的一律为「待分配」，系统不自动归组
# （auto_kind 仅作为建议字段返回，不参与分类结果）。
_ACCOUNT_CLASS_VALUES = ("qianchuan", "compass")
_ACCOUNT_CLASS_LABELS = {"qianchuan": "巨量", "compass": "罗盘", "unassigned": "待分配"}


def _account_classes_path() -> Path:
    return (config.DATA_DIR / "account_classes.json").resolve()


def _load_account_classes() -> Dict[str, str]:
    p = _account_classes_path()
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  —— 文件损坏时按未分类处理
        return {}
    out: Dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if str(k or "").strip() and str(v or "") in _ACCOUNT_CLASS_VALUES:
                out[str(k)] = str(v)
    return out


def _save_account_classes(classes: Dict[str, str]) -> Dict[str, str]:
    """原子写 data/account_classes.json（临时文件 + os.replace）。"""
    p = _account_classes_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(classes, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return classes


def _compass_profile_names() -> List[str]:
    """可用于罗盘下载/商品卡的 profile：按每个用户的罗盘登录态判定。

    - 人工分类为「罗盘」的用户始终保留（便于识别未登录并给出明确原因）；
    - 其它用户只要登录态显示已登录罗盘（身份缓存 / 最近登录检测 / 全量扫描），
      也纳入罗盘通道候选。同名/同店铺的不同用户逐个纳入，绝不因同名跳过判定。
    """
    try:
        from . import chrome_profiles as profiles
        rows = [str(p.get("name") or "") for p in profiles.list_profiles()]
    except Exception:  # noqa: BLE001
        rows = []
    try:
        from .browser.compass_identity import load_map
        idents = load_map() or {}
    except Exception:  # noqa: BLE001
        idents = {}
    scan_ok: Set[str] = set()
    try:
        from . import profile_scan
        rep = profile_scan.load_report() or {}
        for r in rep.get("profiles") or []:
            nm = str(r.get("profile") or "")
            if nm and bool((r.get("compass") or {}).get("ok")):
                scan_ok.add(nm)
    except Exception:  # noqa: BLE001
        scan_ok = set()

    def _compass_logged(nm: str) -> bool:
        if bool((idents.get(nm) or {}).get("ok")):
            return True
        if nm in scan_ok:
            return True
        try:
            fp = config.DATA_DIR / f"login_check_{nm}.json"
            if fp.exists():
                d = json.loads(fp.read_text(encoding="utf-8"))
                if bool((d.get("compass") or {}).get("ok")):
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    classes = _load_account_classes()
    out: List[str] = []
    for nm in rows:
        if not nm or nm in out:
            continue
        if classes.get(nm) == "compass" or _compass_logged(nm):
            out.append(nm)
    return out


def _resolve_compass_account(account: Optional[str] = None) -> str:
    """解析下载/商品卡要使用的罗盘账号：按用户登录态判定（含人工设为罗盘的用户）。

    显式指定且可用 → 用它；未指定 → 取第一个已登录罗盘的用户。
    没有任何可用用户时抛出明确错误。
    """
    names = _compass_profile_names()
    if not names:
        raise ValueError("没有可用的罗盘账号：请先在「账号分配」页把用于下载/商品卡的 Chrome 账号设为「罗盘」，或确认该账号已登录罗盘")
    req = str(account or "").strip()
    if req and req in names:
        return req
    return names[0]


class AccountClassBody(BaseModel):
    account: Optional[str] = None
    account_class: Optional[str] = None
    classes: Optional[Dict[str, str]] = None


@app.get("/api/account-classes")
def api_get_account_classes():
    """读取账号分类映射（profile → qianchuan/compass）。"""
    return {"ok": True, "classes": _load_account_classes()}


@app.post("/api/account-classes")
def api_post_account_classes(body: AccountClassBody):
    """保存账号分类：单条 {account, account_class} 或批量 {classes}；空值表示清除手动分类。"""
    classes = _load_account_classes()
    if body.classes is not None:
        for k, v in body.classes.items():
            name = str(k or "").strip()
            if not name:
                continue
            val = str(v or "").strip()
            if val in _ACCOUNT_CLASS_VALUES:
                classes[name] = val
            else:
                classes.pop(name, None)
    if body.account:
        name = str(body.account).strip()
        val = str(body.account_class or "").strip()
        if val in _ACCOUNT_CLASS_VALUES:
            classes[name] = val
        else:
            classes.pop(name, None)
    classes = _save_account_classes(classes)
    return {"ok": True, "classes": classes}


@app.get("/api/accounts")
def api_accounts():
    """账号清单 = 单个 Chrome 下的 profile 列表（读 Local State，权威）。

    额外附加罗盘身份/额度字段（compass_logged_in / shop_id / shop_name / quota_key /
    switchable），原有字段保持不变以兼容旧前端。
    """
    from .browser.session_factory import list_accounts, port_alive
    from . import chrome_profiles as profiles
    acc = list_accounts()
    # 罗盘身份 + 可切换性
    try:
        from .browser.compass_accounts import build_profile_views
        views = {v.profile: v for v in build_profile_views()}
    except Exception:
        views = {}
    manual_classes = _load_account_classes()
    try:
        from .browser.session_factory import get_login_state
    except Exception:  # noqa: BLE001
        get_login_state = None  # type: ignore[assignment]
    # 主体账号（组织）兜底来源：最近一次 profile 扫描结果（登录检测缓存没写主体时补全）
    scan_orgs: Dict[str, List[dict]] = {}
    try:
        from . import profile_scan
        rep = profile_scan.load_report() or {}
        for r in (rep.get("profiles") or []):
            pn = str(r.get("profile") or "")
            if not pn:
                continue
            orgs = []
            for o in (r.get("orgs") or []):
                if not isinstance(o, dict):
                    continue
                rid = str(o.get("rootId") or o.get("ebpid") or "").strip()
                if rid:
                    orgs.append({"ebpid": rid,
                                 "org_name": str(o.get("rootName") or o.get("org_name") or ""),
                                 "role": str(o.get("roleName") or o.get("role") or "")})
            if orgs:
                scan_orgs[pn] = orgs
    except Exception:  # noqa: BLE001
        scan_orgs = {}
    for a in acc:
        name = str(a.get("account") or "")
        v = views.get(name)
        if v is not None:
            a["compass_logged_in"] = bool(v.compass_logged_in)
            a["shop_id"] = v.shop_id
            a["shop_name"] = v.shop_name
            a["quota_key"] = v.quota_key
            a["switchable"] = bool(v.switchable)
            a["switch_block_reason"] = v.switch_block_reason
            a["preview_remaining"] = v.preview_remaining
            a["quota_source"] = v.quota_source
            a["last_observed_at"] = v.last_observed_at
        qc = _qianchuan_cached(name)
        qc_ok = bool(qc.get("ok"))
        qc_user = qc.get("user") or ""
        qc_checked = qc.get("checked_at") or ""
        # 后台登录监控已实时探测到的登录态优先（避免只读旧缓存文件一直显示未登录）
        if get_login_state is not None:
            try:
                st = get_login_state(name) or {}
                if st.get("qianchuan"):
                    qc_ok = True
                    qc_user = qc_user or str(st.get("user") or "")
                    qc_checked = qc_checked or str(st.get("checkedAt") or "")
                if st.get("compass") and (v is None or v.compass_logged_in):
                    a["compass_logged_in"] = True
            except Exception:  # noqa: BLE001
                pass
        qc_orgs = list(qc.get("orgs") or [])
        if not qc_orgs and scan_orgs.get(name):
            qc_orgs = scan_orgs[name]
        qc_org_name = str(qc.get("org_name") or "")
        qc_ebpid = str(qc.get("ebpid") or "")
        if qc_orgs and not qc_org_name:
            qc_org_name = str(qc_orgs[0].get("org_name") or "")
        if qc_orgs and not qc_ebpid:
            qc_ebpid = str(qc_orgs[0].get("ebpid") or "")
        a["qianchuan_logged_in"] = qc_ok
        a["qianchuan_user"] = qc_user
        a["qianchuan_checked_at"] = qc_checked
        a["qianchuan_orgs"] = qc_orgs
        a["qianchuan_org_name"] = qc_org_name
        a["qianchuan_ebpid"] = qc_ebpid
        # 主体账号展示文本：千川同名用户可能对应不同主体，必须把主体一并识别展示
        org_txt = "、".join(
            str(o.get("org_name") or o.get("ebpid") or "")
            for o in qc_orgs if (o.get("org_name") or o.get("ebpid"))
        )
        org_part = f"（主体 {org_txt}）" if org_txt else ""
        # 智能识别（只作为建议，不自动生效）：严格按真实登录态判断，不使用 has_login 猜测
        qc_on = bool(a["qianchuan_logged_in"])
        cp_on = bool(a.get("compass_logged_in"))
        if qc_on and cp_on:
            auto_kind, auto_label = "both", "千川+罗盘"
            suggest_cls, suggest_label = "qianchuan", "巨量"
            suggest_reason = (f"千川用户 {a.get('qianchuan_user') or '-'}{org_part}；"
                              f"罗盘店铺 {a.get('shop_name') or a.get('shop_id') or '-'}；"
                              "同时登录，建议优先设为巨量")
        elif qc_on:
            auto_kind, auto_label = "qianchuan", "巨量"
            suggest_cls, suggest_label = "qianchuan", "巨量"
            suggest_reason = (f"检测到千川用户 {a.get('qianchuan_user') or '-'}{org_part}，"
                              "建议设为巨量")
        elif cp_on:
            auto_kind, auto_label = "compass", "罗盘"
            suggest_cls, suggest_label = "compass", "罗盘"
            shop_txt = a.get("shop_name") or (f"店铺ID {a.get('shop_id')}" if a.get("shop_id") else "未识别店铺")
            suggest_reason = f"检测到罗盘店铺 {shop_txt}，建议设为罗盘"
        else:
            auto_kind, auto_label = "unknown", "未登录"
            suggest_cls, suggest_label = "", ""
            suggest_reason = "未检测到千川或罗盘登录，请先启动登录并完成授权"
        a["auto_kind"] = auto_kind
        a["auto_kind_label"] = auto_label
        a["suggested_class"] = suggest_cls
        a["suggested_label"] = suggest_label
        a["suggested_reason"] = suggest_reason
        a["shop_label"] = a.get("shop_name") or (f"店铺ID {a.get('shop_id')}" if a.get("shop_id") else "")
        # 完全人工分配：只有手动分类才进入巨量/罗盘分组，其余一律「待分配」
        chosen = manual_classes.get(name)
        if chosen in _ACCOUNT_CLASS_VALUES:
            a["account_kind"] = chosen
            a["account_kind_label"] = _ACCOUNT_CLASS_LABELS[chosen]
            a["account_class_manual"] = True
        else:
            a["account_kind"] = "unassigned"
            a["account_kind_label"] = _ACCOUNT_CLASS_LABELS["unassigned"]
            a["account_class_manual"] = False
        a["account_class"] = a["account_kind"]
        a["account_class_label"] = a["account_kind_label"]
    sc = profiles.shortcut_path()
    return {
        "accounts": acc,
        "default_account": _default_profile_name([a.get("account") for a in acc],
                                                 accounts=acc),
        "port": config.CHROME_PORT,
        "port_alive": port_alive(config.CHROME_PORT),
        "user_data": str(profiles.user_data_dir()),
        "shortcut": str(sc),
        "shortcut_exists": sc.exists(),
        "allow_multi_account": config.ALLOW_MULTI_ACCOUNT,
        "note": "一个 Chrome、一个端口、多个「用户配置(profile)」= 多套独立登录态；切账号即切 profile。"
                "双击桌面「巨量引擎 Chrome 9223」可自行打开该端口 Chrome 并登录，程序会自动连接它。",
    }


class ScanProfilesBody(BaseModel):
    profiles: Optional[List[str]] = None
    capture: bool = False


@app.post("/api/profiles/scan")
def api_profiles_scan(body: Optional[ScanProfilesBody] = None):
    """自动扫描当前 Chrome 里的全部 profile：登录态、千川用户、组织、账户信息、罗盘店铺。

    串行切换 profile（同一个 Chrome，不开新实例）；扫描期间占用浏览器锁。
    capture=true 时额外把 cookie/localStorage/sessionStorage 落盘（含敏感值，仅本机）。
    记录 trigger="manual"；与自动识别互斥（自动识别进行中时返回 409「识别进行中」）。
    """
    from . import profile_scan
    from . import login_detect
    if login_detect.is_running():
        raise HTTPException(409, "识别进行中")
    if not _BROWSER_BUSY.acquire(timeout=1):
        raise HTTPException(409, "浏览器正被其它任务占用，请稍后再扫描")
    try:
        r = profile_scan.start_scan((body.profiles if body else None),
                                    bool(body.capture) if body else False,
                                    on_done=_BROWSER_BUSY.release,
                                    trigger="manual")
    except Exception:
        _BROWSER_BUSY.release()
        raise
    if not r.get("ok"):
        _BROWSER_BUSY.release()
        raise HTTPException(409, r.get("message") or "无法启动扫描")
    return r


@app.get("/api/profiles/scan")
def api_profiles_scan_state():
    from . import profile_scan
    st = profile_scan.state()
    rep = profile_scan.load_report() or {}
    results = st.get("results") or []
    if not results and (rep.get("profiles") or []):
        # 服务重启后内存状态丢失：回退到上次落盘的报告（不含 cookie 值）
        results = [profile_scan._summary(r) for r in rep.get("profiles") or []]
    # 自动识别状态快照（进程内优先，重启后回退报告）
    auto = st.get("auto") or rep.get("auto") or {}
    if not auto:
        try:
            from . import login_detect
            auto = login_detect.status()
        except Exception:
            auto = {}
    return {
        "running": bool(st.get("running")),
        "total": st.get("total"),
        "done": st.get("done"),
        "current": st.get("current"),
        "started_at": st.get("started_at"),
        "finished_at": st.get("finished_at") or rep.get("scanned_at"),
        "trigger": st.get("trigger") or rep.get("trigger") or "manual",
        "stopped": bool(st.get("stopped") or rep.get("stopped")),
        "auto": auto,
        "results": results,
        "report_file": str(profile_scan.report_path()),
        "last_report_at": rep.get("scanned_at"),
    }


@app.post("/api/profiles/scan/stop")
def api_profiles_scan_stop():
    from . import profile_scan
    profile_scan.stop_scan()
    return {"ok": True}


@app.get("/api/login-detect/auto")
def api_login_detect_auto():
    """自动识别状态（只读；不会触发扫描）。

    返回 {enabled, state, reason, attempts, next_at, last_run_at, last_result_at}，
    另附 total/done/current 进度。state ∈ disabled/waiting/delayed/running/done/exhausted。
    """
    from . import login_detect
    return login_detect.status()


@app.post("/api/chrome/close")
def api_close_chrome():
    """关闭 9223 Chrome（账号识别/配置完成后释放浏览器；优雅关闭保留登录态）。"""
    with _JOBS_LOCK:
        running = [tid for tid, j in _JOBS.items() if j and j.get("running")]
    if running:
        raise HTTPException(409, "有任务正在执行，无法关闭 Chrome")
    if _BROWSER_BUSY.locked():
        raise HTTPException(409, "浏览器正被其它操作占用，请稍后再关闭")
    from .browser.session_factory import close_chrome as _close_chrome
    return _close_chrome()


@app.post("/api/chrome-shortcut")
def api_create_shortcut():
    """手动触发：创建/确认 9223 Chrome 桌面快捷方式（已存在则跳过）。"""
    from . import chrome_profiles as profiles
    return profiles.ensure_chrome_shortcut()


class CreateAccountBody(BaseModel):
    account: str  # 新 profile 的名字（将作为 --profile-directory 使用；不存在则自动创建）


@app.post("/api/accounts")
def api_create_account(body: CreateAccountBody):
    """新建账号 = 新建一个 Chrome profile。用可见 Chrome 打开一次即自动登记到 Local State，
    之后再登录 Google/罗盘/千川即可。这里只做校验并返回将要使用的 profile 名。"""
    from . import chrome_profiles as profiles
    from .browser.session_factory import get_session, release_current
    name = (body.account or "").strip()
    if not name:
        raise HTTPException(400, "账号名不能为空")
    if len(name) > 40 or any(c in name for c in '\\/:*?"<>|'):
        raise HTTPException(400, "账号名非法（≤40 字符，不能含 \\ / : * ? \" < > |）")
    # 若已存在，直接返回
    if profiles.profile_exists(name):
        return {"ok": True, "account": name, "existed": True}
    # 用该 profile 打开一次 Chrome（会创建目录并登记 Local State），随即关闭
    try:
        profiles.ensure_user_data_dir()
        s = get_session(name, headless=True)
        s.start()  # 触发 Chrome 以 --profile-directory=name 启动，从而创建并登记
        release_current()
        # 把用户输入的名字写成 profile 显示名（Chrome 默认会起"用户N"）
        profiles.set_display_name(name, name)
    except Exception as e:
        raise HTTPException(500, "创建 profile 失败：" + str(e)[:160])
    return {"ok": True, "account": name, "existed": False}


@app.delete("/api/accounts/{account}")
def api_delete_account(account: str):
    """删除账号：关闭会话、从 Local State 移除登记、删除磁盘 profile 目录（含登录态）。"""
    from . import chrome_profiles as profiles
    from .browser.session_factory import evict
    if not profiles.profile_exists(account):
        raise HTTPException(404, f"账号 {account} 不存在")
    evict(account)
    profiles.delete_profile(account)
    return {"ok": True, "account": account}


class LoginBody(BaseModel):
    ebpid: Optional[str] = None


class LaunchBody(BaseModel):
    url: Optional[str] = None      # 打开后导航到的起始页（可选，默认罗盘）
    ebpid: Optional[str] = None


@app.post("/api/accounts/{account}/launch")
def api_account_launch(account: str, body: Optional[LaunchBody] = None):
    """启动/切到指定账户：确保 9223 Chrome 跑在该账户(profile)上，立即返回（不阻塞）。

    若 9223 已是该账户则复用；若是别的账户，则优雅关闭后用该账户 profile 重开
    （登录态按 profile 持久化，重开自动带回）。之后你在这窗口里登录，程序后台只读监控。
    """
    from . import chrome_profiles as profiles
    from .browser.session_factory import launch_visible, start_monitor
    from app import config as _cfg

    if not profiles.profile_exists(account):
        raise HTTPException(404, f"账号 {account} 不存在")
    if _BROWSER_BUSY.locked():
        raise HTTPException(409, "浏览器正被其它任务占用，请稍后")
    url = (body.url if body else None)
    try:
        launch_visible(account, start_url=url)  # prefer_attach=False：确保切到目标账户
        start_monitor(account, interval=10)
        return {"ok": True, "account": account, "launched": True,
                "message": f"已打开/切换到账户 {account} 的 Chrome（端口 {_cfg.CHROME_PORT}）。"
                           "请自行登录；后台只读监控中（不刷新页面）。"}
    except Exception as e:
        raise HTTPException(500, "启动/切换账户失败：" + str(e).splitlines()[0][:200])


@app.get("/api/accounts/{account}/login-status")
def api_login_status(account: str):
    """查询后台监控到的登录态（compass/qianchuan/logged_in/running/error）。

    若当前没有监控状态，回退到最近一次 /api/login-check 的落盘结果，方便其他页面
    展示上次检测结论。
    """
    from .browser.session_factory import get_login_state
    st = get_login_state(account)
    if not st:
        try:
            fp = config.DATA_DIR / f"login_check_{account}.json"
            if fp.exists():
                d = json.loads(fp.read_text(encoding="utf-8"))
                qc = d.get("qianchuan") or {}
                cp = d.get("compass") or {}
                st = {
                    "running": False,
                    "compass": bool(cp.get("ok")),
                    "qianchuan": bool(qc.get("ok")),
                    "user": qc.get("user") or "",
                    "logged_in": bool(qc.get("ok") and cp.get("ok")),
                    "checkedAt": d.get("checkedAt"),
                    "error": "",
                    "cached": True,
                }
        except Exception:
            st = {}
    return {"account": account, **st}


@app.post("/api/accounts/{account}/login")
def api_account_login(account: str, body: Optional[LoginBody] = None):
    """（旧）阻塞式登录：由程序接管浏览器等待登录完成。保留兼容；推荐用 /launch + /login-status。"""
    from . import chrome_profiles as profiles
    from .browser.session_factory import get_session, release_current

    ebpid = (body.ebpid if body else None) or config.DEFAULT_EBPID
    if _BROWSER_BUSY.locked():
        raise HTTPException(409, "浏览器正被其它任务占用，请稍后再登录")
    if not _BROWSER_BUSY.acquire(timeout=1):
        raise HTTPException(409, "浏览器正被其它任务占用，请稍后再登录")
    try:
        release_current()
        # 用户主动登录流程：后续任务/探测收尾不得自动关闭该浏览器
        session = get_session(account, headless=False, mark_owned=False)
        from .workers_py.login_flow import login_account
        result = login_account(session, ebpid, timeout=300)
        release_current()
        return {"ok": bool(result.get("ok")), "account": account, **result}
    except Exception as e:
        raise HTTPException(500, "登录流程失败：" + str(e).splitlines()[0][:200])
    finally:
        _BROWSER_BUSY.release()


class QuotaRefreshBody(BaseModel):
    account: Optional[str] = None


def _live_refresh_one(account: str) -> dict:
    """对单个 profile 实际调用一次接口实测额度并写台账（调用方持有 _BROWSER_BUSY）。

    - 先用该 profile 自己的登录态识别店铺身份（force=True，绝不复用别的 profile 缓存）；
    - 未登录罗盘：覆盖旧身份缓存并返回未登录，不做任何额度探测/数字展示；
    - 已登录：取全新榜单 ref 真实调用一次 entity_by_ref，返回接口实际 remaining_cnt；
      不再用页面文案或旧台账数字冒充“实时值”，也不把占位值当额度。
    """
    from .browser import session_factory
    from .browser import compass_identity
    from .browser.shop_channels import _probe_remaining_by_cached_ref

    session = session_factory.switch_to_profile(account, require_identity=False)
    ident = {}
    try:
        ident = compass_identity.resolve_compass_identity(session, force=True)
        compass_identity.save_identity(account, ident)
    except Exception as e:  # noqa: BLE001
        ident = {"ok": False, "error": str(e)[:160]}
    if not ident.get("ok"):
        # 未登录罗盘：覆盖旧身份缓存，直接返回未登录，不做任何额度探测/数字展示
        try:
            compass_identity.save_identity(account, {
                "ok": False, "shop_id": None, "shop_name": None, "user_id": None})
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": False,
            "compass_logged_in": False,
            "account": account,
            "quota_key": None,
            "shop_id": None,
            "shop_name": None,
            "preview_remaining": None,
            "observed_at": int(time.time()),
            "source": "not_logged_in",
            "message": "未登录罗盘，无需探测额度",
        }
    remaining = None
    source = "unavailable"
    src2 = ""
    api_msg = ""
    try:
        rem2, src2 = _probe_remaining_by_cached_ref(
            session, getattr(session, "tab", None), ident.get("shop_id"))
        if rem2 is not None:
            remaining = int(rem2)
            source = "api"
            how = {
                "entity_ref_live": "全新 ref 实际调用接口一次",
                "entity_ref": "同店当天 ref 实际调用接口",
            }.get(src2, src2 or "接口")
            api_msg = f"接口实测成功（{how}，接口返回剩余 {remaining}）"
    except Exception as e:  # noqa: BLE001
        api_msg = "接口探测异常：" + str(e).splitlines()[0][:140]
    key = "profile:" + str(account)
    if remaining is not None:
        storage.record_quota(key, int(remaining), kind="preview",
                             note=(f"live refresh source=api probe={src2 or 'api'} "
                                   f"account={account}"))
    else:
        # 接口未返回实际值：写入“未知”状态覆盖旧残留数字（如曾被错记为 10），
        # 展示层不再显示过期/错误额度；不编造任何数字。
        storage.record_quota_unknown(
            key, kind="preview",
            note=f"source=unavailable probe=failed account={account} reason=no_actual_value")
        api_msg = api_msg or "接口未返回实际剩余额度（已标记为未知，不编造数字）"
    return {
        "ok": remaining is not None,
        "compass_logged_in": True,
        "account": account,
        "quota_key": key,
        "shop_id": ident.get("shop_id"),
        "shop_name": ident.get("shop_name"),
        "preview_remaining": remaining,
        "observed_at": int(time.time()),
        "source": source,
        "message": api_msg,
    }


@app.post("/api/quota/refresh")
def api_quota_refresh(body: Optional[QuotaRefreshBody] = None):
    """按需实时实测某个账号的罗盘额度：真实调用一次接口，返回接口实际 remaining_cnt。"""
    if not _BROWSER_BUSY.acquire(timeout=1):
        raise HTTPException(409, "浏览器正被其它任务占用，请稍后再刷新")
    probe_started = False
    try:
        from . import chrome_profiles as profiles
        account = (body.account if body else None) or (
            profiles.list_profiles()[0]["name"] if profiles.list_profiles() else "Default")
        if not profiles.profile_exists(account):
            raise HTTPException(400, f"未知账号 {account}")
        probe_started = True
        return _live_refresh_one(account)
    finally:
        try:
            if probe_started:
                _close_chrome_after_probe("quota_refresh")
        except Exception:  # noqa: BLE001
            pass
        _BROWSER_BUSY.release()


@app.post("/api/quota/refresh-all")
def api_quota_refresh_all():
    """逐个 Chrome profile 实测罗盘额度（调用接口一次拿实际值并写台账），返回每个用户的结果。"""
    if not _BROWSER_BUSY.acquire(timeout=1):
        raise HTTPException(409, "浏览器正被其它任务占用，请稍后再刷新全部额度")
    probe_started = False
    try:
        from . import chrome_profiles as profiles
        names = [str(p.get("name")) for p in profiles.list_profiles() if p.get("name")]
        if not names:
            raise HTTPException(400, "Chrome Local State 中没有读取到任何 profile")
        probe_started = True
        results: List[dict] = []
        for nm in names:
            try:
                results.append(_live_refresh_one(nm))
            except Exception as e:  # noqa: BLE001
                results.append({
                    "ok": False, "compass_logged_in": None, "account": nm,
                    "quota_key": None, "shop_id": None, "shop_name": None,
                    "preview_remaining": None, "observed_at": int(time.time()),
                    "source": "error",
                    "message": "探测失败：" + str(e).splitlines()[0][:160],
                })
        return {
            "ok": True,
            "total": len(results),
            "ok_count": sum(1 for r in results if r.get("ok")),
            "results": results,
            "refreshed_at": int(time.time()),
        }
    finally:
        try:
            if probe_started:
                _close_chrome_after_probe("quota_refresh_all")
        except Exception:  # noqa: BLE001
            pass
        _BROWSER_BUSY.release()


@app.get("/api/quota")
def api_quota():
    """罗盘额度视图：以用户(profile)为主体（accounts[]）+ 按用户登录态独立记录的额度池（pools[]）。

    额度和键统一走 compass_identity.identity_key()（profile:<profile>）；同名/同店铺的
    不同用户不合并、不跳过判定。
    保留旧字段（login_name / remaining / history）以兼容旧前端。不返回任何 cookie/token。
    """
    from .browser.compass_accounts import build_profile_views
    alias = config.QUOTA_LOGIN_NAME
    views = build_profile_views()
    accounts = [v.to_dict() for v in views]

    pools_map: Dict[str, dict] = {}
    for v in views:
        if not v.quota_key:
            continue
        p = pools_map.get(v.quota_key)
        if p is None:
            p = {
                "quota_key": v.quota_key,
                "shop_id": v.shop_id,
                "shop_name": v.shop_name,
                "profiles": [],
                "preview_remaining": v.preview_remaining,
                "detail_remaining": None,
                "last_observed_at": v.last_observed_at,
                "source": v.quota_source,
            }
            pools_map[v.quota_key] = p
        p["profiles"].append(v.profile)
        if v.preview_remaining is not None:
            p["preview_remaining"] = v.preview_remaining
        if v.last_observed_at is not None:
            p["last_observed_at"] = max(p["last_observed_at"] or 0, v.last_observed_at)
        if v.quota_source:
            p["source"] = v.quota_source
    pools = list(pools_map.values())

    # 兼容旧字段：优先默认账号的店铺额度，其次首池
    legacy_key = None
    if views:
        legacy_key = views[0].quota_key
    if not legacy_key and pools:
        legacy_key = pools[0]["quota_key"]
    legacy_remaining = storage.latest_quota(alias, kind="preview")
    if legacy_remaining is None and legacy_key:
        legacy_remaining = storage.latest_quota(legacy_key, kind="preview")

    return {
        "accounts": accounts,
        "pools": pools,
        "daily_limit": config.VIDEOS_MAX_PER_TASK,
        "auto_switch": bool(getattr(config, "AUTO_SWITCH_COMPASS", True)),
        # 兼容旧字段
        "login_name": alias,
        "remaining": legacy_remaining,
        "history": storage.quota_history(alias),
        "note": "额度按每个 Chrome 用户的罗盘登录态独立实测与记账（同名/同店铺的不同用户不合并）。"
                "视频地址每换一个不同视频扣 1。",
    }


class CleanupBody(BaseModel):
    dry_run: bool = False


@app.post("/api/identities/cleanup")
def api_identities_cleanup(body: Optional[CleanupBody] = None):
    """清理陈旧罗盘身份（安全边界：仅 data/ 内的 compass_identities.json 与 login_check_*.json）。

    - 删除 compass_identities.json 中不存在对应 Local State profile 的键；
    - 删除 data/login_check_<profile>.json 中没有对应 profile 的孤儿文件；
    - 不删除 Chrome profile 目录、Cookies、数据库、已下载视频；dry_run=true 只返回清单。
    """
    from .browser.compass_accounts import cleanup_stale_identities
    dry = bool(body.dry_run) if body is not None else False
    try:
        res = cleanup_stale_identities(dry_run=dry)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, "清理失败：" + str(e).splitlines()[0][:200])
    return {"ok": not bool(res.error), **res.to_dict()}


@app.get("/api/pool")
def api_pool():
    """账号池：每账号一个独立端口 + user-data-dir；usable=该端口已有 Chrome 在跑。"""
    from .browser import pool
    rows = pool.load_accounts()
    try:
        usable = {a.get("name") for a in pool.usable_accounts()}
    except Exception:
        usable = set()
    return {
        "accounts": [dict(a, usable=(a.get("name") in usable)) for a in rows],
        "multi_enabled": bool(getattr(config, "ALLOW_MULTI_ACCOUNT", False)),
        "file": str(getattr(config, "MULTI_ACCOUNTS_FILE", "")),
    }


@app.post("/api/pool")
def api_pool_save(body: dict):
    """保存账号池。body: {"accounts":[{"name","port","user_data_dir","enabled"}]}"""
    from .browser import pool
    rows = body.get("accounts") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise HTTPException(400, "accounts 必须是数组")
    pool.save_accounts(rows)
    return {"ok": True, "accounts": pool.load_accounts()}


@app.get("/api/instances")
def api_instances():
    """多开实例（每个=独立 Chrome：独立端口+独立 user-data-dir）。

    附带该实例的等待登录状态与最近一次抓取摘要（cookie 数量/登录用户/店铺），
    **不返回 cookie 值**（完整内容只落盘在 data/instance_sessions/）。
    """
    from . import instances, instance_sessions
    rows = instances.list_instances()
    for r in rows:
        name = str(r.get("name"))
        r["login"] = instance_sessions.get_state(name)
        r["session"] = instance_sessions.session_summary(name)
    return {"instances": rows,
            "multi_enabled": bool(getattr(config, "ALLOW_MULTI_ACCOUNT", False))}


@app.post("/api/instances/{name}/wait-login")
def api_instance_wait_login(name: str, body: Optional[dict] = None):
    """打开实例 Chrome 并等待用户登录；登录成功后自动抓取 cookie/店铺信息落盘。

    立即返回，前端轮询 /api/instances/{name}/login-status 查看进度。
    """
    from . import instance_sessions
    try:
        timeout = int((body or {}).get("timeout") or 600)
    except Exception:
        timeout = 600
    timeout = max(60, min(3600, timeout))
    try:
        return instance_sessions.start_wait_login(name, timeout=timeout)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/api/instances/{name}/login-status")
def api_instance_login_status(name: str):
    from . import instance_sessions
    try:
        instance_sessions._row(name)  # noqa: SLF001 - 复用存在性校验
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"name": name,
            "state": instance_sessions.get_state(name),
            "session": instance_sessions.session_summary(name)}


@app.post("/api/instances/{name}/capture")
def api_instance_capture(name: str, body: Optional[dict] = None):
    """立即抓取一次（不等待）：cookie + localStorage + 登录用户 + 罗盘店铺。

    若实例 Chrome 未启动，默认会先启动（launch=true）。只读，不改登录态。
    """
    from . import instance_sessions
    launch = bool((body or {}).get("launch", True))
    try:
        summ = instance_sessions.capture_instance(name, launch=launch, navigate=True)
        return {"ok": True, "session": summ}
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, "抓取失败：" + str(e).splitlines()[0][:200])


@app.post("/api/instances/{name}/stop-wait")
def api_instance_stop_wait(name: str):
    from . import instance_sessions
    return instance_sessions.stop_wait_login(name)



@app.post("/api/instances")
def api_instance_create(body: dict):
    from . import instances
    try:
        r = instances.create_instance(body.get("name"), body.get("port"), body.get("user_data_dir"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, **r}


@app.post("/api/instances/{name}")
def api_instance_update(name: str, body: dict):
    from . import instances
    try:
        r = instances.update_instance(name, new_name=body.get("new_name"),
                                      port=body.get("port"), enabled=body.get("enabled"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, **r}


@app.delete("/api/instances/{name}")
def api_instance_delete(name: str, delete_dir: bool = False):
    from . import instances
    try:
        r = instances.delete_instance(name, delete_dir=delete_dir)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True, **r}


@app.post("/api/instances/{name}/launch")
def api_instance_launch(name: str):
    from . import instances
    try:
        return instances.launch_instance(name)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/api/login-check")
def api_login_check(account: Optional[str] = None):
    """检测指定 profile 的千川、罗盘登录态（真实切换到该 profile 访问校验）。

    同时把真实检测结果 + cookie 快速探测结果合并回写 login_check_*.json，
    保证账号卡片「实时检测」后立即刷新到最新状态。
    """
    from .workers_py.check_login import check_login, probe_login
    from . import chrome_profiles as profiles
    account = account or (profiles.list_profiles()[0]["name"] if profiles.list_profiles() else "Default")
    if not profiles.profile_exists(account):
        raise HTTPException(404, f"账号 {account} 不存在")
    out_json = str((config.DATA_DIR / f"login_check_{account}.json").resolve())
    was_running = False
    probe_started = False
    if not _BROWSER_BUSY.acquire(timeout=25):
        raise HTTPException(409, "浏览器正被其它任务占用，请等待任务完成后再点实时检测")
    try:
        from .browser.session_factory import switch_to_profile, port_alive
        try:
            was_running = bool(port_alive())
        except Exception:  # noqa: BLE001
            was_running = False
        probe_started = True
        # 先确保工作标签真正切到目标 profile（require_identity=False：仅检测登录，不要求罗盘已登录）
        session = switch_to_profile(account, require_identity=False)
        ebpid = _ebpid_for(session)
        try:
            probe = probe_login(session)
        except Exception:  # noqa: BLE001
            probe = {}
        detail = check_login(session, ebpid, out_json) or {}
        # API 校验失败但 cookie 明确检测到登录时兜底（避免接口/页面改版导致误报未登录）
        qc = detail.get("qianchuan") or {}
        if not qc.get("ok") and bool(probe.get("qianchuan")):
            detail["qianchuan"] = {**qc, "ok": True,
                                   "user": str(qc.get("user") or ""),
                                   "source": "cookie"}
        cp = detail.get("compass") or {}
        if not cp.get("ok") and bool(probe.get("compass")):
            detail["compass"] = {**cp, "ok": True, "source": "cookie"}
        # 动态识别罗盘登录主体（店铺），供额度归属与下载使用
        try:
            from .browser.compass_identity import resolve_compass_identity, save_identity
            ident = resolve_compass_identity(session, force=True)
            save_identity(account, ident)
            detail["identity"] = ident
            if ident.get("ok"):
                detail["compass"] = detail.get("compass") or {}
                detail["compass"]["ok"] = True
        except Exception:  # noqa: BLE001
            pass
        detail["checkedAt"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.") + \
            f"{datetime.utcnow().microsecond // 1000:03d}Z"
        try:
            Path(out_json).write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        ok = bool(detail.get("qianchuan", {}).get("ok") and detail.get("compass", {}).get("ok"))
        return {"ok": ok, "account": account, **detail}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, "登录检测失败：" + str(e).splitlines()[0][:200])
    finally:
        try:
            # 检测结束立即关闭程序启动的 Chrome（含之前遗留的），不残留窗口
            if probe_started:
                _close_chrome_after_probe("login_check")
        except Exception:  # noqa: BLE001
            pass
        try:
            _BROWSER_BUSY.release()
        except Exception:  # noqa: BLE001
            pass


@app.get("/api/env/verify")
def api_env_verify(account: Optional[str] = None, need_compass: bool = True,
                   keep_chrome: bool = False):
    """一键验证当前环境/账号：Chrome、profile、千川、罗盘店铺、额度。

    只读为主（会导航读取页面，不消耗视频地址额度）；任何未知值返回 None/空，
    不补默认账号、不编造店铺或额度。验证通过后再允许执行后续一键流程。
    """
    with _JOBS_LOCK:
        running = [tid for tid, j in _JOBS.items() if j and j.get("running")]
    if running:
        raise HTTPException(409, "有任务正在执行，请等待完成后再验证环境")

    from . import chrome_profiles as profiles
    from .browser.session_factory import current_live_profile
    rows = profiles.list_profiles()
    if not rows:
        return {
            "ok": False, "account": account or "", "profiles": [],
            "error": "Chrome Local State 中没有读取到任何 profile；请先启动 Chrome 并登录",
            "checks": [], "checked_at": int(time.time()),
        }
    chosen = (account or "").strip() or _default_profile_name(
        [r.get("name") for r in rows]) or ""
    if not chosen or not profiles.profile_exists(chosen):
        raise HTTPException(404, f"账号/Profile {chosen or '(空)'} 不存在")

    checks: list[dict] = []
    errors: list[str] = []
    qianchuan = {"ok": False, "user": ""}
    compass = {"ok": False, "shop_id": None, "shop_name": None}
    quota = {"remaining": None, "source": "unknown"}

    def _chk(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            errors.append(f"{name}: {detail or '未通过'}")

    port_was_alive = False
    switch_to_profile = None
    live_profile_now = chosen
    probe_ok = False
    try:
        from .browser.session_factory import port_alive, switch_to_profile
        port_was_alive = bool(port_alive())
    except Exception:  # noqa: BLE001
        port_was_alive = False
    busy_acquired = False
    try:
        # 必须与账号扫描/登录检测/其它浏览器任务互斥：否则后台扫描切走 profile 或关闭
        # 工作标签，会让本次对 chosen 的检测读到别的账号或失效会话，误报“未登录”。
        busy_acquired = bool(_BROWSER_BUSY.acquire(timeout=2))
        if not busy_acquired:
            raise HTTPException(
                409,
                "浏览器正被其它任务（账号识别/登录检测/下载等）占用，请等待完成后再点「一键开始」",
            )
        if switch_to_profile is None:
            raise HTTPException(500, "浏览器切换模块不可用")
        # 千川组织缓存按 profile 区分；切账号前再清一次该端口缓存，避免沿用上一个账号的 ebpid
        try:
            from .browser import ebp as _ebp
            _ebp.clear_cache(int(config.CHROME_PORT))
        except Exception:  # noqa: BLE001
            pass
        # 与「实时检测」一致：真实切到目标 profile 并校验工作标签确实落在该 profile
        session = switch_to_profile(chosen, require_identity=False)
        from .workers_py.check_login import probe_login, check_login
        probe = probe_login(session)
        ebpid = _ebpid_for(session)
        out_json = str((config.DATA_DIR / f"login_check_{chosen}.json").resolve())
        try:
            # 即使没解析到 ebpid 也要执行登录检测（check_login 内部会自行解析/页面兜底）
            # need_compass=False（补跑回传等只涉及千川的流程）时不再打开罗盘页面检测登录
            detail = check_login(session, ebpid, out_json, check_compass=need_compass) or {}
        except Exception as e:  # noqa: BLE001
            detail = {"error": str(e)[:200]}
        qc = (detail.get("qianchuan") or {})
        cp = (detail.get("compass") or {})
        _orgs = []
        for o in (qc.get("orgs") or []):
            if not isinstance(o, dict):
                continue
            rid = str(o.get("ebpid") or o.get("rootId") or "").strip()
            if rid:
                _orgs.append({"ebpid": rid,
                              "org_name": str(o.get("org_name") or o.get("rootName") or ""),
                              "role": str(o.get("role") or o.get("roleName") or "")})
        qianchuan = {
            "ok": bool(qc.get("ok") or probe.get("qianchuan")),
            "user": str(qc.get("user") or ""),
            "source": ("api" if qc.get("ok")
                       else ("cookie" if probe.get("qianchuan") else "")),
            "orgs": _orgs,
            "ebpid": str(qc.get("ebpid") or ebpid or ""),
            "org_name": str(qc.get("org_name") or (_orgs[0]["org_name"] if _orgs else "")),
        }
        compass["ok"] = bool(cp.get("ok") or probe.get("compass"))
        # 合并兜底后的真实结论回写缓存文件，保证账号卡片与实际检测一致
        try:
            detail["qianchuan"] = {**qc, **qianchuan}
            detail["compass"] = {**cp, "ok": bool(compass["ok"])}
            Path(out_json).write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

        if need_compass:
            from .browser.compass_identity import resolve_compass_identity, save_identity
            try:
                ident = resolve_compass_identity(session, force=True)
                save_identity(chosen, ident)
                compass["shop_id"] = ident.get("shop_id")
                compass["shop_name"] = ident.get("shop_name")
                compass["ok"] = bool(compass["ok"] or ident.get("ok"))
            except Exception as e:  # noqa: BLE001
                errors.append("罗盘身份: " + str(e)[:160])

            try:
                from .browser.shop_channels import _probe_remaining_by_cached_ref
                rem_p, _src_p = _probe_remaining_by_cached_ref(
                    session, getattr(session, "tab", None), ident.get("shop_id"))
                remaining = int(rem_p) if rem_p is not None else None
                quota = {"remaining": remaining,
                         "source": ("api" if remaining is not None else "unknown")}
            except Exception as e:  # noqa: BLE001
                errors.append("额度读取: " + str(e)[:160])
        # 关闭 Chrome 前先记下当前 profile，避免关闭后 current_live_profile 读不到
        try:
            live_profile_now = current_live_profile() or chosen
        except Exception:  # noqa: BLE001
            live_profile_now = chosen
        probe_ok = bool(qianchuan.get("ok") and (qianchuan.get("orgs") or [])
                        and (not need_compass or (
                            compass.get("ok")
                            and (compass.get("shop_id") or compass.get("shop_name")))))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        errors.append("Chrome/会话: " + str(e).splitlines()[0][:200])
    finally:
        if busy_acquired:
            try:
                # 账号/罗盘探测完成：立即关闭程序启动的 Chrome 避免残留；
                # 仅一键流程串联调用（keep_chrome=True 且验证通过）时保留 Chrome 交给后续任务使用。
                if not (keep_chrome and probe_ok):
                    _close_chrome_after_probe("env_verify")
            except Exception:  # noqa: BLE001
                pass
            try:
                _BROWSER_BUSY.release()
            except Exception:  # noqa: BLE001
                pass

    # 千川主体账号自动识别：登录后必须同时读到主体（组织）；若当前所选 profile 未登录千川，
    # 自动从最近登录检测缓存里找出其它已登录千川的 profile，给出明确提示（不静默误用）。
    qianchuan_candidates: List[dict] = []
    if not (qianchuan.get("ok") and qianchuan.get("orgs")):
        try:
            for r in rows:
                nm = str(r.get("name") or "")
                if not nm or nm == chosen:
                    continue
                qc2 = _qianchuan_cached(nm)
                if not qc2.get("ok"):
                    continue
                orgs2 = qc2.get("orgs") or []
                qianchuan_candidates.append({
                    "profile": nm,
                    "user": str(qc2.get("user") or ""),
                    "orgs": orgs2,
                    "org_name": str(qc2.get("org_name") or
                                    (orgs2[0].get("org_name") if orgs2 else "")),
                    "ebpid": str(qc2.get("ebpid") or
                                 (orgs2[0].get("ebpid") if orgs2 else "")),
                })
        except Exception:  # noqa: BLE001
            qianchuan_candidates = []

    # 罗盘与千川账号隔离：若当前巨量账号没有罗盘登录态，从人工分类为「罗盘」的账号里找可用店铺。
    if need_compass and not (compass.get("ok") and (compass.get("shop_id") or compass.get("shop_name"))):
        try:
            from .browser.compass_accounts import build_profile_views
            views = {v.profile: v for v in build_profile_views()}
            classes = _load_account_classes()
            compass_names = [p for p, c in classes.items() if c == "compass"]
            for pname in compass_names:
                v = views.get(pname)
                if v and v.compass_logged_in and (v.shop_id or v.shop_name):
                    compass = {
                        "ok": True,
                        "shop_id": v.shop_id,
                        "shop_name": v.shop_name,
                        "profile": pname,
                    }
                    break
        except Exception as e:  # noqa: BLE001
            errors.append("罗盘账号检查: " + str(e)[:160])

    current = live_profile_now or chosen
    _chk("Chrome 会话", bool(current or chosen), f"当前 profile: {current or chosen}")
    qc_detail = qianchuan.get("user") or ""
    if not qianchuan.get("ok"):
        qc_detail = f"未登录或未读取到用户（请在 Chrome 9223 的「{chosen}」窗口完成千川登录"
        if not port_was_alive:
            qc_detail += "；当前未检测到 9223 专用 Chrome 在运行，若你是在普通 Chrome 登录的，程序无法读取该登录态"
        qc_detail += "）"
        if qianchuan_candidates:
            _c0 = qianchuan_candidates[0]
            _orgs0 = _c0.get("orgs") or []
            _org0 = "、".join(str(o.get("org_name") or o.get("ebpid") or "")
                              for o in _orgs0 if (o.get("org_name") or o.get("ebpid")))
            _org0_txt = f" · 主体 {_org0}" if _org0 else ""
            qc_detail += (f"；检测到其它 profile 已登录千川：{_c0.get('profile')}"
                          f"（{_c0.get('user') or '-'}{_org0_txt}），请确认「巨量主账号」是否选错")
    _chk("千川登录", bool(qianchuan.get("ok")), qc_detail)
    if qianchuan.get("ok"):
        _orgs = qianchuan.get("orgs") or []
        if _orgs:
            _orgs_txt = "、".join(
                (f"{o.get('org_name') or o.get('ebpid')}（{o.get('ebpid')}）"
                 if o.get("org_name") else str(o.get("ebpid") or ""))
                for o in _orgs if (o.get("org_name") or o.get("ebpid"))
            )
            _chk("千川主体", True, f"{len(_orgs)} 个：{_orgs_txt}")
        else:
            _chk("千川主体", False, "已登录但未自动识别到主体账号（组织/ebpid），无法确定取数主体")
    if need_compass:
        if compass.get("ok"):
            cp_name = compass.get("profile") or chosen
            cp_shop = compass.get("shop_name") or compass.get("shop_id") or ""
            _chk("罗盘登录", True, f"{cp_name} · {cp_shop}".strip(" ·"))
        else:
            _chk("罗盘登录", False, "未找到可用罗盘账号（请在「账号分配」把已登录罗盘的用户设为「罗盘」）")
        if compass.get("shop_id") or compass.get("shop_name"):
            _chk("罗盘店铺", True,
                 f"{compass.get('shop_name') or ''} {compass.get('shop_id') or ''}".strip())
        else:
            _chk("罗盘店铺", False, "未从罗盘账号读取到店铺（请确认罗盘账号已登录并识别到店铺）")
        if quota.get("remaining") is not None:
            _chk("视频地址额度", True, f"剩余 {quota['remaining']}（{quota.get('source')}）")
        else:
            checks.append({"name": "视频地址额度", "ok": False,
                           "detail": "页面未展示或未读取到，未知（不虚构）"})

    ok = bool(qianchuan.get("ok") and (qianchuan.get("orgs") or [])
              and (not need_compass or (
                  compass.get("ok") and (compass.get("shop_id") or compass.get("shop_name")))))
    return {
        "ok": ok,
        "account": chosen,
        "need_compass": bool(need_compass),
        "compass_account": compass.get("profile") or "",
        "current_profile": current,
        "profiles": [{"name": r.get("name"), "display_name": r.get("display_name"),
                      "last_used": bool(r.get("last_used"))} for r in rows],
        "qianchuan": qianchuan,
        "qianchuan_candidates": qianchuan_candidates,
        "compass": compass,
        "quota": quota,
        "checks": checks,
        "errors": errors,
        "checked_at": int(time.time()),
    }


@app.get("/api/env/verify-all")
def api_env_verify_all(restore: bool = True):
    """逐个进入 Chrome 的每个 profile，读取真实登录/店铺/额度。

    这是“每个个人资料都进去看一下”的完整预检：会串行切换 profile（切换后会重新识别
    罗盘店铺）；未登录的 profile 只记录未通过，不猜测、不补默认账号。验证结束后尽量
    恢复到验证前的 profile。耗时取决于 profile 数量，期间不允许其它任务执行。
    """
    with _JOBS_LOCK:
        running = [tid for tid, j in _JOBS.items() if j and j.get("running")]
    if running:
        raise HTTPException(409, "有任务正在执行，请等待完成后再验证全部账号")

    from . import chrome_profiles as profiles
    from .browser.session_factory import current_live_profile, switch_to_profile
    from .workers_py.check_login import probe_login
    from .browser.compass_identity import get_identity

    rows = profiles.list_profiles()
    if not rows:
        return {"ok": False, "profiles": [], "results": [],
                "error": "Chrome Local State 中没有读取到任何 profile",
                "checked_at": int(time.time())}
    original = current_live_profile() or ""
    try:
        from .browser.session_factory import port_alive
        port_was_alive = bool(port_alive())
    except Exception:  # noqa: BLE001
        port_was_alive = False
    results: list[dict] = []
    with _BROWSER_BUSY:
        for row in rows:
            name = str(row.get("name") or "")
            if not name:
                continue
            item = {
                "profile": name, "display_name": row.get("display_name") or name,
                "qianchuan": {"ok": False, "user": ""},
                "compass": {"ok": False, "shop_id": None, "shop_name": None},
                "quota": {"remaining": None, "source": "unknown"},
                "fetch_ok": False, "download_ok": False, "ok": False, "error": "",
            }
            try:
                session = switch_to_profile(name)
                probe = probe_login(session)
                item["qianchuan"] = {"ok": bool(probe.get("qianchuan")), "user": ""}
                ident = get_identity(name) or {}
                item["compass"] = {
                    "ok": bool(ident.get("ok")),
                    "shop_id": ident.get("shop_id"),
                    "shop_name": ident.get("shop_name"),
                }
                if ident.get("ok"):
                    remaining = None
                    try:
                        from .browser.shop_channels import _probe_remaining_by_cached_ref
                        rem_p, _src_p = _probe_remaining_by_cached_ref(
                            session, getattr(session, "tab", None), ident.get("shop_id"))
                        remaining = int(rem_p) if rem_p is not None else None
                    except Exception:  # noqa: BLE001
                        remaining = None
                    item["quota"] = {
                        "remaining": remaining,
                        "source": ("api" if remaining is not None else "unknown"),
                    }
                item["fetch_ok"] = bool(item["qianchuan"]["ok"])
                item["download_ok"] = bool(item["compass"]["ok"]
                                           and (item["compass"]["shop_id"] or item["compass"]["shop_name"]))
                item["ok"] = bool(item["fetch_ok"] and item["download_ok"])
            except Exception as e:  # noqa: BLE001
                item["error"] = str(e).splitlines()[0][:200]
            results.append(item)

    # 罗盘/账号全部探测结束：立即关闭程序启动的 Chrome（登录态已落盘），不残留窗口
    _close_chrome_after_probe("env_verify_all")

    reliable = [r for r in results if r.get("ok") and r.get("quota", {}).get("remaining") is not None]
    best = reliable[0] if reliable else next((r for r in results if r.get("ok")), None)
    return {
        "ok": any(r.get("ok") for r in results),
        "best_account": (best or {}).get("profile"),
        "current_profile": current_live_profile() or original,
        "profiles": [{"name": r.get("name"), "display_name": r.get("display_name"),
                      "last_used": bool(r.get("last_used"))} for r in rows],
        "results": results,
        "checked_at": int(time.time()),
    }


# ---------------- 任务 ----------------
@app.get("/api/tasks")
def api_list_tasks(limit: int = 200):
    """任务列表（默认最近 200 条，支持 limit 查询用于任务批量清理）。"""
    n = max(1, min(int(limit or 200), 1000))
    return storage.list_tasks(n)


# 回传结果状态 → 「子账号」视图计数桶（uploaded/skipped/rejected_spec/failed/pending）。
# skipped_ambiguous = 历史视频子账号归属不明而被跳过，与「跳过已存在」同为未回传，合并计为 skipped。
_UPLOAD_STATUS_BUCKET = {
    "uploaded": "uploaded",
    "skipped_already_present": "skipped",
    "skipped_ambiguous": "skipped",
    "rejected_spec": "rejected_spec",
    "failed": "failed",
    "planned": "pending",
}


def _advertiser_summary(task_id: str, job: Optional[dict],
                        video_stats: Optional[List[dict]] = None) -> List[dict]:
    """「子账号」视图聚合（任务详情透出；不新增接口，前端只渲染不再二次计算）。

    数据来源全部是已有数据，算法只在这里写一次：
    - plans 表：每个子账号的计划数（按 ad_id 去重）
    - products 表：子账号名称 / 商品名称（历史任务可能没有名称，前端回退显示 ID）
    - videos 表：`storage.video_stats_by_advertiser` 的「子账号 → 商品 → 视频数」
    - job.upload.results：回传状态计数（uploaded/skipped/rejected_spec/failed/planned）

    归属不明的数据（advertiser_id 为空）单独成一行，不并入其它子账号，避免串户。
    排序：计划数倒序 → 视频数倒序 → 子账号 ID。
    """
    names: Dict[str, str] = {}
    plan_ads: Dict[str, set] = {}
    product_names: Dict[str, str] = {}
    for p in storage.list_product_advertisers(task_id):
        pid = str(p.get("product_id") or "")
        adv = str(p.get("advertiser_id") or "")
        if pid and p.get("product_name"):
            product_names.setdefault(pid, str(p.get("product_name") or ""))
        if adv and str(p.get("advertiser_name") or ""):
            names.setdefault(adv, str(p.get("advertiser_name") or ""))
    for pl in storage.list_plans(task_id):
        adv = str(pl.get("advertiser_id") or "")
        ad_id = str(pl.get("ad_id") or "")
        if ad_id:
            plan_ads.setdefault(adv, set()).add(ad_id)
        if adv and str(pl.get("advertiser_name") or ""):
            names.setdefault(adv, str(pl.get("advertiser_name") or ""))

    rows: Dict[str, dict] = {}

    def _adv(adv: str) -> dict:
        """按子账号取（或建）汇总行；同一子账号的全部明细都累加到这一行。"""
        item = rows.get(adv)
        if item is None:
            item = {"advertiser_id": adv, "advertiser_name": names.get(adv, ""),
                    "plan_count": 0, "product_count": 0, "video_count": 0, "video_bytes": 0,
                    "uploaded": 0, "skipped": 0, "rejected_spec": 0, "failed": 0,
                    "pending": 0, "products": {}}
            rows[adv] = item
        return item

    def _prod(item: dict, pid: str) -> dict:
        """按商品取（或建）该子账号下的商品小计行。"""
        prods = item["products"]
        p = prods.get(pid)
        if p is None:
            p = {"product_id": pid, "product_name": product_names.get(pid, ""),
                 "video_count": 0, "video_bytes": 0, "uploaded": 0, "skipped": 0,
                 "rejected_spec": 0, "failed": 0, "pending": 0}
            prods[pid] = p
        return p

    # 取数商品先全部建档，保证「每个商品ID」都出现在子账号视图里（即使还没下载视频）
    for p in storage.list_product_advertisers(task_id):
        pid = str(p.get("product_id") or "")
        adv = str(p.get("advertiser_id") or "")
        if not pid:
            continue
        item = _adv(adv)
        if not item["advertiser_name"] and str(p.get("advertiser_name") or ""):
            item["advertiser_name"] = str(p.get("advertiser_name") or "")
        _prod(item, pid)

    for adv, ids in plan_ads.items():
        _adv(adv)["plan_count"] = len(ids)

    for v in (video_stats if video_stats is not None
              else storage.video_stats_by_advertiser(task_id)):
        adv = str(v.get("advertiser_id") or "")
        pid = str(v.get("product_id") or "")
        item = _adv(adv)
        if not item["advertiser_name"] and v.get("advertiser_name"):
            item["advertiser_name"] = str(v.get("advertiser_name") or "")
        n = int(v.get("video_count") or 0)
        b = int(v.get("video_bytes") or 0)
        item["video_count"] += n
        item["video_bytes"] += b
        if pid:
            p = _prod(item, pid)
            p["video_count"] += n
            p["video_bytes"] += b

    # 回传状态计数：job 结果 + materials 持久化状态合并去重（服务重启后仍准确）
    seen_up: Set[Tuple[str, str, str, str, str]] = set()

    def _count_upload(adv: str, pid: str, ad_id: str, video_id: str,
                      file_name: str, status: str) -> None:
        bucket = _UPLOAD_STATUS_BUCKET.get(str(status or ""))
        if not bucket:
            return
        vid = str(video_id or "") or os.path.splitext(os.path.basename(str(file_name or "")))[0]
        key = (adv, pid, ad_id, vid, str(status or ""))
        if key in seen_up:
            return
        seen_up.add(key)
        item = _adv(adv)
        item[bucket] += 1
        if pid:
            _prod(item, pid)[bucket] += 1

    upload = (job or {}).get("upload") or {}
    for r in upload.get("results") or []:
        _count_upload(str(r.get("advertiser_id") or ""), str(r.get("product_id") or ""),
                      str(r.get("ad_id") or ""), str(r.get("video_id") or ""),
                      str(r.get("file") or ""), str(r.get("status") or ""))
    for m in storage.list_materials(task_id):
        _count_upload(str(m.get("advertiser_id") or ""), str(m.get("product_id") or ""),
                      str(m.get("ad_id") or ""), str(m.get("video_id") or ""),
                      str(m.get("file_path") or m.get("name") or ""),
                      str(m.get("status") or ""))

    out: List[dict] = []
    for item in rows.values():
        prods = sorted(item.pop("products").values(),
                       key=lambda x: (-int(x["video_count"] or 0), -int(x["uploaded"] or 0),
                                      x["product_id"]))
        item["product_count"] = len(prods)
        item["products"] = prods
        out.append(item)
    return sorted(out, key=lambda x: (-int(x["plan_count"] or 0), -int(x["video_count"] or 0),
                                      x["advertiser_id"]))


def _flow_status_badge(status: str) -> str:
    s = str(status or "").lower()
    if s in ("done", "complete", "uploaded", "verified"):
        return "done"
    if s in ("partial", "quota_limited", "planned"):
        return "warn"
    if s in ("failed",):
        return "failed"
    return "pending"


def _adv_parent_org_maps() -> Tuple[Dict[str, dict], Dict[str, str]]:
    """子账号 → 直接上级千川组织（ebpid/org_name）映射，全部来自取数落盘数据。

    org_accounts.json 保存每个广告户的 ebpid/org_name；account_roster.json 的 accounts/orgs
    作为补充。都是动态读取，不写死任何账号或组织。
    """
    adv_org: Dict[str, dict] = {}
    ebp_org: Dict[str, str] = {}
    try:
        p = (config.DATA_DIR / "org_accounts.json").resolve()
        if p.exists():
            raw = json.loads(p.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict):
                for aid, info in raw.items():
                    if not isinstance(info, dict) or not str(aid or "").strip():
                        continue
                    aid_s = str(aid).strip()
                    eb = str(info.get("ebpid") or "").strip()
                    on = str(info.get("org_name") or "").strip()
                    rec = adv_org.setdefault(aid_s, {})
                    if eb and not rec.get("ebpid"):
                        rec["ebpid"] = eb
                    if on and not rec.get("org_name"):
                        rec["org_name"] = on
                    if eb and on:
                        ebp_org.setdefault(eb, on)
    except Exception:  # noqa: BLE001
        pass
    try:
        roster = load_account_roster() or {}
        if isinstance(roster, dict):
            for o in (roster.get("orgs") or []):
                if isinstance(o, dict):
                    eb = str(o.get("ebpid") or "").strip()
                    on = str(o.get("org_name") or "").strip()
                    if eb and on:
                        ebp_org.setdefault(eb, on)
            for a in (roster.get("accounts") or []):
                if not isinstance(a, dict):
                    continue
                aid_s = str(a.get("advertiser_id") or "").strip()
                if not aid_s:
                    continue
                eb = str(a.get("ebpid") or "").strip()
                on = str(a.get("org_name") or "").strip()
                rec = adv_org.setdefault(aid_s, {})
                if eb and not rec.get("ebpid"):
                    rec["ebpid"] = eb
                if on and not rec.get("org_name"):
                    rec["org_name"] = on
                if eb and on:
                    ebp_org.setdefault(eb, on)
    except Exception:  # noqa: BLE001
        pass
    return adv_org, ebp_org


def _build_product_flows(task_id: str) -> dict:
    """任务详情「商品全流程」：每个商品ID一条，覆盖 取数→商品卡→下载→回传，并带全部视频。

    业务口径：商品归属按取数映射 (advertiser_id, product_id)，不按罗盘店铺；
    商品范围取 products / plans / downloads / compass_cards / videos / materials 的并集，
    保证取数里每一个商品 ID 都会出现在前端，即使它还没有视频或回传记录。
    """
    # 目标状态与素材成功记录校准：避免历史 pending 目标明明已传成功却一直显示待传
    storage.reconcile_upload_targets_from_materials(task_id)
    adv_rows = storage.list_product_advertisers(task_id)
    prod_rows = storage.list_products(task_id)
    plans = storage.list_plans(task_id)
    dl_rows = {str(d.get("product_id") or ""): d for d in storage.list_downloads(task_id)}
    card_rows = {str(c.get("product_id") or ""): c for c in storage.list_compass_cards(task_id)}
    videos = storage.list_videos(task_id)
    materials = storage.list_materials(task_id)
    job = _get_job(task_id) or {}
    # 主账号：任务落库值 → job → 同日期 roster → 本任务视频归属中的巨量账号 → roster/唯一巨量账号兜底
    task_row = storage.get_task(task_id) or {}
    main_account = _infer_task_main_account(task_id, task_row, job)
    if main_account and not str(task_row.get("account") or "").strip():
        try:
            storage.update_task(task_id, account=main_account)
        except Exception:  # noqa: BLE001
            pass
    up_job = job.get("upload") or {}
    up_results = list(up_job.get("results") or [])
    adv_org_map, ebp_org_map = _adv_parent_org_maps()

    # 回传目标异常元数据（issue_type/frozen/重试次数）索引：用于前端展示分类与可自愈/冻结分组
    try:
        upload_targets = storage.list_upload_targets(task_id)
    except Exception:  # noqa: BLE001
        upload_targets = []
    try:
        retries_map = storage.list_issue_retries(task_id)
    except Exception:  # noqa: BLE001
        retries_map = {}
    tgt_by_pid_vid: Dict[Tuple[str, str], list] = {}
    tgt_by_pid_adv_vid: Dict[Tuple[str, str, str], list] = {}
    # 已忽略/归档的计划目标：不计入异常分类，并从该视频的目标计划集合里剔除（不再显示待回传）
    ignored_ad_map: Dict[Tuple[str, str, str], Set[str]] = {}
    # 每个商品仍待上传的目标涉及多少个不同视频ID（同一视频多计划/多子账号只算一个视频）
    pending_vids_by_pid: Dict[str, Set[str]] = {}
    for _pt in upload_targets:
        if int(_pt.get("ignored_at") or 0) > 0:
            continue
        _pst = str(_pt.get("status") or "")
        if _pst in ("uploaded", "verified", "skipped_already_present", "skipped",
                    "rejected_spec", "failed", "no_plan"):
            continue
        _ppid = str(_pt.get("product_id") or "")
        _pvid = str(_pt.get("video_id") or "")
        if _ppid and _pvid:
            pending_vids_by_pid.setdefault(_ppid, set()).add(_pvid)
    # 按 (商品, 子账号) 汇总回传目标（计划×视频）最终状态，供前台展示「已传 X / 应传 N」与最终结论
    tgt_stat: Dict[Tuple[str, str], dict] = {}
    # 记录每个 (商品, 子账号) 已有目标覆盖到的视频ID，用来发现“视频已下载但没有生成任何回传目标”的缺失
    tgt_vids_by_adv: Dict[Tuple[str, str], Set[str]] = {}
    pid_video_ids: Dict[str, Set[str]] = {}
    for _v in videos:
        _vp = str(_v.get("product_id") or "")
        _vv = str(_v.get("video_id") or "")
        if _vp and _vv:
            pid_video_ids.setdefault(_vp, set()).add(_vv)

    def _skip_reason_label(msg: str) -> str:
        """把跳过目标的原因归一成可读分类（与前台跳过原因文案一致）。"""
        m = str(msg or "")
        if "全域投放授权" in m and "失效" in m:
            return "全域投放授权已失效"
        if "已暂停/已删除" in m:
            return "计划已暂停/已删除"
        if "已停止全域投放" in m:
            return "计划已停止全域投放"
        if "已暂停" in m:
            return "计划已暂停"
        if "已删除" in m:
            return "计划已删除"
        clean = m
        import re as _re
        clean = _re.sub(r"^计划\s*\d+\s*", "", clean)
        clean = _re.sub(r"[，,]?\s*已跳过.*$", "", clean).strip()
        return clean or "计划不可用"

    for _t in upload_targets:
        _tp0 = str(_t.get("product_id") or "")
        _tv0 = str(_t.get("video_id") or "")
        _ta0 = str(_t.get("advertiser_id") or "")
        if int(_t.get("ignored_at") or 0) > 0:
            if _tp0 and _tv0 and str(_t.get("ad_id") or ""):
                ignored_ad_map.setdefault((_tp0, _ta0, _tv0), set()).add(
                    str(_t.get("ad_id") or ""))
            continue
        _tp = str(_t.get("product_id") or "")
        _tv = str(_t.get("video_id") or "")
        _ta = str(_t.get("advertiser_id") or "")
        tgt_by_pid_vid.setdefault((_tp, _tv), []).append(_t)
        tgt_by_pid_adv_vid.setdefault((_tp, _ta, _tv), []).append(_t)
        if _tp and _ta:
            _st_t = str(_t.get("status") or "")
            _ts = tgt_stat.setdefault((_tp, _ta), {
                "total": 0, "uploaded": 0, "skipped": 0, "failed": 0,
                "rejected_spec": 0, "pending": 0, "self_heal": 0, "frozen": 0,
                "skip_reasons": {},
            })
            _ts["total"] += 1
            if _st_t in ("uploaded", "verified"):
                _ts["uploaded"] += 1
            elif _st_t in ("skipped_already_present", "skipped"):
                _ts["skipped"] += 1
                _rs = _skip_reason_label(str(_t.get("error") or ""))
                _sr = _ts.setdefault("skip_reasons", {})
                _sr[_rs] = int(_sr.get(_rs) or 0) + 1
            elif _st_t == "rejected_spec":
                _ts["rejected_spec"] += 1
            elif _st_t in ("failed", "no_plan"):
                _ts["failed"] += 1
            else:
                _ts["pending"] += 1
            if _st_t in ("failed", "rejected_spec", "no_plan"):
                _fz = (int(_t.get("frozen_at") or 0) > 0
                       or str(_t.get("issue_type") or "") in (issue_rules.ISSUE_C, issue_rules.ISSUE_D))
                if _fz:
                    _ts["frozen"] += 1
                else:
                    _ts["self_heal"] += 1
            if _tv:
                tgt_vids_by_adv.setdefault((_tp, _ta), set()).add(_tv)

    def _resolve_issue_meta(pid: str, adv: str, ad_id: str, vid: str, status: str,
                            message: str, file_exists: bool = True) -> dict:
        """解析单条异常的分类/动作/冻结说明（优先落库值，旧数据按消息规则现算）。"""
        st = str(status or "")
        empty = {
            "issue_type": "", "issue_code": "", "issue_action": "",
            "issue_action_text": "", "issue_frozen": False,
            "frozen_reason": "", "retry_count": 0, "issue_ad_id": "",
        }
        if st not in ("failed", "rejected_spec", "no_plan"):
            return empty
        cand: list = []
        if vid and adv:
            cand = list(tgt_by_pid_adv_vid.get((pid, adv, vid), []))
        if not cand and vid:
            cand = list(tgt_by_pid_vid.get((pid, vid), []))
        exact = []
        for x in cand:
            if adv and str(x.get("advertiser_id") or "") and str(x.get("advertiser_id") or "") != adv:
                continue
            if ad_id and str(x.get("ad_id") or "") and str(x.get("ad_id") or "") != ad_id:
                continue
            exact.append(x)
        if exact:
            cand = exact
        cand.sort(key=lambda x: (0 if int(x.get("frozen_at") or 0) > 0 else 1,
                                 -int(x.get("id") or 0)))
        t = cand[0] if cand else None
        rc = int(retries_map.get((pid, vid, "redownload"), 0))
        tc = int((t or {}).get("retry_count") or 0)
        cls = issue_rules.classify_upload_issue(
            st, message, file_exists=file_exists, redownload_count=rc, retry_count=tc)
        itype = str((t or {}).get("issue_type") or "") or str(cls.get("issue_type") or "")
        icode = str((t or {}).get("issue_code") or "") or str(cls.get("issue_code") or "")
        iaction = str((t or {}).get("issue_action") or "") or str(cls.get("action") or "")
        frozen = (bool(int((t or {}).get("frozen_at") or 0) > 0)
                  or bool(cls.get("frozen")) or itype in (issue_rules.ISSUE_C, issue_rules.ISSUE_D))
        reason = str((t or {}).get("frozen_reason") or "") or (
            str(cls.get("frozen_reason") or "") if frozen else "")
        return {
            "issue_type": itype,
            "issue_code": icode,
            "issue_action": iaction,
            "issue_action_text": issue_rules.ACTION_TEXT.get(iaction, iaction),
            "issue_frozen": bool(frozen),
            "frozen_reason": reason,
            "retry_count": tc,
            "issue_ad_id": str((t or {}).get("ad_id") or ""),
        }

    flows: Dict[str, dict] = {}

    def _ensure(pid: str) -> dict:
        pid = str(pid or "")
        item = flows.get(pid)
        if item is None:
            item = {
                "product_id": pid,
                "product_name": "",
                "from_fetch": False,
                "fetch": {"orders": 0, "cost": 0.0, "gmv": 0.0,
                          "plan_count": 0, "with_orders_plan_count": 0,
                          "account_count": 0},
                "compass": None,
                "_accounts": {},
                "_videos": [],
                "_mats": [],
            }
            flows[pid] = item
        return item

    def _account(item: dict, adv: str, name: str = "", account: str = "") -> dict:
        adv = str(adv or "")
        item["_accounts"].setdefault(adv, {
            "advertiser_id": adv, "advertiser_name": str(name or ""),
            "account": str(account or ""), "orders": 0, "cost": 0.0, "gmv": 0.0,
            "plan_count": 0, "with_orders_plan_count": 0,
            "video_count": 0, "video_bytes": 0,
            "uploaded_video_count": 0, "failed_video_count": 0,
        })
        row = item["_accounts"][adv]
        if name and not row["advertiser_name"]:
            row["advertiser_name"] = str(name)
        if account and not row["account"]:
            row["account"] = str(account)
        return row

    # 1) 千川取数：账号 + 商品ID 映射（唯一业务归属来源）
    for r in adv_rows:
        pid = str(r.get("product_id") or "")
        adv = str(r.get("advertiser_id") or "")
        if not pid:
            continue
        item = _ensure(pid)
        item["from_fetch"] = True
        if not item["product_name"] and r.get("product_name"):
            item["product_name"] = str(r.get("product_name") or "")
        acc = _account(item, adv, str(r.get("advertiser_name") or ""), str(r.get("account") or ""))
        acc["orders"] += int(r.get("orders") or 0)
        acc["cost"] += float(r.get("cost") or 0)
        acc["gmv"] += float(r.get("gmv") or 0)
    for r in prod_rows:
        pid = str(r.get("product_id") or "")
        if not pid:
            continue
        item = _ensure(pid)
        item["from_fetch"] = True
        if not item["product_name"] and r.get("product_name"):
            item["product_name"] = str(r.get("product_name") or "")

    # 2) 下载/商品卡/视频/回传：这些阶段出现过的商品也纳入（如历史任务）
    #    注意：只把「取数商品 products」和「已有下载/视频/回传/商品卡产物的商品」作为范围，
    #    不把仅出现在多商品计划详情里、从未有出单/下载记录的附带商品混入全流程列表。
    for pid in list(dl_rows.keys()) + list(card_rows.keys()):
        if pid:
            _ensure(pid)
    for v in videos:
        pid = str(v.get("product_id") or "")
        if not pid:
            continue
        item = _ensure(pid)
        if v.get("advertiser_id"):
            _account(item, str(v.get("advertiser_id") or ""), str(v.get("advertiser_name") or ""))
    for m in materials:
        pid = str(m.get("product_id") or "")
        if not pid:
            continue
        item = _ensure(pid)
        if m.get("advertiser_id"):
            _account(item, str(m.get("advertiser_id") or ""))

    # 3) 计划明细：仅为范围内的商品统计计划数 / 有单计划数
    #    关键：商品归属只以取数 products 的 (advertiser_id, product_id) 映射为准。
    #    其它子账号的 0 单计划即使带了同一商品ID，也不能把该子账号追加成商品归属账号，
    #    否则前端会误显示「一个商品ID对应多个子账号」。
    plans_by_adv_pid: Dict[Tuple[str, str], list] = {}
    for pl in plans:
        pid = str(pl.get("product_id") or "")
        adv = str(pl.get("advertiser_id") or "")
        if pid and adv:
            plans_by_adv_pid.setdefault((pid, adv), []).append(pl)
        # 由计划里的 ebpid 补全该子账号的直接上级组织（子账号的上一级主账号）
        if adv and pl.get("ebpid"):
            _eb = str(pl.get("ebpid") or "").strip()
            _rec = adv_org_map.setdefault(adv, {})
            if _eb and not _rec.get("ebpid"):
                _rec["ebpid"] = _eb
            if _eb and not _rec.get("org_name") and ebp_org_map.get(_eb):
                _rec["org_name"] = ebp_org_map[_eb]
        if not pid or pid not in flows:
            continue
        item = flows[pid]
        if not item["product_name"] and pl.get("product_name"):
            item["product_name"] = str(pl.get("product_name") or "")
        acc = item["_accounts"].get(adv)
        if acc is None:
            has_fetch_owner = bool(item.get("from_fetch")) and any(
                k for k in item["_accounts"].keys() if k)
            if has_fetch_owner:
                continue  # 非该商品取数归属子账号的计划，仅统计计划明细，不追加为归属账号
            acc = _account(item, adv, str(pl.get("advertiser_name") or ""))
        elif not acc.get("advertiser_name") and pl.get("advertiser_name"):
            acc["advertiser_name"] = str(pl.get("advertiser_name") or "")
        acc["plan_count"] += 1
        if int(pl.get("orders") or 0) > 0:
            acc["with_orders_plan_count"] += 1

    # 4) 明细挂载：视频/回传记录（不重复建档）
    for m in materials:
        pid = str(m.get("product_id") or "")
        if pid and pid in flows:
            flows[pid]["_mats"].append(m)
    for v in videos:
        pid = str(v.get("product_id") or "")
        if pid and pid in flows:
            flows[pid]["_videos"].append(v)

    # 回传任务结果索引：按 (账号, 商品, 视频ID/文件名) 定位每条视频状态
    # 另保留「无视频定位信息」的商品级失败（如未搜索到计划/未找到子账号），用于追溯
    up_by_key: Dict[Tuple[str, str, str], list] = {}
    up_generic: Dict[Tuple[str, str], list] = {}
    for r in up_results:
        adv = str(r.get("advertiser_id") or "")
        pid = str(r.get("product_id") or "")
        keys = []
        if r.get("video_id"):
            keys.append(str(r.get("video_id")))
        for k in (r.get("file"), os.path.basename(str(r.get("file") or ""))):
            if k and str(k) not in keys:
                keys.append(str(k))
        if not keys:
            up_generic.setdefault((adv, pid), []).append(r)
        for vk in keys:
            up_by_key.setdefault((adv, pid, vk), []).append(r)

    mat_by_key: Dict[Tuple[str, str, str], list] = {}
    for m in materials:
        adv = str(m.get("advertiser_id") or "")
        pid = str(m.get("product_id") or "")
        for vk in (str(m.get("video_id") or ""), os.path.basename(str(m.get("file_path") or ""))):
            if vk:
                mat_by_key.setdefault((adv, pid, vk), []).append(m)

    for pid, item in flows.items():
        # 账号列表：取数账号 + 视频/回传/计划里出现的账号（历史数据可能存在额外账号）
        for v in item["_videos"]:
            if v.get("advertiser_id"):
                _account(item, str(v.get("advertiser_id") or ""), str(v.get("advertiser_name") or ""))
        # 没有账号归属的历史视频：商品仅一个账号时可归该账号展示
        known_advs = [a for a in item["_accounts"].keys() if a]
        if len(known_advs) == 1:
            _account(item, known_advs[0])

        # 视频明细（全部，带预览 URL / 文件存在性 / 回传状态）
        owner_advs = [a for a in known_advs if int((item["_accounts"].get(a) or {}).get("orders") or 0) > 0]
        if not owner_advs:
            owner_advs = list(known_advs)
        for v in item["_videos"]:
            adv = str(v.get("advertiser_id") or "")
            vid = str(v.get("video_id") or "")
            fp = str(v.get("file_path") or "")
            base = os.path.basename(fp)
            # 同一商品只下载一份视频：商品有多个有单子账号时，全部视频共享给所有归属子账号；
            # 历史数据里视频行即使带了某个子账号 advertiser_id，也按商品共享统计。
            shared = ((not adv and len(owner_advs) > 0) or len(owner_advs) > 1)
            if not adv and len(known_advs) == 1:
                adv = known_advs[0]
            # 目标子账号：共享视频 = 该商品全部有单子账号；单账号商品 = 视频归属子账号。
            # 按真实目标计划（有单计划）逐计划校验 materials，失败优先，避免一个成功掩盖其它失败。
            target_advs = list(owner_advs) if shared else ([adv] if adv else [])
            ms_all: list = []
            rs_all: list = []
            owner_state_map: Dict[str, str] = {}
            owner_msg_map: Dict[str, str] = {}
            target_ad_ids: Set[str] = set()
            for oa in (target_advs or [""]):
                ms_o = (list(mat_by_key.get((oa, pid, vid), []))
                        + list(mat_by_key.get((oa, pid, base), [])))
                rs_o = (list(up_by_key.get((oa, pid, vid), []))
                        + list(up_by_key.get((oa, pid, base), []))
                        + list(up_generic.get((oa, pid), [])))
                ms_all.extend(ms_o)
                rs_all.extend(rs_o)
                target_ads = [str(p.get("ad_id") or "")
                              for p in _upload_target_plans(plans_by_adv_pid.get((pid, oa), []))
                              if str(p.get("ad_id") or "")]
                ignored_ads = ignored_ad_map.get((pid, oa, vid), set())
                eff_ads = [a for a in target_ads if a not in ignored_ads]
                if target_ads and not eff_ads:
                    # 该子账号下目标计划全部已忽略/归档：不再计入待回传/异常
                    owner_state_map[oa] = "ignored"
                    continue
                target_ad_ids.update(eff_ads)
                _st_oa = _upload_state_for_video(ms_o, rs_o, eff_ads)
                owner_state_map[oa] = _st_oa
                _eff_set = set(eff_ads or [])
                _msg_oa = next((str(x.get("message") or "") for x in (ms_o + rs_o)
                                if str(x.get("status") or "") == _st_oa
                                and str(x.get("ad_id") or "") in (_eff_set or {""})
                                and x.get("message")), "")
                if not _msg_oa:
                    _msg_oa = next((str(x.get("message") or "") for x in (ms_o + rs_o)
                                    if str(x.get("status") or "") in (_st_oa, "rejected_spec", "failed")
                                    and x.get("message")), "")
                if not _msg_oa:
                    _msg_oa = next((str(x.get("message") or "") for x in (ms_o + rs_o)
                                    if x.get("message")), "")
                owner_msg_map[oa] = str(_msg_oa or "")
            states = list(owner_state_map.values())
            active_states = [x for x in states if x != "ignored"]
            if not active_states:
                ustate = "ignored"
            elif "rejected_spec" in active_states:
                ustate = "rejected_spec"
            elif "failed" in active_states:
                ustate = "failed"
            elif active_states and all(
                    x in ("uploaded", "skipped_already_present") for x in active_states):
                ustate = "uploaded" if any(x == "uploaded" for x in active_states) else "skipped_already_present"
            elif any(x == "planned" for x in active_states):
                ustate = "planned"
            else:
                ustate = "pending"
            ms, rs = ms_all, rs_all
            upload_msg = next((str(x.get("message") or "") for x in (ms + rs)
                               if str(x.get("status") or "") == ustate
                               and str(x.get("ad_id") or "") in (target_ad_ids or {""})
                               and x.get("message")), "")
            if not upload_msg:
                upload_msg = next((str(x.get("message") or "") for x in (ms + rs)
                                   if str(x.get("status") or "") in (ustate, "rejected_spec", "failed")
                                   and x.get("message")), "")
            if not upload_msg:
                upload_msg = next((str(x.get("message") or "") for x in (ms + rs) if x.get("message")), "")
            upload_msg = str(upload_msg or "")
            file_exists = bool(fp and os.path.exists(fp))
            if not file_exists and ustate not in ("uploaded", "verified", "skipped_already_present", "ignored"):
                old_msg = upload_msg
                upload_msg = (f"本地视频文件不存在，需点击「补跑下载」重新下载："
                              f"{os.path.basename(fp) or vid}")
                if old_msg:
                    upload_msg += f"（原状态说明：{old_msg}）"
                # 本地文件缺失无法回传：归入需处理（失败），不再无限留在「待回传」里
                ustate = "failed"
            rec_id = int(v.get("id") or 0)
            im = _resolve_issue_meta(pid, adv, "", vid, ustate, upload_msg,
                                     file_exists=file_exists)
            video_item = {
                "id": rec_id,
                "video_id": vid,
                "author": str(v.get("author") or ""),
                "product_id": pid,
                "file_path": fp,
                "file_size": int(v.get("file_size") or 0),
                "duration": v.get("duration"),
                "watch_cnt": v.get("watch_cnt"),
                "created_at": v.get("created_at"),
                "account": str(v.get("account") or ""),
                "advertiser_id": adv,
                "advertiser_ids": (owner_advs if shared else ([adv] if adv else [])),
                "advertiser_name": str(v.get("advertiser_name") or
                                       (item["_accounts"].get(adv) or {}).get("advertiser_name") or ""),
                "file_exists": file_exists,
                "preview_url": f"/api/tasks/{task_id}/videos/record/{rec_id}/file",
                # 已进入 videos 表即下载成功；后续下载自动跳过（成功数据不重复处理）
                "download_status": "downloaded",
                "upload_status": ustate,
                "uploaded_ad_ids": sorted({str(m.get("ad_id") or "") for m in ms
                                           if str(m.get("status") or "") in ("uploaded", "verified") and m.get("ad_id")}),
                "upload_target_ad_ids": sorted(target_ad_ids),
                "upload_message": upload_msg,
                # 按子账号拆分的回传状态/说明：前端按「商品 × 子账号」一行展示时可逐账号核对
                "account_upload": {
                    str(_oa): {"status": str(owner_state_map.get(_oa) or ""),
                               "message": str(owner_msg_map.get(_oa) or "")}
                    for _oa in owner_state_map
                },
                "issue_type": im["issue_type"],
                "issue_code": im["issue_code"],
                "issue_action": im["issue_action"],
                "issue_action_text": im["issue_action_text"],
                "issue_frozen": im["issue_frozen"],
                "frozen_reason": im["frozen_reason"],
                "retry_count": im["retry_count"],
            }
            item.setdefault("_video_items", []).append(video_item)
            if shared:
                # 商品级共享视频：只计商品总视频数，不新增“未归属”账号行；
                # 各子账号回传统计按该子账号自己的目标计划校验结果计。
                for oa in owner_advs:
                    acc = _account(item, oa)
                    _st = owner_state_map.get(oa, "pending")
                    if _st == "uploaded":
                        acc["uploaded_video_count"] += 1
                    elif _st in ("failed", "rejected_spec"):
                        acc["failed_video_count"] += 1
            else:
                acc = _account(item, adv)
                acc["video_count"] += 1
                acc["video_bytes"] += video_item["file_size"]
                if ustate == "uploaded":
                    acc["uploaded_video_count"] += 1
                elif ustate in ("failed", "rejected_spec"):
                    acc["failed_video_count"] += 1

        video_items = item.pop("_video_items", [])
        # 账号汇总（附带该子账号在本商品下的目标级回传统计与缺失目标视频数）
        accounts = []
        for adv, acc in item["_accounts"].items():
            _adv_key = str(adv or "")
            _ts_acc = dict(tgt_stat.get((pid, _adv_key), {
                "total": 0, "uploaded": 0, "skipped": 0, "failed": 0,
                "rejected_spec": 0, "pending": 0, "self_heal": 0, "frozen": 0,
                "skip_reasons": {},
            }))
            _ts_acc["skip_reasons"] = dict(_ts_acc.get("skip_reasons") or {})
            _all_vids = pid_video_ids.get(pid, set())
            _covered_vids = tgt_vids_by_adv.get((pid, _adv_key), set())
            # 仅对实际应有回传目标的子账号（有单或有目标）计算缺失；无单账号不产生目标，不能误报不完整
            _has_expected = (int(acc.get("orders") or 0) > 0
                             or int(_ts_acc.get("total") or 0) > 0)
            _ts_acc["missing_videos"] = (
                max(0, len(_all_vids - _covered_vids)) if (_all_vids and _has_expected) else 0)
            acc["upload_targets"] = _ts_acc
            # 该子账号的直接上级千川组织（回传 SSO 选主体用的就是它）
            _pinfo = adv_org_map.get(_adv_key) or {}
            if not acc.get("ebpid"):
                acc["ebpid"] = str(_pinfo.get("ebpid") or "")
            if not acc.get("org_name"):
                acc["org_name"] = str(_pinfo.get("org_name") or "")
            accounts.append(acc)
        accounts.sort(key=lambda x: (-int(x.get("orders") or 0), -int(x.get("video_count") or 0),
                                      str(x.get("advertiser_id") or "")))

        fetch_orders = sum(int(a.get("orders") or 0) for a in accounts)
        fetch_cost = sum(float(a.get("cost") or 0) for a in accounts)
        fetch_gmv = sum(float(a.get("gmv") or 0) for a in accounts)
        plan_count = sum(int(a.get("plan_count") or 0) for a in accounts)
        with_orders = sum(int(a.get("with_orders_plan_count") or 0) for a in accounts)

        # 下载状态：优先 downloads.download_status，其次 status；有视频视为已下载成功
        dl = dl_rows.get(pid) or {}
        n_vid = len(video_items)
        dl_status = str(dl.get("download_status") or dl.get("status") or "").strip()
        if not dl_status:
            dl_status = "complete" if video_items else "pending"
        if dl_status == "done" and dl.get("download_status"):
            dl_status = str(dl.get("download_status"))
        if dl_status in ("done",) and dl.get("download_status"):
            dl_status = str(dl.get("download_status"))
        # 下载失败状态与「已有视频」矛盾时（旧版本中断/补录/回传失败误标）：有视频即下载成功，
        # 按目标数显示 complete / partial，不再把回传失败显示成下载失败。
        if n_vid > 0 and dl_status in ("failed", "error", "download_failed",
                                        "pending", "running", ""):
            _tgt = int(dl.get("target_videos") or dl.get("expected_videos") or 0)
            dl_status = "complete" if (_tgt <= 0 or n_vid >= _tgt) else "partial"
        # 同一业务日已完成更早任务：显示沿用固定终态与累计视频数（重复执行/删除本地视频不回退）
        fixed_dl: Dict[str, object] = {}
        if dl_status not in _FIXED_DL_STATUSES:
            fixed_dl = _same_date_fixed_download(task_id, pid)
            if fixed_dl:
                dl_status = str(fixed_dl.get("download_status") or dl_status)
        uploaded_cnt = sum(1 for v in video_items if v["upload_status"] == "uploaded")
        skipped_cnt = sum(1 for v in video_items if v["upload_status"] == "skipped_already_present")
        rejected_cnt = sum(1 for v in video_items if v["upload_status"] == "rejected_spec")
        failed_cnt = sum(1 for v in video_items if v["upload_status"] == "failed")
        planned_cnt = sum(1 for v in video_items if v["upload_status"] == "planned")
        pending_cnt = sum(1 for v in video_items if v["upload_status"] == "pending")
        ignored_cnt = sum(1 for v in video_items if v["upload_status"] == "ignored")
        bad_cnt = rejected_cnt + failed_cnt
        if n_vid == 0:
            up_stage = "waiting"
        elif uploaded_cnt + skipped_cnt >= n_vid and bad_cnt == 0:
            up_stage = "done"
        elif uploaded_cnt + skipped_cnt > 0:
            up_stage = "partial"
        elif bad_cnt > 0:
            up_stage = "failed"
        elif planned_cnt > 0:
            up_stage = "planned"
        elif ignored_cnt > 0 and ignored_cnt >= n_vid:
            up_stage = "ignored"
        else:
            up_stage = "pending"

        card = card_rows.get(pid)
        compass_info = None
        if card:
            compass_info = {
                "pay_cnt": card.get("pay_cnt"), "pay_amt": card.get("pay_amt"),
                "pay_ucnt": card.get("pay_ucnt"), "show_ucnt": card.get("show_ucnt"),
                "click_ucnt": card.get("click_ucnt"), "click_rate": card.get("click_rate"),
                "detail_url": card.get("detail_url") or "",
                "updated_at": card.get("updated_at"),
            }

        # 回传未成功/未搜索到记录（按商品汇总，方便前端追溯：未找到计划、未找到子账号、上传失败等）
        issues = []
        seen_issue = set()

        def _adv_display_name(adv_id: str, fallback: str = "") -> str:
            if fallback:
                return fallback
            if not adv_id:
                return ""
            return str((item["_accounts"].get(adv_id) or {}).get("advertiser_name") or "")

        def _add_issue(adv_id: str, adv_name: str, ad_id: str, video_id: str,
                       file_name: str, status: str, message: str) -> None:
            st = str(status or "")
            # empty 为「重置异常回传项」写回的历史占位记录，不属于当前失败，不能继续展示为失败说明
            if not st or st in ("uploaded", "verified", "planned", "empty",
                                "skipped_already_present", "skipped"):
                return
            if "已重置异常状态" in str(message or ""):
                return
            vid = str(video_id or "") or os.path.splitext(os.path.basename(str(file_name or "")))[0]
            ikey = (str(adv_id or ""), str(ad_id or ""), vid, st, str(message or ""))
            if ikey in seen_issue:
                return
            seen_issue.add(ikey)
            im = _resolve_issue_meta(
                pid, str(adv_id or ""), str(ad_id or ""), vid, st, str(message or ""),
                file_exists=vid_exists.get(vid, True),
            )
            issues.append({
                "advertiser_id": str(adv_id or ""),
                "advertiser_name": _adv_display_name(str(adv_id or ""), str(adv_name or "")),
                "ad_id": str(ad_id or ""),
                "video_id": str(video_id or vid),
                "file": str(file_name or ""),
                "status": st,
                "message": str(message or ""),
                "issue_type": im["issue_type"],
                "issue_code": im["issue_code"],
                "issue_action": im["issue_action"],
                "issue_action_text": im["issue_action_text"],
                "issue_frozen": im["issue_frozen"],
                "frozen_reason": im["frozen_reason"],
                "retry_count": im["retry_count"],
            })

        vid_exists = {str(v.get("video_id") or ""): bool(v.get("file_exists"))
                      for v in video_items}
        for r in up_results:
            if str(r.get("product_id") or "") != pid:
                continue
            _add_issue(str(r.get("advertiser_id") or ""), str(r.get("advertiser_name") or ""),
                       str(r.get("ad_id") or ""), str(r.get("video_id") or ""),
                       str(r.get("file") or ""), str(r.get("status") or ""),
                       str(r.get("message") or ""))
        # 状态机制：materials 持久化的失败/规格不符也进入 issues（服务重启后仍展示）
        for m in item["_mats"]:
            _add_issue(str(m.get("advertiser_id") or ""), "",
                       str(m.get("ad_id") or ""), str(m.get("video_id") or ""),
                       os.path.basename(str(m.get("file_path") or m.get("name") or "")),
                       str(m.get("status") or ""), str(m.get("message") or ""))
        # 视频已判失败但没有任何素材/任务结果记录（如本地文件缺失）时补一条说明，
        # 保证「可自愈 / 待人工(冻结)」清单覆盖全部需要处理的视频
        for v in video_items:
            vst = str(v.get("upload_status") or "")
            if vst not in ("failed", "rejected_spec"):
                continue
            vvid = str(v.get("video_id") or "")
            if any(str(it.get("video_id") or "") == vvid for it in issues):
                continue
            _add_issue(
                str(v.get("advertiser_id") or ""), str(v.get("advertiser_name") or ""),
                "", vvid, os.path.basename(str(v.get("file_path") or "")),
                vst, str(v.get("upload_message") or ""),
            )

        flow_state = {
            "fetch": "done" if item["from_fetch"] else "empty",
            "compass": "done" if compass_info else "empty",
            "download": dl_status,
            "upload": up_stage,
        }
        product_name = item["product_name"]
        if not product_name:
            for m in item["_mats"]:
                if m.get("name"):
                    product_name = ""
                    break
        dl_issues: List[dict] = []
        try:
            raw_dl_issues = dl.get("issues_json") or "[]"
            arr_i = json.loads(raw_dl_issues) if raw_dl_issues else []
            if isinstance(arr_i, list):
                for it in arr_i:
                    if not isinstance(it, dict):
                        continue
                    dl_issues.append({
                        "video_id": str(it.get("video_id") or ""),
                        "author": str(it.get("author") or ""),
                        "status": str(it.get("status") or ""),
                        "message": str(it.get("message") or ""),
                    })
        except Exception:  # noqa: BLE001
            dl_issues = []
        # 下载数/字节：优先按本任务真实视频记录展示（去重后与实际明细/回传统计一致）；
        # 只有本任务完全没有视频数据时，才回退到同业务日其它任务的固定终态计数，
        # 避免本地视频被清空后回退成 0 个/0B。
        dl_rec_n = max(int(dl.get("video_count") or 0), int(dl.get("downloaded_videos") or 0))
        dl_rec_b = int(dl.get("video_bytes") or dl.get("file_size") or 0)
        if fixed_dl and n_vid <= 0 and dl_rec_n <= 0:
            dl_rec_n = max(dl_rec_n, int(fixed_dl.get("video_count") or 0),
                           int(fixed_dl.get("downloaded_videos") or 0))
            dl_rec_b = max(dl_rec_b, int(fixed_dl.get("video_bytes") or fixed_dl.get("file_size") or 0))
        # 明细已按 (商品, 视频) 去重：有视频明细时以去重明细为准，避免 downloads 表历史重复累计
        # 与前台「视频数 / 回传目标数」口径不一致
        _vid_seen: Set[str] = set()
        _vid_b_sum = 0
        for _vi in video_items:
            _vk = str(_vi.get("video_id") or _vi.get("id") or "")
            if _vk in _vid_seen:
                continue
            _vid_seen.add(_vk)
            _vid_b_sum += int(_vi.get("file_size") or 0)
        _vid_n = len(_vid_seen)
        if n_vid > 0:
            dl_show_n = _vid_n or n_vid
            _vid_b = _vid_b_sum
            dl_show_b = _vid_b if _vid_b > 0 else dl_rec_b
        else:
            dl_show_n = max(n_vid, dl_rec_n)
            dl_show_b = max(0, dl_rec_b)
        out_item = {
            "product_id": pid,
            "product_name": product_name or pid,
            "main_account": main_account,
            "from_fetch": item["from_fetch"],
            "accounts": accounts,
            "fetch": {
                "orders": fetch_orders, "cost": round(fetch_cost, 4), "gmv": round(fetch_gmv, 4),
                "plan_count": plan_count, "with_orders_plan_count": with_orders,
                "account_count": len([a for a in accounts if a.get("advertiser_id")]),
            },
            "compass": compass_info,
            "download": {
                "status": dl_status,
                "video_count": dl_show_n,
                "video_bytes": dl_show_b,
                "target_videos": int(dl.get("target_videos") or (fixed_dl.get("target_videos") if fixed_dl else 0) or 0),
                "expected_videos": int(dl.get("expected_videos") or (fixed_dl.get("expected_videos") if fixed_dl else 0) or 0),
                "downloaded_videos": (_vid_n or n_vid) if n_vid > 0 else max(
                    int(dl.get("downloaded_videos") or 0), n_vid, dl_rec_n if fixed_dl else 0),
                "missing_videos": int(dl.get("missing_videos") or 0),
                "message": str(dl.get("message") or ""),
                "rank_category": str(
                    dl.get("rank_category")
                    or (fixed_dl.get("rank_category") if fixed_dl else "")
                    or ""
                ),
                "categories_checked": _parse_checked_categories(
                    dl if dl.get("categories_checked") else (fixed_dl or {})
                ),
                "not_found": bool(dl_show_n == 0 and dl_status == "no_data"),
                "issues": dl_issues,
                "issues_count": len(dl_issues),
                "updated_at": dl.get("updated_at") or 0,
            },
            "upload": {
                "status": up_stage,
                "video_total": n_vid,
                "uploaded": uploaded_cnt,
                "skipped": skipped_cnt,
                "rejected_spec": rejected_cnt,
                "failed": failed_cnt,
                "planned": planned_cnt,
                "pending": pending_cnt,
                "pending_video_count": len(pending_vids_by_pid.get(pid, set())),
                "materials_count": len(item["_mats"]),
                "issues": issues,
                "issues_count": len(issues),
                "issues_self_heal_count": sum(1 for it in issues if not it.get("issue_frozen")),
                "issues_frozen_count": sum(1 for it in issues if it.get("issue_frozen")),
                "message": str((up_job or {}).get("message") or ""),
            },
            "videos": video_items,
            "stages": flow_state,
            "stage_badges": {k: _flow_status_badge(v) for k, v in flow_state.items()},
        }
        # 清理临时字段
        item["_accounts"] = {}
        flows[pid] = out_item

    out = sorted(flows.values(), key=lambda x: (-int(x["fetch"]["orders"] or 0),
                                                 -int(x["download"]["video_count"] or 0),
                                                 str(x["product_id"])))
    return {
        "task_id": task_id,
        "main_account": main_account,
        "product_count": len(out),
        "video_count": len(videos),
        "products": out,
    }


@app.get("/api/tasks/{task_id}")
def api_task(task_id: str):
    t = storage.get_task(task_id)
    if not t:
        raise HTTPException(404, "task not found")
    job = _get_job(task_id)
    if not str(t.get("account") or "").strip():
        _acc_fb = _infer_task_main_account(task_id, t, job)
        if _acc_fb:
            t["account"] = _acc_fb
            try:
                storage.update_task(task_id, account=_acc_fb)
            except Exception:  # noqa: BLE001
                pass
    try:
        _recover_local_videos(task_id)
    except Exception as e:  # noqa: BLE001
        _LOG.warning("任务视频补录扫描失败 task=%s: %s", task_id, str(e)[:160])
    adv_products = storage.video_stats_by_advertiser(task_id)
    return {
        "task": t,
        "products": storage.list_products(task_id),
        "downloads": storage.list_downloads(task_id),
        "compass_cards": storage.list_compass_cards(task_id),
        # 「子账号 → 商品 → 视频数」明细（任务详情透出；不新增接口）
        "advertiser_products": adv_products,
        # 「子账号」视图：计划数 / 视频数 / 回传各状态计数（后端算一次，前端只渲染）
        "advertisers": _advertiser_summary(task_id, job, adv_products),
        "job": job,
    }


@app.get("/api/tasks/{task_id}/product-flows")
def api_product_flows(task_id: str):
    """每个商品ID的全流程（取数→商品卡→下载→回传）及全部视频（带预览 URL）。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    try:
        _repair_video_paths(task_id)
    except Exception as e:  # noqa: BLE001
        _LOG.warning("商品流程前视频路径修复失败 task=%s: %s", task_id, str(e)[:160])
    return _build_product_flows(task_id)


def _advertiser_name_map() -> Dict[str, str]:
    """从取数落盘的账号映射（account_roster.json / org_accounts.json）读取 advertiser_id → 店铺名。"""
    out: Dict[str, str] = {}
    try:
        rp = (config.DATA_DIR / "account_roster.json").resolve()
        if rp.exists():
            raw = json.loads(rp.read_text(encoding="utf-8"))
            for row in (raw.get("accounts") or []) if isinstance(raw, dict) else []:
                if isinstance(row, dict) and row.get("advertiser_id") and row.get("name"):
                    out.setdefault(str(row["advertiser_id"]), str(row["name"]))
    except Exception:  # noqa: BLE001
        pass
    try:
        op = (config.DATA_DIR / "org_accounts.json").resolve()
        if op.exists():
            raw = json.loads(op.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for aid, meta in raw.items():
                    if isinstance(meta, dict) and meta.get("name"):
                        out.setdefault(str(aid), str(meta.get("name")))
    except Exception:  # noqa: BLE001
        pass
    return out


@app.get("/api/tasks/{task_id}/pending-uploads")
def api_pending_uploads(task_id: str):
    """二维待上传视图：按店铺（千川子账号/广告户）× 商品展示待上传视频与预览地址。

    只返回尚未成功上传的视频（pending/planned/failed/rejected_spec），已上传或已存在跳过的
    不再出现，避免把全部数据平铺出来；店铺归属继承取数的 advertiser_id。
    """
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    flows = _build_product_flows(task_id)
    pending_states = {"pending", "planned", "failed", "rejected_spec"}
    name_map = _advertiser_name_map()
    shops: Dict[str, dict] = {}
    for f in flows.get("products") or []:
        pid = str(f.get("product_id") or "")
        accounts = {str(a.get("advertiser_id") or ""): a for a in (f.get("accounts") or [])}
        single = next(iter(accounts.items()), None) if len(accounts) == 1 else None
        for v in f.get("videos") or []:
            st = str(v.get("upload_status") or "")
            if st not in pending_states:
                continue
            adv = str(v.get("advertiser_id") or "")
            name = str(v.get("advertiser_name") or "")
            if not adv and single:
                adv = str(single[0] or "")
                name = str((single[1] or {}).get("advertiser_name") or "")
            acc_meta = accounts.get(adv) or {}
            shop_name = (name or str(acc_meta.get("advertiser_name") or "")
                         or name_map.get(adv) or adv or "未归属店铺")
            key = adv or ("name:" + shop_name)
            shop = shops.setdefault(key, {
                "shop_id": adv, "shop_name": shop_name, "products": {}, "pending_count": 0,
                "pending_only_count": 0, "self_heal_count": 0, "frozen_count": 0,
            })
            if not shop["shop_name"] or shop["shop_name"] == "未归属店铺":
                shop["shop_name"] = shop_name
            prod = shop["products"].setdefault(pid, {
                "product_id": pid,
                "product_name": str(f.get("product_name") or pid),
                "orders": int((f.get("fetch") or {}).get("orders") or 0),
                "cost": float((f.get("fetch") or {}).get("cost") or 0),
                "gmv": float((f.get("fetch") or {}).get("gmv") or 0),
                "videos": [],
            })
            prod["videos"].append({
                "id": v.get("id"),
                "video_id": v.get("video_id"),
                "author": v.get("author") or "",
                "file_exists": bool(v.get("file_exists")),
                "preview_url": v.get("preview_url") or "",
                "upload_status": st,
                "upload_message": v.get("upload_message") or "",
                "uploaded_ad_ids": v.get("uploaded_ad_ids") or [],
                "duration": v.get("duration"),
                "file_size": v.get("file_size") or 0,
                "account": v.get("account") or "",
                "advertiser_id": adv,
                "advertiser_name": name or shop_name,
                "issue_type": v.get("issue_type") or "",
                "issue_code": v.get("issue_code") or "",
                "issue_action": v.get("issue_action") or "",
                "issue_action_text": v.get("issue_action_text") or "",
                "issue_frozen": bool(v.get("issue_frozen")),
                "frozen_reason": v.get("frozen_reason") or "",
                "retry_count": int(v.get("retry_count") or 0),
            })
            shop["pending_count"] += 1
            # 待回传口径只算真正还没进入上传结果的（pending/planned）；
            # failed/rejected_spec 归入「需要处理」，避免同一批失败视频同时显示在待回传和需要处理
            if st in ("pending", "planned"):
                shop["pending_only_count"] += 1
            elif st in ("failed", "rejected_spec"):
                # 需要处理再拆：可自愈（A/B 未冻结）与待人工（C/D 冻结）
                if v.get("issue_frozen"):
                    shop["frozen_count"] += 1
                else:
                    shop["self_heal_count"] += 1
    out_shops: List[dict] = []
    for s in shops.values():
        prods = list(s["products"].values())
        prods.sort(key=lambda p: (-int(p.get("orders") or 0), str(p.get("product_id") or "")))
        out_shops.append({
            "shop_id": s["shop_id"],
            "shop_name": s["shop_name"],
            "product_count": len(prods),
            "pending_count": s["pending_count"],
            "unresolved_count": s["pending_count"],
            "pending_video_count": s["pending_only_count"],
            "pending_only_count": s["pending_only_count"],
            "self_heal_count": s["self_heal_count"],
            "frozen_count": s["frozen_count"],
            "products": prods,
        })
    out_shops.sort(key=lambda s: (-int(s["pending_count"]), str(s["shop_name"])))
    return {
        "task_id": task_id,
        "shop_count": len(out_shops),
        "product_count": sum(s["product_count"] for s in out_shops),
        "pending_video_count": sum(s["pending_only_count"] for s in out_shops),
        "unresolved_video_count": sum(s["pending_count"] for s in out_shops),
        "self_heal_count": sum(s["self_heal_count"] for s in out_shops),
        "frozen_count": sum(s["frozen_count"] for s in out_shops),
        "shops": out_shops,
    }


@app.get("/api/tasks/{task_id}/plans")
def api_task_plans(task_id: str):
    """计划明细（含 ad_id / 商品ID / 整体成交订单数 / 净成交订单数）。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    return {"task_id": task_id, "plans": storage.list_plans(task_id)}


@app.get("/api/tasks/{task_id}/materials")
def api_task_materials(task_id: str):
    """回传结果：视频库上传明细。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    return {
        "task_id": task_id,
        "materials": storage.list_materials(task_id),
    }


@app.get("/api/tasks/{task_id}/switches")
def api_task_switches(task_id: str):
    """某任务的账号切换事件（按时间升序；服务重启后仍可查）。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    return {"task_id": task_id, "switches": storage.list_switch_events(task_id)}


def _run_fetch(task_id: str, biz_date: str, account: Optional[str] = None) -> None:
    try:
        _set_job(task_id, stage="fetch", running=True, biz_date=biz_date,
                 account=account or "",
                 message=f"千川取数中…（业务日期 {biz_date}，先枚举主体/账户）")
        try:
            storage.update_task(task_id, message=f"千川取数中…（业务日期 {biz_date}，先枚举主体/账户）")
        except Exception:  # noqa: BLE001
            pass
        from .workers_py.fetch_qianchuan import fetch_qianchuan_account
        from .browser.ebp import list_ebps
        from .browser.org_accounts import list_org_accounts
        config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        out_json = str((config.OUTPUT_DIR / f"出单数据_{biz_date}.json").resolve())
        with _BROWSER_BUSY:
            # 单 Chrome 复用：
            # 1) 先释放本进程缓存的会话（attach 模式只断开、不关浏览器）；
            # 2) 再用纯 CDP HTTP 关闭辅助页（空白/组织选择/账户中心），不碰业务页；
            # 3) 最后 attach 到同一个 Chrome。全程不会新开 Chrome 进程。
            try:
                from .browser.session_factory import release_current
                release_current()
            except Exception:
                pass
            try:
                from .browser.tabs import cleanup_aux_tabs
                cleanup_aux_tabs(int(config.CHROME_PORT))
            except Exception:
                pass
            session = _get_session(account)
            # 「全部账号」= 登录用户名下**所有主体（组织）**下的全部广告户。
            # 先枚举组织；每个组织再枚举账户信息；组织级接口一次拿该组织全部户的计划。
            orgs = list_ebps(session)
            if not orgs:
                ebpid = _ebpid_for(session)
                if not ebpid:
                    raise RuntimeError(
                        "未能从当前 Chrome 会话读取到组织/主体ID；请确认已登录千川工作台，"
                        "或在环境变量 JULIANG_EBPID 明确指定（不内置默认值）"
                    )
                orgs = [{"rootId": ebpid, "rootName": "", "roleName": ""}]
            all_details: List[dict] = []
            all_plan_rows: List[dict] = []
            all_plan_products: List[dict] = []
            org_accounts: List[dict] = []
            account_scan: Dict[str, dict] = {}
            org_summaries: List[dict] = []
            ebp_tab = None  # 账户中心复用同一个 tab（多组织共用，任务结束关闭）
            for org in orgs:
                rid = str(org.get("rootId") or "")
                if not rid:
                    continue
                org_name = org.get("rootName") or ""
                if ebp_tab is None:
                    try:
                        ebp_tab = session.new_tab()
                    except Exception:
                        ebp_tab = None
                # 先枚举该主体下全部子账户（aavid/advertiser_id），再逐个进入
                # 子账户千川工作台取数，确保覆盖全部子账户而不是只拿 EBP 视角计划。
                accs = list_org_accounts(session, rid, tab=ebp_tab, biz_date=biz_date)
                for a in accs:
                    a["ebpid"] = rid
                    a["org_name"] = org_name
                org_accounts.extend(accs)
                if not accs:
                    org_summaries.append({"ebpid": rid, "org_name": org_name,
                                          "error": "未枚举到任何子账户"})
                    continue
                ok_count = 0
                errs: List[str] = []
                for idx, a in enumerate(accs, start=1):
                    aid = str(a.get("advertiser_id") or "")
                    nm = str(a.get("name") or aid)
                    if not aid:
                        continue
                    try:
                        _set_job(task_id, message=(
                            f"千川取数中…（业务日期 {biz_date}）子账户 {nm}（{idx}/{len(accs)}）"
                        ))
                    except Exception:
                        pass
                    acc_json = str(
                        (config.OUTPUT_DIR / f"出单数据_{biz_date}_{aid}.json").resolve()
                    )
                    try:
                        d = fetch_qianchuan_account(
                            session, aid, biz_date, out_json=acc_json,
                            account_name=nm, all_pages=None,
                        )
                    except Exception as oe:
                        # 单个子账户失败不阻断其它子账户，记录错误供前台展示
                        account_scan[aid] = {
                            "plans": 0, "with_orders": 0, "name": nm,
                            "ebpid": rid, "org_name": org_name,
                            "error": str(oe)[:160],
                        }
                        errs.append(f"{nm}: {str(oe)[:80]}")
                        continue
                    ok_count += 1
                    sc = dict((d.get("account_scan") or {}).get(aid) or {})
                    sc["ebpid"] = rid
                    sc["org_name"] = org_name
                    sc["name"] = nm
                    account_scan[aid] = sc
                    for x in d.get("details") or []:
                        y = dict(x)
                        y["ebpid"] = rid
                        all_details.append(y)
                    # 全部计划（含 0 出单），用于计划级展示与回传定位
                    for x in d.get("all_details") or d.get("details") or []:
                        y = dict(x)
                        y["ebpid"] = rid
                        all_plan_rows.append(y)
                    for x in d.get("plan_products") or []:
                        y = dict(x)
                        y["ebpid"] = rid
                        all_plan_products.append(y)
                    if idx < len(accs):
                        time.sleep(1.2)
                org_error = ""
                if ok_count == 0:
                    org_error = "全部子账户取数失败：" + "；".join(errs[:3])
                org_summaries.append({
                    "ebpid": rid, "org_name": org_name,
                    "summary": {"accounts": len(accs), "ok": ok_count},
                    "error": org_error[:300],
                })
            # 逐户执行校验：组织接口里没出现的户，SSO 进该户自己的千川全域投放页核实
            # （JULIANG_ACCOUNT_CHECK=0 可关闭，减少临时 tab）
            if getattr(config, "ACCOUNT_CHECK", True):
                try:
                    from .browser.account_check import check_account_uni
                    zero_accs = [a for a in org_accounts
                                 if a["advertiser_id"] not in account_scan]
                    for a in zero_accs:
                        a["check"] = check_account_uni(session, a["ebpid"],
                                                       a["advertiser_id"], biz_date,
                                                       ebp_tab=ebp_tab)
                except Exception:
                    pass
            # 子账号（广告户）名称映射：来自本次真实枚举到的账户信息列表（list_org_accounts），
            # 取不到名称时写空字符串，不影响取数。
            adv_names: Dict[str, str] = {}
            for a in org_accounts:
                aid = str(a.get("advertiser_id") or "")
                nm = str(a.get("name") or "")
                # 账户信息接口取不到名称时会用 advertiser_id 占位，这里视为「无名称」写空串
                if aid and nm and nm != aid:
                    adv_names.setdefault(aid, nm)
            # 合并落盘（结构与单组织一致；按 (product_id, advertiser_id, ad_id) 去重）
            seen_keys = set()
            details: List[dict] = []
            for x in all_details:
                k = (str(x.get("product_id") or ""), str(x.get("advertiser_id") or ""),
                     str(x.get("ad_id") or ""))
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                x["advertiser_name"] = adv_names.get(str(x.get("advertiser_id") or ""), "")
                details.append(x)
            uniq_ids = {str(x.get("product_id") or "") for x in details if x.get("product_id")}
            # 全部计划去重（按 (ad_id, product_id)），保证翻页/多组织下不丢数据也不重复
            seen_plan = set()
            plan_rows: List[dict] = []
            for x in all_plan_rows:
                k = (str(x.get("ad_id") or ""), str(x.get("product_id") or ""))
                if k in seen_plan:
                    continue
                seen_plan.add(k)
                x["advertiser_name"] = adv_names.get(str(x.get("advertiser_id") or ""), "")
                plan_rows.append(x)
            merged = {
                "date": biz_date,
                "orgs": org_summaries,
                "details": details,
                "all_details": plan_rows,
                "plan_products": all_plan_products,
                "summary": {
                    "plan_rows": len(details),
                    "all_plan_rows": len(plan_rows),
                    "plan_products": len(all_plan_products),
                    "unique_products": len(uniq_ids),
                    "accounts": len({str(x.get("advertiser_id") or "") for x in details
                                     if x.get("advertiser_id")}),
                    "orgs": len(orgs),
                },
                "account_scan": account_scan,
                "org_accounts": org_accounts,
            }
            try:
                with open(out_json, "w", encoding="utf-8") as f:
                    json.dump(merged, f, ensure_ascii=False, indent=2)
            except Exception:
                pass
            # 广告户 → 组织映射（上传 SSO 时按户选对 ebpid）
            try:
                amap_path = (config.DATA_DIR / "org_accounts.json").resolve()
                amap = {}
                if amap_path.exists():
                    with open(amap_path, "r", encoding="utf-8") as f:
                        amap = json.load(f) or {}
                for a in org_accounts:
                    amap[a["advertiser_id"]] = {"name": a["name"], "ebpid": a["ebpid"],
                                                "org_name": a["org_name"],
                                                "subject": a.get("subject", "")}
                with open(amap_path, "w", encoding="utf-8") as f:
                    json.dump(amap, f, ensure_ascii=False, indent=1)
            except Exception:
                pass
            # 关闭本次复用的账户中心 tab（保持 9223 只有一个工作 tab + 必要临时 tab）
            if ebp_tab is not None:
                try:
                    ebp_tab.close()
                except Exception:
                    pass
                ebp_tab = None
        # 账户/账号总览落盘（前端展示「全部账号是否都被执行/核对过」）
        _save_account_roster(account, biz_date, org_summaries, org_accounts, account_scan)
        storage.replace_products(task_id, details)
        # 计划明细（全部计划，含 0 出单）：保留 ad_id + 商品ID + 净成交，供回传定位
        storage.replace_plans(task_id, plan_rows)
        # 计划×商品关系（多商品计划备用；当前接口通常只有一个商品）
        storage.replace_plan_products(task_id, all_plan_products)
        # 写日报（日对比）
        for d in details:
            storage.upsert_daily(biz_date, d.get("product_id", ""), int(d.get("orders", 0)),
                                 float(d.get("cost", 0)), float(d.get("gmv", 0)))
        uniq = len(uniq_ids)
        org_notes = []
        for os_ in org_summaries:
            oname = os_.get("org_name") or os_.get("ebpid") or ""
            if os_.get("error"):
                org_notes.append(f"{oname} 取数失败({os_['error'][:200]})")
                continue
            accs = [a for a in org_accounts if a.get("ebpid") == os_.get("ebpid")]
            parts = []
            for a in accs:
                sc = account_scan.get(str(a.get("advertiser_id") or "")) or {}
                plans = int(sc.get("plans") or 0)
                with_orders = int(sc.get("with_orders") or 0)
                if sc.get("error"):
                    parts.append(f"{a['name']} 取数失败({str(sc['error'])[:50]})")
                elif plans == 0 and a.get("check"):
                    chk = a["check"]
                    if chk.get("unsupported"):
                        parts.append(f"{a['name']} 0计划（暂不支持全域投放）")
                    elif chk.get("ok"):
                        parts.append(f"{a['name']} 0计划")
                    else:
                        parts.append(f"{a['name']} 0计划（校验失败：{str(chk.get('message') or '')[:30]}）")
                else:
                    parts.append(f"{a['name']} {plans}计划/{with_orders}有单")
            if parts:
                org_notes.append(f"{oname}（{len(accs)}户：{'、'.join(parts)}）")
            else:
                org_notes.append(f"{oname}（账户信息为空/无权限）")
        acc_note = ("；主体 " + "；".join(org_notes)) if org_notes else ""
        # 全部子账号口径：有单子账号数 + 汇总后的商品ID数（同一商品跨账号只下一次）
        ordered_accs = sum(
            1 for a in org_accounts
            if int(((account_scan.get(str(a.get("advertiser_id") or "")) or {}).get("with_orders") or 0)) > 0
        )
        coverage = f"；有单子账号 {ordered_accs} 个，商品ID {uniq} 个"
        if uniq == 0:
            if plan_rows:
                coverage += (f"；接口返回 {len(plan_rows)} 条计划但整体成交订单均为 0"
                             "（请确认所选日期有出单，或该账号使用全域推广计划）")
            else:
                coverage += (f"；接口未返回任何计划（已枚举 {len(org_accounts)} 个子账号，"
                             "请确认所选日期有数据/账号有全域推广计划或登录的是正确账号）")
        # 每个子账号的商品ID清单（各户商品集合不同，落盘便于核对/按户追溯）
        by_acc: Dict[str, dict] = {}
        for d in details:
            aid = str(d.get("advertiser_id") or "")
            pid = str(d.get("product_id") or "")
            if not aid or not pid:
                continue
            row = by_acc.setdefault(aid, {
                "advertiser_id": aid,
                "advertiser_name": str(d.get("advertiser_name") or ""),
                "account": d.get("account_name") or d.get("account") or "",
                "product_ids": [],
            })
            if pid not in row["product_ids"]:
                row["product_ids"].append(pid)
        sub_path = (config.OUTPUT_DIR / f"子账号商品_{biz_date}.json").resolve()
        sub_path.parent.mkdir(parents=True, exist_ok=True)
        sub_path.write_text(json.dumps({
            "date": biz_date, "orgs": org_summaries,
            "accounts": sorted(by_acc.values(), key=lambda x: x["advertiser_id"]),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        storage.update_task(task_id, status="done", stage="fetch_done",
                            total=uniq, done=0,
                            message=f"取数完成（业务日期 {biz_date}）：{uniq} 个去重商品{coverage}{acc_note}")
        _set_job(task_id, stage="fetch_done", running=False, biz_date=biz_date,
                 account=account or "",
                 message=f"取数完成（业务日期 {biz_date}）：{uniq} 个去重商品，共 {len(details)} 条计划{coverage}{acc_note}",
                 out_json=out_json,
                 org_accounts=org_accounts,
                 orgs=org_summaries,
                 account_scan=account_scan)
    except Exception as e:
        storage.update_task(task_id, status="failed", message=str(e)[:300])
        _set_job(task_id, stage="fetch", running=False, error=str(e)[:500], trace=traceback.format_exc()[-1500:])


@app.post("/api/tasks")
def api_create_task(body: CreateTaskBody):
    today = date_cls.today()
    raw_date = str(body.date or "").strip()
    biz_date = raw_date or (today - timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        biz_dt = date_cls.fromisoformat(biz_date)
    except ValueError:
        raise HTTPException(400, "date 格式应为 YYYY-MM-DD")
    if biz_dt > today:
        raise HTTPException(
            400,
            f"业务日期 {biz_date} 晚于今天（{today.isoformat()}），请选择今天或之前的日期",
        )
    # 同一业务日期已有取数结果时复用已有任务：下载/回传按任务状态幂等跳过，
    # 避免当天已处理的数据被二次下载或二次上传。
    # 补跑（rerun）：适用于任意日期（含今天/历史日期），复用该日期已有任务（含 failed），
    # rerun_mode=download 只重置未完成下载；upload 只重置异常回传并直接补传；all 两者都重置。
    # 已下载完成/已成功回传项仍幂等跳过。
    if body.rerun:
        rerun_mode = str(body.rerun_mode or "all").strip().lower() or "all"
        if rerun_mode not in ("all", "download", "upload"):
            raise HTTPException(400, "rerun_mode 只能是 all / download / upload")
        existing_rerun = storage.find_rerun_task_by_date(biz_date)
        if not existing_rerun:
            raise HTTPException(
                404,
                f"业务日期 {biz_date} 没有已有取数任务，无法补跑；请先点「一键开始」完成取数",
            )
        tid = existing_rerun["id"]
        # 旧任务可能未落库主账号：补跑时把当前选中的巨量主账号写入任务，避免再次丢失
        if str(body.account or "").strip() and not str(existing_rerun.get("account") or "").strip():
            try:
                storage.update_task(tid, account=str(body.account).strip())
            except Exception:  # noqa: BLE001
                pass
        _dl_reset = 0
        _other_reset = 0
        _up_reset = 0
        if rerun_mode in ("all", "download"):
            # 下载根目录迁移后的失效路径先自动重定位/去重，避免把有效视频误判为缺失而重下
            try:
                _repair_video_paths(tid)
            except Exception:  # noqa: BLE001
                pass
            _dl_reset = storage.prepare_downloads_for_rerun(tid)
            _other_reset = storage.clear_same_date_blocking_downloads(biz_date, tid)
            try:
                storage.reset_running_upload_targets(tid)
            except Exception:  # noqa: BLE001
                pass
        if rerun_mode in ("all", "upload"):
            try:
                storage.reset_running_upload_targets(tid)
            except Exception:  # noqa: BLE001
                pass
            _up_reset = storage.reset_upload_issue_targets(tid, include_failed=True)
            storage.reset_upload_issue_materials(tid)
        if rerun_mode == "upload":
            _msg = (f"补跑回传已重置：异常回传 {_up_reset} 项，"
                    f"等待重新上传已下载视频（已完成项跳过）")
        elif rerun_mode == "download":
            _msg = (f"补跑下载已重置：未完成下载 {_dl_reset} 项，"
                    f"等待重新下载缺失视频")
        else:
            _msg = (f"补跑已重置：未完成下载 {_dl_reset} 项、异常回传 {_up_reset} 项，"
                    f"等待重新下载缺失视频并补传")
        storage.update_task(tid, status="partial", message=_msg)
        _LOG.info("补跑重置任务 task=%s date=%s mode=%s downloads=%d uploads=%d same_date_other=%d",
                  tid, biz_date, rerun_mode, _dl_reset, _up_reset, _other_reset)
        return {"task_id": tid, "date": biz_date, "account": body.account,
                "reused": True, "rerun": True, "rerun_mode": rerun_mode,
                "reset_downloads": _dl_reset, "reset_uploads": _up_reset}
    existing = storage.find_task_by_date(biz_date, body.account or "")
    if existing:
        # 旧任务可能没有记录主账号：复用/补跑时把当前选中的主账号补写进去供前端展示
        if body.account and not str(existing.get("account") or "").strip():
            try:
                storage.update_task(existing["id"], account=body.account)
            except Exception:  # noqa: BLE001
                pass
        return {"task_id": existing["id"], "date": biz_date,
                "account": body.account, "reused": True}
    task_id = new_task_id()
    storage.create_task(task_id, biz_date, body.account or "")
    _start_background(task_id, f"fetch-{task_id[:8]}", _run_fetch, task_id, biz_date, body.account)
    return {"task_id": task_id, "date": biz_date, "account": body.account, "reused": False}


def _run_download_single(task_id: str, account: Optional[str] = None,
                         begin_date: Optional[str] = None, end_date: Optional[str] = None,
                         per_product: Optional[int] = None,
                         product_ids: Optional[List] = None) -> None:
    """原有单账号（或多账号并行）下载路径：自动切换关闭 / 启用多账号并行时使用。"""
    try:
        task = storage.get_task(task_id)
        biz_date = task["date"] if task else (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        # 下载范围：前端选中优先，否则任务全部目标（每个 (子账号, 商品) 各一条）
        targets = _select_targets(task_id, product_ids)
        # 本轮涉及的商品ID（去重）：用于下载状态行与闭环汇总，不含未选中的商品
        pids = list(dict.fromkeys(t.get("product_id", "") for t in targets))
        _per = per_product if per_product is not None else getattr(config, "VIDEOS_PER_PRODUCT", 0)
        _per_txt = "不限" if not _per else str(_per)
        src = "rank"
        _src_txt = _source_label()
        # 目标已达成 / 已完成的（子账号, 商品）不再处理（子账号口径累计）
        counts = storage.count_videos_by_product_adv(task_id)
        targets = _pending_targets(task_id, targets, _per, counts)
        if not targets:
            storage.update_task(task_id, status="done", stage="download_done",
                                message="所有商品均已达到目标数量，无需重复处理")
            _set_job(task_id, stage="download_done", running=False,
                     message="所有商品均已达到目标数量（跳过，未消耗额度）")
            return

        for pid in pids:
            storage.upsert_download(task_id, pid, status="running", message="", mode="video")
        _set_job(task_id, stage="download", running=True, total=len(targets), done=0,
                 progress=None,
                 message=f"{_src_txt}罗盘视频下载中… 共 {len(targets)} 个商品目标，"
                         f"每个 {_per_txt} 个视频，"
                         f"日期 {begin_date or end_date or biz_date}，任务上限 {config.VIDEOS_MAX_PER_TASK}")

        out_dir = str(_task_out_dir(task_id))
        out_json = str((config.DATA_DIR / f"download_{task_id}.json").resolve())
        from .workers_py.download_videos import download_videos, remaining_targets, target_key
        acc_name = _account_name(account)
        # 日期：调用方未传时以业务日为单日窗口（不再固定 N 天）
        if end_date is None:
            end_date = biz_date
        if begin_date is None:
            begin_date = end_date

        # 每目标剩余量（按子账号×商品累计：只补 target - existing）
        _counts_now = storage.count_videos_by_product_adv(task_id)
        _counts_now_pid = storage.count_videos_by_product(task_id)
        _remaining = remaining_targets(_per, {
            target_key(t.get("advertiser_id"), t.get("product_id")):
                _done_count_for(t, _counts_now, _counts_now_pid)
            for t in targets
        })
        existing_skip = _existing_video_skip_map(task_id)

        # 前端「正在处理哪个商品/文件」：worker 每处理一步回调一次，写入内存 job。
        # multi=True 时按账号分别保存（多账号并行各有自己的当前文件）。
        progress_state: Dict[str, dict] = {}
        _event_qkey = _quota_key(acc_name)
        _event_quota_last = {"rem": None}

        def _on_progress(ev):
            try:
                if not isinstance(ev, dict):
                    return
                acct = ev.get("account")
                if acct:
                    progress_state[str(acct)] = ev
                    _set_job(task_id, progress={"multi": True,
                                                "accounts": dict(progress_state)})
                else:
                    # 每完成一次视频地址获取/下载就按真实剩余额度立即记账（动态更新）
                    from .workers_py.download_videos import event_remaining
                    rem = event_remaining(ev)
                    if rem is not None and rem != _event_quota_last["rem"]:
                        _event_quota_last["rem"] = rem
                        try:
                            storage.record_quota(
                                _event_qkey, rem, kind="preview",
                                note=(f"source=entity_ref_live account={acc_name} task={task_id} "
                                      f"video={ev.get('video_id') or ''} "
                                      f"status={ev.get('status') or ''}"),
                            )
                        except Exception:
                            pass
                    _set_job(task_id, progress={"multi": False,
                                                "account": acc_name, **ev})
            except Exception:
                pass

        # 多账号并发：账号池里 ≥2 个"端口可达(已启动/已登录)"的账号时并行；否则单账号串行。
        multi_accounts: List[dict] = []
        if getattr(config, "ALLOW_MULTI_ACCOUNT", False):
            try:
                from .browser import pool as _pool
                multi_accounts = _pool.usable_accounts()
            except Exception:
                multi_accounts = []

        if len(multi_accounts) >= 2:
            shop_id = ""
            from .multi import parallel_download
            names = ", ".join(str(a.get("name")) for a in multi_accounts)
            _set_job(task_id, stage="download", running=True,
                     message=f"{_src_txt}罗盘视频下载中… 多账号并行：{names}")
            detail = parallel_download(
                task_id, targets, begin_date, end_date, out_dir,
                _per, (0 if _per == 0 else config.VIDEOS_MAX_PER_TASK), multi_accounts,
                progress_cb=_on_progress,
                remaining_by_product=(_remaining if _per > 0 else None),
                existing_by_target=existing_skip,
            )
        else:
            session = _get_session(account)
            shop_id = ""
            with _BROWSER_BUSY:
                # 下载前动态识别罗盘登录店铺，供额度归属（失败不影响下载）
                try:
                    from .browser.compass_identity import resolve_compass_identity, save_identity
                    ident = resolve_compass_identity(session, force=True)
                    save_identity(acc_name, ident)
                    shop_id = str((ident or {}).get("shop_id") or "")
                except Exception:
                    pass
                detail = download_videos(
                    session, targets, begin_date, end_date, out_dir, out_json,
                    per_product=_per,
                    max_videos=(0 if _per == 0 else config.VIDEOS_MAX_PER_TASK),
                    progress_cb=_on_progress,
                    remaining_by_product=(_remaining if _per > 0 else None),
                    existing_by_target=existing_skip,
                    task_id=task_id,
                )
            if detail is None:
                with open(out_json, "r", encoding="utf-8") as f:
                    detail = json.load(f)

        # 视频明细 + 下载闭环字段入库（跨账号/历史保留）
        quota = detail.get("quota", {}) or {}
        _ql = bool(quota.get("exhausted")) or bool(detail.get("skipped"))
        _persist_download_detail(
            task_id, detail, targets, acc_name,
            per_product=_per, source=src, date_from=begin_date, date_to=end_date,
            quota_limited=_ql,
        )
        _finalize_download_statuses(
            task_id, pids, _per, src, begin_date, end_date, quota_limited=_ql,
        )

        # 额度台账：记录本次观测到的日额度余量（键=已识别店铺，否则账号名）
        qkey = _quota_key(acc_name)
        if quota.get("last_remaining") is not None:
            storage.record_quota(
                qkey, int(quota["last_remaining"]), kind="preview",
                note=f"account={acc_name} task={task_id} calls={quota.get('calls')} videos={detail.get('videos_downloaded')}",
            )
        # 竞品详情额度台账已移除；仅保留视频地址额度。

        done = detail.get("done", 0)
        nodata = detail.get("no_data", 0)
        failed = detail.get("failed", 0)
        skipped = detail.get("skipped", 0)
        nvids = detail.get("videos_downloaded", 0)
        qmsg = ""
        if quota.get("last_remaining") is not None:
            qmsg = f"，视频地址剩余额度 {quota['last_remaining']}"
            if quota.get("exhausted"):
                qmsg += "（已用尽）"
        closure = _closure_summary(task_id, pids, _per)
        skipped_existing = int(detail.get("skipped_existing") or 0)
        total_videos_now = sum(int((storage.count_videos_by_product(task_id) or {}).get(p, 0))
                               for p in pids)
        if int(nvids or 0) <= 0 and total_videos_now > 0:
            # 状态机制：成功数据全部跳过（不重复下载），不再误报 no_data
            summary_msg = (f"{_src_txt}无新增视频：已下载成功 {total_videos_now} 个（本次跳过已存在 "
                           f"{skipped_existing} 个，成功数据不重复处理）；商品成功 {done}，"
                           f"未搜索到跳过 {nodata}，失败 {failed}，额度跳过 {skipped}{qmsg}")
            final_status = "done"
        elif int(nvids or 0) <= 0:
            summary_msg = (f"{_src_txt}未下载到视频：商品成功 0，未搜索到跳过 {nodata}，失败 {failed}，"
                           f"额度跳过 {skipped}；视频 0 个{qmsg}")
            final_status = "no_data"
        else:
            skip_note = f"，已存在跳过 {skipped_existing}" if skipped_existing else ""
            summary_msg = (f"{_src_txt}下载完成：商品成功 {done}，未搜索到跳过 {nodata}，失败 {failed}，"
                           f"额度跳过 {skipped}；新增视频 {nvids} 个{skip_note}{qmsg}")
            final_status = "done"
        if closure:
            summary_msg += f"；{closure}"
        storage.update_task(task_id, status=final_status, stage="download_done", done=done, message=summary_msg)
        _set_job(task_id, stage="download_done", running=False, message=summary_msg, source=src,
                 detail={k: detail.get(k) for k in ("done", "no_data", "failed", "skipped",
                                                     "videos_downloaded", "skipped_existing",
                                                     "bytes", "quota")})
    except Exception as e:
        # 失败时把仍停留在 running 的行标为 failed，避免前端一直显示“下载中”
        try:
            for d in storage.list_downloads(task_id):
                if d.get("status") == "running":
                    storage.upsert_download(task_id, d["product_id"], status="failed",
                                            message="任务中断：" + str(e).splitlines()[0][:120])
        except Exception:
            pass
        storage.update_task(task_id, status="failed", message=str(e)[:300])
        _set_job(task_id, stage="download", running=False,
                 message="下载失败：" + str(e).splitlines()[0][:120],
                 error=str(e)[:500], trace=traceback.format_exc()[-1500:])


def _select_targets(task_id: str,
                    product_ids: Optional[List] = None) -> List[Dict[str, str]]:
    """下载目标（(子账号, 商品) 对）并按前端选中范围过滤。

    - product_ids 为 None/空 → 任务全部目标（同一商品多个子账号 = 多条）。
    - product_ids 项可为商品ID字符串（选中该商品的全部子账号）或
      {"product_id","advertiser_id"} dict（精确到子账号）。
    """
    targets = _dedup_targets(task_id)
    if not product_ids:
        return targets
    whole_pids: Set[str] = set()
    pairs: Set[Tuple[str, str]] = set()
    for x in product_ids:
        if isinstance(x, dict):
            pid = str(x.get("product_id") or "")
            adv = str(x.get("advertiser_id") or "")
            if pid:
                pairs.add((adv, pid))
        else:
            pid = str(x or "")
            if pid:
                whole_pids.add(pid)
    out: List[Dict[str, str]] = []
    for t in targets:
        pid = t.get("product_id", "")
        t_advs = {str(x) for x in (t.get("advertiser_ids") or [])}
        if t.get("advertiser_id"):
            t_advs.add(str(t.get("advertiser_id")))
        matched_pair = any(
            p_pid == pid and (not p_adv or p_adv in t_advs or not t_advs)
            for p_adv, p_pid in pairs)
        if pid in whole_pids or matched_pair or (t.get("advertiser_id", ""), pid) in pairs:
            out.append(t)
    return out


def _pair_counts(task_id: str,
                 counts: Optional[Dict[Tuple[str, str], int]] = None) -> Dict[Tuple[str, str], int]:
    """(advertiser_id, product_id) → 已下载视频数（子账号口径）。"""
    if counts is not None:
        return counts
    return storage.count_videos_by_product_adv(task_id)


def _done_count_for(t: Dict[str, str], counts_pair: Dict[Tuple[str, str], int],
                    counts_pid: Dict[str, int]) -> int:
    """该目标的已下载数：子账号口径优先，缺失回退商品级累计（历史数据无子账号）。"""
    key = (str(t.get("advertiser_id") or ""), str(t.get("product_id") or ""))
    if key in counts_pair:
        return int(counts_pair.get(key, 0) or 0)
    return int(counts_pid.get(str(t.get("product_id") or ""), 0) or 0)


def _pending_targets(task_id: str, targets: List[Dict[str, str]], per_product: int,
                     counts: Optional[Dict[Tuple[str, str], int]] = None) -> List[Dict[str, str]]:
    """剔除「目标已达成 / 已无数据」的 (子账号, 商品) 目标，避免重复消耗额度。

    - per_product > 0：该目标已下载数 >= 目标 → 跳过（子账号口径累计）。
    - per_product = 0（不限）：沿用旧行为——已下载且非额度中断视为无需再下。
    """
    counts_pair = _pair_counts(task_id, counts)
    counts_pid = storage.count_videos_by_product(task_id)
    downloads = {d["product_id"]: d for d in storage.list_downloads(task_id)}
    target = int(per_product or 0)
    if target <= 0:
        # 0=不限：已固定为 complete/no_data 的商品不再重复搜索；其余（未完成/中断/失败）继续补跑。
        out: List[Dict[str, str]] = []
        for t in targets:
            pid = t.get("product_id", "")
            d = downloads.get(pid) or {}
            fixed = _fixed_terminal_download(task_id, pid) or {}
            dst = str(fixed.get("download_status") or d.get("download_status") or "")
            if dst == "complete":
                continue
            if dst == "no_data":
                row_chk = fixed if str(fixed.get("download_status") or "") else d
                if not _download_needs_category_recheck(row_chk):
                    continue
                # 旧类目配置下无结果：新增类目后允许重新搜索
            out.append(t)
        return out
    out: List[Dict[str, str]] = []
    for t in targets:
        pid = t.get("product_id", "")
        d = downloads.get(pid) or {}
        done_cnt = _done_count_for(t, counts_pair, counts_pid)
        st = str(d.get("download_status") or "")
        fixed = _fixed_terminal_download(task_id, pid) or {}
        if str(fixed.get("download_status") or "") == "no_data" and done_cnt <= 0:
            continue
        # complete 且目标未提高 → 跳过；若本次目标数上调（done_cnt < target）则继续补
        if st == "complete" and (target <= 0 or done_cnt >= target):
            continue
        if target > 0:
            if done_cnt < target:
                out.append(t)
            continue
        legacy = str(d.get("status") or "")
        if legacy in ("done", "no_data") and done_cnt > 0 and st not in ("quota_limited", "partial"):
            continue
        out.append(t)
    return out


def _pending_pids(task_id: str, pids: List[str], per_product: int,
                  counts: Optional[Dict[str, int]] = None) -> List[str]:
    """兼容旧调用（纯商品ID维度）：转成「子账号为空」的目标后复用 _pending_targets。

    新代码统一按 (子账号, 商品) 目标处理（_pending_targets）；此函数只为历史脚本保留。
    """
    targets = [{"product_id": str(p), "advertiser_id": "", "advertiser_name": "",
                "account": ""} for p in (pids or []) if str(p)]
    pair_counts = None
    if counts is not None:
        pair_counts = {("", str(k)): int(v or 0) for k, v in counts.items()}
    kept = _pending_targets(task_id, targets, per_product, pair_counts)
    return [t.get("product_id", "") for t in kept]


def _closure_summary(task_id: str, pids: List[str], per_product: int) -> str:
    """汇总各闭环状态数量，用于任务消息（如 complete 2 / partial 1 / quota_limited 3）。"""
    downloads = {d["product_id"]: d for d in storage.list_downloads(task_id)}
    buckets: Dict[str, int] = {}
    for pid in pids:
        st = str((downloads.get(pid) or {}).get("download_status") or "")
        if st:
            buckets[st] = buckets.get(st, 0) + 1
    if not buckets:
        return ""
    label = {"complete": "完成", "partial": "部分", "quota_limited": "额度不足",
             "no_data": "未搜索到跳过", "failed": "失败"}
    parts = [f"{label.get(k, k)} {v}" for k, v in buckets.items()]
    return "商品状态：" + "，".join(parts)


_FIXED_DL_STATUSES = ("complete", "no_data", "failed")


def _norm_rank_cat_path(raw) -> List[str]:
    parts = [x.strip() for x in str(raw or "").split("/")]
    if len(parts) != 3 or any(not x for x in parts):
        return []
    return parts


def _configured_rank_categories() -> List[str]:
    """当前配置的类目列表（主类目 + 兜底类目），按顺序返回三层路径字符串。"""
    from . import config
    main = _norm_rank_cat_path(getattr(config, "RANK_CATEGORY_PATH", "")) or [
        "服饰内衣", "服装", "全部"
    ]
    out = ["/".join(main)]
    for raw in (getattr(config, "RANK_CATEGORY_FALLBACKS", None) or []):
        p = _norm_rank_cat_path(raw)
        label = "/".join(p)
        if label and label not in out:
            out.append(label)
    return out


def _parse_checked_categories(row: Dict[str, object]) -> List[str]:
    raw = (row or {}).get("categories_checked")
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x)]
    if not raw:
        return []
    try:
        val = json.loads(str(raw))
        if isinstance(val, list):
            return [str(x) for x in val if str(x)]
    except Exception:  # noqa: BLE001
        pass
    return []


def _download_needs_category_recheck(row: Dict[str, object]) -> bool:
    """旧 no_data 是否因当前类目配置变化（新增兜底类目）需要重新搜索。

    只有当前配置的类目未全部包含在历史「已查类目」里时才重查；
    历史没有记录已查类目的 no_data 视为需要重查一次（重查后会写入新记录）。
    已下载成功的 complete/failed 不重查。
    """
    if not row:
        return False
    if str(row.get("download_status") or "") != "no_data":
        return False
    configured = set(_configured_rank_categories())
    checked = set(_parse_checked_categories(row))
    return not configured.issubset(checked)


def _same_date_fixed_download(task_id: str, product_id: str) -> Dict[str, object]:
    """同一业务日期**其它任务**里已固定的终态下载记录（complete/no_data/failed）。

    同一业务日重复执行时：只要当天已有任务把该商品跑成终态，就沿用该终态与
    累计视频数，不因本次跳过/本地视频被删除而回退成 partial 或 0 个。
    优先级 complete > no_data > failed；同状态取最新一条。
    """
    try:
        t = storage.get_task(task_id) or {}
        d = str(t.get("date") or "")
        pid = str(product_id or "")
        if not d or not pid:
            return {}
        latest: Dict[str, dict] = {}
        for row in storage.list_downloads_by_date(d):
            if str(row.get("task_id") or "") == str(task_id):
                continue
            if str(row.get("product_id") or "") != pid:
                continue
            st = str(row.get("download_status") or "")
            if st not in _FIXED_DL_STATUSES:
                continue
            if st == "no_data" and _download_needs_category_recheck(row):
                continue
            latest[st] = row
        for st in ("complete", "no_data", "failed"):
            if st in latest:
                return latest[st]
    except Exception:  # noqa: BLE001
        return {}
    return {}


def _fixed_terminal_download(task_id: str, product_id: str) -> Dict[str, object]:
    """本任务或同业务日其它任务已固定的终态下载记录（complete/no_data/failed）。"""
    try:
        own = storage.get_download(task_id, product_id) or {}
        if str(own.get("download_status") or "") in _FIXED_DL_STATUSES:
            if not _download_needs_category_recheck(own):
                return own
    except Exception:  # noqa: BLE001
        pass
    return _same_date_fixed_download(task_id, product_id)


def _finalize_download_statuses(task_id: str, pids: List[str], per_product: int,
                                source: str, date_from: str, date_to: str,
                                quota_limited: bool = False) -> Dict[str, str]:
    """按 videos 表累计已下载数重算每商品 download_status（跨账号最终态）。"""
    from .workers_py.download_videos import map_download_status
    counts = storage.count_videos_by_product(task_id)
    downloads = {d["product_id"]: d for d in storage.list_downloads(task_id)}
    target = int(per_product or 0)
    out: Dict[str, str] = {}
    for pid in pids:
        d = downloads.get(pid) or {}
        if not d:
            continue
        downloaded = int(counts.get(pid, 0) or 0)
        expected = int(d.get("expected_videos") or 0)
        tgt = target if target > 0 else int(d.get("target_videos") or 0)
        goal = tgt if tgt > 0 else expected
        legacy = str(d.get("status") or "")
        prev_cls = str(d.get("download_status") or "")
        no_data = legacy == "no_data" and downloaded <= 0
        failed = legacy == "failed" and downloaded <= 0
        if prev_cls in _FIXED_DL_STATUSES:
            # 已由本轮结果判定的终态：状态与已记录的累计数都固定，不再按当前 videos 重算
            out[pid] = prev_cls
            continue
        fixed = _same_date_fixed_download(task_id, pid)
        if fixed and downloaded <= 0:
            # 同一业务日其它任务已完成：继承固定终态，不回退
            out[pid] = str(fixed.get("download_status") or prev_cls)
            continue
        ql = bool(
            quota_limited and goal > 0 and downloaded < goal
            and (prev_cls == "quota_limited"
                 or legacy in ("", "pending", "running", "skipped"))
        )
        status = map_download_status(
            downloaded=downloaded, target=tgt, expected=expected,
            quota_limited=ql, no_data=no_data, failed=failed,
        )
        # per_product=0 且无 expected 时无法区分「无数据」与「额度中断未处理」：
        # 未处理/额度跳过的商品按中断记 quota_limited（真实 no_data 由 legacy 区分）。
        if (status in ("no_data", "partial") and quota_limited and downloaded <= 0
                and legacy in ("", "pending", "running", "skipped")):
            status = "quota_limited"
        missing = max(0, goal - downloaded) if goal > 0 else 0
        fields: Dict[str, object] = {
            "target_videos": (tgt if tgt > 0 else (expected or downloaded)),
            "expected_videos": (expected or downloaded),
            "downloaded_videos": downloaded,
            "missing_videos": missing,
            "source": source,
            "date_from": date_from or "",
            "date_to": date_to or "",
            "download_status": status,
        }
        # 兼容旧 status 列（done/no_data/failed/skipped），前端旧逻辑仍可读
        if status == "complete" and legacy not in ("done", "no_data"):
            fields["status"] = "done" if downloaded > 0 else "no_data"
        elif status == "quota_limited" and legacy in ("", "pending", "running", "skipped"):
            fields["status"] = "skipped"
        storage.upsert_download(task_id, pid, **fields)
        out[pid] = status
    return out


def _dedup_targets(task_id: str) -> List[Dict[str, object]]:
    """任务下载目标：**按商品ID去重，一个商品一条**。

    同一商品即使关联多个有单子账号，也只下载一次（视频文件按商品保存一份）；
    回传阶段再复用该视频分别上传到各子账号自己的有单计划。
    advertiser_ids 仅作归属展示/核对，不参与下载拆分。
    """
    out: List[Dict[str, object]] = []
    by_pid: Dict[str, Dict[str, object]] = {}
    for p in storage.list_product_advertisers(task_id):
        pid = str(p.get("product_id") or "")
        if not pid or pid.startswith("(无"):
            continue
        adv = str(p.get("advertiser_id") or "")
        row = by_pid.get(pid)
        if row is None:
            row = {
                "product_id": pid,
                "product_name": str(p.get("product_name") or ""),
                "advertiser_id": "",          # 商品级下载目标不绑定单一子账号
                "advertiser_ids": [],
                "advertiser_names": [],
                "advertiser_name": "",
                "account": str(p.get("account") or ""),
            }
            by_pid[pid] = row
            out.append(row)
        if adv and adv not in row["advertiser_ids"]:
            row["advertiser_ids"].append(adv)
            nm = str(p.get("advertiser_name") or "")
            if nm:
                row["advertiser_names"].append(nm)
        if not row["advertiser_name"]:
            row["advertiser_name"] = str(p.get("advertiser_name") or "")
    return out


def _dedup_pids(task_id: str) -> List[str]:
    """任务下商品ID（按 (子账号,商品) 目标取并集后去重），供罗盘商品卡等商品级阶段复用。"""
    pids: List[str] = []
    seen: Set[str] = set()
    for t in _dedup_targets(task_id):
        pid = t.get("product_id", "")
        if pid in seen:
            continue
        seen.add(pid)
        pids.append(pid)
    return pids


def _existing_video_skip_map(task_id: str) -> Dict[str, dict]:
    """从 videos 表读取「已下载成功」状态，构造下载跳过映射（状态机制）。

    - 键：target_key(advertiser_id, product_id)；历史无子账号的视频回退用 product_id 键；
    - 值：{"video_ids": set, "refs": set, "fps": set}（download_videos 兼容 set/list/dict）；
    - video_ref 每次榜单查询都会变化，优先用稳定指纹 video_fp 跳过已成功视频；
    - 已成功的数据再次执行下载时不再换取地址/重复下载。
    """
    from .workers_py.download_videos import target_key
    out: Dict[str, dict] = {}
    rows = storage.list_videos(task_id)
    task = storage.get_task(task_id) or {}
    # 同一业务日期已有视频也纳入跳过集合：即使新建了任务，当天已成功过的视频也不重复下载/扣额度。
    if task.get("date"):
        same_day = storage.list_videos_by_date(str(task.get("date") or ""))
        if same_day:
            merged = {str(v.get("id")): v for v in rows}
            for v in same_day:
                merged.setdefault(str(v.get("id")), v)
            rows = list(merged.values())
    for v in rows:
        pid = str(v.get("product_id") or "")
        if not pid:
            continue
        adv = str(v.get("advertiser_id") or "")
        # 同时写入 (子账号,商品) 键与商品键：历史无子账号视频也能按 video_id/video_fp 跳过，
        # 避免同一商品换子账号后重复下载已成功数据。
        keys = [pid]
        if adv:
            keys.append(target_key(adv, pid))
        vid = str(v.get("video_id") or "")
        ref = str(v.get("video_ref") or "")
        fp = str(v.get("video_fp") or "")
        for key in keys:
            slot = out.setdefault(key, {"video_ids": set(), "refs": set(), "fps": set(),
                                        "unsupported_fps": set()})
            if vid:
                slot["video_ids"].add(vid)
            if ref:
                slot["refs"].add(ref)
            if fp:
                slot["fps"].add(fp)
    # 终态「不支持下载」（如 play_url=aigc）记录在 downloads.issues_json：
    # 下次下载按稳定指纹跳过，不再消耗额度重试；这不算成功视频，不计入下载数。
    try:
        for dl in storage.list_downloads(task_id):
            pid = str(dl.get("product_id") or "")
            if not pid:
                continue
            raw = dl.get("issues_json") or "[]"
            try:
                issues = json.loads(raw) if raw else []
            except Exception:  # noqa: BLE001
                issues = []
            for it in issues if isinstance(issues, list) else []:
                if not isinstance(it, dict) or str(it.get("status") or "") != "unsupported":
                    continue
                fp = str(it.get("video_fp") or "")
                if not fp:
                    continue
                slot = out.setdefault(pid, {"video_ids": set(), "refs": set(), "fps": set(),
                                            "unsupported_fps": set()})
                slot.setdefault("unsupported_fps", set()).add(fp)
    except Exception:  # noqa: BLE001
        pass
    return out


def _persist_download_detail(task_id: str, detail: dict, round_targets: List, acc_name: str,
                             per_product: int = 0, source: str = "",
                             date_from: str = "", date_to: str = "",
                             quota_limited: bool = False) -> None:
    """把某账号一轮下载结果合并入库（跨账号续跑时保留其它/历史商品与已下载视频）。

    归属维度是 **(子账号, 商品)**：同一商品在多个子账号下各有自己的视频记录
    （videos.advertiser_id），历史无子账号的视频（advertiser_id 为空）原样保留。
    同时写入下载闭环字段（target/expected/downloaded/missing/source/date/download_status）。
    """
    from .workers_py.download_videos import map_download_status
    results = detail.get("results", []) or []
    unprocessed = {str(p) for p in (detail.get("unprocessed_products") or [])}

    def _key_of(adv, pid) -> Tuple[str, str]:
        """(子账号, 商品) 归属键。"""
        return (str(adv or ""), str(pid or ""))

    # 本轮「确实处理过」的目标：未打开且无视频的（额度跳过）不覆盖旧状态/旧视频
    handled: Set[Tuple[str, str]] = set()
    for r in results:
        pid = str(r.get("product_id"))
        if pid in unprocessed and not (r.get("videos") or []):
            continue
        handled.add(_key_of(r.get("advertiser_id"), pid))

    existing = storage.list_videos(task_id)
    prior_by_key: Dict[Tuple[str, str], List[dict]] = {}
    for v in existing:
        prior_by_key.setdefault(
            _key_of(v.get("advertiser_id"), v.get("product_id")), []).append(v)

    def _norm_old(v: dict) -> dict:
        return {
            "product_id": v.get("product_id"),
            "video_id": v.get("video_id"),
            "author": v.get("author", ""),
            "file": v.get("file_path", ""),
            "size": v.get("file_size", 0),
            "remaining_after": v.get("remaining_after"),
            "watch_cnt": v.get("watch_cnt"),
            "duration": v.get("duration"),
            "account": v.get("account", ""),
            "shop_id": v.get("shop_id", ""),
            "ref": v.get("video_ref", ""),
            "video_fp": v.get("video_fp", "") or "",
            "advertiser_id": v.get("advertiser_id", "") or "",
            "advertiser_name": v.get("advertiser_name", "") or "",
        }

    all_videos: List[dict] = []
    # 保留「本轮未处理目标」的历史视频
    for v in existing:
        if _key_of(v.get("advertiser_id"), v.get("product_id")) not in handled:
            all_videos.append(_norm_old(v))

    target = int(per_product or 0)
    pending_writes: List[Tuple[str, Dict[str, object]]] = []
    # 下载异常/不支持项按商品聚合（终态 unsupported 保留，其余用本轮最新结果）
    issues_acc: Dict[str, List[dict]] = {}
    for r in results:
        pid = str(r.get("product_id"))
        adv = str(r.get("advertiser_id") or "")
        key = _key_of(adv, pid)
        if key not in handled:
            continue
        r_acct = str(r.get("account") or acc_name)
        r_shop = _shop_id_for(r_acct)
        new_vids = r.get("videos") or []
        new_ids = {str(v.get("video_id")) for v in new_vids}
        prior = [v for v in prior_by_key.get(key, []) if str(v.get("video_id")) not in new_ids]
        for v in prior:
            all_videos.append(_norm_old(v))
        for v in new_vids:
            v["product_id"] = pid
            v["account"] = r_acct
            v["shop_id"] = r_shop
            # 子账号归属（来自 products 映射，取不到时为空串，不中断）
            v["advertiser_id"] = adv
            v["advertiser_name"] = str(r.get("advertiser_name") or "")
            all_videos.append(v)
        combined_count = len(prior) + len(new_vids)
        if new_vids:
            file_path = new_vids[0].get("file", "")
            last_rem = new_vids[-1].get("remaining_after")
        elif prior:
            file_path = prior[0].get("file_path", "")
            last_rem = prior[-1].get("remaining_after")
        else:
            file_path = ""
            last_rem = None
        vbytes = sum(int(v.get("size", 0) or 0) for v in new_vids) + \
            sum(int(v.get("file_size", 0) or 0) for v in prior)

        # ---- 下载闭环字段（按目标数判定状态）----
        expected = int(r.get("expected_videos") or 0)
        tgt = target if target > 0 else int(r.get("target_videos") or 0)
        # 本轮没有新增视频（全部跳过）且该商品已固定为终态时：沿用终态与累计数，
        # 不因重复执行/本地视频被删除而回退成 partial 或 0 个
        fixed = {} if new_vids else _fixed_terminal_download(task_id, pid)
        if fixed:
            fixed_n = max(int(fixed.get("video_count") or 0),
                          int(fixed.get("downloaded_videos") or 0))
            combined_count = max(combined_count, fixed_n)
            vbytes = max(vbytes, int(fixed.get("video_bytes") or fixed.get("file_size") or 0))
            tgt = max(tgt, int(fixed.get("target_videos") or 0))
            expected = max(expected, int(fixed.get("expected_videos") or 0))
        goal = tgt if tgt > 0 else expected
        legacy_status = str(r.get("status") or "pending")
        no_data = legacy_status == "no_data" and combined_count <= 0
        failed = legacy_status == "failed" and combined_count <= 0
        ql = bool(quota_limited and goal > 0 and combined_count < goal)
        dl_status = map_download_status(
            downloaded=combined_count, target=tgt, expected=expected,
            quota_limited=ql, no_data=no_data, failed=failed,
        )
        if fixed:
            dl_status = str(fixed.get("download_status") or dl_status)
        missing = max(0, goal - combined_count) if goal > 0 else 0
        # ---- 下载异常/不支持项（状态机制：unsupported 为终态，保留供前端追溯/下次跳过）----
        prior_issues: List[dict] = []
        try:
            dl_prior = storage.get_download(task_id, pid) or {}
            raw_p = dl_prior.get("issues_json") or "[]"
            prior_issues = json.loads(raw_p) if raw_p else []
            if not isinstance(prior_issues, list):
                prior_issues = []
        except Exception:  # noqa: BLE001
            prior_issues = []
        new_vid_set = {str(v.get("video_id") or "") for v in new_vids}
        new_fp_set = {str(v.get("video_fp") or "") for v in new_vids}
        kept_issues = [
            it for it in prior_issues
            if isinstance(it, dict) and str(it.get("status") or "") == "unsupported"
            and str(it.get("video_id") or "") not in new_vid_set
            and str(it.get("video_fp") or "") not in new_fp_set
        ]
        cur_issues = kept_issues + [x for x in (r.get("issues") or []) if isinstance(x, dict)]
        acc = issues_acc.setdefault(pid, [])
        seen_key = {(str(x.get("video_id") or ""), str(x.get("video_fp") or ""),
                     str(x.get("status") or "")) for x in acc if isinstance(x, dict)}
        for it in cur_issues:
            norm_i = {k: str(it.get(k) or "") for k in
                      ("video_id", "author", "video_fp", "status", "message")}
            ikey_i = (norm_i["video_id"], norm_i["video_fp"], norm_i["status"])
            if ikey_i in seen_key:
                continue
            seen_key.add(ikey_i)
            acc.append(norm_i)

        fields: Dict[str, object] = {
            "status": legacy_status,
            "file_path": file_path, "file_size": vbytes, "message": r.get("message", ""),
            "mode": "video", "video_count": combined_count, "video_bytes": vbytes,
            "quota_last": last_rem, "account": r_acct, "shop_id": r_shop,
            "target_videos": (tgt if tgt > 0 else (expected or combined_count)),
            "expected_videos": (expected or combined_count),
            "downloaded_videos": combined_count,
            "missing_videos": missing,
            "source": source or str(r.get("source") or ""),
            "date_from": date_from or "",
            "date_to": date_to or "",
            "download_status": dl_status,
        }
        # 记录实际命中/检查的罗盘类目；未查询的目标（额度跳过等）不覆盖旧值
        if "rank_category" in r or "rank_categories_checked" in r:
            fields["rank_category"] = str(r.get("rank_category") or "")
            fields["categories_checked"] = json.dumps(
                [str(x) for x in (r.get("rank_categories_checked") or []) if str(x)],
                ensure_ascii=False,
            )
        if dl_status == "complete" and legacy_status not in ("done", "no_data"):
            fields["status"] = "done" if combined_count > 0 else "no_data"
        elif dl_status == "quota_limited" and legacy_status in ("pending", "running", "skipped"):
            fields["status"] = "skipped"
        # downloads 表按 (task_id, product_id) 唯一：同一商品多子账号时先暂存，最后统一写，
        # 视频数/字节按商品汇总，避免后一条覆盖前一条。
        pending_writes.append((pid, fields))

    storage.replace_videos(task_id, all_videos)

    agg_by_pid: Dict[str, Dict[str, int]] = {}
    for v in all_videos:
        pid_v = str(v.get("product_id") or "")
        slot = agg_by_pid.setdefault(pid_v, {"n": 0, "bytes": 0})
        slot["n"] += 1
        slot["bytes"] += int(v.get("size") or v.get("file_size") or 0)
    for pid, fields in pending_writes:
        agg = agg_by_pid.get(pid)
        if agg:
            fields["video_count"] = max(int(fields.get("video_count") or 0), agg["n"])
            fields["video_bytes"] = max(int(fields.get("video_bytes") or 0), agg["bytes"])
            fields["downloaded_videos"] = max(int(fields.get("downloaded_videos") or 0), agg["n"])
        try:
            fields["issues_json"] = json.dumps(issues_acc.get(pid, []), ensure_ascii=False)
        except Exception:  # noqa: BLE001
            fields["issues_json"] = "[]"
        storage.upsert_download(task_id, pid, **fields)


def _run_download_auto(task_id: str, account: Optional[str],
                       begin_date: Optional[str] = None, end_date: Optional[str] = None,
                       per_product: Optional[int] = None,
                       product_ids: Optional[List] = None) -> None:
    """多用户自动切换下载：视频额度耗尽时切下一个已登录罗盘的用户(profile)，续跑未完成目标。

    目标维度是 (子账号, 商品)：同一商品在 N 个子账号下各下各的。
    每轮先用 videos 表按子账号统计已下载数，计算 remaining = target - existing，
    作为 remaining_by_product 传给 worker：切换账号后只补剩余数量，不重复消耗额度。
    """
    task = storage.get_task(task_id)
    biz_date = task["date"] if task else (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    targets = _select_targets(task_id, product_ids)
    # 本轮涉及的商品ID（去重）：下载状态行/闭环汇总只用它们，不牵连未选中的商品
    pids = list(dict.fromkeys(t.get("product_id", "") for t in targets))
    _per = per_product if per_product is not None else getattr(config, "VIDEOS_PER_PRODUCT", 0)
    _per_txt = "不限" if not _per else str(_per)
    src = "rank"
    _src_txt = _source_label()
    counts = storage.count_videos_by_product_adv(task_id)
    targets = _pending_targets(task_id, targets, _per, counts)
    if not targets:
        storage.update_task(task_id, status="done", stage="download_done",
                            message="所有商品均已达到目标数量，无需重复处理")
        _set_job(task_id, stage="download_done", running=False,
                 message="所有商品均已达到目标数量（跳过，未消耗额度）")
        return

    for pid in pids:
        storage.upsert_download(task_id, pid, status="running", message="", mode="video")
    _set_job(task_id, stage="download", running=True, total=len(targets), done=0,
             progress=None, switches=[], current_profile=account, source=src,
             message=f"{_src_txt}罗盘视频下载中（自动切换账号）… 共 {len(targets)} 个"
                     f"（子账号×商品）目标，每个 {_per_txt} 个视频，"
                     f"日期 {begin_date or end_date or biz_date}，"
                     f"任务上限 {config.VIDEOS_MAX_PER_TASK}")

    out_dir = str(_task_out_dir(task_id))
    out_json = str((config.DATA_DIR / f"download_{task_id}.json").resolve())
    from .workers_py.download_videos import download_videos, remaining_targets, target_key
    from .browser.compass_accounts import (
        build_profile_views, build_switch_plan,
        collect_retry_product_ids, remaining_video_budget, pending_after_round,
    )

    if end_date is None:
        end_date = biz_date
    if begin_date is None:
        begin_date = end_date  # 默认单日（不再用固定 N 天）

    progress_state: Dict[str, dict] = {}
    _quota_ctx = {"qkey": "", "last": None}

    def _on_progress(ev):
        try:
            if not isinstance(ev, dict):
                return
            # 每完成一次视频地址获取/下载就按真实剩余额度立即记账（动态更新）
            from .workers_py.download_videos import event_remaining
            rem = event_remaining(ev)
            qk = _quota_ctx["qkey"]
            if qk and rem is not None and rem != _quota_ctx["last"]:
                _quota_ctx["last"] = rem
                try:
                    storage.record_quota(
                        qk, rem, kind="preview",
                        note=(f"source=entity_ref_live account={current_profile_name or account} "
                              f"task={task_id} video={ev.get('video_id') or ''} "
                              f"status={ev.get('status') or ''}"),
                    )
                except Exception:
                    pass
            progress_state["auto"] = ev
            _set_job(task_id, progress={"multi": False,
                                        "account": current_profile_name or account, **ev})
        except Exception:
            pass

    compass_profiles = _compass_profile_names()
    if not compass_profiles:
        raise RuntimeError(
            "没有可用的罗盘账号：请先在「账号分配」页把用于下载的 Chrome 账号设为「罗盘」，或确认该账号已登录罗盘")
    compass_set = set(compass_profiles)
    current = _account_name(account)
    if current not in compass_set:
        current = compass_profiles[0]
    current_profile_name: Optional[str] = current
    views = [v for v in build_profile_views(switch_current=current)
             if v.profile in compass_set]
    plan = build_switch_plan(current, views, switch_order=compass_profiles)
    # 只允许人工分配为「罗盘」的 profile 参与下载与切换，按分配顺序排队；
    # 巨量/待分配账号即使登录了罗盘也不会被切换使用。
    queue: List[str] = []
    for nm in [current] + [it.profile for it in plan] + compass_profiles:
        if nm and nm in compass_set and nm not in queue:
            queue.append(nm)

    pending = list(targets)
    videos_done = 0
    skipped_existing_total = 0
    max_videos = 0 if _per == 0 else int(config.VIDEOS_MAX_PER_TASK)
    processed_pools: Set[str] = set()
    switches: List[dict] = []
    per_account: List[dict] = []
    attempted: Set[str] = set()
    # 罗盘搜索不到的商品：直接跳过，不再带到下一个账号重试
    no_data_ids: Set[str] = set()
    prev_profile: Optional[str] = None
    prev_key: Optional[str] = None
    prev_remaining: Optional[int] = None
    prev_exhausted = False
    budget_info: Dict[str, dict] = {}

    def _record_switch(from_p: str, to_p: str, from_key: str, to_key: str,
                       reason: str, rem_before: Optional[int], ok: bool, msg: str) -> None:
        try:
            storage.record_switch_event(
                task_id, from_p, to_p, from_quota_key=from_key or "", to_quota_key=to_key or "",
                reason=reason, remaining_before=rem_before, ok=ok, message=msg,
            )
        except Exception:
            pass
        switches.append({
            "from_profile": from_p, "to_profile": to_p, "from_quota_key": from_key,
            "to_quota_key": to_key, "reason": reason, "remaining_before": rem_before,
            "ok": bool(ok), "message": msg,
        })
        _set_job(task_id, switches=list(switches))

    idx = 0
    while idx < len(queue) and pending:
        if max_videos > 0 and videos_done >= max_videos:
            break
        prof = queue[idx]
        idx += 1
        if not prof or prof in attempted:
            continue
        attempted.add(prof)

        with _BROWSER_BUSY:
            # 切换 / 取得目标 profile 会话（串行；_BROWSER_BUSY 保证同一时刻仅一个会话）
            try:
                from .browser.session_factory import switch_to_profile
                session = switch_to_profile(prof)
            except Exception as e:  # noqa: BLE001
                _record_switch(prev_profile or "", prof, prev_key or "", "", "switch_failed",
                               prev_remaining, False, "切换失败：" + str(e).splitlines()[0][:200])
                continue

            from .browser.compass_identity import get_identity, identity_key
            ident = get_identity(prof) or {}
            qkey = identity_key(prof)
            if not ident.get("ok") or not qkey:
                _record_switch(prev_profile or "", prof, prev_key or "", "",
                               "not_logged_in_or_store_unknown", prev_remaining, False,
                               "切换后未识别到罗盘店铺，跳过（不猜测账号/店铺）")
                continue
            _quota_ctx["qkey"] = qkey
            _quota_ctx["last"] = None

            # 该用户本轮已使用过 → 跳过（不重复消耗视频地址额度）；不同用户即使同名/同店也照常判定
            if qkey in processed_pools:
                _record_switch(prev_profile or "", prof, prev_key or "", qkey, "same_user_used",
                               prev_remaining, True, "该罗盘用户本轮已使用，跳过")
                continue

            # 真实接口探测该用户当前剩余额度（全新 ref 实际调用一次 entity_by_ref，返回实际值）
            remaining = None
            probe_src = ""
            try:
                from .browser.shop_channels import _probe_remaining_by_cached_ref
                rem_p, probe_src = _probe_remaining_by_cached_ref(
                    session, getattr(session, "tab", None), ident.get("shop_id"))
                remaining = int(rem_p) if rem_p is not None else None
            except Exception:  # noqa: BLE001
                remaining = None
            if remaining is not None:
                try:
                    storage.record_quota(qkey, int(remaining), kind="preview",
                                         note=(f"source=api probe={probe_src or 'api'} "
                                               f"account={prof} task={task_id}"))
                except Exception:
                    pass
                if remaining <= 0:
                    _record_switch(prev_profile or "", prof, prev_key or "", qkey,
                                   "quota_zero", prev_remaining, True,
                                   "接口返回剩余额度为 0，跳过")
                    continue
            budget_info[prof] = {"quota_key": qkey, "preview_remaining": remaining,
                                 "source": ("api" if remaining is not None else "unknown")}

            if prev_profile is not None and prof != prev_profile:
                _record_switch(prev_profile, prof, prev_key or "", qkey,
                               "preview_exhausted" if prev_exhausted else "continue_pending",
                               prev_remaining, True, "切换成功")

            budget = (0 if max_videos <= 0
                      else remaining_video_budget(max_videos, videos_done))
            if max_videos > 0 and budget <= 0:
                break
            # 每轮重新统计已下载数 → remaining = target - existing（按子账号×商品累计）
            try:
                _round_counts = storage.count_videos_by_product_adv(task_id)
                _round_pid_counts = storage.count_videos_by_product(task_id)
            except Exception:
                _round_counts, _round_pid_counts = {}, {}
            remaining_map = remaining_targets(_per, {
                target_key(t.get("advertiser_id"), t.get("product_id")):
                    _done_count_for(t, _round_counts, _round_pid_counts)
                for t in pending
            })
            # 本账号仍无剩余额度的目标不再交给 worker（避免白扣额度）
            if _per > 0:
                round_pending = [
                    t for t in pending
                    if int(remaining_map.get(
                        target_key(t.get("advertiser_id"), t.get("product_id")), 0)) > 0
                ]
                if not round_pending:
                    pending = []
                    break
            else:
                round_pending = list(pending)
            # 同商品跨子账号去重：同一商品ID 只向罗盘取榜/下载一次，再按子账号分发结果，
            # 避免 N 个子账号重复搜索、重复下载、重复消耗 N 份视频地址额度。
            round_groups: Dict[str, List[dict]] = {}
            for t in round_pending:
                round_groups.setdefault(str(t.get("product_id") or ""), []).append(t)

            def _rem_for_target(t: dict) -> int:
                if _per <= 0:
                    return 0
                return int(remaining_map.get(
                    target_key(t.get("advertiser_id"), t.get("product_id")), 0) or 0)

            unique_round: List[dict] = []
            for _pid_grp, _grp in round_groups.items():
                if len(_grp) == 1:
                    unique_round.append(_grp[0])
                else:
                    # 取该商品剩余目标数最大的子账号作为代表，一次下载补足所有子账号所需最大值
                    unique_round.append(max(_grp, key=_rem_for_target))
            try:
                detail = download_videos(
                    session, unique_round, begin_date, end_date, out_dir, out_json,
                    per_product=_per, max_videos=budget,
                    progress_cb=_on_progress,
                    remaining_by_product=(remaining_map if _per > 0 else None),
                    existing_by_target=_existing_video_skip_map(task_id),
                    task_id=task_id,
                )
            except Exception as e:  # noqa: BLE001
                _record_switch(prev_profile or "", prof, prev_key or "", qkey, "download_failed",
                               prev_remaining, False, "下载异常：" + str(e).splitlines()[0][:200])
                prev_profile, prev_key = prof, qkey
                prev_remaining = remaining
                continue

            # 把商品级结果按 (子账号, 商品) 分发；视频字典逐个深拷贝，避免各子账号互相覆盖归属
            if any(len(g) > 1 for g in round_groups.values()):
                expanded_results: List[dict] = []
                for r in (detail.get("results") or []):
                    pid_r = str(r.get("product_id") or "")
                    group = round_groups.get(pid_r) or []
                    if len(group) <= 1:
                        expanded_results.append(r)
                        continue
                    base_videos = list(r.get("videos") or [])
                    for t in group:
                        adv_t = str(t.get("advertiser_id") or "")
                        cp = dict(r)
                        cp["advertiser_id"] = adv_t
                        cp["advertiser_name"] = str(t.get("advertiser_name") or "")
                        if _per > 0:
                            rem_t = int(remaining_map.get(target_key(adv_t, pid_r), 0) or 0)
                            picked_v = base_videos[:max(0, rem_t)]
                        else:
                            picked_v = base_videos
                        cp["videos"] = [dict(v) for v in picked_v]
                        expanded_results.append(cp)
                detail["results"] = expanded_results
                detail["total"] = len(expanded_results)
                for _k in ("done", "no_data", "failed", "skipped"):
                    detail[_k] = sum(1 for x in expanded_results
                                     if str(x.get("status") or "") == _k)
                partial_exp: List[dict] = []
                for p in detail.get("partial_products") or []:
                    pid_p = str(p.get("product_id") or "")
                    group_p = round_groups.get(pid_p) or []
                    if len(group_p) <= 1:
                        partial_exp.append(p)
                        continue
                    for t in group_p:
                        cp = dict(p)
                        cp["advertiser_id"] = str(t.get("advertiser_id") or "")
                        partial_exp.append(cp)
                detail["partial_products"] = partial_exp

        # 持久化本轮结果
        current_profile_name = prof
        _set_job(task_id, current_profile=prof)
        processed_pools.add(qkey)
        quota = detail.get("quota", {}) or {}
        _persist_download_detail(
            task_id, detail, round_pending, prof,
            per_product=_per, source=src, date_from=begin_date, date_to=end_date,
            quota_limited=bool(quota.get("exhausted")),
        )

        if quota.get("last_remaining") is not None:
            try:
                storage.record_quota(qkey, int(quota["last_remaining"]), kind="preview",
                                     note=f"source=api account={prof} task={task_id} "
                                          f"calls={quota.get('calls')} videos={detail.get('videos_downloaded')}")
            except Exception:
                pass
        # 详情额度台账已移除；仅保留视频地址额度。

        videos_done += int(detail.get("videos_downloaded") or 0)
        skipped_existing_total += int(detail.get("skipped_existing") or 0)
        retry_ids = set(collect_retry_product_ids(detail.get("results")))
        # 本轮罗盘搜索不到（无结果）的商品：直接跳过，不再跨账号重试
        for r in detail.get("results") or []:
            if str(r.get("status") or "") == "no_data":
                pid_nd = str(r.get("product_id") or "")
                if pid_nd:
                    no_data_ids.add(pid_nd)
                    retry_ids.discard(pid_nd)
        for p in detail.get("partial_products") or []:
            pidp = str(p.get("product_id"))
            if pidp:
                retry_ids.add(pidp)
        # 跨账号累计：未达目标数的目标带入下一个罗盘账号继续下载
        # （额度跳过/失败/榜单耗尽未达标——只要累计 < 目标就续跑；搜索不到的直接跳过）
        try:
            _after_pair = storage.count_videos_by_product_adv(task_id)
            _after_pid = storage.count_videos_by_product(task_id)
        except Exception:
            _after_pair, _after_pid = {}, {}
        _after = {target_key(a, p): n for (a, p), n in _after_pair.items()}
        _after.update(_after_pid)  # 商品级回退（历史数据无子账号）
        pending = [
            p for p in pending_after_round(pending, _after, _per, retry_ids)
            if str(p.get("product_id") or "") not in no_data_ids
        ]

        per_account.append({
            "profile": prof, "quota_key": qkey,
            "videos": int(detail.get("videos_downloaded") or 0),
            "skipped_existing": int(detail.get("skipped_existing") or 0),
            "done": int(detail.get("done") or 0),
            "failed": int(detail.get("failed") or 0),
            "skipped": int(detail.get("skipped") or 0),
            "preview_remaining": quota.get("last_remaining"),
        })
        _set_job(task_id, per_account=list(per_account),
                 quota_budget=[dict(b, profile=k) for k, b in budget_info.items()])

        prev_profile, prev_key = prof, qkey
        prev_remaining = quota.get("last_remaining") if quota.get("last_remaining") is not None else remaining
        prev_exhausted = bool(quota.get("exhausted"))

    # 收尾：按 videos 表累计数重算每商品 download_status（quota_limited / complete / partial）
    final_states = _finalize_download_statuses(
        task_id, pids, _per, src, begin_date, end_date, quota_limited=True)
    # 兼容旧 status 列：额度中断且未达标的商品标 skipped（保留真实失败/无数据原因）
    done_now = {d["product_id"]: d for d in storage.list_downloads(task_id)}
    for pid in pids:
        st = (done_now.get(pid) or {}).get("status")
        if st in (None, "running", "pending"):
            if final_states.get(pid) == "quota_limited":
                storage.upsert_download(task_id, pid, status="skipped",
                                        message="视频额度用尽且无其它可用账号，商品跳过", mode="video")

    downloads = storage.list_downloads(task_id)
    done_cnt = sum(1 for d in downloads if d.get("status") == "done")
    skipped_cnt = sum(1 for d in downloads if d.get("status") == "skipped")
    nodata_cnt = sum(1 for d in downloads if d.get("status") == "no_data")
    acc_brief = "；".join(
        f"{a['profile']}: 视频 {a['videos']}，剩余 {a['preview_remaining'] if a['preview_remaining'] is not None else '未知'}"
        for a in per_account
    ) or "无"
    total_videos_now = sum(int((storage.count_videos_by_product(task_id) or {}).get(p, 0))
                           for p in pids)
    # 0 个新视频不能显示“下载完成”：若已有成功数据（全部跳过）则保持 done，否则 no_data。
    if int(videos_done or 0) <= 0 and total_videos_now > 0:
        summary_msg = (f"{_src_txt}无新增视频（自动切换）：已下载成功 {total_videos_now} 个，"
                       f"本次跳过已存在 {skipped_existing_total} 个（成功数据不重复处理）；"
                       f"成功商品 {done_cnt}，额度跳过 {skipped_cnt}；账号消耗：{acc_brief}")
        final_status = "done"
    elif int(videos_done or 0) <= 0:
        summary_msg = (f"{_src_txt}未下载到视频（自动切换）：成功商品 {done_cnt}，未搜索到跳过 {nodata_cnt}，"
                       f"额度跳过 {skipped_cnt}，累计视频 0；账号消耗：{acc_brief}")
        final_status = "no_data"
    else:
        skip_note = (f"，已存在跳过 {skipped_existing_total}" if skipped_existing_total else "")
        nodata_note = (f"，未搜索到跳过 {nodata_cnt}" if nodata_cnt else "")
        summary_msg = (f"{_src_txt}下载完成（自动切换）：成功商品 {done_cnt}，额度跳过 {skipped_cnt}{nodata_note}，"
                       f"累计新增视频 {videos_done}{skip_note}；账号消耗：{acc_brief}")
        final_status = "done"
    closure = _closure_summary(task_id, pids, _per)
    if closure:
        summary_msg += f"；{closure}"
    unknown_note = ""
    if any(b.get("preview_remaining") is None for b in budget_info.values()):
        unknown_note = "；部分账号初始额度未知（页面未展示余量，未虚构）"
    storage.update_task(task_id, status=final_status, stage="download_done", done=done_cnt,
                        message=summary_msg + unknown_note)
    _set_job(task_id, stage="download_done", running=False, message=summary_msg + unknown_note,
             total=len(targets), done=done_cnt,
             current_profile=current_profile_name, switches=list(switches),
             per_account=list(per_account), source=src,
             detail={"done": done_cnt, "skipped": skipped_cnt, "videos_downloaded": videos_done,
                     "skipped_existing": skipped_existing_total, "accounts": list(per_account)})


def _ignored_reason_brief(ignored) -> str:
    """把被忽略标签原因压缩成计数摘要，避免错误信息被 10+ 条原始原因淹没。"""
    buckets: Dict[str, int] = {}
    for it in (ignored or []):
        r = str((it or {}).get("reason") or "忽略")
        if "非罗盘域名" in r:
            key = "非罗盘标签"
        elif "权限" in r:
            key = "无榜单权限"
        elif "冗余" in r or "多余" in r:
            key = "同用户/多余标签"
        elif "js运行环境" in r:
            key = "JS运行环境出错"
        elif "js超时" in r or "执行js超时" in r.lower() or "JS执行超时" in r:
            key = "JS执行超时"
        elif "CDP" in r or "Target.getTargets" in r or "无法附加" in r:
            key = "CDP超时无响应"
        elif "未登录" in r:
            key = "未登录罗盘"
        else:
            key = "其它忽略"
        buckets[key] = buckets.get(key, 0) + 1
    order = ["JS运行环境出错", "JS执行超时", "CDP超时无响应", "未登录罗盘",
             "同用户/多余标签", "无榜单权限", "非罗盘标签", "其它忽略"]
    parts = [f"{k} {buckets[k]} 个" for k in order if buckets.get(k)]
    return "、".join(parts)


def _pick_reusable_qianchuan_tab(target_infos, want_ctx: str,
                                 exclude_ids: Optional[Set[str]] = None) -> str:
    """从已打开的标签中挑一个可复用的千川工作标签（仅并发池首个槽使用）。

    exclude_ids 必须排除本次并发池新建的标签：否则第二个并发槽会把第一个槽刚建的
    标签当成「既有标签」再复用一次，导致并发 2 实际只有 1 个标签且两线程共用一个标签。
    """
    excl = exclude_ids or set()
    for tinfo in (target_infos or []):
        if str(tinfo.get("type") or "") != "page":
            continue
        tctx = str(tinfo.get("browserContextId") or "")
        if want_ctx:
            if tctx != want_ctx:
                continue
        elif tctx:
            continue
        tid = str(tinfo.get("targetId") or "")
        if not tid or tid in excl:
            continue
        if "qianchuan.jinritemai.com" in str(tinfo.get("url") or "").lower():
            return tid
    return ""


def _auto_upload_concurrency() -> int:
    """自动回传并发上限：读取运行期 UPLOAD_CONCURRENCY（1..UPLOAD_CONCURRENCY_MAX）。

    设置页保存后 config.UPLOAD_CONCURRENCY 即时更新，下一次启动回传调度即生效。
    """
    try:
        v = int(getattr(config, "UPLOAD_CONCURRENCY", 2) or 2)
    except Exception:  # noqa: BLE001
        v = 2
    try:
        hi = int(getattr(config, "UPLOAD_CONCURRENCY_MAX", 6) or 6)
    except Exception:  # noqa: BLE001
        hi = 6
    return max(1, min(v, hi))


def _pending_targets_after_shards_round(
    round_targets, detail, counts_pair, counts_pid, per_product, no_data_ids,
) -> List[dict]:
    """并行分片一轮结束后计算还要换其它罗盘用户续下的目标。

    per_product > 0 时以**累计已下载数 < 每商品目标数**为准（与串行自动切换口径一致）：
    即使本轮结果状态是 done（已下了一部分但候选耗尽/个别视频损坏失败），只要累计没
    达标就继续换用户补剩余数量；罗盘搜不到(no_data)的商品直接跳过不重试。
    per_product = 0（不限目标数）时沿用分片返回的 pending_targets。
    """
    if int(per_product or 0) <= 0:
        return [dict(t) for t in (detail.get("pending_targets") or [])]
    from .browser.compass_accounts import pending_after_round
    from .workers_py.download_videos import target_key

    counts: Dict[str, int] = {
        target_key(a, p): n for (a, p), n in (counts_pair or {}).items()
    }
    counts.update(counts_pid or {})
    nd = {str(x) for x in (no_data_ids or set()) if str(x)}
    out = pending_after_round(list(round_targets or []), counts, per_product)
    return [dict(t) for t in out if str(t.get("product_id") or "") not in nd]


def _run_download_by_shop(task_id: str, account: Optional[str] = None,
                          begin_date: Optional[str] = None, end_date: Optional[str] = None,
                          per_product: Optional[int] = None,
                          product_ids: Optional[List[str]] = None,
                          concurrency: Optional[int] = None) -> None:
    """罗盘多标签并行分片下载：单 Chrome 内多个已登录罗盘标签各自一个下载通道。

    业务口径：罗盘只作下载工具，不分店铺；账号/商品归属始终来自取数的
    (advertiser_id, product_id) 映射。这里的通道发现只用于复用已登录标签与额度，
    是纯下载调度手段，不按店铺拆分任务/账号/商品。

    - 通道发现（任务开始时做一次，写入进度消息）：枚举全部标签 → 逐个在该标签自己的
      页面上下文里识别罗盘登录身份（运行时可读，不依赖 profile 名/命令行参数）；
    - 分片：每个罗盘登录身份一个下载通道，通道内串行、通道间并行，并发上限
      = min(通道数, config.DOWNLOAD_CONCURRENCY)；
    - 额度：单通道额度耗尽即停该通道，其未完成目标记为待处理，其它通道继续；
    - 结果结构与旧版兼容（results/videos/quota/concurrency 等），额外给 channels[]。
    """
    session = None
    prep: List[dict] = []
    prepared_created_ids: List[str] = []
    # 逐商品自动回传：商品下载完成即入队，独立线程并发上传千川（不等全部商品下载完）
    upload_queue: Optional["queue.Queue"] = None
    upload_thread: Optional[threading.Thread] = None
    upload_stats = {"total": 0, "uploaded": 0, "failed": 0, "skipped": 0,
                    "rejected_spec": 0, "no_plan": 0}
    upload_stats_lock = threading.Lock()
    # 自动回传实时进度（前端 steps/message 轮询 job.upload_live 实时同步）
    live_lock = threading.Lock()
    upload_live = {
        "active": False, "phase": "", "product_id": "", "advertiser_id": "",
        "processed": 0, "uploaded": 0, "skipped": 0,
        "rejected_spec": 0, "failed": 0, "no_plan": 0,
    }
    dl_ui = {"active": False, "txt": ""}
    upload_tab_box: Dict[str, object] = {
        "created": set(), "used_existing": False, "first_slot_ready": False}
    upload_tab_lock = threading.Lock()
    upload_ctx_box: Dict[str, object] = {"resolved": False, "ctx": "", "primary": False}
    upload_account_box = {"name": ""}
    _cleanup_done = False

    def _cleanup_browser() -> None:
        """下载阶段收尾（幂等）：须在 job 标记 running=False 之前执行，避免前端看到完成
        后立刻开始下一步时与这里的关闭/清理并发，出现“任务结束后又自动拉起 Chrome/误关窗口”。

        - 停止自动回传线程并清理本次创建的罗盘临时标签；
        - Chrome 是程序启动的（含之前遗留、PID 可识别）时，下载/回传使用结束立即关闭整个浏览器，
          登录态已落盘，后续补跑回传会按需重新拉起，不再常驻占用；
        - 用户手动启动的 Chrome 绝不自动关闭，只释放当前工作会话。
        """
        nonlocal _cleanup_done
        if _cleanup_done:
            return
        _cleanup_done = True
        try:
            try:
                upload_stop.set()
            except Exception:  # noqa: BLE001
                pass
            if upload_queue is not None:
                upload_queue.put(None)
        except Exception:  # noqa: BLE001
            pass
        try:
            if upload_thread is not None and upload_thread.is_alive():
                upload_thread.join(timeout=30)
        except Exception:  # noqa: BLE001
            pass
        try:
            if session is not None and prepared_created_ids:
                from .browser.shop_channels import close_compass_tabs
                closed = close_compass_tabs(session, prepared_created_ids)
                _LOG.info("清理罗盘下载临时窗口 task=%s closed=%d/%d",
                          task_id, len(closed), len(prepared_created_ids))
        except Exception:  # noqa: BLE001
            pass
        try:
            from .browser import session_factory as _sf
            if _sf.is_program_owned():
                # 罗盘/下载使用结束立即关闭程序启动的 Chrome（登录态已落盘，补跑回传会按需重开）
                _sf.close_chrome()
                _LOG.info("下载阶段结束立即关闭本次启动的 Chrome task=%s", task_id)
            else:
                _sf.detach_current()
                _LOG.info("下载阶段结束释放会话（用户 Chrome 不自动关闭）task=%s", task_id)
        except Exception:  # noqa: BLE001
            pass

    try:
        task = storage.get_task(task_id)
        biz_date = task["date"] if task else (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        targets = _select_targets(task_id, product_ids)
        pids = list(dict.fromkeys(t.get("product_id", "") for t in targets))
        _per = per_product if per_product is not None else getattr(config, "VIDEOS_PER_PRODUCT", 0)
        src = "rank"
        _src_txt = _source_label()
        counts = storage.count_videos_by_product_adv(task_id)
        targets = _pending_targets(task_id, targets, _per, counts)
        if not targets:
            # 已全部下载到目标数量：不重新消耗罗盘额度，但继续执行下方
            # “重新执行补传队列”，补传上次失败/中断的回传目标。
            _LOG.info("下载目标均已达成 task=%s，跳过下载仅处理待回传目标", task_id)

        if end_date is None:
            end_date = biz_date
        if begin_date is None:
            begin_date = end_date

        for pid in pids:
            storage.upsert_download(task_id, pid, status="running", message="", mode="video")
        with live_lock:
            upload_live.update({
                "active": False, "phase": "", "product_id": "", "advertiser_id": "",
                "processed": 0, "uploaded": 0, "skipped": 0,
                "rejected_spec": 0, "failed": 0, "no_plan": 0,
            })
        dl_ui["active"] = True
        dl_ui["txt"] = ""
        _set_job(task_id, stage="download", running=True, total=len(targets), done=0,
                 progress=None, channels=[], source=src,
                 upload_live=dict(upload_live), auto_upload=False, upload={},
                 message=f"{_src_txt}多标签并行下载：正在发现罗盘下载通道…（共 {len(targets)} 个"
                         f"（子账号×商品）目标，日期 {begin_date}~{end_date}）")

        out_dir = str(_task_out_dir(task_id))
        out_json = str((config.DATA_DIR / f"download_{task_id}.json").resolve())
        from .browser.shop_channels import (
            DiscoveryResult, close_compass_tabs, discover_shop_channels,
            format_discovery, prepare_compass_tabs)
        from .workers_py.download_shards import resolve_concurrency, run_shop_shards
        from .workers_py.download_videos import remaining_targets, target_key
        acc_name = _account_name(account)

        # 多 profile 并行必须 attach 到当前这个 Chrome（绝不能因切换 profile 而重开浏览器）
        session = _get_session(None)
        prep: List[dict] = []
        prof_names = _compass_profile_names()
        profile_queue: List[str] = list(prof_names)
        conc_limit = resolve_concurrency(len(prof_names), concurrency)
        seen_channels: List = []
        usable: List = []
        ignored_all: List[dict] = []
        created_open_ids: set = set()

        def _remember_ids(ids) -> None:
            for tid in (ids or []):
                s = str(tid or "")
                if not s:
                    continue
                created_open_ids.add(s)
                if s not in prepared_created_ids:
                    prepared_created_ids.append(s)

        def _cleanup_ids(ids) -> None:
            """关闭本次由程序创建/打开的标签，释放内存；复用用户原有标签不关闭。"""
            targets_ids = [str(t) for t in (ids or []) if str(t) in created_open_ids]
            if not targets_ids:
                return
            try:
                close_compass_tabs(session, targets_ids)
            except Exception:  # noqa: BLE001
                pass
            for tid in targets_ids:
                created_open_ids.discard(tid)
                if tid in prepared_created_ids:
                    prepared_created_ids.remove(tid)

        def _activate_from_profile(name: str) -> List:
            """按需为一个 Chrome 用户打开唯一标签并真实探测额度。

            - 有额度 → 保留该标签作为一个下载通道；
            - 额度为 0 / 探测失败 / 未登录 / 无权限 → 立即关闭本次新建标签并跳过；
            绝不一次打开全部用户窗口，也不把未知额度当可用通道。
            """
            _set_job(task_id, message=(
                f"{_src_txt}多标签并行下载：正在准备并实测罗盘用户 {name} 的额度"
                f"（剩余未探测用户 {len(profile_queue)} 个）…"))
            try:
                prep_one = prepare_compass_tabs(session, [name])
            except Exception as e:  # noqa: BLE001
                prep_one = [{"profile": name, "ok": False, "error": str(e)[:160]}]
            prep.extend(prep_one or [])
            info = (prep_one or [{}])[0] if prep_one else {}
            tid = str(info.get("tab_id") or "")
            created = bool(
                tid and info.get("ok")
                and (info.get("action") == "created" or info.get("opened_by_us")))
            if created:
                _remember_ids([tid])
            if not info.get("ok") or not tid:
                why = str(info.get("error") or "准备罗盘标签失败（未返回可用标签）")
                ignored_all.append({"profile": name, "reason": "准备罗盘标签失败：" + why})
                if tid and created:
                    _cleanup_ids([tid])
                return []
            disc = discover_shop_channels(
                session, preferred_tab_ids=[tid], profile_by_tab={tid: name},
                only_tab_ids=[tid], retry_empty=False)
            ignored_all.extend(disc.ignored or [])
            seen_channels.extend(disc.channels or [])
            for _c in (disc.channels or []):
                if _c.remaining is None:
                    continue
                try:
                    storage.record_quota(
                        _c.key, int(_c.remaining), kind="preview",
                        note=(f"discover task={task_id} shop={_c.shop_name or _c.shop_id} "
                              f"source={_c.remaining_source or 'page'}"))
                except Exception:  # noqa: BLE001
                    pass
            ch = next((c for c in (disc.channels or []) if c.usable), None)
            if ch is None:
                if created and tid:
                    _cleanup_ids([tid])
                rec = (disc.channels or [None])[0]
                _LOG.info("罗盘用户未纳入并行 task=%s user=%s reason=%s",
                          task_id, name,
                          (getattr(rec, "reason", "") if rec is not None else "")
                          or disc.error or "未取得可用额度")
                return []
            if created and ch.tab_id:
                _remember_ids([str(ch.tab_id)])
            _LOG.info("罗盘通道激活 task=%s user=%s shop=%s(%s) 剩余=%s source=%s",
                      task_id, ch.profile or name, ch.shop_name, ch.shop_id,
                      ch.remaining, ch.remaining_source)
            usable.append(ch)
            return [ch]

        def _fill_active(active_now: List, limit: int) -> List:
            """按需探测用户，直到活跃通道达到 limit 或全部用户都已探测。"""
            added: List = []
            while len(active_now) + len(added) < max(1, int(limit)) and profile_queue:
                name = profile_queue.pop(0)
                added.extend(_activate_from_profile(name))
            return added

        no_channel_error = ""
        with _BROWSER_BUSY:
            if not prof_names:
                no_channel_error = (
                    "没有可用于罗盘下载的 Chrome 用户：请先在「账号分配」把用于下载的 Chrome 账号"
                    "设为「罗盘」，或确认该账号已登录罗盘")
                active_channels = []
                discovery = DiscoveryResult(ok=False, channels=[], ignored=[], total_tabs=0)
            else:
                _set_job(task_id, message=(
                    f"{_src_txt}多标签并行下载：按需准备罗盘用户窗口（并发上限 {conc_limit}，"
                    f"不会一次打开全部 {len(prof_names)} 个用户）…"))
                active_channels = _fill_active([], conc_limit)
                discovery = DiscoveryResult(
                    ok=bool(seen_channels), channels=list(seen_channels),
                    ignored=list(ignored_all),
                    total_tabs=len(seen_channels) + len(ignored_all) + len(profile_queue))
        if no_channel_error:
            _LOG.warning("罗盘下载通道不可用 task=%s: %s", task_id, no_channel_error)
            _set_job(task_id, channels=discovery.to_dict(), shops=len(seen_channels),
                     message=f"{_src_txt}下载无法进行：{no_channel_error}；"
                             f"正在检查是否有未完成回传任务…")
        else:
            _LOG.info("罗盘通道发现 task=%s mode=on-demand active=%d usable=%d ignored=%d "
                      "queued=%d %s", task_id, len(active_channels), len(usable),
                      len(ignored_all), len(profile_queue), format_discovery(discovery))
            _set_job(task_id, channels=discovery.to_dict(), shops=len(seen_channels),
                     message=f"{_src_txt}多标签并行下载：{format_discovery(discovery)}")
        if not active_channels and not no_channel_error:
            ignored_brief = _ignored_reason_brief(discovery.ignored)
            quota_zero = [
                c for c in discovery.channels
                if c.remaining is not None and int(c.remaining) <= 0
            ]
            probe_failed = [c for c in discovery.channels if c.remaining is None]
            if discovery.channels and (quota_zero or probe_failed):
                parts_ch = []
                for c in discovery.channels:
                    label = (f"{c.profile or c.tab_id[:8]}·" +
                             (f"{c.shop_name}({c.shop_id})" if c.shop_name and c.shop_id
                              else (c.shop_name or c.shop_id or "未识别店铺")))
                    if c.remaining is not None and int(c.remaining) <= 0:
                        parts_ch.append(label + "(剩余 0)")
                    elif c.remaining is None:
                        parts_ch.append(label + "(额度探测失败)")
                    else:
                        parts_ch.append(label + f"(剩余 {c.remaining}，{c.reason or '不可用'})")
                ch_txt = "、".join(parts_ch)
                msg = f"所有已探测罗盘用户均无可用额度：{ch_txt}"
                if discovery.ignored:
                    msg += (f"；另有 {len(discovery.ignored)} 个用户/标签未识别"
                            f"（{ignored_brief}）")
                msg += ("。请确认对应 Chrome 用户已登录罗盘、有榜单权限且当天有剩余额度后重试，"
                        "或在「账号分配」逐个点「刷新额度」实时探测")
                no_channel_error = msg
            else:
                reason_texts = [str((it or {}).get("reason") or "") for it in discovery.ignored]
                cdp_bad = sum(
                    1 for r in reason_texts
                    if any(k in r for k in ("CDP", "js运行环境", "js超时", "执行js超时",
                                            "JS执行超时", "无法附加"))
                )
                if not discovery.channels and cdp_bad:
                    no_channel_error = (
                        f"未识别到可用罗盘通道：{cdp_bad} 个罗盘标签无响应（JS 执行失败/CDP 超时，"
                        f"Chrome 可能卡顿）。请关闭多余 Chrome 窗口后重新执行；"
                        f"忽略摘要：{ignored_brief}"
                    )
                else:
                    detail = discovery.error or format_discovery(discovery)
                    prep_issues = [
                        f"{p.get('profile')}:{p.get('error') or p.get('action') or '未知'}"
                        for p in (prep or [])
                        if p.get("error") or not p.get("ok")
                    ]
                    if prep_issues:
                        detail += "；标签准备异常：" + "；".join(prep_issues[:6])[:400]
                    no_channel_error = (
                        "没有可用的罗盘下载通道（需各 profile 已登录罗盘且打开罗盘页面）：" + detail
                    )
            _LOG.warning("罗盘下载通道不可用 task=%s: %s", task_id, no_channel_error)
            _set_job(task_id, channels=discovery.to_dict(), shops=len(seen_channels),
                     message=f"{_src_txt}下载无法进行：{no_channel_error}；"
                             f"正在检查是否有未完成回传任务…")

        # 每目标剩余量（按子账号×商品累计：只补 target - existing）
        _counts_now = storage.count_videos_by_product_adv(task_id)
        _counts_now_pid = storage.count_videos_by_product(task_id)
        _remaining = remaining_targets(_per, {
            target_key(t.get("advertiser_id"), t.get("product_id")):
                _done_count_for(t, _counts_now, _counts_now_pid)
            for t in targets
        })

        conc = resolve_concurrency(len(active_channels), concurrency)
        avail_brief = "、".join(
            (f"{c.profile or c.tab_id[:8]}·"
             + (f"{c.shop_name}({c.shop_id})" if c.shop_name and c.shop_id
                else (c.shop_name or c.shop_id or "未识别店铺"))
             + (f"（剩余 {c.remaining}）" if c.remaining is not None else ""))
            for c in active_channels) or "无"
        why_list: List[str] = []
        for c in discovery.channels:
            if not c.usable:
                why_list.append(
                    f"{c.profile or c.shop_name or c.shop_id or '标签'}：{c.reason or '不可用'}")
        for it in discovery.ignored:
            reason = str(it.get("reason") or "")
            if any(k in reason for k in ("无权限", "剩余额度", "未登录", "探测失败")):
                label = it.get("profile") or it.get("shop_name") or it.get("shop_id") or \
                    f"标签{(it.get('tab_id') or '')[:8]}"
                why_list.append(f"{label}：{reason}")
        why_txt = ("；未纳入并行：" + " | ".join(dict.fromkeys(why_list[:5]))) if why_list else ""
        if not no_channel_error:
            _set_job(task_id, concurrency=conc,
                     message=f"{_src_txt}多标签并行下载中：可用罗盘通道 {len(active_channels)} 个"
                             f"（{avail_brief}）{why_txt}；待切换用户 {len(profile_queue)} 个；"
                             f"并发 {conc}（当前仅打开 {len(active_channels)} 个罗盘窗口 + 1 个回传标签）；"
                             f"共 {len(targets)} 个目标")

        # 每个用户各自报进度（按用户名分组，避免互相覆盖）
        progress_state: Dict[str, dict] = {}
        dl_stats = {"downloaded": 0, "failed": 0}

        def _upload_live_snapshot() -> dict:
            with live_lock:
                return dict(upload_live)

        def _compose_live_message() -> str:
            """下载进度 + 逐商品回传进度合并为一条实时状态（两阶段并发时都可见）。"""
            ul = _upload_live_snapshot()
            dl_txt = str(dl_ui.get("txt") or "")
            up_txt = ""
            if ul.get("active") or int(ul.get("processed") or 0) > 0:
                parts = [f"逐商品回传中：已处理 {int(ul.get('processed') or 0)} 条视频",
                         f"成功 {int(ul.get('uploaded') or 0)}",
                         f"跳过（计划不可用/授权失效） {int(ul.get('skipped') or 0)}"]
                if int(ul.get("rejected_spec") or 0):
                    parts.append(f"规格不符 {int(ul.get('rejected_spec') or 0)}")
                if int(ul.get("failed") or 0):
                    parts.append(f"失败 {int(ul.get('failed') or 0)}")
                if int(ul.get("no_plan") or 0):
                    parts.append(f"无计划 {int(ul.get('no_plan') or 0)}")
                cur_pid = str(ul.get("product_id") or "")
                if cur_pid:
                    cur_adv = str(ul.get("advertiser_id") or "")
                    cur = f"当前 商品 {cur_pid}" + (f"（子账号 {cur_adv}）" if cur_adv else "")
                    parts.append(cur)
                if ul.get("phase") == "preparing":
                    parts.append("准备上传")
                elif ul.get("phase") == "uploading":
                    parts.append("上传中")
                up_txt = "；".join(parts)
            if dl_txt and up_txt:
                return f"{dl_txt}；{up_txt}"
            return dl_txt or up_txt

        def _push_live(extra: Optional[dict] = None) -> None:
            kw: Dict[str, object] = {"upload_live": _upload_live_snapshot()}
            live_msg = _compose_live_message()
            if live_msg:
                kw["message"] = live_msg
            if extra:
                kw.update(extra)
            _set_job(task_id, **kw)

        def _on_progress(ev):
            try:
                if not isinstance(ev, dict):
                    return
                who = str(ev.get("profile") or ev.get("shop_name") or ev.get("shop_id")
                          or ev.get("channel") or "")
                if who:
                    progress_state[who] = ev
                ph = str(ev.get("phase") or "")
                st = str(ev.get("status") or "")
                if ph == "video" and st == "done":
                    dl_stats["downloaded"] += 1
                if st in ("failed", "skipped_unsupported", "no_play_url", "entity_failed"):
                    dl_stats["failed"] += 1
                    _LOG.warning("下载视频未成功 task=%s channel=%s pid=%s vid=%s status=%s msg=%s",
                                 task_id, who, ev.get("product_id"), ev.get("video_id"),
                                 st, str(ev.get("message") or "")[:180])
                detail_txt = ""
                if ph == "video":
                    detail_txt = f"视频 {ev.get('video_id') or '-'} {st or '处理中'}"
                elif ph in ("product", "list"):
                    detail_txt = f"商品 {ev.get('product_id') or '-'} {st or '处理中'}"
                if ev.get("message"):
                    detail_txt += f"（{str(ev.get('message'))[:80]}）"
                msg_now = (f"{_src_txt}多标签并行下载中：通道 {len(active_channels)}，并发 {conc}；"
                           f"已下载 {dl_stats['downloaded']}，失败/跳过 {dl_stats['failed']}；"
                           + (f"{who} " if who else "") + (detail_txt or "处理中"))
                dl_ui["active"] = True
                dl_ui["txt"] = msg_now
                pstate = ({"multi": True, "accounts": dict(progress_state)} if who
                          else {"multi": False, "account": acc_name, **ev})
                _push_live({"progress": pstate})
            except Exception:  # noqa: BLE001
                pass

        # 每个商品完成即增量落库：即使下载仍在进行，前端也能实时看到已下载的视频/数量
        persist_lock = threading.Lock()
        upload_queue = queue.Queue()
        upload_stop = threading.Event()

        # 自动回传并发标签池：固定并发槽数量，任务动态分配、标签跨任务/子账号/计划复用，
        # 不再按子账号绑定标签（避免某子账号完成后标签闲置导致实际并发下降）。
        upload_create_lock = threading.Lock()
        upload_pool_cond = threading.Condition()
        upload_pool_state: Dict[str, object] = {"idle": [], "all": [], "creating": 0}

        def _create_upload_tab():
            """在回传账号所在 browserContext 内新建（或首次复用）一个上传标签。"""
            with upload_create_lock:
                try:
                    from .browser.session_factory import (
                        _map_contexts, _open_profile_window, _running_profile, _target_infos)
                    page_obj = session.page
                    if not upload_ctx_box.get("resolved"):
                        acct, _note = _resolve_upload_account(None)
                        if not acct:
                            _LOG.warning("自动回传未解析到可用千川账号 task=%s", task_id)
                            return None
                        upload_account_box["name"] = acct
                        cmap = _map_contexts(page_obj) or {}
                        # _map_contexts 返回 {browserContextId: profile}，这里要按账号反查 ctx
                        ctx = next((str(cid) for cid, prof in cmap.items()
                                    if str(prof) == acct), "")
                        is_primary = False
                        if not ctx:
                            # 启动 Chrome 时的主 profile 窗口使用默认 browserContext，
                            # TargetInfo 不带 browserContextId，_map_contexts 无法映射；
                            # 若回传账号就是当前主 profile，则在默认上下文里找/建千川标签。
                            primary = ""
                            try:
                                primary = str(_running_profile() or "")
                            except Exception:  # noqa: BLE001
                                pass
                            is_primary = (primary == acct) or (not primary and acct == "Default")
                            if not is_primary:
                                try:
                                    _open_profile_window(acct)
                                except Exception:  # noqa: BLE001
                                    pass
                                for _ in range(8):
                                    time.sleep(1.0)
                                    cmap = _map_contexts(page_obj) or {}
                                    ctx = next((str(cid) for cid, prof in cmap.items()
                                                if str(prof) == acct), "")
                                    if ctx:
                                        break
                            if not ctx and not is_primary:
                                _LOG.warning(
                                    "自动回传找不到千川账号标签上下文 task=%s acct=%s primary=%s",
                                    task_id, acct, primary)
                                return None
                        upload_ctx_box.update({"resolved": True, "ctx": ctx or "",
                                               "primary": is_primary})
                    want_ctx = str(upload_ctx_box.get("ctx") or "") or None
                    tid = ""
                    created_ids = set(upload_tab_box.get("created") or set())
                    # 仅并发池**第一个槽**检查是否复用用户早已打开的千川工作标签；
                    # 本次新建的标签（created_ids）绝不能当作既有标签被后续槽再次复用，
                    # 否则并发 2 时第二个槽会拿到第一个槽的标签，Chrome 里始终只有 1 个标签。
                    if not upload_tab_box.get("first_slot_ready"):
                        tid = _pick_reusable_qianchuan_tab(
                            _target_infos(page_obj), str(want_ctx or ""), created_ids)
                        if tid:
                            upload_tab_box["used_existing"] = True
                        upload_tab_box["first_slot_ready"] = True
                    if not tid:
                        create_args = {"url": "https://qianchuan.jinritemai.com/uni-prom"}
                        if want_ctx:
                            create_args["browserContextId"] = want_ctx
                        created = page_obj.run_cdp("Target.createTarget", **create_args) or {}
                        tid = str((created or {}).get("targetId") or "")
                        if tid:
                            upload_tab_box["created"].add(tid)
                    if not tid:
                        return None
                    tab_obj = page_obj.get_tab(tid)
                    if tab_obj is None:
                        return None
                    time.sleep(0.6)
                    return tab_obj
                except Exception as e:  # noqa: BLE001
                    _LOG.warning("自动回传打开千川标签失败 task=%s: %s",
                                 task_id, str(e)[:160])
                    return None

        def _acquire_upload_tab():
            """从并发标签池领取一个标签：优先复用空闲标签，不足并发槽则新建一个。"""
            while True:
                do_create = False
                with upload_pool_cond:
                    idle = upload_pool_state["idle"]
                    while idle:
                        cur = idle.pop()
                        try:
                            if not getattr(cur, "closed", False):
                                return cur
                        except Exception:  # noqa: BLE001
                            pass
                    total = len(upload_pool_state["all"]) + int(upload_pool_state["creating"])
                    if total < _auto_upload_concurrency():
                        upload_pool_state["creating"] = int(upload_pool_state["creating"]) + 1
                        do_create = True
                    else:
                        if upload_stop.is_set():
                            return None
                        upload_pool_cond.wait(timeout=1.0)
                        continue
                if do_create:
                    tab_obj = None
                    try:
                        # 新建标签偶发失败时多轮重试：不能因一次瞬时失败把该槽整批目标判失败
                        for _try in (1, 2, 3, 4):
                            tab_obj = _create_upload_tab()
                            if tab_obj is not None:
                                break
                            time.sleep(0.6)
                    except Exception:  # noqa: BLE001
                        tab_obj = None
                    with upload_pool_cond:
                        upload_pool_state["creating"] = max(
                            0, int(upload_pool_state["creating"]) - 1)
                        if tab_obj is not None:
                            # 防御：同一标签对象/同一 tab_id 绝不能被当成两个并发槽
                            dup = False
                            new_tid = str(getattr(tab_obj, "tab_id", "") or "")
                            for x in upload_pool_state["all"]:
                                try:
                                    if x is tab_obj or (
                                            new_tid and
                                            str(getattr(x, "tab_id", "") or "") == new_tid):
                                        dup = True
                                        break
                                except Exception:  # noqa: BLE001
                                    pass
                            if dup:
                                _LOG.warning(
                                    "[自动回传-并发标签池] task=%s 检测到重复标签 tab=%s，"
                                    "放弃该并发槽避免两线程共用同一标签",
                                    task_id, new_tid[:10])
                                tab_obj = None
                            else:
                                upload_pool_state["all"].append(tab_obj)
                        upload_pool_cond.notify_all()
                    if tab_obj is None:
                        return None
                    _LOG.info(
                        "[自动回传-并发标签池] task=%s 领取标签=%s 池大小=%d 并发上限=%d",
                        task_id, str(getattr(tab_obj, "tab_id", ""))[:10],
                        len(upload_pool_state["all"]), _auto_upload_concurrency())
                    return tab_obj

        def _release_upload_tab(tab_obj) -> None:
            """归还标签到池中复用；标签若已关闭则从池中移除，下次自动补建。"""
            if tab_obj is None:
                return
            closed = False
            try:
                closed = bool(getattr(tab_obj, "closed", False))
            except Exception:  # noqa: BLE001
                closed = True
            with upload_pool_cond:
                if closed:
                    upload_pool_state["all"] = [
                        x for x in upload_pool_state["all"] if x is not tab_obj]
                elif not any(x is tab_obj for x in upload_pool_state["idle"]):
                    upload_pool_state["idle"].append(tab_obj)
                upload_pool_cond.notify_all()

        def _record_upload_result(pid: str, adv: str, ad_id: str, fp: str,
                                  local_id: str, r: dict) -> None:
            status = str(r.get("status") or "failed")
            msg = str(r.get("message") or "")
            mid = str(r.get("material_id") or "")
            try:
                storage.record_uploaded_material(
                    task_id, pid, fp, name=os.path.basename(fp),
                    video_id=local_id, advertiser_id=adv, status=status,
                    message=msg, ad_id=str(r.get("ad_id") or ad_id),
                    target_kind="plan_creative",
                    creative_id=(mid if status == "uploaded" else ""),
                    item_id=(mid if status == "uploaded" else ""),
                    profile=upload_account_box.get("name") or "",
                )
            except Exception:  # noqa: BLE001
                pass
            _LOG.log(
                logging.INFO if status in ("uploaded", "skipped_already_present") else logging.WARNING,
                "[回传结果] task=%s pid=%s adv=%s ad=%s video=%s file=%s status=%s material_id=%s msg=%s",
                task_id, pid, adv, str(r.get("ad_id") or ad_id),
                local_id, os.path.basename(fp), status, mid, msg[:500],
            )
            with upload_stats_lock:
                upload_stats["total"] += 1
                if status == "uploaded":
                    upload_stats["uploaded"] += 1
                elif status == "skipped_already_present":
                    upload_stats["skipped"] += 1
                elif status == "rejected_spec":
                    upload_stats["rejected_spec"] += 1
                else:
                    upload_stats["failed"] += 1
                up_now = {"target": "plan", "dry_run": False,
                          "uploaded": upload_stats["uploaded"],
                          "failed": upload_stats["failed"],
                          "skipped": upload_stats["skipped"],
                          "rejected_spec": upload_stats["rejected_spec"],
                          "total_plans": upload_stats["total"],
                          "done_plans": upload_stats["total"],
                          "auto": True}
                up_counts = {k: int(upload_stats[k]) for k in
                             ("total", "uploaded", "failed", "skipped", "rejected_spec")}
            with live_lock:
                upload_live.update({
                    "active": True, "phase": "uploading",
                    "processed": up_counts["total"],
                    "uploaded": up_counts["uploaded"],
                    "skipped": up_counts["skipped"],
                    "rejected_spec": up_counts["rejected_spec"],
                    "failed": up_counts["failed"],
                })
                if not upload_live.get("product_id"):
                    upload_live["product_id"] = pid
                if adv:
                    upload_live["advertiser_id"] = adv
            _push_live({"upload": up_now})

        def _product_upload_owners(pid: str) -> List[dict]:
            """商品回传归属：取数 products 中该商品的有单子账号；多账号时全部保留。"""
            owners = [
                p for p in storage.list_product_advertisers(task_id)
                if str(p.get("product_id") or "") == pid
                and str(p.get("advertiser_id") or "")
            ]
            with_orders = [p for p in owners if int(p.get("orders") or 0) > 0]
            return with_orders or owners

        # 自动回传调度：商品线程只负责把目标写入 upload_targets，调度线程按子账号并发上传；
        # 多个商品/多个子账号的目标汇总到同一调度队列，避免旧版「单线程 + 单标签」退化为串行。
        upload_event = threading.Event()
        upload_gen_lock = threading.Lock()
        upload_drain = threading.Event()
        upload_gen = 0

        def _wake_upload() -> None:
            nonlocal upload_gen
            with upload_gen_lock:
                upload_gen += 1
            upload_event.set()

        def _prepare_upload_targets(res: dict) -> bool:
            """把商品视频展开为 upload_targets 待回传行；返回是否有新目标需要调度上传。"""
            pid = str(res.get("product_id") or "")
            if not pid:
                return False
            # 以数据库商品级视频为准（一个商品只有一份视频），缺失时回退本次结果
            raw_vids = [
                {"file": v.get("file_path", ""), "video_id": v.get("video_id", "")}
                for v in storage.list_videos(task_id)
                if str(v.get("product_id") or "") == pid
            ]
            if not raw_vids:
                raw_vids = list(res.get("videos") or [])
            vids: List[dict] = []
            seen_vid: Set[str] = set()
            for v in raw_vids:
                if not isinstance(v, dict):
                    continue
                fp = str(v.get("file") or v.get("file_path") or "")
                if not fp or not os.path.exists(fp):
                    continue
                local_id = str(v.get("video_id") or Path(fp).stem)
                if local_id in seen_vid:
                    continue
                seen_vid.add(local_id)
                vids.append({"file": fp, "video_id": local_id})
            if not vids:
                _LOG.warning(
                    "[自动回传跳过] task=%s pid=%s 没有可用本地视频（db_videos=%d raw=%d，"
                    "可能文件缺失或路径不存在）",
                    task_id, pid, len(raw_vids), len(res.get("videos") or []),
                )
                return False
            with live_lock:
                upload_live.update({
                    "active": True, "phase": "preparing",
                    "product_id": pid, "advertiser_id": "",
                })
            _push_live()
            from .upload_queue import build_product_upload_targets
            ts = build_product_upload_targets(
                task_id, pid, vids,
                include_zero_order_plans=bool(getattr(config, "UPLOAD_INCLUDE_ZERO_ORDER_PLANS", False)),
            )
            owners = _product_upload_owners(pid)
            _LOG.info(
                "[自动回传准备] task=%s pid=%s owners=%s videos=%d "
                "targets=%s pending=%s existing=%s",
                task_id, pid,
                ",".join(str(x.get("advertiser_id") or "") for x in owners),
                len(vids), json.dumps(ts, ensure_ascii=False), ts.get("existing"), ts.get("skipped"),
            )
            if not owners or not int(ts.get("targets") or 0):
                msg = ("未找到该商品的有单子账号" if not owners
                       else "未找到该商品在有单子账号下的有单计划（0 单计划默认不回传）")
                _LOG.warning(
                    "[自动回传准备] task=%s pid=%s 无回传目标：owners=%d targets=%s msg=%s",
                    task_id, pid, len(owners), ts.get("targets"), msg,
                )
                for v in vids:
                    with upload_stats_lock:
                        upload_stats["no_plan"] += 1
                    with live_lock:
                        upload_live["no_plan"] = int(upload_live.get("no_plan") or 0) + 1
                        upload_live["processed"] = int(upload_live.get("processed") or 0) + 1
                    _record_upload_result(
                        pid, "", "", v["file"], v["video_id"],
                        {"status": "failed", "message": msg},
                    )
                return False
            return int(ts.get("pending") or 0) > 0

        from .workers_py import upload_plan as upload_plan_mod
        from .workers_py.upload_plan import upload_plan_video

        def _batch_upload(adv: str, ad_id: str, items: List[dict]) -> List[dict]:
            """同计划多视频批量上传；从并发标签池动态借用/归还标签（各并发槽全程复用）。"""
            tab_obj = _acquire_upload_tab()
            if tab_obj is None:
                msg = "无法打开已登录千川的回传账号标签（请检查巨量账号千川登录态）"
                outs: List[dict] = []
                for it in items:
                    r = {"status": "failed", "ad_id": ad_id,
                         "video_id": it["video_id"], "message": msg}
                    _record_upload_result(
                        str(it.get("product_id") or ""), adv, ad_id,
                        it["file_path"], it["video_id"], r)
                    outs.append(r)
                return outs
            try:
                pairs: List[Tuple[dict, dict]] = []
                with live_lock:
                    upload_live.update({
                        "active": True, "phase": "uploading",
                        "product_id": str(items[0].get("product_id") or "") if items else "",
                        "advertiser_id": adv,
                    })
                _push_live()
                if len(items) > 1 and hasattr(upload_plan_mod, "upload_plan_batch"):
                    try:
                        brs = upload_plan_mod.upload_plan_batch(
                            session, adv, ad_id, [x["file_path"] for x in items],
                            tab=tab_obj, task_id=task_id)
                    except Exception as e:  # noqa: BLE001
                        _LOG.exception(
                            "[自动批量上传异常] task=%s adv=%s ad=%s files=%d err=%s",
                            task_id, adv, ad_id, len(items), str(e)[:300])
                        brs = None
                    if isinstance(brs, list) and len(brs) == len(items):
                        pairs = list(zip(items, brs))
                    else:
                        _LOG.warning(
                            "[自动批量上传结果不符回退单条] task=%s adv=%s ad=%s want=%d got=%s",
                            task_id, adv, ad_id, len(items),
                            (len(brs) if isinstance(brs, list) else type(brs).__name__))
                if not pairs:
                    plan_fail_r: dict = {}
                    for it in items:
                        if plan_fail_r:
                            # 计划已判定不可用：整计划一次判定，其余视频直接复用失败结果并冻结
                            r = _skip_plan_result(it, plan_fail_r)
                        else:
                            try:
                                r = upload_plan_video(
                                    session, adv, ad_id, it["file_path"], tab=tab_obj,
                                    task_id=task_id)
                            except Exception as e:  # noqa: BLE001
                                r = {"status": "failed", "ad_id": ad_id,
                                     "video_id": it["video_id"],
                                     "message": f"上传异常：{type(e).__name__}: "
                                                f"{str(e).splitlines()[0][:160]}"}
                            if _plan_unavailable_message(r):
                                plan_fail_r = r
                        pairs.append((it, r))
                outs = []
                for it, r in pairs:
                    rr = dict(r or {})
                    rr["video_id"] = str(rr.get("video_id") or it["video_id"])
                    _record_upload_result(
                        str(it.get("product_id") or ""), adv, ad_id,
                        it["file_path"], it["video_id"], rr)
                    outs.append(rr)
                return outs
            finally:
                # 任务完成立即归还标签，供下一个任务复用（不关闭/不重建）
                _release_upload_tab(tab_obj)

        def _upload_scheduler_loop() -> None:
            """单一持续回传调度循环：固定并发槽全程动态领取/补领任务，完成即接下一个。"""
            from .upload_queue import UploadQueueService
            svc = UploadQueueService(
                task_id, _batch_upload, max_workers=_auto_upload_concurrency(), max_attempts=3)
            last_gen = 0
            while True:
                upload_event.wait()
                upload_event.clear()
                with upload_gen_lock:
                    cur_gen = upload_gen
                    drained = upload_drain.is_set()
                if cur_gen == last_gen:
                    if drained:
                        return
                    continue
                last_gen = cur_gen
                try:
                    # 持续调度直到下载/目标生成结束（upload_drain）且队列清空；
                    # worker 空闲即补领新目标，一个完成立即接下一个，不等整批结束。
                    svc.max_workers = _auto_upload_concurrency()
                    ust = svc.run_pending(follow=True, drain_event=upload_drain)
                    _LOG.info(
                        "持久化回传队列 task=%s claimed=%d uploaded=%d skipped=%d "
                        "rejected=%d failed=%d 并发=%d 标签数=%d",
                        task_id, int(ust.get("claimed") or 0),
                        int(ust.get("uploaded") or 0), int(ust.get("skipped") or 0),
                        int(ust.get("rejected_spec") or 0), int(ust.get("failed") or 0),
                        _auto_upload_concurrency(), len(upload_pool_state.get("all") or []),
                    )
                except Exception as e:  # noqa: BLE001
                    _LOG.exception("自动回传调度异常 task=%s: %s", task_id, str(e)[:300])
                if upload_drain.is_set():
                    return

        def _upload_worker():
            """商品准备线程：只把商品视频转为待回传目标，实际上传交给并发调度线程。"""
            sched = threading.Thread(
                target=_upload_scheduler_loop,
                name=f"auto-upload-sched-{task_id[:8]}", daemon=True)
            sched.start()
            try:
                while True:
                    item = upload_queue.get()
                    if item is None:
                        upload_queue.task_done()
                        break
                    if upload_stop.is_set():
                        # 浏览器即将关闭：把未开始处理的商品放回队列（对应目标仍是 pending，
                        # 下次一键开始/回传已下载视频时补跑），避免关掉 Chrome 后继续空跑失败。
                        upload_queue.put(item)
                        upload_queue.task_done()
                        break
                    try:
                        if _prepare_upload_targets(item):
                            _wake_upload()
                    except Exception as e:  # noqa: BLE001
                        _LOG.exception("自动回传商品异常 task=%s pid=%s: %s",
                                       task_id, (item or {}).get("product_id"), str(e)[:300])
                    finally:
                        upload_queue.task_done()
            finally:
                upload_drain.set()
                upload_event.set()
                try:
                    sched.join()
                except Exception:  # noqa: BLE001
                    pass
                # 关闭本次并发新建的上传标签（复用的既有千川工作标签不关）
                for _tid in list(upload_tab_box.get("created") or []):
                    try:
                        _t = session.page.get_tab(str(_tid))
                        if _t is not None:
                            _t.close()
                    except Exception:  # noqa: BLE001
                        pass

        def _on_product_result(res):
            try:
                if not isinstance(res, dict):
                    return
                if res.get("status") == "skipped" and not (res.get("videos") or []):
                    return
                _LOG.info(
                    "[下载结果] task=%s pid=%s status=%s videos=%d skipped_existing=%s "
                    "message=%s",
                    task_id, res.get("product_id"), res.get("status"),
                    len(res.get("videos") or []), res.get("skipped_existing"),
                    str(res.get("message") or "")[:300],
                )
                with persist_lock:
                    _persist_download_detail(
                        task_id, {"results": [res]}, [], acc_name,
                        per_product=_per, source=src, date_from=begin_date, date_to=end_date,
                        quota_limited=False,
                    )
                # 该 (子账号×商品) 的所有视频下载完成后，立即提交自动回传队列
                if res.get("videos"):
                    nonlocal upload_thread
                    if upload_thread is None:
                        with live_lock:
                            upload_live.update({"active": True, "phase": "preparing"})
                        _push_live()
                        upload_thread = threading.Thread(
                            target=_upload_worker, name=f"auto-upload-{task_id[:8]}", daemon=True)
                        upload_thread.start()
                    upload_queue.put(res)
            except Exception as e:  # noqa: BLE001
                _LOG.warning("增量保存下载结果失败 task=%s: %s", task_id, str(e)[:160])

        # 重新执行时：先把历史「已下载但尚未回传成功」的视频直接加入自动回传队列，
        # 不必等重新下载；已成功回传的会在逐条校验时跳过。
        try:
            _prod_adv: Dict[str, set] = {}
            for _p in storage.list_product_advertisers(task_id):
                _pid0 = str(_p.get("product_id") or "")
                _adv0 = str(_p.get("advertiser_id") or "")
                if _pid0 and _adv0:
                    _prod_adv.setdefault(_pid0, set()).add(_adv0)
            # 补录旧版本已落盘但未入库的视频（如上一轮在整轮结束前中断/旧逻辑未增量入库），
            # 让前端立即显示并可自动补传，不必重复消耗罗盘额度重新下载。
            try:
                _old_rows = storage.list_videos(task_id)
                _new_rows: List[dict] = []
                _known_files = set()
                _known_keys = set()
                for _v in _old_rows:
                    _fp0 = str(_v.get("file_path") or "")
                    if _fp0:
                        _known_files.add(os.path.normcase(os.path.abspath(_fp0)))
                        _pidk = str(_v.get("product_id") or "")
                        if _pidk:
                            _known_keys.add((_pidk, os.path.normcase(os.path.basename(_fp0.replace("\\", "/")))))
                _added_n = 0
                for _pid0 in pids:
                    _pdir = os.path.join(out_dir, str(_pid0))
                    if not os.path.isdir(_pdir):
                        continue
                    _cand_adv = _prod_adv.get(str(_pid0)) or set()
                    _infer_adv = next(iter(_cand_adv)) if len(_cand_adv) == 1 else ""
                    for _fn in sorted(os.listdir(_pdir)):
                        if not _fn.lower().endswith(".mp4"):
                            continue
                        _low_fn = _fn.lower()
                        if _low_fn.endswith((".conv.mp4", ".v.mp4", ".a.mp4", ".merge.mp4")):
                            continue
                        _fp0 = os.path.join(_pdir, _fn)
                        _norm_fp = os.path.normcase(os.path.abspath(_fp0))
                        if _norm_fp in _known_files or (str(_pid0), os.path.normcase(_fn)) in _known_keys \
                                or not os.path.isfile(_fp0):
                            continue
                        try:
                            _size0 = os.path.getsize(_fp0)
                            if _size0 < 1024:
                                continue
                            with open(_fp0, "rb") as _f0:
                                _head0 = _f0.read(12)
                            if len(_head0) < 8 or _head0[4:8] != b"ftyp":
                                continue
                        except Exception:  # noqa: BLE001
                            continue
                        _new_rows.append({
                            "product_id": str(_pid0),
                            "video_id": Path(_fn).stem,
                            "author": "",
                            "file": _fp0,
                            "size": _size0,
                            "remaining_after": None,
                            "watch_cnt": None,
                            "duration": None,
                            "account": "",
                            "shop_id": "",
                            "ref": "",
                            "advertiser_id": _infer_adv,
                            "advertiser_name": "",
                            "video_fp": "",
                        })
                        _known_files.add(_norm_fp)
                        _known_keys.add((str(_pid0), os.path.normcase(_fn)))
                        _added_n += 1
                if _added_n:
                    storage.append_videos(task_id, _new_rows)
                    _LOG.info("补录本地已下载视频入库 task=%s added=%d", task_id, _added_n)
            except Exception as _e:  # noqa: BLE001
                _LOG.warning("补录本地已下载视频失败 task=%s: %s", task_id, str(_e)[:160])
            _groups: Dict[str, list] = {}
            for _v in storage.list_videos(task_id):
                _fp = str(_v.get("file_path") or "")
                _pid0 = str(_v.get("product_id") or "")
                if not _fp or not os.path.exists(_fp) or not _pid0:
                    continue
                _vid0 = str(_v.get("video_id") or Path(_fp).stem)
                _slot = _groups.setdefault(_pid0, [])
                if not any(x["video_id"] == _vid0 for x in _slot):
                    _slot.append({"file": _fp, "video_id": _vid0})
            try:
                storage.reset_running_upload_targets(task_id)
            except Exception:  # noqa: BLE001
                pass
            try:
                _reset_failed_n = storage.reset_failed_upload_targets(task_id)
                if _reset_failed_n:
                    _LOG.info("补跑重置失败回传目标 task=%s failed->pending=%d",
                              task_id, _reset_failed_n)
            except Exception:  # noqa: BLE001
                pass
            from .upload_queue import build_product_upload_targets
            _owner_by_pid: Dict[str, List[dict]] = {}
            for _p in storage.list_product_advertisers(task_id):
                _pid0 = str(_p.get("product_id") or "")
                _adv0 = str(_p.get("advertiser_id") or "")
                if _pid0 and _adv0:
                    _owner_by_pid.setdefault(_pid0, []).append(_p)
            _plans_all = storage.list_plans(task_id)
            _pending_upload_items = []
            for _pid0, _vids in _groups.items():
                _owners = _owner_by_pid.get(_pid0) or []
                _orders_owners = [x for x in _owners if int(x.get("orders") or 0) > 0]
                _owners = _orders_owners or _owners
                if not _owners:
                    continue
                _ts = build_product_upload_targets(
                    task_id, _pid0, _vids,
                    include_zero_order_plans=bool(getattr(config, "UPLOAD_INCLUDE_ZERO_ORDER_PLANS", False)),
                )
                _need = bool(int(_ts.get("pending") or 0) > 0)
                if not int(_ts.get("targets") or 0):
                    # 无有单计划/归属：保留一次入队用于记录明确失败原因
                    _need = True
                if _need:
                    _pending_upload_items.append({"product_id": _pid0, "videos": _vids})
            if _pending_upload_items:
                with live_lock:
                    upload_live.update({
                        "active": True, "phase": "preparing",
                        "product_id": "", "advertiser_id": "",
                    })
                _push_live()
                upload_thread = threading.Thread(
                    target=_upload_worker, name=f"auto-upload-{task_id[:8]}", daemon=True)
                upload_thread.start()
                for _it in _pending_upload_items:
                    upload_queue.put(_it)
                _LOG.info("重新执行补传队列 task=%s 商品=%d 视频数=%d",
                          task_id, len(_pending_upload_items),
                          sum(len(x["videos"]) for x in _pending_upload_items))
        except Exception as _e:  # noqa: BLE001
            _LOG.warning("构建历史待回传队列失败 task=%s: %s", task_id, str(_e)[:160])

        # 多轮执行：当前用户额度耗尽/异常时关闭其窗口，按需打开下一个 Chrome 用户继续下载；
        # 活跃罗盘窗口数始终不超过并发上限，不会一次打开全部用户。
        # 无可用下载额度/通道时跳过多轮下载，但保留上面的历史待回传队列继续执行。
        if no_channel_error:
            dl_ui["active"] = False
            dl_ui["txt"] = (
                f"{_src_txt}下载额度不足/通道不可用，跳过下载，先检查并执行未完成的回传任务…")
            _push_live()
        round_targets = list(targets)
        active_channels = list(active_channels)
        round_details: List[dict] = []
        final_pending: List[dict] = []
        shard_no_data_ids: Set[str] = set()
        round_no = 0
        max_rounds = max(3, len(prof_names) + 2)
        while not no_channel_error:
            round_no += 1
            with _BROWSER_BUSY:
                detail = run_shop_shards(
                    session, active_channels, round_targets, begin_date, end_date, out_dir, out_json,
                    per_product=_per,
                    max_videos=(0 if _per == 0 else config.VIDEOS_MAX_PER_TASK),
                    progress_cb=_on_progress,
                    remaining_by_product=(_remaining if _per > 0 else None),
                    concurrency=conc,
                    existing_by_target=_existing_video_skip_map(task_id),
                    result_cb=_on_product_result,
                    task_id=task_id,
                )
            if not detail:
                with open(out_json, "r", encoding="utf-8") as f:
                    detail = json.load(f)
            round_details.append(detail)

            quota = detail.get("quota", {}) or {}
            _ql = bool(quota.get("exhausted")) or bool(detail.get("skipped"))
            _persist_download_detail(
                task_id, detail, round_targets, acc_name,
                per_product=_per, source=src, date_from=begin_date, date_to=end_date,
                quota_limited=_ql,
            )
            # 每轮分片下载完成即把各通道实际剩余额度写入台账（不等自动回传结束）
            for _ch in (detail.get("channels") or []):
                _last = (_ch.get("quota") or {}).get("last_remaining")
                _qk = str(_ch.get("quota_key") or "")
                if _last is None or not _qk:
                    continue
                try:
                    storage.record_quota(
                        _qk, int(_last), kind="preview",
                        note=(f"source=shards account={acc_name} task={task_id} "
                              f"shop={_ch.get('shop_name') or _ch.get('shop_id')} "
                              f"videos={_ch.get('videos')}"),
                    )
                except Exception:  # noqa: BLE001
                    pass
            _finalize_download_statuses(
                task_id, pids, _per, src, begin_date, end_date, quota_limited=_ql,
            )

            for _r in detail.get("results") or []:
                if str(_r.get("status") or "") == "no_data":
                    _pnd = str(_r.get("product_id") or "")
                    if _pnd:
                        shard_no_data_ids.add(_pnd)
            try:
                _after_pair = storage.count_videos_by_product_adv(task_id)
                _after_pid = storage.count_videos_by_product(task_id)
            except Exception:  # noqa: BLE001
                _after_pair, _after_pid = {}, {}
            pending_round = _pending_targets_after_shards_round(
                round_targets, detail, _after_pair, _after_pid, _per, shard_no_data_ids)
            final_pending = pending_round
            # 判断哪些通道还能继续承接其它账号未完成的目标
            rec_by_tid = {str(c.get("tab_id") or ""): c for c in (detail.get("channels") or [])}
            next_channels = []
            drop_channels = []
            for ch in active_channels:
                rec = rec_by_tid.get(str(getattr(ch, "tab_id", "") or "")) or {}
                rem_after = rec.get("remaining_after")
                q_exh = bool((rec.get("quota") or {}).get("exhausted"))
                _skip_reason = str(rec.get("skipped_reason") or "")
                # 首轮没有分到目标的空闲通道（“该通道分片为空”）仍可承接其它异常通道
                # 转来的剩余目标；只有本身执行异常/额度耗尽的通道才排除并关闭窗口。
                if rec.get("error") or (_skip_reason and "分片为空" not in _skip_reason):
                    drop_channels.append(ch)
                    continue
                if q_exh or (rem_after is not None and int(rem_after) <= 0):
                    _LOG.info(
                        "罗盘通道额度耗尽 task=%s channel=%s remaining=%s，关闭其窗口并切换其它用户",
                        task_id,
                        rec.get("profile") or rec.get("shop_name") or rec.get("shop_id")
                        or repr(getattr(ch, "tab_id", ""))[:12],
                        rem_after,
                    )
                    drop_channels.append(ch)
                    continue
                if rem_after is not None:
                    ch.remaining = int(rem_after)
                next_channels.append(ch)
            if drop_channels:
                # 立即关闭额度耗尽/异常通道的本次新建标签，释放内存后再按需打开下一个用户
                with _BROWSER_BUSY:
                    _cleanup_ids([getattr(ch, "tab_id", "") for ch in drop_channels])
            added_new: List = []
            if pending_round and profile_queue and len(next_channels) < conc_limit:
                with _BROWSER_BUSY:
                    added_new = _fill_active(next_channels, conc_limit)
                next_channels.extend(added_new)
                if added_new:
                    _LOG.info("罗盘切换新增用户 task=%s users=%s queued_left=%d",
                              task_id, [getattr(c, "profile", "") for c in added_new],
                              len(profile_queue))
                    _set_job(task_id, channels=DiscoveryResult(
                        ok=bool(seen_channels), channels=list(seen_channels),
                        ignored=list(ignored_all)).to_dict(), shops=len(seen_channels))
            if not pending_round or not next_channels or round_no >= max_rounds:
                break
            if not added_new and not drop_channels and len(pending_round) >= len(round_targets):
                _LOG.info("罗盘下载无进展且无可切换用户，停止重试 task=%s pending=%d",
                          task_id, len(pending_round))
                break
            switch_names = "、".join(
                str(getattr(c, "profile", "") or getattr(c, "shop_name", "") or "")
                for c in added_new if getattr(c, "profile", "") or getattr(c, "shop_name", "")
            )
            _LOG.info("罗盘下载切换账号重试 task=%s round=%d pending=%d next_channels=%d new=%s",
                      task_id, round_no + 1, len(pending_round), len(next_channels),
                      switch_names or "无（已有通道继续）")
            _set_job(task_id, message=(
                f"{_src_txt}多标签并行下载中：当前用户额度不足/异常，关闭其窗口；"
                f"剩余 {len(pending_round)} 个目标切换到其它可用罗盘用户继续下载"
                + (f"（新启用：{switch_names}）" if switch_names else "")
                + f"，并发 {resolve_concurrency(len(next_channels), concurrency)}；"
                f"第 {round_no + 1} 轮…"))
            round_targets = [dict(t) for t in pending_round]
            active_channels = next_channels
            conc = resolve_concurrency(len(active_channels), concurrency)
            _counts_now = storage.count_videos_by_product_adv(task_id)
            _counts_now_pid = storage.count_videos_by_product(task_id)
            _remaining = remaining_targets(_per, {
                target_key(t.get("advertiser_id"), t.get("product_id")):
                    _done_count_for(t, _counts_now, _counts_now_pid)
                for t in round_targets
            })

        # 合并多轮统计（换账号续下的视频要计入总数；通道消耗按通道累加）
        merged = dict(round_details[-1] if round_details else {})
        if round_details:
            agg: Dict[str, dict] = {}
            for rd in round_details:
                for c in rd.get("channels") or []:
                    ckey = str(c.get("tab_id") or c.get("shop_id") or "")
                    row = agg.get(ckey)
                    if not row:
                        row = dict(c)
                        for k in ("targets", "videos", "bytes", "processed", "done"):
                            row[k] = int(c.get(k) or 0)
                        agg[ckey] = row
                    else:
                        for k in ("targets", "videos", "bytes", "processed", "done"):
                            row[k] = int(row.get(k) or 0) + int(c.get(k) or 0)
                        row["quota"] = c.get("quota") or row.get("quota") or {}
                        if c.get("remaining_after") is not None:
                            row["remaining_after"] = c.get("remaining_after")
                        if c.get("error"):
                            row["error"] = c.get("error")
            merged["channels"] = list(agg.values())
            merged["videos_downloaded"] = sum(int(rd.get("videos_downloaded") or 0) for rd in round_details)
            merged["skipped_existing"] = sum(int(rd.get("skipped_existing") or 0) for rd in round_details)
            merged["bytes"] = sum(int(rd.get("bytes") or 0) for rd in round_details)
            merged["pending_targets"] = final_pending
            merged["rounds"] = round_no
            merged["concurrency"] = round_details[-1].get("concurrency")
            merged["shops"] = len(usable)
        detail = merged

        # 下载结束：等待已入队的逐商品自动回传收尾
        _upload_left = 0
        _upload_reject = 0
        _upload_timed_out = False
        if upload_thread is not None and upload_queue is not None:
            dl_ui["active"] = False
            dl_ui["txt"] = f"{_src_txt}下载阶段已完成"
            if upload_thread.is_alive():
                with live_lock:
                    upload_live["active"] = True
                    if not upload_live.get("phase"):
                        upload_live["phase"] = "uploading"
                # 下载阶段已完成，切换 job 阶段为 upload，前端步骤条实时显示「回传千川」进行中
                _set_job(task_id, stage="upload", running=True,
                         upload_live=_upload_live_snapshot(),
                         message=_compose_live_message() or "下载完成，正在逐商品自动回传…")
            upload_queue.put(None)
            # 默认一直等到队列全部回传完成（不再 20 分钟强制截断，否则 1000+ 视频会留下大量待回传）；
            # 如需限制可用环境变量 JULIANG_AUTO_UPLOAD_WAIT_SECONDS 配置秒数，0 表示不限。
            try:
                _wait_secs = float(os.environ.get("JULIANG_AUTO_UPLOAD_WAIT_SECONDS", "0") or 0)
            except Exception:  # noqa: BLE001
                _wait_secs = 0.0
            if _wait_secs > 0:
                upload_thread.join(timeout=_wait_secs)
            else:
                upload_thread.join()
            if upload_thread.is_alive():
                _upload_timed_out = True
                # 通知 worker 不再领取新商品；未处理的目标保持 pending，由下次补跑继续。
                upload_stop.set()
                upload_queue.put(None)
                upload_thread.join(timeout=180)
                _LOG.warning(
                    "自动回传线程等待超时（%.0fs），已停止新增回传并保留剩余目标待补跑 task=%s",
                    _wait_secs, task_id)
            with live_lock:
                upload_live["active"] = False
                upload_live["phase"] = "done"
            # 统计仍待回传/失败的目标，避免把「还有待回传」显示成全部完成
            try:
                storage.reset_running_upload_targets(task_id)
                _ts_final = storage.upload_targets_summary(task_id)
                _upload_left = sum(int(_ts_final.get(k) or 0)
                                   for k in ("pending", "running", "failed"))
                _upload_reject = (int(_ts_final.get("rejected_spec") or 0)
                                  + int(_ts_final.get("no_plan") or 0))
            except Exception:  # noqa: BLE001
                _upload_left = 0
                _upload_reject = 0

        # 额度台账：按用户(profile)分别记账（同名/同店铺的不同用户不合并）
        for ch in detail.get("channels") or []:
            last = (ch.get("quota") or {}).get("last_remaining")
            qk = str(ch.get("quota_key") or "")
            if last is None or not qk:
                continue
            try:
                storage.record_quota(
                    qk, int(last), kind="preview",
                    note=f"source=shards account={acc_name} task={task_id} "
                         f"shop={ch.get('shop_name') or ch.get('shop_id')} "
                         f"videos={ch.get('videos')}",
                )
            except Exception:
                pass

        # 每店铺统计（进度消息与 job 都带上，便于核对额度分配）
        per_shop = "；".join(
            "{name}: 目标 {tg}，视频 {v}，剩余 {rem}".format(
                name=(c.get("profile") or c.get("shop_name") or c.get("shop_id")
                      or str(c.get("tab_id") or "")[:8]),
                tg=c.get("targets"),
                v=c.get("videos"),
                rem=("未知" if (c.get("quota") or {}).get("last_remaining") is None
                     else (c.get("quota") or {}).get("last_remaining")),
            )
            for c in (detail.get("channels") or [])
        ) or "无"
        pending = detail.get("pending_targets") or []
        nvids = int(detail.get("videos_downloaded") or 0)
        skipped_existing = int(detail.get("skipped_existing") or 0)
        total_videos_now = sum(int((storage.count_videos_by_product(task_id) or {}).get(p, 0))
                               for p in pids)
        if nvids <= 0 and total_videos_now > 0:
            summary_msg = (f"{_src_txt}多标签并行下载无新增视频：已下载成功 {total_videos_now} 个，"
                           f"本次跳过已存在 {skipped_existing} 个（成功数据不重复处理）；"
                           f"罗盘通道 {len(usable)} 个；通道消耗：{per_shop}")
            final_status = "done"
        elif nvids <= 0:
            summary_msg = (f"{_src_txt}多标签并行下载未下载到任何视频：罗盘通道 {len(usable)} 个；"
                           f"通道消耗：{per_shop}")
            final_status = "no_data"
        else:
            skip_note = f"，已存在跳过 {skipped_existing}" if skipped_existing else ""
            summary_msg = (f"{_src_txt}多标签并行下载完成：罗盘通道 {len(usable)} 个，"
                           f"并发 {detail.get('concurrency')}，新增视频 {nvids} 个{skip_note}；"
                           f"通道消耗：{per_shop}")
            final_status = "done"
        if pending:
            summary_msg += f"；待处理目标 {len(pending)} 个（额度不足/通道异常，未完成）"
        closure = _closure_summary(task_id, pids, _per)
        if closure:
            summary_msg += f"；{closure}"
        up_summary = {
            "target": "plan", "dry_run": False, "auto": True,
            "uploaded": int(upload_stats["uploaded"]),
            "failed": int(upload_stats["failed"]),
            "skipped": int(upload_stats["skipped"]),
            "rejected_spec": int(upload_stats["rejected_spec"]),
            "total_plans": int(upload_stats["total"]),
            "done_plans": int(upload_stats["total"]),
            "remaining_uploads": int(_upload_left),
        }
        if upload_thread is not None:
            summary_msg += (f"；逐商品自动回传：成功 {up_summary['uploaded']}，"
                            f"跳过（计划不可用/授权失效） {up_summary['skipped']}，"
                            f"规格不符 {up_summary['rejected_spec']}，"
                            f"失败 {up_summary['failed']}")
            if _upload_timed_out:
                summary_msg += f"；自动回传等待超时已停止，待回传仍剩 {_upload_left} 条视频"
            elif _upload_left > 0:
                summary_msg += f"；仍有待回传/失败视频 {_upload_left} 条，可点「补跑回传」继续"
            if _upload_reject > 0 and _upload_left <= 0:
                summary_msg += f"；另有规格不符/无计划 {_upload_reject} 条需处理"
            if _upload_left > 0 or _upload_reject > 0:
                final_status = "partial"
        if no_channel_error:
            # 没有下载额度/通道时，不直接中断：优先执行上面已构建的历史未完成回传任务，
            # 并把「下载失败原因 + 回传执行结果」一起反馈。
            up_total = int(upload_stats["total"])
            if upload_thread is not None:
                upl_txt = (f"已优先补传未完成的回传任务：成功 {up_summary['uploaded']}，"
                           f"跳过（计划不可用/授权失效） {up_summary['skipped']}，"
                           f"规格不符 {up_summary['rejected_spec']}，"
                           f"失败 {up_summary['failed']}")
                if _upload_left > 0:
                    upl_txt += f"；仍有待回传/失败视频 {_upload_left} 条，可点「补跑回传」继续"
                final_status = "partial" if (up_total > 0 or _upload_left > 0) else "failed"
                job_stage = "upload_done" if _upload_left <= 0 else "upload"
            else:
                try:
                    _ts_end = storage.upload_targets_summary(task_id)
                    _left_n = sum(int(_ts_end.get(k) or 0)
                                  for k in ("pending", "running", "failed"))
                    _term_n = sum(int(_ts_end.get(k) or 0)
                                  for k in ("rejected_spec", "no_plan"))
                except Exception:  # noqa: BLE001
                    _left_n = 0
                    _term_n = 0
                _upload_left = int(_left_n)
                _upload_reject = int(_term_n)
                if _left_n > 0:
                    upl_txt = (f"仍有未完成回传目标 {_left_n} 条，"
                               f"但未找到对应的本地已下载视频，无法补传")
                    final_status = "partial"
                elif _term_n > 0:
                    upl_txt = (f"有 {_term_n} 条异常回传目标（规格不符/无计划），"
                               f"需处理后点「重置异常回传项」补跑")
                    final_status = "partial"
                else:
                    upl_txt = "没有未完成的回传任务"
                    final_status = "failed"
                job_stage = "download"
            summary_msg = f"{_src_txt}下载未完成：{no_channel_error}；{upl_txt}"
            _cleanup_browser()
            storage.update_task(task_id, status=final_status, stage=job_stage, done=0,
                                message=summary_msg)
            _set_job(task_id, stage=job_stage, running=False, message=summary_msg,
                     error=summary_msg[:1000], shops=len(usable), concurrency=conc,
                     source=src, channels=[], pending_targets=[],
                     upload=up_summary, auto_upload=(upload_thread is not None),
                     remaining_uploads=int(_upload_left),
                     upload_live=_upload_live_snapshot())
            write_upload_diagnostics(task_id, "auto_no_channel")
            return
        _up_needs_retry = bool(upload_thread is not None
                               and (_upload_left > 0 or _upload_reject > 0))
        _task_stage = ("upload" if _up_needs_retry else
                       ("upload_done" if upload_thread is not None else "download_done"))
        _cleanup_browser()
        storage.update_task(task_id, status=final_status, stage=_task_stage,
                            done=int(detail.get("done") or 0), message=summary_msg)
        _set_job(task_id, stage="download_done", running=False, message=summary_msg,
                 shops=len(usable), concurrency=detail.get("concurrency"), source=src,
                 channels=list(detail.get("channels") or []),
                 pending_targets=pending,
                 upload=up_summary, auto_upload=(upload_thread is not None),
                 remaining_uploads=int(_upload_left),
                 upload_live=_upload_live_snapshot(),
                 detail={k: detail.get(k) for k in ("done", "no_data", "failed", "skipped",
                                                     "videos_downloaded", "skipped_existing",
                                                     "bytes", "quota", "concurrency", "shops")})
        write_upload_diagnostics(task_id, "auto_final")
    except Exception as e:
        _LOG.exception("多标签并行下载失败 task=%s", task_id)
        try:
            for d in storage.list_downloads(task_id):
                if d.get("status") == "running":
                    storage.upsert_download(task_id, d["product_id"], status="failed",
                                            message="任务中断：" + str(e).splitlines()[0][:120])
        except Exception:
            pass
        # 下载阶段报错：若已取到商品（或已有部分视频），保留为可复用任务，
        # 下次点「一键开始」会复用同任务只补未完成部分；避免标 failed 后被迫新任务全量重下。
        try:
            _reusable = bool(_dedup_pids(task_id))
        except Exception:  # noqa: BLE001
            _reusable = False
        try:
            storage.update_task(
                task_id, status=("partial" if _reusable else "failed"),
                message=("下载中断，可再次点击一键开始补跑：" if _reusable else "")
                        + str(e)[:280])
        except Exception:  # noqa: BLE001
            storage.update_task(task_id, status="failed", message=str(e)[:300])
        _cleanup_browser()
        _set_job(task_id, stage="download", running=False,
                 message="多标签并行下载失败：" + str(e).splitlines()[0][:120],
                 error=str(e)[:500], trace=traceback.format_exc()[-1500:])
        write_upload_diagnostics(task_id, "auto_error")
    finally:
        # 兜底：任何提前返回/异常都确保收尾只执行一次
        try:
            _cleanup_browser()
        except Exception:  # noqa: BLE001
            pass


def _run_download(task_id: str, account: Optional[str] = None,
                  begin_date: Optional[str] = None, end_date: Optional[str] = None,
                  per_product: Optional[int] = None,
                  product_ids: Optional[List[str]] = None) -> None:
    """下载入口：默认走多账号自动切换；关闭开关或启用多账号并行时走原有单账号路径。"""
    if (not getattr(config, "AUTO_SWITCH_COMPASS", True)) or getattr(config, "ALLOW_MULTI_ACCOUNT", False):
        return _run_download_single(task_id, account, begin_date, end_date, per_product,
                                    product_ids)
    try:
        _run_download_auto(task_id, account, begin_date, end_date, per_product,
                           product_ids)
    except Exception as e:  # noqa: BLE001
        _LOG.exception("视频下载失败 task=%s", task_id)
        try:
            for d in storage.list_downloads(task_id):
                if d.get("status") == "running":
                    storage.upsert_download(task_id, d["product_id"], status="failed",
                                            message="任务中断：" + str(e).splitlines()[0][:120])
        except Exception:
            pass
        storage.update_task(task_id, status="failed", message=str(e)[:300])
        _set_job(task_id, stage="download", running=False,
                 message="下载失败：" + str(e).splitlines()[0][:120],
                 error=str(e)[:500], trace=traceback.format_exc()[-1500:])


def _run_compass(task_id: str, account: Optional[str] = None) -> None:
    """罗盘商品卡指标取数（后台线程）：仅使用已分配「罗盘」账号，跨账号自动切换补查。

    某商品在当前罗盘账号返回 no_data（跨店铺不可见）或失败时，自动切换到下一个
    已分配「罗盘」的 profile 继续补查，直到成功或全部罗盘账号用尽。
    """
    try:
        task = storage.get_task(task_id)
        biz_date = task["date"] if task else (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        pids = _dedup_pids(task_id)
        if not pids:
            storage.update_task(task_id, status="no_data", stage="compass_done", message="无商品可查询商品卡指标")
            _set_job(task_id, stage="compass_done", running=False, message="无商品可查询")
            return

        compass_profiles = _compass_profile_names()
        if not compass_profiles:
            raise RuntimeError(
                "尚未分配罗盘账号：请先在「账号分配」页把用于查询商品卡的 Chrome 账号设为「罗盘」")
        start = _resolve_compass_account(account)
        order = [start] + [x for x in compass_profiles if x != start]

        _set_job(task_id, stage="compass", running=True, total=len(pids), done=0,
                 message=f"罗盘商品卡取数中… 共 {len(pids)} 个商品")
        out_dir = str((config.DATA_DIR / "compass" / task_id).resolve())
        out_json = str((config.DATA_DIR / f"compass_{task_id}.json").resolve())

        from .workers_py.download_compass import download_compass
        from .browser.session_factory import switch_to_profile

        remaining: List[str] = list(pids)
        final_status: Dict[str, str] = {}
        used_profiles: List[str] = []
        for prof in order:
            if not remaining:
                break
            profile_total = len(remaining)
            profile_counts = {"done": 0, "no_data": 0, "failed": 0}

            def _compass_progress(ev, _prof=prof, _total=profile_total, _counts=profile_counts):
                if not isinstance(ev, dict):
                    return
                ph = str(ev.get("phase") or "")
                idx = int(ev.get("index") or 0)
                total = int(ev.get("total") or _total or 0)
                pid = str(ev.get("product_id") or "")
                if ph == "retry":
                    attempt = int(ev.get("attempt") or 0)
                    retries = int(ev.get("retries") or 0)
                    _LOG.warning("商品卡查询重试 task=%s profile=%s pid=%s %s/%s err=%s",
                                 task_id, _prof, pid, attempt, retries,
                                 str(ev.get("error") or "")[:160])
                    _set_job(task_id, message=(
                        f"罗盘商品卡取数中… {idx}/{total} 查询失败正在重试"
                        f"（第 {attempt}/{retries} 次）：{str(ev.get('error') or '')[:80]}"
                        f"（账号：{_prof}）"))
                    return
                if ph == "start":
                    _set_job(task_id, message=(
                        f"罗盘商品卡取数中… 正在查询 {idx}/{total}（账号：{_prof}）"))
                    return
                if ph == "result":
                    st = str(ev.get("status") or "")
                    if st in _counts:
                        _counts[st] += 1
                    processed = sum(_counts.values())
                    _LOG.info("商品卡进度 task=%s profile=%s %s/%s pid=%s status=%s msg=%s",
                              task_id, _prof, processed, total, pid, st,
                              str(ev.get("message") or "")[:120])
                    _set_job(task_id, done=len(pids) - len(remaining), message=(
                        f"罗盘商品卡取数中… 已查询 {processed}/{total}"
                        f"（成功 {_counts['done']}，无数据 {_counts['no_data']}，"
                        f"失败 {_counts['failed']}；账号：{_prof}）"))

            with _BROWSER_BUSY:
                try:
                    session = switch_to_profile(prof)
                except Exception as e:  # noqa: BLE001
                    _LOG.warning("商品卡切换罗盘账号失败 profile=%s: %s", prof, str(e)[:160])
                    continue
                _LOG.info("商品卡开始 task=%s profile=%s 待查 %d 个商品", task_id, prof, profile_total)
                try:
                    summary = download_compass(session, remaining, biz_date, biz_date,
                                               out_dir, out_json, progress=_compass_progress)
                except Exception as e:  # noqa: BLE001
                    _LOG.warning("商品卡取数失败 profile=%s: %s", prof, str(e)[:160])
                    summary = {"results": []}
            used_profiles.append(prof)
            for rec in summary.get("results", []) or []:
                pid = str(rec.get("product_id") or "")
                if not pid or pid not in remaining:
                    continue
                st = str(rec.get("status") or "failed")
                if st == "done":
                    fp = rec.get("file") or ""
                    if fp and os.path.exists(fp):
                        try:
                            with open(fp, "r", encoding="utf-8") as f:
                                payload = json.load(f)
                            item = payload.get("item") or {}
                            storage.upsert_compass_card(task_id, pid, item, file_path=fp)
                            final_status[pid] = "done"
                            remaining.remove(pid)
                            continue
                        except Exception as e:  # noqa: BLE001
                            rec["message"] = (rec.get("message") or "") + f"（入表失败：{str(e)[:80]}）"
                    final_status[pid] = "failed"
                elif st == "failed":
                    final_status[pid] = "failed"
                elif final_status.get(pid) != "failed":
                    final_status[pid] = "no_data"
            _set_job(task_id, done=len(pids) - len(remaining),
                     message=f"罗盘商品卡取数中… 已完成 {len(pids) - len(remaining)}/{len(pids)}"
                             f"（账号：{prof}）")

        for pid in remaining:
            final_status.setdefault(pid, "no_data")
        done = sum(1 for pid in pids if final_status.get(pid) == "done")
        nodata = sum(1 for pid in pids if final_status.get(pid) == "no_data")
        failed = sum(1 for pid in pids if final_status.get(pid) == "failed")
        msg = f"商品卡指标完成：成功 {done}，无数据 {nodata}（跨店铺不可见），失败 {failed}"
        storage.update_task(task_id, status="done", stage="compass_done", message=msg)
        _set_job(task_id, stage="compass_done", running=False, message=msg,
                 detail={"done": done, "no_data": nodata, "failed": failed},
                 compass_status={pid: final_status.get(pid, "no_data") for pid in pids},
                 compass_profiles_used=used_profiles)
    except Exception as e:
        storage.update_task(task_id, status="failed", message=str(e)[:300])
        _set_job(task_id, stage="compass", running=False,
                 message="商品卡取数失败：" + str(e).splitlines()[0][:120],
                 error=str(e)[:500], trace=traceback.format_exc()[-1500:])


class DownloadBody(BaseModel):
    account: Optional[str] = None  # 指定用哪个账号的登录态下载；None=默认账号
    date_from: Optional[str] = None  # 视频统计起始日 YYYY-MM-DD（含）；未传=任务业务日期（task.date），无则昨天
    date_to: Optional[str] = None    # 视频统计结束日 YYYY-MM-DD（含）；未传=任务业务日期（task.date），无则昨天
    per_product: Optional[int] = None  # 每商品目标视频总数；0=不限（全部返回数据）
    product_ids: Optional[List[str]] = None  # 只下载选中商品；None/空=任务全部商品
    download_dir: Optional[str] = None  # 自定义下载根目录；实际文件在 <目录>/<task_id>/


@app.post("/api/tasks/{task_id}/compass")
def api_compass(task_id: str, body: Optional[DownloadBody] = None):
    """罗盘商品卡指标取数（后台线程）：按商品ID 调商品卡列表接口，落 JSON 并写入 compass_cards。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    job = _get_job(task_id)
    if job and job.get("running"):
        raise HTTPException(409, "任务进行中")
    from . import chrome_profiles as profiles
    try:
        account = _resolve_compass_account(body.account if body else None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not profiles.profile_exists(account):
        raise HTTPException(400, f"未知账号 {account}")
    _set_job(task_id, stage="compass", running=True, account=account)
    _start_background(task_id, f"compass-{task_id[:8]}", _run_compass, task_id, account)
    return {"ok": True, "account": account}


@app.post("/api/tasks/{task_id}/download")
def api_download(task_id: str, body: Optional[DownloadBody] = None):
    task = storage.get_task(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    job = _get_job(task_id)
    if job and job.get("running"):
        raise HTTPException(409, "任务进行中")
    from . import chrome_profiles as profiles
    try:
        account = _resolve_compass_account(body.account if body else None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not profiles.profile_exists(account):
        raise HTTPException(400, f"未知账号 {account}")

    # 日期范围：前端传的 date_from/date_to 优先；未传默认用任务业务日期 task.date 单日，
    # 任务没有 date 才退回昨天，不再固定默认系统“昨天”。
    task_date = str(task.get("date") or "").strip()
    try:
        begin, end = resolve_download_range(
            body.date_from if body else None,
            body.date_to if body else None,
            default_date=task_date,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))

    # 每商品目标数：默认 config.VIDEOS_PER_PRODUCT，范围 0..100（0=不限）
    if body is not None and body.per_product is not None:
        try:
            per_product = int(body.per_product)
        except (TypeError, ValueError):
            raise HTTPException(400, "per_product 应为整数")
        if per_product < 0 or per_product > 100:
            raise HTTPException(400, "per_product 取值应为 0..100")
    else:
        per_product = int(getattr(config, "VIDEOS_PER_PRODUCT", 0))

    # 下载文件夹：本次指定优先；否则沿用任务已保存目录；都没有则默认 files/<task_id>
    chosen_dir = ""
    if body is not None and str(body.download_dir or "").strip():
        try:
            chosen_dir = str(_normalize_dir(str(body.download_dir)))
        except ValueError as e:
            raise HTTPException(400, f"下载文件夹无效：{e}")
        storage.update_task(task_id, download_dir=chosen_dir)
    else:
        chosen_dir = str((storage.get_task(task_id) or {}).get("download_dir") or "")
    actual_out = str(_task_out_dir(task_id))

    # 商品过滤：只下载选中商品；未传=任务全部商品
    # 契约保留 product_ids（商品ID去重，前端仍按商品勾选），实际下载目标是
    # (子账号, 商品) 对（同一商品在 N 个子账号下 = N 条，各下各的）。
    all_pids = _dedup_pids(task_id)
    selected, unknown = filter_download_pids(
        all_pids, body.product_ids if body else None)
    if unknown:
        raise HTTPException(400, "选中商品不在任务商品中：" + ", ".join(unknown[:8]))
    selected_targets = _select_targets(task_id, selected)

    # 下载来源固定为罗盘短视频榜；主类目「服饰内衣/服装/全部」，主类目无结果时尝试配置的兜底类目（如鞋靴）。
    src = "rank"
    category_path = [x.strip() for x in str(getattr(config, "RANK_CATEGORY_PATH", "")).split("/")
                     if x.strip()]

    from .workers_py.download_videos import date_type_for
    date_type = date_type_for(begin, end)

    download_range = {
        "begin": begin, "end": end, "date_from": begin, "date_to": end,
        "biz_date": task_date or end,
        "date_type": date_type, "per_product": per_product,
        "product_ids": selected, "product_count": len(selected),
        # 实际下载目标：(子账号, 商品) 对（同商品多子账号时条数 > 商品数）
        "targets": selected_targets, "target_count": len(selected_targets),
        "source": src, "category_path": category_path,
        "download_dir": chosen_dir, "out_dir": actual_out,
    }

    _set_job(task_id, stage="download", running=True, account=account, source=src,
             download_range=download_range,
             message=f"{_source_label()}下载任务已启动（账号：{account}，"
                     f"{begin}~{end}（{date_type}），{len(selected)} 个商品 / "
                     f"{len(selected_targets)} 个商品目标，"
                     f"每目标 {('不限' if per_product == 0 else per_product)} 个，"
                     f"类目 {'/'.join(category_path)}，目录 {actual_out}）")
    _start_background(task_id, f"download-{task_id[:8]}", _run_download,
                      task_id, account, begin, end, per_product, selected_targets)
    return {"ok": True, "account": account, "begin": begin, "end": end,
            "per_product": per_product, "product_ids": selected,
            "product_count": len(selected), "targets": selected_targets,
            "target_count": len(selected_targets), "source": src,
            "category_path": category_path, "download_dir": chosen_dir,
            "out_dir": actual_out, "download_range": download_range}


@app.post("/api/tasks/{task_id}/download-shards")
def api_download_shards(task_id: str, body: Optional[DownloadBody] = None):
    """罗盘多标签并行分片下载（单 Chrome · 多 profile · 各登录身份额度叠加）。

    业务口径：罗盘只作下载工具，不分店铺；账号/商品归属以取数映射为准。
    与 /download 的区别：不指定账号、不切换 profile，而是同时复用各 profile 窗口里
    已登录罗盘的标签并行下载（每个罗盘登录身份一个下载通道，通道内串行、通道间并行）。
    通道发现与分片在后台线程里完成，进度/每通道统计写到 job。
    """
    task = storage.get_task(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    job = _get_job(task_id)
    if job and job.get("running"):
        raise HTTPException(409, "任务进行中")

    # 日期范围：前端传的 date_from/date_to 优先；未传默认用任务业务日期 task.date 单日，
    # 任务没有 date 才退回昨天。
    task_date = str(task.get("date") or "").strip()
    try:
        begin, end = resolve_download_range(
            body.date_from if body else None,
            body.date_to if body else None,
            default_date=task_date,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))

    if body is not None and body.per_product is not None:
        try:
            per_product = int(body.per_product)
        except (TypeError, ValueError):
            raise HTTPException(400, "per_product 应为整数")
        if per_product < 0 or per_product > 100:
            raise HTTPException(400, "per_product 取值应为 0..100")
    else:
        per_product = int(getattr(config, "VIDEOS_PER_PRODUCT", 0))

    if body is not None and str(body.download_dir or "").strip():
        try:
            chosen_dir = str(_normalize_dir(str(body.download_dir)))
        except ValueError as e:
            raise HTTPException(400, f"下载文件夹无效：{e}")
        storage.update_task(task_id, download_dir=chosen_dir)
    actual_out = str(_task_out_dir(task_id))

    all_pids = _dedup_pids(task_id)
    selected, unknown = filter_download_pids(
        all_pids, body.product_ids if body else None)
    if unknown:
        raise HTTPException(400, "选中商品不在任务商品中：" + ", ".join(unknown[:8]))
    selected_targets = _select_targets(task_id, selected)

    conc_cap = int(getattr(config, "DOWNLOAD_CONCURRENCY", 1))
    _set_job(task_id, stage="download", running=True, source="rank", channels=[],
             message=f"{_source_label()}多标签并行下载任务已启动：{begin}~{end}，"
                     f"{len(selected)} 个商品 / {len(selected_targets)} 个商品目标，"
                     f"每目标 {('不限' if per_product == 0 else per_product)} 个；"
                     f"并发通道上限 ≤{conc_cap}（=min(通道数, DOWNLOAD_CONCURRENCY)），"
                     f"正在发现罗盘下载通道…")
    _start_background(task_id, f"download-shards-{task_id[:8]}", _run_download_by_shop,
                      task_id, None, begin, end, per_product, selected_targets, None)
    return {"ok": True, "begin": begin, "end": end, "per_product": per_product,
            "product_ids": selected, "targets": selected_targets,
            "target_count": len(selected_targets),
            "concurrency_cap": conc_cap,
            "out_dir": actual_out}


@app.get("/api/tasks/{task_id}/stats/by-account")
def api_stats_by_account(task_id: str):
    """按账号聚合的下载/视频统计。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    return {"task_id": task_id, "accounts": storage.stats_by_account(task_id)}


def _live_subaccounts(session) -> Tuple[Set[str], Dict[str, str], str]:
    """运行时动态枚举当前 Chrome 登录主账号下的子账号（广告户）清单。

    数据源：现有动态枚举能力（list_ebps 解析当前登录用户所属主体 →
    list_org_accounts 读该主体下全部广告户），**不写死**任何 advertiser_id /
    子账号名称 / profile 名。
    返回 (advertiser_id 集合, advertiser_id→名称, 说明)；
    枚举失败返回空集合 + 说明，调用方据此不阻断（按 jobs 原样执行）。
    """
    try:
        from .browser.ebp import list_ebps
        from .browser.org_accounts import list_org_accounts
    except Exception as e:  # noqa: BLE001
        return set(), {}, f"子账号清单枚举不可用：{str(e).splitlines()[0][:120]}"
    try:
        orgs = list_ebps(session)
    except Exception as e:  # noqa: BLE001
        return set(), {}, f"子账号清单枚举失败（主体解析异常）：{str(e).splitlines()[0][:120]}"
    if not orgs:
        return set(), {}, "子账号清单枚举失败：未解析到当前登录所属主体，按原计划执行"
    ids: Set[str] = set()
    names: Dict[str, str] = {}
    err = ""
    for org in orgs:
        rid = str((org or {}).get("rootId") or "")
        if not rid:
            continue
        try:
            rows = list_org_accounts(session, rid)
        except Exception as e:  # noqa: BLE001
            err = str(e).splitlines()[0][:120]
            continue
        for a in rows or []:
            aid = str(a.get("advertiser_id") or "")
            if not aid:
                continue
            ids.add(aid)
            nm = str(a.get("name") or "")
            if nm and not names.get(aid):
                names[aid] = nm
    if not ids:
        return set(), {}, f"子账号清单枚举失败（主体下未读到账户：{err or '空结果'}），按原计划执行"
    return ids, names, f"运行时子账号清单 {len(ids)} 户"


def _plan_unavailable_message(r: dict) -> str:
    """若单条回传结果属于计划不可用（C 类），返回原因；否则返回空串。"""
    try:
        if issue_rules.is_plan_unavailable_result(r):
            return str((r or {}).get("message") or "计划不可用")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _skip_plan_result(j: dict, src_r: dict) -> dict:
    """整计划不可用后，其余同计划视频直接复用失败结果（不再进浏览器重复尝试）。"""
    out = {
        "status": "failed",
        "ad_id": str(j.get("ad_id") or ""),
        "video_id": str(j.get("video_id") or ""),
        "material_id": None,
        "message": str((src_r or {}).get("message") or "计划不可用"),
    }
    if (src_r or {}).get("plan_unavailable"):
        out["plan_unavailable"] = True
    if (src_r or {}).get("issue_code"):
        out["issue_code"] = str(src_r["issue_code"])
    return out


def _upload_plan_material(task_id: str, body: "UploadBody", account: str, video_dir: str) -> dict:
    """按 docx 回传到计划素材：uni-prom → 计划 → 素材 → 添加视频 → 上传视频。

    动态并发（config.UPLOAD_CONCURRENCY）：固定并发槽数量，每个槽一个专用标签并跨任务复用，
    任务从共享队列动态领取；同一计划内多视频默认合并批量上传，计划任务不足并发槽时拆成
    更小任务（直到单视频）填满所有槽，整批结束才关闭标签。
    上传前先用运行时动态枚举的子账号清单对账，清单里没有的户不执行（逐条 failed）。

    归属匹配（关键）：同一商品只下载一份视频；回传时按商品把全部视频分发给该商品的
    全部归属子账号（跨组织/多子账号均覆盖，各自上传到自己的有单计划），避免跨户漏传。
    """
    # 回传前先修复下载根目录迁移导致的失效路径/重复失效行，避免有效视频被当成缺文件跳过
    try:
        _repair_video_paths(task_id)
    except Exception as e:  # noqa: BLE001
        _LOG.warning("回传前视频路径修复失败 task=%s: %s", task_id, str(e)[:160])
    # 冻结目标 (商品×子账号×计划×视频)：C/D 类需人工/平台处理后解除冻结，不自动重试、不阻塞其它项
    frozen_pairs: Set[Tuple[str, str, str, str]] = set()
    try:
        for _t in storage.list_upload_targets(task_id):
            if int(_t.get("frozen_at") or 0) > 0:
                frozen_pairs.add((
                    str(_t.get("product_id") or ""), str(_t.get("advertiser_id") or ""),
                    str(_t.get("ad_id") or ""), str(_t.get("video_id") or ""),
                ))
    except Exception:  # noqa: BLE001
        frozen_pairs = set()
    # 商品 → 子账号集合（来自取数结果，动态读取；用于历史视频 advertiser_id 为空时回退）
    product_adv: Dict[str, set] = {}
    product_adv_ordered: Dict[str, set] = {}
    adv_names: Dict[str, str] = {}
    for p in storage.list_product_advertisers(task_id):
        pid = str(p.get("product_id") or "")
        adv = str(p.get("advertiser_id") or "")
        if pid and adv:
            product_adv.setdefault(pid, set()).add(adv)
            if int(p.get("orders") or 0) > 0:
                product_adv_ordered.setdefault(pid, set()).add(adv)
        if adv and str(p.get("advertiser_name") or "") and not adv_names.get(adv):
            adv_names[adv] = str(p.get("advertiser_name") or "")

    # 视频按 (子账号, 商品) 归组；历史空 advertiser_id 仅在「唯一归属」时回填。
    # 同组重复视频行（同 video_id 或同文件）必须去重：否则会把同一文件重复塞进批量上传，
    # 平台按内容/文件名去重后容易把重复项判失败，导致已下载视频出现“上传不了”的假象。
    videos_by_key: Dict[Tuple[str, str], list] = {}
    seen_video_keys: Dict[Tuple[str, str], Set[str]] = {}
    ambiguous: List[dict] = []
    missing_file_videos = 0
    duplicate_video_rows = 0

    def _add_upload_video(adv_key: str, pid_v: str, v: dict) -> None:
        nonlocal duplicate_video_rows
        fp_v = str(v.get("file_path") or "")
        vid_v = str(v.get("video_id") or Path(fp_v).stem).strip()
        seen = seen_video_keys.setdefault((adv_key, pid_v), set())
        k_id = f"id:{vid_v}"
        k_fp = f"fp:{os.path.abspath(fp_v)}"
        if k_id in seen or k_fp in seen:
            duplicate_video_rows += 1
            return
        seen.add(k_id)
        seen.add(k_fp)
        videos_by_key.setdefault((adv_key, pid_v), []).append(v)

    for v in storage.list_videos(task_id):
        pid = str(v.get("product_id") or "")
        fp = str(v.get("file_path") or "")
        if not pid or not fp or not os.path.exists(fp):
            missing_file_videos += 1
            _LOG.warning(
                "[回传跳过-文件缺失] task=%s pid=%s adv=%s video=%s file=%s exists=%s",
                task_id, pid, v.get("advertiser_id"), v.get("video_id"), fp,
                bool(fp and os.path.exists(fp)),
            )
            continue
        adv = str(v.get("advertiser_id") or "")
        # 同一商品只下载一份视频，属于该商品的全部有单子账号（跨组织也一样）都要回传全部视频；
        # 历史视频即使带某个子账号归属，也按商品共享分发给该商品的所有归属子账号，避免跨户漏传。
        cand = set(product_adv_ordered.get(pid) or product_adv.get(pid) or set())
        if adv:
            cand.add(adv)
        if not cand:
            # 商品没有取数归属子账号：保留占位组合，回传时明确记录失败原因，避免静默滞留待回传
            _add_upload_video("", pid, v)
            continue
        for one_adv in sorted(cand):
            _add_upload_video(one_adv, pid, v)

    all_pids = set(_dedup_pids(task_id))
    plans_by_pid: Dict[str, list] = {}
    for p in storage.list_plans(task_id):
        pid = str(p.get("product_id") or "")
        if pid:
            plans_by_pid.setdefault(pid, []).append(p)

    def _plans_for_key(key: Tuple[str, str]) -> list:
        adv, pid = key
        # 同时匹配子账号 + 商品：只取同户同商品的计划
        plist = [p for p in plans_by_pid.get(pid, [])
                 if str(p.get("advertiser_id") or "") == adv]
        if body.aavid:
            filtered = [p for p in plist if str(p.get("advertiser_id") or "") == str(body.aavid)]
            if filtered:
                plist = filtered
        # 默认只回传有单计划；配置允许且无有单计划时才回退到该子账号/商品全部计划
        return _upload_target_plans(plist)

    def _video_local_id(v: dict) -> str:
        fp = str(v.get("file_path") or "")
        return str(v.get("video_id") or Path(fp).stem)

    def _video_keys(v: dict) -> List[str]:
        """视频匹配键：videos.video_id 与文件去后缀名（任一命中即同一视频）。"""
        fp = str(v.get("file_path") or "")
        keys = [str(v.get("video_id") or "").strip(), (Path(fp).stem if fp else "")]
        return [k for i, k in enumerate(keys) if k and k not in keys[:i]]

    def _is_frozen_target(pid: str, adv: str, ad_id: str, v: dict) -> bool:
        if not frozen_pairs:
            return False
        for k in _video_keys(v):
            if (pid, adv, ad_id, k) in frozen_pairs:
                return True
        return False

    def _key_pending(key: Tuple[str, str]) -> bool:
        """该（子账号×商品）下是否还有未成功回传的（计划×视频）。"""
        adv, pid = key
        vids = videos_by_key.get(key, [])
        plist = _plans_for_key(key)
        if not plist:
            # 无有单计划：已在本任务记录过失败原因则本轮不再重复处理，避免补跑空转
            if not vids:
                return False
            for v in vids:
                if not any(
                    storage.material_no_plan_recorded(
                        task_id, pid, adv, k, str(v.get("file_path") or ""))
                    for k in _video_keys(v)
                ):
                    return True
            return False
        for p in plist:
            ad_id = str(p.get("ad_id") or "")
            for v in vids:
                fp = str(v.get("file_path") or "")
                keys = _video_keys(v)
                # 冻结项（C/D 类）不自动重试、不阻塞其它项
                if _is_frozen_target(pid, adv, ad_id, v):
                    continue
                # 其它任务/商品已上传过但本任务还没记账时，仍需处理一次写入本任务的
                # skipped_already_present，避免前端一直显示待回传。
                if not any(storage.material_exists_for_plan(ad_id, k) for k in keys):
                    return True
                # 本任务内必须是本「子账号×商品×计划」自己的成功素材记录，
                # 不能拿其它商品/子账号下同名同计划视频的成功记录当成已完成。
                if not any(
                    storage.material_ok_for_target(task_id, pid, adv, ad_id, k, fp)
                    for k in keys
                ):
                    return True
        return False

    def _key_existing_pairs(key: Tuple[str, str]) -> int:
        """该组合下已存在的（计划×视频）成功回传条数（用于全量完成时的幂等跳过计数）。"""
        adv, pid = key
        plist = _plans_for_key(key)
        vids = videos_by_key.get(key, [])
        n = 0
        for p in plist:
            ad_id = str(p.get("ad_id") or "")
            for v in vids:
                fp = str(v.get("file_path") or "")
                if any(
                    storage.material_ok_for_target(task_id, pid, adv, ad_id, k, fp)
                    for k in _video_keys(v)
                ):
                    n += 1
        return n

    def _key_orders(key: Tuple[str, str]) -> int:
        return sum(int(p.get("orders") or 0) for p in _plans_for_key(key))

    def _mark_uncovered_pending_targets(selected_keys: Set[Tuple[str, str]],
                                        planned_items: List[dict]) -> int:
        """把规划器覆盖不到的 pending 目标落成明确的失败/无计划原因。

        典型场景：视频本地文件缺失、视频记录缺失、计划已不存在/已无订单，导致手工回传规划
        永远不会为这些 pending 目标生成任务；若不落账，反复「一键补跑」会一直显示待回传。
        本批因 limit 延后、后续批次仍可规划的目标保持 pending。
        """
        if body.dry_run:
            return 0
        try:
            storage.reconcile_upload_targets_from_materials(task_id)
        except Exception:  # noqa: BLE001
            pass
        try:
            pending_rows = storage.list_upload_targets(task_id, statuses=["pending"])
        except Exception:  # noqa: BLE001
            return 0
        if not pending_rows:
            return 0
        planned_ids: Dict[Tuple[str, str, str], Set[str]] = {}
        planned_bases: Dict[Tuple[str, str, str], Set[str]] = {}
        for it in planned_items or []:
            k3 = (str(it.get("product_id") or ""), str(it.get("advertiser_id") or ""),
                  str(it.get("ad_id") or ""))
            planned_ids.setdefault(k3, set()).add(str(it.get("video_id") or ""))
            fp_i = str(it.get("video_file") or "").replace("\\", "/")
            if fp_i:
                planned_bases.setdefault(k3, set()).add(
                    os.path.normcase(os.path.basename(fp_i)))
        db_videos = storage.list_videos(task_id)
        missing_file_keys: Set[Tuple[str, str]] = set()
        for v0 in db_videos:
            fp0 = str(v0.get("file_path") or "")
            if fp0 and not os.path.exists(fp0):
                pid0 = str(v0.get("product_id") or "")
                vid0 = str(v0.get("video_id") or Path(fp0).stem)
                missing_file_keys.add((pid0, vid0))
        marked = 0
        for t in pending_rows or []:
            if int(t.get("ignored_at") or 0) > 0 or int(t.get("frozen_at") or 0) > 0:
                continue
            tid_t = int(t.get("id") or 0)
            if not tid_t:
                continue
            pid_t = str(t.get("product_id") or "")
            adv_t = str(t.get("advertiser_id") or "")
            ad_t = str(t.get("ad_id") or "")
            vid_t = str(t.get("video_id") or "")
            fp_t = str(t.get("file_path") or "").replace("\\", "/")
            base_t = os.path.normcase(os.path.basename(fp_t)) if fp_t else ""
            stem_t = Path(fp_t).stem if fp_t else ""
            key = (adv_t, pid_t)
            k3 = (pid_t, adv_t, ad_t)
            if vid_t in planned_ids.get(k3, set()) or (
                    stem_t and stem_t in planned_ids.get(k3, set())) or (
                    base_t and base_t in planned_bases.get(k3, set())):
                continue
            vids = videos_by_key.get(key, [])
            matched_video = None
            for v in vids:
                vkeys = _video_keys(v)
                if vid_t in vkeys or (stem_t and stem_t in vkeys):
                    matched_video = v
                    break
            owners = product_adv.get(pid_t) or set()
            if adv_t and owners and adv_t not in owners:
                msg = "未找到该商品的取数归属子账号，无法确定回传账号"
                if storage.mark_upload_target(tid_t, "no_plan", error=msg,
                                              update_attempts=True):
                    marked += 1
                continue
            if matched_video is None:
                if (pid_t, vid_t) in missing_file_keys:
                    msg = "本地视频文件缺失，无法上传；请先补跑下载"
                else:
                    msg = "未找到该视频的本地文件，无法上传；请先补跑下载"
                if storage.mark_upload_target(tid_t, "failed", error=msg,
                                              update_attempts=True):
                    marked += 1
                continue
            plans = _plans_for_key(key)
            plan_ids = {str(p.get("ad_id") or "") for p in plans}
            if ad_t not in plan_ids:
                msg = "未找到该商品在该子账号下的有单计划（0 单计划默认不回传），无法上传"
                if storage.mark_upload_target(tid_t, "no_plan", error=msg,
                                              update_attempts=True):
                    marked += 1
                continue
            # 视频与计划都存在但未进入本批计划：本批已选中该 key 仍未覆盖，说明规划漏项；
            # 直接落成失败，避免该目标再次静默滞留 pending。
            if key in selected_keys:
                msg = "回传规划未匹配到该目标，无法上传；请重新补跑"
                if storage.mark_upload_target(tid_t, "failed", error=msg,
                                              update_attempts=True):
                    marked += 1
        return marked

    # 按订单量优先排序（同订单按广告户/商品稳定排序），保证有限批次先传高价值商品
    # 不再要求商品必须在本次取数 products 里：任务内已下载视频的商品都应回传，
    # 否则前端按视频统计会一直显示待回传而后端已无待处理项（remaining_keys=0）。
    keys_all = sorted(videos_by_key.keys(),
                      key=lambda k: (-_key_orders(k), k[0], k[1]))
    if not keys_all:
        marked_missing = _mark_uncovered_pending_targets(set(), [])
        if marked_missing > 0:
            return {
                "ok": True, "dry_run": bool(body.dry_run), "page_recognized": True,
                "planned": [], "planned_count": 0, "would_upload": 0,
                "would_upload_videos": 0, "uploaded": 0, "failed": marked_missing,
                "skipped": 0, "rejected_spec": 0,
                "skipped_ambiguous": len(ambiguous), "results": list(ambiguous),
                "account": account, "limit": body.limit, "advertisers": {},
                "page_note": "", "target": "plan",
                "remaining_keys": 0, "pending_keys_total": 0, "batch_keys": 0,
            }
        raise HTTPException(400, "该任务没有可上传的视频文件，请先完成视频下载")
    _LOG.info(
        "[手动回传范围] task=%s fetch_pids=%d video_keys=%d video_rows=%d "
        "missing_file_videos=%d duplicate_video_rows=%d ambiguous=%d",
        task_id, len(all_pids), len(keys_all), len(storage.list_videos(task_id)),
        missing_file_videos, duplicate_video_rows, len(ambiguous),
    )

    # 真实回传时跳过「全部视频都已存在」的组合，便于前端自动分批推进下一批
    if body.dry_run:
        pending_keys = list(keys_all)
        no_plan_keys: List[Tuple[str, str]] = []
    else:
        pending_keys = [k for k in keys_all if _key_pending(k)]
        # 无有单计划的组合一次性记录原因后就不再算待回传，不占分批额度、不阻塞后续重试
        no_plan_keys = [k for k in pending_keys if not _plans_for_key(k)]
        pending_keys = [k for k in pending_keys if _plans_for_key(k)]
    if not pending_keys and not no_plan_keys:
        marked_missing = _mark_uncovered_pending_targets(set(), [])
        existing = sum(_key_existing_pairs(k) for k in keys_all)
        return {
            "ok": True, "dry_run": False, "page_recognized": True,
            "planned": [], "planned_count": 0, "would_upload": 0,
            "would_upload_videos": 0, "uploaded": 0, "failed": marked_missing,
            "skipped": existing, "rejected_spec": 0,
            "skipped_ambiguous": len(ambiguous), "results": list(ambiguous),
            "account": account, "limit": body.limit, "advertisers": {},
            "page_note": "", "target": "plan",
            "remaining_keys": 0, "pending_keys_total": 0, "batch_keys": 0,
        }

    drain_all = bool(getattr(body, "drain_all", False))
    # 补跑/一键回传：一次后台任务持续处理全部待回传组合（limit 仅作为单轮上限保留给显式分批场景），
    # 避免只处理前 20 个组合 → 进度 20/84 与页面待回传 304 不一致、还需刷新再点一次。
    keys = list(pending_keys) if drain_all else pending_keys[: body.limit]
    remaining_keys = max(0, len(pending_keys) - len(keys))
    _LOG.info(
        "[手动回传规划] task=%s keys_all=%d pending_keys=%d batch_keys=%d remaining_keys=%d "
        "drain_all=%s missing_file_videos=%d ambiguous=%d dry_run=%s limit=%s",
        task_id, len(keys_all), len(pending_keys), len(keys), remaining_keys,
        drain_all, missing_file_videos, len(ambiguous), bool(body.dry_run), body.limit,
    )
    # 本次任务开始时的待回传目标总数（用于进度分母与页面「待回传视频」同口径）
    try:
        _summary_start = storage.upload_targets_summary(task_id)
        _pending_targets_start = (int(_summary_start.get("pending") or 0)
                                  + int(_summary_start.get("running") or 0))
    except Exception:  # noqa: BLE001
        _pending_targets_start = 0

    targets: List[tuple] = []
    for key in keys:
        chosen = _plans_for_key(key)
        _LOG.info(
            "[手动回传计划分配] task=%s adv=%s pid=%s videos=%d plans=%d orders=%d",
            task_id, key[0], key[1], len(videos_by_key.get(key, [])), len(chosen), _key_orders(key),
        )
        if not chosen:
            targets.append((key, None))
        for p in chosen:
            targets.append((key, p))

    from .workers_py import upload_plan as upload_plan_mod
    from .workers_py.upload_plan import upload_plan_video
    results: List[dict] = list(ambiguous)
    planned: List[dict] = []
    jobs: List[dict] = []
    # 进度总条数：尽量与页面「待回传视频」目标总条数同口径（兜底不小于本批计划数）
    progress_total = max(_pending_targets_start if drain_all else 0, len(planned))
    uploaded = 0
    failed = 0
    skipped = 0
    rejected = 0
    skipped_ambiguous = len(ambiguous)

    # 无有单计划/无归属子账号的组合：逐个视频记录失败原因并计数（不进入浏览器上传）
    for key in no_plan_keys:
        adv, pid = key
        vids = videos_by_key.get(key, [])
        msg_no_plan = ("未找到该商品在该子账号下的有单计划（0 单计划默认不回传）"
                       if adv else "未找到该商品的取数归属子账号，无法确定回传账号")
        _LOG.warning(
            "[回传无计划] task=%s adv=%s pid=%s videos=%d msg=%s",
            task_id, adv, pid, len(vids), msg_no_plan,
        )
        for v in vids:
            fp_v = str(v.get("file_path") or "")
            vid_v = str(v.get("video_id") or Path(fp_v).stem)
            results.append({"product_id": pid, "ad_id": "", "advertiser_id": adv,
                            "advertiser_name": adv_names.get(adv, ""),
                            "file": os.path.basename(fp_v), "video_id": vid_v,
                            "status": "failed", "message": msg_no_plan})
            failed += 1
            try:
                storage.record_uploaded_material(
                    task_id, pid, fp_v, name=os.path.basename(fp_v),
                    video_id=vid_v, advertiser_id=adv, status="failed",
                    message=msg_no_plan, ad_id="", target_kind="plan_creative",
                    profile=account)
            except Exception:  # noqa: BLE001
                pass
            try:
                storage.upsert_upload_targets([{
                    "task_id": task_id, "product_id": pid, "advertiser_id": adv,
                    "advertiser_name": adv_names.get(adv, ""), "ad_id": "",
                    "video_id": vid_v, "file_path": fp_v,
                    "status": "no_plan", "error": msg_no_plan,
                }])
            except Exception:  # noqa: BLE001
                pass

    for key, plan in targets:
        adv, pid = key
        vids = videos_by_key.get(key, [])
        if not plan:
            msg_no_plan = "未找到该商品在该子账号下的有单计划（0 单计划默认不回传）"
            _LOG.warning(
                "[回传无计划] task=%s adv=%s pid=%s videos=%d msg=%s",
                task_id, adv, pid, len(vids), msg_no_plan,
            )
            results.append({"product_id": pid, "ad_id": "", "advertiser_id": adv,
                            "advertiser_name": adv_names.get(adv, ""),
                            "status": "failed", "message": msg_no_plan})
            failed += 1
            # 状态机制：把「未找到计划」按视频持久化，服务重启后前端仍可追溯
            for v in vids:
                fp_v = str(v.get("file_path") or "")
                vid_v = str(v.get("video_id") or Path(fp_v).stem)
                try:
                    storage.record_uploaded_material(
                        task_id, pid, fp_v, name=os.path.basename(fp_v),
                        video_id=vid_v,
                        advertiser_id=adv, status="failed", message=msg_no_plan,
                        ad_id="", target_kind="plan_creative", profile=account)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    storage.upsert_upload_targets([{
                        "task_id": task_id, "product_id": pid, "advertiser_id": adv,
                        "advertiser_name": adv_names.get(adv, ""), "ad_id": "",
                        "video_id": vid_v, "file_path": fp_v,
                        "status": "no_plan", "error": msg_no_plan,
                    }])
                except Exception:  # noqa: BLE001
                    pass
            continue
        ad_id = str(plan.get("ad_id") or "")
        advertiser_id = adv
        for v in vids:
            fp = str(v.get("file_path") or "")
            local_id = str(v.get("video_id") or Path(fp).stem)
            # 冻结目标直接跳过（需人工「解除冻结并重试」后才重新进入队列）
            if _is_frozen_target(pid, advertiser_id, ad_id, v):
                continue
            # 该子账号×计划×视频已有成功终态（已上传/平台去重已存在/计划不可用跳过）：
            # 不再重复提交，避免任务计划数量远超实际待回传目标（已传数据被重复尝试）。
            if any(
                storage.material_ok_for_target(task_id, pid, advertiser_id, ad_id, k, fp)
                for k in _video_keys(v)
            ):
                continue
            item = {"product_id": pid, "ad_id": ad_id,
                    "advertiser_id": advertiser_id,
                    "advertiser_name": adv_names.get(advertiser_id, ""),
                    "video_file": fp,
                    "video_id": local_id, "would_upload": True}
            planned.append(item)
            if body.dry_run:
                results.append({"product_id": pid, "ad_id": ad_id,
                                "advertiser_id": advertiser_id,
                                "file": os.path.basename(fp), "status": "planned",
                                "message": "dry-run：未提交计划素材"})
                continue
            # 需求：计划素材列表里已存在该视频也必须继续真实上传，不做同计划存在性预跳过
            jobs.append(item)

    try:
        _uncovered_marked = int(_mark_uncovered_pending_targets(set(keys), planned) or 0)
    except Exception as e:  # noqa: BLE001
        _uncovered_marked = 0
        _LOG.warning("补跑回传未覆盖目标校准失败 task=%s: %s", task_id, str(e)[:200])
    progress_total = max(progress_total, len(planned) + _uncovered_marked, len(results))

    used_account = account
    session = None
    if not body.dry_run and jobs:
        # 简单模型：回传只使用当前账号，不跨 profile 切换。
        # 当前账号千川不可用就直接报错，由用户登录后重试。
        try:
            session = _get_session(account)
        except Exception as e:  # noqa: BLE001
            msg = f"当前账号 {account} 无法取得 Chrome 会话：{str(e).splitlines()[0][:160]}"
            for j in jobs:
                results.append({"product_id": j["product_id"], "ad_id": j["ad_id"],
                                "advertiser_id": j["advertiser_id"],
                                "file": os.path.basename(j["video_file"]),
                                "video_id": j["video_id"], "status": "failed",
                                "message": msg})
                failed += 1
            jobs = []

    # 运行时对账：用现有动态枚举能力读一次 Chrome 当前主账号下的子账号清单，
    # 与本次 jobs 的 advertiser_id 集合核对（清单不写死，全部来自运行时页面/接口）。
    # 枚举失败时 live_advs 为空 → 不阻断，按 jobs 原样执行。
    live_advs: Set[str] = set()
    live_names: Dict[str, str] = {}
    live_note = ""
    if session is not None and jobs:
        live_advs, live_names, live_note = _live_subaccounts(session)

    dropped: List[dict] = []  # 清单里找不到的子账号 → 其计划逐条记 failed，不静默跳过
    if live_advs and jobs:
        missing = {j["advertiser_id"] for j in jobs if j["advertiser_id"] not in live_advs}
        if missing:
            kept: List[dict] = []
            for j in jobs:
                (dropped if j["advertiser_id"] in missing else kept).append(j)
            jobs = kept

    # 按「子账号 × 计划」先分组：同一计划多视频默认合并一次批量上传；
    # 若计划任务数少于并发槽，则把多视频计划拆分成更小任务（直到单视频），
    # 确保并发=3 时 3 个槽都有任务可做，不会出现只用 2 个标签、1 个空闲。
    plan_tasks_map: Dict[Tuple[str, str], List[dict]] = {}
    for j in jobs:
        plan_tasks_map.setdefault(
            (str(j.get("advertiser_id") or ""), str(j.get("ad_id") or "")), []).append(j)
    plan_tasks: List[List[dict]] = list(plan_tasks_map.values())
    _conc = max(1, int(getattr(config, "UPLOAD_CONCURRENCY", 2)))
    _want_workers = max(1, min(_conc, len(jobs))) if jobs else 0
    while len(plan_tasks) < _want_workers:
        _idx = max(range(len(plan_tasks)), key=lambda i: len(plan_tasks[i]))
        _arr = plan_tasks[_idx]
        if len(_arr) <= 1:
            break
        _mid = len(_arr) // 2
        plan_tasks[_idx:_idx + 1] = [_arr[:_mid], _arr[_mid:]]
    _workers = min(_want_workers, len(plan_tasks)) if plan_tasks else 0

    # 计数器 / results / 任务进度被多个上传线程共用，统一用一把锁保护，避免竞态丢结果。
    stats_lock = threading.Lock()

    def _record(j: dict, r: dict) -> None:
        """单个视频结果落账：计数器 + 素材记账 + 任务进度（全程持锁）。"""
        nonlocal uploaded, failed, skipped, rejected, progress_total
        fp = j["video_file"]
        r["product_id"] = j["product_id"]
        r["advertiser_id"] = j["advertiser_id"]
        r["file"] = os.path.basename(fp)
        with stats_lock:
            results.append(r)
            r_status = str(r.get("status") or "failed")
            r_msg = str(r.get("message") or "")
            material_id = str(r.get("material_id") or "")
            if r_status == "uploaded":
                uploaded += 1
            elif r_status == "skipped_already_present":
                skipped += 1
            elif r_status == "rejected_spec":
                rejected += 1
            else:
                failed += 1
            # 状态机制：成功、已存在跳过、规格不符、失败都持久化，成功后不再处理，
            # 失败/规格不符可在下次重试时更新为最新状态与原因。
            if r_status in ("uploaded", "skipped_already_present", "rejected_spec", "failed"):
                storage.record_uploaded_material(
                    task_id, j["product_id"], fp, name=os.path.basename(fp),
                    video_id=str(r.get("video_id") or j["video_id"]),
                    advertiser_id=j["advertiser_id"],
                    status=r_status, message=r_msg,
                    ad_id=str(r.get("ad_id") or j["ad_id"]), target_kind="plan_creative",
                    creative_id=(material_id if r_status == "uploaded" else ""),
                    item_id=(material_id if r_status == "uploaded" else ""),
                    profile=used_account,
                )
                # 手动回传结果同步写入持久化队列，保证「一键开始」与「回传已下载视频」状态一致
                try:
                    storage.upsert_upload_targets([{
                        "task_id": task_id, "product_id": j["product_id"],
                        "advertiser_id": j["advertiser_id"],
                        "advertiser_name": (adv_names.get(j["advertiser_id"])
                                            or live_names.get(j["advertiser_id"], "")),
                        "ad_id": str(r.get("ad_id") or j["ad_id"]),
                        "video_id": str(r.get("video_id") or j["video_id"]),
                        "file_path": fp, "status": r_status, "error": r_msg,
                        "material_id": (material_id if r_status == "uploaded" else ""),
                    }])
                except Exception:  # noqa: BLE001
                    pass
            _LOG.log(
                logging.INFO if r_status in ("uploaded", "skipped_already_present") else logging.WARNING,
                "[回传结果] task=%s pid=%s adv=%s ad=%s video=%s file=%s status=%s material_id=%s msg=%s",
                task_id, j.get("product_id"), j.get("advertiser_id"),
                str(r.get("ad_id") or j.get("ad_id")),
                str(r.get("video_id") or j.get("video_id")),
                os.path.basename(fp), r_status, material_id, r_msg[:500],
            )
            processed_n = len(results) + _uncovered_marked
            up_total = max(progress_total, processed_n)
            up_msg = (f"千川回传中：已处理 {processed_n}/{up_total} 条视频，"
                      f"成功 {uploaded}，跳过 {skipped}（计划不可用/授权失效），"
                      f"规格不符 {rejected}，失败 {failed}")
            if r.get("product_id"):
                up_msg += f"；当前 商品 {r.get('product_id')}"
                if r.get("advertiser_id"):
                    up_msg += f"（子账号 {r.get('advertiser_id')}）"
            _set_job(task_id, message=up_msg, upload={
                "target": "plan", "dry_run": False,
                "total_plans": len(planned), "done_plans": len(results),
                "uploaded": uploaded, "failed": failed, "skipped": skipped,
                "rejected_spec": rejected, "current": r,
            })

    # 子账号对账结果落账：清单里找不到的户，其计划逐条 failed 并写清原因（不静默跳过）。
    for j in dropped:
        aid = j["advertiser_id"]
        nm = adv_names.get(aid) or live_names.get(aid) or ""
        label = f"{nm}（{aid}）" if nm else aid
        _record(j, {"status": "failed", "ad_id": j["ad_id"], "video_id": j["video_id"],
                    "message": f"当前主账号下未找到子账号 {label}，该计划未执行回传"})

    def _run_plan_task(plan_jobs: List[dict], my_tab) -> None:
        """执行一个任务（同一计划的一组视频），复用调用方传入的专用标签。

        - 同一计划多个视频一次性批量提交；单视频或测试替换单条上传函数时走单条；
        - 任务由固定数量 worker 从共享队列动态领取，每个 worker 全程复用同一个标签，
          完成一个任务立即接下一个，不再每个任务开关标签导致并发掉槽；
        - 上传只操作自己的标签、不调用 session.fetch_json，因此**不套 _BROWSER_BUSY 全局锁**，
          否则并发会退化为串行。
        """
        try:
            # 同一计划多个视频时优先一次性批量提交（单次打开上传抽屉，多文件一起上传确认）；
            # 单视频或测试替换了单条上传函数时仍走原路径，保持兼容。
            batch_fn = getattr(upload_plan_mod, "upload_plan_batch", None)
            if len(plan_jobs) > 1 and callable(batch_fn) and \
                    getattr(upload_plan_video, "__module__", "") == "app.workers_py.upload_plan":
                batch_ok = False
                try:
                    brs = batch_fn(session, plan_jobs[0]["advertiser_id"],
                                   plan_jobs[0]["ad_id"],
                                   [j["video_file"] for j in plan_jobs], tab=my_tab,
                                   task_id=task_id)
                except Exception as e:  # noqa: BLE001
                    _LOG.exception(
                        "[手动批量上传异常] task=%s adv=%s ad=%s files=%d err=%s",
                        task_id, plan_jobs[0].get("advertiser_id"),
                        plan_jobs[0].get("ad_id"), len(plan_jobs), str(e)[:300])
                    brs = None
                if isinstance(brs, list) and len(brs) == len(plan_jobs):
                    batch_ok = True
                    for j, r in zip(plan_jobs, brs):
                        _record(j, r)
                if batch_ok:
                    return
                _LOG.warning(
                    "[手动批量上传结果不符回退单条] task=%s adv=%s ad=%s want=%d got=%s",
                    task_id, plan_jobs[0].get("advertiser_id"),
                    plan_jobs[0].get("ad_id"), len(plan_jobs),
                    (len(brs) if isinstance(brs, list) else type(brs).__name__))
                # 批量异常/结果数量不符：逐视频回退单条上传
                plan_fail_r: dict = {}
                for j in plan_jobs:
                    if plan_fail_r:
                        # 计划已判定不可用：同计划其余视频直接复用失败结果并冻结，不重复尝试
                        r = _skip_plan_result(j, plan_fail_r)
                    else:
                        try:
                            r = upload_plan_video(session, j["advertiser_id"], j["ad_id"],
                                                  j["video_file"], tab=my_tab,
                                                  task_id=task_id)
                        except Exception as e:  # noqa: BLE001
                            r = {"status": "failed", "ad_id": j["ad_id"],
                                 "video_id": j["video_id"],
                                 "message": f"上传异常：{type(e).__name__}: "
                                            f"{str(e).splitlines()[0][:160]}"}
                        if _plan_unavailable_message(r):
                            plan_fail_r = r
                    _record(j, r)
                return
            plan_fail_r = {}
            for j in plan_jobs:  # 计划内的各个视频（顺序）
                if plan_fail_r:
                    # 计划已判定不可用：同计划其余视频直接复用失败结果并冻结，不重复尝试
                    r = _skip_plan_result(j, plan_fail_r)
                else:
                    try:
                        r = upload_plan_video(session, j["advertiser_id"], j["ad_id"],
                                              j["video_file"], tab=my_tab,
                                              task_id=task_id)
                    except Exception as e:  # noqa: BLE001
                        # 单个视频异常不能吞掉结果：转成 failed 记录，该计划剩余视频继续。
                        r = {"status": "failed", "ad_id": j["ad_id"],
                             "video_id": j["video_id"],
                             "message": f"上传异常：{type(e).__name__}: "
                                        f"{str(e).splitlines()[0][:160]}"}
                    if _plan_unavailable_message(r):
                        plan_fail_r = r
                _record(j, r)
        except Exception as e:  # noqa: BLE001
            # 单任务异常兜底：记录日志，worker 线程继续处理下一个任务；
            # 未落账视频保持待回传，下次补跑继续。
            _LOG.exception(
                "[手动回传任务异常] task=%s adv=%s ad=%s files=%d err=%s",
                task_id, plan_jobs[0].get("advertiser_id") if plan_jobs else "",
                plan_jobs[0].get("ad_id") if plan_jobs else "", len(plan_jobs), str(e)[:300])

    if plan_tasks and session is not None:
        # 固定并发槽的标签池：每个 worker 启动时建 1 个标签，整批任务期间持续复用；
        # 任务放在共享队列里动态领取（谁先做完谁接下一个），标签只在整批结束时统一关闭。
        task_queue: "queue.Queue" = queue.Queue()
        for _task in plan_tasks:
            task_queue.put(_task)
        tabs_guard = threading.Lock()
        created_tabs: List[object] = []

        def _tab_worker() -> None:
            my_tab = None
            # 必须建在目标 profile 的 browserContext 内；偶发失败重试，避免默认共用工作标签
            for _try in (1, 2, 3):
                try:
                    my_tab = (session.new_tab() if hasattr(session, "new_tab")
                              else session.page.new_tab())
                except Exception:  # noqa: BLE001
                    my_tab = None
                if my_tab is not None:
                    break
                time.sleep(0.5)
            if my_tab is None:
                _LOG.warning("手动回传新建上传标签失败，退回共享工作标签 task=%s", task_id)
            else:
                with tabs_guard:
                    created_tabs.append(my_tab)
                _LOG.info("手动回传并发池 task=%s 新建标签 tab=%s 并发槽=%d 任务数=%d",
                          task_id, str(getattr(my_tab, "tab_id", ""))[:10], _workers,
                          len(plan_tasks))
            try:
                while True:
                    try:
                        task = task_queue.get_nowait()
                    except queue.Empty:
                        return
                    # 标签意外关闭时重建，保证该并发槽不掉线
                    try:
                        if my_tab is not None and getattr(my_tab, "closed", False):
                            my_tab = (session.new_tab() if hasattr(session, "new_tab")
                                      else session.page.new_tab())
                            with tabs_guard:
                                created_tabs.append(my_tab)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        _run_plan_task(task, my_tab)
                    except Exception as e:  # noqa: BLE001
                        _LOG.exception("手动回传 worker 任务异常 task=%s: %s", task_id, str(e)[:300])
            finally:
                # 整批结束才关闭本 worker 的标签，避免任务之间反复关闭/重开
                if my_tab is not None:
                    try:
                        my_tab.close()
                    except Exception:  # noqa: BLE001
                        pass

        _tab_threads = [
            threading.Thread(target=_tab_worker, name=f"upload-tab-{task_id[:8]}-{i}", daemon=True)
            for i in range(_workers)
        ]
        for _th in _tab_threads:
            _th.start()
        for _th in _tab_threads:
            _th.join()

    summary = {
        "ok": failed == 0,
        "dry_run": bool(body.dry_run),
        "page_recognized": True,
        "planned": planned,
        "planned_count": len(planned),
        "would_upload": len(planned),
        "would_upload_videos": len(planned),
        "uploaded": uploaded if not body.dry_run else 0,
        "failed": failed if not body.dry_run else 0,
        "skipped": skipped,
        "rejected_spec": rejected,
        # 历史视频未记录子账号且商品对应多个子账号：无法安全判定归属，跳过并在此说明
        "skipped_ambiguous": skipped_ambiguous,
        "results": results,
        "account": account,
        "limit": body.limit,
        "advertisers": {},
        # 运行时子账号清单对账说明（枚举失败/成功户数；无则空串）
        "page_note": live_note,
        "target": "plan",
        # 本批未覆盖、仍待回传的（子账号×商品）组合数（供前端自动分批循环判断）
        "remaining_keys": remaining_keys,
        "pending_keys_total": len(pending_keys),
        "batch_keys": len(keys),
    }
    return summary


def _run_upload_task(task_id: str, body: "UploadBody", account: str, video_dir: str) -> None:
    """后台线程：按 docx 回传到计划素材，并把进度/结果写入 _JOBS 与 tasks。"""
    upload = {
        "target": "plan",
        "dry_run": bool(body.dry_run),
        "total_plans": 0,
        "done_plans": 0,
        "uploaded": 0,
        "failed": 0,
        "skipped": 0,
        "rejected": 0,
        "skipped_ambiguous": 0,
        "current": None,
    }

    def _sync_upload() -> None:
        _set_job(task_id, upload=dict(upload))

    _cleanup_done = False

    def _cleanup_upload_browser() -> None:
        """回传任务收尾（幂等）：在 job 标记 running=False 之前执行。

        - 仅当 Chrome 是本次由程序启动且已无待回传/失败目标时关闭；
        - 用户原本开着 Chrome（可能还有其它罗盘窗口）时保留，仅释放当前工作标签/会话；
        - 仍有待补传目标时保留本次启动的 Chrome，避免任务结束后又自动重新拉起。
        """
        nonlocal _cleanup_done
        if _cleanup_done:
            return
        _cleanup_done = True
        try:
            from .browser import session_factory as _sf
            if _sf.is_program_owned():
                # 任务结束立即关闭程序启动的 Chrome（登录态已落盘，下次补跑按需重开）
                _sf.close_chrome()
                _LOG.info("回传任务结束立即关闭本次启动的 Chrome task=%s", task_id)
            else:
                _sf.detach_current()
                _LOG.info("回传任务结束释放会话（用户 Chrome 不自动关闭）task=%s", task_id)
        except Exception:  # noqa: BLE001
            pass

    _LOG.info(
        "[手动回传开始] task=%s account=%s dry_run=%s limit=%s video_dir=%s",
        task_id, account, bool(body.dry_run), body.limit, video_dir,
    )
    try:
        vl_result = _upload_plan_material(task_id, body, account, video_dir)
        if isinstance(vl_result, dict):
            results = vl_result.get("results") or []
            upload["uploaded"] = int(vl_result.get("uploaded") or 0)
            upload["failed"] = int(vl_result.get("failed") or 0)
            upload["skipped"] = int(vl_result.get("skipped") or 0)
            upload["rejected"] = int(vl_result.get("rejected_spec") or 0)
            upload["skipped_ambiguous"] = int(vl_result.get("skipped_ambiguous") or 0)
            upload["total_plans"] = int(vl_result.get("planned_count") or len(results))
            upload["done_plans"] = len(results)
            upload["current"] = results[-1] if results else None
        summary = dict(vl_result or {})
        summary["uploaded"] = upload["uploaded"]
        summary["failed"] = upload["failed"]
        summary["target"] = "plan"
        if body.dry_run:
            status = "done"
            msg = f"dry-run 完成：计划 {upload['total_plans']} 条，未写入千川"
        elif upload["uploaded"] > 0:
            status = "done"
            msg = (f"计划素材上传完成：成功 {upload['uploaded']}，"
                   f"跳过（计划不可用/授权失效） {upload.get('skipped', 0)}，"
                   f"规格不符 {upload.get('rejected', 0)}，失败 {upload['failed']}")
        elif upload.get("rejected", 0) > 0 and upload["failed"] == 0:
            status = "failed"
            msg = (f"素材未回传：{upload['rejected']} 条被平台判定规格不符"
                   f"（如 540×960 低于千川竖版要求 720×1280）")
        elif upload["failed"] > 0:
            status = "failed"
            msg = f"计划素材上传失败：成功 0，失败 {upload['failed']}"
        elif upload.get("skipped", 0) > 0:
            status = "done"
            msg = f"计划不可用/授权失效，跳过 {upload['skipped']} 条（按正常结束，不计失败）"
        else:
            status = "no_data"
            msg = "未上传任何计划素材"
        if upload.get("skipped_ambiguous", 0) > 0:
            # 历史视频无子账号归属且商品对应多个子账号：不猜测，明确告知
            msg += f"；另有 {upload['skipped_ambiguous']} 条历史视频子账号归属不明（商品对应多个子账号），已跳过"
        _LOG.info(
            "[手动回传结束] task=%s status=%s msg=%s uploaded=%s skipped=%s "
            "rejected=%s failed=%s remaining_keys=%s pending_keys_total=%s batch_keys=%s",
            task_id, status, msg[:500], upload["uploaded"], upload.get("skipped", 0),
            upload.get("rejected", 0), upload["failed"],
            summary.get("remaining_keys"), summary.get("pending_keys_total"),
            summary.get("batch_keys"),
        )
        _cleanup_upload_browser()
        _set_job(task_id, stage="upload_done", running=False, upload=summary,
                 error=None, message=msg)
        storage.update_task(task_id, status=status, stage="upload_done", message=msg[:300])
        write_upload_diagnostics(task_id, "manual_final")
    except HTTPException as e:
        msg = f"HTTP {e.status_code}: {e.detail}"
        _LOG.warning("[手动回传异常] task=%s HTTP %s: %s", task_id, e.status_code, str(e.detail)[:500])
        _cleanup_upload_browser()
        _set_job(task_id, stage="upload", running=False, error=msg[:500],
                 trace=traceback.format_exc()[:3000], upload=dict(upload))
        storage.update_task(task_id, status="failed", message=msg[:300])
        write_upload_diagnostics(task_id, "manual_error")
    except Exception as e:  # noqa: BLE001
        msg = f"{type(e).__name__}: {e}"
        _LOG.exception("[手动回传异常] task=%s err=%s", task_id, msg[:500])
        _cleanup_upload_browser()
        _set_job(task_id, stage="upload", running=False, error=msg[:500],
                 trace=traceback.format_exc()[:3000], upload=dict(upload))
        storage.update_task(task_id, status="failed", message=msg[:300])
        write_upload_diagnostics(task_id, "manual_error")
    finally:
        try:
            _cleanup_upload_browser()
        except Exception:  # noqa: BLE001
            pass


def _resolve_upload_account(account: Optional[str]) -> Tuple[str, str]:
    """回传自动选择「巨量账号」（千川已登录 profile）。

    - 前端指定且该 profile 千川已登录 → 直接用；
    - 指定的是罗盘账号/未登录千川 → 自动切换到任一已登录千川的巨量账号；
    - 未指定 → 自动选已登录千川的账号（没有则退回第一个 profile）。
    返回 (实际账号, 切换说明)，不静默使用错误的罗盘账号去上传。
    """
    from .browser.session_factory import list_accounts
    from . import chrome_profiles as profiles
    try:
        rows = list_accounts()
    except Exception:
        rows = []
    names = [str(a.get("account") or a.get("name") or "") for a in rows if (a.get("account") or a.get("name"))]
    if not names:
        try:
            names = [str(p.get("name") or "") for p in profiles.list_profiles() if p.get("name")]
        except Exception:
            names = []
    qc_names = [nm for nm in names if bool(_qianchuan_cached(nm).get("ok"))]
    req = str(account or "").strip()
    if req and req not in names:
        return req, ""  # 交给调用方现有的未知账号校验报错
    if req:
        if req in qc_names:
            return req, ""
        if qc_names:
            return qc_names[0], f"账号 {req} 不是已登录千川的巨量账号，已自动切换到 {qc_names[0]}"
        return req, "未检测到已登录千川的巨量账号，继续使用所选账号，请确认千川登录态"
    if qc_names:
        return qc_names[0], f"未指定账号，已自动选择巨量账号 {qc_names[0]}"
    return (names[0] if names else "Default"), ""


@app.post("/api/tasks/{task_id}/upload")
def api_upload(task_id: str, body: UploadBody):
    """按 docx 回传到「计划素材」：uni-prom → 计划 → 素材 → 添加视频 → 上传视频。

    - 按商品对应计划（有单优先）上传，不再使用视频库。
    - dry_run=true 只生成计划，不打开浏览器/不提交；真实提交需 confirmed=true 且 dry_run=false。
    - 通过参数校验后立即返回 accepted，前端轮询 /api/tasks/{id} 的 job.upload 查看进度。
    """
    t = storage.get_task(task_id)
    if not t:
        raise HTTPException(404, "task not found")
    max_limit = int(getattr(config, "QC_UPLOAD_MAX", 20))
    if body.limit is None or body.limit <= 0 or body.limit > max_limit:
        raise HTTPException(400, f"limit 必须在 1..{max_limit} 之间（JULIANG_QC_UPLOAD_MAX 可调）")

    target = "plan"

    # 真实提交（非 dry-run）必须人工确认（保留 428 语义）。
    if not body.dry_run and not body.confirmed:
        raise HTTPException(428, "真实上传是写操作，需人工确认（confirmed=true 且 dry_run=false）")

    from . import chrome_profiles as profiles
    account, account_note = _resolve_upload_account(body.account)
    if not profiles.profile_exists(account):
        raise HTTPException(400, f"未知账号 {account}")
    # 回传使用的巨量主账号落库（旧任务未记录时补齐，避免任务主账号信息丢失）
    if str(account or "").strip() and not str(t.get("account") or "").strip():
        try:
            storage.update_task(task_id, account=str(account).strip())
        except Exception:  # noqa: BLE001
            pass

    # 同一任务已有后台任务在跑（取数/下载/上传）时拒绝，避免并发占用浏览器。
    running_job = _get_job(task_id)
    if running_job and running_job.get("running"):
        raise HTTPException(409, "任务进行中，请等待当前任务完成后再上传")

    video_dir = str(_task_out_dir(task_id))

    _set_job(
        task_id,
        stage="upload", running=True, error=None,
        message="千川回传任务已提交，正在准备上传…",
        progress={"phase": "upload", "target": target, "dry_run": bool(body.dry_run),
                  "message": "上传任务已提交，后台执行中…"},
        upload={"target": target, "dry_run": bool(body.dry_run),
                "total_plans": 0, "done_plans": 0, "uploaded": 0,
                "failed": 0, "skipped": 0, "current": None},
        upload_live={"active": True, "phase": "preparing", "processed": 0,
                     "uploaded": 0, "skipped": 0, "rejected_spec": 0, "failed": 0},
    )
    storage.update_task(task_id, stage="upload", status="running")

    _start_background(task_id, f"upload-{task_id[:8]}", _run_upload_task,
                      task_id, body, account, video_dir)

    return {"ok": True, "accepted": True, "task_id": task_id,
            "target": target, "stage": "upload",
            "account": account, "account_note": account_note}


def _collect_upload_issues_by_product(flows: dict) -> List[dict]:
    """按「商品×子账号」汇总当前回传异常（failed/rejected_spec）明细，含具体视频ID与原因。"""
    groups: Dict[Tuple[str, str], dict] = {}
    for p in flows.get("products") or []:
        pid = str(p.get("product_id") or "")
        pname = str(p.get("product_name") or pid)
        for v in p.get("videos") or []:
            st = str(v.get("upload_status") or "")
            if st not in ("failed", "rejected_spec"):
                continue
            adv = str(v.get("advertiser_id") or "")
            key = (pid, adv)
            g = groups.setdefault(key, {
                "product_id": pid, "product_name": pname, "advertiser_id": adv,
                "advertiser_name": str(v.get("advertiser_name") or ""),
                "failed": 0, "rejected_spec": 0, "video_ids": [], "reasons": [],
            })
            if st == "failed":
                g["failed"] += 1
            else:
                g["rejected_spec"] += 1
            vid = str(v.get("video_id") or Path(str(v.get("file_path") or "")).stem)
            if vid and vid not in g["video_ids"]:
                g["video_ids"].append(vid)
            msg = str(v.get("upload_message") or "")[:200]
            if msg and msg not in g["reasons"]:
                g["reasons"].append(msg)
    return list(groups.values())


class ResetUploadIssuesBody(BaseModel):
    include_failed: bool = True


@app.post("/api/tasks/{task_id}/upload-targets/reset")
def api_reset_upload_issues(task_id: str, body: Optional[ResetUploadIssuesBody] = None):
    """人工重置异常回传项：把 failed / rejected_spec / no_plan 恢复为 pending 等待补跑。

    用于修好 ffmpeg、启用计划或修复规格后，不用删任务即可重新回传；
    成功终态（uploaded/verified/skipped_already_present）不会受影响。
    """
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    running_job = _get_job(task_id)
    if running_job and running_job.get("running"):
        raise HTTPException(409, "任务进行中，请等待当前任务完成后再重置")
    include_failed = True if body is None else bool(body.include_failed)
    issue_products: List[dict] = []
    try:
        issue_products = _collect_upload_issues_by_product(_build_product_flows(task_id))
    except Exception:  # noqa: BLE001
        issue_products = []
    targets = storage.reset_upload_issue_targets(task_id, include_failed=include_failed)
    materials = storage.reset_upload_issue_materials(task_id)
    return {
        "ok": True,
        "task_id": task_id,
        "reset_targets": targets,
        "reset_materials": materials,
        "issue_products": issue_products,
        "summary": storage.upload_targets_summary(task_id),
    }


def _diagnose_upload_issues(task_id: str, flows: dict) -> List[dict]:
    """诊断任务当前回传异常：合并 upload_targets 与商品全流程失败记录，逐条归类 A/B/C/D。

    每条返回：product_id/product_name/advertiser_id/advertiser_name/ad_id/ad_name/
    video_id/status/error/issue_type/issue_code/action/action_text/frozen/frozen_reason/
    retry_count/source/target_id/file_path。
    """
    entries: List[dict] = []
    seen: set = set()
    try:
        targets = storage.list_upload_targets(task_id)
    except Exception:  # noqa: BLE001
        targets = []
    try:
        retries = storage.list_issue_retries(task_id)
    except Exception:  # noqa: BLE001
        retries = {}
    try:
        ad_names = {str(p.get("ad_id") or ""): str(p.get("ad_name") or "")
                    for p in storage.list_plans(task_id)}
    except Exception:  # noqa: BLE001
        ad_names = {}
    pid_meta: Dict[str, dict] = {}
    prod_names: Dict[str, str] = {}
    adv_names: Dict[str, str] = {}
    for f in flows.get("products") or []:
        pid = str(f.get("product_id") or "")
        if pid:
            pname = str(f.get("product_name") or pid)
            pid_meta.setdefault(pid, {"product_name": pname})
            prod_names[pid] = pname
        for a in f.get("accounts") or []:
            aid = str(a.get("advertiser_id") or "")
            if aid and not adv_names.get(aid):
                adv_names[aid] = str(a.get("advertiser_name") or "")

    def _add(pid: str, adv: str, ad_id: str, vid: str, st: str, err: str,
             *, file_path: str = "", file_exists: bool | None = None,
             source: str = "target", target_id: int = 0,
             adv_name: str = "", retry_count: int = 0,
             stored_frozen: bool = False, stored_reason: str = "") -> None:
        if st not in ("failed", "rejected_spec", "no_plan"):
            return
        if not pid and not adv and not vid:
            return
        key = (pid, adv, ad_id, vid, st)
        if key in seen:
            return
        seen.add(key)
        rc = int(retries.get((pid, vid, "redownload"), 0))
        fe = bool(file_path and os.path.exists(file_path)) if file_exists is None else bool(file_exists)
        cls = issue_rules.classify_upload_issue(
            st, err, file_exists=fe, redownload_count=rc, retry_count=retry_count)
        frozen = bool(stored_frozen) or bool(cls.get("frozen"))
        entries.append({
            "product_id": pid,
            "product_name": prod_names.get(pid, pid),
            "advertiser_id": adv,
            "advertiser_name": adv_name or adv_names.get(adv, ""),
            "ad_id": ad_id,
            "ad_name": ad_names.get(ad_id, ""),
            "video_id": vid,
            "status": st,
            "error": str(err or "")[:300],
            "issue_type": cls.get("issue_type") or "",
            "issue_code": cls.get("issue_code") or "",
            "issue_action": cls.get("action") or "",
            "issue_action_text": cls.get("action_text") or "",
            "frozen": frozen,
            "frozen_reason": stored_reason or str(cls.get("frozen_reason") or ""),
            "retry_count": int(retry_count or 0),
            "source": source,
            "target_id": int(target_id or 0),
            "file_path": file_path,
        })

    target_pairs: set = set()
    target_triples: set = set()
    for t in targets:
        # 已忽略/归档的冻结项不再进入异常清单
        if int(t.get("ignored_at") or 0) > 0:
            continue
        st = str(t.get("status") or "").strip().lower()
        if st not in ("failed", "rejected_spec", "no_plan"):
            continue
        pid = str(t.get("product_id") or "")
        adv = str(t.get("advertiser_id") or "")
        vid = str(t.get("video_id") or "")
        ads = str(t.get("ad_id") or "")
        target_pairs.add((pid, vid))
        target_triples.add((pid, adv, vid))
        _add(
            pid, adv, ads, vid, st, str(t.get("error") or ""),
            file_path=str(t.get("file_path") or ""), source="target",
            target_id=int(t.get("id") or 0),
            adv_name=str(t.get("advertiser_name") or ""),
            retry_count=int(t.get("retry_count") or 0),
            stored_frozen=bool(int(t.get("frozen_at") or 0) > 0),
            stored_reason=str(t.get("frozen_reason") or ""),
        )

    # 商品全流程里已判失败/规格不符、但没有对应回传目标行的（历史素材记录/本地文件缺失）
    for f in flows.get("products") or []:
        pid = str(f.get("product_id") or "")
        for v in f.get("videos") or []:
            st = str(v.get("upload_status") or "")
            if st not in ("failed", "rejected_spec"):
                continue
            vid = str(v.get("video_id") or Path(str(v.get("file_path") or "")).stem)
            adv = str(v.get("advertiser_id") or "")
            if (pid, vid) in target_pairs:
                continue
            _add(
                pid, adv, str(v.get("issue_ad_id") or ""), vid, st,
                str(v.get("upload_message") or ""),
                file_path=str(v.get("file_path") or ""),
                file_exists=bool(v.get("file_exists")),
                source="material", target_id=0,
                adv_name=str(v.get("advertiser_name") or ""),
            )
    return entries


def _prepare_redownload_groups(task_id: str, groups: Dict[Tuple[str, str], List[dict]],
                               backup_root: Path, *, reason_prefix: str = "异常重跑") -> dict:
    """把损坏/缺失源视频转存备份、移出 videos 与回传目标，并重置对应素材状态等待补跑下载。

    同一视频的自动重下次数由 issue_retries 台账控制（调用方已确认未超上限）。
    """
    import shutil as _shutil

    removed = 0
    moved_files: List[str] = []
    corrupt_videos: List[dict] = []
    redownload_pids: set = set()
    reset_materials = 0
    deleted_targets = 0
    try:
        video_rows = storage.list_videos(task_id)
    except Exception:  # noqa: BLE001
        video_rows = []
    for (pid, vid), entries in groups.items():
        if not pid or not vid:
            continue
        try:
            storage.bump_issue_retry_count(task_id, pid, vid, "redownload")
        except Exception:  # noqa: BLE001
            pass
        try:
            deleted_targets += int(storage.delete_upload_targets_for_video(task_id, pid, vid) or 0)
        except Exception:  # noqa: BLE001
            pass
        try:
            reset_materials += int(storage.reset_upload_materials_for_issue(
                task_id, pid, vid,
                message=f"{reason_prefix}：已移除损坏/缺失源视频，等待补跑下载",
            ) or 0)
        except Exception:  # noqa: BLE001
            pass
        recs = [
            r for r in video_rows
            if str(r.get("product_id") or "") == pid
            and (str(r.get("video_id") or "") == vid
                 or Path(str(r.get("file_path") or "")).stem == vid)
        ]
        entry0 = entries[0] if entries else {}
        adv_ids = sorted({
            str(e.get("advertiser_id") or "") for e in entries if e.get("advertiser_id")
        })
        if not recs:
            # 记录已不在 videos（只余目标/素材异常）：仍标记需补跑下载该商品
            redownload_pids.add(pid)
            continue
        for rec in recs:
            rid = int(rec.get("id") or 0)
            src = str(rec.get("file_path") or "")
            backup_path = ""
            # 损坏/缺失文件必须移出下载目录（转存备份），否则本地补录扫描会把同一坏文件重新入库
            if src and os.path.exists(src):
                try:
                    dst = backup_root / (pid or "unknown") / os.path.basename(src)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.exists():
                        dst = dst.with_name(dst.stem + f"_{rid}" + dst.suffix)
                    _shutil.move(src, str(dst))
                    backup_path = str(dst)
                    moved_files.append(backup_path)
                except Exception as e:  # noqa: BLE001
                    _LOG.warning("损坏/缺失视频转存失败 id=%s file=%s: %s", rid, src, str(e)[:140])
                    try:
                        os.remove(src)
                    except Exception:  # noqa: BLE001
                        pass
            try:
                if storage.delete_video_rows_by_ids(task_id, [rid]):
                    removed += 1
                    redownload_pids.add(pid)
                    corrupt_videos.append({
                        "id": rid,
                        "product_id": pid,
                        "product_name": str(entry0.get("product_name") or pid),
                        "advertiser_id": str(entry0.get("advertiser_id")
                                            or (adv_ids[0] if adv_ids else "")),
                        "advertiser_ids": adv_ids,
                        "advertiser_name": str(entry0.get("advertiser_name") or ""),
                        "video_id": vid,
                        "file": os.path.basename(src),
                        "reason": str(entry0.get("error") or "")[:300],
                        "issue_code": str(entry0.get("issue_code") or ""),
                        "file_path": src,
                        "backup_path": backup_path,
                    })
                    _LOG.warning(
                        "[%s-移除损坏/缺失视频] task=%s product_id=%s advertiser_ids=%s "
                        "video_id=%s file=%s backup=%s",
                        reason_prefix, task_id, pid, ",".join(adv_ids), vid,
                        os.path.basename(src), backup_path,
                    )
            except Exception as e:  # noqa: BLE001
                _LOG.warning("移除损坏/缺失视频记录失败 id=%s: %s", rid, str(e)[:140])
    return {
        "removed": removed,
        "moved_files": moved_files,
        "corrupt_videos": corrupt_videos,
        "redownload_pids": redownload_pids,
        "reset_materials": reset_materials,
        "deleted_targets": deleted_targets,
    }


def _reset_downloads_for_redownload(task_id: str, redownload_pids: set,
                                    pid_meta: Dict[str, dict],
                                    corrupt_videos: List[dict],
                                    message: str) -> List[dict]:
    """删除损坏/缺失视频后同步计数，把对应商品下载状态重置为待下载（目标数保持原值）。"""
    corrupt_products: List[dict] = []
    if not redownload_pids:
        return corrupt_products
    try:
        cnt_map: Dict[str, int] = {}
        byte_map: Dict[str, int] = {}
        seen_vids_rd: Set[Tuple[str, str]] = set()
        for v in storage.list_videos(task_id):
            pv = str(v.get("product_id") or "")
            if not pv:
                continue
            vk = (pv, str(v.get("video_id") or v.get("id") or ""))
            if vk in seen_vids_rd:
                continue
            seen_vids_rd.add(vk)
            cnt_map[pv] = cnt_map.get(pv, 0) + 1
            byte_map[pv] = byte_map.get(pv, 0) + int(v.get("file_size") or 0)
        for pv in sorted(redownload_pids):
            d = storage.get_download(task_id, pv)
            if not d:
                continue
            cnt = int(cnt_map.get(pv, 0) or 0)
            old_tgt = max(int(d.get("target_videos") or 0),
                          int(d.get("expected_videos") or 0),
                          int(d.get("video_count") or 0),
                          int(d.get("downloaded_videos") or 0), cnt)
            tgt = old_tgt if old_tgt > cnt else cnt + 1
            storage.upsert_download(
                task_id, pv,
                status="pending", download_status="",
                video_count=cnt, downloaded_videos=cnt,
                video_bytes=int(byte_map.get(pv, 0) or 0),
                target_videos=tgt, missing_videos=max(0, tgt - cnt),
                message=message,
            )
            pv_items = [cv for cv in corrupt_videos if str(cv.get("product_id")) == pv]
            adv_ids = sorted({
                a for cv in pv_items
                for a in ([str(cv.get("advertiser_id") or "")]
                          + [str(x or "") for x in (cv.get("advertiser_ids") or [])])
                if a
            })
            removed_ids = []
            removed_files = []
            for cv in pv_items:
                _vid = str(cv.get("video_id") or "")
                if _vid and _vid not in removed_ids:
                    removed_ids.append(_vid)
                    removed_files.append(str(cv.get("file") or ""))
            corrupt_products.append({
                "product_id": pv,
                "product_name": (pid_meta.get(pv) or {}).get("product_name", pv),
                "advertiser_ids": adv_ids,
                "removed_video_ids": removed_ids,
                "removed_videos": removed_files,
                "remaining_videos": cnt,
                "target_videos": tgt,
                "missing_videos": max(0, tgt - cnt),
            })
        tinfo = storage.get_task(task_id) or {}
        storage.clear_same_date_blocking_downloads(str(tinfo.get("date") or ""), task_id)
    except Exception as e:  # noqa: BLE001
        _LOG.warning("重置待补下载商品失败 task=%s: %s", task_id, str(e)[:140])
    return corrupt_products


@app.post("/api/tasks/{task_id}/rerun-issues")
def api_rerun_issues(task_id: str):
    """单一入口「异常自愈重跑」：诊断分类 → 只自愈 A/B → 冻结 C/D 不重试不阻塞 → 输出待人工清单。

    - A 文件类：损坏/缺失源视频转存备份并移出记录，同一视频最多自动重下 1 次（重下后仍坏转 D 冻结）；
    - B 临时失败：自动重置回传最多重试 3 次（超限转 D 冻结）；
    - C 平台修复 / D 适配人工：冻结保留，不自动重试、不阻塞其它项，返回精确到
      商品ID/子账号/计划ID/视频ID/动作的待人工清单（action_list / frozen_items）；
    - 无可自愈项且全冻结时快速返回（不触发下载/回传）；
    - 成功终态（uploaded/verified/skipped_already_present）幂等跳过不动。
    """
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    running_job = _get_job(task_id)
    if running_job and running_job.get("running"):
        raise HTTPException(409, "任务进行中，请等待当前任务完成后再重跑异常项")
    try:
        _repair_video_paths(task_id)
    except Exception:  # noqa: BLE001
        pass
    try:
        storage.reset_running_upload_targets(task_id)
    except Exception:  # noqa: BLE001
        pass

    flows = _build_product_flows(task_id)
    # 回传异常明细要在重置前采集，才能准确给出商品ID/子账号/视频ID/原因
    issue_products = _collect_upload_issues_by_product(flows)
    pid_meta: Dict[str, dict] = {}
    for p in flows.get("products") or []:
        pid = str(p.get("product_id") or "")
        if pid:
            pid_meta.setdefault(pid, {
                "product_name": str(p.get("product_name") or pid),
            })
    entries = _diagnose_upload_issues(task_id, flows)

    reset_targets = 0
    reset_materials = 0
    redownload_groups: Dict[Tuple[str, str], List[dict]] = {}
    for e in entries:
        pid = str(e.get("product_id") or "")
        vid = str(e.get("video_id") or "")
        itype = str(e.get("issue_type") or "")
        action = str(e.get("issue_action") or "")
        if itype == issue_rules.ISSUE_A and action == issue_rules.ACTION_REDOWNLOAD:
            redownload_groups.setdefault((pid, vid), []).append(e)
            continue
        if itype == issue_rules.ISSUE_B:
            # B 临时失败：自动重试（累计 retry_count，超过上限在分类阶段已转 D 冻结）
            if int(e.get("target_id") or 0):
                new_rc = int(e.get("retry_count") or 0) + 1
                if storage.reset_target_auto_retry(int(e["target_id"]), new_rc):
                    reset_targets += 1
                    e["retry_count"] = new_rc
            if e.get("source") == "target" and e.get("ad_id"):
                reset_materials += int(storage.reset_upload_materials_for_issue(
                    task_id, pid, vid,
                    str(e.get("advertiser_id") or ""), str(e.get("ad_id") or ""),
                    match_scope=True,
                ) or 0)
            else:
                reset_materials += int(storage.reset_upload_materials_for_issue(
                    task_id, pid, vid) or 0)
            e["frozen"] = False
            continue
        # C/D 或超限项：冻结，不自动重试、不阻塞
        e["frozen"] = True
        if int(e.get("target_id") or 0):
            try:
                storage.freeze_upload_target(
                    int(e["target_id"]), itype, str(e.get("issue_code") or ""),
                    action or issue_rules.ACTION_MANUAL,
                    str(e.get("frozen_reason") or ""),
                )
            except Exception:  # noqa: BLE001
                pass

    backup_root = config.DATA_DIR / "corrupt_backup" / str(task_id)
    prep = _prepare_redownload_groups(task_id, redownload_groups, backup_root)
    removed = int(prep["removed"])
    reset_materials += int(prep["reset_materials"])
    reset_targets += int(prep["deleted_targets"])
    corrupt_videos: List[dict] = list(prep["corrupt_videos"])
    redownload_pids = set(prep["redownload_pids"])
    moved_files: List[str] = list(prep["moved_files"])
    corrupt_products = _reset_downloads_for_redownload(
        task_id, redownload_pids, pid_meta, corrupt_videos,
        "异常重跑：已移除损坏/缺失源视频，等待重新下载缺失视频",
    )

    # 汇总：异常分组计数 + 按动作聚合清单（含待人工冻结明细）
    issue_type_counts: Dict[str, int] = {}
    action_items: List[dict] = []
    frozen_items: List[dict] = []
    for e in entries:
        itype = str(e.get("issue_type") or "")
        issue_type_counts[itype or "未分类"] = issue_type_counts.get(itype or "未分类", 0) + 1
        is_frozen = bool(e.get("frozen"))
        item = {
            "product_id": str(e.get("product_id") or ""),
            "product_name": str(e.get("product_name") or ""),
            "advertiser_id": str(e.get("advertiser_id") or ""),
            "advertiser_name": str(e.get("advertiser_name") or ""),
            "ad_id": str(e.get("ad_id") or ""),
            "ad_name": str(e.get("ad_name") or ""),
            "video_id": str(e.get("video_id") or ""),
            "issue_type": itype,
            "issue_code": str(e.get("issue_code") or ""),
            "action": str(e.get("issue_action") or issue_rules.ACTION_MANUAL),
            "action_text": str(e.get("issue_action_text") or ""),
            "group": issue_rules.GROUP_MANUAL if is_frozen else issue_rules.GROUP_SELF_HEAL,
            "frozen": is_frozen,
            "frozen_reason": str(e.get("frozen_reason") or ""),
            "retry_count": int(e.get("retry_count") or 0),
            "error": str(e.get("error") or ""),
        }
        action_items.append(item)
        if is_frozen:
            frozen_items.append(item)
    action_list = issue_rules.build_action_list(action_items)
    frozen_count = len(frozen_items)
    self_heal_count = max(0, len(entries) - frozen_count)
    auto_fixable_count = reset_targets + len(redownload_groups)

    if auto_fixable_count or removed:
        parts: List[str] = []
        if removed:
            cp_txt = "、".join(
                f"商品 {cp['product_id']}（移除 {len(cp['removed_video_ids'])} 支："
                f"{'/'.join(cp['removed_video_ids'])}，待补下 {cp['missing_videos']} 支）"
                for cp in corrupt_products
            )
            parts.append(f"移除损坏/缺失源视频 {removed} 支：{cp_txt}，需补跑下载缺失视频")
        if reset_targets:
            parts.append(f"重置异常回传目标 {reset_targets} 项（可自愈项 {self_heal_count} 条）")
        if frozen_count:
            parts.append(f"待人工冻结 {frozen_count} 项（不重复重试，请按待人工清单处理后解除冻结）")
        summary = "异常自愈重跑已准备：" + "；".join(parts)
        try:
            storage.update_task(task_id, status="partial", message=summary)
        except Exception:  # noqa: BLE001
            pass
    elif frozen_count:
        summary = (f"没有可自愈项：待人工处理(冻结) {frozen_count} 项，已冻结不重复重试；"
                   f"请按待人工清单处理后点「解除冻结并重试」")
    else:
        summary = "没有发现可重跑的异常项"
    _LOG.info(
        "[异常重跑准备] task=%s corrupt_removed=%d reset_targets=%d reset_materials=%d "
        "issue_type_counts=%s self_heal=%d frozen=%d action_list=%s redownload_pids=%s "
        "corrupt_products=%s issue_products=%s",
        task_id, removed, reset_targets, reset_materials,
        json.dumps(issue_type_counts, ensure_ascii=False),
        self_heal_count, frozen_count,
        json.dumps([
            {"action": a["action"], "group": a["group"], "count": a["count"],
             "targets": a["targets"][:10]}
            for a in action_list
        ], ensure_ascii=False)[:2500],
        sorted(redownload_pids),
        json.dumps(corrupt_products, ensure_ascii=False)[:1500],
        json.dumps(issue_products, ensure_ascii=False)[:2000],
    )
    return {
        "ok": True,
        "task_id": task_id,
        "reset_uploads": reset_targets,
        "reset_materials": reset_materials,
        "corrupt_videos_removed": removed,
        "corrupt_videos": corrupt_videos,
        "corrupt_products": corrupt_products,
        "issue_products": issue_products,
        "redownload_pids": sorted(redownload_pids),
        "redownload_required": bool(redownload_pids),
        "moved_files": moved_files,
        "auto_fixable_count": auto_fixable_count,
        "self_heal_count": self_heal_count,
        "frozen_count": frozen_count,
        "issue_type_counts": issue_type_counts,
        "action_list": action_list,
        "frozen_items": frozen_items,
        "summary": summary,
    }


class UnfreezeIssuesBody(BaseModel):
    items: Optional[List[dict]] = None  # 每项可含 product_id/advertiser_id/ad_id/video_id；为空=全部冻结项
    product_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    ad_id: Optional[str] = None
    video_id: Optional[str] = None


@app.post("/api/tasks/{task_id}/upload-issues/unfreeze")
def api_unfreeze_upload_issues(task_id: str, body: Optional[UnfreezeIssuesBody] = None):
    """人工「解除冻结并重试」：把冻结的 C/D 项解除冻结并恢复待回传。

    - 可按 items / 单字段过滤；为空则解除该任务全部冻结项；
    - 坏片/缺失视频重下超限被冻结的项目：清空该视频重试台账并按人工确认再走一次补跑下载准备；
    - 其余冻结项：恢复目标为 pending、清理对应素材状态，等待重跑回传（不重新取数）。
    """
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    running_job = _get_job(task_id)
    if running_job and running_job.get("running"):
        raise HTTPException(409, "任务进行中，请等待当前任务完成后再解除冻结")
    filters: List[dict] = []
    if body is not None:
        if body.items:
            filters = [x for x in body.items if isinstance(x, dict)]
        elif body.product_id or body.advertiser_id or body.ad_id or body.video_id:
            filters = [{
                "product_id": body.product_id or "",
                "advertiser_id": body.advertiser_id or "",
                "ad_id": body.ad_id or "",
                "video_id": body.video_id or "",
            }]
    try:
        _repair_video_paths(task_id)
    except Exception:  # noqa: BLE001
        pass
    unfrozen_rows = storage.unfreeze_upload_targets(task_id, filters or None)
    reset_materials = 0
    redownload_groups: Dict[Tuple[str, str], List[dict]] = {}
    for r in unfrozen_rows:
        pid = str(r.get("product_id") or "")
        vid = str(r.get("video_id") or "")
        adv = str(r.get("advertiser_id") or "")
        ad_id = str(r.get("ad_id") or "")
        code = str(r.get("issue_code") or "")
        try:
            storage.clear_issue_retries(task_id, pid, vid, "redownload")
        except Exception:  # noqa: BLE001
            pass
        if code in ("D_CORRUPT_REPEAT", "D_FILE_MISSING_REPEAT"):
            redownload_groups.setdefault((pid, vid), []).append({
                "product_id": pid, "video_id": vid,
                "advertiser_id": adv, "advertiser_name": str(r.get("advertiser_name") or ""),
                "error": str(r.get("error") or ""), "issue_code": code,
                "product_name": pid,
            })
            continue
        if not ad_id:
            # 无计划占位行已删除，素材记录一并清零等待重新展开目标
            reset_materials += int(storage.reset_upload_materials_for_issue(task_id, pid, vid) or 0)
        else:
            reset_materials += int(storage.reset_upload_materials_for_issue(
                task_id, pid, vid, adv, ad_id, match_scope=True) or 0)
    backup_root = config.DATA_DIR / "corrupt_backup" / str(task_id)
    prep = _prepare_redownload_groups(
        task_id, redownload_groups, backup_root, reason_prefix="解除冻结重跑")
    removed = int(prep["removed"])
    reset_materials += int(prep["reset_materials"])
    corrupt_videos = list(prep["corrupt_videos"])
    redownload_pids = set(prep["redownload_pids"])
    pid_meta = {str(p.get("product_id") or ""): {"product_name": str(p.get("product_name") or "")}
                for p in (_build_product_flows(task_id).get("products") or [])}
    corrupt_products = _reset_downloads_for_redownload(
        task_id, redownload_pids, pid_meta, corrupt_videos,
        "解除冻结重跑：已移除损坏/缺失源视频，等待重新下载缺失视频",
    )
    unfrozen_items = [{
        "product_id": str(r.get("product_id") or ""),
        "advertiser_id": str(r.get("advertiser_id") or ""),
        "ad_id": str(r.get("ad_id") or ""),
        "video_id": str(r.get("video_id") or ""),
        "issue_type": str(r.get("issue_type") or ""),
        "issue_code": str(r.get("issue_code") or ""),
        "frozen_reason": str(r.get("frozen_reason") or ""),
    } for r in unfrozen_rows]
    if unfrozen_rows:
        summary = (f"已解除冻结 {len(unfrozen_rows)} 项并重置为待处理"
                   + (f"；移除损坏/缺失源视频 {removed} 支，需补跑下载" if removed else ""))
        try:
            storage.update_task(task_id, status="partial", message=summary)
        except Exception:  # noqa: BLE001
            pass
    else:
        summary = "没有需要解除冻结的异常项"
    _LOG.info(
        "[解除冻结重试] task=%s unfrozen=%d redownload_removed=%d redownload_pids=%s reset_materials=%d items=%s",
        task_id, len(unfrozen_rows), removed, sorted(redownload_pids), reset_materials,
        json.dumps(unfrozen_items, ensure_ascii=False)[:2000],
    )
    return {
        "ok": True,
        "task_id": task_id,
        "unfrozen_targets": len(unfrozen_rows),
        "unfrozen_items": unfrozen_items,
        "reset_materials": reset_materials,
        "corrupt_videos_removed": removed,
        "corrupt_videos": corrupt_videos,
        "corrupt_products": corrupt_products,
        "redownload_pids": sorted(redownload_pids),
        "redownload_required": bool(redownload_pids),
        "summary": summary,
    }


class RecheckPlansBody(BaseModel):
    items: Optional[List[dict]] = None  # 每项可含 product_id/advertiser_id/ad_id/video_id
    product_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    ad_id: Optional[str] = None
    video_id: Optional[str] = None
    # 由一键补跑串联调用时置 True：复查完保留（本次启动的）Chrome 给后续补跑流程复用，避免关闭后马上又拉起
    keep_chrome: bool = False


class DismissIssuesBody(BaseModel):
    items: Optional[List[dict]] = None  # 每项可含 product_id/advertiser_id/ad_id/video_id
    issue_codes: Optional[List[str]] = None  # 为空/未传时默认归档计划不可用类
    product_id: Optional[str] = None
    advertiser_id: Optional[str] = None
    ad_id: Optional[str] = None
    video_id: Optional[str] = None


def _issue_filter_rows(rows: List[dict], filters: List[dict]) -> List[dict]:
    """按 items/单字段过滤器筛选目标行（空字段通配）。"""
    if not filters:
        return list(rows)
    out: List[dict] = []
    for r in rows:
        for f in filters:
            if not isinstance(f, dict):
                continue
            ok = True
            for key in ("product_id", "advertiser_id", "ad_id", "video_id"):
                v = str(f.get(key) or "")
                if v and str(r.get(key) or "") != v:
                    ok = False
                    break
            if ok:
                out.append(r)
                break
    return out


@app.post("/api/tasks/{task_id}/upload-issues/recheck-plans")
def api_recheck_plan_issues(task_id: str, body: Optional[RecheckPlansBody] = None):
    """复查冻结计划状态：同一计划只检查一次，恢复可用的计划批量解冻并重置待回传。

    - 仅复查已冻结的计划不可用类（C_PLAN_UNAVAILABLE / C_PLAN_NOT_FOUND / C_NO_PERMISSION）；
    - 同 (子账号, 计划) 的多个商品/视频合并为一次页面检索；
    - 已恢复可用 → 解除冻结 + 重置素材失败状态，等待回传补跑；
    - 已暂停/已删除/已停止全域投放 → 整计划标记已跳过（不计失败，前端可见）；
    - 仍不可用/无法确认 → 保持冻结不重试。
    """
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    running_job = _get_job(task_id)
    if running_job and running_job.get("running"):
        raise HTTPException(409, "任务进行中，请等待当前任务完成后再复查计划状态")
    filters: List[dict] = []
    if body is not None:
        if body.items:
            filters = [x for x in body.items if isinstance(x, dict)]
        elif body.product_id or body.advertiser_id or body.ad_id or body.video_id:
            filters = [{
                "product_id": body.product_id or "",
                "advertiser_id": body.advertiser_id or "",
                "ad_id": body.ad_id or "",
                "video_id": body.video_id or "",
            }]
    rows = storage.list_upload_targets(task_id)
    candidates = [
        r for r in rows
        if int(r.get("frozen_at") or 0) > 0
        and int(r.get("ignored_at") or 0) <= 0
        and str(r.get("issue_code") or "") in issue_rules.PLAN_FROZEN_CODES
        and str(r.get("ad_id") or "")
    ]
    candidates = _issue_filter_rows(candidates, filters)
    # 同一计划（子账号×计划）只检查一次，命中后整计划冻结目标一起解冻
    groups: Dict[Tuple[str, str], List[dict]] = {}
    for r in candidates:
        key = (str(r.get("advertiser_id") or ""), str(r.get("ad_id") or ""))
        groups.setdefault(key, []).append(r)
    if not groups:
        return {
            "ok": True, "task_id": task_id, "checked_plans": 0, "recovered_plans": [],
            "recovered_targets": 0, "recovered_items": [], "still_frozen": [],
            "skipped_plans": [], "skipped_targets": 0, "skipped_items": [],
            "reset_materials": 0,
            "summary": "没有需要复查的计划冻结项",
        }
    was_running = False
    try:
        from .browser.session_factory import port_alive
        was_running = bool(port_alive())
    except Exception:  # noqa: BLE001
        was_running = False
    acct = ""
    try:
        acct, _note = _resolve_upload_account(None)
    except Exception:  # noqa: BLE001
        acct = ""
    try:
        session = _get_session(acct or None)
    except Exception as e:  # noqa: BLE001
        session = None
        _LOG.warning("[复查计划状态] 无法取得千川会话 task=%s: %s", task_id, str(e)[:160])
    if session is None:
        return {
            "ok": False, "task_id": task_id, "checked_plans": 0, "recovered_plans": [],
            "recovered_targets": 0, "recovered_items": [], "still_frozen": [],
            "skipped_plans": [], "skipped_targets": 0, "skipped_items": [],
            "reset_materials": 0,
            "summary": "无法连接已登录千川的浏览器，未复查计划状态（冻结项保留）",
        }
    from .workers_py import upload_plan as upload_plan_mod
    tab = None
    try:
        tab = session.new_tab() if hasattr(session, "new_tab") else session.page.new_tab()
    except Exception:  # noqa: BLE001
        tab = None
    checked_plans = 0
    recovered_plan_rows: List[dict] = []
    recovered_plans: List[dict] = []
    skipped_plan_rows: List[dict] = []
    skipped_plans: List[dict] = []
    still_frozen: List[dict] = []
    try:
        for (adv, ad_id), grp in groups.items():
            checked_plans += 1
            try:
                st = upload_plan_mod.check_plan_status(
                    session, adv, ad_id, tab=tab, task_id=task_id)
            except Exception as e:  # noqa: BLE001
                st = {"status": "error", "message": f"{type(e).__name__}: {str(e)[:160]}"}
            status = str((st or {}).get("status") or "error")
            # auth_expired：页面提示全域投放授权已失效，上传会自动跳过并按正常结束 → 同样解冻
            if status in ("available", "auth_expired"):
                recovered_plan_rows.extend(grp)
                recovered_plans.append({
                    "advertiser_id": adv, "ad_id": ad_id, "targets": len(grp),
                    "message": str((st or {}).get("message") or ""),
                })
            elif status in ("paused", "deleted", "stopped"):
                # 计划已暂停/已删除/已停止全域投放：标记已跳过，不计失败也不需人工处理
                skipped_plan_rows.extend(grp)
                skipped_plans.append({
                    "advertiser_id": adv, "ad_id": ad_id, "status": status,
                    "targets": len(grp), "message": str((st or {}).get("message") or ""),
                })
            else:
                still_frozen.append({
                    "advertiser_id": adv, "ad_id": ad_id, "status": status,
                    "targets": len(grp), "message": str((st or {}).get("message") or ""),
                })
    finally:
        if tab is not None:
            try:
                tab.close()
            except Exception:  # noqa: BLE001
                pass
    # 计划探测完成：若本次复查拉起了 Chrome 且不是给后续补跑流程复用，则关闭避免残留窗口
    if not was_running and not bool(getattr(body, "keep_chrome", False)):
        _close_chrome_after_probe("recheck_plans")
    unfrozen: List[dict] = []
    reset_materials = 0
    if recovered_plan_rows:
        try:
            unf_filters = [{
                "product_id": str(r.get("product_id") or ""),
                "advertiser_id": str(r.get("advertiser_id") or ""),
                "ad_id": str(r.get("ad_id") or ""),
                "video_id": str(r.get("video_id") or ""),
            } for r in recovered_plan_rows]
            unfrozen = storage.unfreeze_upload_targets(task_id, unf_filters)
        except Exception as e:  # noqa: BLE001
            _LOG.warning("[复查计划状态] 解冻失败 task=%s: %s", task_id, str(e)[:160])
            unfrozen = []
        for r in unfrozen:
            pid = str(r.get("product_id") or "")
            vid = str(r.get("video_id") or "")
            adv = str(r.get("advertiser_id") or "")
            ad_id = str(r.get("ad_id") or "")
            try:
                reset_materials += int(storage.reset_upload_materials_for_issue(
                    task_id, pid, vid, adv, ad_id, match_scope=bool(ad_id),
                    message="复查计划状态：计划已恢复可用，已解冻等待重试",
                ) or 0)
            except Exception:  # noqa: BLE001
                pass
    recovered_targets = len(unfrozen)
    # 已暂停/已删除/已停止全域投放的计划：整计划标记已跳过（不计失败），并同步素材记录为已跳过
    skipped_rows: List[dict] = []
    skip_message = "计划已暂停/已删除/已停止全域投放，已跳过（不计失败）"
    if skipped_plan_rows:
        try:
            skip_filters = [{
                "product_id": str(r.get("product_id") or ""),
                "advertiser_id": str(r.get("advertiser_id") or ""),
                "ad_id": str(r.get("ad_id") or ""),
                "video_id": str(r.get("video_id") or ""),
            } for r in skipped_plan_rows]
            skipped_rows = storage.skip_upload_targets(task_id, skip_filters, message=skip_message)
        except Exception as e:  # noqa: BLE001
            _LOG.warning("[复查计划状态] 标记计划跳过失败 task=%s: %s", task_id, str(e)[:160])
            skipped_rows = []
        for r in skipped_rows:
            fp = str(r.get("file_path") or "")
            try:
                storage.record_uploaded_material(
                    task_id, str(r.get("product_id") or ""), fp,
                    name=os.path.basename(fp), video_id=str(r.get("video_id") or ""),
                    advertiser_id=str(r.get("advertiser_id") or ""),
                    status="skipped_already_present", message=skip_message,
                    ad_id=str(r.get("ad_id") or ""), target_kind="plan_creative",
                )
            except Exception:  # noqa: BLE001
                pass
    skipped_targets = len(skipped_rows)
    skip_seg = (f"跳过 {len(skipped_plans)} 个已暂停/已停止计划"
                f"（{skipped_targets} 条视频，不计失败）") if skipped_plans else ""
    if recovered_targets:
        summary = (f"已复查 {checked_plans} 个计划：{len(recovered_plans)} 个已恢复可用，"
                   f"解冻 {recovered_targets} 条视频等待重试")
        if skip_seg:
            summary += f"；{skip_seg}"
        if still_frozen:
            summary += f"；仍有 {len(still_frozen)} 个计划不可用/无法确认（保持冻结）"
        try:
            storage.update_task(task_id, status="partial", message=summary)
        except Exception:  # noqa: BLE001
            pass
    elif recovered_plans or skip_seg:
        segs: List[str] = []
        if recovered_plans:
            segs.append(f"{len(recovered_plans)} 个已恢复可用"
                        + ("" if recovered_targets else "，但没有匹配到可解冻的冻结目标"))
        if skip_seg:
            segs.append(skip_seg)
        summary = f"已复查 {checked_plans} 个计划：" + "；".join(segs)
        if still_frozen:
            summary += f"；仍有 {len(still_frozen)} 个计划不可用/无法确认（保持冻结）"
        if skip_seg:
            try:
                storage.update_task(task_id, status="partial", message=summary)
            except Exception:  # noqa: BLE001
                pass
    else:
        summary = f"已复查 {checked_plans} 个计划：均仍不可用/无法确认，冻结项保留"
    _LOG.info(
        "[复查计划状态] task=%s checked=%d recovered_plans=%d unfrozen=%d "
        "skipped_plans=%d skipped_targets=%d still=%d reset_materials=%d",
        task_id, checked_plans, len(recovered_plans), recovered_targets,
        len(skipped_plans), skipped_targets, len(still_frozen), reset_materials,
    )
    return {
        "ok": True,
        "task_id": task_id,
        "checked_plans": checked_plans,
        "recovered_plans": recovered_plans,
        "recovered_targets": recovered_targets,
        "recovered_items": [{
            "product_id": str(r.get("product_id") or ""),
            "advertiser_id": str(r.get("advertiser_id") or ""),
            "ad_id": str(r.get("ad_id") or ""),
            "video_id": str(r.get("video_id") or ""),
        } for r in unfrozen],
        "skipped_plans": skipped_plans,
        "skipped_targets": skipped_targets,
        "skipped_items": [{
            "product_id": str(r.get("product_id") or ""),
            "advertiser_id": str(r.get("advertiser_id") or ""),
            "ad_id": str(r.get("ad_id") or ""),
            "video_id": str(r.get("video_id") or ""),
        } for r in skipped_rows],
        "still_frozen": still_frozen,
        "reset_materials": reset_materials,
        "summary": summary,
    }


@app.post("/api/tasks/{task_id}/upload-issues/dismiss")
def api_dismiss_upload_issues(task_id: str, body: Optional[DismissIssuesBody] = None):
    """忽略/归档冻结项（默认归档已删除/已暂停/搜不到计划的 C 类冻结项）。

    - 保留目标记录（ignored_at 标记）用于审计，不再出现在异常/待处理/诊断清单；
    - 对应失败素材状态重置为 empty，商品流程不再显示失败；
    - 可按 items/单字段过滤或指定 issue_codes；默认只归档计划不可用类。
    """
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    running_job = _get_job(task_id)
    if running_job and running_job.get("running"):
        raise HTTPException(409, "任务进行中，请等待当前任务完成后再归档")
    filters: List[dict] = []
    if body is not None:
        if body.items:
            filters = [x for x in body.items if isinstance(x, dict)]
        elif body.product_id or body.advertiser_id or body.ad_id or body.video_id:
            filters = [{
                "product_id": body.product_id or "",
                "advertiser_id": body.advertiser_id or "",
                "ad_id": body.ad_id or "",
                "video_id": body.video_id or "",
            }]
    if body is not None and body.issue_codes is not None:
        codes = [str(x) for x in body.issue_codes if str(x or "").strip()] or None
    elif filters:
        codes = None  # 精确指定 items 时按项归档，不限分类
    else:
        # 默认归档已删除计划/搜不到计划行（含已暂停/已删除占位计划）
        codes = ["C_PLAN_UNAVAILABLE", "C_PLAN_NOT_FOUND"]
    rows = storage.dismiss_upload_targets(task_id, filters or None, codes)
    reset_materials = 0
    for r in rows:
        pid = str(r.get("product_id") or "")
        vid = str(r.get("video_id") or "")
        adv = str(r.get("advertiser_id") or "")
        ad_id = str(r.get("ad_id") or "")
        try:
            reset_materials += int(storage.reset_upload_materials_for_issue(
                task_id, pid, vid, adv, ad_id, match_scope=bool(ad_id),
                message="已忽略/归档：计划不可用（已删除/已暂停/搜不到），不再提示",
            ) or 0)
        except Exception:  # noqa: BLE001
            pass
    dismissed_items = [{
        "product_id": str(r.get("product_id") or ""),
        "advertiser_id": str(r.get("advertiser_id") or ""),
        "ad_id": str(r.get("ad_id") or ""),
        "video_id": str(r.get("video_id") or ""),
        "issue_type": str(r.get("issue_type") or ""),
        "issue_code": str(r.get("issue_code") or ""),
    } for r in rows]
    if rows:
        summary = f"已忽略/归档冻结项 {len(rows)} 条（不再出现在异常清单与待处理提示）"
        try:
            storage.update_task(task_id, status="partial", message=summary)
        except Exception:  # noqa: BLE001
            pass
    else:
        summary = "没有需要忽略/归档的冻结项"
    _LOG.info("[忽略/归档冻结项] task=%s dismissed=%d reset_materials=%d codes=%s",
              task_id, len(rows), reset_materials, codes or "按items")
    return {
        "ok": True,
        "task_id": task_id,
        "dismissed_targets": len(rows),
        "dismissed_items": dismissed_items,
        "reset_materials": reset_materials,
        "summary": summary,
    }


@app.post("/api/tasks/{task_id}/auto-rerun")
def api_auto_rerun_issues(task_id: str, account: str = ""):
    """一键补跑（全自动整合）：A/B 自愈 + 自动复查/归档冻结计划 + D 类自动解冻重试。

    前端只需点一次：本接口完成全部库内准备，返回是否需要补下载；
    随后前端自动串联「补跑下载（如需）→ 补跑回传」，不再需要逐项人工操作。
      - A 文件类/B 临时失败：同 rerun-issues（坏片移出补下、临时失败重置重试）；
      - C 计划冻结：按（子账号×计划）自动复查一次，恢复可用的解冻重试，
        仍不可用/已删除的自动归档，不再堆在界面上等人工处理；
      - D 其它冻结（页面入口/重试超限/坏片重下超限等）：自动解除冻结再重试一次；
      - 已成功/已忽略项保持不动。
    """
    task_row_ar = storage.get_task(task_id)
    if not task_row_ar:
        raise HTTPException(404, "task not found")
    # 一键补跑由前端传入当前选中的巨量主账号：旧任务缺失主账号时补齐落库
    if str(account or "").strip() and not str(task_row_ar.get("account") or "").strip():
        try:
            storage.update_task(task_id, account=str(account).strip())
        except Exception:  # noqa: BLE001
            pass
    running_job = _get_job(task_id)
    if running_job and running_job.get("running"):
        raise HTTPException(409, "任务进行中，请等待当前任务完成后再一键补跑")
    # 记录补跑前 Chrome 是否已在运行：用户原有 Chrome 任何情况下都不自动关闭
    try:
        from .browser.session_factory import port_alive as _port_alive
        chrome_was_running = bool(_port_alive())
    except Exception:  # noqa: BLE001
        chrome_was_running = True  # 无法判断时按“已有 Chrome”保守处理，绝不自动关闭
    # 1) A/B 自愈 + 损坏视频补下准备（C/D 在此先被标记冻结）
    base = api_rerun_issues(task_id)

    # 2) C 计划冻结：整计划自动复查，恢复的由 recheck 解冻；仍不可用自动归档
    recheck: Optional[dict] = None
    dismissed_targets = 0
    try:
        rows_now = storage.list_upload_targets(task_id)
        has_plan_frozen = any(
            int(r.get("frozen_at") or 0) > 0
            and int(r.get("ignored_at") or 0) <= 0
            and str(r.get("issue_code") or "") in issue_rules.PLAN_FROZEN_CODES
            for r in rows_now
        )
        if has_plan_frozen:
            # keep_chrome=True：若本次复查拉起 Chrome，先保留给前端随后的补跑下载/回传复用
            recheck = api_recheck_plan_issues(task_id, RecheckPlansBody(keep_chrome=True))
            if recheck.get("ok"):
                # 复查后仍冻结的计划项=仍不可用/已删除，自动归档，避免反复出现在需要处理里
                dr = api_dismiss_upload_issues(
                    task_id, DismissIssuesBody(issue_codes=list(issue_rules.PLAN_FROZEN_CODES)))
                dismissed_targets = int(dr.get("dismissed_targets") or 0)
    except Exception as e:  # noqa: BLE001
        recheck = {"ok": False, "summary": f"自动复查计划失败：{str(e).splitlines()[0][:160]}"}
        _LOG.warning("[一键补跑] 自动复查计划失败 task=%s: %s", task_id, str(e)[:200])

    # 3) D 类（非计划不可用）冻结项：自动解除冻结并重试一次（坏片重下超限会重新走补下载准备）
    unfreeze_res: Optional[dict] = None
    try:
        d_rows = []
        for r in storage.list_upload_targets(task_id):
            if int(r.get("frozen_at") or 0) <= 0 or int(r.get("ignored_at") or 0) > 0:
                continue
            code = str(r.get("issue_code") or "")
            if code in issue_rules.PLAN_FROZEN_CODES:
                continue
            d_rows.append(r)
        if d_rows:
            items = [{
                "product_id": str(r.get("product_id") or ""),
                "advertiser_id": str(r.get("advertiser_id") or ""),
                "ad_id": str(r.get("ad_id") or ""),
                "video_id": str(r.get("video_id") or ""),
            } for r in d_rows]
            unfreeze_res = api_unfreeze_upload_issues(
                task_id, UnfreezeIssuesBody(items=items))
    except Exception as e:  # noqa: BLE001
        _LOG.warning("[一键补跑] 自动解除 D 类冻结失败 task=%s: %s", task_id, str(e)[:200])

    reset_uploads = int(base.get("reset_uploads") or 0)
    unfrozen_targets = int((unfreeze_res or {}).get("unfrozen_targets") or 0)
    removed_base = int(base.get("corrupt_videos_removed") or 0)
    removed_unf = int((unfreeze_res or {}).get("corrupt_videos_removed") or 0)
    removed = removed_base + removed_unf
    redownload_pids = sorted(set(base.get("redownload_pids") or [])
                             | set((unfreeze_res or {}).get("redownload_pids") or []))
    redownload_required = bool(redownload_pids)
    corrupt_products = list(base.get("corrupt_products") or []) + list(
        (unfreeze_res or {}).get("corrupt_products") or [])

    parts: List[str] = []
    if reset_uploads:
        parts.append(f"自愈重置回传 {reset_uploads} 项")
    if removed:
        parts.append(f"移除损坏/缺失源视频 {removed} 支并补下载")
    if recheck is not None:
        if recheck.get("ok"):
            rec_plans = len(recheck.get("recovered_plans") or [])
            rec_targets = int(recheck.get("recovered_targets") or 0)
            skip_plans = len(recheck.get("skipped_plans") or [])
            skip_targets = int(recheck.get("skipped_targets") or 0)
            seg = (f"复查 {int(recheck.get('checked_plans') or 0)} 个冻结计划："
                   f"恢复 {rec_plans} 个、解冻重试 {rec_targets} 项")
            if skip_plans:
                seg += f"、跳过已暂停/已停止计划 {skip_plans} 个（{skip_targets} 项不计失败）"
            if dismissed_targets:
                seg += f"、自动归档不可用计划 {dismissed_targets} 项"
            parts.append(seg)
        else:
            parts.append(str(recheck.get("summary") or "计划复查未完成"))
    if unfrozen_targets:
        parts.append(f"解除冻结并重试 {unfrozen_targets} 项")
    summary = "一键补跑已自动准备：" + "；".join(parts) if parts else "没有发现需要补跑的异常项"
    # 是否有后续补跑工作（与前端 hasRetryWork 对齐）：有则保留 Chrome 给串联的补跑/回传复用；
    # 没有且 Chrome 是本次补跑/复查拉起时，关闭浏览器避免残留（用户原有 Chrome 始终保留）。
    try:
        _ts_after = storage.upload_targets_summary(task_id)
        _pending_after = sum(int(_ts_after.get(k) or 0)
                             for k in ("pending", "running", "failed"))
    except Exception:  # noqa: BLE001
        _pending_after = 0
    _recovered_targets = int((recheck or {}).get("recovered_targets") or 0)
    _has_followup = bool(removed or reset_uploads or unfrozen_targets
                         or _recovered_targets or _pending_after)
    if not chrome_was_running and not _has_followup:
        _close_chrome_after_probe("auto_rerun")
    try:
        storage.update_task(task_id, status="partial", message=summary)
    except Exception:  # noqa: BLE001
        pass
    _LOG.info(
        "[一键补跑] task=%s reset_uploads=%d unfrozen=%d dismissed=%d removed=%d "
        "redownload_pids=%s recheck=%s unfreeze_summary=%s summary=%s",
        task_id, reset_uploads, unfrozen_targets, dismissed_targets, removed,
        redownload_pids,
        json.dumps({k: v for k, v in (recheck or {}).items() if k in (
            "ok", "checked_plans", "recovered_targets", "skipped_targets", "summary")},
            ensure_ascii=False),
        str((unfreeze_res or {}).get("summary") or "")[:200],
        summary,
    )
    return {
        "ok": True,
        "task_id": task_id,
        "reset_uploads": reset_uploads,
        "reset_materials": int(base.get("reset_materials") or 0)
        + int((unfreeze_res or {}).get("reset_materials") or 0),
        "corrupt_videos_removed": removed,
        "corrupt_products": corrupt_products,
        "redownload_pids": redownload_pids,
        "redownload_required": redownload_required,
        "recheck_plans": recheck or {},
        "dismissed_targets": dismissed_targets,
        "unfrozen_targets": unfrozen_targets,
        "frozen_count": int(base.get("frozen_count") or 0),
        "self_heal_count": int(base.get("self_heal_count") or 0),
        "summary": summary,
    }


@app.get("/api/tasks/{task_id}/videos")
def api_videos(task_id: str):
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    return {"videos": storage.list_videos(task_id)}


@app.get("/api/tasks/{task_id}/videos/{video_id}/file")
def api_video_file(task_id: str, video_id: str):
    """下载落盘的视频文件（供前端播放/另存）。"""
    for v in storage.list_videos(task_id):
        if v["video_id"] == video_id:
            fp = v.get("file_path", "")
            if fp and os.path.exists(fp):
                return FileResponse(fp, media_type="video/mp4", filename=f"{video_id}.mp4")
            raise HTTPException(404, "视频文件不存在")
    raise HTTPException(404, "视频不存在")


# ---------------- 全局视频库（不按任务组织，便于统一预览/删除） ----------------

_VIDEO_FS_LOCK = threading.RLock()


def _repair_video_paths(task_id: str) -> int:
    # 多个前端轮询接口（任务详情/商品流程/视频库）会并发调用修复与补录，
    # 串行化读写 videos/downloads，避免读改写交错导致视频条数来回变化
    with _VIDEO_FS_LOCK:
        return _repair_video_paths_locked(task_id)


def _repair_video_paths_locked(task_id: str) -> int:
    """修复下载根目录迁移后失效的 videos.file_path，并清理重复的失效行。

    历史记录里的绝对路径可能指向已不存在的旧目录（例如视频存储从 C 盘移到 D 盘），
    但同名文件实际在任务当前目录 / 默认目录 / 同任务其它有效记录下：
      1) 找得到同名文件 → 回写新的 file_path；
      2) 同一（商品, 文件名）已有一条有效记录 → 当前失效行是补录产生的重复行，直接删除；
      3) 找不到文件且无有效重复行 → 保留（确实是缺文件，由后续补跑下载处理）。
    """
    try:
        rows = storage.list_videos(task_id)
    except Exception:  # noqa: BLE001
        return 0
    if not rows:
        return 0
    try:
        out_dir = _task_out_dir(task_id)
    except Exception:  # noqa: BLE001
        out_dir = None
    fallback_dir = config.FILES_DIR / str(task_id)
    valid_by_key: Dict[Tuple[str, str], str] = {}
    valid_ids: Dict[Tuple[str, str], int] = {}
    # 从本任务已有有效路径反推可能的下载根（<root>/<task_id>/<pid>/<file>），
    # 兼容用户多次改保存目录或直接搬盘的情况
    extra_roots: List[Path] = []
    tid_seg = str(task_id)
    for v in rows:
        fp = str(v.get("file_path") or "")
        if not fp or not os.path.exists(fp):
            continue
        key = (str(v.get("product_id") or ""), os.path.normcase(os.path.basename(fp)))
        valid_by_key.setdefault(key, fp)
        valid_ids.setdefault(key, int(v.get("id") or 0))
        try:
            parts = Path(fp).parts
            if tid_seg in parts:
                idx = len(parts) - 1 - parts[::-1].index(tid_seg)
                if idx > 0:
                    root = Path(*parts[:idx]) / tid_seg
                    if root not in extra_roots:
                        extra_roots.append(root)
        except Exception:  # noqa: BLE001
            pass
    cand_roots: List[Path] = []
    for d0 in [out_dir, *extra_roots, fallback_dir]:
        if d0 is not None and d0 not in cand_roots:
            cand_roots.append(d0)
    changed = 0
    drop_ids: List[int] = []
    drop_pids: set = set()
    drop_cnt: Dict[str, int] = {}
    for v in rows:
        fp = str(v.get("file_path") or "")
        if fp and os.path.exists(fp):
            continue
        vid = int(v.get("id") or 0)
        pid = str(v.get("product_id") or "")
        base = os.path.basename(fp.replace("\\", "/"))
        if not base:
            continue
        key = (pid, os.path.normcase(base))
        found = ""
        for cand_dir in cand_roots:
            if cand_dir is None:
                continue
            cand = cand_dir / pid / base
            try:
                if cand.is_file():
                    found = str(cand)
                    break
            except OSError:
                continue
        if not found:
            found = valid_by_key.get(key, "")
        if found and key not in valid_ids:
            if vid and storage.update_video_file_path(vid, found):
                changed += 1
                valid_by_key[key] = found
                valid_ids[key] = vid
                try:
                    storage.update_upload_target_file_paths(
                        task_id, pid, str(v.get("video_id") or Path(found).stem), fp, found)
                except Exception:  # noqa: BLE001
                    pass
            continue
        # 同视频已有有效记录（或文件本来就在有效行上）：当前行是重复失效行，清掉避免虚增/滞留待回传
        if key in valid_ids and vid:
            drop_ids.append(vid)
            if pid:
                drop_pids.add(pid)
                drop_cnt[pid] = drop_cnt.get(pid, 0) + 1
    dropped = 0
    if drop_ids:
        try:
            dropped = storage.delete_video_rows_by_ids(task_id, drop_ids)
        except Exception as e:  # noqa: BLE001
            _LOG.warning("清理重复失效视频行失败 task=%s: %s", task_id, str(e)[:160])
        if not dropped:
            # 删除失败时不要误扣目标数/同步计数
            drop_cnt = {}
            drop_pids = set()
    # 始终校准 downloads 的累计数量：此前清理重复行时尚未同步过计数的任务，靠这一步补齐，
    # 避免「已下载」还停留在含重复行的旧数值。cnt<=0 时不清零（保留终态展示，避免回退成 0 个/0B）。
    try:
        cnt_map: Dict[str, int] = {}
        byte_map: Dict[str, int] = {}
        seen_vids_fix: Set[Tuple[str, str]] = set()
        for v in storage.list_videos(task_id):
            pv = str(v.get("product_id") or "")
            if not pv:
                continue
            vk = (pv, str(v.get("video_id") or v.get("id") or ""))
            if vk in seen_vids_fix:
                continue
            seen_vids_fix.add(vk)
            cnt_map[pv] = cnt_map.get(pv, 0) + 1
            byte_map[pv] = byte_map.get(pv, 0) + int(v.get("file_size") or 0)
        for pv, cnt in cnt_map.items():
            if cnt <= 0:
                continue
            d = storage.get_download(task_id, pv)
            if not d:
                continue
            b = byte_map.get(pv, 0)
            dc = int(drop_cnt.get(pv, 0))
            old_cnt = max(int(d.get("video_count") or 0), int(d.get("downloaded_videos") or 0))
            old_tgt = max(int(d.get("target_videos") or 0), int(d.get("expected_videos") or 0))
            tgt = max(cnt, old_tgt - dc)
            exp = max(cnt, int(d.get("expected_videos") or 0) - dc)
            old_b = int(d.get("video_bytes") or d.get("file_size") or 0)
            if old_cnt == cnt and old_tgt == tgt and old_b == b and int(d.get("expected_videos") or 0) == exp:
                continue
            storage.upsert_download(
                task_id, pv,
                video_count=cnt, downloaded_videos=cnt,
                video_bytes=b, file_size=b,
                target_videos=tgt, expected_videos=exp,
                missing_videos=max(0, tgt - cnt),
            )
    except Exception as e:  # noqa: BLE001
        _LOG.warning("同步下载计数失败 task=%s: %s", task_id, str(e)[:160])
    if changed or dropped:
        _LOG.info("视频路径修复 task=%s 路径修正=%d 重复失效行清理=%d", task_id, changed, dropped)
    return changed + dropped


def _recover_local_videos(task_id: Optional[str] = None) -> int:
    with _VIDEO_FS_LOCK:
        return _recover_local_videos_locked(task_id)


def _recover_local_videos_locked(task_id: Optional[str] = None) -> int:
    """扫描任务保存目录，把已落盘但未入库的 MP4 补录到 videos 表。

    处理旧版本中途结束/未增量入库导致的「磁盘有视频但前端视频库为空」；
    只扫描该任务取数商品对应的 <任务目录>/<商品ID>/*.mp4，校验 ftyp 头。
    """
    tasks = []
    if task_id:
        t = storage.get_task(task_id)
        if t:
            tasks = [t]
    else:
        try:
            tasks = storage.list_tasks(limit=200)
        except Exception:
            tasks = []
    total_added = 0
    for t in tasks:
        tid = str(t.get("id") or "")
        if not tid:
            continue
        job = _get_job(tid)
        if job and job.get("running"):
            continue  # 运行中由下载线程增量入库，避免并发覆盖
        try:
            _repair_video_paths(tid)
        except Exception as e:  # noqa: BLE001
            _LOG.warning("视频路径修复失败 task=%s: %s", tid, str(e)[:160])
        dirs: List[Path] = []
        try:
            dirs.append(_task_out_dir(tid))
        except Exception:
            pass
        try:
            fallback = (config.FILES_DIR / tid).resolve()
            if fallback not in dirs:
                dirs.append(fallback)
        except Exception:
            pass
        padv: Dict[str, set] = {}
        padv_meta: Dict[Tuple[str, str], dict] = {}
        try:
            for p in storage.list_product_advertisers(tid):
                pid = str(p.get("product_id") or "")
                adv = str(p.get("advertiser_id") or "")
                if pid and adv:
                    padv.setdefault(pid, set()).add(adv)
                    padv_meta[(pid, adv)] = {
                        "account": str(p.get("account") or ""),
                        "advertiser_name": str(p.get("advertiser_name") or ""),
                    }
        except Exception:
            pass
        if not padv:
            try:
                for p in storage.list_products(tid):
                    pid = str(p.get("product_id") or "")
                    if pid:
                        padv.setdefault(pid, set())
            except Exception:
                pass
        if not padv:
            continue
        old_rows = storage.list_videos(tid)
        new_rows: List[dict] = []
        known_files = set()
        known_keys = set()
        for v in old_rows:
            fp = str(v.get("file_path") or "")
            if fp:
                known_files.add(os.path.normcase(os.path.abspath(fp)))
            _pid_e = str(v.get("product_id") or "")
            if _pid_e and fp:
                known_keys.add((_pid_e, os.path.normcase(os.path.basename(fp.replace("\\", "/")))))
            _adv_e = str(v.get("advertiser_id") or "")
            _acc_e = str(v.get("account") or "")
            _name_e = str(v.get("advertiser_name") or "")
            if _adv_e and (not _acc_e or not _name_e):
                _meta_e = padv_meta.get((_pid_e, _adv_e)) or {}
                new_acc = _acc_e or str(_meta_e.get("account") or "")
                new_name = _name_e or str(_meta_e.get("advertiser_name") or "")
                if (new_acc != _acc_e or new_name != _name_e) and int(v.get("id") or 0):
                    # 原地补齐账号/子账号名称，保持记录 ID 不变，且不重写整张 videos 表
                    try:
                        storage.update_video_meta(int(v.get("id") or 0), new_acc, new_name)
                    except Exception:  # noqa: BLE001
                        pass
        added = 0
        for pid in sorted(padv.keys()):
            cand_adv = padv.get(pid) or set()
            infer_adv = next(iter(cand_adv)) if len(cand_adv) == 1 else ""
            for base in dirs:
                pdir = base / pid
                if not pdir.is_dir():
                    continue
                try:
                    names_f = sorted(os.listdir(str(pdir)))
                except Exception:
                    continue
                for fn in names_f:
                    low_fn = fn.lower()
                    if not low_fn.endswith(".mp4"):
                        continue
                    if low_fn.endswith((".conv.mp4", ".v.mp4", ".a.mp4", ".merge.mp4")):
                        continue
                    fp = str(pdir / fn)
                    norm_fp = os.path.normcase(os.path.abspath(fp))
                    key_n = (pid, os.path.normcase(fn))
                    if norm_fp in known_files or key_n in known_keys or not os.path.isfile(fp):
                        continue
                    try:
                        size0 = os.path.getsize(fp)
                        if size0 < 1024:
                            continue
                        with open(fp, "rb") as f0:
                            head0 = f0.read(12)
                        if len(head0) < 8 or head0[4:8] != b"ftyp":
                            continue
                    except Exception:
                        continue
                    _meta_n = padv_meta.get((pid, infer_adv)) or {} if infer_adv else {}
                    new_rows.append({
                        "product_id": pid, "video_id": Path(fn).stem,
                        "author": "", "file": fp, "size": size0,
                        "remaining_after": None, "watch_cnt": None, "duration": None,
                        "account": str(_meta_n.get("account") or ""), "shop_id": "", "ref": "",
                        "advertiser_id": infer_adv,
                        "advertiser_name": str(_meta_n.get("advertiser_name") or ""),
                        "video_fp": "",
                    })
                    known_files.add(norm_fp)
                    known_keys.add(key_n)
                    added += 1
        if new_rows:
            # 只追加新补录行，不整表替换：避免并发轮询/下载/回传时丢失记录或重排记录 ID
            storage.append_videos(tid, new_rows)
            total_added += added
            _LOG.info("视频库补录本地未入库视频 task=%s added=%d", tid, added)
        # 已有视频但 downloads 行仍标记 failed/pending 的（旧版本中断或补录后）纠正为下载成功
        try:
            cnt_pid: Dict[str, int] = {}
            bytes_pid: Dict[str, int] = {}
            seen_pvids: Set[Tuple[str, str]] = set()
            for v in storage.list_videos(tid):
                pid_v = str(v.get("product_id") or "")
                if not pid_v:
                    continue
                vk = (pid_v, str(v.get("video_id") or v.get("id") or ""))
                if vk in seen_pvids:
                    continue
                seen_pvids.add(vk)
                cnt_pid[pid_v] = cnt_pid.get(pid_v, 0) + 1
                bytes_pid[pid_v] = bytes_pid.get(pid_v, 0) + int(v.get("file_size") or 0)
            for d in storage.list_downloads(tid):
                pid_v = str(d.get("product_id") or "")
                cnt = cnt_pid.get(pid_v, 0)
                if cnt <= 0:
                    continue
                st = str(d.get("status") or "").lower()
                dst = str(d.get("download_status") or "").lower()
                if st in ("failed", "pending", "running", "") or \
                        dst in ("failed", "error", "download_failed", ""):
                    tgt = int(d.get("target_videos") or d.get("expected_videos") or 0)
                    # 还有未补齐的目标（例如「重跑异常项」刚标记待补下损坏视频）：不能改回完成，
                    # 否则轮询会和补跑下载反复互相覆盖，状态/数量来回跳
                    if tgt > 0 and cnt < tgt:
                        continue
                    goal = max(tgt, cnt)
                    storage.upsert_download(
                        tid, pid_v, status="done", download_status="complete",
                        file_path=str(d.get("file_path") or "") or (
                            next((v.get("file_path") for v in storage.list_videos(tid)
                                  if str(v.get("product_id") or "") == pid_v), "")),
                        file_size=bytes_pid.get(pid_v, 0),
                        video_count=cnt,
                        video_bytes=bytes_pid.get(pid_v, 0),
                        downloaded_videos=cnt,
                        target_videos=goal,
                        expected_videos=max(int(d.get("expected_videos") or 0), cnt),
                        missing_videos=0,
                    )
        except Exception as e:  # noqa: BLE001
            _LOG.warning("下载状态纠偏失败 task=%s: %s", tid, str(e)[:160])
    return total_added


@app.get("/api/videos")
def api_all_videos():
    """跨任务列出全部已下载视频；供视频库全局展示与删除。"""
    try:
        _recover_local_videos()
    except Exception as e:  # noqa: BLE001
        _LOG.warning("视频库补录扫描失败: %s", str(e)[:160])
    rows = storage.list_all_videos()
    # 商品级共享下载的视频 advertiser_id 为空：按任务取数归属补展示名，避免视频库显示未知账号
    owner_names_cache: Dict[Tuple[str, str], List[str]] = {}
    for v in rows:
        v["preview_url"] = f"/api/videos/record/{v['id']}/file"
        if str(v.get("advertiser_id") or "") or str(v.get("advertiser_name") or ""):
            continue
        key = (str(v.get("task_id") or ""), str(v.get("product_id") or ""))
        if key not in owner_names_cache:
            names: List[str] = []
            try:
                for p in storage.list_product_advertisers(key[0]):
                    if str(p.get("product_id") or "") != key[1]:
                        continue
                    if int(p.get("orders") or 0) <= 0:
                        continue
                    nm = str(p.get("advertiser_name") or p.get("advertiser_id") or "")
                    if nm and nm not in names:
                        names.append(nm)
            except Exception:
                names = []
            owner_names_cache[key] = names
        names = owner_names_cache[key]
        if names:
            v["advertiser_name"] = ("共享账号：" + " / ".join(names[:4])) if len(names) > 1 else names[0]
    save_dir = str(getattr(config, "VIDEO_SAVE_DIR", "") or "").strip()
    return {
        "videos": rows,
        "video_save_dir": save_dir,
        "default_video_save_dir": str(config.FILES_DIR.resolve()),
    }


@app.get("/api/videos/record/{record_id}/file")
def api_global_video_file(record_id: int):
    """全局视频库按 videos.id 播放文件。"""
    rec = storage.get_video_record(record_id)
    if not rec:
        raise HTTPException(404, "视频不存在")
    fp = str(rec.get("file_path") or "")
    if fp and os.path.exists(fp):
        return FileResponse(fp, media_type="video/mp4",
                            filename=f"{rec.get('video_id') or record_id}.mp4")
    raise HTTPException(404, "视频文件不存在")


class VideoIdsBody(BaseModel):
    ids: List[int] = []


@app.post("/api/videos/delete")
def api_global_delete_videos(body: VideoIdsBody):
    """全局视频库批量删除：记录 + 磁盘文件（按 videos.id）。"""
    removed = 0
    files = 0
    for rid in (body.ids or []):
        try:
            rec = storage.delete_video_record_by_id(int(rid))
        except Exception:
            rec = None
        if not rec:
            continue
        removed += 1
        fp = str(rec.get("file_path") or "")
        if fp and _rm_file(fp, str(rec.get("task_id") or "")):
            files += 1
    return {"ok": True, "deleted_videos": removed, "removed_files": files}


# ---------------- 删除（视频 / 整任务）----------------

def _files_root() -> Path:
    return config.FILES_DIR.resolve()


def _under_files(p: str, task_id: str = "") -> bool:
    """只允许删除任务下载目录之下的文件，防止误删/越权。"""
    try:
        rp = str(Path(p).resolve())
        allowed = [str(_files_root())]
        save_dir = str(getattr(config, "VIDEO_SAVE_DIR", "") or "").strip()
        if save_dir:
            allowed.append(str(Path(save_dir).expanduser().resolve()))
        if task_id:
            allowed.append(str(_task_out_dir(task_id)))
        return any(rp == root or rp.startswith(root + os.sep) for root in allowed)
    except Exception:
        return False


def _rm_file(p: str, task_id: str = "") -> bool:
    if not p or not _under_files(p, task_id):
        return False
    try:
        if os.path.isfile(p):
            os.remove(p)
            return True
    except Exception:
        pass
    return False


def _rm_task_dir(task_id: str) -> bool:
    d = _task_out_dir(task_id)
    try:
        rd = d.resolve()
        allowed = str(_files_root())
        stored = str((storage.get_task(task_id) or {}).get("download_dir") or "")
        save_dir = str(getattr(config, "VIDEO_SAVE_DIR", "") or "").strip()
        if stored:
            allowed = str(Path(stored).expanduser().resolve())
        elif save_dir:
            allowed = str(Path(save_dir).expanduser().resolve())
        if (rd == Path(allowed) or str(rd).startswith(allowed + os.sep)) and rd.is_dir():
            shutil.rmtree(rd)
            return True
    except Exception:
        pass
    return False


@app.delete("/api/tasks/{task_id}")
def api_delete_task(task_id: str):
    """删除整个任务及其全部数据（取数/商品/下载/商品卡/视频/素材）+ 磁盘文件。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    job = _get_job(task_id)
    if job and job.get("running"):
        raise HTTPException(409, "任务进行中，无法删除")
    removed_dir = _rm_task_dir(task_id)
    info = storage.delete_task(task_id)
    removed_files = sum(1 for fp in info.get("video_files", []) if _rm_file(fp, task_id))
    with _JOBS_LOCK:
        _JOBS.pop(task_id, None)
    return {"ok": True, "deleted_task": task_id,
            "removed_dir": removed_dir, "removed_video_files": removed_files}


class TaskIdsBody(BaseModel):
    ids: List[str] = []


@app.post("/api/tasks/delete")
def api_delete_tasks_bulk(body: TaskIdsBody):
    """批量删除任务及其全部数据（取数/商品/下载/商品卡/视频/素材/计划/回传）+ 磁盘文件。

    运行中的任务会被跳过并返回原因，避免删除正在写入的数据。
    """
    ids = list(dict.fromkeys(str(x) for x in (body.ids or []) if str(x)))
    deleted: List[str] = []
    skipped: List[Dict[str, str]] = []
    removed_dirs = 0
    removed_files = 0
    for task_id in ids:
        if not storage.get_task(task_id):
            skipped.append({"id": task_id, "reason": "任务不存在"})
            continue
        job = _get_job(task_id)
        if job and job.get("running"):
            skipped.append({"id": task_id, "reason": "任务进行中"})
            continue
        if _rm_task_dir(task_id):
            removed_dirs += 1
        info = storage.delete_task(task_id)
        removed_files += sum(1 for fp in info.get("video_files", []) if _rm_file(fp, task_id))
        with _JOBS_LOCK:
            _JOBS.pop(task_id, None)
        deleted.append(task_id)
    return {
        "ok": True,
        "deleted_ids": deleted,
        "deleted_tasks": len(deleted),
        "skipped": skipped,
        "removed_dirs": removed_dirs,
        "removed_video_files": removed_files,
    }


@app.delete("/api/tasks/{task_id}/videos")
def api_delete_videos(task_id: str):
    """清空某任务的全部罗盘视频（记录 + 磁盘文件）。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    paths = storage.delete_videos(task_id)
    n = sum(1 for fp in paths if _rm_file(fp, task_id))
    return {"ok": True, "deleted_videos": len(paths), "removed_files": n}


@app.delete("/api/tasks/{task_id}/videos/{video_id}")
def api_delete_video(task_id: str, video_id: str):
    """删除单个视频（记录 + 磁盘文件）。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    paths = storage.delete_videos(task_id, video_id)
    if not paths:
        raise HTTPException(404, "视频不存在")
    n = sum(1 for fp in paths if _rm_file(fp, task_id))
    return {"ok": True, "deleted_videos": len(paths), "removed_files": n}


@app.delete("/api/tasks/{task_id}/videos/record/{record_id}")
def api_delete_video_record(task_id: str, record_id: int):
    """按 videos.id 删除单条视频（允许同名 video_id 重复记录分别删除）。"""
    if not storage.get_task(task_id):
        raise HTTPException(404, "task not found")
    paths = storage.delete_video_records(task_id, [record_id])
    if not paths:
        raise HTTPException(404, "视频记录不存在")
    n = sum(1 for fp in paths if _rm_file(fp, task_id))
    return {"ok": True, "deleted_videos": len(paths), "removed_files": n}


@app.get("/api/tasks/{task_id}/videos/record/{record_id}/file")
def api_video_file_record(task_id: str, record_id: int):
    """按 videos.id 提供文件（重复 video_id 也能各自播放）。"""
    for v in storage.list_videos(task_id):
        if int(v.get("id") or 0) == int(record_id):
            fp = v.get("file_path", "")
            if fp and os.path.exists(fp):
                return FileResponse(fp, media_type="video/mp4",
                                    filename=f"{v.get('video_id') or record_id}.mp4")
            raise HTTPException(404, "视频文件不存在")
    raise HTTPException(404, "视频不存在")


@app.get("/api/tasks/{task_id}/result")
def api_result(task_id: str):
    """结果表：商品 + 千川出单 + 罗盘视频下载 + 日对比。"""
    t = storage.get_task(task_id)
    if not t:
        raise HTTPException(404, "task not found")
    products = storage.list_products(task_id)
    downloads = {d["product_id"]: d for d in storage.list_downloads(task_id)}
    cards_by_pid = {c["product_id"]: c for c in storage.list_compass_cards(task_id)}
    adv_by_pid: Dict[str, list] = {}
    for r in storage.list_product_advertisers(task_id):
        adv_by_pid.setdefault(r.get("product_id", ""), []).append(r.get("advertiser_id", ""))
    videos_by_pid: Dict[str, list] = {}
    videos_by_adv: Dict[str, Dict[str, dict]] = {}
    for v in storage.list_videos(task_id):
        videos_by_pid.setdefault(v["product_id"], []).append(v)
        adv = str(v.get("advertiser_id") or "")
        slot = videos_by_adv.setdefault(v["product_id"], {}).setdefault(
            adv, {"advertiser_id": adv, "advertiser_name": str(v.get("advertiser_name") or ""),
                  "video_count": 0})
        slot["video_count"] += 1
        if not slot["advertiser_name"] and v.get("advertiser_name"):
            slot["advertiser_name"] = str(v.get("advertiser_name") or "")
    prev_date = (date_cls.fromisoformat(t["date"]) - timedelta(days=1)).isoformat()
    prev = storage.get_daily(prev_date)
    rows = []
    for p in products:
        pid = p.get("product_id", "")
        d = downloads.get(pid, {})
        card = cards_by_pid.get(pid, {})
        prev_orders = prev.get(pid, {}).get("orders", 0)
        vids = videos_by_pid.get(pid, [])
        # 同一业务日已完成：沿用固定终态与累计视频数（重复执行/本地视频被删除也不回退）
        fixed_d = {}
        dl_stat = str(d.get("download_status") or d.get("status", "pending") or "pending")
        if dl_stat not in _FIXED_DL_STATUSES:
            fixed_d = _same_date_fixed_download(task_id, pid)
            if fixed_d:
                dl_stat = str(fixed_d.get("download_status") or dl_stat)
        rec_n = max(int(d.get("video_count") or 0), int(d.get("downloaded_videos") or 0))
        rec_b = int(d.get("video_bytes") or d.get("file_size") or 0)
        if fixed_d:
            rec_n = max(rec_n, int(fixed_d.get("video_count") or 0),
                        int(fixed_d.get("downloaded_videos") or 0))
            rec_b = max(rec_b, int(fixed_d.get("video_bytes") or fixed_d.get("file_size") or 0))
        show_n = max(len(vids), rec_n)
        show_b = max(sum(int(v.get("file_size", 0) or 0) for v in vids), rec_b)
        rows.append({
            "product_id": pid,
            "product_name": p.get("product_name", ""),
            "account": p.get("account", ""),
            "advertisers": adv_by_pid.get(pid, []),
            "advertiser_count": len(adv_by_pid.get(pid, [])),
            "orders": p.get("orders", 0),
            "cost": p.get("cost", 0),
            "gmv": p.get("gmv", 0),
            # 下载闭环状态：download_status 优先（complete/partial/quota_limited/...），
            # 旧库没有该列时回退 legacy status（done/skipped/...）。
            "download_status": dl_stat,
            "legacy_status": d.get("status", ""),
            "target_videos": int(d.get("target_videos") or 0),
            "expected_videos": int(d.get("expected_videos") or 0),
            "downloaded_videos": show_n,
            "missing_videos": int(d.get("missing_videos") or 0),
            "download_source": d.get("source") or "",
            "download_date_from": d.get("date_from") or "",
            "download_date_to": d.get("date_to") or "",
            "download_file": d.get("file_path", ""),
            "download_size": d.get("file_size", 0),
            "download_message": d.get("message", ""),
            # 展示固定累计值（videos 明细 + downloads 记录），不因本地视频被删而清零
            "video_count": show_n,
            "video_bytes": show_b,
            # 该商品在各子账号下的视频数（未记录的归 advertiser_id=''）
            "videos_by_advertiser": sorted(
                (videos_by_adv.get(pid) or {}).values(),
                key=lambda x: (-int(x["video_count"] or 0), x["advertiser_id"])),
            "quota_last": d.get("quota_last"),
            "compass": {
                "pay_cnt": card.get("pay_cnt"),
                "pay_amt": card.get("pay_amt"),
                "pay_ucnt": card.get("pay_ucnt"),
                "show_ucnt": card.get("show_ucnt"),
                "click_ucnt": card.get("click_ucnt"),
                "click_rate": card.get("click_rate"),
                "product_name": card.get("product_name"),
                "detail_url": card.get("detail_url"),
            } if card else None,
            "videos": [
                {"video_id": v["video_id"], "author": v["author"], "size": v["file_size"],
                 "watch_cnt": v["watch_cnt"], "duration": v["duration"],
                 "remaining_after": v["remaining_after"]}
                for v in vids
            ],
            "prev_orders": prev_orders,
            "orders_dod": (p.get("orders", 0) - prev_orders),
        })
    return {"task": t, "rows": rows, "quota": storage.latest_quota(config.QUOTA_LOGIN_NAME)}


# ---------------- SPA 前端路由兜底 ----------------
# 必须放在所有路由之后：只兜底"未被上面任何 GET 命中"的路径。
# 新版前端使用 hash 路由（#/result?task=<id>），直接访问未知路径时返回 Vue 入口。
@app.get("/{full_path:path}", include_in_schema=False)
def spa_fallback(full_path: str):
    first = (full_path or "").split("/", 1)[0]
    if first in ("api", "vue", "static", "docs", "redoc", "openapi.json"):
        raise HTTPException(404, "Not found")
    return _new_ui_response()
