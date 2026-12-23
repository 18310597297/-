"""DrissionPage 浏览器底座。

对外导出：
- BrowserSession：核心会话管理器（懒启动、cookie 内同源 fetch）
- BrowserUnavailable / FetchError：异常类型
- get_default_session / shutdown_all：进程级单例（来自 session_factory）
- 站点常量：来自 roles

说明：本包只负责「浏览器底座」，不做业务逻辑。业务侧的取数/下载
仍可沿用现有 app/workers/*.mjs，或改走这里的 Python 直连接口。
"""

from .driver import BrowserSession, BrowserUnavailable, FetchError
from .session_factory import (
    get_account_session,
    get_default_session,
    list_accounts,
    shutdown_all,
)

__all__ = [
    "BrowserSession",
    "BrowserUnavailable",
    "FetchError",
    "get_account_session",
    "get_default_session",
    "list_accounts",
    "shutdown_all",
]
