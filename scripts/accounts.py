"""账号管理 CLI（单 Chrome · 多 profile）。

用法（项目根目录）：
  python -I scripts/accounts.py list
  python -I scripts/accounts.py new    <profile名>        # 新建 profile（用可见 Chrome 打开一次自动登记）
  python -I scripts/accounts.py login  <profile名>        # 拉起可见 Chrome 扫码登录
  python -I scripts/accounts.py check  <profile名>        # 起浏览器真访问，判断千川/罗盘是否已登录
  python -I scripts/accounts.py del    <profile名>        # 从 Local State 移除登记（不删磁盘目录）

一个 Chrome、一个端口（默认 9223）、多个「用户配置(profile)」= 多套独立登录态；
账号之间串行执行（一个跑完再下一个）。
"""
import sys

sys.path.insert(0, ".")

from app import config
from app import chrome_profiles as profiles
from app.browser.session_factory import get_session, release_current, shutdown_all


def cmd_list():
    ps = profiles.get_accounts()
    if not ps:
        print("（尚无 profile；用 new 新建）")
        return
    for p in ps:
        flag = "已登录" if p.get("has_login") else "未登录"
        print(f"{p['name']:14s} 显示名={p.get('display_name',''):<10} "
              f"账户={p.get('user_name','') or '-':<28} {flag}")


def cmd_new(name):
    profiles.ensure_user_data_dir()
    if profiles.profile_exists(name):
        print(f"profile 已存在：{name}"); return 0
    s = get_session(name, headless=True)
    s.start()          # 以 --profile-directory 打开一次，Chrome 自动创建并登记
    release_current()
    print(f"已创建 profile：{name}")
    return 0


def cmd_login(name):
    from app.workers_py.login_flow import login_account
    release_current()
    session = get_session(name, headless=False)
    print(f"profile【{name}】端口 {config.CHROME_PORT}  用户数据 {profiles.user_data_dir()}")
    print("请在弹出的 Chrome 登录：1) 罗盘  2) 千川工作台。两者都 OK 后自动保存退出。")
    r = login_account(session, config.DEFAULT_EBPID, timeout=900)
    print("结果：" + ("已登录并保存" if r.get("ok") else "未完成（已登录部分仍保留）"))
    release_current()


def cmd_check(name):
    from app.workers_py.check_login import check_login
    import json
    out = str((config.DATA_DIR / f"login_check_{name}.json").resolve())
    session = get_session(name, headless=True)
    d = check_login(session, config.DEFAULT_EBPID, out)
    print(json.dumps({"profile": name, **d}, ensure_ascii=False))
    release_current()


def main():
    if len(sys.argv) < 2:
        cmd_list(); return 0
    a = sys.argv[1]
    try:
        if a == "list":
            cmd_list(); return 0
        if a == "new":
            return cmd_new(sys.argv[2])
        if a == "login":
            cmd_login(sys.argv[2]); return 0
        if a == "check":
            cmd_check(sys.argv[2]); return 0
        if a == "del":
            profiles.forget_profile(sys.argv[2]); print("已移除登记:", sys.argv[2]); return 0
        print(__doc__); return 2
    except IndexError:
        print("缺少参数"); return 1
    finally:
        shutdown_all()


if __name__ == "__main__":
    sys.exit(main())
