"""多开实例管理：每个账号 = 独立 Chrome 实例（独立端口 + 独立 user-data-dir）。

能力（2026-12-11）：
- 创建实例：自动分配端口、建目录、在桌面生成 .lnk 快捷方式、写入账号池。
- 查询：列出所有实例 + 运行状态（端口是否有 Chrome 在跑）。
- 更新：改名/改端口/启停用。
- 删除：移出账号池 + 删快捷方式（可选连目录一起删，需显式 delete_dir）。
- 启动：用该实例端口与目录启动一个可见 Chrome，供人工登录。
账号池由 app.browser.pool 统一读写（data/accounts_pool.json）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from app import config
from .browser import cdp, pool


def desktop_dir() -> Path:
    return Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"


def instances_base() -> Path:
    # 默认目录：<桌面>/巨量引擎-profiles/instances
    return Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop" / "巨量引擎-profiles" / "instances"


def _shortcut_path(name: str) -> Path:
    return desktop_dir() / f"巨量引擎 Chrome {name}.lnk"


def _make_shortcut(name: str, port: int, user_data_dir: str) -> dict:
    """在桌面创建该实例的 .lnk 快捷方式（已存在则覆盖）。"""
    desktop = desktop_dir()
    if not desktop.is_dir():
        return {"ok": False, "error": "桌面目录不存在"}
    lnk = _shortcut_path(name)
    chrome = str(config.DP_BROWSER_PATH)
    ud = str(user_data_dir)
    ps = (
        "$W=New-Object -ComObject WScript.Shell;"
        f"$S=$W.CreateShortcut('{lnk}');"
        f"$S.TargetPath='{chrome}';"
        f"$S.Arguments='--remote-debugging-port={port} --user-data-dir=\"{ud}\"';"
        f"$S.WorkingDirectory='{Path(chrome).parent}';"
        f"$S.IconLocation='{chrome},0';"
        f"$S.Description='巨量引擎自动化 Chrome（{name} / {port}）';"
        "$S.Save()"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=20)
        if lnk.exists():
            return {"ok": True, "path": str(lnk)}
        return {"ok": False, "error": (r.stderr or r.stdout or "创建失败")[:200]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}


def _next_port() -> int:
    used = {int(a.get("port", 0)) for a in pool.load_accounts()}
    p = int(getattr(config, "CHROME_PORT", 9223))
    while p in used or cdp.port_reachable(p):
        p += 1
    return p


def list_instances() -> list[dict]:
    out = []
    for a in pool.load_accounts():
        try:
            running = cdp.port_reachable(int(a.get("port", 0)))
        except Exception:
            running = False
        lnk = a.get("shortcut") or str(_shortcut_path(str(a.get("name"))))
        out.append({
            "name": a.get("name"),
            "port": a.get("port"),
            "user_data_dir": a.get("user_data_dir", ""),
            "enabled": a.get("enabled", True),
            "running": running,
            "shortcut": lnk,
            "shortcut_exists": Path(lnk).exists(),
        })
    return out


def _check_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("实例名不能为空")
    if len(name) > 40 or any(c in name for c in '\\/:*?"<>|&;\''):
        raise ValueError("实例名非法（≤40 字符，不能含 \\ / : * ? \" < > | & ; '）")
    return name


def create_instance(name: str, port: int | None = None, user_data_dir: str | None = None) -> dict:
    name = _check_name(name)
    rows = pool.load_accounts()
    if any(str(a.get("name")) == name for a in rows):
        raise ValueError(f"实例已存在：{name}")
    if port is None:
        port = _next_port()
    port = int(port)
    if any(int(a.get("port", 0)) == port for a in rows):
        raise ValueError(f"端口已被其它实例占用：{port}")
    ud = Path(user_data_dir) if user_data_dir else (instances_base() / name)
    ud.mkdir(parents=True, exist_ok=True)
    sc = _make_shortcut(name, port, str(ud))
    row = {
        "name": name,
        "port": port,
        "user_data_dir": str(ud),
        "enabled": True,
        "shortcut": sc.get("path") or str(_shortcut_path(name)),
    }
    rows.append(row)
    pool.save_accounts(rows)
    return {"account": row, "shortcut": sc}


def update_instance(name: str, *, new_name: str | None = None, port: int | None = None,
                    enabled: bool | None = None) -> dict:
    rows = pool.load_accounts()
    idx = next((i for i, a in enumerate(rows) if str(a.get("name")) == name), None)
    if idx is None:
        raise ValueError(f"实例不存在：{name}")
    a = rows[idx]
    if port is not None:
        port = int(port)
        if any(int(x.get("port", 0)) == port and i != idx for i, x in enumerate(rows)):
            raise ValueError(f"端口已被其它实例占用：{port}")
        a["port"] = port
    if enabled is not None:
        a["enabled"] = bool(enabled)
    if new_name and new_name.strip() and new_name.strip() != name:
        nn = _check_name(new_name)
        if any(str(x.get("name")) == nn for x in rows):
            raise ValueError(f"实例名已存在：{nn}")
        a["name"] = nn
    # 端口/名字变了，重建快捷方式
    sc = _make_shortcut(a["name"], int(a["port"]), a.get("user_data_dir", ""))
    a["shortcut"] = sc.get("path") or str(_shortcut_path(str(a["name"])))
    rows[idx] = a
    pool.save_accounts(rows)
    return {"account": a, "shortcut": sc}


def delete_instance(name: str, delete_dir: bool = False) -> dict:
    rows = pool.load_accounts()
    idx = next((i for i, a in enumerate(rows) if str(a.get("name")) == name), None)
    if idx is None:
        raise ValueError(f"实例不存在：{name}")
    a = rows.pop(idx)
    pool.save_accounts(rows)
    pool.reset(name)
    removed_lnk = False
    lnk = Path(a.get("shortcut") or _shortcut_path(name))
    try:
        if lnk.is_file():
            lnk.unlink()
            removed_lnk = True
    except Exception:
        pass
    removed_dir = False
    if delete_dir:
        try:
            d = Path(a.get("user_data_dir", ""))
            # 安全护栏：只允许删除 base 目录或桌面巨量引擎-profiles 之下的目录
            root = instances_base().parent.resolve()  # .../巨量引擎-profiles
            if d.exists() and str(d.resolve()).startswith(str(root)):
                shutil.rmtree(d, ignore_errors=True)
                removed_dir = True
        except Exception:
            pass
    return {"deleted": name, "removed_shortcut": removed_lnk, "removed_dir": removed_dir}


def launch_instance(name: str) -> dict:
    rows = pool.load_accounts()
    a = next((x for x in rows if str(x.get("name")) == name), None)
    if a is None:
        raise ValueError(f"实例不存在：{name}")
    chrome = str(config.DP_BROWSER_PATH)
    args = [
        chrome,
        f"--remote-debugging-port={int(a.get('port'))}",
        f"--user-data-dir={a.get('user_data_dir')}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    try:
        # 分离启动，不阻塞、不随服务退出
        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        p = subprocess.Popen(args, close_fds=True, creationflags=flags)
        return {"ok": True, "pid": p.pid, "port": a.get("port")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}
