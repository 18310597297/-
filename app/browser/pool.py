"""多账号池：每个账号 = 独立端口 + 独立 user-data-dir（各自一个 Chrome 实例，可并行）。

设计（2026-12-11，甲方明确"多账号允许"后启用）：
- 账号池存于 `data/accounts_pool.json`：`[{"name","port","user_data_dir","enabled"}]`。
- "可用账号" = enabled 且该端口已有 Chrome 在运行（attach 复用其登录态）。
- 每个账号一个独立 BrowserSession（不同端口 → 不同 Chrome 进程），彼此不干扰，可并发。
- 若只有 1 个可用账号，调用方回退到原有单账号串行路径（零影响）。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

from app import config
from . import cdp
from .driver import BrowserSession

_lock = threading.Lock()
_sessions: dict[str, BrowserSession] = {}


def _path() -> Path:
    p = getattr(config, "MULTI_ACCOUNTS_FILE", None)
    return Path(p) if p else (Path(config.DATA_DIR) / "accounts_pool.json")


def load_accounts() -> list[dict]:
    """读取账号池；不存在时返回一个默认账号（attach 现有 9223）。"""
    p = _path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                rows = [x for x in data if isinstance(x, dict) and x.get("name")]
                if rows:
                    return rows
        except Exception:
            pass
    return [{
        "name": "Default",
        "port": int(getattr(config, "CHROME_PORT", 9223)),
        "user_data_dir": str(getattr(config, "CHROME_USER_DATA", "")),
        "enabled": True,
    }]


def save_accounts(rows: list[dict]) -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def usable_accounts() -> list[dict]:
    """enabled 且端口已有 Chrome 在跑的账号（attach 用）。"""
    out: list[dict] = []
    for a in load_accounts():
        if not a.get("enabled", True):
            continue
        try:
            if cdp.port_reachable(int(a.get("port", 0))):
                out.append(a)
        except Exception:
            continue
    return out


def get_session(acc: dict) -> BrowserSession:
    """取得（并缓存）某账号的 attach 会话；每账号一个独立端口。"""
    name = str(acc.get("name"))
    with _lock:
        s = _sessions.get(name)
        if s is not None and s.started:
            return s
        s = BrowserSession(
            attach=True,
            port=int(acc.get("port", getattr(config, "CHROME_PORT", 9223))),
            profile_dir=str(acc.get("user_data_dir") or getattr(config, "CHROME_USER_DATA", "")),
        )
        _sessions[name] = s
        return s


def reset(name: str | None = None) -> None:
    with _lock:
        if name:
            _sessions.pop(name, None)
        else:
            _sessions.clear()
