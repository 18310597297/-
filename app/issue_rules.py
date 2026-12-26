"""回传异常分类与自愈策略（单一事实来源）。

分类：
- A 可自愈-文件类：源视频损坏/本地文件缺失；自动转备份并补跑下载，同一视频最多自动重下 1 次；
- B 可自愈-临时失败：超时/网络/页面未加载/登录态等临时错误；最多自动重试 3 次；
- C 需平台修复冻结：计划已暂停/已删除、搜不到计划结果行/无权限、无有单计划；冻结不重复重试；
- D 需适配/人工冻结：素材入口找不到、子账号对账失败、坏片重下后仍不完整、通用规格不符等。
"""
from __future__ import annotations

from typing import Any, Iterable

ISSUE_A = "A"  # 可自愈-文件类
ISSUE_B = "B"  # 可自愈-临时失败
ISSUE_C = "C"  # 需平台修复（冻结）
ISSUE_D = "D"  # 需适配/人工（冻结）

GROUP_SELF_HEAL = "self_heal"
GROUP_MANUAL = "manual"

ACTION_REDOWNLOAD = "redownload"
ACTION_RETRY = "retry"
ACTION_FIX_PLAN = "fix_plan"
ACTION_FIX_PERMISSION = "fix_permission"
ACTION_FIX_NO_PLAN = "fix_no_plan"
ACTION_FIX_MATERIAL_ENTRY = "fix_material_entry"
ACTION_CHECK_SUBACCOUNT = "check_subaccount"
ACTION_MANUAL = "manual"

ACTION_TEXT = {
    ACTION_REDOWNLOAD: "自动备份坏片/移出缺失记录并补跑下载后回传",
    ACTION_RETRY: "自动重试回传",
    ACTION_FIX_PLAN: "到千川启用/恢复或重建计划后解除冻结再重试",
    ACTION_FIX_PERMISSION: "到千川确认账号权限/登录态后解除冻结再重试",
    ACTION_FIX_NO_PLAN: "核对该商品在子账号下是否有有单计划，补齐后解除冻结再重试",
    ACTION_FIX_MATERIAL_ENTRY: "千川页面入口/结构异常，需适配页面或人工在平台回传后解除冻结",
    ACTION_CHECK_SUBACCOUNT: "核对子账号是否在当前主账号清单/有权限后解除冻结再重试",
    ACTION_MANUAL: "需人工处理源视频/素材后解除冻结再重试",
}

MAX_AUTO_RETRY = 3   # B 类最多自动重试次数
MAX_REDOWNLOAD = 1   # 同一视频最多自动重下次数

# 计划维度的冻结分类（整计划不可用：一次判定后该计划全部视频直接冻结）
PLAN_FROZEN_CODES = ("C_PLAN_UNAVAILABLE", "C_PLAN_NOT_FOUND", "C_NO_PERMISSION")

_CORRUPT_KEYWORDS = (
    "源视频文件不完整", "文件不完整", "无法解码", "视频文件损坏", "视频损坏", "源视频损坏",
)
_MISSING_FILE_KEYWORDS = (
    "本地视频文件不存在", "本地视频文件缺失", "视频文件缺失", "文件缺失", "文件不存在",
    "未找到本地视频", "未找到本地文件", "源文件不存在", "本地文件不存在",
    "file not found", "no such file", "filenotfounderror",
)
_PLAN_DELETED_PAUSED = ("已暂停", "已删除", "已停止全域投放", "停止全域投放",
                        "请先启用计划", "计划不存在", "计划已关闭")
_PLAN_NOT_FOUND = ("搜索不到计划", "计划可能已删除", "找不到计划", "未找到计划", "结果行")
_NO_PERMISSION = ("无权限", "没有权限", "权限不足", "未登录/无权限")
_NO_PLAN = (
    "未找到该商品在该子账号下的有单计划", "未找到该商品的有单账号", "未找到该商品的有单子账号",
    "未找到该商品的取数归属子账号", "有单计划（0 单计划", "0 单计划默认不回传",
    "没有有单计划", "无有单计划",
)
_SUBACCOUNT = ("未找到子账号", "子账号对账", "子账号校验失败", "未找到子账号")
_MATERIAL_ENTRY = ("素材", "入口")
_UI_FLOW = (
    "未找到『添加视频』按钮", "点击添加视频失败", "未能进入『上传视频』", "上传视频",
    "按钮不可用", "点击确定失败", "弹窗未关闭", "未出现在列表", "未出现在计划素材列表",
    "未找到计划搜索框", "点击上传失败",
)
_TEMP_KEYWORDS = (
    "超时", "timeout", "network", "网络", "连接", "connection", "502", "503", "504",
    "打开 uni-prom", "批量上传异常", "上传异常", "上传结果缺失", "结果缺失",
    "预处理失败", "未登录", "登录页", "无可用工作标签", "无法取得目标 profile",
    "选择广告户", "无法取得 chrome", "初始化失败",
)


def is_corrupt_message(msg: Any) -> bool:
    """消息是否属于「源视频损坏/不完整/无法解码」类文件异常。"""
    return _has(str(msg or ""), _CORRUPT_KEYWORDS)


def classify_upload_result(result: dict) -> dict:
    """按一次回传结果（含 plan_unavailable/issue_code 标记或消息文本）归类。"""
    r = result or {}
    st = str(r.get("status") or "failed").strip().lower()
    msg = str(r.get("message") or r.get("error") or "")
    if st in ("uploaded", "verified", "skipped_already_present", "skipped"):
        # 成功/跳过（含计划已暂停/已删除/已停止全域投放跳过）不属于异常，不能按消息误判成计划冻结
        return {
            "issue_type": "", "issue_code": "", "group": "", "action": "",
            "action_text": "", "frozen": False, "frozen_reason": "",
            "retryable": False, "label": "",
        }
    if r.get("plan_unavailable"):
        code = str(r.get("issue_code") or "C_PLAN_UNAVAILABLE")
        if code in PLAN_FROZEN_CODES:
            action = ACTION_FIX_PERMISSION if code == "C_NO_PERMISSION" else ACTION_FIX_PLAN
            reason = {
                "C_PLAN_UNAVAILABLE": "计划已暂停/已删除，需在千川启用或恢复计划",
                "C_PLAN_NOT_FOUND": "搜不到计划结果行（计划可能已删除或无权限），需在千川核对计划",
                "C_NO_PERMISSION": "当前账号无权限访问该广告户，需确认千川账号权限/登录态",
            }.get(code, "")
            return _res(ISSUE_C, code, action, True, reason)
    return classify_upload_issue(st, msg)


def is_plan_unavailable_result(result: dict) -> bool:
    """单条回传结果是否属于计划不可用（整计划一次判定后其余视频不再重复尝试）。"""
    r = result or {}
    if str(r.get("status") or "").strip().lower() in (
            "uploaded", "verified", "skipped_already_present", "skipped"):
        return False
    if r.get("plan_unavailable"):
        return True
    cls = classify_upload_result(r)
    return str(cls.get("issue_code") or "") in PLAN_FROZEN_CODES


def _res(issue_type: str, code: str, action: str, frozen: bool,
         frozen_reason: str = "") -> dict:
    group = GROUP_MANUAL if frozen else GROUP_SELF_HEAL
    return {
        "issue_type": issue_type,
        "issue_code": code,
        "group": group,
        "action": action,
        "action_text": ACTION_TEXT.get(action, action),
        "frozen": bool(frozen),
        "frozen_reason": frozen_reason,
        "retryable": not frozen,
        "label": {
            ISSUE_A: "A 可自愈-文件类",
            ISSUE_B: "B 可自愈-临时失败",
            ISSUE_C: "C 需平台修复（冻结）",
            ISSUE_D: "D 需适配/人工（冻结）",
        }.get(issue_type, issue_type),
    }


def _has(msg: str, words: Iterable[str]) -> bool:
    low = str(msg or "").lower()
    return any(str(w).lower() in low for w in words)


def classify_upload_issue(status: Any = "", message: Any = "", *,
                          file_exists: bool = True,
                          redownload_count: int = 0,
                          retry_count: int = 0) -> dict:
    """把一次回传非成功结果归类为 A/B/C/D，并给出动作与是否冻结。

    - redownload_count：同一视频已自动重下次数（来自 issue_retries 台账）；
    - retry_count：该目标已自动重试次数（来自 upload_targets.retry_count）。
    """
    st = str(status or "").strip().lower()
    msg = str(message or "")
    rc = int(redownload_count or 0)
    tc = int(retry_count or 0)

    # A 文件类：损坏源视频（首次自动补下；重下后仍坏冻结人工处理）
    if _has(msg, _CORRUPT_KEYWORDS):
        if rc >= MAX_REDOWNLOAD:
            reason = f"坏片已自动重下 {rc} 次仍不完整，需人工检查源视频/罗盘下载"
            return _res(ISSUE_D, "D_CORRUPT_REPEAT", ACTION_MANUAL, True, reason)
        return _res(ISSUE_A, "A_CORRUPT", ACTION_REDOWNLOAD, False)

    # A 文件类：本地文件缺失
    if _has(msg, _MISSING_FILE_KEYWORDS):
        if rc >= MAX_REDOWNLOAD:
            reason = f"本地视频缺失已自动重下 {rc} 次仍失败，需人工检查下载目录/罗盘"
            return _res(ISSUE_D, "D_FILE_MISSING_REPEAT", ACTION_MANUAL, True, reason)
        return _res(ISSUE_A, "A_MISSING_FILE", ACTION_REDOWNLOAD, False)

    # C 平台修复：搜不到计划结果行 / 计划不可用 / 无权限 / 无有单计划
    if _has(msg, _PLAN_NOT_FOUND):
        return _res(ISSUE_C, "C_PLAN_NOT_FOUND", ACTION_FIX_PLAN, True,
                    "搜不到计划结果行（计划可能已删除或无权限），需在千川核对计划")
    if _has(msg, _PLAN_DELETED_PAUSED):
        return _res(ISSUE_C, "C_PLAN_UNAVAILABLE", ACTION_FIX_PLAN, True,
                    "计划已暂停/已删除，需在千川启用或恢复计划")
    if _has(msg, _NO_PERMISSION):
        return _res(ISSUE_C, "C_NO_PERMISSION", ACTION_FIX_PERMISSION, True,
                    "当前账号无权限访问该广告户，需确认千川账号权限/登录态")
    if st == "no_plan" or _has(msg, _NO_PLAN):
        return _res(ISSUE_C, "C_NO_PLAN", ACTION_FIX_NO_PLAN, True,
                    "未找到该商品在子账号下的有单计划，需核对计划配置")

    # D 适配/人工：子账号对账、页面入口/结构变化
    if _has(msg, _SUBACCOUNT):
        return _res(ISSUE_D, "D_SUBACCOUNT", ACTION_CHECK_SUBACCOUNT, True,
                    "当前主账号下未找到该子账号/子账号对账失败，需核对账号清单")
    if _has(msg, _MATERIAL_ENTRY) and ("入口" in msg or "点不开" in msg):
        return _res(ISSUE_D, "D_MATERIAL_ENTRY", ACTION_FIX_MATERIAL_ENTRY, True,
                    "未找到/点不开计划『素材』入口（页面结构可能变化），需适配或人工回传")
    if _has(msg, _UI_FLOW):
        return _res(ISSUE_D, "D_UI_FLOW", ACTION_FIX_MATERIAL_ENTRY, True,
                    "千川上传页面按钮/列表结构异常（页面结构可能变化），需适配或人工回传")

    # D 适配：平台判定规格不符（非坏片）
    if st == "rejected_spec" or "规格不符" in msg:
        return _res(ISSUE_D, "D_SPEC", ACTION_MANUAL, True,
                    "素材规格不符，需人工调整视频规格后重新回传")

    # 明确临时错误（超时/网络/浏览器会话等）归 B，不因测试/临时文件路径不存在误判 A
    temp_like = _has(msg, _TEMP_KEYWORDS)

    # 文件实际不存在（消息未写明）也归 A 文件类
    if not temp_like and not file_exists and st in ("failed", "rejected_spec", "no_plan"):
        if rc >= MAX_REDOWNLOAD:
            return _res(ISSUE_D, "D_FILE_MISSING_REPEAT", ACTION_MANUAL, True,
                        f"本地视频缺失已自动重下 {rc} 次仍失败，需人工检查下载目录/罗盘")
        return _res(ISSUE_A, "A_MISSING_FILE", ACTION_REDOWNLOAD, False)

    # B 临时失败：自动重试，超过上限冻结转人工
    if tc >= MAX_AUTO_RETRY:
        return _res(ISSUE_D, "D_RETRY_EXHAUSTED", ACTION_MANUAL, True,
                    f"临时失败已自动重试 {tc} 次仍未成功，需人工排查")
    return _res(ISSUE_B, "B_TEMP", ACTION_RETRY, False)


def build_action_list(items: Iterable[dict]) -> list[dict]:
    """按动作聚合异常条目，输出精确到商品/子账号/计划/视频ID的待处理清单。

    每个 action 分组包含：
    {action, action_text, groups, issue_types, issue_codes, count, targets}
    targets 元素：{product_id, product_name, advertiser_id, advertiser_name,
                  ad_id, ad_name, video_ids, error}
    """
    buckets: dict[str, dict] = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        action = str(it.get("action") or ACTION_MANUAL)
        b = buckets.setdefault(action, {
            "action": action,
            "action_text": str(it.get("action_text") or ACTION_TEXT.get(action, "")),
            "groups": set(),
            "issue_types": set(),
            "issue_codes": set(),
            "count": 0,
            "targets": {},
        })
        if it.get("group"):
            b["groups"].add(str(it.get("group")))
        if it.get("issue_type"):
            b["issue_types"].add(str(it.get("issue_type")))
        if it.get("issue_code"):
            b["issue_codes"].add(str(it.get("issue_code")))
        b["count"] += 1
        pid = str(it.get("product_id") or "")
        adv = str(it.get("advertiser_id") or "")
        ad_id = str(it.get("ad_id") or "")
        ad_name = str(it.get("ad_name") or "")
        tkey = (pid, adv, ad_id)
        tgt = b["targets"].setdefault(tkey, {
            "product_id": pid,
            "product_name": str(it.get("product_name") or pid),
            "advertiser_id": adv,
            "advertiser_name": str(it.get("advertiser_name") or ""),
            "ad_id": ad_id,
            "ad_name": ad_name,
            "video_ids": [],
            "error": "",
        })
        if not tgt["ad_name"] and ad_name:
            tgt["ad_name"] = ad_name
        if not tgt["advertiser_name"] and it.get("advertiser_name"):
            tgt["advertiser_name"] = str(it.get("advertiser_name") or "")
        vid = str(it.get("video_id") or "")
        if vid and vid not in tgt["video_ids"]:
            tgt["video_ids"].append(vid)
        err = str(it.get("error") or "")
        if err and not tgt["error"]:
            tgt["error"] = err[:300]
        reason = str(it.get("frozen_reason") or "")
        if reason and not tgt["error"]:
            tgt["error"] = reason[:300]

    out: list[dict] = []
    for b in buckets.values():
        groups = sorted(b["groups"])
        out.append({
            "action": b["action"],
            "action_text": b["action_text"],
            "group": (GROUP_MANUAL if GROUP_MANUAL in b["groups"] else GROUP_SELF_HEAL),
            "groups": groups,
            "issue_types": sorted(b["issue_types"]),
            "issue_codes": sorted(b["issue_codes"]),
            "count": b["count"],
            "targets": list(b["targets"].values()),
        })
    # 待人工（冻结）动作排在前面，便于直接看到需人工处理的清单
    out.sort(key=lambda x: (0 if x["group"] == GROUP_MANUAL else 1, x["action"]))
    return out
