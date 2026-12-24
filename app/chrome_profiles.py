"""单 Chrome · 多 profile 的账号管理层（当前采用模型）。

模型：
- 一个固定 user-data-dir（config.CHROME_USER_DATA），一个固定端口（config.CHROME_PORT=9223）。
- 一个「账号」= 该 user-data-dir 下的一个 Chrome「用户配置(profile)」（Default / Profile 1 / ...）。
  切换账号 = 切换 --profile-directory，即切换独立登录态（cookie 完全隔离，已实测）。
- 同一 user-data-dir 同一时刻只能开一个 Chrome 进程；账号之间**串行**执行（一个跑完再下一个）。

「获取账号」的权威数据源：<user-data-dir>/Local State 的 profile.info_cache。
Chrome 会用 --profile-directory 打开过的 profile 自动登记到这里。形如：
  {"profile": {"info_cache": {
     "Default":   {"name": "rui", "user_name": "xxx@gmail.com"},
     "Profile 2": {"name": "用户1"}}}}
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from app import config

# 视为「已登录」的关键 cookie 名（千川/罗盘登录 token）
_LOGIN_TOKENS = ("sessionid", "sid_guard", "passport_auth_status", "sid_tt", "uid_tt")
_LOGIN_HOSTS = ("jinritemai", "oceanengine")


_LIVE_UD_CACHE = {"ts": 0.0, "path": None}
_LIVE_UD_TTL = 5.0


def _running_chrome_user_data_dir(port: int | None = None) -> Path | None:
    """从正在运行的 Chrome 命令行读取实际 --user-data-dir。

    不同电脑/不同用户可能把 Chrome 登录态放在不同目录；以实际进程为准，
    读不到时才回退 config.CHROME_USER_DATA（启动器默认目录）。
    """
    now = time.time()
    if now - float(_LIVE_UD_CACHE.get("ts") or 0) < _LIVE_UD_TTL:
        p = _LIVE_UD_CACHE.get("path")
        return Path(p) if p else None
    want_port = str(port or getattr(config, "CHROME_PORT", 9223))
    found = None
    try:
        cmd = (
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" "
            "| Select-Object -ExpandProperty CommandLine"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True, text=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout or ""
        for line in out.splitlines():
            if "--remote-debugging-port=" not in line:
                continue
            if f"--remote-debugging-port={want_port}" not in line:
                continue
            m = re.search(r'--user-data-dir=(?:"([^"]+)"|(\S+))', line)
            if m:
                found = (m.group(1) or m.group(2) or "").strip()
                if found:
                    break
    except Exception:
        found = None
    path = Path(found).expanduser() if found else None
    _LIVE_UD_CACHE.update({"ts": now, "path": str(path) if path else None})
    return path


def user_data_dir() -> Path:
    # 显式 JULIANG_CHROME_UD 优先（测试/多实例隔离），不被正在运行的 Chrome 覆盖。
    if os.environ.get("JULIANG_CHROME_UD"):
        return Path(config.CHROME_USER_DATA)
    live = _running_chrome_user_data_dir()
    return live if live else Path(config.CHROME_USER_DATA)


def ensure_user_data_dir() -> Path:
    ud = user_data_dir()
    ud.mkdir(parents=True, exist_ok=True)
    return ud


def _local_state_path() -> Path:
    return user_data_dir() / "Local State"


def read_local_state() -> dict:
    p = _local_state_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def list_profiles() -> list[dict]:
    """从 Local State 读 profile 清单（权威）。返回 [{name, dir, display_name, user_name, last_used}]。"""
    d = read_local_state()
    prof = (d.get("profile") or {})
    info = prof.get("info_cache") or {}
    last_used = prof.get("last_used")
    out = []
    for dir_name, meta in info.items():
        meta = meta or {}
        out.append({
            "name": dir_name,                 # --profile-directory 的值，账号唯一键
            "dir": dir_name,
            "display_name": meta.get("name") or dir_name,
            "user_name": meta.get("user_name") or meta.get("gaia_name") or "",
            "last_used": bool(last_used and last_used == dir_name),
        })
    # Default profile：Local State 的 info_cache 不一定登记它，但目录存在即是一个可用账号。
    # 9223 若以 --user-data-dir 启动且不带 --profile-directory，实际用的就是 Default。
    if "Default" not in {p["name"] for p in out}:
        if (user_data_dir() / "Default").is_dir():
            out.append({"name": "Default", "dir": "Default", "display_name": "Default",
                        "user_name": "", "last_used": bool(last_used == "Default")})
    # 若 Local State 还没有，但目录里已有 profile 目录，兜底列出
    if not out:
        ud = user_data_dir()
        if ud.is_dir():
            for sub in sorted(ud.iterdir()):
                if sub.is_dir() and (sub.name == "Default" or sub.name.startswith("Profile")):
                    out.append({"name": sub.name, "dir": sub.name, "display_name": sub.name,
                                "user_name": "", "last_used": False})
    # 默认 profile 优先
    out.sort(key=lambda x: (0 if x["name"] == "Default" else 1, x["name"]))
    return out


def profile_exists(name: str) -> bool:
    return any(p["name"] == name for p in list_profiles())


def has_login_cookie(profile_name: str) -> bool:
    """快速判断（读 cookie 文件，不启浏览器）：该 profile 是否含千川/罗盘登录 token。

    仅作列表提示用；「准确验证」仍以起浏览器访问为准。
    """
    ck = user_data_dir() / profile_name / "Network" / "Cookies"
    if not ck.exists():
        return False
    tmp = Path(tempfile.gettempdir()) / f"jl_ck_{abs(hash(profile_name))}.db"
    try:
        # 先试只读 immutable（profile 未被占用时可行）
        try:
            c = sqlite3.connect(f"file:{ck}?mode=ro&immutable=1", uri=True)
        except Exception:
            shutil.copy2(ck, tmp)
            c = sqlite3.connect(tmp)
        try:
            rows = c.execute(
                "select name, host_key from cookies where "
                + " or ".join(["host_key like ?" for _ in _LOGIN_HOSTS]),
                tuple(f"%{h}%" for h in _LOGIN_HOSTS),
            ).fetchall()
        finally:
            c.close()
        for nm, host in rows:
            if any(t in (nm or "").lower() for t in _LOGIN_TOKENS):
                return True
        return False
    except Exception:
        return False
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def get_accounts(with_login: bool = True) -> list[dict]:
    """账号列表（= profile 列表），附 has_login 提示。"""
    out = []
    for p in list_profiles():
        item = dict(p)
        item["has_login"] = has_login_cookie(p["name"]) if with_login else None
        out.append(item)
    return out


def forget_profile(name: str) -> None:
    """从 Local State 的 info_cache 移除该 profile 的登记（不删磁盘目录）。

    下次用 --profile-directory 打开它时 Chrome 会重新登记。仅用于「删除账号」。
    """
    p = _local_state_path()
    if not p.exists():
        return
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return
    info = ((d.get("profile") or {}).get("info_cache") or {})
    if name in info:
        info.pop(name, None)
        prof = d.get("profile") or {}
        if prof.get("last_used") == name:
            prof["last_used"] = next(iter(info), None)
        d["profile"] = prof
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def delete_profile(name: str) -> None:
    """删除账号：从 Local State 移除登记，并删除磁盘上的 profile 目录（含登录态）。"""
    import shutil
    forget_profile(name)
    pdir = user_data_dir() / name
    if pdir.is_dir():
        try:
            shutil.rmtree(pdir)
        except Exception:
            pass


def set_display_name(profile_name: str, display_name: str) -> None:
    """修改 profile 的显示名（写 Local State 的 info_cache[profile].name）。仅在 Chrome 关闭时安全。"""
    p = _local_state_path()
    if not p.exists() or not display_name:
        return
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return
    info = ((d.get("profile") or {}).get("info_cache") or {})
    if profile_name in info:
        info[profile_name]["name"] = display_name
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# 9223 Chrome 桌面快捷方式（程序自动创建，已存在则跳过）
# ---------------------------------------------------------------------------

def ensure_chrome_shortcut() -> dict:
    """在桌面创建「巨量引擎 Chrome 9223」快捷方式，双击即可打开调试端口 Chrome。

    - 已存在则跳过（按文件名判断）。
    - 快捷方式指向：chrome.exe --remote-debugging-port=9223 --user-data-dir=<CHROME_USER_DATA>
    - 通过 PowerShell 的 WScript.Shell 创建 .lnk；失败返回错误信息但不抛异常。
    """
    from app import config
    import subprocess

    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    if not desktop.is_dir():
        return {"ok": False, "error": "桌面目录不存在"}
    lnk = desktop / "巨量引擎 Chrome 9223.lnk"
    if lnk.exists():
        return {"ok": True, "exists": True, "path": str(lnk)}

    chrome = str(config.DP_BROWSER_PATH)
    ud = str(user_data_dir())
    # PowerShell 脚本：WScript.Shell 创建快捷方式
    ps = (
        f"$W=New-Object -ComObject WScript.Shell;"
        f"$S=$W.CreateShortcut('{lnk}');"
        f"$S.TargetPath='{chrome}';"
        f"$S.Arguments='--remote-debugging-port={config.CHROME_PORT} --user-data-dir=\"{ud}\"';"
        f"$S.WorkingDirectory='{Path(chrome).parent}';"
        f"$S.IconLocation='{chrome},0';"
        f"$S.Description='巨量引擎自动化专用 Chrome（9223 调试端口）';"
        f"$S.Save()"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=20)
        if lnk.exists():
            return {"ok": True, "exists": False, "path": str(lnk)}
        return {"ok": False, "error": (r.stderr or r.stdout or "创建失败")[:200]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def shortcut_path() -> Path:
    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    return desktop / "巨量引擎 Chrome 9223.lnk"
