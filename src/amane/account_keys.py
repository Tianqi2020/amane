"""(fork) 账号站的多账号: 账号名校验、会话键的拼与拆.

站点本身的 cookie / 登录 / 出口是主账号 (会话键就是站名); ``SiteConfig.accounts`` 里的每一项是另一个账号, 会话键是 ``<站名>@<账号名>``.
放在包的顶层, 只依赖 ``enums``: 设置 (``config``) 与网络层 (``net``) 都要用, 放进任一个包都会循环导入. 账号模型 ``SiteAccount`` 定义在 ``config/manager.py``.
说明见 ``docs/dev/proxy-pool.md``「多账号」.
"""

from __future__ import annotations

import re
from typing import Any

from .enums import SiteName

SITES_WITH_ACCOUNTS: list[Any] = [SiteName.JAVDB]
"""可以配其他账号的站 (设置界面只对它们显示 ``accounts``). 一次刮削绑定一个账号, 见 ``net/site_accounts.py``."""

ACCOUNT_SEP = "@"
_ACCOUNT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def validate_account_names(accounts: dict[str, Any]) -> dict[str, Any]:
    """账号名: 小写字母、数字开头, 只含小写字母、数字、``_``、``-``, 最长 32 个字符 (会话键与日志里用它, 不含 ``@``)."""
    for name in accounts:
        if not _ACCOUNT_NAME_RE.fullmatch(name):
            raise ValueError(f"账号名 {name!r} 只能用小写字母、数字、_ 和 -, 以字母或数字开头, 最长 32 个字符")
    return accounts


def account_key(site: str, name: str | None) -> str:
    """会话键: 主账号 (``name`` 为空) 是站名, 其他账号是 ``<站名>@<账号名>``."""
    return f"{site}{ACCOUNT_SEP}{name}" if name else site


def split_account_key(key: str) -> tuple[str, str | None]:
    """``account_key`` 的反操作: ``(站名, 账号名或 None)``."""
    site, sep, name = key.partition(ACCOUNT_SEP)
    return (site, name) if sep and name else (key, None)
