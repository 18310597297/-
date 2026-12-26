"""全局配置。所有路径基于项目根目录，可用环境变量覆盖。"""
import json
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
FILES_DIR = ROOT / "files"
VUE_DIR = ROOT / "app" / "static_vue"
WORKERS_DIR = ROOT / "app" / "workers"
OUTPUT_DIR = ROOT / "output"

DATA_DIR.mkdir(parents=True, exist_ok=True)
FILES_DIR.mkdir(parents=True, exist_ok=True)
# output/ 被 .gitignore 忽略，新电脑首次拉取代码时目录不存在，必须自动创建
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = os.environ.get("JULIANG_DB", str(DATA_DIR / "juliang.db"))

# ego lite 安装目录 —— 从环境变量取，或自动探测最新版本目录（版本号会升级，勿写死）
def _detect_ego_bin_dir() -> str:
    env = os.environ.get("EGO_BIN_DIR")
    if env:
        return env
    import glob
    base = r"C:\Program Files\Citro Labs\ego lite\Application"
    cands = [p for p in glob.glob(os.path.join(base, "*"))
             if os.path.isdir(p) and os.path.basename(p).replace(".", "").isdigit()]
    if cands:
        # 取版本号最大者
        return max(cands, key=lambda p: tuple(int(x) for x in os.path.basename(p).split(".") if x.isdigit()))
    return base


EGO_BIN_DIR = _detect_ego_bin_dir()
EGO_BROWSER = str(Path(EGO_BIN_DIR) / "ego-browser.exe")

# 千川 EBP 组织 ID（取数用）。
# 默认空：按当前 Chrome 登录会话的页面/接口动态解析；不同电脑账号不同，禁止内置固定组织号。
# 仅当自动解析不可用时，才由部署者通过 JULIANG_EBPID 显式指定。
DEFAULT_EBPID = os.environ.get("JULIANG_EBPID", "").strip()
# ebpid 自动获取（按登录会话解析 /api/ebp/ebp_info/get_root_ebp 的 rootId）；失败时回退 DEFAULT_EBPID。
EBP_AUTO = os.environ.get("JULIANG_EBP_AUTO", "1") == "1"
# 当账号属于多个组织时，按组织名匹配；留空则取第一个。
EBP_ROOT_NAME = os.environ.get("JULIANG_EBP_ROOT_NAME") or None

# 单任务超时（秒）
WORKER_TIMEOUT = int(os.environ.get("JULIANG_WORKER_TIMEOUT", "300"))

# 同一浏览器内并发页面数（罗盘取数）
DOWNLOAD_CONCURRENCY = int(os.environ.get("JULIANG_CONCURRENCY", "3"))
# 全局视频保存根目录（data/settings.json 可改；留空=默认 files/<task_id>；实际文件在 <根目录>/<task_id>/）
VIDEO_SAVE_DIR = os.environ.get("JULIANG_VIDEO_SAVE_DIR", "").strip()

# 千川素材回传并发度：按「计划」分片并行上传，每个并发槽独占一个专用上传标签。
# 上传只操作自己的标签、不调用 session.fetch_json，故不套 _BROWSER_BUSY 全局锁（否则并发无效）。
# 取值 clamp 到 1..6；1 = 完全串行（最稳，与旧版行为一致）。
UPLOAD_CONCURRENCY_MIN, UPLOAD_CONCURRENCY_MAX = 1, 6
DOWNLOAD_CONCURRENCY_MIN, DOWNLOAD_CONCURRENCY_MAX = 1, 8
UPLOAD_CONCURRENCY = max(UPLOAD_CONCURRENCY_MIN, min(UPLOAD_CONCURRENCY_MAX,
                                                    int(os.environ.get("JULIANG_UPLOAD_CONCURRENCY", "2"))))
# 回传目标计划口径：默认只回传有单计划（plans.orders>0），不回退到 0 单计划。
# 置 JULIANG_UPLOAD_INCLUDE_ZERO_PLANS=1 时，若该子账号/商品下没有有单计划，才回退到全部计划。
UPLOAD_INCLUDE_ZERO_ORDER_PLANS = os.environ.get(
    "JULIANG_UPLOAD_INCLUDE_ZERO_PLANS", "0"
).strip().lower() not in ("0", "false", "no", "off")

# 取数阶段是否逐户执行校验（对 0 计划的户 SSO 打开其千川全域投放页核实）。
# 会临时多开 tab（每户约 1 个，读完即关）；追求少窗口可设 JULIANG_ACCOUNT_CHECK=0。
ACCOUNT_CHECK = os.environ.get("JULIANG_ACCOUNT_CHECK", "1").strip().lower() not in ("0", "false", "no", "off")
# 罗盘视频下载：每商品最多下几个视频、单任务上限（≈日 preview 额度）
# 按 docx「商品榜单→短视频榜→下载全部」：同一商品ID下的所有带货视频都要。
# 0 = 不限（有多少下多少，翻页拉全量，仍受日额度/单任务上限约束）。
VIDEOS_PER_PRODUCT = max(0, min(100, int(os.environ.get("JULIANG_VIDEOS_PER_PRODUCT", "0"))))
# 罗盘短视频榜主类目「服饰内衣/服装/全部」，三层缺一不可，最后一级必须是「全部」。
RANK_CATEGORY_PATH = "服饰内衣/服装/全部"
# 主类目搜不到该商品视频时的兜底类目（按顺序尝试，逗号分隔可配置多个）。
# 默认加入靴子商品所在的「鞋靴箱包/鞋靴/全部」；仅主类目无结果时才切换，类目查询本身不消耗下载额度。
RANK_CATEGORY_FALLBACKS = [
    x.strip() for x in os.environ.get(
        "JULIANG_RANK_CATEGORY_FALLBACKS", "鞋靴箱包/鞋靴/全部"
    ).split(",") if x.strip()
]
# 旧「固定 N 天统计窗口」兜底值。
# 下载闭环后默认窗口已改为**前端传入的日期范围**（未传 = 昨天单日），
# VIDEO_DAYS 只在调用方没给 begin_date 且需要兜底时才会用到，不再作为默认文案。
VIDEO_DAYS = max(1, min(30, int(os.environ.get("JULIANG_VIDEO_DAYS", "7"))))
VIDEOS_MAX_PER_TASK = int(os.environ.get("JULIANG_VIDEOS_MAX", "3000"))

# ---------------- 罗盘下载闭环（日期范围 / 每商品目标数 / 状态） ----------------
# 未传日期范围时默认「昨天单日」：date_from = date_to = 业务日期（昨天）。
DOWNLOAD_DEFAULT_SINGLE_DAY = os.environ.get(
    "JULIANG_DOWNLOAD_DEFAULT_SINGLE_DAY", "1"
).strip().lower() not in ("0", "false", "no", "off")
# 每商品目标视频数上限（前端 per_product 取值 0..100；0 = 不限）。
DOWNLOAD_PER_PRODUCT_MAX = max(0, min(100, int(os.environ.get("JULIANG_DOWNLOAD_PER_PRODUCT_MAX", "100"))))
# 下载状态枚举（downloads.download_status）。
#   pending/running  未开始/进行中（过程态）
#   complete         已下载数 >= 用户目标数（per_product；0=不限时按平台 expected）
#   partial          未达标，且不是额度原因（接口截断/部分失败等）
#   quota_limited    未达标，且罗盘额度耗尽/无其它可用账号
#   no_data          短视频榜无数据
#   failed           接口异常
# 兼容旧状态 done/skipped：downloads.status 列保留旧语义用于展示。
DOWNLOAD_STATUSES = ("pending", "running", "complete", "partial", "quota_limited", "no_data", "failed")
# 视为「该商品无需再下载」的闭环状态。
DOWNLOAD_STATUS_TERMINAL = frozenset(("complete", "no_data"))
# 额度台账的显式登录主体名；默认空 = 以 Chrome 实际 profile / 罗盘店铺动态归属，不伪造默认账号。
QUOTA_LOGIN_NAME = os.environ.get("JULIANG_QUOTA_LOGIN", "").strip()

# 罗盘商品卡列表下载页
COMPASS_PRODUCT_LIST_URL = "https://compass.jinritemai.com/shop/merchandise-traffic"

# ---------------- 罗盘额度耗尽自动切换账号（多 profile 串行） ----------------
# 视频地址额度耗尽时，自动切换到下一个已登录罗盘、且店铺不同的 Chrome profile 继续下载。
# 关闭（JULIANG_AUTO_SWITCH_COMPASS=0）时完全走原有单账号流程。
AUTO_SWITCH_COMPASS = os.environ.get("JULIANG_AUTO_SWITCH_COMPASS", "1").strip().lower() not in (
    "0", "false", "no", "off",
)
# 单次切换（启动/复用目标 profile 并刷新身份）的整体超时（秒）。
SWITCH_TIMEOUT = max(5, int(os.environ.get("JULIANG_SWITCH_TIMEOUT", "30")))
# 自动切换时的尝试顺序（逗号分隔的 profile 名）；留空 = 按 Local State 顺序。
SWITCH_ORDER = [
    x.strip() for x in (os.environ.get("JULIANG_SWITCH_ORDER", "") or "").split(",") if x.strip()
]
# 额度探测页：罗盘商品榜页展示「今日剩余可预览视频数量：N」。
# 该页**不打开详情页**、**不调用 entity_by_ref**，因此不消耗视频地址额度。
COMPASS_QUOTA_PROBE_URL = os.environ.get(
    "JULIANG_COMPASS_PROBE_URL",
    "https://compass.jinritemai.com/shop/chance/merchandise-product-rank?rank_type=3",
)

# ---------------- DrissionPage 浏览器底座 ----------------
# 主力浏览器驱动：由主 Python 进程直接用 DrissionPage 驱动 Chromium（不再走 ego-browser nodejs 子进程）。
# 登录态靠持久化 profile 复用（务必配固定端口，禁用 auto_port）。
DP_PROFILE_DIR = os.environ.get("JULIANG_DP_PROFILE", str(DATA_DIR / "dp_profile"))


def _registry_browser_path() -> str:
    """从 Windows 注册表 App Paths 动态查找浏览器路径（安装位置不固定）。"""
    try:
        import winreg
    except Exception:  # noqa: BLE001 - 非 Windows 环境
        return ""
    bases = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths",
    )
    for exe in ("chrome.exe", "msedge.exe", "chromium.exe"):
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for base in bases:
                try:
                    with winreg.OpenKey(root, rf"{base}\{exe}") as k:
                        val, _ = winreg.QueryValueEx(k, "")
                except OSError:
                    continue
                p = str(val or "").strip().strip('"')
                if p and Path(p).exists():
                    return p
    return ""


def _detect_browser_path() -> str:
    """动态探测浏览器：优先 Chrome，其次 Edge/Chromium（同为 Chromium 内核）。

    不写死安装路径：环境变量 → 注册表 App Paths → PATH → 常见安装目录（按
    ProgramFiles/LOCALAPPDATA 环境变量拼装）。目标机可能没有 Chrome，Edge 在
    Win10/11 默认存在，DrissionPage 可直接驱动它。
    """
    env = os.environ.get("JULIANG_DP_BROWSER")
    if env:
        return env
    reg = _registry_browser_path()
    if reg:
        return reg
    for name in ("chrome", "chrome.exe", "msedge", "msedge.exe",
                 "chromium", "chromium.exe"):
        w = shutil.which(name)
        if w:
            return w
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    cands = [
        os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(pfx86, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local, r"Google\Chrome\Beta\Application\chrome.exe"),
        os.path.join(pfx86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(local, r"Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in cands:
        if p and Path(p).exists():
            return p
    return cands[0]


DP_BROWSER_PATH = _detect_browser_path()
DP_PORT = int(os.environ.get("JULIANG_DP_PORT", "9223"))
DP_HEADLESS = os.environ.get("JULIANG_DP_HEADLESS", "0") != "0"
DP_PAGE_TIMEOUT = int(os.environ.get("JULIANG_DP_TIMEOUT", "60000"))

# ego 仅作辅助：导入已有 Chrome profile 以播种登录态（路径失效时自动探测当前版本目录）
EGO_IMPORT_BROWSER = os.environ.get("JULIANG_EGO_IMPORT_BROWSER", "chrome")
EGO_IMPORT_PROFILE = os.environ.get("JULIANG_EGO_IMPORT_PROFILE", "Default")

# ---------------- 合规开关 ----------------
# 多账号并行：甲方已在沟通中明确"多账号允许"（不同邮箱/不同账号，互不关联），故默认开启能力。
# 仅当账号池里有 ≥2 个"端口可达(已启动/已登录)"的账号时才会真正并行；否则自动回退单账号串行。
# 默认**单 Chrome 串行**：不开第二个 Chrome/端口做并行。需要并行时显式 JULIANG_ALLOW_MULTI_ACCOUNT=1
ALLOW_MULTI_ACCOUNT = os.environ.get("JULIANG_ALLOW_MULTI_ACCOUNT", "0") == "1"
# 账号池文件：每个账号 = 独立端口 + 独立 user-data-dir（各自一个 Chrome 实例，可并行）。
MULTI_ACCOUNTS_FILE = Path(os.environ.get(
    "JULIANG_MULTI_ACCOUNTS", str(DATA_DIR / "accounts_pool.json")
))

# ---------------- 每日定时（自动取昨天 + 失败重试）----------------
# 默认关闭，避免未经确认每天自动消耗额度；置 JULIANG_DAILY_AUTO=1 启用。
DAILY_AUTO = os.environ.get("JULIANG_DAILY_AUTO", "0") == "1"
DAILY_RUN_AT = os.environ.get("JULIANG_DAILY_RUN_AT", "09:00")  # 东八区 HH:MM
DAILY_ACCOUNT = os.environ.get("JULIANG_DAILY_ACCOUNT") or None
DAILY_RETRIES = int(os.environ.get("JULIANG_DAILY_RETRIES", "2"))

# 单 Chrome · 多 profile（当前采用模型） ----------------
# 一个固定端口、多个 Chrome「用户配置(profile)」= 多套独立登录态。切换 profile 即切登录态。
# user-data-dir 固定；账号 = Local State 里登记的一个 profile（Default / Profile 1 / ...）。
CHROME_USER_DATA = Path(os.environ.get(
    "JULIANG_CHROME_UD",
    str(Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop" / "巨量引擎-profiles" / "chrome"),
))
CHROME_PORT = int(os.environ.get("JULIANG_CHROME_PORT", str(DP_PORT)))  # 默认 9223

# ---------------- 千川接口/上传的兜底参数（平台内部值，可用环境变量覆盖） ----------------
# 取数请求参数：平台改版或口径变化时无需改代码，改 env 即可。
QC_ACCOUNT_TYPE = int(os.environ.get("JULIANG_QC_ACCOUNT_TYPE", "80"))
# 千川上传：单次任务允许的最大商品数（写操作闸门，默认 20，可调 1..100）
QC_UPLOAD_MAX = max(1, min(100, int(os.environ.get("JULIANG_QC_UPLOAD_MAX", "20"))))
# 同一广告户下，一个上传弹窗批量选择的文件数（页面显示上限 100，默认 20）
QC_UPLOAD_BATCH = max(1, min(100, int(os.environ.get("JULIANG_QC_UPLOAD_BATCH", "20"))))
QC_PAGE_LIMIT = int(os.environ.get("JULIANG_QC_PAGE_LIMIT", "100"))
QC_MAX_PAGES = int(os.environ.get("JULIANG_QC_MAX_PAGES", "200"))
# 取数翻页口径：默认遇到 0 出单即停（docx 只要"昨天有出单的ID"）；
# 置 JULIANG_FETCH_ALL_PLANS=1 时翻到最后一页，保留 0 出单计划（全量商品ID）。
FETCH_ALL_PLANS = os.environ.get("JULIANG_FETCH_ALL_PLANS", "0").strip().lower() not in (
    "0", "false", "no", "off",
)
QC_REFER = os.environ.get(
    "JULIANG_QC_REFER",
    "ebp,7460465270428139529,7471055054527823910,ebp_promotion_ecp_roi2_product_ad",
)
# 上传兜底目标广告户：仅当取数报表里缺该商品的 advertiser_id 时才用；留空则缺失即报错（更安全）。
DEFAULT_AAVID = os.environ.get("JULIANG_DEFAULT_AAVID", "").strip()

# 调度器访问本机 FastAPI 的地址（web 端口改动时同步设置 JULIANG_BASE_URL）。
BASE_URL = os.environ.get("JULIANG_BASE_URL", "http://127.0.0.1:8765").rstrip("/")


# ---------------- 登录态自动识别（默认关闭，避免启动即后台扫描/占满浏览器） ----------------
# 默认关闭：启动时不自动切换/打开各 profile 扫描登录态，只保留手动「扫描全部个人资料」入口；
# 需要启动后自动识别时显式设置 JULIANG_AUTO_LOGIN_DETECT=1（会按实际 profile 逐个打开窗口）。
AUTO_LOGIN_DETECT = os.environ.get("JULIANG_AUTO_LOGIN_DETECT", "0").strip().lower() not in (
    "0", "false", "no", "off",
)
# 启动后延迟多少秒再开始识别（给用户刚打开浏览器时的操作留出时间）。
AUTO_LOGIN_DETECT_DELAY = max(0, int(os.environ.get("JULIANG_AUTO_LOGIN_DETECT_DELAY", "30")))
# 前置检查未通过（浏览器未启动/任务占用/近期人工操作）时的退避重试间隔（秒）。
AUTO_LOGIN_DETECT_RETRY_INTERVAL = max(5, int(os.environ.get(
    "JULIANG_AUTO_LOGIN_DETECT_RETRY_INTERVAL", "120")))
# 最大重试次数；超过后置为 exhausted（不再自动重试，手动入口仍可用）。
AUTO_LOGIN_DETECT_RETRY_MAX = max(0, int(os.environ.get("JULIANG_AUTO_LOGIN_DETECT_RETRY_MAX", "5")))
# 判定「近期有人工操作」的空闲阈值（秒）：profile 关键文件（Cookies 等）mtime 距今小于该值即推迟。
LOGIN_DETECT_HUMAN_IDLE_SECONDS = max(0, int(os.environ.get(
    "JULIANG_LOGIN_DETECT_HUMAN_IDLE_SECONDS", "60")))
# 识别时是否读取「今日剩余可预览视频数量」（只读页面文案，不消耗额度）；关闭可缩短扫描时间。
LOGIN_DETECT_READ_QUOTA = os.environ.get("JULIANG_LOGIN_DETECT_QUOTA", "1").strip().lower() not in (
    "0", "false", "no", "off",
)

# ---------------- 用户设置持久化（data/settings.json） ----------------
# 前端「账号与配置」页保存的运行参数（并发度等）。文件不存在/损坏时回落到上面的 env 默认值。
# 写入采用「临时文件 + os.replace」原子替换，避免中途崩溃留下半截 JSON。
SETTINGS_PATH = DATA_DIR / "settings.json"


def _clamp_int(value, lo: int, hi: int, default: int) -> int:
    """把任意输入收敛为 [lo, hi] 内的整数；非法值返回 default。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def load_settings() -> dict:
    """读取 data/settings.json；缺失或损坏时返回 env 默认值。"""
    data = {
        "upload_concurrency": _clamp_int(UPLOAD_CONCURRENCY, UPLOAD_CONCURRENCY_MIN,
                                         UPLOAD_CONCURRENCY_MAX, 2),
        "download_concurrency": _clamp_int(DOWNLOAD_CONCURRENCY, DOWNLOAD_CONCURRENCY_MIN,
                                           DOWNLOAD_CONCURRENCY_MAX, 3),
        "video_save_dir": VIDEO_SAVE_DIR,
    }
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  —— 文件不存在/非 JSON 一律用默认值
        return data
    if isinstance(raw, dict):
        data["upload_concurrency"] = _clamp_int(
            raw.get("upload_concurrency"), UPLOAD_CONCURRENCY_MIN,
            UPLOAD_CONCURRENCY_MAX, data["upload_concurrency"])
        data["download_concurrency"] = _clamp_int(
            raw.get("download_concurrency"), DOWNLOAD_CONCURRENCY_MIN,
            DOWNLOAD_CONCURRENCY_MAX, data["download_concurrency"])
        if raw.get("video_save_dir") is not None:
            data["video_save_dir"] = str(raw.get("video_save_dir") or "").strip()
    return data


def save_settings(patch: dict) -> dict:
    """合并写入设置（只接受已知键并 clamp），原子落盘后返回完整设置。"""
    cur = load_settings()
    if isinstance(patch, dict):
        for k in ("upload_concurrency", "download_concurrency", "video_save_dir"):
            if k in patch:
                cur[k] = patch[k]
    cur["upload_concurrency"] = _clamp_int(cur.get("upload_concurrency"), UPLOAD_CONCURRENCY_MIN,
                                           UPLOAD_CONCURRENCY_MAX, 2)
    cur["download_concurrency"] = _clamp_int(cur.get("download_concurrency"), DOWNLOAD_CONCURRENCY_MIN,
                                             DOWNLOAD_CONCURRENCY_MAX, 3)
    cur["video_save_dir"] = str(cur.get("video_save_dir") or "").strip()
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_name(SETTINGS_PATH.name + ".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, SETTINGS_PATH)
    return cur


def apply_settings(data: dict) -> dict:
    """把设置写回运行期全局变量，使并发度/保存目录即时生效（无需重启服务）。"""
    global UPLOAD_CONCURRENCY, DOWNLOAD_CONCURRENCY, VIDEO_SAVE_DIR
    UPLOAD_CONCURRENCY = _clamp_int(data.get("upload_concurrency"), UPLOAD_CONCURRENCY_MIN,
                                    UPLOAD_CONCURRENCY_MAX, UPLOAD_CONCURRENCY)
    DOWNLOAD_CONCURRENCY = _clamp_int(data.get("download_concurrency"), DOWNLOAD_CONCURRENCY_MIN,
                                      DOWNLOAD_CONCURRENCY_MAX, DOWNLOAD_CONCURRENCY)
    VIDEO_SAVE_DIR = str(data.get("video_save_dir") or "").strip()
    return {"upload_concurrency": UPLOAD_CONCURRENCY,
            "download_concurrency": DOWNLOAD_CONCURRENCY,
            "video_save_dir": VIDEO_SAVE_DIR}


# import 时应用持久化设置（覆盖 env 默认值）；文件不存在则保持 env 默认。
apply_settings(load_settings())

