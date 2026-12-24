#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""启动前自动校验 + 同步 GitHub + 启动前后端。

流程（严格顺序）：
1. 校验 Git 仓库与远端代码是否同步（已配置 origin 时）：
   - 本地落后远端且工作区干净 → 自动 git pull --ff-only 拉取最新代码；
   - 本地与远端分叉或拉取失败 → 中止，避免覆盖本地改动；
   - 尚未配置 origin → 跳过远端拉取/校验/推送，仅做本地校验和启动。
2. 运行全部回归测试 scripts/test_*.py，并执行前端 npm run build：
   - 任意一项失败 → 不提交、不推送、不启动，直接退出。
3. 校验无误后，如已配置 origin 且有改动/未推送提交 → 自动 commit 并 push。
4. 启动后端（8765）与前端（5273），已运行则复用。

用法：
    python scripts/sync_check_start.py
或直接双击项目根目录 start_sync.bat
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_HOST = "127.0.0.1"
BACKEND_PORT = int(os.environ.get("JULIANG_WEB_PORT", "8765"))
FRONTEND_PORT = int(os.environ.get("JULIANG_FRONTEND_PORT", "5273"))
FRONTEND_HOST = "127.0.0.1"
FRONTEND_URL = f"http://{FRONTEND_HOST}:{FRONTEND_PORT}/vue/#/"
BACKEND_URL = f"http://{BACKEND_HOST}:{BACKEND_PORT}"


def log(msg: str = "") -> None:
    print(msg, flush=True)


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 900,
        env: dict | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.setdefault("PYTHONUTF8", "1")
    full_env.setdefault("PYTHONIOENCODING", "utf-8")
    # 避免 git 在无交互终端里卡在账号密码/GCM 弹窗
    full_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    full_env.setdefault("GCM_INTERACTIVE", "Never")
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
        # Windows 下需连同 git-remote-https 等子进程一起结束，否则管道不关闭会继续卡住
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


def port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return True
    except OSError:
        return False


def http_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 500
    except Exception:
        return False


def preflight_git() -> tuple[bool, str]:
    """校验 Git 与远端同步情况。

    返回 (can_push, note)。can_push=False 仍允许在无远端时继续本地校验启动；
    若远端分叉/落后则直接抛出异常中止。
    """
    if not shutil.which("git"):
        return False, "未找到 git 命令，跳过远端校验与推送"
    cp = git("rev-parse", "--is-inside-work-tree")
    if cp.returncode != 0 or cp.stdout.strip() != "true":
        return False, "当前目录不是 Git 仓库，跳过远端校验与推送"

    remotes = [x.strip() for x in git("remote").stdout.splitlines() if x.strip()]
    if "origin" not in remotes:
        return False, "未配置 origin 远程仓库，跳过远端校验与推送（配置后自动生效）"

    branch = git("branch", "--show-current").stdout.strip() or "main"
    remote_ref = f"origin/{branch}"
    log(f"[git] 校验远端代码：origin / {branch}")
    try:
        fetch = git("fetch", "origin", timeout=30)
    except subprocess.TimeoutExpired:
        return False, "访问 GitHub 超时（可能未登录或网络不通），跳过远端校验与推送"
    if fetch.returncode != 0:
        err = (fetch.stderr or fetch.stdout or "").strip()[:500]
        return False, ("无法访问远端（可能未登录 GitHub、仓库地址有误或无权限），"
                       "跳过远端校验与推送：" + err)

    has_remote = git("rev-parse", "--verify", remote_ref).returncode == 0
    if has_remote:
        behind = git("rev-list", "--count", f"HEAD..{remote_ref}").stdout.strip()
        ahead = git("rev-list", "--count", f"{remote_ref}..HEAD").stdout.strip()
        if behind and behind != "0":
            # 远端有新提交：自动快进拉取（仅允许干净工作区和线性快进，避免覆盖本地改动）
            dirty_tracked = git("status", "--porcelain", "--untracked-files=no").stdout.strip()
            if dirty_tracked:
                raise RuntimeError(
                    f"本地落后远端 {remote_ref} {behind} 个提交，且本地有未提交改动，无法自动拉取。\n"
                    "请先提交或暂存本地改动后再运行本脚本。"
                )
            if ahead and ahead != "0":
                raise RuntimeError(
                    f"本地与远端分支已分叉（本地领先 {ahead} 个提交，落后 {behind} 个提交），"
                    "无法自动快进拉取。\n请先手动合并处理后再启动。"
                )
            log(f"[git] 检测到远端领先 {behind} 个提交，自动拉取 origin/{branch} …")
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


def run_validation() -> None:
    """运行全部回归测试 + 前端生产构建；失败抛异常。"""
    log("\n[校验] 1/2 回归测试")
    tests = sorted((ROOT / "scripts").glob("test_*.py"))
    if not tests:
        log("      未找到 scripts/test_*.py，跳过测试")
    for t in tests:
        log(f"      - {t.name}")
        cp = run([sys.executable, str(t)], timeout=300)
        if cp.returncode != 0:
            tail = ((cp.stdout or "") + "\n" + (cp.stderr or "")).strip().splitlines()
            raise RuntimeError(
                f"回归测试失败：{t.name}\n" + "\n".join(tail[-20:])
            )
    log("      回归测试全部通过")

    log("\n[校验] 2/2 前端生产构建")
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
    log(f"[git] 推送到 origin/{branch} …")
    try:
        push = git("push", "origin", "HEAD", timeout=90)
    except subprocess.TimeoutExpired:
        log("[git] 推送超时（可能未登录 GitHub），请手动执行 git push -u origin main 完成登录授权")
        return
    if push.returncode != 0:
        # 推送失败不阻断本地启动，但必须显式提示
        log("[git] 推送失败（本地服务仍会启动）：请先手动执行一次 git push -u origin main 完成 GitHub 登录授权\n"
            + (push.stderr or push.stdout).strip()[:800])
    else:
        log("[git] 已推送")


def wait_port(host: str, port: int, timeout: int = 40) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if port_open(host, port):
            return True
        time.sleep(0.5)
    return False


def start_backend() -> None:
    if port_open(BACKEND_HOST, BACKEND_PORT):
        log(f"\n[后端] 已在运行：{BACKEND_URL}")
        return
    log(f"\n[后端] 启动 uvicorn：{BACKEND_URL}")
    logs = ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    out = open(logs / "backend_auto.log", "a", encoding="utf-8")
    cmd = [sys.executable, "-u", "-m", "uvicorn", "app.main:app",
           "--host", BACKEND_HOST, "--port", str(BACKEND_PORT), "--log-level", "warning"]
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    subprocess.Popen(cmd, cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    if not wait_port(BACKEND_HOST, BACKEND_PORT, timeout=40):
        raise RuntimeError(f"后端启动超时，请查看 {logs / 'backend_auto.log'}")


def start_frontend() -> None:
    if port_open(FRONTEND_HOST, FRONTEND_PORT):
        log(f"[前端] 已在运行：{FRONTEND_URL}")
        return
    log(f"[前端] 启动 Vite：{FRONTEND_URL}")
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        raise RuntimeError("未找到 npm，无法启动前端")
    logs = ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    out = open(logs / "frontend_auto.log", "a", encoding="utf-8")
    cmd = [npm, "run", "dev", "--", "--host", FRONTEND_HOST, "--port", str(FRONTEND_PORT)]
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    subprocess.Popen(cmd, cwd=str(ROOT / "frontend"), stdout=out, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    if not wait_port(FRONTEND_HOST, FRONTEND_PORT, timeout=40):
        raise RuntimeError(f"前端启动超时，请查看 {logs / 'frontend_auto.log'}")


def main() -> int:
    os.chdir(ROOT)
    log("=" * 52)
    log(" 巨量引擎：自动拉取 → 校验 → 推送 GitHub → 启动前后端")
    log("=" * 52)
    try:
        can_push, note = preflight_git()
        run_validation()
        push_if_needed(can_push, note)
        start_backend()
        start_frontend()
        log("\n[完成] 服务已就绪：")
        log(f"       前端：{FRONTEND_URL}")
        log(f"       后端：{BACKEND_URL}")
        return 0
    except Exception as e:  # noqa: BLE001
        log("\n[中止] " + str(e))
        log("校验未通过，已阻止推送和启动。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
