"""由已注册爬虫的 ``profile()`` 推导站点角色与内置来源声明, 供配置 schema、运行时校验与工厂共用.

不写入 HotSettings. 双料站 = 同一 ``SiteName`` 同时出现在影片 / 演员注册表, 不允许手写名单.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, cast, overload

from pydantic.config import JsonDict

from ..enums import SiteName
from ..plugins.models import SourceCapability, SourceDescriptor, SourceTrait, is_external_source_id
from . import actor_registry, registry

_ACTOR_PROFILE = SourceCapability.ACTOR_PROFILE
_ACTOR_IMAGE = SourceCapability.ACTOR_IMAGE


def _actor_sites(capability: SourceCapability) -> tuple[SiteName, ...]:
    sites: list[SiteName] = []
    for cls in actor_registry.classes():
        profile = cls.profile()
        if capability not in profile.capabilities:
            continue
        name = profile.name
        sites.append(name if isinstance(name, SiteName) else SiteName(str(name)))
    return tuple(sites)


# 列表顺序 = actor_registry.register 顺序, 即默认 profile_sites / image_sites 优先级.
ACTOR_PROFILE_SITES: tuple[SiteName, ...] = _actor_sites(_ACTOR_PROFILE)
ACTOR_IMAGE_SITES: tuple[SiteName, ...] = _actor_sites(_ACTOR_IMAGE)

_ACTOR_SITE_SET = frozenset({*ACTOR_PROFILE_SITES, *ACTOR_IMAGE_SITES})
_FILM_SITE_SET = frozenset(SiteName(s) for s in registry.sites())

# 仅注册演员、未出现在影片 registry 的站. 双料站同时在两边, 不在此集合.
ACTOR_ONLY_SITES: frozenset[SiteName] = _ACTOR_SITE_SET - _FILM_SITE_SET

# 成员序跟 SiteName 字母序, 保证 schema enum 稳定.
FILM_METADATA_SITES: tuple[SiteName, ...] = tuple(s for s in SiteName if s in _FILM_SITE_SET)

# 消费 FetchOptions.language 的影片站. 聚合引擎只对这些站展开 (site, lang) 节点.
MULTI_LANGUAGE_SITES: frozenset[SiteName] = frozenset(
    s
    for s in FILM_METADATA_SITES
    if (cls := registry.get(s)) is not None and SourceTrait.MULTI_LANGUAGE in cls.profile().traits
)
MULTI_LANGUAGE_SOURCE_IDS: frozenset[str] = frozenset(MULTI_LANGUAGE_SITES)

# 内置兜底来源 (第三段, ``SourceTrait.RESCUE``). 它们的快照只有被采用的字段才能当「各站互相印证」的证据, 见 ``aggregate.rescue.evidence_raw``.
RESCUE_SITES: frozenset[SiteName] = frozenset(
    s
    for s in FILM_METADATA_SITES
    if (cls := registry.get(s)) is not None and SourceTrait.RESCUE in cls.profile().traits
)
RESCUE_SOURCE_IDS: frozenset[str] = frozenset(RESCUE_SITES)


def _film_profiles() -> list[Any]:
    return [cls.profile() for site in FILM_METADATA_SITES if (cls := registry.get(site)) is not None]


STUDIO_OFFICIAL_SITES: frozenset[str] = frozenset(str(p.name) for p in _film_profiles() if p.studio_official)
"""(fork) 片商官方页面来源 (``CrawlerProfile.studio_official``): 演员生日来源分档归 ``official`` 档."""
OFFICIAL_ARCHIVE_SITES: frozenset[str] = frozenset(
    str(p.name) for p in _film_profiles() if p.mirror_of is not None and str(p.mirror_of) in STUDIO_OFFICIAL_SITES
)
"""(fork) 片商官方页面的网页存档镜像 (``CrawlerProfile.mirror_of`` 指向片商官方站): 归 ``wayback_official`` 档."""

BIRTHDAY_CATEGORY_KEYS: tuple[str, ...] = ("official", "wayback_official")
"""``birthday_source_tiers`` 里不是站名而是站类别的键: ``official`` = 全部片商官方站, ``wayback_official`` = 它们的网页存档."""


def birthday_category(site: str) -> str | None:
    """站点所属的生日来源类别键 (``BIRTHDAY_CATEGORY_KEYS``); 不属于任何类别返回 ``None``. 读模块级集合, 新增片商站声明标记即自动归档."""
    if site in STUDIO_OFFICIAL_SITES:
        return "official"
    if site in OFFICIAL_ARCHIVE_SITES:
        return "wayback_official"
    return None


def builtin_descriptors() -> tuple[SourceDescriptor, ...]:
    """内置影片来源的声明. 插件来源由插件自己声明, 二者由 ``PluginManager`` 合成为一份目录."""
    return tuple(
        cls.profile().to_descriptor() for site in FILM_METADATA_SITES if (cls := registry.get(site)) is not None
    )


_ACTOR_PROFILE_SET = frozenset(ACTOR_PROFILE_SITES)
_ACTOR_IMAGE_SET = frozenset(ACTOR_IMAGE_SITES)


def is_actor_profile_site(site: SiteName) -> bool:
    return site in _ACTOR_PROFILE_SET


def is_actor_image_site(site: SiteName) -> bool:
    return site in _ACTOR_IMAGE_SET


def site_list_schema(sites: Sequence[SiteName], *, ordered: bool = True) -> Callable[[JsonDict], None]:
    enum_vals = list(sites)

    def extra(schema: JsonDict) -> None:
        schema["items"] = cast("JsonDict", {"type": "string", "enum": enum_vals})
        if ordered:
            schema["x-ordered"] = True

    return extra


def site_list_value_schema(sites: Sequence[SiteName], *, ordered: bool = True) -> dict[str, Any]:
    items: dict[str, Any] = {"type": "string", "enum": list(sites)}
    out: dict[str, Any] = {"items": items}
    if ordered:
        out["x-ordered"] = True
    return out


@overload
def assert_sites_allowed(
    sites: list[str],
    allowed: frozenset[SiteName] | frozenset[str],
    *,
    field: str,
    allow_external: bool = False,
) -> list[str]: ...


@overload
def assert_sites_allowed(
    sites: list[SiteName],
    allowed: frozenset[SiteName] | frozenset[str],
    *,
    field: str,
    allow_external: bool = False,
) -> list[SiteName]: ...


def assert_sites_allowed(
    sites: list[str] | list[SiteName],
    allowed: frozenset[SiteName] | frozenset[str],
    *,
    field: str,
    allow_external: bool = False,
) -> list[str] | list[SiteName]:
    """站点列表必须 ⊆ allowed; 可选放行外部 source ID. 不合法时抛 ValueError."""
    allowed_values = set(allowed)
    values = list(sites)
    bad = [
        value
        for value in values
        if value not in allowed_values and not (allow_external and is_external_source_id(value))
    ]
    if bad:
        allowed_vals = sorted(allowed_values)
        suffix = " or namespaced source ids" if allow_external else ""
        raise ValueError(f"{field} contains sites outside allowed set {allowed_vals}{suffix}: {bad}")
    return sites
