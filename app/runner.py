"""子进程桥：调用 ego-browser nodejs 运行 worker .mjs，解析 `RESULT:` 行。

ego 脚本不继承 shell 环境，因此所有参数写进临时 JSON 文件，作为 argv 传入。
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import config


class WorkerError(RuntimeError):
    pass


def _ego_env() -> dict:
    env = os.environ.copy()
    # 保证 ego-browser.exe 可被找到；同时把其目录放到 PATH 前面
    env["PATH"] = config.EGO_BIN_DIR + os.pathsep + env.get("PATH", "")
    return env


def run_worker(worker_file: str, params: dict, timeout: int | None = None) -> dict:
    """运行一个 worker，返回 RESULT: 行解析出的 dict。

    worker_file 形如 "fetch_qianchuan.mjs"，位于 app/workers/。
    抛 WorkerError 表示 worker 退出码非 0 或没有 RESULT 行。
    """
    timeout = timeout or config.WORKER_TIMEOUT
    worker_path = (config.WORKERS_DIR / worker_file).resolve()
    if not worker_path.exists():
        raise WorkerError(f"worker 不存在: {worker_path}")

    fd, arg_path = tempfile.mkstemp(suffix=".json", prefix="ego_args_", dir=str(config.DATA_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(params, f, ensure_ascii=False)

        # ego 不透传 argv 给脚本；参数路径通过内联代码写入 globalThis 再 import worker。
        url = "file:///" + str(worker_path).replace("\\", "/")
        arg_url = str(Path(arg_path).resolve()).replace("\\", "/")
        code = f"globalThis.__ARGS_FILE__={json.dumps(arg_url)}; await import({json.dumps(url)})"

        proc = subprocess.run(
            [config.EGO_BROWSER, "nodejs", "-e", code],
            capture_output=True,
            timeout=timeout,
            env=_ego_env(),
        )
        # ego 把 worker 的 console.log 写到 stderr（UTF-8），stdout 为空；两路都解析。
        stdout = (proc.stdout or b"").decode("utf-8", "replace")
        stderr = (proc.stderr or b"").decode("utf-8", "replace")

        if proc.returncode != 0:
            raise WorkerError(
                f"worker {worker_file} 退出码 {proc.returncode}\n"
                f"---- stdout ----\n{stdout[-2000:]}\n---- stderr ----\n{stderr[-2000:]}"
            )

        result = None
        for line in (stdout + "\n" + stderr).splitlines():
            if line.startswith("RESULT:"):
                result = json.loads(line[len("RESULT:"):])
                break
        if result is None:
            raise WorkerError(
                f"worker {worker_file} 未输出 RESULT 行\n"
                f"---- stdout ----\n{stdout[-2000:]}\n---- stderr ----\n{stderr[-2000:]}"
            )
        return result
    finally:
        try:
            os.remove(arg_path)
        except OSError:
            pass


def new_task_id() -> str:
    return uuid.uuid4().hex[:12]
