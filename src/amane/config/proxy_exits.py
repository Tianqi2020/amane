"""(fork) 代理池的设置辅助: 出口名校验、账号站限速范围校验、wayback 默认值的补缺与写盘省略.

只放不依赖 ``manager.py`` 的部分 (``manager.py`` 反向 import 这里); 出口模型 ``ProxyExit`` 因为要继承 ``SettingsModel``
与复用地址校验, 仍定义在 ``manager.py``. 说明见 ``docs/dev/proxy-pool.md``.
"""

from __future__ import annotations

import re
from copy import copy
from typing import TYPE_CHECKING, Any

from ..enums import SiteName

if TYPE_CHECKING:
    from collections.abc import Mapping

PROXY_EXITS_PATH = "/network.proxy_exits.*.url"
"""代理池出口的地址: 站点 cookie 与 api_token 经池出口发出时同样会被它截获, 绑定它们 (见 ``net/proxy_pool.py``)."""
_EXIT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
RESERVED_EXIT_NAMES = frozenset({"direct", "global"})
"""出口名的保留字: 站点的 ``proxy_exits`` 里 ``direct`` 是直连, ``global`` 是 ``network.proxy``, ``@pool`` 是池里全部可用出口."""
SITES_WITHOUT_EXIT_SCOPE: tuple[SiteName, ...] = (
    SiteName.JAVDB,
    SiteName.JAVLIBRARY,
    SiteName.JAVSTASH,
    SiteName.STASHDB,
)
"""账号站 (请求预算与停用按账号算): 只能整站一个限速, 不允许按出口各限一份. stash-box 两站按 API key 限每分钟 60 次, 分到多个出口会超."""
SITES_WITH_EXIT_SCOPE: list[Any] = [s for s in SiteName if s not in SITES_WITHOUT_EXIT_SCOPE]

EXIT_VISIBLE_WHEN: dict[str, Any] = {"field": "proxy_exits", "in": [], "non_empty": True}
"""``x-visible-when`` 的扩展写法: 站点配了出口才显示 (前端 ``field-router.tsx`` 认 ``non_empty``)."""

SITE_FIELD_FILL_MISSING: dict[SiteName, frozenset[str]] = {
    SiteName.WAYBACK_DMM: frozenset({"proxy_exits", "rate_limit_scope"}),
    SiteName.WAYBACK_OFFICIAL: frozenset({"proxy_exits", "rate_limit_scope"}),
    SiteName.WAYBACK_MGSTAGE: frozenset({"proxy_exits", "rate_limit_scope"}),
}
"""已有设置条目缺这些键时, 用站点默认值补上; 条目里其它键缺了仍退回类默认值.

wayback 站不能整站进 ``_SITE_DEFAULTS_FILL_MISSING``: 已有条目缺 ``use_proxy`` 会从 ``True`` (类默认) 补成 ``False``, 变了行为.
与类默认值相同的取值 (如用户明写 ``proxy_exits = []``) 写盘时照样写出 (``apply_site_field_omission``), 读回不会被补成默认."""


def validate_exit_names(exits: dict[str, Any]) -> dict[str, Any]:
    """出口名: 小写字母 / 数字 / ``_`` / ``-``, 首字符不能是符号, 最长 32; 不得占用保留名."""
    for name in exits:
        if name in RESERVED_EXIT_NAMES:
            raise ValueError(f"出口名 {name!r} 是保留名, 请换一个")
        if not _EXIT_NAME_RE.fullmatch(name):
            raise ValueError(f"出口名 {name!r} 不合法: 只能用小写字母、数字、_ 和 -, 以字母或数字开头, 最长 32 个字符")
    return exits


def check_account_sites_scope(site_config: Mapping[str, Any]) -> None:
    """账号站 (``SITES_WITHOUT_EXIT_SCOPE``) 的请求预算与账号停用按账号算, 限速只能整站一份."""
    for site in SITES_WITHOUT_EXIT_SCOPE:
        cfg = site_config.get(str(site))
        if cfg is not None and cfg.rate_limit_scope != "site":
            raise ValueError(f"{site} 的限速只能按整站算 (rate_limit_scope = site)")


def fill_missing_site_fields(
    site: str, value: dict[str, Any], defaults: Mapping[SiteName, dict[str, Any]]
) -> dict[str, Any]:
    """用户条目缺 ``SITE_FIELD_FILL_MISSING`` 里的键时按站点默认补上."""
    for fill_site, fill_keys in SITE_FIELD_FILL_MISSING.items():
        if str(fill_site) == site:
            here = defaults.get(fill_site, {})
            value = {**{k: copy(here[k]) for k in fill_keys if k not in value}, **value}
    return value


def apply_site_field_omission(
    site_config: Mapping[str, Any], defaults: Mapping[SiteName, dict[str, Any]], data: dict[str, Any]
) -> None:
    """写盘前: ``SITE_FIELD_FILL_MISSING`` 的字段等于站点默认才省略, 不等就明写 (含与类默认值相同的取值, 如空列表)."""
    for site_name, keys in SITE_FIELD_FILL_MISSING.items():
        site = str(site_name)
        cfg = site_config.get(site)
        if cfg is None:
            continue
        site_defaults = defaults.get(site_name, {})
        for key in keys:
            value = getattr(cfg, key)
            if value == site_defaults.get(key):
                existing = ((data.get("scraping") or {}).get("site_config") or {}).get(site)
                if isinstance(existing, dict):
                    existing.pop(key, None)
            else:
                scraping: dict[str, Any] = data.setdefault("scraping", {})
                scraping.setdefault("site_config", {}).setdefault(site, {})[key] = value
