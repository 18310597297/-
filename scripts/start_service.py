"""一键启动：环境自检 → 缺啥装啥 → 常驻运行 Web 服务。

设计目标（用户要求）：
1. 先检测环境：Python 版本、pip 依赖、Google Chrome。
2. 缺少则自动下载/安装（pip 安装依赖；Chrome 缺失时用 winget 尝试安装）。
3. 之后一直保持 Web 服务运行：进程崩溃自动重启；只有用户在终端按 Ctrl+C 才停止。

本脚本由 start.bat 调用：  python -I scripts\\start_service.py
注意：-I 隔离模式下 sys.path 不含项目根，故此处手动把 ROOT 加进去。
"""
from __future__ import annotations

import importlib.util
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WEB_HOST = os.environ.get("JULIANG_WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.environ.get("JULIANG_WEB_PORT", "8765"))
# 监听 0.0.0.0/:: 时，本机探测与自动打开的浏览器要用回环地址
PROBE_HOST = "127.0.0.1" if WEB_HOST in ("0.0.0.0", "::", "") else WEB_HOST

# (import 名, 安装名) —— 运行必需的第三方包
# Py3.8（Win7 runtime38）必须用与之兼容的旧版本，否则 pip 会拉到要求 Python>=3.10 的新版。
if sys.version_info < (3, 9):
    REQUIRED_PKGS = [
        ("fastapi", "fastapi==0.99.1"),
        ("uvicorn", "uvicorn==0.22.0"),
        ("pydantic", "pydantic==1.10.15"),
        ("DrissionPage", "DrissionPage>=4.1.1.4"),
        ("requests", "requests>=2.31"),
        ("websocket", "websocket-client==1.6.4"),
    ]
else:
    REQUIRED_PKGS = [
        ("fastapi", "fastapi>=0.110"),
        ("uvicorn", "uvicorn>=0.29"),
        ("pydantic", "pydantic>=2.6"),
        ("DrissionPage", "DrissionPage>=4.1.1.4"),
        ("requests", "requests>=2.31"),
        ("websocket", "websocket-client>=1.7"),
    ]

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    # Windows 10/11 自带 Edge（Chromium），无 Chrome 时作为兜底，避免必须联网安装
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def line() -> None:
    log("-" * 52)


# ---------------------------------------------------------------------------
# 环境校验 / 自动安装补充
# ---------------------------------------------------------------------------

def ensure_pip() -> bool:
    """确保当前解释器有可用的 pip；缺失时用 ensurepip 修复。"""
    r = subprocess.run([sys.executable, "-m", "pip", "--version"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if r.returncode == 0:
        return True
    log("[环境] pip 不可用，尝试用 ensurepip 修复…")
    r = subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"])
    if r.returncode != 0:
        log("[错误] pip 修复失败。请手动安装 pip 后重试。")
        return False
    log("[环境] pip 已修复。")
    return True


def install_python_via_winget() -> bool:
    """Python 版本过低时，尝试用 winget 联网安装 Python 3.12。"""
    from shutil import which
    winget = which("winget")
    if not winget:
        log("[跳过] 未找到 winget，无法自动安装 Python。")
        return False
    log("[安装] 正在用 winget 安装 Python 3.12 …（可能需要几分钟）")
    try:
        r = subprocess.run([winget, "install", "--id", "Python.Python.3.12", "-e",
                            "--silent", "--accept-package-agreements",
                            "--accept-source-agreements"])
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        log(f"[错误] winget 安装 Python 失败：{e}")
        return False


def check_dirs() -> tuple[bool, str]:
    """校验数据/文件目录存在且可写（启动前最后一道环境检查）。"""
    try:
        from app import config  # type: ignore
        dirs = [config.DATA_DIR, config.FILES_DIR]
    except Exception as e:  # noqa: BLE001
        return False, f"无法加载 app.config（{e}）"
    bad: list[str] = []
    for d in dirs:
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except Exception as e:  # noqa: BLE001
            bad.append(f"{d}（{e}）")
    return (not bad, "、".join(bad))


# ---------------------------------------------------------------------------
# 浏览器自动打开
# ---------------------------------------------------------------------------

def app_url() -> str:
    host = WEB_HOST
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{WEB_PORT}/"


def lan_urls() -> list[str]:
    """监听 0.0.0.0 时，列出本机可被局域网（Win7 客户端）访问的地址。"""
    if WEB_HOST not in ("0.0.0.0", "::", ""):
        return []
    ips: list[str] = []
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    if not ips:  # 兜底：UDP connect 探测默认出口 IP（不真正发包）
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127."):
                ips.append(ip)
        except OSError:
            pass
    return [f"http://{ip}:{WEB_PORT}/" for ip in ips]


def open_browser(url: str) -> None:
    """启动就绪后自动打开浏览器（JULIANG_NO_BROWSER=1 可禁用，便于自动化测试）。"""
    if os.environ.get("JULIANG_NO_BROWSER", "0") == "1":
        log(f"[提示] 已禁用自动打开浏览器（JULIANG_NO_BROWSER=1）：{url}")
        return
    try:
        import webbrowser
        opened = webbrowser.open(url, new=2)
        if opened:
            log(f"[提示] 已自动打开浏览器：{url}")
        else:
            log(f"[提示] 未能自动打开浏览器，请手动访问：{url}")
    except Exception as e:  # noqa: BLE001
        log(f"[提示] 自动打开浏览器失败（{e}），请手动访问：{url}")


# ---------------------------------------------------------------------------
# 环境检测
# ---------------------------------------------------------------------------

def check_python() -> tuple[bool, str]:
    v = sys.version_info
    ver = f"{v.major}.{v.minor}.{v.micro}"
    # 3.8 是 Windows 7 可用的最后一个版本（runtime38）；Win10/11 用 3.12。
    if (v.major, v.minor) < (3, 8):
        return False, f"Python {ver} 过低（需 >= 3.8）"
    return True, f"Python {ver}"


def missing_packages() -> list[tuple[str, str]]:
    miss = []
    for imp, spec in REQUIRED_PKGS:
        if importlib.util.find_spec(imp) is None:
            miss.append((imp, spec))
    return miss


def find_chrome() -> str | None:
    try:
        sys.path.insert(0, str(ROOT))
        from app import config  # type: ignore
        p = str(config.DP_BROWSER_PATH)
        if Path(p).exists():
            return p
    except Exception:
        pass
    for p in CHROME_CANDIDATES:
        if p and Path(p).exists():
            return p
    return None


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------

def pip_install(specs: list[str]) -> bool:
    """用当前解释器的 pip 安装。返回是否成功。"""
    if not specs:
        return True
    log(f"[安装] pip install {' '.join(specs)}")
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *specs]
    try:
        r = subprocess.run(cmd)
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        log(f"[错误] pip 安装失败：{e}")
        return False


def try_install_chrome() -> str | None:
    """尝试用 winget 安装 Google Chrome；成功返回路径。"""
    winget = None
    for name in ("winget",):
        from shutil import which
        winget = which(name)
        if winget:
            break
    if not winget:
        log("[跳过] 未找到 winget，无法自动安装 Chrome。")
        return None
    log("[安装] 正在用 winget 安装 Google Chrome …（可能需要几分钟）")
    cmd = [winget, "install", "--id", "Google.Chrome", "-e",
           "--silent", "--accept-package-agreements", "--accept-source-agreements"]
    try:
        subprocess.run(cmd)
    except Exception as e:  # noqa: BLE001
        log(f"[错误] winget 安装 Chrome 失败：{e}")
    time.sleep(2)
    return find_chrome()


# ---------------------------------------------------------------------------
# 端口
# ---------------------------------------------------------------------------

def port_in_use(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        return s.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def service_alive(host: str, port: int) -> bool:
    """端口上响应的确实是本服务（/api/status 返回 200）。绕过系统代理直连。"""
    import urllib.error
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}/api/status", timeout=2.0) as r:
            return int(getattr(r, "status", r.getcode())) == 200
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def bootstrap() -> bool:
    log("=" * 52)
    log(" 巨量引擎自动化 —— 启动前环境自检")
    log("=" * 52)

    ok, desc = check_python()
    log(f"[检查] {desc}")
    if not ok:
        log("[错误] " + desc)
        if install_python_via_winget():
            log("[提示] Python 已安装/升级。请关闭本窗口后重新双击 start.bat（新解释器需重开窗口生效）。")
        else:
            log("       请手动安装 Python 3.10+（https://www.python.org/downloads/）后重试。")
        return False

    # 数据/文件目录可写
    dir_ok, dir_msg = check_dirs()
    if dir_ok:
        log("[检查] 数据/文件目录可写。")
    else:
        log("[错误] 目录不可写： " + dir_msg)
        log("       请检查磁盘权限，或用环境变量 JULIANG_DB / 项目路径指向可写位置后重试。")
        return False

    # pip 依赖
    miss = missing_packages()
    if miss:
        log("[缺失] 依赖包：" + ", ".join(m[0] for m in miss))
        if not ensure_pip():
            return False
        specs = [m[1] for m in miss]
        if not pip_install(specs):
            log("[错误] 依赖安装失败，请检查网络后重试。")
            return False
        # 复核
        still = missing_packages()
        if still:
            log("[错误] 安装后仍缺少：" + ", ".join(m[0] for m in still))
            return False
        log("[完成] 依赖已安装。")
    else:
        log("[检查] Python 依赖齐全。")

    # Chromium 浏览器（Chrome 优先，Edge 兜底）
    chrome = find_chrome()
    if not chrome:
        log("[缺失] 未找到 Chrome / Edge，尝试自动安装 Chrome…")
        chrome = try_install_chrome()
    if chrome:
        log(f"[检查] 浏览器(Chromium): {chrome}")
    else:
        log("[警告] 未找到 Chrome / Edge。浏览器相关功能将不可用；")
        log("       请手动安装 Chrome（https://www.google.com/chrome/）后重启本程序。")
        # 不强制退出：Web 服务本身仍可启动，只是无法取数/上传

    log("[检查] 环境就绪。")
    return True


def supervise() -> int:
    """常驻运行 uvicorn：崩溃自动重启，Ctrl+C 停止。"""
    line()
    if port_in_use(PROBE_HOST, WEB_PORT):
        if service_alive(PROBE_HOST, WEB_PORT):
            log(f"[提示] 服务已在运行：{app_url()}")
            log("       无需重复启动，本窗口可直接关闭（或按任意键）。")
            for u in lan_urls():
                log(f"[局域网] 其它电脑（Win7）可访问：{u}")
            open_browser(app_url())
            return 0
        log(f"[错误] 端口 {WEB_PORT} 已被其它程序占用（不是本服务）。")
        log("       请结束占用进程，或设置环境变量 JULIANG_WEB_PORT 换端口后重试。")
        return 1
    log(f"[启动] Web 服务 {app_url()}")
    for u in lan_urls():
        log(f"[局域网] 其它电脑（Win7）可访问：{u}")
    if WEB_HOST in ("0.0.0.0", "::", ""):
        log("[提示] 若其它电脑打不开，请在 Windows 防火墙允许 Python 的“专用网络”入站。")
    log("[提示] 保持本窗口开启即持续运行；按 Ctrl+C 可停止服务。")
    line()

    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    child_cmd = [sys.executable, "-m", "uvicorn", "app.main:app",
                 "--host", WEB_HOST, "--port", str(WEB_PORT)]

    stopping = False
    browser_opened = False
    try:
        while not stopping:
            proc = subprocess.Popen(child_cmd, cwd=str(ROOT), env=env)
            # 首次启动：等服务真正可响应后再打开浏览器（最多等 30s）
            if not browser_opened:
                for _ in range(60):
                    if service_alive(PROBE_HOST, WEB_PORT):
                        browser_opened = True
                        open_browser(app_url())
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.5)
            try:
                rc = proc.wait()
            except KeyboardInterrupt:
                stopping = True
                log("\n[停止] 收到中断，正在关闭服务…")
                try:
                    proc.terminate()
                    proc.wait(timeout=10)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                break
            if stopping:
                break
            log(f"\n[警告] 服务进程退出（代码 {rc}），3 秒后自动重启…（Ctrl+C 可停止）")
            try:
                time.sleep(3)
            except KeyboardInterrupt:
                stopping = True
                break
    except KeyboardInterrupt:
        stopping = True
    log("[结束] 服务已停止。")
    return 0


def main() -> int:
    if not bootstrap():
        log("\n启动已中止。请处理上述问题后重试。")
        return 1
    return supervise()


if __name__ == "__main__":
    raise SystemExit(main())
