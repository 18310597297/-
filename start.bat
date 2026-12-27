@echo off
REM ASCII-only batch header on purpose: cmd.exe mis-parses UTF-8 Chinese in .bat
REM files under code page 936 (blocks break and spurious commands run).
REM All Chinese messages and the whole launcher logic live in the embedded
REM Python section at the bottom of this single file.
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title Juliang Engine Automation

echo ============================================
echo  Juliang Engine - one-click launcher (all-in-one)
echo  Check env/install -^> pull GitHub -^> build -^> push -^> start
echo ============================================
echo.

REM ---------- 1) locate Python (bundled runtime first) ----------
REM runtime\   = Python 3.12 for Windows 10/11
REM runtime38\ = Python 3.8 for Windows 7 (last Python supported there)
REM The portable package ships its own Python, so a machine with NO
REM Python/pip installed still works. System Python/winget is only a fallback.
set "PY="

REM Manual override for testing/troubleshooting: set JULIANG_FORCE_PY=38 or 312
if /i "%JULIANG_FORCE_PY%"=="38" if exist "%~dp0runtime38\python.exe" set "PY=%~dp0runtime38\python.exe"
if /i "%JULIANG_FORCE_PY%"=="312" if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"

REM Windows 7 reports version 6.1.x -> use the Python 3.8 runtime
if not defined PY (
  ver | "%SystemRoot%\System32\find.exe" "6.1." >nul
  if not errorlevel 1 if exist "%~dp0runtime38\python.exe" set "PY=%~dp0runtime38\python.exe"
)
REM Windows 8 (6.2.x) is not supported by Python 3.12 either -> Py3.8
if not defined PY (
  ver | "%SystemRoot%\System32\find.exe" "6.2." >nul
  if not errorlevel 1 if exist "%~dp0runtime38\python.exe" set "PY=%~dp0runtime38\python.exe"
)

if not defined PY if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY if exist "%~dp0runtime38\python.exe" set "PY=%~dp0runtime38\python.exe"
if defined PY (
  echo [env] Bundled runtime: %PY%
  goto :has_python
)
REM Validate candidate really runs: skip Windows Store alias stubs (exit 9009)
for %%C in (python py) do (
  if not defined PY (
    where %%C >nul 2>nul
    if not errorlevel 1 (
      %%C -c "import sys" >nul 2>nul
      if not errorlevel 1 set "PY=%%C"
    )
  )
)
if defined PY goto :has_python
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
  set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
  goto :has_python
)
if exist "%ProgramFiles%\Python312\python.exe" (
  set "PY=%ProgramFiles%\Python312\python.exe"
  goto :has_python
)

echo [env] Python not found; trying winget to install Python 3.12 ...
where winget >nul 2>nul
if errorlevel 1 goto :download_python
winget install --id Python.Python.3.12 -e --source winget --silent --accept-package-agreements --accept-source-agreements
echo.
echo [env] Install finished; re-detecting Python...
set "PY="
set "PATH=%LOCALAPPDATA%\Programs\Python\Python312;%LOCALAPPDATA%\Programs\Python\Python312\Scripts;%PATH%"
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%ProgramFiles%\Python312\python.exe" set "PY=%ProgramFiles%\Python312\python.exe"
if not defined PY (
  for %%C in (python py) do (
    if not defined PY (
      where %%C >nul 2>nul
      if not errorlevel 1 (
        %%C -c "import sys" >nul 2>nul
        if not errorlevel 1 set "PY=%%C"
      )
    )
  )
)
if defined PY goto :has_python
goto :download_python

:download_python
echo.
echo [env] winget unavailable/failed; downloading Python 3.12 installer from python.org ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; try { Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe' -OutFile (Join-Path $env:TEMP 'juliang_python312.exe') -UseBasicParsing } catch { exit 1 }"
set "PYEXE=%TEMP%\juliang_python312.exe"
if errorlevel 1 goto :no_python
if not exist "%PYEXE%" goto :no_python
echo [env] Installing Python 3.12 silently ...
"%PYEXE%" /quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_launcher=1
echo.
echo [env] Install finished; re-detecting Python...
set "PY="
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%ProgramFiles%\Python312\python.exe" set "PY=%ProgramFiles%\Python312\python.exe"
if defined PY goto :has_python

:no_python
echo.
echo [error] Python is not available.
echo         Install Python 3.10+ from https://www.python.org/downloads/
echo         (tick "Add python.exe to PATH"), then double-click start.bat again.
echo.
pause
exit /b 1

:has_python
echo [env] Python launcher: %PY%
REM Windows 7 + Py3.8 may lack the Universal C Runtime (KB2999226).
REM Only run the bundled installer on real Windows 7 (version 6.1).
ver | "%SystemRoot%\System32\find.exe" "6.1." >nul
if errorlevel 1 goto :ucrt_done
echo %PY% | "%SystemRoot%\System32\find.exe" /i "runtime38" >nul
if errorlevel 1 goto :ucrt_done
if exist "%SystemRoot%\System32\api-ms-win-crt-runtime-l1-1-0.dll" goto :ucrt_done
if not exist "%~dp0vc_redist.x64.exe" goto :ucrt_done
echo [env] Installing VC++ runtime (UCRT) for Windows 7 ...
start /wait "" "%~dp0vc_redist.x64.exe" /install /quiet /norestart
:ucrt_done
echo.

REM ---------- 2) run the embedded Python launcher (env/install, sync, build, push, start) ----------
REM The Python code is the section after the marker line at the bottom of this file.
set "JULIANG_PY_LAUNCH=import sys,pathlib;src=pathlib.Path(sys.argv[1]).read_text(encoding='utf-8');code=src.split('\n#@@PYTHON_CODE_START@@',1)[1];exec(compile(code,'start.bat','exec'),{'__name__':'__main__','__file__':sys.argv[1]})"
"%PY%" -I -c "%JULIANG_PY_LAUNCH%" "%~f0"
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
  echo [done] Services stopped.
) else (
  echo [done] Startup script exited with code %RC%. See log above.
)
echo.
pause
exit /b %RC%

#@@PYTHON_CODE_START@@
"""一键启动（唯一入口：本文件即项目根目录 start.bat，全部逻辑内嵌在此）：

1. 环境自检/自动安装：Python、Git、pip 依赖、Node.js/npm、Chrome、前端依赖，缺失自动安装；
2. Git 自动同步：空目录自动从 GitHub 拉取项目代码；fetch 远端；本地落后且工作区干净时自动 pull --ff-only；
3. 校验：前端生产构建，失败则不提交/不推送/不启动；
4. 推送：校验通过后，有改动或未推送提交则自动 commit + push 到 GitHub；
5. 重启后端（8765）与前端（5273），确保最新拉取的代码/前端真正生效。

用法：直接双击项目根目录 start.bat
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WEB_HOST = os.environ.get("JULIANG_WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.environ.get("JULIANG_WEB_PORT", "8765"))
PROBE_HOST = "127.0.0.1" if WEB_HOST in ("0.0.0.0", "::", "") else WEB_HOST

FRONTEND_HOST = "127.0.0.1"
FRONTEND_PORT = int(os.environ.get("JULIANG_FRONTEND_PORT", "5273"))
FRONTEND_URL = f"http://{FRONTEND_HOST}:{FRONTEND_PORT}/vue/#/"
BACKEND_URL = f"http://{PROBE_HOST}:{WEB_PORT}"
# 当前目录还没有项目代码时，从这个仓库自动拉取
REPO_URL = os.environ.get("JULIANG_REPO_URL", "https://github.com/18310597297/-.git")

# Windows Job Object（KILL_ON_JOB_CLOSE）：启动器/终端断开时由系统回收全部子进程与后代（含 Chrome）
_JOB_HANDLE = None


def _process_alive(pid: int) -> bool:
    """判断 PID 是否存活（Windows 用 OpenProcess/GetExitCodeProcess，其它平台 os.kill 0）。"""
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
            h = k32.OpenProcess(0x1000, False, int(pid))
            if not h:
                return False
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return True
                return int(code.value) == 259
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _create_kill_on_close_job():
    """创建 Job Object（关闭句柄即杀掉组内所有进程）；非 Windows 返回 None。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            k32.CloseHandle(job)
            return None
        return job
    except Exception:  # noqa: BLE001
        return None


def _assign_process_to_job(job, pid: int) -> bool:
    """把子进程加入 Job Object（其后代默认继承该 Job，终端断开时一并终止）。"""
    if not job or not pid or os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        # PROCESS_SET_QUOTA(0x0100) | PROCESS_TERMINATE(0x0001)，AssignProcessToJobObject 所需
        h = k32.OpenProcess(0x0100 | 0x0001, False, int(pid))
        if not h:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(job, h))
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return False


def _terminate_job(job) -> None:
    """立即终止 Job Object 内全部进程（含后端派生的 Chrome 等后代）并关闭句柄。"""
    if not job:
        return
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.TerminateJobObject(job, 1)
            k32.CloseHandle(job)
    except Exception:  # noqa: BLE001
        pass

# (import 名, 安装名) —— 运行必需的第三方包；Py3.8 使用兼容旧版本
if sys.version_info < (3, 9):
    REQUIRED_PKGS = [
        ("fastapi", "fastapi==0.99.1"),
        ("uvicorn", "uvicorn==0.22.0"),
        ("pydantic", "pydantic==1.10.15"),
        ("DrissionPage", "DrissionPage>=4.1.1.4"),
        ("requests", "requests>=2.31"),
        ("websocket", "websocket-client==1.6.4"),
        ("imageio_ffmpeg", "imageio-ffmpeg==0.4.9"),
    ]
else:
    REQUIRED_PKGS = [
        ("fastapi", "fastapi>=0.110"),
        ("uvicorn", "uvicorn>=0.29"),
        ("pydantic", "pydantic>=2.6"),
        ("DrissionPage", "DrissionPage>=4.1.1.4"),
        ("requests", "requests>=2.31"),
        ("websocket", "websocket-client>=1.7"),
        ("imageio_ffmpeg", "imageio-ffmpeg>=0.4.9"),
    ]

def _browser_candidates() -> list[str]:
    """按环境变量动态拼装浏览器常见安装路径（不写死盘符/安装位置）。"""
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    out = [
        os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(pfx86, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local, r"Google\Chrome\Beta\Application\chrome.exe"),
        os.path.join(pfx86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(local, r"Microsoft\Edge\Application\msedge.exe"),
    ]
    for name in ("chrome", "chrome.exe", "msedge", "msedge.exe",
                 "chromium", "chromium.exe"):
        w = shutil.which(name)
        if w:
            out.append(w)
    return out


def _registry_browser() -> str:
    """从 Windows 注册表 App Paths 动态查找浏览器（安装路径不固定）。"""
    try:
        import winreg
    except Exception:  # noqa: BLE001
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


def log(msg: str = "") -> None:
    print(msg, flush=True)


def line() -> None:
    log("-" * 52)


# ---------------------------------------------------------------------------
# 通用命令执行
# ---------------------------------------------------------------------------

def run(cmd: list[str], cwd: Path | None = None, timeout: int = 900,
        env: dict | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.setdefault("PYTHONUTF8", "1")
    full_env.setdefault("PYTHONIOENCODING", "utf-8")
    # 首次在新电脑拉取私有仓库时允许 Git Credential Manager 弹出 GitHub 登录
    full_env.setdefault("GCM_INTERACTIVE", "auto")
    if env:
        full_env.update(env)
    proc = subprocess.Popen(
        cmd, cwd=str(cwd or ROOT), env=full_env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True)
        else:
            proc.kill()
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def git(*args: str, check: bool = False, timeout: int = 120) -> subprocess.CompletedProcess:
    cp = run(["git", *args], cwd=ROOT, timeout=timeout)
    if check and cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout or "git 执行失败").strip())
    return cp


# Git 网络快速失败参数：直连无代理网络容易长时间卡住，限制低速/超时后迅速切换镜像
_GIT_FAST_FAIL = [
    "-c", "http.version=HTTP/1.1",
    "-c", "http.lowSpeedLimit=1000",
    "-c", "http.lowSpeedTime=15",
]

# 直连 GitHub 不通时自动尝试的国内镜像（可用 JULIANG_GITHUB_MIRROR 环境变量覆盖，多个用逗号分隔）
# 顺序按国内实测可用性排列，ghfast 放最后避免首轮踩死镜像
GITHUB_MIRRORS = [
    "https://ghproxy.net/",
    "https://gh-proxy.com/",
    "https://ghfast.top/",
]


def _mirror_prefixes() -> list[str]:
    raw = os.environ.get("JULIANG_GITHUB_MIRROR", "").strip()
    items = [x.strip() for x in raw.split(",") if x.strip()] if raw else GITHUB_MIRRORS
    return [x if x.endswith("/") else x + "/" for x in items]


def _sync_hint_path() -> Path:
    return ROOT / ".git" / "juliang_sync_hint.json"


def _read_sync_hint() -> str:
    """读取上次成功的拉取方式（direct 或 mirror:<prefix>），下次优先使用减少失败等待。"""
    try:
        import json
        raw = _sync_hint_path().read_text(encoding="utf-8")
        return str(json.loads(raw).get("endpoint") or "")
    except Exception:  # noqa: BLE001
        return ""


def _write_sync_hint(endpoint: str) -> None:
    try:
        import json
        p = _sync_hint_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"endpoint": endpoint, "updated": int(time.time())}), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _direct_fetch_timeout(timeout: int) -> int:
    try:
        return max(8, min(35, int(os.environ.get("JULIANG_GIT_DIRECT_TIMEOUT", "25"))))
    except Exception:  # noqa: BLE001
        return 25


def _mirror_fetch_timeout(timeout: int) -> int:
    try:
        return max(10, min(90, int(os.environ.get("JULIANG_GIT_MIRROR_TIMEOUT", "45"))))
    except Exception:  # noqa: BLE001
        return 45


def _fetch_direct_once(timeout: int) -> subprocess.CompletedProcess:
    try:
        return git(*_GIT_FAST_FAIL, "fetch", "origin", timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(["git", "fetch"], 1, "", f"直连 GitHub 超时（>{timeout}s）")


def _fetch_mirror_once(url: str, timeout: int) -> subprocess.CompletedProcess:
    try:
        return run(
            ["git", "-c", "credential.helper=", *_GIT_FAST_FAIL,
             "fetch", "--no-tags", url, "+refs/heads/*:refs/remotes/origin/*"],
            cwd=ROOT, timeout=timeout,
            env={"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"},
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(["git", "fetch"], 1, "", f"镜像超时（>{timeout}s）")


def _tail_line(cp: subprocess.CompletedProcess) -> str:
    return ((cp.stderr or cp.stdout or "").strip().splitlines() or [""])[-1][:140]


def fetch_origin_with_mirrors(timeout: int = 120, attempts: int = 3) -> tuple[subprocess.CompletedProcess, str]:
    """无代理网络拉取远端：快速失败直连 1 次 → 依次尝试国内镜像，并记住上次成功通道。

    返回 (CompletedProcess, 使用的镜像前缀)；直连成功时镜像前缀为空串。
    镜像仅用于拉取公开仓库代码，匿名访问，不发送本机 GitHub 凭据。
    """
    probe = git("remote", "get-url", "origin")
    base = probe.stdout.strip() if probe.returncode == 0 else ""
    if not base:
        base = REPO_URL
    is_github = "github.com" in base
    prefixes = _mirror_prefixes() if is_github else []
    hint = _read_sync_hint()

    jobs: list[tuple[str, str]] = []
    if is_github:
        jobs.append(("direct", ""))
    for pre in prefixes:
        jobs.append(("mirror", pre))
    # 上次成功的通道放最前（若仍可用则直接成功，不再反复撞直连/其它镜像）
    if hint:
        want = ("direct", "") if hint == "direct" else ("mirror", hint[7:] if hint.startswith("mirror:") else "")
        if want in jobs:
            jobs.remove(want)
            jobs.insert(0, want)

    last = subprocess.CompletedProcess(["git", "fetch"], 1, "", "fetch failed")
    dtimeout = _direct_fetch_timeout(timeout)
    mtimeout = _mirror_fetch_timeout(timeout)
    for kind, prefix in jobs:
        if kind == "direct":
            log(f"[git] 尝试直连 GitHub（限时 {dtimeout}s）…")
            cp = _fetch_direct_once(dtimeout)
            if cp.returncode == 0:
                _write_sync_hint("direct")
                return cp, ""
            last = cp
            log(f"[git] 直连不可用：{_tail_line(cp)}")
            continue
        url = prefix + base
        log(f"[git] 尝试国内镜像：{prefix}")
        cp = _fetch_mirror_once(url, mtimeout)
        if cp.returncode == 0:
            _write_sync_hint("mirror:" + prefix)
            log(f"[git] 已通过国内镜像获取代码/远端信息：{prefix}")
            return cp, prefix
        last = cp
        log(f"[git] 镜像 {prefix} 不可用：{_tail_line(cp)}")
    return last, ""


def port_in_use(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def http_ok(url: str, timeout: float = 3.0) -> bool:
    """用原生 socket 发 HTTP GET 判断是否可用（避开 urllib 的代理/编码问题）。"""
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname or PROBE_HOST
        port = u.port or 80
        path = u.path or "/"
        s = socket.create_connection((host, port), timeout=timeout)
        try:
            s.settimeout(timeout)
            req = f"GET {path} HTTP/1.0\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
            s.sendall(req.encode("ascii"))
            buf = b""
            while len(buf) < 64:
                chunk = s.recv(64)
                if not chunk:
                    break
                buf += chunk
            first = buf.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            parts = first.split()
            return len(parts) >= 2 and parts[1] == "200"
        finally:
            s.close()
    except Exception:
        return False


def service_alive(host: str, port: int) -> bool:
    """端口上响应的确实是本项目的后端（/api/health 返回 200，轻量不访问浏览器）。"""
    return http_ok(f"http://{host}:{port}/api/health")


def wait_port(host: str, port: int, timeout: int = 40) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if port_in_use(host, port):
            return True
        time.sleep(0.5)
    return False


def http_probe(url: str, timeout: float = 2.0) -> tuple:
    """原生 socket 请求并返回 (状态码, 响应体摘要, 错误信息)；用于健康检查诊断。"""
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname or PROBE_HOST
        port = u.port or 80
        path = u.path or "/"
        s = socket.create_connection((host, port), timeout=timeout)
        try:
            s.settimeout(timeout)
            s.sendall(
                f"GET {path} HTTP/1.0\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n".encode("ascii"))
            chunks = []
            total = 0
            while total < 8192:
                chunk = s.recv(2048)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
        finally:
            s.close()
        text = raw.decode("utf-8", errors="replace")
        head, _, body = text.partition("\r\n\r\n")
        first = (head.splitlines() or [""])[0]
        parts = first.split()
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
        return code, body.strip()[:300], ""
    except Exception as e:  # noqa: BLE001
        return None, "", str(e)[:140]


def wait_backend(timeout: int = 90, proc=None, state: dict = None) -> bool:
    """等待后端 /api/health 有 HTTP 响应；进程提前退出时立即返回 False。

    200 = 健康；503 = 已启动但健康检查降级（如磁盘低于 200MB），返回 True 并记录状态，
    由调用方输出提示后继续启动，避免卡死等满超时；其它状态码立即失败并带出响应体。
    """
    end = time.time() + timeout
    while time.time() < end:
        code, body, err = http_probe(f"http://{PROBE_HOST}:{WEB_PORT}/api/health")
        if state is not None:
            state.clear()
            state.update({"status": code, "body": body, "error": err})
        if code == 200:
            return True
        if code == 503:
            return True
        if code is not None:
            return False
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.5)
    return False


def _tail_text(path: Path, limit: int = 1600) -> str:
    """读取日志末尾，用于启动失败时直接展示根因。"""
    try:
        p = Path(path)
        if not p.exists():
            return ""
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit * 4))
            return f.read().decode("utf-8", errors="replace")[-limit:].strip()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Git：自动拉取 → 校验 → 自动推送
# ---------------------------------------------------------------------------

def ensure_repo() -> tuple[bool, str]:
    """当前目录还没有项目代码时，自动从 GitHub 拉取到当前目录。

    返回 (is_repo, note)：
    - 已是本目录 Git 仓库且已有项目代码 → (True, "")；
    - 已有项目代码但不是本目录 Git 仓库 → (False, 说明)；
    - 空目录/只有启动脚本/空仓库（上次拉取未完成）→ 自动 init + remote + fetch + checkout 拉取。
    """
    if not shutil.which("git") and not ensure_git():
        return False, "未找到 git 且自动安装失败，跳过远端拉取/校验/推送"
    has_code = (ROOT / "app" / "main.py").exists()
    top = git("rev-parse", "--show-toplevel")
    same_repo = False
    if top.returncode == 0:
        root_norm = os.path.normcase(str(ROOT))
        top_norm = os.path.normcase(str(Path(top.stdout.strip()).resolve()))
        same_repo = top_norm == root_norm
    if same_repo and has_code:
        return True, ""
    if not same_repo and has_code:
        return False, "当前目录是本地项目代码（非 Git 仓库），跳过远端拉取/校验/推送"
    if not REPO_URL:
        return False, "未配置仓库地址，跳过自动拉取代码"

    log(f"[git] 当前目录尚无项目代码，自动从 GitHub 拉取：{REPO_URL}")
    if not same_repo:
        init = git("init")
        if init.returncode != 0:
            raise RuntimeError("git init 失败：" + (init.stderr or init.stdout or "").strip()[:400])
    # 确保 origin 指向配置的仓库地址（已有但不同则更新）
    probe = git("remote", "get-url", "origin")
    cur_url = probe.stdout.strip() if probe.returncode == 0 else ""
    if not cur_url:
        git("remote", "add", "origin", REPO_URL)
    elif cur_url != REPO_URL:
        git("remote", "set-url", "origin", REPO_URL)
    fetch, via_mirror = fetch_origin_with_mirrors(timeout=180, attempts=3)
    if fetch.returncode != 0:
        err = (fetch.stderr or fetch.stdout or "").strip()[:600]
        raise RuntimeError(
            "从 GitHub 拉取代码失败（直连与国内镜像均不可用；若开启了代理请设置 HTTPS_PROXY 后重试；"
            "也可直接把本机完整项目文件夹拷贝到当前目录后再运行）：\n" + err)
    branch = "main"
    checkout = git("checkout", "-f", "-B", branch, f"origin/{branch}")
    if checkout.returncode != 0:
        # 远端默认分支可能不叫 main：从远端分支里找 main/master/第一个分支
        refs = [x.strip() for x in git("branch", "-r").stdout.splitlines() if x.strip()]
        refs = [r for r in refs if r != "origin/HEAD" and "->" not in r]
        pick = next((r for r in refs if r.endswith("/main")), "")
        if not pick:
            pick = next((r for r in refs if r.endswith("/master")), refs[0] if refs else "")
        if not pick:
            raise RuntimeError(
                "远端仓库没有可用分支，无法拉取项目代码：\n"
                + (checkout.stderr or checkout.stdout or "").strip()[:400])
        branch = pick.split("/", 1)[-1]
        checkout = git("checkout", "-f", "-B", branch, pick)
    if checkout.returncode != 0:
        err = (checkout.stderr or checkout.stdout or "").strip()[:600]
        raise RuntimeError("检出项目代码失败：\n" + err)
    if not (ROOT / "app" / "main.py").exists():
        raise RuntimeError("已从远端检出，但当前目录仍缺少 app/main.py，请确认仓库内容完整后重试。")
    log("[git] 项目代码已拉取到当前目录")
    return True, ""


def preflight_git() -> tuple[bool, str]:
    """校验 Git 与远端同步情况；本地落后时自动同步到远端最新代码。

    返回 (can_push, note)。无远端/访问远端失败时返回 False（仅本地校验启动）。
    本地落后且工作区干净 → pull --ff-only；
    本地落后且存在未提交改动/本地分叉提交 → 不备份，直接丢弃本地改动并对齐远端最新代码继续执行。
    """
    is_repo, note = ensure_repo()
    if not is_repo:
        return False, note

    remotes = [x.strip() for x in git("remote").stdout.splitlines() if x.strip()]
    if "origin" not in remotes:
        return False, "未配置 origin 远程仓库，跳过远端拉取/校验/推送（配置后自动生效）"

    branch = git("branch", "--show-current").stdout.strip() or "main"
    remote_ref = f"origin/{branch}"
    log(f"[git] 校验远端代码：origin / {branch}")
    fetch, via_mirror = fetch_origin_with_mirrors(timeout=60, attempts=3)
    if fetch.returncode != 0:
        err = (fetch.stderr or fetch.stdout or "").strip()[:600]
        return False, ("无法访问远端（直连与国内镜像均不可用），"
                       "跳过远端拉取/校验/推送：" + err)

    has_remote = git("rev-parse", "--verify", remote_ref).returncode == 0
    if has_remote:
        behind = git("rev-list", "--count", f"HEAD..{remote_ref}").stdout.strip()
        ahead = git("rev-list", "--count", f"{remote_ref}..HEAD").stdout.strip()
        if behind and behind != "0":
            dirty_tracked = git("status", "--porcelain", "--untracked-files=no").stdout.strip()
            if dirty_tracked or (ahead and ahead != "0"):
                # 不做备份：直接丢弃本地改动/分叉，对齐远端最新代码
                log(f"[git] 检测到本地改动/分叉，直接对齐远端最新代码（落后 {behind} 个提交）…")
                rr = git("reset", "--hard", remote_ref, timeout=60)
                if rr.returncode != 0:
                    err = (rr.stderr or rr.stdout or "").strip()[:800]
                    raise RuntimeError("自动切换到远端最新代码失败：\n" + err)
                log("[git] 已更新到远端最新代码")
                ahead = "0"
                behind = "0"
            else:
                log(f"[git] 检测到远端领先 {behind} 个提交，自动拉取 origin/{branch} …")
                if via_mirror:
                    # 已通过镜像更新了 origin/main 引用，这里只需本地快进合并，无需再联网
                    try:
                        pull = git("merge", "--ff-only", remote_ref, timeout=120)
                    except subprocess.TimeoutExpired:
                        raise RuntimeError("自动拉取超时，请稍后重试。")
                else:
                    try:
                        pull = git("pull", "--ff-only", "origin", branch, timeout=120)
                    except subprocess.TimeoutExpired:
                        raise RuntimeError("自动拉取 GitHub 超时，请检查网络后重试。")
                if pull.returncode != 0:
                    err = (pull.stderr or pull.stdout or "").strip()[:800]
                    raise RuntimeError("自动拉取失败（git pull --ff-only）：\n" + err)
                log("[git] 自动拉取完成，已更新到远端最新代码")
        if ahead and ahead != "0":
            log(f"[git] 本地领先远端 {ahead} 个提交，校验通过后将自动推送")
        elif not (behind and behind != "0"):
            log("[git] 本地与远端代码一致")
    else:
        log(f"[git] 远端尚无分支 {remote_ref}，首次推送时将创建")
    return True, ""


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


def refresh_path() -> None:
    """自动安装工具后刷新 PATH：合并注册表系统/用户 PATH 与常见安装目录。"""
    extra = [
        r"C:\Program Files\Git\cmd",
        r"C:\Program Files\Git\bin",
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "cmd"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "nodejs"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "nodejs"),
        os.path.expandvars(r"%APPDATA%\npm"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python312"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python312\Scripts"),
        os.path.expandvars(r"%ProgramFiles%\Python312"),
    ]
    parts = [os.environ.get("PATH", "")]
    if os.name == "nt":
        try:
            import winreg
            for root, sub in (
                (winreg.HKEY_LOCAL_MACHINE,
                 r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                (winreg.HKEY_CURRENT_USER, "Environment"),
            ):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        val, _ = winreg.QueryValueEx(k, "Path")
                        parts.append(str(val))
                except OSError:
                    pass
        except Exception:  # noqa: BLE001
            pass
    parts.extend(extra)
    seen = set()
    merged: list[str] = []
    for chunk in parts:
        for item in str(chunk).split(os.pathsep):
            item = item.strip().strip('"')
            if not item:
                continue
            key = os.path.normcase(item)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    os.environ["PATH"] = os.pathsep.join(merged)


def winget_install(pkg_id: str, label: str) -> bool:
    """用 winget 静默安装指定软件；安装后刷新 PATH。"""
    winget = shutil.which("winget")
    if not winget:
        log(f"[跳过] 未找到 winget，无法自动安装 {label}。")
        return False
    log(f"[安装] 正在用 winget 安装 {label}（{pkg_id}）…（可能需要几分钟）")
    try:
        r = subprocess.run([winget, "install", "--id", pkg_id, "-e", "--source", "winget",
                            "--silent", "--accept-package-agreements", "--accept-source-agreements"])
        ok = r.returncode == 0
    except Exception as e:  # noqa: BLE001
        log(f"[错误] winget 安装 {label} 失败：{e}")
        ok = False
    refresh_path()
    time.sleep(2)
    return ok


def install_python_via_winget() -> bool:
    """Python 版本过低时，尝试用 winget 联网安装 Python 3.12。"""
    return winget_install("Python.Python.3.12", "Python 3.12")


def _download(url: str, dest: Path, timeout: int = 600) -> bool:
    """下载文件到 dest（禁用代理，带简单错误处理）。"""
    log(f"[下载] {url}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "juliang-launcher"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=60) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
        ok = dest.exists() and dest.stat().st_size > 0
        if not ok:
            log("[错误] 下载结果为空")
        return ok
    except Exception as e:  # noqa: BLE001
        log(f"[错误] 下载失败：{e}")
        return False


def _winget_missing() -> bool:
    return not shutil.which("winget")


def install_git_fallback() -> bool:
    """winget 不可用时，从 GitHub 官方发布页下载 Git for Windows 并静默安装。"""
    if os.name != "nt":
        return False
    try:
        import json
        req = urllib.request.Request(
            "https://api.github.com/repos/git-for-windows/git/releases/latest",
            headers={"User-Agent": "juliang-launcher"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        url = ""
        for a in data.get("assets") or []:
            name = str(a.get("name") or "")
            if name.startswith("Git-") and name.endswith("-64-bit.exe"):
                url = str(a.get("browser_download_url") or "")
                break
        if not url:
            log("[错误] 未找到 Git for Windows 安装包下载地址")
            return False
        dest = Path(os.environ.get("TEMP", str(ROOT))) / "juliang_git_installer.exe"
        if not _download(url, dest):
            return False
        log("[安装] 静默安装 Git for Windows …")
        try:
            run([str(dest), "/VERYSILENT", "/NORESTART", "/SP-", "/CLOSEAPPLICATIONS"], timeout=900)
        except Exception as e:  # noqa: BLE001
            log(f"[错误] Git 安装器执行失败：{e}")
        refresh_path()
        return bool(shutil.which("git"))
    except Exception as e:  # noqa: BLE001
        log(f"[错误] 备用安装 Git 失败：{e}")
        return False


def install_node_fallback() -> bool:
    """winget 不可用时，从 nodejs.org 下载 Node.js LTS 的 MSI 并静默安装。"""
    if os.name != "nt":
        return False
    try:
        import json
        req = urllib.request.Request(
            "https://nodejs.org/dist/index.json",
            headers={"User-Agent": "juliang-launcher"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=30) as r:
            rows = json.loads(r.read().decode("utf-8"))
        ver = ""
        for row in rows:
            if row.get("lts"):
                ver = str(row.get("version") or "")
                break
        if not ver:
            log("[错误] 未获取到 Node.js LTS 版本号")
            return False
        url = f"https://nodejs.org/dist/{ver}/node-{ver}-x64.msi"
        dest = Path(os.environ.get("TEMP", str(ROOT))) / "juliang_node_installer.msi"
        if not _download(url, dest):
            return False
        log("[安装] 静默安装 Node.js LTS …")
        try:
            run(["msiexec", "/i", str(dest), "/qn", "/norestart"], timeout=900)
        except Exception as e:  # noqa: BLE001
            log(f"[错误] Node.js 安装器执行失败：{e}")
        refresh_path()
        return True
    except Exception as e:  # noqa: BLE001
        log(f"[错误] 备用安装 Node.js 失败：{e}")
        return False


def ensure_git() -> bool:
    """确保 git 可用；缺失时自动安装（winget 优先，失败时官网下载安装包）。"""
    if shutil.which("git"):
        return True
    log("[缺失] 未找到 git，尝试自动安装 Git for Windows …")
    if winget_install("Git.Git", "Git for Windows") and shutil.which("git"):
        return True
    log("[提示] winget 安装 Git 未成功，改用官网安装包 …")
    if install_git_fallback():
        return True
    return bool(shutil.which("git"))


def ensure_node() -> str:
    """确保 Node.js(>=18) 与 npm 可用；缺失/过低时自动用 winget 安装 LTS。"""
    def _find_npm() -> str | None:
        return shutil.which("npm") or shutil.which("npm.cmd") or shutil.which("npm.exe")

    def _node_ok() -> bool:
        node = shutil.which("node") or shutil.which("node.exe")
        if not node or not _find_npm():
            return False
        try:
            cp = run([node, "-v"], timeout=15)
            ver = (cp.stdout or "").strip().lstrip("v")
            major = int(ver.split(".")[0]) if ver else 0
            return major >= 18
        except Exception:  # noqa: BLE001
            return False

    if _node_ok():
        return _find_npm() or ""
    log("[缺失] 未找到可用的 Node.js(>=18)/npm，尝试自动安装 Node.js LTS …")
    winget_install("OpenJS.NodeJS.LTS", "Node.js LTS")
    if not _node_ok():
        log("[提示] winget 安装 Node.js 未成功，改用官网安装包 …")
        install_node_fallback()
    npm = _find_npm()
    if not _node_ok() or not npm:
        raise RuntimeError(
            "Node.js/npm 不可用且自动安装未成功，请手动安装 Node.js 18+"
            "（https://nodejs.org/）后重新双击 start.bat")
    return npm


def check_dirs() -> tuple[bool, str]:
    """校验数据/文件目录存在且可写。"""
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


def check_python() -> tuple[bool, str]:
    v = sys.version_info
    ver = f"{v.major}.{v.minor}.{v.micro}"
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
    """动态探测本机浏览器：配置/JULIANG_DP_BROWSER → 注册表 → PATH/常见目录。"""
    try:
        from app import config  # type: ignore
        p = str(config.DP_BROWSER_PATH)
        if p and Path(p).exists():
            return p
    except Exception:
        pass
    reg = _registry_browser()
    if reg:
        return reg
    for p in _browser_candidates():
        if p and Path(p).exists():
            return p
    return None


def pip_install(specs: list[str]) -> bool:
    if not specs:
        return True
    env_idx = os.environ.get("JULIANG_PIP_INDEX", "").strip()
    indexes = [env_idx] if env_idx else []
    for m in ("https://pypi.tuna.tsinghua.edu.cn/simple",
              "https://mirrors.aliyun.com/pypi/simple/"):
        if m not in indexes:
            indexes.append(m)
    indexes.insert(0, "")  # 先试默认源，失败/超时再切国内镜像
    for idx in indexes:
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
               "--no-input", "--timeout", "20", "--retries", "1",
               *(["-i", idx] if idx else []), *specs]
        source = idx or "默认源"
        log(f"[安装] pip install（{source}）{' '.join(specs)}")
        try:
            r = subprocess.run(cmd)
            if r.returncode == 0:
                return True
        except Exception as e:  # noqa: BLE001
            log(f"[错误] pip 安装失败（{source}）：{e}")
        time.sleep(1)
    return False


def try_install_chrome() -> str | None:
    winget_install("Google.Chrome", "Google Chrome")
    return find_chrome()


def node_deps_ready(frontend: Path) -> bool:
    """前端依赖是否完整：关键包都在、且 package.json 没比安装记录更新。"""
    nm = frontend / "node_modules"
    if not nm.is_dir():
        return False
    for rel in ("vite", "vue", "vue-router", "echarts", "@vitejs/plugin-vue"):
        if not (nm / rel).exists():
            return False
    lock = nm / ".package-lock.json"
    pkg = frontend / "package.json"
    try:
        if lock.exists() and pkg.exists() and pkg.stat().st_mtime > lock.stat().st_mtime:
            return False
    except OSError:
        pass
    return True


def ensure_node_deps(npm: str | None = None) -> None:
    """确保前端依赖完整；缺失/不完整时自动 npm install。"""
    npm = npm or shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        npm = ensure_node()
    frontend = ROOT / "frontend"
    if node_deps_ready(frontend):
        log("[检查] 前端依赖齐全。")
        return
    log("[安装] 前端依赖缺失或不完整，正在执行 npm install …")
    cp = run([npm, "install"], cwd=frontend, timeout=900)
    if cp.returncode != 0:
        tail = ((cp.stdout or "") + "\n" + (cp.stderr or "")).strip().splitlines()
        raise RuntimeError("npm install 失败\n" + "\n".join(tail[-20:]))
    if not node_deps_ready(frontend):
        raise RuntimeError("npm install 已执行但前端依赖仍不完整，请检查网络后重试")
    log("[完成] 前端依赖已安装。")


def ensure_tools() -> bool:
    """环境工具/安装包校验与自动安装（不依赖项目代码，可在同步代码前执行）。"""
    log("=" * 52)
    log(" 巨量引擎自动化 —— 启动前环境自检")
    log("=" * 52)

    # 1) Python
    ok, desc = check_python()
    log(f"[检查] {desc}")
    if not ok:
        log("[错误] " + desc)
        if install_python_via_winget():
            log("[提示] Python 已安装/升级。请关闭本窗口后重新双击 start.bat（新解释器需重开窗口生效）。")
        else:
            log("       请手动安装 Python 3.10+（https://www.python.org/downloads/）后重试。")
        return False

    # 2) Git
    if ensure_git():
        log("[检查] git 可用。")
    else:
        log("[警告] 未找到 git 且自动安装失败；无法自动同步代码，仅本地运行。")

    # 3) Python 依赖包
    miss = missing_packages()
    if miss:
        log("[缺失] Python 依赖包：" + ", ".join(m[0] for m in miss))
        if not ensure_pip():
            return False
        specs = [m[1] for m in miss]
        if not pip_install(specs):
            log("[错误] Python 依赖安装失败，请检查网络后重试。")
            return False
        still = missing_packages()
        if still:
            log("[错误] 安装后仍缺少：" + ", ".join(m[0] for m in still))
            return False
        log("[完成] Python 依赖已安装。")
    else:
        log("[检查] Python 依赖齐全。")

    # 4) Node.js / npm
    npm = ensure_node()
    log("[检查] Node.js/npm 可用。")

    # 5) 浏览器
    chrome = find_chrome()
    if not chrome:
        log("[缺失] 未找到 Chrome / Edge，尝试自动安装 Chrome…")
        chrome = try_install_chrome()
    if chrome:
        log(f"[检查] 浏览器(Chromium): {chrome}")
    else:
        log("[警告] 未找到 Chrome / Edge。浏览器相关功能将不可用；")
        log("       请手动安装 Chrome（https://www.google.com/chrome/）后重启本程序。")

    return True


def bootstrap() -> bool:
    """项目级校验：数据目录可写 + 前端依赖安装（需在代码同步之后执行）。"""
    dir_ok, dir_msg = check_dirs()
    if dir_ok:
        log("[检查] 数据/文件目录可写。")
    else:
        log("[错误] 目录不可写： " + dir_msg)
        log("       请检查磁盘权限，或用环境变量 JULIANG_DB / 项目路径指向可写位置后重试。")
        return False

    ensure_node_deps()
    log("[检查] 环境就绪。")
    return True


# ---------------------------------------------------------------------------
# 校验：前端生产构建
# ---------------------------------------------------------------------------

def run_validation() -> None:
    """前端生产构建校验；失败抛异常。"""
    log("\n[校验] 前端生产构建")
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        raise RuntimeError("未找到 npm，无法构建前端")
    frontend = ROOT / "frontend"
    if not (frontend / "node_modules").exists():
        raise RuntimeError("frontend/node_modules 不存在，请先在 frontend 目录执行 npm install")
    cp = run([npm, "run", "build"], cwd=frontend, timeout=600)
    if cp.returncode != 0:
        tail = ((cp.stdout or "") + "\n" + (cp.stderr or "")).strip().splitlines()
        raise RuntimeError("前端构建失败\n" + "\n".join(tail[-25:]))
    log("      前端构建通过")


def push_if_needed(can_push: bool, note: str) -> None:
    if not can_push:
        log(f"\n[git] {note}")
        return
    if os.environ.get("JULIANG_SKIP_PUSH", "").strip() in ("1", "true", "True", "yes"):
        log("\n[git] JULIANG_SKIP_PUSH 已开启，跳过推送（仅拉取/启动）")
        return
    status = git("status", "--porcelain").stdout.strip()
    branch = git("branch", "--show-current").stdout.strip() or "main"
    ahead = "0"
    if git("rev-parse", "--verify", f"origin/{branch}").returncode == 0:
        ahead = git("rev-list", "--count", f"origin/{branch}..HEAD").stdout.strip() or "0"
    dirty = bool(status)
    if not dirty and ahead == "0":
        log("\n[git] 无改动、无待推送提交")
        return
    if dirty:
        log(f"\n[git] 提交本地改动：\n{status[:1200]}")
        git("add", "-A", check=True)
        msg = f"chore: auto sync {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        cp = git("commit", "-m", msg)
        if cp.returncode != 0:
            text = (cp.stderr or cp.stdout or "").strip()
            if "nothing to commit" not in text:
                raise RuntimeError("git commit 失败：" + text[:800])
    if _read_sync_hint().startswith("mirror:") and os.environ.get("JULIANG_FORCE_PUSH", "").strip() not in ("1", "true", "True"):
        log("[git] 当前网络需通过国内镜像拉取（直连 GitHub 不通），跳过自动推送；本地改动已提交，"
            "联网后手动 git push 即可（需要强制尝试可设 JULIANG_FORCE_PUSH=1）")
        return
    log(f"[git] 推送到 origin/{branch} …")
    push = subprocess.CompletedProcess(["git", "push"], 1, "", "push failed")
    for i in range(1, 3):
        try:
            push = git(*_GIT_FAST_FAIL, "push", "origin", "HEAD", timeout=45)
        except subprocess.TimeoutExpired:
            push = subprocess.CompletedProcess(["git", "push"], 1, "", "推送 GitHub 超时（>45s）")
        if push.returncode == 0:
            break
        if i < 2:
            log(f"[git] 推送失败（{_tail_line(push)}），重试一次…")
            time.sleep(3)
    if push.returncode != 0:
        log("[git] 推送失败（本地服务仍会启动）：目标机器无代理时只需拉取可不推送（设置 JULIANG_SKIP_PUSH=1），"
            "或稍后手动执行 git push -u origin main\n" + (push.stderr or push.stdout).strip()[:800])
    else:
        log("[git] 已推送")


# ---------------------------------------------------------------------------
# 启动后端 / 前端
# ---------------------------------------------------------------------------

def _listening_pids(port: int) -> list:
    """用 netstat 解析监听指定端口的进程 PID（Windows 通用，兼容 IPv4/IPv6）。"""
    try:
        cp = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                            errors="replace", timeout=15)
        out = cp.stdout or ""
    except Exception:
        return []
    pids = []
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING" or not parts[1].endswith(f":{port}"):
            continue
        pid = parts[4]
        if pid.isdigit() and int(pid) > 0 and pid not in pids:
            pids.append(pid)
    return pids


def _cmdline_pids(port: int) -> list:
    """按命令行查找占用指定端口的本项目后端/前端进程（netstat 无 LISTENING 行/旧版本卡死时兜底）。"""
    try:
        ps = (
            "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and "
            "$_.Name -match 'python|node' } | "
            "ForEach-Object { \"{0}`t{1}\" -f $_.ProcessId, $_.CommandLine }"
        )
        cp = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                            capture_output=True, text=True, errors="replace", timeout=15)
        out = cp.stdout or ""
    except Exception:
        return []
    pids: list = []
    me = str(os.getpid())
    port_flag = f"--port {int(port)}"
    port_eq = f"--port={int(port)}"
    for ln in out.splitlines():
        parts = ln.split("\t", 1)
        if len(parts) < 2 or not parts[0].strip().isdigit():
            continue
        pid, cmd = parts[0].strip(), parts[1].lower()
        if pid == me:
            continue
        backend = "uvicorn" in cmd and "app.main:app" in cmd
        frontend = "vite" in cmd and "node" in cmd
        if not (backend or frontend):
            continue
        hit_port = (port_flag in cmd) or (port_eq in cmd)
        # 端口匹配必杀；旧版本未显式带 --port 时也按本项目服务命令行特征识别后杀掉重启
        ours = hit_port or (port == WEB_PORT and backend) or (port == FRONTEND_PORT and frontend)
        if ours and pid not in pids:
            pids.append(pid)
    return pids


def _stop_port(port: int, label: str, pid_file: Path = None) -> bool:
    """停止旧服务进程，确保新拉取/新构建的代码真正生效。

    优先用端口监听 PID；WMI 常驻进程在某些环境 netstat 看不到 LISTENING 行时，
    再读取 logs/*.pid（启动时写入）作为兜底，避免旧后端停不掉导致无法重启。
    """
    pids = list(_listening_pids(port))
    # netstat 看不到监听行（权限/沙箱/跨会话启动）时，按命令行匹配本项目的 uvicorn/vite 进程
    for extra in _cmdline_pids(port):
        if extra not in pids:
            pids.append(extra)
    if pid_file and pid_file.exists():
        try:
            saved = int(pid_file.read_text(encoding="utf-8").strip())
        except Exception:
            saved = 0
        if saved > 0 and str(saved) not in [str(x) for x in pids]:
            try:
                chk = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {saved}", "/NH"],
                    capture_output=True, text=True, errors="replace", timeout=10)
                if str(saved) in (chk.stdout or ""):
                    pids.append(str(saved))
            except Exception:
                pass
    if not pids:
        return False
    log(f"[{label}] 发现旧进程（PID {', '.join(pids)}），正在重启以加载最新代码…")
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/PID", pid, "/T", "/F"],
                           capture_output=True, timeout=15)
        except Exception:
            pass
    end = time.time() + 10
    while time.time() < end:
        if not port_in_use(PROBE_HOST, port) and not port_in_use(FRONTEND_HOST, port):
            break
        time.sleep(0.5)
    return True


def _launch_child(cmd, cwd, log_path: Path, pid_path: Path) -> subprocess.Popen:
    """作为当前启动终端的子进程启动服务（终端断开/关闭时前后端及后代一并终止）。

    不脱离控制台、不新建进程组；子进程加入 KILL_ON_JOB_CLOSE 的 Job Object，
    启动器进程退出、终端断开或被结束时由系统回收全部子进程与后代（含 Chrome）。
    """
    out = open(log_path, "wb")
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), stdout=out, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, close_fds=True,
    )
    out.close()
    _assign_process_to_job(_JOB_HANDLE, proc.pid)
    try:
        pid_path.write_text(str(proc.pid), encoding="ascii")
    except Exception:
        pass
    return proc


def _hold_services(procs) -> None:
    """前台驻留等待服务进程，直到启动终端断开/关闭或服务异常退出时统一终止。"""
    parent_pid = os.getppid()
    try:
        while True:
            exited = [(name, p) for name, p in procs if p.poll() is not None]
            if exited:
                name, p = exited[0]
                log(f"\n[中止] {name}进程已退出（退出码 {p.returncode}），正在终止其余服务…")
                raise SystemExit(1)
            # 终端/启动器父进程消失（终端断开）→ 立即停止全部服务，不继续后台执行
            if parent_pid and not _process_alive(parent_pid):
                log("\n[断开] 启动终端已断开，正在停止前后端及所有子程序…")
                raise SystemExit(0)
            time.sleep(0.5)
    except KeyboardInterrupt:
        log("\n[停止] 收到 Ctrl+C，正在终止前后端及所有子程序…")
    finally:
        for _, p in procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        for _, p in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        # Job Object 兜底：连同后端派生的 Chrome 等后代一起终止
        _terminate_job(_JOB_HANDLE)


def start_backend() -> subprocess.Popen:
    if port_in_use(PROBE_HOST, WEB_PORT):
        # 旧版本/旧后端不管是否响应健康检查（可能卡死、健康检查 503、旧代码），都先直接杀掉再重启
        if not _stop_port(WEB_PORT, "后端", ROOT / "logs" / "backend.pid"):
            raise RuntimeError(
                f"端口 {WEB_PORT} 已被其它程序占用且无法识别为本项目后端，请手动结束占用进程后重试")
    if port_in_use(PROBE_HOST, WEB_PORT):
        raise RuntimeError(f"旧后端进程未能停止，端口 {WEB_PORT} 仍被占用")
    log(f"\n[后端] 启动 uvicorn：{BACKEND_URL}")
    logs = ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-u", "-m", "uvicorn", "app.main:app",
           "--host", WEB_HOST, "--port", str(WEB_PORT), "--log-level", "warning"]
    proc = _launch_child(cmd, ROOT, logs / "backend_auto.log", logs / "backend.pid")
    try:
        start_timeout = max(30, int(os.environ.get("JULIANG_BACKEND_START_TIMEOUT", "90")))
    except (TypeError, ValueError):
        start_timeout = 90
    health: dict = {}
    if not wait_backend(timeout=start_timeout, proc=proc, state=health):
        tail = _tail_text(logs / "backend_auto.log")
        code = proc.poll()
        if health.get("status") is not None:
            reason = (f"健康检查 /api/health 返回 HTTP {health['status']}："
                      f"{health.get('body') or '(无响应体)'}")
        elif health.get("error"):
            reason = f"健康检查 /api/health 连接失败：{health['error']}"
        else:
            reason = (f"后端进程已提前退出（退出码 {code}）" if code is not None
                      else f"后端在 {start_timeout}s 内未通过 /api/health 检查")
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            pass
        raise RuntimeError(
            f"后端启动失败：{reason}，请查看 {logs / 'backend_auto.log'}"
            + (f"\n--- backend_auto.log 末尾 ---\n{tail}" if tail else
               "\n（backend_auto.log 为空：多为端口被占用/依赖缺失/Python 无法启动）"))
    if health.get("status") == 503:
        log(f"[提示] 后端健康检查返回 503（{health.get('body') or '无响应体'}），"
            "服务已启动但处于降级状态，将继续启动前端。")
    return proc


def start_frontend() -> subprocess.Popen:
    if port_in_use(FRONTEND_HOST, FRONTEND_PORT):
        _stop_port(FRONTEND_PORT, "前端", ROOT / "logs" / "frontend.pid")
    if port_in_use(FRONTEND_HOST, FRONTEND_PORT):
        raise RuntimeError(f"旧前端进程未能停止，端口 {FRONTEND_PORT} 仍被占用")
    log(f"[前端] 启动 Vite：{FRONTEND_URL}")
    node = shutil.which("node") or shutil.which("node.exe")
    if not node:
        npm0 = shutil.which("npm") or shutil.which("npm.cmd")
        if npm0:
            cand = Path(npm0).with_name("node.exe")
            if cand.exists():
                node = str(cand)
    if not node:
        raise RuntimeError("未找到 node，无法启动前端")
    vite_js = ROOT / "frontend" / "node_modules" / "vite" / "bin" / "vite.js"
    if not vite_js.exists():
        raise RuntimeError(f"未找到前端 Vite 入口：{vite_js}")
    logs = ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    cmd = [node, str(vite_js), "--host", FRONTEND_HOST, "--port", str(FRONTEND_PORT)]
    proc = _launch_child(cmd, ROOT / "frontend", logs / "frontend_auto.log", logs / "frontend.pid")
    if not wait_port(FRONTEND_HOST, FRONTEND_PORT, timeout=40):
        raise RuntimeError(f"前端启动超时，请查看 {logs / 'frontend_auto.log'}")
    return proc


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _detect_windows_system_proxy() -> str:
    """读取 Windows 系统代理（HKCU Internet Settings），检测不到返回空串。"""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as k:
            enable, _ = winreg.QueryValueEx(k, "ProxyEnable")
            if not int(enable or 0):
                return ""
            server, _ = winreg.QueryValueEx(k, "ProxyServer")
            server = str(server or "").strip()
            if not server:
                return ""
            if "=" in server:
                parts = {}
                for item in server.split(";"):
                    if "=" in item:
                        a, b = item.split("=", 1)
                        parts[a.strip().lower()] = b.strip()
                hp = parts.get("https") or parts.get("http") or ""
            else:
                hp = server
            if not hp:
                return ""
            if "://" not in hp:
                hp = "http://" + hp
            return hp
    except Exception:
        return ""


def _apply_proxy_env() -> None:
    """未显式设置代理时自动沿用系统代理，供 git/pip/npm 访问 GitHub 与安装源。"""
    if any(os.environ.get(k) for k in
           ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")):
        return
    proxy = _detect_windows_system_proxy()
    if not proxy:
        return
    os.environ["HTTPS_PROXY"] = proxy
    os.environ["HTTP_PROXY"] = proxy
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost")
    log(f"[环境] 检测到系统代理：{proxy}，Git/pip/npm 将自动通过代理访问")


def main() -> int:
    os.chdir(ROOT)
    log("=" * 52)
    log(" 巨量引擎：环境自检/安装 → 同步代码 → 校验 → 推送 → 启动")
    log("=" * 52)
    try:
        _apply_proxy_env()
        if not ensure_tools():
            log("\n启动已中止。请处理上述问题后重试。")
            return 1
        can_push, note = preflight_git()
        if not bootstrap():
            log("\n启动已中止。请处理上述问题后重试。")
            return 1
        run_validation()
        push_if_needed(can_push, note)
        global _JOB_HANDLE
        _JOB_HANDLE = _create_kill_on_close_job()
        if _JOB_HANDLE is None and os.name == "nt":
            log("[提示] 创建终端绑定 Job 失败，将依赖父进程监控停止服务")
        backend = start_backend()
        try:
            frontend = start_frontend()
        except Exception:
            try:
                backend.terminate()
                backend.wait(timeout=5)
            except Exception:
                pass
            raise
        log("\n[完成] 服务已就绪（与当前启动窗口绑定，关闭本窗口将同时终止前后端服务）：")
        log(f"       前端：{FRONTEND_URL}")
        log(f"       后端：{BACKEND_URL}")
        _hold_services([("后端", backend), ("前端", frontend)])
        return 0
    except Exception as e:  # noqa: BLE001
        log("\n[中止] " + str(e))
        log("启动已中止，请根据上方原因处理后重试。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
