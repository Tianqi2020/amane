"""(fork) 代理池的设置辅助: 出口名校验、账号站限速范围校验、wayback 默认值的补缺与写盘省略.

只放不依赖 ``manager.py`` 的部分 (``manager.py`` 反向 import 这里); 出口模型 ``ProxyExit`` 因为要继承 ``SettingsModel``
与复用地址校验, 仍定义在 ``manager.py``. 说明见 ``docs/dev/proxy-pool.md``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import copy
from typing import Any, Literal

from ..enums import CLEARANCE_SITES, SITES_WITHOUT_EXIT_SCOPE, SiteName

PROXY_EXITS_PATH = "/network.proxy_exits.*.url"
"""代理池出口的地址: 站点 cookie 与 api_token 经池出口发出时同样会被它截获, 绑定它们 (见 ``net/proxy_pool.py``)."""
_EXIT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
RESERVED_EXIT_NAMES = frozenset({"direct", "global"})
"""出口名的保留字: 站点的 ``proxy_exits`` 里 ``direct`` 是直连, ``global`` 是 ``network.proxy``, ``@pool`` 是池里全部可用出口."""
SITES_WITH_EXIT_SCOPE: list[Any] = [s for s in SiteName if s not in SITES_WITHOUT_EXIT_SCOPE]
SITES_WITH_SCOPE_CHOICE: list[Any] = [s for s in SITES_WITH_EXIT_SCOPE if s not in CLEARANCE_SITES]
"""(fork) 「限速按谁算」可选的站: 账号站与要过盾的站固定整站一份."""

NodeSite = Literal["av_league", "archive", "minnano"]
"""可以使用 Surfshark 节点的网站 (``network.surfshark.sites`` 的取值): 不需要登录, 允许程序访问, 不要求日本 IP."""
NODE_SITE_SOURCES: Mapping[NodeSite, tuple[SiteName, ...]] = {
    "av_league": (SiteName.AV_LEAGUE,),
    "archive": (SiteName.WAYBACK_DMM, SiteName.WAYBACK_OFFICIAL, SiteName.WAYBACK_MGSTAGE),
    "minnano": (SiteName.MINNANO, SiteName.MINNANO_FILM),
}
"""网站 -> 它对应的来源. 增加网站时先逐个节点实测是否被拦; 账号站不得加入."""

EXIT_VISIBLE_WHEN: dict[str, Any] = {"field": "proxy_exits", "in": [], "non_empty": True}
SCOPE_VISIBLE_WHEN: dict[str, Any] = {**EXIT_VISIBLE_WHEN, "unset": ["cookie", "api_token", "api_user"]}
"""``x-visible-when`` 的扩展写法: 站点配了出口才显示 (前端 ``field-router.tsx`` 认 ``non_empty``)."""

SITE_FIELD_FILL_MISSING: dict[SiteName, frozenset[str]] = {
    SiteName.WAYBACK_DMM: frozenset({"proxy_exits", "rate_limit_scope"}),
    SiteName.WAYBACK_OFFICIAL: frozenset({"proxy_exits", "rate_limit_scope"}),
    SiteName.WAYBACK_MGSTAGE: frozenset({"proxy_exits", "rate_limit_scope"}),
}
"""已有设置条目缺这些键时, 用站点默认值补上; 条目里其它键缺了仍退回类默认值.

wayback 站不能整站进 ``_SITE_DEFAULTS_FILL_MISSING``: 已有条目缺 ``use_proxy`` 会从 ``True`` (类默认) 补成 ``False``, 变了行为.
与类默认值相同的取值 (如用户明写 ``proxy_exits = []``) 写盘时照样写出 (``apply_site_field_omission``), 读回不会被补成默认."""

THROTTLE_FILL_MISSING = frozenset({"rate_limit", "jitter_seconds", "max_concurrency", "hourly_limit", "daily_limit"})
"""节奏类字段: 任何有站点默认的站点, 已有条目缺这些键 (或写了 ``None``) 时都按站点默认补, 不退回类默认值.

保存一次站点设置 (例如只填登录账号) 就会建出条目, 若缺键退回类默认 (每秒 2 次、不限并发与预算), 站点默认的慢节奏就悄悄失效."""


def site_fill_keys(site: str, defaults: Mapping[SiteName, dict[str, Any]]) -> frozenset[str]:
    """该站点缺键时要按站点默认补的字段: ``SITE_FIELD_FILL_MISSING`` 加上站点默认里有的节奏类字段."""
    member = next((s for s in SiteName if str(s) == site), None)
    if member is None:
        return frozenset()
    return SITE_FIELD_FILL_MISSING.get(member, frozenset()) | (THROTTLE_FILL_MISSING & defaults.get(member, {}).keys())


def validate_exit_names(exits: dict[str, Any]) -> dict[str, Any]:
    """出口名: 小写字母 / 数字 / ``_`` / ``-``, 首字符不能是符号, 最长 32; 不得占用保留名."""
    for name in exits:
        if name in RESERVED_EXIT_NAMES:
            raise ValueError(f"出口名 {name!r} 是保留名, 请换一个")
        if not _EXIT_NAME_RE.fullmatch(name):
            raise ValueError(f"出口名 {name!r} 不合法: 只能用小写字母、数字、_ 和 -, 以字母或数字开头, 最长 32 个字符")
    return exits


def check_account_sites_scope(site_config: Mapping[str, Any]) -> None:
    """账号站 (``SITES_WITHOUT_EXIT_SCOPE``) 的请求预算与账号停用按账号算, 限速只能整站一份. 没写这一项的取 ``site``."""
    for site in SITES_WITHOUT_EXIT_SCOPE:
        cfg = site_config.get(str(site))
        if cfg is None:
            continue
        if "rate_limit_scope" not in cfg.model_fields_set:
            cfg.rate_limit_scope = "site"
        if cfg.rate_limit_scope != "site":
            raise ValueError(f"{site} 的限速只能按整站算 (rate_limit_scope = site)")


def fill_missing_site_fields(
    site: str, value: dict[str, Any], defaults: Mapping[SiteName, dict[str, Any]]
) -> dict[str, Any]:
    """用户条目缺 ``site_fill_keys`` 里的键 (或写了 ``None``) 时按站点默认补上."""
    keys = site_fill_keys(site, defaults)
    if not keys:
        return value
    here = next(d for s, d in defaults.items() if str(s) == site)
    filled = {k: copy(here[k]) for k in keys if value.get(k) is None}
    return {**value, **filled}


def apply_site_field_omission(
    site_config: Mapping[str, Any], defaults: Mapping[SiteName, dict[str, Any]], data: dict[str, Any]
) -> None:
    """写盘前: ``site_fill_keys`` 的字段等于站点默认才省略, 不等就明写 (含与类默认值相同的取值, 如空列表与 2.0).

    ``None`` 写不进 TOML, 也就读回成站点默认: 想要「不限」的预算与并发写 ``0``.
    """
    for site_name in defaults:
        site = str(site_name)
        cfg = site_config.get(site)
        if cfg is None:
            continue
        site_defaults = defaults.get(site_name, {})
        for key in site_fill_keys(site, defaults):
            value = getattr(cfg, key)
            if value == site_defaults.get(key):
                existing = ((data.get("scraping") or {}).get("site_config") or {}).get(site)
                if isinstance(existing, dict):
                    existing.pop(key, None)
            elif value is not None:
                scraping: dict[str, Any] = data.setdefault("scraping", {})
                scraping.setdefault("site_config", {}).setdefault(site, {})[key] = value
