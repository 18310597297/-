"""把项目打包成一个「便携版」分发目录（纯标准库，无需安装依赖）。

用法
----
    python -I scripts/build_portable.py

产物
----
    dist/巨量引擎便携版/
        app/                运行代码（跳过 __pycache__）
        scripts/            仅运行时脚本：start_service.py / accounts.py / smoke_backend.py
        requirements.txt
        start.bat
        README.md
        API.md
        data/               空骨架（SQLite 等运行时数据落这里）
        files/              空骨架（下载的 MP4 落这里）
        output/             空骨架（取数结果 JSON 落这里）

重要说明（给拿到便携版的人）
--------------------------
- 本包**不包含**任何 Chrome 用户配置 / 登录态。profile 不随包分发，登录 cookie
  属于敏感数据，一律不打包。
- 登录态保存在「你本机桌面」的 `<桌面>\\巨量引擎-profiles\\chrome`（一个 Chrome
  user-data-dir + 多 profile）。首次启动程序不会自动带登录态。
- 因此**首次启动后必须自己登录**：双击 start.bat 启动服务，打开
  http://127.0.0.1:8765，在「账号」里新建账号并「登录此账号」扫码登录
  千川 + 罗盘；或用命令行 `python -I scripts/accounts.py new <名字>` 再 `login`。
- 分发前请确保目标机器已装 Python 3.10+ 与 Google Chrome
  （start.bat 会在缺失时尝试用 winget 自动安装）。

不打包的内容
------------
- `__pycache__`、`.git`、`probe/`（原始探测轮次与截图）、`dist/`（本产物自身）、
  以及任意 `chrome` / `profile` 大目录（Chrome 配置，动辄数百 MB 且含 cookie）。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_ROOT = ROOT / "dist"
OUT = DIST_ROOT / "巨量引擎便携版"

# 直接整体复制的内容：(源相对路径, 是否为目录)
COPY_DIRS = ["app"]

# scripts/ 下只带运行时需要的脚本（probe/考古脚本不带）
RUNTIME_SCRIPTS = ["start_service.py", "accounts.py", "smoke_backend.py"]

# 直接复制的单文件（相对项目根）
COPY_FILES = ["requirements.txt", "start.bat", "README.md", "API.md"]

# 需要创建的空骨架目录
EMPTY_DIRS = ["data", "files", "output"]

# 复制时忽略的目录名（任意层级命中即跳过）
IGNORE_DIR_NAMES = {"__pycache__", ".git", ".github", ".claude", "probe", "dist"}

# 额外需要跳过的「大 profile 目录」文件名关键字（小写匹配）
PROFILE_KEYWORDS = ("chrome_profiles_data", "dp_profile")


def _ignore(dirpath: str, names: list[str]):
    """shutil.copytree 的 ignore 回调：跳过缓存/版本库/探测/产品目录/大 profile 目录。"""
    ignored: list[str] = []
    for n in names:
        low = n.lower()
        if n in IGNORE_DIR_NAMES:
            ignored.append(n)
            continue
        # 跳过任何名字像 Chrome profile / 用户数据的大目录
        if any(k in low for k in ("profile", "user-data", "user_data")) and \
                (Path(dirpath) / n).is_dir():
            ignored.append(n)
    return set(ignored)


def copy_tree(src: Path, dst: Path, stats: dict) -> None:
    if not src.exists():
        print(f"  [跳过] 源不存在: {src}")
        return
    shutil.copytree(src, dst, dirs_exist_ok=True, ignore=_ignore)
    stats["dirs"] += 1
    print(f"  [复制目录] {src.relative_to(ROOT)} -> {dst.relative_to(ROOT.parent)}")


def main() -> int:
    print("=" * 56)
    print("  巨量引擎便携版打包")
    print("=" * 56)
    print(f"项目根目录: {ROOT}")
    print(f"输出目录  : {OUT}")
    print("-" * 56)

    if OUT.exists():
        print("清理已存在的旧产物…")
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True, exist_ok=True)

    stats = {"files": 0, "dirs": 0}

    # 1) app/ 整目录（跳过 __pycache__ / profile 类目录）
    print("复制代码目录：")
    for d in COPY_DIRS:
        copy_tree(ROOT / d, OUT / d, stats)

    # 2) scripts/ 白名单脚本
    print("复制运行时脚本：")
    (OUT / "scripts").mkdir(parents=True, exist_ok=True)
    for name in RUNTIME_SCRIPTS:
        src = ROOT / "scripts" / name
        if not src.exists():
            print(f"  [跳过] 源不存在: scripts/{name}")
            continue
        shutil.copy2(src, OUT / "scripts" / name)
        print(f"  [复制脚本] scripts/{name}")

    # 3) 顶层文件
    print("复制说明/依赖文件：")
    for name in COPY_FILES:
        src = ROOT / name
        if not src.exists():
            print(f"  [跳过] 源不存在: {name}")
            continue
        shutil.copy2(src, OUT / name)
        print(f"  [复制文件] {name}")

    # 4) 空骨架目录
    print("创建空骨架目录：")
    for d in EMPTY_DIRS:
        (OUT / d).mkdir(parents=True, exist_ok=True)
        print(f"  [建目录] {d}/")

    # 5) 统计最终产物
    total_files = sum(1 for p in OUT.rglob("*") if p.is_file())
    total_dirs = sum(1 for p in OUT.rglob("*") if p.is_dir())
    total_bytes = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())

    print("-" * 56)
    print("打包完成。内容清单：")
    for child in sorted(OUT.iterdir()):
        kind = "目录" if child.is_dir() else "文件"
        print(f"  - {child.name:<16} ({kind})")
    print("-" * 56)
    print(f"最终目录  : {OUT}")
    print(f"文件总数  : {total_files}")
    print(f"目录总数  : {total_dirs}")
    print(f"体积      : {total_bytes / 1024:.1f} KB")
    print("-" * 56)
    print("提醒：便携版不含 Chrome profile / 登录态；首次启动后需自行登录（见脚本 docstring）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
