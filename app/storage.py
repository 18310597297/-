"""SQLite 存储：任务、商品、下载记录、素材、额度、日对比。

设计原则：单文件库，WAL 模式，线程内短连接。所有写操作在事务里。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterable

from .config import DB_PATH
from . import issue_rules

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id           TEXT PRIMARY KEY,
    date         TEXT NOT NULL,            -- 业务日期 YYYY-MM-DD
    status       TEXT NOT NULL,            -- pending|running|paused|done|failed
    stage        TEXT NOT NULL DEFAULT 'fetch', -- fetch|download|upload|done
    total        INTEGER NOT NULL DEFAULT 0,
    done         INTEGER NOT NULL DEFAULT 0,
    failed       INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    message      TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS products (
    task_id      TEXT NOT NULL,
    product_id   TEXT NOT NULL,
    product_name TEXT DEFAULT '',
    account      TEXT DEFAULT '',
    advertiser_id TEXT DEFAULT '',
    advertiser_name TEXT DEFAULT '',      -- 子账号（广告户）名称
    orders       INTEGER DEFAULT 0,
    cost         REAL DEFAULT 0,
    gmv          REAL DEFAULT 0,
    PRIMARY KEY (task_id, product_id, advertiser_id)
);

CREATE TABLE IF NOT EXISTS downloads (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    product_id   TEXT NOT NULL,
    shop_name    TEXT DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending', -- pending|running|done|failed|no_data
    file_path    TEXT DEFAULT '',
    file_size    INTEGER DEFAULT 0,
    message      TEXT DEFAULT '',
    updated_at   INTEGER NOT NULL,
    mode         TEXT DEFAULT '',             -- video | card
    video_count  INTEGER DEFAULT 0,
    video_bytes  INTEGER DEFAULT 0,
    quota_last   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_downloads_task ON downloads(task_id);

CREATE TABLE IF NOT EXISTS compass_cards (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    product_id   TEXT NOT NULL,
    product_name TEXT DEFAULT '',
    pay_cnt      REAL,                   -- 商品卡成交订单数
    pay_amt      REAL,                   -- 商品卡成交金额
    pay_ucnt     REAL,                   -- 成交人数
    show_ucnt    REAL,                   -- 商品卡曝光人数
    click_ucnt   REAL,                   -- 商品卡点击人数
    click_rate   REAL,                   -- 点击率
    detail_url   TEXT DEFAULT '',
    file_path    TEXT DEFAULT '',
    raw_json     TEXT DEFAULT '',        -- 原始 item 汇总 JSON，便于回溯字段
    updated_at   INTEGER NOT NULL,
    UNIQUE(task_id, product_id)
);
CREATE INDEX IF NOT EXISTS idx_cards_task ON compass_cards(task_id);

CREATE TABLE IF NOT EXISTS videos (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    product_id   TEXT NOT NULL,
    video_id     TEXT NOT NULL,
    author       TEXT DEFAULT '',
    file_path    TEXT DEFAULT '',
    file_size    INTEGER DEFAULT 0,
    remaining_after INTEGER,             -- 换取该视频地址后的日额度余量
    watch_cnt    INTEGER,
    duration     INTEGER,
    created_at   INTEGER NOT NULL,
    advertiser_id   TEXT DEFAULT '',     -- 归属子账号（广告户）ID（空=历史数据未知）
    advertiser_name TEXT DEFAULT '',     -- 归属子账号（广告户）名称
    video_fp     TEXT DEFAULT ''         -- 视频稳定指纹（跨轮次跳过已成功数据）
);
CREATE INDEX IF NOT EXISTS idx_videos_task ON videos(task_id);

CREATE TABLE IF NOT EXISTS materials (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    product_id   TEXT NOT NULL,
    file_path    TEXT NOT NULL,
    file_hash    TEXT DEFAULT '',
    source       TEXT DEFAULT '',
    created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_materials_task ON materials(task_id);

CREATE TABLE IF NOT EXISTS quota_ledger (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    login_name   TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'preview', -- preview
    remaining    INTEGER NOT NULL DEFAULT 0,
    observed_at  INTEGER NOT NULL,
    note         TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS account_switch_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id        TEXT NOT NULL DEFAULT '',
    from_profile   TEXT DEFAULT '',
    to_profile     TEXT DEFAULT '',
    from_quota_key TEXT DEFAULT '',
    to_quota_key   TEXT DEFAULT '',
    reason         TEXT DEFAULT '',
    remaining_before INTEGER,
    ok             INTEGER NOT NULL DEFAULT 0,
    message        TEXT DEFAULT '',
    created_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_switch_task ON account_switch_events(task_id);

CREATE TABLE IF NOT EXISTS daily_stats (
    date         TEXT NOT NULL,
    product_id   TEXT NOT NULL,
    orders       INTEGER DEFAULT 0,
    cost         REAL DEFAULT 0,
    gmv          REAL DEFAULT 0,
    PRIMARY KEY (date, product_id)
);

CREATE TABLE IF NOT EXISTS plans (
    task_id       TEXT NOT NULL,
    ebpid         TEXT DEFAULT '',
    advertiser_id TEXT DEFAULT '',
    advertiser_name TEXT DEFAULT '',      -- 子账号（广告户）名称
    ad_id         TEXT NOT NULL,
    ad_name       TEXT DEFAULT '',
    product_id    TEXT DEFAULT '',
    product_name  TEXT DEFAULT '',
    goods_len     INTEGER DEFAULT 1,
    orders        INTEGER DEFAULT 0,
    net_orders    INTEGER DEFAULT 0,
    cost          REAL DEFAULT 0,
    gmv           REAL DEFAULT 0,
    net_gmv       REAL DEFAULT 0,
    net_roi       REAL DEFAULT 0,
    refund_rate   TEXT DEFAULT '',
    PRIMARY KEY (task_id, ad_id, product_id)
);
CREATE INDEX IF NOT EXISTS idx_plans_task ON plans(task_id);

CREATE TABLE IF NOT EXISTS plan_products (
    task_id       TEXT NOT NULL,
    ebpid         TEXT DEFAULT '',
    advertiser_id TEXT DEFAULT '',
    ad_id         TEXT NOT NULL,
    product_id    TEXT NOT NULL,
    product_name  TEXT DEFAULT '',
    orders        INTEGER DEFAULT 0,
    net_orders    INTEGER DEFAULT 0,
    cost          REAL DEFAULT 0,
    gmv           REAL DEFAULT 0,
    seq           INTEGER DEFAULT 0,
    PRIMARY KEY (task_id, ad_id, product_id)
);
CREATE INDEX IF NOT EXISTS idx_plan_products_task ON plan_products(task_id);

-- 回传目标：商品视频 × 子账号 × 计划（一次下载、多子账号/多计划分别回传的持久化队列）
CREATE TABLE IF NOT EXISTS upload_targets (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    product_id   TEXT NOT NULL,
    advertiser_id TEXT DEFAULT '',
    advertiser_name TEXT DEFAULT '',
    ad_id        TEXT NOT NULL DEFAULT '',
    video_id     TEXT NOT NULL DEFAULT '',
    file_path    TEXT DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending', -- pending|running|uploaded|verified|skipped_already_present|rejected_spec|failed|no_plan
    attempts     INTEGER NOT NULL DEFAULT 0,
    material_id  TEXT DEFAULT '',
    error        TEXT DEFAULT '',
    updated_at   INTEGER NOT NULL DEFAULT 0,
    UNIQUE(task_id, product_id, ad_id, video_id)
);
CREATE INDEX IF NOT EXISTS idx_upload_targets_task ON upload_targets(task_id);

-- 异常自愈重试台账：记录同一视频自动重下/自动重试次数，用于次数上限判断
CREATE TABLE IF NOT EXISTS issue_retries (
    task_id     TEXT NOT NULL,
    product_id  TEXT NOT NULL,
    video_id    TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'redownload', -- redownload | retry
    count       INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, product_id, video_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_issue_retries_task ON issue_retries(task_id);
"""


def _now() -> int:
    return int(time.time())


@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


# downloads 表后加的列（老库自动迁移）
_DOWNLOAD_EXTRA_COLS = {
    "mode": "TEXT DEFAULT ''",              # video | card
    "video_count": "INTEGER DEFAULT 0",
    "video_bytes": "INTEGER DEFAULT 0",
    "quota_last": "INTEGER",                # 该商品最后一个视频换取后的额度余量
    "account": "TEXT DEFAULT ''",           # 执行下载的账号(profile)
    "shop_id": "TEXT DEFAULT ''",           # 罗盘店铺ID
    # ---- 下载闭环：目标数 / 预期数 / 已下载 / 缺失 / 来源 / 日期 / 状态 ----
    "target_videos": "INTEGER DEFAULT 0",   # 用户目标数（per_product；0=不限时取 expected）
    "expected_videos": "INTEGER DEFAULT 0", # 榜单/详情返回的预期视频数
    "downloaded_videos": "INTEGER DEFAULT 0",  # 实际已下载数（跨账号累计）
    "missing_videos": "INTEGER DEFAULT 0",  # 缺失数 = max(0, target - downloaded)
    "source": "TEXT DEFAULT ''",            # rank | detail
    "date_from": "TEXT DEFAULT ''",         # 下载起始日 YYYY-MM-DD
    "date_to": "TEXT DEFAULT ''",           # 下载结束日 YYYY-MM-DD
    "download_status": "TEXT DEFAULT ''",   # complete|partial|quota_limited|no_data|failed
    # 下载异常/不支持项（JSON 数组）：{video_id,author,video_fp,status,message}，
    # status=unsupported 为终态（下次跳过不重试），其余可重试；前端展示追溯。
    "issues_json": "TEXT DEFAULT '[]'",
    # 罗盘短视频榜实际命中类目（如 服饰内衣/服装/全部、鞋靴箱包/鞋靴/全部）
    "rank_category": "TEXT DEFAULT ''",
    # 本次实际已检查的类目列表 JSON；配置新增类目后据此判断旧 no_data 是否需要重查
    "categories_checked": "TEXT DEFAULT '[]'",
}

# tasks 表后加的列（老库自动迁移）
_TASK_EXTRA_COLS = {
    "download_dir": "TEXT DEFAULT ''",     # 自定义下载根目录（实际文件在 <根>/<task_id>/）
    "account": "TEXT DEFAULT ''",          # 本任务取数使用的巨量主账号（Chrome profile）
}

# videos 表后加的列（老库自动迁移；账号归属）
_VIDEO_EXTRA_COLS = {
    "account": "TEXT DEFAULT ''",
    "shop_id": "TEXT DEFAULT ''",
    "video_ref": "TEXT DEFAULT ''",
    # ---- 子账号（广告户）归属：回传时按它与 plans.advertiser_id 匹配，避免串户 ----
    "advertiser_id": "TEXT DEFAULT ''",
    "advertiser_name": "TEXT DEFAULT ''",
    # ---- 稳定指纹：罗盘 video_ref 每次查询都会变，用作者+时间+文案指纹识别已成功视频 ----
    "video_fp": "TEXT DEFAULT ''",
}

# materials 表后加的列（记录上传结果 / 素材归属）
_MATERIAL_EXTRA_COLS = {
    "name": "TEXT DEFAULT ''",              # 视频文件名
    "video_id": "TEXT DEFAULT ''",          # 千川素材(video) ID
    "advertiser_id": "TEXT DEFAULT ''",     # 回传到的广告户
    "status": "TEXT DEFAULT ''",            # uploaded | skipped_already_present
    "message": "TEXT DEFAULT ''",
    "ad_id": "TEXT DEFAULT ''",             # 回传定位：计划 ID（计划→素材）
    "target_kind": "TEXT DEFAULT 'plan_creative'",  # plan_creative
    "profile": "TEXT DEFAULT ''",           # 执行该次回传的账号(profile)
    "creative_id": "TEXT DEFAULT ''",       # 计划素材/创意 ID（若页面返回）
    "item_id": "TEXT DEFAULT ''",           # 抖音视频ID（= 罗盘 video_id / 文件名去 .mp4）
}

# products / plans 表后加的列（老库自动迁移）；子账号（广告户）名称
_ADV_NAME_EXTRA_COLS = {
    "advertiser_name": "TEXT DEFAULT ''",
}

# upload_targets 表后加的列（老库自动迁移）：异常分类/冻结/重试次数
_UPLOAD_TARGET_EXTRA_COLS = {
    "issue_type": "TEXT DEFAULT ''",       # A|B|C|D
    "issue_code": "TEXT DEFAULT ''",       # A_CORRUPT / C_PLAN_UNAVAILABLE ...
    "issue_action": "TEXT DEFAULT ''",     # redownload|retry|fix_plan|manual ...
    "frozen_reason": "TEXT DEFAULT ''",    # 冻结原因（C/D 类）
    "frozen_at": "INTEGER DEFAULT 0",      # 0=未冻结；>0=冻结时间戳（冻结项不自动重试）
    "retry_count": "INTEGER DEFAULT 0",    # 已自动重试次数（B 类上限 3）
    "last_attempt_at": "INTEGER DEFAULT 0",
    # 忽略/归档时间戳：如已删除计划人工归档后保留记录但不再出现在异常/待处理清单
    "ignored_at": "INTEGER DEFAULT 0",
}


def init_db() -> None:
    with conn() as c:
        c.executescript(SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(downloads)").fetchall()}
        for name, decl in _DOWNLOAD_EXTRA_COLS.items():
            if name not in cols:
                c.execute(f"ALTER TABLE downloads ADD COLUMN {name} {decl}")
        mcols = {r["name"] for r in c.execute("PRAGMA table_info(materials)").fetchall()}
        for name, decl in _MATERIAL_EXTRA_COLS.items():
            if name not in mcols:
                c.execute(f"ALTER TABLE materials ADD COLUMN {name} {decl}")
        vcols = {r["name"] for r in c.execute("PRAGMA table_info(videos)").fetchall()}
        for name, decl in _VIDEO_EXTRA_COLS.items():
            if name not in vcols:
                c.execute(f"ALTER TABLE videos ADD COLUMN {name} {decl}")
        tcols = {r["name"] for r in c.execute("PRAGMA table_info(tasks)").fetchall()}
        for name, decl in _TASK_EXTRA_COLS.items():
            if name not in tcols:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")
        # products / plans：子账号（广告户）名称列（幂等：已存在则跳过，不删列不重建表）
        for tbl in ("products", "plans"):
            pcols = {r["name"] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()}
            for name, decl in _ADV_NAME_EXTRA_COLS.items():
                if name not in pcols:
                    c.execute(f"ALTER TABLE {tbl} ADD COLUMN {name} {decl}")
        utcols = {r["name"] for r in c.execute("PRAGMA table_info(upload_targets)").fetchall()}
        for name, decl in _UPLOAD_TARGET_EXTRA_COLS.items():
            if name not in utcols:
                c.execute(f"ALTER TABLE upload_targets ADD COLUMN {name} {decl}")
        _migrate_legacy_existing_skip_records(c)
    reconcile_upload_targets_from_materials()


def _migrate_legacy_existing_skip_records(c: sqlite3.Connection) -> None:
    """迁移旧版“计划素材已存在就预跳过”的历史记录。

    现行规则：计划素材已存在也必须真实上传；平台去重按 uploaded/已存在落账，不再预跳过。
    但对旧版已经因此跳过的历史记录，不再制造新的“待回传”：当时已确认计划素材存在，
    直接按现行“平台去重视为已存在”口径归为 uploaded，并保留说明；
    计划暂停/删除/停止全域投放/授权失效等真正的跳过（message 不含“已存在”）保持原样。
    """
    note = "旧版“计划素材已存在”跳过记录，按现行规则视为已存在上传："
    try:
        rows = c.execute(
            "SELECT id, task_id, product_id, advertiser_id, ad_id, video_id, message "
            "FROM materials WHERE status='skipped_already_present' AND ("
            " message LIKE '%计划素材列表已存在%' OR message LIKE '%同计划已存在该视频%'"
            " OR message LIKE '%素材列表已存在%') "
            "AND message NOT LIKE '%全域投放授权已失效%' "
            "AND message NOT LIKE '%已暂停%' AND message NOT LIKE '%已删除%' "
            "AND message NOT LIKE '%停止全域投放%'"
        ).fetchall()
        now = _now()
        keys = set()
        for r in rows:
            orig = str(r["message"] or "")
            c.execute(
                "UPDATE materials SET status='uploaded', message=? WHERE id=?",
                (note + orig, int(r["id"])),
            )
            keys.add((
                str(r["task_id"] or ""), str(r["product_id"] or ""),
                str(r["advertiser_id"] or ""), str(r["ad_id"] or ""),
                str(r["video_id"] or ""),
            ))
        for tid, pid, adv, ad_id, vid in keys:
            c.execute(
                "UPDATE upload_targets SET status='uploaded', attempts=CASE WHEN attempts=0 THEN 1 "
                "ELSE attempts END, error='', updated_at=? WHERE task_id=? AND product_id=? "
                "AND advertiser_id=? AND ad_id=? AND video_id=? AND status='skipped_already_present'",
                (now, tid, pid, adv, ad_id, vid),
            )
    except Exception:
        # 迁移失败不能影响服务启动；旧记录保留原样
        pass
    # 修复上一版迁移已经把历史预跳过记录重置为 pending 的任务（避免待回传无故增加）
    try:
        rows_p = c.execute(
            "SELECT ut.*, t.updated_at AS task_updated_at FROM upload_targets ut "
            "JOIN tasks t ON t.id=ut.task_id WHERE ut.status='pending' "
            "AND COALESCE(ut.attempts,0)=0 AND COALESCE(ut.material_id,'')='' "
            "AND COALESCE(ut.error,'')='' AND COALESCE(ut.ignored_at,0)<=0 "
            "AND COALESCE(ut.frozen_at,0)<=0 AND COALESCE(ut.ad_id,'')!='' "
            "AND COALESCE(t.status,'')='done' AND t.stage IN ('download_done','upload_done') "
            "AND ut.updated_at > COALESCE(t.updated_at,0) + 5"
        ).fetchall()
        now = _now()
        msg_fix = "旧版“计划素材已存在”跳过记录，按现行规则视为已存在上传"
        for r in rows_p:
            tid = str(r["task_id"] or "")
            pid = str(r["product_id"] or "")
            adv = str(r["advertiser_id"] or "")
            ad_id = str(r["ad_id"] or "")
            vid = str(r["video_id"] or "")
            fp = str(r["file_path"] or "")
            c.execute(
                "UPDATE upload_targets SET status='uploaded', attempts=CASE WHEN attempts=0 THEN 1 "
                "ELSE attempts END, error='', updated_at=? WHERE id=?",
                (now, int(r["id"])),
            )
            c.execute(
                "INSERT INTO materials(task_id,product_id,file_path,file_hash,source,created_at,"
                "name,video_id,advertiser_id,status,message,ad_id,target_kind,profile) "
                "SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS ("
                " SELECT 1 FROM materials WHERE task_id=? AND product_id=? AND advertiser_id=? "
                " AND ad_id=? AND video_id=? AND status IN ('uploaded','verified','skipped_already_present'))",
                (tid, pid, fp, "", "legacy_migration", now, os.path.basename(fp), vid, adv,
                 "uploaded", msg_fix, ad_id, "plan_creative", "",
                 tid, pid, adv, ad_id, vid),
            )
    except Exception:
        pass


# ---------- tasks ----------
def create_task(task_id: str, date: str, account: str = "") -> None:
    with conn() as c:
        now = _now()
        c.execute(
            "INSERT OR REPLACE INTO tasks(id,date,status,stage,total,done,failed,created_at,updated_at,message,account) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, date, "running", "fetch", 0, 0, 0, now, now, "", str(account or "")),
        )


def update_task(task_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))


def get_task(task_id: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None


def list_tasks(limit: int = 50) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def find_task_by_date(date: str, account: str = "") -> dict | None:
    """查找同一业务日期已有取数结果的任务（用于当天任务复用，避免二次处理）。

    优先复用当天已有视频/回传记录的任务，其次才是只有取数结果的任务；
    account 参数保留兼容，不再用 products.account 匹配（该字段是千川子账号名，不是 Chrome profile）。
    """
    if not date:
        return None
    with conn() as c:
        rows = c.execute(
            "SELECT t.* FROM tasks t WHERE t.date=? ORDER BY t.created_at DESC", (date,)
        ).fetchall()
        fallback = None
        for r in rows:
            task = dict(r)
            # 失败任务不复用：允许同业务日重新取数（例如取数中途报错后重跑）
            if str(task.get("status") or "") == "failed":
                continue
            cnt = c.execute(
                "SELECT COUNT(*) AS n FROM products WHERE task_id=?", (task["id"],)
            ).fetchone()
            if not cnt or not cnt["n"]:
                continue
            if fallback is None:
                fallback = task
            vids = c.execute(
                "SELECT COUNT(*) AS n FROM videos WHERE task_id=?", (task["id"],)
            ).fetchone()
            mats = c.execute(
                "SELECT COUNT(*) AS n FROM materials WHERE task_id=?", (task["id"],)
            ).fetchone()
            if (vids and vids["n"]) or (mats and mats["n"]):
                return task
        return fallback


def find_rerun_task_by_date(date: str) -> dict | None:
    """补跑用：查找同一业务日期可补跑的任务（允许状态为 failed，只要已有取数商品）。

    优先复用已有视频/回传记录的任务；没有则取最近一个已有取数结果的任务。
    """
    if not date:
        return None
    with conn() as c:
        rows = c.execute(
            "SELECT t.* FROM tasks t WHERE t.date=? ORDER BY t.created_at DESC", (date,)
        ).fetchall()
        for r in rows:
            task = dict(r)
            cnt = c.execute(
                "SELECT COUNT(*) AS n FROM products WHERE task_id=?", (task["id"],)
            ).fetchone()
            if not cnt or not cnt["n"]:
                continue
            vids = c.execute(
                "SELECT COUNT(*) AS n FROM videos WHERE task_id=?", (task["id"],)
            ).fetchone()
            mats = c.execute(
                "SELECT COUNT(*) AS n FROM materials WHERE task_id=?", (task["id"],)
            ).fetchone()
            if (vids and vids["n"]) or (mats and mats["n"]):
                return task
        for r in rows:
            task = dict(r)
            cnt = c.execute(
                "SELECT COUNT(*) AS n FROM products WHERE task_id=?", (task["id"],)
            ).fetchone()
            if cnt and cnt["n"]:
                return task
    return None


def prepare_downloads_for_rerun(task_id: str) -> int:
    """补跑前重置未完成下载状态，让隔日刷新后的额度重新搜索/下载缺失视频。

    - 已下载到视频且状态为 complete / 旧版 done 的保留不动；
    - 本地文件已丢失的 videos 记录先清理，对应商品视为未完成下载重新补下；
    - 其余（no_data/quota_limited/partial/failed/无视频的 complete 等）重置为 pending，
      清空 download_status，允许重新查询短视频榜并补齐视频；
    - 已下载且本地文件存在的视频记录不删除，下载时按已有数量补差。
    """
    missing_pids: set = set()
    try:
        with conn() as c:
            rows = c.execute(
                "SELECT id, product_id, file_path FROM videos WHERE task_id=?",
                (str(task_id),),
            ).fetchall()
            miss = []
            for r in rows:
                fp = str(r["file_path"] or "")
                if not fp or not os.path.exists(fp):
                    miss.append(int(r["id"]))
                    pid = str(r["product_id"] or "")
                    if pid:
                        missing_pids.add(pid)
            if miss:
                c.executemany("DELETE FROM videos WHERE id=?", [(i,) for i in miss])
    except Exception:  # noqa: BLE001
        missing_pids = set()
    try:
        counts = count_videos_by_product(task_id)
    except Exception:  # noqa: BLE001
        counts = {}
    reset = 0
    for d in list_downloads(task_id):
        pid = str(d.get("product_id") or "")
        if not pid:
            continue
        cnt = int(counts.get(pid, 0) or 0)
        dls = str(d.get("download_status") or "")
        st = str(d.get("status") or "")
        if pid not in missing_pids and cnt > 0 and (dls == "complete" or (not dls and st == "done")):
            continue
        msg = ("补跑重置：本地视频文件缺失，等待重新下载缺失视频"
               if pid in missing_pids
               else "补跑重置：额度已刷新，等待重新搜索/下载缺失视频")
        upsert_download(
            task_id, pid,
            status="pending", download_status="",
            message=msg,
        )
        reset += 1
    return reset


def clear_same_date_blocking_downloads(date: str, keep_task_id: str = "") -> int:
    """补跑时清理同业务日其它任务的 no_data/failed 终态，避免同日终态继承阻止重新搜索。

    保留 complete（已真正下载完成）；返回被重置的行数。
    """
    if not date:
        return 0
    now = _now()
    with conn() as c:
        cur = c.execute(
            "UPDATE downloads SET status='pending', download_status='', message=?, updated_at=? "
            "WHERE task_id IN (SELECT id FROM tasks WHERE date=?) AND task_id<>? "
            "AND download_status IN ('no_data','failed')",
            ("补跑重置：允许同日重新搜索/下载缺失视频", now, str(date), str(keep_task_id or "")),
        )
        return int(cur.rowcount or 0)


# ---------- products ----------
def replace_products(task_id: str, products: Iterable[dict]) -> None:
    """写入取数明细。**按 (product_id, advertiser_id) 聚合**（不做商品级去重）：

    同商品在不同账户下各保留一行；同商品同账户的多条计划合并（订单/消耗/成交求和），
    避免主键冲突时后写覆盖先写、丢掉其它计划的订单。
    """
    agg: dict[tuple, dict] = {}
    for p in products:
        pid = str(p.get("product_id", ""))
        aid = str(p.get("advertiser_id", ""))
        key = (pid, aid)
        row = agg.get(key)
        if row is None:
            agg[key] = {
                "product_id": pid,
                "product_name": p.get("product_name", ""),
                "account": p.get("account", ""),
                "advertiser_id": aid,
                "advertiser_name": str(p.get("advertiser_name") or ""),
                "orders": int(p.get("orders", 0)),
                "cost": float(p.get("cost", 0)),
                "gmv": float(p.get("gmv", 0)),
            }
        else:
            row["orders"] += int(p.get("orders", 0))
            row["cost"] += float(p.get("cost", 0))
            row["gmv"] += float(p.get("gmv", 0))
            if not row.get("product_name") and p.get("product_name"):
                row["product_name"] = p.get("product_name", "")
            # 子账号名称取第一条非空值（同一 advertiser_id 名称一致）
            if not row.get("advertiser_name") and p.get("advertiser_name"):
                row["advertiser_name"] = str(p.get("advertiser_name") or "")
    with conn() as c:
        c.execute("DELETE FROM products WHERE task_id=?", (task_id,))
        c.executemany(
            "INSERT OR REPLACE INTO products(task_id,product_id,product_name,account,advertiser_id,"
            "advertiser_name,orders,cost,gmv) VALUES(?,?,?,?,?,?,?,?,?)",
            [
                (task_id, r["product_id"], r["product_name"], r["account"], r["advertiser_id"],
                 r["advertiser_name"], r["orders"], r["cost"], r["gmv"])
                for r in agg.values()
            ],
        )


def list_products(task_id: str) -> list[dict]:
    """取数商品（按商品ID去重聚合：同商品多账号/多计划合并为一行）。

    与罗盘下载/商品卡阶段的口径一致（都按 product_id 去重），结果表不再出现同商品多行。
    account/advertiser_id 取该商品订单数最多的一行作为代表。
    """
    with conn() as c:
        rows = c.execute(
            "SELECT product_id, "
            "       (SELECT p2.product_name FROM products p2 WHERE p2.task_id=p.task_id "
            "         AND p2.product_id=p.product_id ORDER BY p2.orders DESC LIMIT 1) AS product_name, "
            "       (SELECT p2.account FROM products p2 WHERE p2.task_id=p.task_id "
            "         AND p2.product_id=p.product_id ORDER BY p2.orders DESC LIMIT 1) AS account, "
            "       (SELECT p2.advertiser_id FROM products p2 WHERE p2.task_id=p.task_id "
            "         AND p2.product_id=p.product_id ORDER BY p2.orders DESC LIMIT 1) AS advertiser_id, "
            "       (SELECT p2.advertiser_name FROM products p2 WHERE p2.task_id=p.task_id "
            "         AND p2.product_id=p.product_id ORDER BY p2.orders DESC LIMIT 1) AS advertiser_name, "
            "       SUM(orders) AS orders, SUM(cost) AS cost, SUM(gmv) AS gmv "
            "FROM products p WHERE task_id=? GROUP BY product_id ORDER BY orders DESC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def list_product_advertisers(task_id: str) -> list[dict]:
    """每 (product_id, advertiser_id) 一行（**不做商品级去重**）。

    用于上传：同一商品若在多个账户下都出单，需要把素材分别回传到每个账户的视频库。
    """
    with conn() as c:
        rows = c.execute(
            "SELECT product_id, advertiser_id, MAX(product_name) AS product_name, "
            "       MAX(account) AS account, MAX(advertiser_name) AS advertiser_name, "
            "       SUM(orders) AS orders, "
            "       SUM(cost) AS cost, SUM(gmv) AS gmv "
            "FROM products WHERE task_id=? "
            "GROUP BY product_id, advertiser_id ORDER BY orders DESC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def replace_plans(task_id: str, details: Iterable[dict]) -> None:
    """写入计划明细（保留 ad_id / 净成交，按 (ad_id, product_id) 去重）。

    这是"回传到计划素材"的定位来源：aavid + ad_id + product_id。
    """
    seen: set[tuple] = set()
    rows: list[tuple] = []
    for d in details:
        ad_id = str(d.get("ad_id") or "")
        if not ad_id:
            continue
        pid = str(d.get("product_id") or "")
        key = (ad_id, pid)
        if key in seen:
            continue
        seen.add(key)
        rows.append((
            task_id, str(d.get("ebpid") or ""), str(d.get("advertiser_id") or ""),
            str(d.get("advertiser_name") or ""),
            ad_id, str(d.get("ad_name") or ""), pid, str(d.get("product_name") or ""),
            int(d.get("goods_len") or 1), int(d.get("orders") or 0), int(d.get("net_orders") or 0),
            float(d.get("cost") or 0), float(d.get("gmv") or 0), float(d.get("net_gmv") or 0),
            float(d.get("net_roi") or 0), str(d.get("refund_rate") or ""),
        ))
    with conn() as c:
        c.execute("DELETE FROM plans WHERE task_id=?", (task_id,))
        c.executemany(
            "INSERT OR REPLACE INTO plans(task_id,ebpid,advertiser_id,advertiser_name,ad_id,ad_name,product_id,"
            "product_name,goods_len,orders,net_orders,cost,gmv,net_gmv,net_roi,refund_rate) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )


def list_plans(task_id: str) -> list[dict]:
    """任务的计划明细（含 ad_id、商品ID、净成交订单数）。"""
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM plans WHERE task_id=? ORDER BY net_orders DESC, orders DESC, cost DESC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def replace_plan_products(task_id: str, rows: Iterable[dict]) -> None:
    """写入「计划 → 商品」多商品关系（按 (ad_id, product_id) 去重）。

    每行至少含 advertiser_id / ad_id / product_id；其余字段缺失按默认值处理。
    seq 表示商品在计划内的顺序（从 0 起）。
    """
    seen: set[tuple] = set()
    out: list[tuple] = []
    for r in rows:
        ad_id = str(r.get("ad_id") or "")
        pid = str(r.get("product_id") or "")
        if not ad_id or not pid:
            continue
        key = (ad_id, pid)
        if key in seen:
            continue
        seen.add(key)
        out.append((
            task_id, str(r.get("ebpid") or ""), str(r.get("advertiser_id") or ""),
            ad_id, pid, str(r.get("product_name") or ""),
            int(r.get("orders") or 0), int(r.get("net_orders") or 0),
            float(r.get("cost") or 0), float(r.get("gmv") or 0),
            int(r.get("seq") or 0),
        ))
    with conn() as c:
        c.execute("DELETE FROM plan_products WHERE task_id=?", (task_id,))
        c.executemany(
            "INSERT OR REPLACE INTO plan_products(task_id,ebpid,advertiser_id,ad_id,"
            "product_id,product_name,orders,net_orders,cost,gmv,seq) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            out,
        )


def list_plan_products(task_id: str) -> list[dict]:
    """任务的全部「计划 × 商品」行（按计划内 seq 排序）。"""
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM plan_products WHERE task_id=? ORDER BY ad_id, seq, product_id",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------- downloads ----------
def upsert_download(task_id: str, product_id: str, **fields: Any) -> None:
    fields["updated_at"] = _now()
    with conn() as c:
        existing = c.execute(
            "SELECT id FROM downloads WHERE task_id=? AND product_id=?", (task_id, product_id)
        ).fetchone()
        if existing:
            cols = ", ".join(f"{k}=?" for k in fields)
            c.execute(f"UPDATE downloads SET {cols} WHERE id=?", (*fields.values(), existing["id"]))
        else:
            base = {"task_id": task_id, "product_id": product_id, "status": "pending", "file_path": "",
                    "file_size": 0, "message": "", "shop_name": ""}
            base.update(fields)
            cols = ", ".join(base.keys())
            qs = ", ".join("?" for _ in base)
            c.execute(f"INSERT INTO downloads({cols}) VALUES({qs})", tuple(base.values()))


def list_downloads(task_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM downloads WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        return [dict(r) for r in rows]


def list_downloads_by_date(date: str) -> list[dict]:
    """同一业务日期下所有任务的下载记录（含 task_id，用于终态固定继承）。"""
    if not date:
        return []
    with conn() as c:
        rows = c.execute(
            "SELECT d.*, t.date AS task_date FROM downloads d JOIN tasks t ON t.id = d.task_id "
            "WHERE t.date=? ORDER BY d.id", (date,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_download(task_id: str, product_id: str) -> dict | None:
    """取单个商品的下载汇总行；无记录返回 None。"""
    with conn() as c:
        row = c.execute(
            "SELECT * FROM downloads WHERE task_id=? AND product_id=?", (task_id, str(product_id))
        ).fetchone()
        return dict(row) if row else None


def count_videos_by_product(task_id: str) -> dict:
    """按商品统计**已落盘视频数**（跨账号累计口径）。

    返回 {product_id: 视频条数}；没有任何视频的商品不出现在结果里。
    跨账号续下时用它计算 remaining = target - existing。
    """
    with conn() as c:
        rows = c.execute(
            "SELECT product_id, COUNT(*) AS n FROM videos WHERE task_id=? GROUP BY product_id",
            (task_id,),
        ).fetchall()
    out: dict = {}
    for r in rows:
        pid = str(r["product_id"] or "")
        if pid:
            out[pid] = int(r["n"] or 0)
    return out


def count_videos_by_product_adv(task_id: str) -> dict:
    """按 (advertiser_id, product_id) 统计已落盘视频数（子账号口径）。

    返回 {(advertiser_id, product_id): 视频条数}；历史视频 advertiser_id 为空串。
    同一商品在多个子账号下各有自己的计数，续下时按子账号各自算 remaining。
    """
    with conn() as c:
        rows = c.execute(
            "SELECT COALESCE(advertiser_id,'') AS adv, product_id, COUNT(*) AS n "
            "FROM videos WHERE task_id=? GROUP BY adv, product_id",
            (task_id,),
        ).fetchall()
    out: dict = {}
    for r in rows:
        pid = str(r["product_id"] or "")
        if pid:
            out[(str(r["adv"] or ""), pid)] = int(r["n"] or 0)
    return out


def video_stats_by_advertiser(task_id: str) -> list[dict]:
    """「子账号 → 商品 → 视频数」统计（任务详情透出用，不新增接口）。

    - 视频自带 advertiser_id 优先；
    - 历史视频 advertiser_id 为空时按 product_id 反查 products：该商品只对应一个
      子账号才归属它，对应多个时记为空串（不猜，避免串户）。
    """
    adv_name: dict = {}
    adv_by_pid: dict = {}
    for r in list_product_advertisers(task_id):
        pid = str(r.get("product_id") or "")
        adv = str(r.get("advertiser_id") or "")
        if adv and not adv_name.get(adv):
            adv_name[adv] = str(r.get("advertiser_name") or "")
        if pid and adv:
            adv_by_pid.setdefault(pid, set()).add(adv)
    with conn() as c:
        rows = c.execute(
            "SELECT product_id, COALESCE(advertiser_id,'') AS adv, "
            "       COUNT(*) AS n, COALESCE(SUM(file_size),0) AS bytes "
            "FROM videos WHERE task_id=? GROUP BY product_id, adv",
            (task_id,),
        ).fetchall()
    merged: dict = {}
    for r in rows:
        pid = str(r["product_id"] or "")
        adv = str(r["adv"] or "")
        if not adv:
            cand = adv_by_pid.get(pid) or set()
            if len(cand) == 1:
                adv = next(iter(cand))  # 唯一归属：回填
        key = (adv, pid)
        item = merged.get(key)
        if item is None:
            merged[key] = {"advertiser_id": adv,
                           "advertiser_name": adv_name.get(adv, ""),
                           "product_id": pid, "video_count": int(r["n"] or 0),
                           "video_bytes": int(r["bytes"] or 0)}
        else:
            item["video_count"] += int(r["n"] or 0)
            item["video_bytes"] += int(r["bytes"] or 0)
    return sorted(merged.values(),
                  key=lambda x: (-int(x["video_count"] or 0), x["advertiser_id"], x["product_id"]))



def update_download_status(task_id: str, product_id: str, download_status: str,
                           **fields: Any) -> None:
    """更新某商品的下载闭环状态（downloads.download_status）及其它字段。

    只写传入的字段；`download_status` 为必填（complete/partial/quota_limited/no_data/failed）。
    与 `upsert_download` 一样按 (task_id, product_id) 定位唯一行。
    """
    payload = dict(fields or {})
    payload["download_status"] = str(download_status or "")
    upsert_download(task_id, str(product_id), **payload)


def update_download_closure(task_id: str, product_id: str, *,
                            target_videos: int | None = None,
                            expected_videos: int | None = None,
                            downloaded_videos: int | None = None,
                            missing_videos: int | None = None,
                            source: str | None = None,
                            date_from: str | None = None,
                            date_to: str | None = None,
                            download_status: str | None = None,
                            **extra: Any) -> None:
    """一次性写入下载闭环的统计列（None 表示该字段不更新）。"""
    fields: dict = {}
    if target_videos is not None:
        fields["target_videos"] = int(target_videos)
    if expected_videos is not None:
        fields["expected_videos"] = int(expected_videos)
    if downloaded_videos is not None:
        fields["downloaded_videos"] = int(downloaded_videos)
    if missing_videos is not None:
        fields["missing_videos"] = int(missing_videos)
    if source is not None:
        fields["source"] = str(source or "")
    if date_from is not None:
        fields["date_from"] = str(date_from or "")
    if date_to is not None:
        fields["date_to"] = str(date_to or "")
    if download_status is not None:
        fields["download_status"] = str(download_status or "")
    fields.update(extra or {})
    if not fields:
        return
    upsert_download(task_id, str(product_id), **fields)


# ---------- videos ----------
def replace_videos(task_id: str, rows: Iterable[dict]) -> None:
    with conn() as c:
        c.execute("DELETE FROM videos WHERE task_id=?", (task_id,))
        now = _now()
        c.executemany(
            "INSERT INTO videos(task_id,product_id,video_id,author,file_path,file_size,remaining_after,watch_cnt,duration,created_at,account,shop_id,video_ref,advertiser_id,advertiser_name,video_fp) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (task_id, r.get("product_id", ""), r.get("video_id", ""), r.get("author", ""),
                 r.get("file", ""), int(r.get("size", 0)),
                 r.get("remaining_after"), r.get("watch_cnt"), r.get("duration"), now,
                 str(r.get("account", "") or ""), str(r.get("shop_id", "") or ""),
                 str(r.get("ref", "") or ""), str(r.get("advertiser_id", "") or ""),
                 str(r.get("advertiser_name", "") or ""), str(r.get("video_fp", "") or ""))
                for r in rows
            ],
        )


def append_videos(task_id: str, rows: Iterable[dict]) -> None:
    """仅追加新视频记录，不删除已有行（避免并发轮询时整表替换造成记录丢失/ID变化）。"""
    rows = list(rows)
    if not rows:
        return
    with conn() as c:
        now = _now()
        c.executemany(
            "INSERT INTO videos(task_id,product_id,video_id,author,file_path,file_size,remaining_after,watch_cnt,duration,created_at,account,shop_id,video_ref,advertiser_id,advertiser_name,video_fp) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (task_id, r.get("product_id", ""), r.get("video_id", ""), r.get("author", ""),
                 r.get("file", ""), int(r.get("size", 0)),
                 r.get("remaining_after"), r.get("watch_cnt"), r.get("duration"), now,
                 str(r.get("account", "") or ""), str(r.get("shop_id", "") or ""),
                 str(r.get("ref", "") or ""), str(r.get("advertiser_id", "") or ""),
                 str(r.get("advertiser_name", "") or ""), str(r.get("video_fp", "") or ""))
                for r in rows
            ],
        )


def update_video_meta(record_id: int, account: str = "", advertiser_name: str = "") -> bool:
    """就地补充视频记录的账号/子账号名称，不改变记录 ID。"""
    try:
        rid = int(record_id)
    except (TypeError, ValueError):
        return False
    if not rid:
        return False
    sets = []
    args: list = []
    if account:
        sets.append("account=?")
        args.append(str(account))
    if advertiser_name:
        sets.append("advertiser_name=?")
        args.append(str(advertiser_name))
    if not sets:
        return False
    with conn() as c:
        cur = c.execute(f"UPDATE videos SET {', '.join(sets)} WHERE id=?", (*args, rid))
        return bool(cur.rowcount)


def list_videos(task_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM videos WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        return [dict(r) for r in rows]


def update_video_file_path(record_id: int, file_path: str) -> bool:
    """修正单条视频记录的本地文件路径（下载根目录迁移后自动重定位）。"""
    try:
        rid = int(record_id)
    except (TypeError, ValueError):
        return False
    if not rid or not str(file_path or "").strip():
        return False
    with conn() as c:
        cur = c.execute(
            "UPDATE videos SET file_path=? WHERE id=?",
            (str(file_path), rid),
        )
        return bool(cur.rowcount)


def update_upload_target_file_paths(task_id: str, product_id: str, video_id: str,
                                    old_path: str, new_path: str) -> int:
    """视频文件重定位后同步回传目标表里的 file_path，避免自动回传继续读旧路径。"""
    if not task_id or not new_path:
        return 0
    try:
        with conn() as c:
            cur = c.execute(
                "UPDATE upload_targets SET file_path=? WHERE task_id=? AND product_id=? "
                "AND (file_path=? OR (video_id=? AND video_id!=''))",
                (str(new_path), str(task_id), str(product_id or ""),
                 str(old_path or ""), str(video_id or "")),
            )
            return int(cur.rowcount or 0)
    except Exception:  # noqa: BLE001
        return 0


def delete_video_rows_by_ids(task_id: str, record_ids: Iterable[int]) -> int:
    """只删 videos 表记录，不动磁盘文件（用于清理路径迁移遗留的重复失效行）。"""
    ids = []
    for x in record_ids or []:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    if not ids:
        return 0
    q = ",".join("?" for _ in ids)
    with conn() as c:
        cur = c.execute(
            f"DELETE FROM videos WHERE task_id=? AND id IN ({q})",
            (str(task_id), *ids),
        )
        return int(cur.rowcount or 0)


def list_videos_by_date(date: str) -> list[dict]:
    """同一业务日期下所有任务已成功下载的视频（跨任务当天去重用）。"""
    if not date:
        return []
    with conn() as c:
        rows = c.execute(
            "SELECT v.* FROM videos v JOIN tasks t ON t.id = v.task_id "
            "WHERE t.date=? ORDER BY v.id", (date,)
        ).fetchall()
        return [dict(r) for r in rows]


def list_all_videos() -> list[dict]:
    """全局视频库：跨任务列出全部视频记录（含任务日期），按最新下载倒序。"""
    with conn() as c:
        rows = c.execute(
            "SELECT v.*, t.date AS task_date FROM videos v "
            "LEFT JOIN tasks t ON t.id = v.task_id ORDER BY v.id DESC"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            fp = str(d.get("file_path") or "")
            d["file_exists"] = bool(fp and os.path.exists(fp))
            out.append(d)
        return out


def get_video_record(record_id: int) -> dict | None:
    """按 videos.id 读取单条视频记录（全局视频库用）。"""
    with conn() as c:
        row = c.execute("SELECT * FROM videos WHERE id=?", (int(record_id),)).fetchone()
        return dict(row) if row else None


def delete_video_record_by_id(record_id: int) -> dict | None:
    """按 videos.id 删除单条视频记录，返回被删记录（含 task_id/file_path 供上层删文件）。"""
    with conn() as c:
        row = c.execute(
            "SELECT id, task_id, product_id, video_id, file_path FROM videos WHERE id=?",
            (int(record_id),),
        ).fetchone()
        if not row:
            return None
        c.execute("DELETE FROM videos WHERE id=?", (int(record_id),))
        return dict(row)


def latest_video_ref(account: str, since_ts: int = 0) -> str | None:
    """取该账号最近一次成功换取地址的 video_ref（用于零消耗读取剩余额度）。"""
    if not account:
        return None
    with conn() as c:
        row = c.execute(
            "SELECT video_ref FROM videos WHERE account=? AND video_ref<>'' AND created_at>=? "
            "ORDER BY id DESC LIMIT 1",
            (str(account), int(since_ts or 0)),
        ).fetchone()
        return str(row["video_ref"]) if row and row["video_ref"] else None


def latest_video_ref_any(since_ts: int = 0) -> str | None:
    """取当天任意一条成功下载记录的 video_ref（仅用于用户主动“刷新额度”的真实探测）。"""
    with conn() as c:
        row = c.execute(
            "SELECT video_ref FROM videos WHERE video_ref<>'' AND created_at>=? "
            "ORDER BY id DESC LIMIT 1",
            (int(since_ts or 0),),
        ).fetchone()
        return str(row["video_ref"]) if row and row["video_ref"] else None


def latest_video_ref_by_shop(shop_id: str, since_ts: int = 0) -> str | None:
    """按罗盘店铺ID取 since_ts 之后成功下载记录的 video_ref。

    仅可用「当天」已换过的 ref 零消耗探测额度：跨天 ref 重查会重新扣次数，
    因此调用方必须传当天 0 点时间戳；查不到当天 ref 就不要探测。
    """
    if not shop_id:
        return None
    with conn() as c:
        row = c.execute(
            "SELECT video_ref FROM videos WHERE shop_id=? AND video_ref<>'' AND created_at>=? "
            "ORDER BY id DESC LIMIT 1",
            (str(shop_id), int(since_ts or 0)),
        ).fetchone()
        return str(row["video_ref"]) if row and row["video_ref"] else None


def stats_by_account(task_id: str) -> list[dict]:
    """按账号聚合某任务的下载/视频统计（videos/downloads 两表 LEFT 兼容）。

    返回 [{account, products, videos, bytes, done_downloads, failed_downloads, last_updated}]。
    无账号归属的旧记录统一归到 account=''。
    """
    with conn() as c:
        vrows = c.execute(
            "SELECT COALESCE(account,'') AS account, product_id, file_size, created_at "
            "FROM videos WHERE task_id=?",
            (task_id,),
        ).fetchall()
        drows = c.execute(
            "SELECT COALESCE(account,'') AS account, product_id, status, updated_at "
            "FROM downloads WHERE task_id=?",
            (task_id,),
        ).fetchall()

    agg: dict[str, dict] = {}

    def _slot(account: str) -> dict:
        key = str(account or "")
        item = agg.get(key)
        if item is None:
            item = {
                "account": key,
                "products": 0,
                "videos": 0,
                "bytes": 0,
                "done_downloads": 0,
                "failed_downloads": 0,
                "last_updated": 0,
                "_pids": set(),
            }
            agg[key] = item
        return item

    for r in vrows:
        item = _slot(r["account"])
        item["videos"] += 1
        item["bytes"] += int(r["file_size"] or 0)
        if r["product_id"]:
            item["_pids"].add(str(r["product_id"]))
        item["last_updated"] = max(item["last_updated"], int(r["created_at"] or 0))

    for r in drows:
        item = _slot(r["account"])
        if r["status"] == "done":
            item["done_downloads"] += 1
        elif r["status"] == "failed":
            item["failed_downloads"] += 1
        if r["product_id"]:
            item["_pids"].add(str(r["product_id"]))
        item["last_updated"] = max(item["last_updated"], int(r["updated_at"] or 0))

    out: list[dict] = []
    for key in sorted(agg):
        item = agg[key]
        item["products"] = len(item.pop("_pids"))
        out.append(item)
    return out


# ---------- compass_cards (罗盘商品卡指标) ----------
_CARD_NUM_KEYS = ("pay_cnt", "pay_amt", "pay_ucnt", "show_ucnt", "click_ucnt", "click_rate")


def upsert_compass_card(task_id: str, product_id: str, item: dict,
                        file_path: str = "") -> None:
    """写一行商品卡指标。item 为 download_compass 解出的 item（含 metrics/ratios/product_*）。

    metrics 取归一化后的键；数字缺失记 NULL。UNIQUE(task_id,product_id) 保证可重跑。
    """
    metrics = (item.get("metrics") or {})
    ratios = (item.get("ratios") or {})

    def _num(*keys):
        """按候选键顺序取第一个非空数字（metrics 优先，其次 ratios）。"""
        for key in keys:
            for src in (metrics, ratios):
                v = src.get(key)
                if v is None or v == "":
                    continue
                try:
                    return float(v)
                except (TypeError, ValueError):
                    continue
        return None

    cols = {
        "task_id": task_id,
        "product_id": product_id,
        "product_name": item.get("product_name", "") or "",
        "pay_cnt": _num("pay_cnt"),
        "pay_amt": _num("pay_amt"),
        "pay_ucnt": _num("pay_ucnt"),
        "show_ucnt": _num("product_show_ucnt", "show_ucnt"),
        "click_ucnt": _num("product_click_ucnt", "click_ucnt"),
        "click_rate": _num("product_click_ucnt_rate", "click_rate"),
        "detail_url": item.get("detail_url", "") or "",
        "file_path": file_path or "",
        "raw_json": json.dumps(item, ensure_ascii=False),
        "updated_at": _now(),
    }
    names = ", ".join(cols.keys())
    qs = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{k}=excluded.{k}" for k in cols if k not in ("task_id", "product_id"))
    with conn() as c:
        c.execute(f"INSERT INTO compass_cards({names}) VALUES({qs}) "
                  f"ON CONFLICT(task_id,product_id) DO UPDATE SET {updates}",
                  tuple(cols.values()))


def list_compass_cards(task_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM compass_cards WHERE task_id=? ORDER BY id", (task_id,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d.pop("raw_json", None)  # 结果表不需要原始 JSON
            out.append(d)
        return out


# ---------- materials ----------
def add_material(task_id: str, product_id: str, file_path: str, file_hash: str = "", source: str = "") -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO materials(task_id,product_id,file_path,file_hash,source,created_at) VALUES(?,?,?,?,?,?)",
            (task_id, product_id, file_path, file_hash, source, _now()),
        )


def material_exists(file_hash: str) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM materials WHERE file_hash=? LIMIT 1", (file_hash,)).fetchone() is not None


# 上传成功态（终态）：已写入这些状态的数据后续不再重复处理，也不会被失败结果降级。
_UPLOAD_SUCCESS_STATUSES = ("uploaded", "verified", "skipped_already_present")


def record_uploaded_material(task_id: str, product_id: str, file_path: str, *,
                             name: str = "", video_id: str = "", advertiser_id: str = "",
                             status: str = "", message: str = "",
                             ad_id: str = "", target_kind: str = "plan_creative",
                             profile: str = "", creative_id: str = "",
                             item_id: str = "") -> None:
    """记录/更新一次上传结果状态（状态机制，按 task+product+video_id/item_id 唯一）。

    - 成功态（uploaded/verified/skipped_already_present）为终态：再次调用直接忽略，
      不降级、不重复处理；
    - 失败/规格不符（rejected_spec / failed）可在后续重试后更新为最新状态与原因；
    - 兼容旧调用：status 为空且已有记录时保持原行为（直接返回）。
    """
    status_norm = str(status or "").strip().lower()
    with conn() as c:
        hit = None
        if video_id:
            if target_kind == "plan_creative":
                hit = c.execute(
                    "SELECT id,status FROM materials WHERE task_id=? AND product_id=? AND ad_id=? "
                    "AND video_id=? AND target_kind=? LIMIT 1",
                    (task_id, product_id, ad_id, video_id, target_kind)).fetchone()
            else:
                hit = c.execute(
                    "SELECT id,status FROM materials WHERE task_id=? AND product_id=? AND video_id=? "
                    "LIMIT 1",
                    (task_id, product_id, video_id)).fetchone()
        elif item_id:
            hit = c.execute(
                "SELECT id,status FROM materials WHERE task_id=? AND product_id=? AND ad_id=? "
                "AND item_id=? AND target_kind=? LIMIT 1",
                (task_id, product_id, ad_id, item_id, target_kind)).fetchone()
        elif creative_id:
            hit = c.execute(
                "SELECT id,status FROM materials WHERE task_id=? AND product_id=? AND ad_id=? "
                "AND creative_id=? LIMIT 1",
                (task_id, product_id, ad_id, creative_id)).fetchone()
        # 成功态落地后，清除同任务/商品/视频下「无计划归属」的旧失败占位行，
        # 避免已成功数据仍显示为失败（按计划维度的失败行会保留以便追溯）。
        if status_norm in _UPLOAD_SUCCESS_STATUSES and video_id:
            c.execute(
                "DELETE FROM materials WHERE task_id=? AND product_id=? AND video_id=? "
                "AND ad_id='' AND status NOT IN ('uploaded','verified','skipped_already_present')",
                (task_id, product_id, video_id),
            )
        if hit is not None:
            old_status = str(hit["status"] or "").strip().lower()
            # 已成功不再处理；旧调用（无 status）保持去重语义
            if old_status in _UPLOAD_SUCCESS_STATUSES or not status_norm:
                return
            c.execute(
                "UPDATE materials SET file_path=?, name=?, advertiser_id=?, status=?, message=?, "
                "ad_id=?, target_kind=?, profile=?, creative_id=?, item_id=?, created_at=? WHERE id=?",
                (file_path, name, advertiser_id, status, message, ad_id, target_kind,
                 profile, creative_id, item_id, _now(), hit["id"]),
            )
            return
        c.execute(
            "INSERT INTO materials(task_id,product_id,file_path,file_hash,source,created_at,"
            "name,video_id,advertiser_id,status,message,ad_id,target_kind,profile,creative_id,item_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, product_id, file_path, "", "qianchuan_upload", _now(),
             name, video_id, advertiser_id, status, message,
             ad_id, target_kind, profile, creative_id, item_id),
        )


def reconcile_upload_targets_from_materials(task_id: str = "") -> int:
    """把仍为 pending、但已有成功素材记录的回传目标同步为已上传/已跳过。

    历史版本可能只写入了 materials 成功记录而未同步 upload_targets，或迁移重置过目标状态；
    若不校准，前端会一直显示“待传”但回传任务又因素材已成功而不会重复提交。
    返回修复的目标条数。
    """
    fixed = 0
    try:
        with conn() as c:
            sql = ("SELECT id, task_id, product_id, advertiser_id, ad_id, video_id, file_path "
                   "FROM upload_targets WHERE status='pending' "
                   "AND COALESCE(ignored_at,0)<=0 AND COALESCE(frozen_at,0)<=0")
            args: list[Any] = []
            if task_id:
                sql += " AND task_id=?"
                args.append(str(task_id))
            rows = [dict(r) for r in c.execute(sql, tuple(args)).fetchall()]
            now = _now()
            for r in rows:
                tid = str(r["task_id"] or "")
                pid = str(r["product_id"] or "")
                adv = str(r["advertiser_id"] or "")
                ad_id = str(r["ad_id"] or "")
                vid = str(r["video_id"] or "")
                fp = str(r["file_path"] or "")
                new_st = ""
                if _material_target_match(tid, pid, adv, ad_id, ("uploaded", "verified"),
                                          video_id=vid, file_path=fp):
                    new_st = "uploaded"
                elif _material_target_match(tid, pid, adv, ad_id, ("skipped_already_present",),
                                            video_id=vid, file_path=fp):
                    new_st = "skipped_already_present"
                if not new_st:
                    continue
                c.execute(
                    "UPDATE upload_targets SET status=?, attempts=CASE WHEN attempts=0 THEN 1 "
                    "ELSE attempts END, error='', updated_at=? WHERE id=? AND status='pending'",
                    (new_st, now, int(r["id"])),
                )
                fixed += 1
    except Exception:
        return fixed
    return fixed


def material_exists_for_plan(ad_id: str, video_id: str) -> bool:
    """同一计划+视频是否已有成功素材（跨任务去重，避免重复上传/重复检查）。"""
    if not ad_id or not video_id:
        return False
    with conn() as c:
        row = c.execute(
            "SELECT 1 FROM materials WHERE ad_id=? AND video_id=? "
            "AND status IN ('uploaded','verified','skipped_already_present') LIMIT 1",
            (str(ad_id), str(video_id)),
        ).fetchone()
        return row is not None


def material_exists_for_plan_in_task(task_id: str, ad_id: str, video_id: str) -> bool:
    """当前任务内是否已有该计划+视频的成功素材记录（用于任务回传进度/前端展示）。"""
    if not task_id or not ad_id or not video_id:
        return False
    with conn() as c:
        row = c.execute(
            "SELECT 1 FROM materials WHERE task_id=? AND ad_id=? AND video_id=? "
            "AND status IN ('uploaded','verified','skipped_already_present') LIMIT 1",
            (str(task_id), str(ad_id), str(video_id)),
        ).fetchone()
        return row is not None


def _material_target_match(task_id: str, product_id: str, advertiser_id: str,
                           ad_id: str, statuses: tuple,
                           video_id: str = "", file_path: str = "") -> bool:
    """当前任务内按「商品 × 子账号 × 计划」精确匹配视频的素材记录。

    视频按 video_id 或文件名（basename）任一命中即算同一视频，与前端商品全流程口径一致；
    不允许其它商品/子账号下的同名同计划记录被误判为本组合已完成。
    """
    if not task_id:
        return False
    vid = str(video_id or "").strip()
    base = os.path.basename(str(file_path or ""))
    if not vid and base:
        vid = os.path.splitext(base)[0]
    if not vid and not base:
        return False
    ph = ",".join("?" for _ in statuses)
    sql = (
        f"SELECT video_id, file_path FROM materials WHERE task_id=? AND product_id=? "
        f"AND advertiser_id=? AND ad_id=? AND status IN ({ph})"
    )
    args = [str(task_id), str(product_id or ""), str(advertiser_id or ""),
            str(ad_id or ""), *[str(s) for s in statuses]]
    with conn() as c:
        rows = c.execute(sql, tuple(args)).fetchall()
    for r in rows:
        if vid and str(r["video_id"] or "") == vid:
            return True
        if base and os.path.basename(str(r["file_path"] or "")) == base:
            return True
    return False


def material_ok_for_target(task_id: str, product_id: str, advertiser_id: str,
                           ad_id: str, video_id: str = "", file_path: str = "") -> bool:
    """当前任务内该「子账号 × 商品 × 计划 × 视频」是否已有成功素材记录。"""
    return _material_target_match(
        task_id, product_id, advertiser_id, ad_id,
        ("uploaded", "verified", "skipped_already_present"),
        video_id=video_id, file_path=file_path,
    )


def material_no_plan_recorded(task_id: str, product_id: str, advertiser_id: str,
                              video_id: str = "", file_path: str = "") -> bool:
    """当前任务内该「子账号 × 商品 × 视频」是否已记录过无有单计划的失败原因（ad_id 为空）。"""
    return _material_target_match(
        task_id, product_id, advertiser_id, "",
        ("failed", "rejected_spec", "no_plan"),
        video_id=video_id, file_path=file_path,
    )


def list_materials(task_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT product_id, file_path, name, video_id, advertiser_id, status, message, created_at, "
            "ad_id, target_kind, creative_id, item_id "
            "FROM materials WHERE task_id=? ORDER BY created_at DESC", (task_id,)).fetchall()
        return [dict(r) for r in rows]


# ---------- upload_targets (持久化回传目标队列) ----------
# 不再重试的终态：成功态 + 规格不符 + 无计划。upsert 不允许把它们降级回 pending/running/failed。
_UPLOAD_TARGET_OK_STATUSES = _UPLOAD_SUCCESS_STATUSES
_UPLOAD_TARGET_LOCKED_STATUSES = _UPLOAD_SUCCESS_STATUSES + ("rejected_spec", "no_plan")
_UPLOAD_ISSUE_STATUSES = ("failed", "rejected_spec", "no_plan")


def _norm_upload_target_status(status: Any) -> str:
    """状态归一（小写去空白）；空值默认 pending。"""
    return str(status or "").strip().lower() or "pending"


# ---------- 异常自愈台账/分类辅助 ----------
def get_issue_retry_count(task_id: str, product_id: str, video_id: str,
                          kind: str = "redownload") -> int:
    """读取某任务/商品/视频在指定类别下的自动重试次数（默认自动重下次数）。"""
    if not task_id or not product_id or not video_id:
        return 0
    with conn() as c:
        row = c.execute(
            "SELECT count FROM issue_retries WHERE task_id=? AND product_id=? AND video_id=? AND kind=?",
            (str(task_id), str(product_id), str(video_id), str(kind or "redownload")),
        ).fetchone()
        return int(row["count"] or 0) if row else 0


def bump_issue_retry_count(task_id: str, product_id: str, video_id: str,
                           kind: str = "redownload") -> int:
    """自动重试/重下次数 +1，返回累加后的次数。"""
    now = _now()
    k = str(kind or "redownload")
    with conn() as c:
        row = c.execute(
            "SELECT count FROM issue_retries WHERE task_id=? AND product_id=? AND video_id=? AND kind=?",
            (str(task_id), str(product_id), str(video_id), k),
        ).fetchone()
        if row is None:
            c.execute(
                "INSERT INTO issue_retries(task_id,product_id,video_id,kind,count,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (str(task_id), str(product_id), str(video_id), k, 1, now),
            )
            return 1
        cnt = int(row["count"] or 0) + 1
        c.execute(
            "UPDATE issue_retries SET count=?, updated_at=? WHERE task_id=? AND product_id=? "
            "AND video_id=? AND kind=?",
            (cnt, now, str(task_id), str(product_id), str(video_id), k),
        )
        return cnt


def list_issue_retries(task_id: str) -> dict[tuple, int]:
    """一次取出某任务全部重试台账：{(product_id, video_id, kind): count}。"""
    with conn() as c:
        rows = c.execute(
            "SELECT product_id, video_id, kind, count FROM issue_retries WHERE task_id=?",
            (str(task_id),),
        ).fetchall()
    return {
        (str(r["product_id"] or ""), str(r["video_id"] or ""), str(r["kind"] or "")):
            int(r["count"] or 0)
        for r in rows
    }


def clear_issue_retries(task_id: str, product_id: str = "", video_id: str = "",
                        kind: str = "") -> int:
    """清理重试台账（人工解除冻结时重置上限，让该视频可再走一次自动补下/重试）。"""
    sql = "DELETE FROM issue_retries WHERE task_id=?"
    args: list[Any] = [str(task_id)]
    if product_id:
        sql += " AND product_id=?"
        args.append(str(product_id))
    if video_id:
        sql += " AND video_id=?"
        args.append(str(video_id))
    if kind:
        sql += " AND kind=?"
        args.append(str(kind))
    with conn() as c:
        cur = c.execute(sql, tuple(args))
        return int(cur.rowcount or 0)


def _classify_target(task_id: str, product_id: str, video_id: str, status: str,
                     error: str, file_path: str = "", retry_count: int = 0,
                     retries: dict | None = None) -> dict:
    """按状态/错误信息归类回传异常（A/B/C/D），结合该视频已自动重下次数与目标已重试次数。"""
    if retries is not None:
        rc = int(retries.get((str(product_id), str(video_id), "redownload"), 0))
    else:
        rc = get_issue_retry_count(task_id, product_id, video_id, "redownload")
    return issue_rules.classify_upload_issue(
        status, error,
        file_exists=bool(file_path and os.path.exists(str(file_path))),
        redownload_count=rc,
        retry_count=retry_count,
    )


def _issue_columns(cls: dict | None, now: int, retry_count: int = 0) -> tuple:
    """生成写入 issue_type/issue_code/issue_action/frozen_reason/frozen_at/retry_count/last_attempt_at 的值。"""
    if not cls:
        return ("", "", "", "", 0, retry_count, 0)
    return (
        cls.get("issue_type") or "",
        cls.get("issue_code") or "",
        cls.get("action") or "",
        cls.get("frozen_reason") or "",
        now if cls.get("frozen") else 0,
        retry_count,
        now,
    )


def upsert_upload_targets(rows: Iterable[dict]) -> int:
    """按唯一键 (task_id, product_id, ad_id, video_id) 幂等 upsert 回传目标。

    - 新行默认 status='pending'、attempts=0；
    - 已有成功终态（uploaded/verified/skipped_already_present）不被后续写入降级/覆盖；
      终态 rejected_spec/no_plan 也不会被降级为 pending/running/failed；
    - 已冻结目标（frozen_at>0）不被自动写入改写，只能经人工解除冻结/重置恢复；
    - 失败/规格不符/无计划写入时自动按消息归类 A/B/C/D 并落库 issue_type/frozen；
    - 缺 task_id/product_id/video_id 的行直接跳过；
    - 显式 SELECT + UPDATE/INSERT（不依赖 UPSERT 语法），兼容各版本 SQLite。
    返回实际写入（插入 + 更新）的行数。
    """
    now = _now()
    written = 0
    with conn() as c:
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            task_id = str(r.get("task_id") or "")
            product_id = str(r.get("product_id") or "")
            ad_id = str(r.get("ad_id") or "")
            video_id = str(r.get("video_id") or "")
            if not task_id or not product_id or not video_id:
                continue
            status = _norm_upload_target_status(r.get("status"))
            advertiser_id = str(r.get("advertiser_id") or "")
            advertiser_name = str(r.get("advertiser_name") or "")
            file_path = str(r.get("file_path") or "")
            material_id = str(r.get("material_id") or "")
            error = str(r.get("error") or "")

            hit = c.execute(
                "SELECT id, status, advertiser_id, advertiser_name, file_path, frozen_at, retry_count "
                "FROM upload_targets WHERE task_id=? AND product_id=? AND ad_id=? AND video_id=?",
                (task_id, product_id, ad_id, video_id),
            ).fetchone()
            if hit is None:
                retry_count = int(r.get("retry_count") or 0)
                cls = None
                if status in _UPLOAD_ISSUE_STATUSES:
                    cls = _classify_target(task_id, product_id, video_id, status, error,
                                           file_path, retry_count=retry_count)
                cols = _issue_columns(cls, now, retry_count=retry_count)
                c.execute(
                    "INSERT INTO upload_targets(task_id,product_id,advertiser_id,advertiser_name,"
                    "ad_id,video_id,file_path,status,attempts,material_id,error,updated_at,"
                    "issue_type,issue_code,issue_action,frozen_reason,frozen_at,retry_count,last_attempt_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (task_id, product_id, advertiser_id, advertiser_name, ad_id, video_id,
                     file_path, status, int(r.get("attempts") or 0), material_id, error, now,
                     cols[0], cols[1], cols[2], cols[3], cols[4], cols[5], cols[6]),
                )
                written += 1
                if status in _UPLOAD_TARGET_OK_STATUSES:
                    c.execute(
                        "DELETE FROM upload_targets WHERE task_id=? AND product_id=? AND advertiser_id=? "
                        "AND ad_id='' AND status IN ('failed','rejected_spec','no_plan')",
                        (task_id, product_id, advertiser_id),
                    )
                continue

            old_status = _norm_upload_target_status(hit["status"])
            # 成功终态：永不被覆盖（不降级、不丢 material_id）
            if old_status in _UPLOAD_TARGET_OK_STATUSES:
                continue
            # 冻结项：不自动改写（仅人工解除冻结/重置可恢复），避免被后续 upsert 重新放回队列
            if int(hit["frozen_at"] or 0) > 0:
                continue
            # 该商品/子账号已有成功目标时，清理同侧「无计划专属」旧失败占位行
            if status in _UPLOAD_TARGET_OK_STATUSES:
                c.execute(
                    "DELETE FROM upload_targets WHERE task_id=? AND product_id=? AND advertiser_id=? "
                    "AND ad_id='' AND id<>? AND status IN ('failed','rejected_spec','no_plan')",
                    (task_id, product_id, advertiser_id, hit["id"]),
                )
            # 其余终态（rejected_spec/no_plan）不被回写为过程态/失败态
            if old_status in _UPLOAD_TARGET_LOCKED_STATUSES and status in (
                "pending", "running", "failed",
            ):
                continue
            retry_count = int(hit["retry_count"] or 0)
            cls = None
            if status in _UPLOAD_ISSUE_STATUSES:
                cls = _classify_target(task_id, product_id, video_id, status, error,
                                       file_path, retry_count=retry_count)
            cols = _issue_columns(cls, now, retry_count=retry_count)
            c.execute(
                "UPDATE upload_targets SET advertiser_id=?, advertiser_name=?, file_path=?, "
                "status=?, material_id=?, error=?, updated_at=?, "
                "issue_type=?, issue_code=?, issue_action=?, frozen_reason=?, frozen_at=?, "
                "retry_count=?, last_attempt_at=? WHERE id=?",
                (advertiser_id or str(hit["advertiser_id"] or ""),
                 advertiser_name or str(hit["advertiser_name"] or ""),
                 file_path or str(hit["file_path"] or ""),
                 status, material_id, error, now,
                 cols[0], cols[1], cols[2], cols[3], cols[4], cols[5], cols[6], hit["id"]),
            )
            written += 1
    return written


def list_upload_targets(task_id: str, product_id: str | None = None,
                        statuses: Iterable[str] | None = None) -> list[dict]:
    """列出某任务的回传目标（可按商品 / 状态集合过滤），按 id 升序。"""
    sql = "SELECT * FROM upload_targets WHERE task_id=?"
    args: list[Any] = [str(task_id)]
    if product_id:
        sql += " AND product_id=?"
        args.append(str(product_id))
    if statuses:
        wanted = [_norm_upload_target_status(s) for s in statuses if str(s or "").strip()]
        if wanted:
            sql += " AND status IN (%s)" % ",".join("?" for _ in wanted)
            args.extend(wanted)
    sql += " ORDER BY id"
    with conn() as c:
        rows = c.execute(sql, tuple(args)).fetchall()
        return [dict(r) for r in rows]


def reset_running_upload_targets(task_id: str | None = None) -> int:
    """把 running 改回 pending（仅进程重启恢复用，不增加 attempts）；返回重置行数。

    task_id 为空时重置全表。
    """
    now = _now()
    with conn() as c:
        if task_id:
            cur = c.execute(
                "UPDATE upload_targets SET status='pending', updated_at=? "
                "WHERE status='running' AND task_id=?",
                (now, str(task_id)),
            )
        else:
            cur = c.execute(
                "UPDATE upload_targets SET status='pending', updated_at=? WHERE status='running'",
                (now,),
            )
        return int(cur.rowcount or 0)


def reset_failed_upload_targets(task_id: str) -> int:
    """用户显式再次「一键开始/补跑」时，把未冻结的 failed 目标恢复为 pending 且 attempts=0。

    成功终态（uploaded/verified/skipped_already_present）与 rejected_spec/no_plan 不受影响；
    冻结项（frozen_at>0，C/D 类）不自动重试，需经人工「解除冻结并重试」处理。
    """
    now = _now()
    with conn() as c:
        cur = c.execute(
            "UPDATE upload_targets SET status='pending', attempts=0, retry_count=0, error='', "
            "issue_type='', issue_code='', issue_action='', frozen_reason='', frozen_at=0, updated_at=? "
            "WHERE task_id=? AND status='failed' AND COALESCE(frozen_at,0)=0 "
            "AND COALESCE(ignored_at,0)=0",
            (now, str(task_id)),
        )
        return int(cur.rowcount or 0)


def reset_upload_issue_targets(task_id: str, include_failed: bool = True) -> int:
    """人工「重置异常回传项」：把 failed/rejected_spec 目标恢复 pending/attempts=0。

    - 成功终态不动；
    - 无计划占位行（ad_id='' 的 no_plan/failed/rejected_spec）直接删除，避免空计划被再次领取；
    - 同时清除冻结标记/异常分类/重试次数（人工显式重置即解除冻结）；
    - 返回恢复/清理的目标行数。
    """
    now = _now()
    wanted = ["rejected_spec", "no_plan"] + (["failed"] if include_failed else [])
    ph = ",".join("?" for _ in wanted)
    with conn() as c:
        cur_del = c.execute(
            f"DELETE FROM upload_targets WHERE task_id=? AND ad_id='' "
            f"AND COALESCE(ignored_at,0)=0 AND status IN ({ph})",
            tuple([str(task_id)] + wanted),
        )
        cur = c.execute(
            f"UPDATE upload_targets SET status='pending', attempts=0, retry_count=0, error='', "
            f"issue_type='', issue_code='', issue_action='', frozen_reason='', frozen_at=0, updated_at=? "
            f"WHERE task_id=? AND ad_id<>'' AND COALESCE(ignored_at,0)=0 AND status IN ({ph})",
            tuple([now, str(task_id)] + wanted),
        )
        return int(cur.rowcount or 0) + int(cur_del.rowcount or 0)


def reset_upload_issue_materials(task_id: str) -> int:
    """人工「重置异常回传项」：把旧失败/规格不符素材状态改为 empty，等待重新回传覆盖。"""
    now = _now()
    with conn() as c:
        cur = c.execute(
            "UPDATE materials SET status='empty', message='已重置异常状态，等待重新回传', created_at=? "
            "WHERE task_id=? AND status IN ('failed','rejected_spec','no_plan')",
            (now, str(task_id)),
        )
        return int(cur.rowcount or 0)


def reset_upload_materials_for_issue(task_id: str, product_id: str, video_id: str,
                                     advertiser_id: str = "", ad_id: str = "",
                                     match_scope: bool = False, message: str = "",
                                     ) -> int:
    """只重置某条/某视频异常对应的失败素材记录为 empty（自动自愈用，不误清冻结项）。

    match_scope=True 时按 商品×子账号×计划×视频 精确匹配；否则按 商品×视频 全范围匹配
    （用于损坏视频移除或仅能从商品全流程定位到的历史失败记录）。
    """
    if not task_id or not product_id or not video_id:
        return 0
    now = _now()
    msg = str(message or "异常自愈重跑：已重置等待重试")
    sql = (
        "UPDATE materials SET status='empty', message=?, created_at=? "
        "WHERE task_id=? AND product_id=? AND video_id=? "
        "AND status IN ('failed','rejected_spec','no_plan')"
    )
    args: list[Any] = [msg, now, str(task_id), str(product_id), str(video_id)]
    if match_scope:
        sql += " AND advertiser_id=? AND ad_id=?"
        args.extend([str(advertiser_id or ""), str(ad_id or "")])
    with conn() as c:
        cur = c.execute(sql, tuple(args))
        return int(cur.rowcount or 0)


def freeze_upload_target(target_id: int, issue_type: str, issue_code: str,
                         issue_action: str, frozen_reason: str) -> bool:
    """把目标标记为冻结（C/D 类）：保留原状态与错误信息，只补异常分类与冻结标记。"""
    if not target_id:
        return False
    now = _now()
    with conn() as c:
        cur = c.execute(
            "UPDATE upload_targets SET issue_type=?, issue_code=?, issue_action=?, "
            "frozen_reason=?, frozen_at=CASE WHEN COALESCE(frozen_at,0)>0 THEN frozen_at ELSE ? END, "
            "updated_at=? WHERE id=?",
            (str(issue_type or ""), str(issue_code or ""), str(issue_action or ""),
             str(frozen_reason or ""), now, now, int(target_id)),
        )
        return bool(cur.rowcount)


def reset_target_auto_retry(target_id: int, retry_count: int) -> bool:
    """异常自愈重跑：把可自愈目标（A/B）恢复 pending 并记录重试次数（不越过次数上限）。"""
    if not target_id:
        return False
    now = _now()
    with conn() as c:
        cur = c.execute(
            "UPDATE upload_targets SET status='pending', attempts=0, error='', "
            "issue_type='', issue_code='', issue_action='', frozen_reason='', frozen_at=0, "
            "retry_count=?, updated_at=? WHERE id=?",
            (int(retry_count or 0), now, int(target_id)),
        )
        return bool(cur.rowcount)


def delete_upload_targets_for_video(task_id: str, product_id: str, video_id: str) -> int:
    """删除某视频的全部回传目标（损坏/缺失视频移除后，等待补跑下载重新生成目标）。"""
    if not task_id or not product_id or not video_id:
        return 0
    with conn() as c:
        cur = c.execute(
            "DELETE FROM upload_targets WHERE task_id=? AND product_id=? AND video_id=?",
            (str(task_id), str(product_id), str(video_id)),
        )
        return int(cur.rowcount or 0)


def unfreeze_upload_targets(task_id: str, filters: list[dict] | None = None) -> list[dict]:
    """人工解除冻结并重试：把冻结目标恢复为待回传。

    - filters 为空/None：解除该任务全部冻结项；否则按每项给出的
      product_id / advertiser_id / ad_id / video_id 过滤（空字段视为通配）；
    - 已忽略/归档（ignored_at>0）的冻结项不自动参与解除，保持归档；
    - 无计划占位行（ad_id=''）直接删除，等待重新展开真实计划目标；
    - 返回被解除冻结的目标行（含原状态/异常分类，供调用方清理素材记录/重试台账）。
    """
    now = _now()
    with conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM upload_targets WHERE task_id=? AND COALESCE(frozen_at,0)>0 "
            "AND COALESCE(ignored_at,0)=0 ORDER BY id",
            (str(task_id),),
        ).fetchall()]
        matched: list[dict] = []
        want = [f for f in (filters or []) if isinstance(f, dict)]
        for r in rows:
            if want:
                ok = False
                for f in want:
                    def _eq(key: str) -> bool:
                        v = str(f.get(key) or "")
                        return (not v) or (str(r.get(key) or "") == v)
                    if (_eq("product_id") and _eq("advertiser_id")
                            and _eq("ad_id") and _eq("video_id")):
                        ok = True
                        break
                if not ok:
                    continue
            matched.append(r)
        for r in matched:
            if not str(r.get("ad_id") or ""):
                c.execute("DELETE FROM upload_targets WHERE id=?", (int(r["id"]),))
            else:
                c.execute(
                    "UPDATE upload_targets SET status='pending', attempts=0, retry_count=0, error='', "
                    "issue_type='', issue_code='', issue_action='', frozen_reason='', frozen_at=0, "
                    "ignored_at=0, last_attempt_at=0, updated_at=? WHERE id=?",
                    (now, int(r["id"])),
                )
        return matched


def dismiss_upload_targets(task_id: str, filters: list[dict] | None = None,
                           issue_codes: list[str] | None = None) -> list[dict]:
    """忽略/归档冻结目标（如已删除计划）：保留记录但不再出现在异常/待处理清单。

    - 仅处理已冻结且未忽略的行；
    - issue_codes 非空时只归档指定分类（默认由调用方传计划不可用分类）；
    - filters 为空匹配全部；否则按 product_id/advertiser_id/ad_id/video_id 通配匹配；
    - 返回被归档的目标行。
    """
    now = _now()
    codes = {str(x) for x in (issue_codes or []) if str(x or "").strip()}
    with conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM upload_targets WHERE task_id=? AND COALESCE(frozen_at,0)>0 "
            "AND COALESCE(ignored_at,0)=0 ORDER BY id",
            (str(task_id),),
        ).fetchall()]
        want = [f for f in (filters or []) if isinstance(f, dict)]
        matched: list[dict] = []
        for r in rows:
            if codes and str(r.get("issue_code") or "") not in codes:
                continue
            if want:
                ok = False
                for f in want:
                    def _eq(key: str) -> bool:
                        v = str(f.get(key) or "")
                        return (not v) or (str(r.get(key) or "") == v)
                    if (_eq("product_id") and _eq("advertiser_id")
                            and _eq("ad_id") and _eq("video_id")):
                        ok = True
                        break
                if not ok:
                    continue
            matched.append(r)
        for r in matched:
            c.execute(
                "UPDATE upload_targets SET ignored_at=?, updated_at=? WHERE id=?",
                (now, now, int(r["id"])),
            )
            r["ignored_at"] = now
            r["updated_at"] = now
        return matched


def skip_upload_targets(task_id: str, filters: list[dict] | None = None,
                        message: str = "") -> list[dict]:
    """把计划已暂停/已删除/已停止全域投放的目标标记为「已跳过」（不计失败）。

    - 仅处理未成功、未忽略的行（含冻结失败项）：
      状态置 skipped_already_present，清空失败/冻结/异常分类/重试次数；
    - filters 为空匹配全部；否则按 product_id/advertiser_id/ad_id/video_id 通配匹配；
    - 返回被标记跳过的目标行（供调用方同步素材记录为跳过）。
    """
    now = _now()
    msg = str(message or "计划已暂停/已删除/已停止全域投放，已跳过（不计失败）")
    want = [f for f in (filters or []) if isinstance(f, dict)]
    with conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM upload_targets WHERE task_id=? AND COALESCE(ignored_at,0)=0 "
            "ORDER BY id", (str(task_id),),
        ).fetchall()]
        matched: list[dict] = []
        for r in rows:
            st = _norm_upload_target_status(r.get("status"))
            if st in _UPLOAD_TARGET_OK_STATUSES:
                continue
            if want:
                ok = False
                for f in want:
                    def _eq(key: str) -> bool:
                        v = str(f.get(key) or "")
                        return (not v) or (str(r.get(key) or "") == v)
                    if (_eq("product_id") and _eq("advertiser_id")
                            and _eq("ad_id") and _eq("video_id")):
                        ok = True
                        break
                if not ok:
                    continue
            matched.append(r)
        for r in matched:
            c.execute(
                "UPDATE upload_targets SET status='skipped_already_present', attempts=0, "
                "retry_count=0, error=?, material_id='', issue_type='', issue_code='', "
                "issue_action='', frozen_reason='', frozen_at=0, ignored_at=0, updated_at=? "
                "WHERE id=?",
                (msg, now, int(r["id"])),
            )
        return matched


def is_source_video_frozen(task_id: str, product_id: str, video_id: str) -> bool:
    """下载阶段判断：该源视频是否已因坏片重下仍不完整被冻结（避免重复下载坏片）。"""
    if not task_id or not product_id or not video_id:
        return False
    with conn() as c:
        row = c.execute(
            "SELECT 1 FROM upload_targets WHERE task_id=? AND product_id=? AND video_id=? "
            "AND COALESCE(frozen_at,0)>0 AND COALESCE(ignored_at,0)=0 "
            "AND issue_code='D_CORRUPT_REPEAT' LIMIT 1",
            (str(task_id), str(product_id), str(video_id)),
        ).fetchone()
        return row is not None


def claim_upload_targets(task_id: str, limit: int = 200, *, max_attempts: int = 3,
                         include_failed: bool = True) -> list[dict]:
    """原子领取待回传目标：状态置 running、attempts+1，返回领取到的行。

    默认领取 pending，或 failed 且 attempts < max_attempts 的未冻结行
    （rejected_spec/no_plan/冻结项不领取）；include_failed=False 时只领取 pending
    （动态并发补位时使用，避免刚失败的记录被同一轮无限立即重领）。
    单事务内 BEGIN IMMEDIATE 先锁写再读改，避免多线程/多进程重复领取。
    """
    lim = max(1, int(limit))
    now = _now()
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if include_failed:
            rows = c.execute(
                "SELECT * FROM upload_targets WHERE task_id=? AND COALESCE(frozen_at,0)=0 "
                "AND COALESCE(ignored_at,0)=0 "
                "AND (status='pending' OR (status='failed' AND attempts<?)) "
                "ORDER BY id LIMIT ?",
                (str(task_id), int(max_attempts), lim),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM upload_targets WHERE task_id=? AND COALESCE(frozen_at,0)=0 "
                "AND COALESCE(ignored_at,0)=0 AND status='pending' "
                "ORDER BY id LIMIT ?",
                (str(task_id), lim),
            ).fetchall()
        out: list[dict] = []
        for r in rows:
            c.execute(
                "UPDATE upload_targets SET status='running', attempts=attempts+1, updated_at=? "
                "WHERE id=?",
                (now, r["id"]),
            )
            d = dict(r)
            d["status"] = "running"
            d["attempts"] = int(d.get("attempts") or 0) + 1
            d["updated_at"] = now
            out.append(d)
        return out


def mark_upload_target(id: int, status: str, error: str = "", material_id: str = "",
                       update_attempts: bool = False) -> bool:
    """更新单条回传目标的终态/错误/素材ID；行不存在或已是成功终态时返回 False。

    - 已是成功终态（uploaded/verified/skipped_already_present）的行不再被改写（不降级）；
    - 冻结行不再被自动结果改写（避免并发/重复消费改变冻结态）；
    - 非成功结果（failed/rejected_spec）自动归类 A/B/C/D 并落库 issue_type/frozen；
    - update_attempts=True 时 attempts+1（默认 False，因为 claim 时已计数）。
    """
    status_norm = _norm_upload_target_status(status)
    if not str(status or "").strip():
        return False
    now = _now()
    with conn() as c:
        hit = c.execute(
            "SELECT id, status, task_id, product_id, video_id, file_path, retry_count, frozen_at "
            "FROM upload_targets WHERE id=?", (int(id),)
        ).fetchone()
        if hit is None:
            return False
        old_status = _norm_upload_target_status(hit["status"])
        if old_status in _UPLOAD_TARGET_OK_STATUSES:
            return False
        if int(hit["frozen_at"] or 0) > 0 and status_norm not in _UPLOAD_TARGET_OK_STATUSES:
            return False
        retry_count = int(hit["retry_count"] or 0)
        cls = None
        if status_norm in _UPLOAD_ISSUE_STATUSES:
            cls = _classify_target(
                str(hit["task_id"] or ""), str(hit["product_id"] or ""),
                str(hit["video_id"] or ""), status_norm, error,
                str(hit["file_path"] or ""), retry_count=retry_count,
            )
        cols = _issue_columns(cls, now, retry_count=retry_count)
        sets = (
            "status=?, error=?, material_id=?, updated_at=?, "
            "issue_type=?, issue_code=?, issue_action=?, frozen_reason=?, frozen_at=?, "
            "retry_count=?, last_attempt_at=?"
        )
        params: list[Any] = [
            status_norm, str(error or ""), str(material_id or ""), now,
            cols[0], cols[1], cols[2], cols[3], cols[4], cols[5], cols[6],
        ]
        if update_attempts:
            sets += ", attempts=attempts+1"
        params.append(int(id))
        c.execute(f"UPDATE upload_targets SET {sets} WHERE id=?", tuple(params))
        return True


def upload_targets_summary(task_id: str, product_id: str | None = None) -> dict:
    """按状态桶计数回传目标。

    返回 dict，固定键：pending, running, uploaded, skipped, rejected_spec, failed, no_plan, total。
    uploaded 含 uploaded/verified；skipped 含 skipped_already_present/skipped。
    """
    summary = {
        "pending": 0, "running": 0, "uploaded": 0, "skipped": 0,
        "rejected_spec": 0, "failed": 0, "no_plan": 0, "total": 0,
    }
    sql = "SELECT status, COUNT(*) AS n FROM upload_targets WHERE task_id=? AND COALESCE(ignored_at,0)=0"
    args: list[Any] = [str(task_id)]
    if product_id:
        sql += " AND product_id=?"
        args.append(str(product_id))
    sql += " GROUP BY status"
    with conn() as c:
        rows = c.execute(sql, tuple(args)).fetchall()
    for r in rows:
        st = _norm_upload_target_status(r["status"])
        n = int(r["n"] or 0)
        summary["total"] += n
        if st in ("uploaded", "verified"):
            summary["uploaded"] += n
        elif st in ("skipped_already_present", "skipped"):
            summary["skipped"] += n
        elif st in ("pending", "running", "rejected_spec", "failed", "no_plan"):
            summary[st] += n
        else:
            summary["failed"] += n
    return summary


# ---------- quota ----------
# 9999 是平台占位哨兵值，不是真实额度；真实返回的数值原样保存/展示，占位值不入库不展示。
_QUOTA_SENTINEL_MIN = 9999


def _quota_value_valid(remaining, allow_high: bool = False) -> bool:
    try:
        v = int(remaining)
    except (TypeError, ValueError):
        return False
    if v < 0:
        return False
    return allow_high or v < _QUOTA_SENTINEL_MIN


def record_quota(login_name: str, remaining: int, kind: str = "preview", note: str = "") -> None:
    # 实际真实数值原样入库；9999 等占位值不入库，避免前端展示杜撰数据
    if not _quota_value_valid(remaining):
        return
    with conn() as c:
        c.execute(
            "INSERT INTO quota_ledger(login_name,kind,remaining,observed_at,note) VALUES(?,?,?,?,?)",
            (login_name, kind, int(remaining), _now(), note),
        )


def record_quota_unknown(login_name: str, kind: str = "preview", note: str = "") -> None:
    """记录一次「已实测但接口未返回实际额度」（remaining=-1 哨兵）。

    用于覆盖旧错误/过期台账（例如竞品查看额度被误记成 10），避免前端继续把历史残留
    数字展示为当前额度；展示层会把 -1 归一为 None（不展示数字）。
    """
    if not login_name:
        return
    with conn() as c:
        c.execute(
            "INSERT INTO quota_ledger(login_name,kind,remaining,observed_at,note) VALUES(?,?,?,?,?)",
            (login_name, kind, -1, _now(), note),
        )


_QUOTA_VALID_SQL = f"remaining>=0 AND remaining<{_QUOTA_SENTINEL_MIN}"
_QUOTA_LATEST_SQL = f"remaining>=-1 AND remaining<{_QUOTA_SENTINEL_MIN}"


def latest_quota(login_name: str, kind: str = "preview") -> int | None:
    with conn() as c:
        row = c.execute(
            f"SELECT remaining FROM quota_ledger WHERE login_name=? AND kind=? "
            f"AND {_QUOTA_VALID_SQL} ORDER BY observed_at DESC, id DESC LIMIT 1",
            (login_name, kind),
        ).fetchone()
        return row["remaining"] if row else None


def quota_history(login_name: str, kind: str = "preview", limit: int = 20) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            f"SELECT * FROM quota_ledger WHERE login_name=? AND kind=? "
            f"AND {_QUOTA_VALID_SQL} ORDER BY observed_at DESC, id DESC LIMIT ?",
            (login_name, kind, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def latest_quota_meta(login_name: str, kind: str = "preview") -> dict | None:
    """最近一条有效额度记录（含 remaining/observed_at/note）；无记录返回 None。"""
    with conn() as c:
        row = c.execute(
            f"SELECT remaining, observed_at, note FROM quota_ledger "
            f"WHERE login_name=? AND kind=? AND {_QUOTA_VALID_SQL} "
            f"ORDER BY observed_at DESC, id DESC LIMIT 1",
            (login_name, kind),
        ).fetchone()
        return dict(row) if row else None


def latest_quota_many(keys: Iterable[str], kind: str = "preview") -> dict[str, dict]:
    """批量读取多个额度键的最新一条有效记录，避免额度视图 N+1 查询。

    返回 {key: {"remaining": int, "observed_at": int, "note": str}}；无记录的键不出现。
    """
    wanted = [str(k) for k in (keys or []) if k]
    if not wanted:
        return {}
    out: dict[str, dict] = {}
    with conn() as c:
        # SQLite 变量上限约 999；本场景键数很小，直接 IN。
        placeholders = ",".join("?" for _ in wanted)
        rows = c.execute(
            f"SELECT login_name, remaining, observed_at, note FROM quota_ledger "
            f"WHERE kind=? AND {_QUOTA_LATEST_SQL} AND login_name IN ({placeholders}) "
            f"ORDER BY observed_at ASC, id ASC",
            (kind, *wanted),
        ).fetchall()
    # 按时间升序遍历，后写覆盖前写 → 最终保留每个键最新一条（含 -1 未知状态，
    # 这样一次“接口未返回实际值”的实测能覆盖掉旧错误数字，不会展示残留的假额度）。
    for r in rows:
        rem = r["remaining"]
        out[str(r["login_name"])] = {
            "remaining": (None if int(rem) < 0 else rem),
            "observed_at": r["observed_at"],
            "note": r["note"] or "",
        }
    return out


# ---------- 账号切换事件 ----------
def record_switch_event(task_id: str, from_profile: str, to_profile: str, *,
                        from_quota_key: str = "", to_quota_key: str = "",
                        reason: str = "", remaining_before: int | None = None,
                        ok: bool = True, message: str = "") -> int:
    """写入一条切换事件，返回自增 id。"""
    with conn() as c:
        cur = c.execute(
            "INSERT INTO account_switch_events(task_id,from_profile,to_profile,"
            "from_quota_key,to_quota_key,reason,remaining_before,ok,message,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id or "", from_profile or "", to_profile or "",
             from_quota_key or "", to_quota_key or "", reason or "",
             remaining_before, 1 if ok else 0, message or "", _now()),
        )
        return int(cur.lastrowid or 0)


def list_switch_events(task_id: str) -> list[dict]:
    """按时间升序返回某任务的全部切换事件。"""
    with conn() as c:
        rows = c.execute(
            "SELECT id,task_id,from_profile,to_profile,from_quota_key,to_quota_key,"
            "reason,remaining_before,ok,message,created_at "
            "FROM account_switch_events WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["ok"] = bool(d.get("ok"))
            out.append(d)
        return out


# ---------- 删除（视频 / 整任务）----------
def delete_video_records(task_id: str, record_ids: Iterable[int]) -> list[str]:
    """按 videos.id 删除记录（同名 video_id 的重复视频可分别删除）。"""
    ids = []
    for x in record_ids or []:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    if not ids:
        return []
    q = ",".join("?" for _ in ids)
    with conn() as c:
        rows = c.execute(
            f"SELECT file_path FROM videos WHERE task_id=? AND id IN ({q})",
            (task_id, *ids),
        ).fetchall()
        c.execute(
            f"DELETE FROM videos WHERE task_id=? AND id IN ({q})",
            (task_id, *ids),
        )
        return [r["file_path"] for r in rows if r["file_path"]]


def delete_videos(task_id: str, video_id: str | None = None) -> list[str]:
    """删除视频记录，返回被删记录的 file_path 列表（供上层清理磁盘文件）。"""
    with conn() as c:
        if video_id is None:
            rows = c.execute(
                "SELECT file_path FROM videos WHERE task_id=?", (task_id,)
            ).fetchall()
            c.execute("DELETE FROM videos WHERE task_id=?", (task_id,))
        else:
            rows = c.execute(
                "SELECT file_path FROM videos WHERE task_id=? AND video_id=?",
                (task_id, video_id),
            ).fetchall()
            c.execute(
                "DELETE FROM videos WHERE task_id=? AND video_id=?", (task_id, video_id)
            )
        return [r["file_path"] for r in rows if r["file_path"]]


def delete_task(task_id: str) -> dict:
    """删除任务及其全部关联数据（取数/商品/下载/商品卡/视频/素材）。

    返回 {"video_files": [...], "existed": bool}，video_files 供上层清理磁盘文件。
    """
    with conn() as c:
        existed = c.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone() is not None
        vids = c.execute(
            "SELECT file_path FROM videos WHERE task_id=?", (task_id,)
        ).fetchall()
        for tbl in ("videos", "products", "downloads", "compass_cards", "materials",
                    "plans", "plan_products", "upload_targets", "account_switch_events"):
            c.execute(f"DELETE FROM {tbl} WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        return {
            "existed": existed,
            "video_files": [r["file_path"] for r in vids if r["file_path"]],
        }



# ---------- daily stats (day-over-day) ----------
def upsert_daily(date: str, product_id: str, orders: int, cost: float, gmv: float) -> None:
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO daily_stats(date,product_id,orders,cost,gmv) VALUES(?,?,?,?,?)",
            (date, product_id, orders, cost, gmv),
        )


def get_daily(date: str) -> dict[str, dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM daily_stats WHERE date=?", (date,)).fetchall()
        return {r["product_id"]: dict(r) for r in rows}
