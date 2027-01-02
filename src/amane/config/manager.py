import contextlib
import importlib
import os
import re
import secrets
import sys
import tempfile
import tomllib
from collections.abc import Callable, Collection, Sequence
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from itertools import combinations
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Literal, Self, Union, get_args, get_origin
from urllib.parse import urlsplit

import structlog
import tomli_w
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

from ..account_keys import SITES_WITH_ACCOUNTS, validate_account_names  # (fork) 多账号
from ..cloud115.api import (  # (fork) 115 网盘整理
    Cloud115GroupSplit,
    Cloud115ListApi,
    Cloud115LoginApp,
    Cloud115SeriesRule,
)
from ..compilation.kinds import CompilationKind, SoundScope  # (fork) 总集编
from ..crawlers.actor.profile_order import default_profile_sites  # (fork)
from ..crawlers.actor.sites.wikipedia import WIKI_LANGUAGES
from ..crawlers.editions import EditionKind  # (fork) 版本登记表
from ..crawlers.series_facets import WorkFormat  # (fork) 115 归档分组
from ..crawlers.site_roles import (
    ACTOR_IMAGE_SITES,
    ACTOR_PROFILE_SITES,
    BIRTHDAY_CATEGORY_KEYS,
    FILM_METADATA_SITES,
    OFFICIAL_ARCHIVE_SITES,
    RESCUE_SITES,
    STUDIO_OFFICIAL_SITES,
    assert_sites_allowed,
    site_list_schema,
    site_list_value_schema,
)
from ..crawlers.sites.official import Manufacturer
from ..enum_text import enum_text  # (fork)
from ..enums import (
    ApiType,
    BrowserBackendName,
    BrowserMode,
    CompletenessItem,
    CornerAnchor,  # (fork)
    DownloadableResource,
    ForumPostOrder,  # (fork)
    ForumQuality,  # (fork)
    ForumSource,  # (fork)
    ForumWindowMode,  # (fork)
    Language,
    MetadataField,
    NameDisplay,  # (fork)
    NameKind,  # (fork)
    NameNfoChoice,  # (fork)
    NfoTagCategory,
    NfoTagElement,
    SiteName,
    TaskType,
    WatermarkCorner,
    WatermarkKind,
    WatermarkTarget,
)
from ..library.rar import password_matches_fingerprint
from ..net.bsk import resolve_bsk_path
from ..parsing import ContentType
from ..parsing.version_folders import register_version_folders  # (fork) 片源文件夹的版本
from ..plugins.models import PluginConfig
from ..secret_scrub import register_secrets
from ..sr import SrPreset
from ..utils.lan_hosts import register_lan_hosts  # (fork)
from ..utils.model import kv
from ..utils.path import path_is_under  # (fork) 总集编文件夹
from ..utils.refusal import DEFAULT_ENGLISH_MAX_CHARS, set_english_max_chars  # (fork)
from .access import DEFAULT_ALLOWED_NETWORKS, normalize_networks  # (fork) 允许访问的网段
from .audit import log_settings_change  # (fork) 设置改动审计
from .clear_guard import check_clears  # (fork) 已保存的凭据与出口不被悄悄清空
from .cover_marks import CoverMarkStyle, merge_duplicate_marks  # (fork) 封面标记
from .proxy_exits import (  # (fork) 代理池
    EXIT_VISIBLE_WHEN,
    PROXY_EXITS_PATH,
    SCOPE_VISIBLE_WHEN,
    SITES_WITH_EXIT_SCOPE,
    SITES_WITH_SCOPE_CHOICE,
    SITES_WITHOUT_EXIT_SCOPE,
    NodeSite,
    apply_site_field_omission,
    check_account_sites_scope,
    fill_missing_site_fields,
    validate_exit_names,
)
from .secrets import SecretText
from .source_guard import ensure_outside_source_checkout

logger = structlog.get_logger()

SAFE_DIRS_ALLOW_ALL: Literal["ALLOW_ALL"] = "ALLOW_ALL"


class SettingsModel(BaseModel):
    """所有热配置子模型的基类: 未知键一律校验失败, 避免 PATCH 里写错的键返回 200 却无效.

    从磁盘加载时由 ``HotSettings.load_lenient`` 先行剔除未知键, 不在此处放宽.
    """

    model_config = ConfigDict(extra="forbid")


class ApplyTiming(StrEnum):
    """设置改动的生效时机, 经 schema 扩展键 ``x-apply`` 交给前端标注; 取值与前端 ``AmaneBaseExtensions`` 一致."""

    RESTART = "restart"
    """观察器等只在启动时构造一次的对象读取: 改后须重启 Amane."""
    NEXT_IMPORT = "next_import"
    """只在下一次 r18 导入时写入数据库角色, 改后不立即生效."""
    NEW_ITEMS = "new_items"
    """只影响之后新处理的影片, 已整理、已刮削、已缓存的结果不会重做."""


def _apply(timing: ApplyTiming) -> dict[str, Any]:
    return {"x-apply": timing.value}


def _visible_when(field: str, values: list[Any]) -> dict[str, Any]:
    """同一对象内兄弟字段 ``field`` 的取值属于 ``values`` 时才显示本字段 (schema 扩展键 ``x-visible-when``)."""
    return {"x-visible-when": {"field": field, "in": [str(v) for v in values]}}


LANG_METADATA_FIELD_SET: frozenset[MetadataField] = frozenset(
    {
        MetadataField.TITLE,
        MetadataField.PLOT,
        MetadataField.ACTORS,
        MetadataField.DIRECTORS,
        MetadataField.TAGS,
        MetadataField.SERIES,
        MetadataField.PUBLISHER,
        MetadataField.STUDIO,
    }
)

# json_schema_extra 需要 JsonValue 兼容类型, 使用 list[Any] 避免 pyright invariance 问题
# (fork) stash-box 来源与 TMDB
_SITES_WITH_API_TOKEN: list[Any] = [SiteName.THEPORNDB, SiteName.JAVSTASH, SiteName.STASHDB, SiteName.TMDB]
# (fork) stash-box 站点规则要求 User-Agent 带用户名, 只有这两站显示 api_user.
_SITES_WITH_API_USER: list[Any] = [SiteName.JAVSTASH, SiteName.STASHDB]
# 有「登录窗口」(profile.login_form) 的站才显示登录账号密码. x-visible-keys 只能是写死的列表, 新站声明 login_form 时同步加到这里
# (测试里有一致性核对).
_SITES_WITH_LOGIN_FORM: list[Any] = [
    SiteName.JAVLIBRARY,
    SiteName.JAVDB,
    SiteName.FC2PPVDB,
]  # (fork) fc2ppvdb = fc2cmadb.com 登录窗口
# 只在消费该字段的站点卡片展示.
_SITES_WITH_LANGUAGES: list[Any] = [SiteName.WIKIPEDIA, SiteName.TMDB]  # (fork) TMDB 按同一顺序取简介
# (fork) 上游 PR #921 同名常量: 番号分卷有独立剧照的站点.
_SITES_WITH_VARIANT_STILLS: list[Any] = [SiteName.DMM]
# (fork) 检索没有结果时直接打开通販页的站点.
_SITES_WITH_MONO_PROBES: list[Any] = [SiteName.DMM]
# 片商专属站: 只有番号前缀匹配才查, 其余站点不展示这组设置.
_SITES_WITH_NUMBER_ROUTING: list[Any] = [
    SiteName.GIGA,
    SiteName.PRESTIGE,
    SiteName.MGSTAGE,
    SiteName.FALENO,
    SiteName.DAHLIA,
    SiteName.DEEPS,
    SiteName.GLORYQUEST,
    SiteName.NAGAE,
    SiteName.WAAP,
    SiteName.MOUSOUZOKU,
    SiteName.AURORA,
    SiteName.SOD_SELECT,
]


def _field_choices_schema(allowed: Sequence[MetadataField]) -> Callable[[dict[str, Any]], None]:
    """字段列表设置的 items 收窄到允许的字段 (界面只列这些), 校验另见各自的 validator."""

    def apply(schema: dict[str, Any]) -> None:
        schema["items"] = {"type": "string", "enum": [str(field) for field in allowed]}

    return apply


def _languages_schema(schema: dict[str, Any]) -> None:
    """items 是站点间共用的一份取值集合, 收窄到维基支持的词条语言; 展示由 x-visible-keys 逐站点控制."""
    schema["items"] = {"type": "string", "enum": list(WIKI_LANGUAGES)}
    schema["x-ordered"] = True
    schema["x-visible-keys"] = _SITES_WITH_LANGUAGES


#: 各内容类型默认兜底来源 (第三段, 见 ``SourceTrait.RESCUE``): 不进 ``content_routes`` 与字段链, 单独存放, 顺序即请求顺序.
#: 单独成项的原因: 配置只存与默认值的差值, 用户改过任一类路由就会把整份 ``content_routes`` 落盘, 之后新增的默认站不会自动带上.
_DEFAULT_RESCUE_ROUTES: dict[ContentType, list[SiteName]] = {
    ContentType.CENSORED: [
        SiteName.WAYBACK_DMM,
        SiteName.WAYBACK_OFFICIAL,
        SiteName.WAYBACK_MGSTAGE,  # (fork) 只在片长对不上文件、mgstage 查不到时才请求
        SiteName.AVWIKI,
        SiteName.SOUGOUWIKI_FILM,
        SiteName.MINNANO_FILM,
        SiteName.AVBASE,
        SiteName.JAVDATABASE,  # (fork) javdatabase: 封面 / 发售日 / 片长兜底, 追加在 avbase 之后
        SiteName.AVWIKI_PERFECT,  # (fork) avwiki_perfect: 只补演员 (素人系品番), 追加在 javdatabase 之后
        SiteName.JAVTRAILERS,  # (fork) javtrailers: 日文标题 / 发售日 / 片长 / 演员 / 封面 / 剧照兜底, 追加在 avwiki_perfect 之后
        SiteName.SURUGAYA,  # (fork) surugaya: 标题 / 片商 / 发售日 / 演员 / 简介 / 竖版封面兜底 (要日本出口), 追加在 javtrailers 之后
        SiteName.JAV321,  # (fork) jav321: 补简介与缺演员时的演员, 追加在 surugaya 之后
        SiteName.JPTT,  # (fork) jptt: 只补封面 (各站封面都没下到时), 追加在 jav321 之后
        SiteName.JAVTEN,  # (fork) javten: 只补演员, 追加在末尾
        SiteName.AVWIKIDB,  # (fork) avwikidb: 只在名单为空时补演员, 追加在末尾
    ],
    # (fork) 素人 (``ContentType.AMATEUR``) 之前没有兜底链: 只放 avwiki_perfect (按厂牌页查 MGS 素人品番的女优).
    ContentType.AMATEUR: [SiteName.AVWIKI_PERFECT],
}

#: 本机制上线前的默认兜底来源 (= 当时的 ``_DEFAULT_RESCUE_ROUTES``). 配置文件里有 ``rescue_routes`` 而没有 ``rescue_routes_seen``
#: 的旧文件按它认定「用户已见过的默认站」; 之后新增的默认站不要再改这份, 只改 ``_DEFAULT_RESCUE_ROUTES``.
_LEGACY_SEEN_RESCUE_ROUTES: dict[ContentType, list[SiteName]] = {
    ContentType.CENSORED: [
        s
        for s in _DEFAULT_RESCUE_ROUTES[ContentType.CENSORED]
        if s not in (SiteName.WAYBACK_MGSTAGE, SiteName.JAVTEN, SiteName.AVWIKIDB)
    ],
    ContentType.AMATEUR: list(_DEFAULT_RESCUE_ROUTES[ContentType.AMATEUR]),
}


def _merge_new_rescue_defaults(data: dict[str, Any]) -> dict[str, Any]:
    """已落盘的 ``rescue_routes`` 并入此后新增的默认兜底站; 用户删过的站 (``rescue_routes_seen`` 里有、路由里没有) 不加回.

    ``rescue_routes_seen`` 记「用户界面上见过的默认站」: 旧文件没有它时按 ``_LEGACY_SEEN_RESCUE_ROUTES`` 认定.
    新站插在默认顺序里它前一个已在路由里的站后面, 前面一个都没有就接在末尾; 合并后 seen 并上全部当前默认站.
    路由没落盘 (用默认) 的数据原样返回.
    """
    routes = data.get("rescue_routes")
    if not isinstance(routes, dict):
        return data
    seen_raw = data.get("rescue_routes_seen")
    seen_in: dict[str, Any] = {_site_value(k): v for k, v in seen_raw.items()} if isinstance(seen_raw, dict) else {}
    routes_in = {_site_value(k): v for k, v in routes.items()}
    merged_routes: dict[str, list[str]] = {}
    merged_seen: dict[str, list[str]] = {}
    for key, value in routes_in.items():
        merged_routes[key] = [_site_value(s) for s in value] if isinstance(value, list) else value
    for ct in ContentType:
        key = str(ct)
        defaults = [str(s) for s in _DEFAULT_RESCUE_ROUTES.get(ct, [])]
        seen_value = seen_in.get(key)
        seen = (
            [_site_value(s) for s in seen_value]
            if isinstance(seen_value, list)
            else [str(s) for s in _LEGACY_SEEN_RESCUE_ROUTES.get(ct, [])]
        )
        current = merged_routes.get(key)
        if isinstance(current, list):
            for site in defaults:
                if site in seen or site in current:
                    continue
                before = defaults[: defaults.index(site)]
                at = max((current.index(s) for s in before if s in current), default=len(current) - 1)
                current.insert(at + 1, site)
        merged_seen[key] = list(dict.fromkeys([*seen, *defaults]))
    return {**data, "rescue_routes": merged_routes, "rescue_routes_seen": merged_seen}


def _insert_new_defaults(current: list[str], defaults: Sequence[str], seen: Collection[str]) -> list[str]:
    """已落盘的列表并入此后新增的默认项: 默认里有、``seen`` (用户见过的默认项) 里没有、列表里也没有的项, 插在默认顺序里它前一个已在列表里的项后面
    (前面一个都没有就接在末尾); 用户删过的项 (``seen`` 有、列表没有) 不加回. 返回新列表."""
    out = list(current)
    for site in defaults:
        if site in seen or site in out:
            continue
        before = defaults[: defaults.index(site)]
        at = max((out.index(s) for s in before if s in out), default=len(out) - 1)
        out.insert(at + 1, site)
    return out


def _merge_new_list_defaults(
    data: dict[str, Any], key: str, seen_key: str, defaults: Sequence[str], legacy_seen: Sequence[str]
) -> dict[str, Any]:
    """平铺列表设置 (``key``) 落盘后并入新增的默认项, 机制同 ``_merge_new_rescue_defaults``; ``seen_key`` 记用户见过的默认项, 旧文件没有它时按 ``legacy_seen`` 认定.
    列表没落盘 (用默认) 的数据原样返回."""
    current = data.get(key)
    if not isinstance(current, list):
        return data
    seen_raw = data.get(seen_key)
    seen = [_site_value(s) for s in seen_raw] if isinstance(seen_raw, list) else list(legacy_seen)
    merged = _insert_new_defaults([_site_value(s) for s in current], defaults, seen)
    return {**data, key: merged, seen_key: list(dict.fromkeys([*seen, *defaults]))}


def _merge_new_content_route_defaults(data: dict[str, Any]) -> dict[str, Any]:
    """已落盘的 ``content_routes`` 并入此后新增的默认站 (``content_routes_seen`` 记用户见过的默认站, 按类型); 用户删过的站不加回."""
    routes = data.get("content_routes")
    if not isinstance(routes, dict):
        return data
    seen_raw = data.get("content_routes_seen")
    seen_in: dict[str, Any] = {_site_value(k): v for k, v in seen_raw.items()} if isinstance(seen_raw, dict) else {}
    merged_routes = {
        _site_value(k): ([_site_value(s) for s in v] if isinstance(v, list) else v) for k, v in routes.items()
    }
    merged_seen: dict[str, list[str]] = {}
    for ct in ContentType:
        key = str(ct)
        defaults = [str(s) for s in _DEFAULT_CONTENT_ROUTES.get(ct, [])]
        seen_value = seen_in.get(key)
        seen = (
            [_site_value(s) for s in seen_value]
            if isinstance(seen_value, list)
            else list(_LEGACY_SEEN_CONTENT_ROUTES.get(ct, []))
        )
        current = merged_routes.get(key)
        if isinstance(current, list):
            merged_routes[key] = _insert_new_defaults(current, defaults, seen)
        merged_seen[key] = list(dict.fromkeys([*seen, *defaults]))
    return {**data, "content_routes": merged_routes, "content_routes_seen": merged_seen}


#: 各内容类型默认有序路由 (资格真值 + 该类型默认字段优先级). 默认不含旧 NFO (``local_nfo``): 视频旁的 NFO 可能是 amane 自己写的,
#: 不当来源回灌. (fork, 2026-12-19) 旧 NFO 不是可信来源, 只在网上完全没有值时兜底: 写进路由也一律排到最后 (``_film_content_routes``).
_DEFAULT_CONTENT_ROUTES: dict[ContentType, list[SiteName]] = {
    ContentType.CENSORED: [
        SiteName.OFFICIAL,
        SiteName.FALENO,
        SiteName.DAHLIA,
        SiteName.DEEPS,
        SiteName.GLORYQUEST,
        SiteName.NAGAE,
        SiteName.WAAP,
        SiteName.MOUSOUZOKU,
        SiteName.AURORA,
        SiteName.SOD_SELECT,
        SiteName.GIGA,
        SiteName.PRESTIGE,
        SiteName.DMM,
        SiteName.MGSTAGE,
        SiteName.R18DEV,
        SiteName.JAVLIBRARY,
        SiteName.JAVBUS,
        SiteName.JAVDB,
        SiteName.HMV,  # (fork) HMV 来源: 有码默认路由末位的低优先级兜底
        SiteName.JAVSTASH,  # (fork) stash-box 来源: 只补标题 / 演员 / 片商等, 不供简介与图片
    ],
    ContentType.UNCENSORED: [
        SiteName.ONEPONDO,
        SiteName.CARIBBEANCOM,
        SiteName.TENMUSUME,
        SiteName.PACOPACOMAMA,
        SiteName.MURAMURA,
        SiteName.H4610,
        SiteName.C0930,
        SiteName.H0930,
        SiteName.HEYZO,
        SiteName.JAVDB,
        SiteName.JAVBUS,
        SiteName.AVSOX,
        SiteName.FREEJAVBT,
        SiteName.JAVSTASH,  # (fork) stash-box 来源
    ],
    ContentType.FC2: [
        SiteName.FC2,
        SiteName.FC2PPVDB,
        SiteName.JAVDB,
        SiteName.FREEJAVBT,
        SiteName.AIRAV,
    ],
    ContentType.CHINESE: [
        SiteName.IQQTV,
        SiteName.JAVDB,
        SiteName.AIRAV,
        SiteName.FREEJAVBT,
    ],
    ContentType.AMATEUR: [
        SiteName.MGSTAGE,
        SiteName.DMM,
        SiteName.R18DEV,  # (fork) 「24ID-017」这类数字开头的 DVD 番号也按素人类型走, 只有镜像按番号认得准
        SiteName.JAVDB,
        SiteName.JAVBUS,
        SiteName.JAVSTASH,  # (fork) stash-box 来源
    ],
    ContentType.WESTERN: [
        SiteName.THEPORNDB,
        SiteName.JAVDB,
        SiteName.FREEJAVBT,
        SiteName.STASHDB,  # (fork) stash-box 来源
    ],
    ContentType.HENTAI: [
        SiteName.GETCHU,
        SiteName.DMM,
        SiteName.JAVDB,
    ],
}

#: 本机制加入后才新增的默认站 (用户没见过, 已落盘的路由要补上): 新增默认站时在这里也加一项.
_ADDED_CONTENT_ROUTES: frozenset[tuple[ContentType, SiteName]] = frozenset(
    {(ContentType.CENSORED, SiteName.SOD_SELECT), (ContentType.AMATEUR, SiteName.R18DEV)}
)
#: 本机制加入前的默认 (= 当时的 ``_DEFAULT_CONTENT_ROUTES``).
_LEGACY_SEEN_CONTENT_ROUTES: dict[ContentType, list[str]] = {
    ct: [str(site) for site in sites if (ct, site) not in _ADDED_CONTENT_ROUTES]
    for ct, sites in _DEFAULT_CONTENT_ROUTES.items()
}

#: 各类型的首选来源 (``scraping.preferred_sites``): 有码取 DMM 的写法.
_DEFAULT_PREFERRED_SITES: dict[ContentType, list[SiteName]] = {ContentType.CENSORED: [SiteName.DMM]}


# (fork) 站点配置按用途 / 类型分类 (界面上按标签筛选站点, 只影响显示): 标签全部由已有声明推导, 新站不用手写.
#: 默认路由与兜底路由里都没有的站, 在这里补它的类型标签 (local_nfo 是旧 NFO, 单独一类).
_SITE_TAG_SUPPLEMENT: dict[SiteName, tuple[str, ...]] = {
    SiteName.FC2CLUB: (ContentType.FC2,),
    SiteName.KIN8: (ContentType.UNCENSORED,),
    SiteName.XCITY: (ContentType.CENSORED,),
    SiteName.LOCAL_NFO: ("local",),
}
#: 标签分组与显示顺序: 界面上每组一行, 组内多选取并集, 组与组之间取交集.
SITE_TAG_GROUPS: dict[str, tuple[str, ...]] = {
    "usage": ("film", "rescue", "maker", "actor_profile", "actor_image", "local"),
    "type": tuple(str(ct) for ct in ContentType),
}
SITE_TAG_ORDER: tuple[str, ...] = tuple(t for group in SITE_TAG_GROUPS.values() for t in group)


def _site_tags(site: SiteName) -> list[str]:
    """一个站的分类标签: 用途 (影片资料 / 兜底补缺 / 片商官网 / 演员资料 / 演员头像) 加它默认负责的条目类型."""
    from ..crawlers import registry  # 局部导入: 只在生成 schema 时用

    tags: set[str] = set()
    if site in RESCUE_SITES:
        tags.add("rescue")
    elif site in FILM_METADATA_SITES and site != SiteName.LOCAL_NFO:
        tags.add("film")
    cls = registry.get(site)
    if site == SiteName.OFFICIAL or (cls is not None and cls.profile().number_prefixes):
        tags.add("maker")
    if site in ACTOR_PROFILE_SITES:
        tags.add("actor_profile")
    if site in ACTOR_IMAGE_SITES:
        tags.add("actor_image")
    for routes in (_DEFAULT_CONTENT_ROUTES, _DEFAULT_RESCUE_ROUTES):
        tags.update(str(ct) for ct, sites in routes.items() if site in sites)
    tags.update(str(t) for t in _SITE_TAG_SUPPLEMENT.get(site, ()))
    return [t for t in SITE_TAG_ORDER if t in tags]


def site_tags() -> dict[str, list[str]]:
    """全部站点的分类标签 (``x-key-tags``), 键 = 站名."""
    return {str(site): _site_tags(site) for site in SiteName}


def _site_config_schema_extra() -> dict[str, Any]:
    """``site_config`` 的 schema 扩展: 键固定, 带分类标签与标签分组 (界面按它筛选站点)."""
    return {
        "x-frozen-keys": True,
        "x-key-tags": site_tags(),
        # 列表而不是对象: 生成 schema 时对象的键会被排序, 组的先后要靠列表保住.
        "x-key-tag-groups": [{"group": g, "tags": list(ts)} for g, ts in SITE_TAG_GROUPS.items()],
    }


_PG_IDENT = r"^[A-Za-z_][A-Za-z0-9_]*$"
"""库名 / 角色名只许这种标识符: 这些值会进 psql 的命令行与 SQL (``-d`` 遇到 ``=`` 会被当成连接串展开)."""


class R18Config(SettingsModel):
    """放 Hot: 修改 dsn 经 AppRuntime.apply_rebuild() 重建只读引擎. 未配置 dsn 时整个数据源禁用.
    定时导入不在此节, 须经 Schedule API 创建 r18_import.
    """

    dsn: str | None = Field(default=None, json_schema_extra={"x-secret": "dsn"})
    """超级用户连接串, 须具备 CREATEDB/CREATEROLE. 为空 = 禁用 r18 (爬虫返回 None, 导入任务报错跳过)."""

    db_name: str = Field(default="r18dev", pattern=_PG_IDENT, max_length=63)
    """导入先灌临时库, 校验通过后原子换名为此名."""

    read_user: str = Field(
        default="r18dev_readonly", pattern=_PG_IDENT, max_length=63, json_schema_extra=_apply(ApplyTiming.NEXT_IMPORT)
    )
    """运行时查询使用的只读角色; 导入器自动创建并授权. (fork) 下一次拿到远端信息的检查或导入时写入数据库."""

    read_password: str = Field(
        default="r18dev_readonly",
        json_schema_extra={"x-secret": True, "x-secret-bound-to": "dsn", **_apply(ApplyTiming.NEXT_IMPORT)},
    )
    """仅本机连接, 仍不应留默认值用于公网暴露的 PG. (fork) 下一次拿到远端信息的检查或导入时把它写进已存在的只读角色 (角色带超级用户 / 建角色 / 建库权限, 或就是 ``dsn`` 的登录用户时不改); 在那之前读库连接会失败."""

    read_timeout: int = Field(default=30, ge=1, le=600, json_schema_extra=_apply(ApplyTiming.NEXT_IMPORT))
    """只读角色 statement_timeout (秒). (fork) 下一次拿到远端信息的检查或导入时写入角色."""

    download_url: str | None = Field(default=None, json_schema_extra={"x-secret": "url"})
    """dump 归档下载地址. 为空 = 不自动导入: 库里没有外部导入记录时导入任务直接成功并跳过. (fork) 库由外部程序导入时也留空,
    导入任务改为核对那次导入 (见 ``external_check_hours``)."""

    external_check_hours: int = Field(default=24, ge=0, le=168)
    """(fork) 数据包地址为空时 (库由外部程序导入), 每隔这么多小时读一次库里的导入记录, 发现新导入就核对本库影片; 0 = 不查."""

    psql_path: str = "psql"
    """导入 dump 经由子进程 ``psql -f``; 容器须带 postgresql-client."""

    # (fork) 每周更新: 以下各项的默认值是 12-31 调研方案第 6 节第 9 题的推荐, 都能在设置页改.
    auto_import: bool = False
    """(fork) 定时检查发现新数据包时自动导入. 关着 (默认) 只检查, 有新包在连接页提醒, 由用户手动导入 (清单 R-61 的默认做法)."""

    bucket_list_url: str = Field(
        default="https://r18dotdev.s3.eu-west-1.wasabisys.com/?list-type=2&prefix=dumps/",
        json_schema_extra={"x-secret": "url"},
    )
    """(fork) 数据包地址取不到 (入口被质询 / 连不上) 时退到这个存储桶目录, 取日期最新的一份. 为空 = 不退."""

    keep_previous: bool = True
    """(fork) 换库时把旧库改名为 ``<库名>_prev`` 留一版 (再旧的删掉), 可用「退回上一版」任务换回. 多占一份库的磁盘."""

    max_row_drop_pct: float = Field(default=1.0, ge=0.0, le=100.0)
    """(fork) 新包的影片行数比现在的库少超过这个百分比就拒绝换库."""

    max_lost_hits: int = Field(default=0, ge=0, le=100000)
    """(fork) 现在的库能查到、新包里查不到的本库影片超过这个数就拒绝换库 (清单列在任务结果里)."""

    connect_timeout: int = Field(default=5, ge=1, le=120)
    """(fork) 读库建连超时 (秒). 超时算「没取到」, 不算「没有」."""

    swap_retries: int = Field(default=2, ge=0, le=10)
    """(fork) 读库连接被断开 (换库那一刻) 时重试的次数."""

    breaker_failures: int = Field(default=3, ge=1, le=100)
    """(fork) 连续这么多次连不上就暂停读库."""

    breaker_pause_minutes: int = Field(default=10, ge=1, le=1440)
    """(fork) 连不上后暂停读库的分钟数; 暂停期间查询直接记「没取到」, 不再等超时."""

    late_retry_hours: int = Field(default=6, ge=1, le=72)
    """(fork) 该出新包 (远端最新一份已超过 ``late_after_hours``) 却还没出时, 隔这么多小时再查一次."""

    late_retry_max: int = Field(default=2, ge=0, le=10)
    """(fork) 远端还没出新包时最多再查几次."""

    stale_days: int = Field(default=14, ge=7, le=365)
    """(fork) 库里这一版的数据包日期比现在早这么多天 (连续两周没更新成功) 就在连接页标红."""

    late_after_hours: int = Field(default=174, ge=24, le=720)
    """(fork) r18.dev 每周出一份; 远端最新一份比这么多小时还老 (默认 7 天 6 小时) = 远端还没更新."""

    compare_concurrency: int = Field(default=8, ge=1, le=32)
    """(fork) 换库前比对本库影片时同时查几部. 新旧两个库各开这么多连接, 设大了要留意 PG 的连接上限 (默认 100)."""

    other_instance_days: int = Field(default=30, ge=1, le=365)
    """(fork) 另一个实例在这么多天内导入过这份库, 且本实例也开着定时导入时, 在连接页提醒."""

    stale_temp_hours: int = Field(default=12, ge=1, le=720)
    """(fork) 导入开头清掉超过这么多小时没动过的残留临时目录 (进程被强杀时留下的)."""

    affected_keep: int = Field(default=12, ge=1, le=1000)
    """(fork) ``r18_affected/`` 下的本库影片清单保留最近几份."""

    @property
    def enabled(self) -> bool:
        return bool(self.dsn)

    def admin_url(self, database: str | None = None, *, async_mode: bool = True) -> str:
        """复用 dsn 的 host/port/凭据, 只替换目标库. ``database=None`` 时连 dsn 自带库或 postgres."""
        if not self.dsn:
            raise ValueError("r18.dsn 未配置")
        url = make_url(self.dsn)
        if not async_mode:
            url = url.set(drivername="postgresql")
        elif "+" not in url.drivername:
            url = url.set(drivername="postgresql+asyncpg")
        if database is not None:
            url = url.set(database=database)
        elif not url.database:
            url = url.set(database="postgres")
        return url.render_as_string(hide_password=False)

    def read_url(self, *, async_mode: bool = True, database: str | None = None) -> str:
        """指向已导入的 db_name; 运行时查询使用. (fork) ``database`` 给了就连那个库, 账号照旧."""
        if not self.dsn:
            raise ValueError("r18.dsn 未配置")
        drivername = "postgresql+asyncpg" if async_mode else "postgresql"
        return (
            make_url(self.dsn)
            .set(
                drivername=drivername,
                username=self.read_user,
                password=self.read_password,
                database=database or self.db_name,  # (fork)
            )
            .render_as_string(hide_password=False)
        )


DB_FILENAME = "amane.db"
"""主库文件名 (``ColdSettings.db_path`` 与按数据目录找主库的代码共用)."""


class ColdSettings(BaseSettings):
    """仅从环境变量加载; 运行时不可更改, 须重启才生效."""

    model_config = SettingsConfigDict(env_prefix="AMANE_", env_file=(".env.dev", ".env"), env_file_encoding="utf-8")

    data_dir: Path = Path("./data")

    log_dir: Path = Path("./logs")

    log_max_mb: int = Field(default=10, ge=1, le=10240)
    """app.log / request.log 单个文件的轮转大小 (AMANE_LOG_MAX_MB, MB)."""

    log_backups: int = Field(default=5, ge=0, le=1000)
    """app.log / request.log 保留的历史文件个数 (AMANE_LOG_BACKUPS); 超出的最早日志被丢弃."""

    safe_dirs: list[Path] | Literal["ALLOW_ALL"] | None = None
    """逗号分隔路径. 整值 ``ALLOW_ALL`` 关闭边界; 未设置时从 library 路径推导."""

    test_log: bool = False
    """AMANE_TEST_LOG=1 时启用随机日志发射器."""

    token: str | None = None
    """``off`` 显式关闭; 为空时自动生成并持久化到 data_dir/token."""

    image_token: str | None = None
    """``off`` 显式关闭; 为空时自动生成并持久化到 data_dir/image_token. 只用于资源端点."""

    trusted_origins: Annotated[list[str], NoDecode] = []
    """cookie 写请求缺少 Sec-Fetch-Site 时信任的来源 (AMANE_TRUSTED_ORIGINS, 逗号分隔).
    为空时信任开发默认 (:5173); 非空则替换开发默认."""

    cors_origins: Annotated[list[str], NoDecode] = []
    """token 关闭时允许的跨源来源 (AMANE_CORS_ORIGINS, 逗号分隔). 为空则不放开 CORS, 只服务同源页面."""

    supervised: bool = False
    """为真时挂载重启端点 (AMANE_SUPERVISED=1)."""

    ui_launch: bool = True
    """(fork, Q501) 允不允许本机拉起浏览器配对 (AMANE_UI_LAUNCH=off 关掉; 没有桌面的环境如 Docker 用)."""

    allowed_hosts: Annotated[list[str], NoDecode] = []
    """(fork, Q501) 访问地址里另外允许的主机名 (AMANE_ALLOWED_HOSTS, 逗号分隔), 与设置 ``access.allowed_hosts`` 合用."""

    update_url: str | None = None
    """覆盖 GitHub /releases/latest. 空 = 官方 API."""

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _parse_hosts(cls, v: object) -> object:
        if isinstance(v, str):
            v = v.split(",")
        if not isinstance(v, (list, tuple)):
            return [] if v is None else v
        return [_normalize_host(item) for item in v if str(item).strip()]

    @field_validator("trusted_origins", "cors_origins", mode="before")
    @classmethod
    def _parse_origins(cls, v: object) -> list[str]:
        """逗号分隔的 ``scheme://host[:port]``; 规范化后保存, 非法值拒绝启动."""
        if v is None:
            return []
        parts = v.split(",") if isinstance(v, str) else v
        if not isinstance(parts, (list, tuple)):
            raise ValueError(f"来源列表格式无效: {v!r}")
        origins: list[str] = []
        for item in parts:
            if not isinstance(item, str) or not item.strip():
                continue
            parsed = urlsplit(item.strip())
            if (
                parsed.scheme.lower() not in {"http", "https"}
                or not parsed.netloc
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"来源须形如 scheme://host[:port]: {item!r}")
            origins.append(f"{parsed.scheme.lower()}://{parsed.netloc.lower()}")
        return origins

    @field_validator("update_url", mode="before")
    @classmethod
    def _empty_update_url(cls, v: object) -> object:
        if v == "":
            return None
        return v

    @field_validator("safe_dirs", mode="before")
    @classmethod
    def _parse_safe_dirs(cls, v: object) -> list[Path] | Literal["ALLOW_ALL"] | None:
        """逗号分隔路径; 整段 ``ALLOW_ALL`` 为关闭边界的哨兵 (大小写敏感, 不可混在路径列表里)."""
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip()
            if stripped == SAFE_DIRS_ALLOW_ALL:
                return SAFE_DIRS_ALLOW_ALL
            parts = [p.strip() for p in v.split(",") if p.strip()]
            return [Path(p) for p in parts] if parts else None
        if isinstance(v, (list, tuple)):
            paths: list[Path] = []
            for item in v:
                if isinstance(item, Path):
                    paths.append(item)
                elif isinstance(item, str):
                    paths.append(Path(item))
                else:
                    raise ValueError(f"Invalid AMANE_SAFE_DIRS item: {item!r}")
            return paths
        raise ValueError(f"Invalid AMANE_SAFE_DIRS value: {v!r}")

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.toml"

    @property
    def db_path(self) -> Path:
        return self.data_dir / DB_FILENAME


_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})
"""curl 接受的代理协议; 地址必须带协议, 否则无法区分 http 与 socks."""


def _validate_proxy_url(value: str | None) -> str | None:
    """校验站点代理地址; 空白归一为未配置."""
    if value is None or not value.strip():
        return None
    parsed = urlsplit(value)
    if parsed.scheme not in _PROXY_SCHEMES or not parsed.hostname:
        raise ValueError(
            f"代理地址必须带协议, 形如 socks5://127.0.0.1:1080; 支持的协议: {', '.join(sorted(_PROXY_SCHEMES))}"
        )
    return value


def _normalize_host(raw: object) -> str:
    """``https://Example.COM:8443/path`` → ``example.com``; 无法得到主机名时抛 ``ValueError``."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("主机名不能为空")
    text = raw.strip()
    parsed = urlsplit(text if "://" in text or text.startswith("//") else f"//{text}")
    try:
        host = parsed.hostname
    except ValueError as exc:
        raise ValueError(f"无效的主机名: {raw}") from exc
    if not host or any(ch.isspace() for ch in host):
        raise ValueError(f"无效的主机名: {raw}")
    return host


def _backend_chain_schema(schema: dict[str, Any]) -> None:
    """有顺序的后端列表: 可选项不含 ``off`` (空列表即不使用浏览器)."""
    schema["items"] = {
        "type": "string",
        "enum": [str(b) for b in BrowserBackendName if b is not BrowserBackendName.OFF],
    }
    schema["x-ordered"] = True


_PROXY_PATH = "/network.proxy"
_SITE_PROXY_PATH = "/scraping.site_config.*.proxy"
"""请求经代理发出 (net/http.py 对 https 关了证书校验), 换一个代理就能截获站点 cookie 与 api_token: 这两个代理地址改了要确认."""
_SOLVER_URL_PATH = "/network.browser.solver_url"
"""站点 cookie 与代理凭据经 solver 渲染时会发往这个地址 (跨段的 ``x-secret-bound-to``)."""


class ProxyExit(SettingsModel):
    """(fork) 代理池里的一个出口; 站点在 ``proxy_exits`` 里按名字引用. 说明见 ``docs/dev/proxy-pool.md``."""

    url: str = Field(
        default="",
        description="代理地址 (带协议, 如 http://127.0.0.1:1082)",
        json_schema_extra={"x-secret": "url", "x-rebind-confirm": True},
    )
    region: Literal["jp", "other", "unknown"] = Field(
        default="unknown", description="出口所在地区: jp = 日本出口, other = 非日本出口; 站点可按地区挑选出口"
    )
    enabled: bool = Field(default=True, description="关闭后不进池 (站点里按名字引用它也不生效)")
    max_concurrency: int = Field(
        default=8, ge=1, le=64, description="这个出口上同时在途的请求上限 (全部站点合计), 防止一个出口被打满"
    )
    egress_group: str = Field(
        default="",
        max_length=32,
        description="出口分组: 公网 IP 相同的出口填同一个组名, 它们的限速与冷却合并计算; 留空 = 按代理地址 (协议、主机、端口) 归组",
    )

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("出口的代理地址不能为空")
        checked = _validate_proxy_url(v)
        assert checked is not None
        return checked


_ACCOUNT_SECRET_BOUND: list[Any] = [_SOLVER_URL_PATH, _PROXY_PATH, _SITE_PROXY_PATH, PROXY_EXITS_PATH]
"""(fork) 其他账号的凭据经账号自己的出口、全局代理或 solver 发出, 这些地址改了要重填 (与站点 cookie 相同, 少了只属于站点的 ``base_url``)."""


class SiteAccount(SettingsModel):
    """(fork) 账号站的另一个账号; 站点本身的 cookie / 登录 / 出口是主账号. 一次刮削绑定一个账号 (cookie、出口、限速、请求预算、
    登录熔断都按账号算), 见 ``net/site_accounts.py`` 与 ``docs/dev/proxy-pool.md``「多账号」."""

    enabled: bool = Field(default=True, description="关闭后这个账号不再分到刮削")
    exits: list[str] = Field(
        default_factory=lambda: ["direct"],
        max_length=1,
        json_schema_extra={"x-widget": "ProxyExitPicker", "x-single": True},
        description="这个账号固定用的出口 (只能选一个): 出口名、direct (直连)、global (全局代理). 一个账号对应一个 IP, 不要和主账号或别的账号选同一个",
    )
    cookie: dict[str, SecretText] = Field(
        default_factory=dict, json_schema_extra={"x-secret-bound-to": _ACCOUNT_SECRET_BOUND}
    )
    cookie_expires: dict[str, float] = Field(default_factory=dict, json_schema_extra={"x-hidden": True})
    login_username: str | None = Field(
        default=None,
        description="登录窗口自动填写的用户名; 不用于后台请求",
        json_schema_extra={"x-secret": True, "x-secret-bound-to": _ACCOUNT_SECRET_BOUND},
    )
    login_password: str | None = Field(
        default=None,
        description="登录窗口自动填写的密码; 不用于后台请求",
        json_schema_extra={"x-secret": True, "x-secret-bound-to": _ACCOUNT_SECRET_BOUND},
    )
    hourly_limit: int | None = Field(
        default=None, ge=0, le=100000, description="这个账号每小时最多发出的请求数; 留空 = 跟站点设置, 0 = 不限"
    )
    daily_limit: int | None = Field(
        default=None, ge=0, le=1000000, description="这个账号每天最多发出的请求数; 留空 = 跟站点设置, 0 = 不限"
    )

    @model_validator(mode="after")
    def _prune_cookie_expires(self) -> Self:
        stale = [name for name in self.cookie_expires if name not in self.cookie]
        for name in stale:
            del self.cookie_expires[name]
        return self


class SiteConfig(SettingsModel):
    base_url: str | None = Field(default=None, json_schema_extra={"x-secret": "url"})
    use_proxy: bool = Field(
        default=True,
        description="关闭则该站点的域名直连, 站点代理与全局代理都不使用; 对浏览器渲染后端无效 (本机浏览器直连, solver 用它自身的出口)",
    )
    """``False`` 表示该站点的域名直连: 站点代理与全局代理都不使用. 浏览器后端不受影响."""
    proxy: str | None = Field(
        default=None,
        description="该站点的专用代理, 留空使用全局代理; 对 patchright / camoufox / solver 渲染后端同样生效, 对 bsk 无效; 图片等资源下载用全局代理",
        # 代理凭据会写进 solver 的请求体: 改 solver 地址要确认
        json_schema_extra={"x-secret": "url", "x-secret-bound-to": _SOLVER_URL_PATH, "x-rebind-confirm": True},
    )
    """该站点的专用代理; 留空使用 ``network.proxy``. 浏览器渲染后端: patchright / camoufox 按来源 context 设置, solver 写入请求体与会话,
    bsk 驱动用户自己的浏览器, 不接受代理."""
    use_browser: BrowserMode = BrowserMode.AUTO
    """``auto`` 先直连, 首次命中 Cloudflare 挑战后该来源改用浏览器; 后端按 ``network.browser.backend`` 的顺序尝试."""
    browser_backend: list[BrowserBackendName] = Field(default_factory=list, json_schema_extra=_backend_chain_schema)
    """该网站的浏览器后端顺序; 仅在 ``network.browser.backend`` 为空时生效, 留空用内置默认顺序 solver → patchright → camoufox.
    要让该网站不用浏览器, 把 ``use_browser`` 设为 ``off``."""
    cookie: dict[str, SecretText] = Field(
        default_factory=dict,
        json_schema_extra={
            "x-secret-bound-to": ["base_url", _SOLVER_URL_PATH, _PROXY_PATH, _SITE_PROXY_PATH, PROXY_EXITS_PATH]
        },
    )
    """浏览器渲染时 cookie 会随请求发给 solver, 所以也绑定 ``network.browser.solver_url``."""
    cookie_expires: dict[str, float] = Field(default_factory=dict, json_schema_extra={"x-hidden": True})
    """``cookie`` 各项的过期时间 (unix 秒), 由「导入 Cookie」写入; 会话 cookie 与手工填写的没有记录. 过期的 cookie 不再发送."""

    @model_validator(mode="after")
    def _prune_cookie_expires(self) -> Self:
        """过期记录只保留仍在 ``cookie`` 里的键 (手工删改 cookie 后不留孤记录)."""
        stale = [name for name in self.cookie_expires if name not in self.cookie]
        for name in stale:
            del self.cookie_expires[name]
        return self

    @field_validator("proxy")
    @classmethod
    def _validate_proxy(cls, v: str | None) -> str | None:
        return _validate_proxy_url(v)

    @field_validator("use_browser", mode="before")
    @classmethod
    def _migrate_use_browser_bool(cls, v: object) -> object:
        """旧布尔值: true → always, false → off."""
        if v is True:
            return BrowserMode.ALWAYS
        if v is False:
            return BrowserMode.OFF
        return v

    @model_validator(mode="before")
    @classmethod
    def _migrate_single_browser_backend(cls, data: Any) -> Any:
        """旧单值: ``None`` → 空列表; ``off`` → 空列表并把 ``use_browser`` 设为 ``off``; 其余 → 只含它的列表."""
        if not isinstance(data, dict) or "browser_backend" not in data:
            return data
        old = data["browser_backend"]
        if old is not None and not isinstance(old, str):
            return data
        data = dict(data)
        if old is None:
            data["browser_backend"] = []
        elif old == BrowserBackendName.OFF:
            data["browser_backend"] = []
            data["use_browser"] = BrowserMode.OFF
        else:
            data["browser_backend"] = [old]
        return data

    @field_validator("browser_backend")
    @classmethod
    def _normalize_site_backends(cls, v: list[BrowserBackendName]) -> list[BrowserBackendName]:
        """去重并丢弃 ``off``; 不可用的引擎不拒绝, 运行期失败会切到下一个."""
        return [_require_browser_engine(b, strict=False) for b in dict.fromkeys(v) if b is not BrowserBackendName.OFF]

    api_token: str | None = Field(
        default=None,
        json_schema_extra={
            "x-secret": True,
            "x-secret-bound-to": ["base_url", _PROXY_PATH, _SITE_PROXY_PATH, PROXY_EXITS_PATH],
            "x-visible-keys": _SITES_WITH_API_TOKEN,
        },
    )
    api_user: str | None = Field(
        default=None,
        description="站点账号的用户名; 写入请求的 User-Agent (stash-box 站点规则要求)",
        json_schema_extra={
            "x-secret": True,
            "x-secret-bound-to": ["base_url", _PROXY_PATH, _SITE_PROXY_PATH, PROXY_EXITS_PATH],
            "x-visible-keys": _SITES_WITH_API_USER,
        },
    )
    """(fork) stash-box 来源 (javstash / stashdb) 的账号用户名; 缺它与缺 ``api_token`` 一样不发请求."""
    login_username: str | None = Field(
        default=None,
        description="登录窗口自动填写的用户名; 不用于后台请求",
        json_schema_extra={
            "x-secret": True,
            "x-secret-bound-to": ["base_url", _PROXY_PATH, _SITE_PROXY_PATH, PROXY_EXITS_PATH],
            "x-visible-keys": _SITES_WITH_LOGIN_FORM,
        },
    )
    login_password: str | None = Field(
        default=None,
        description="登录窗口自动填写的密码; 不用于后台请求",
        json_schema_extra={
            "x-secret": True,
            "x-secret-bound-to": ["base_url", _PROXY_PATH, _SITE_PROXY_PATH, PROXY_EXITS_PATH],
            "x-visible-keys": _SITES_WITH_LOGIN_FORM,
        },
    )
    official_routes: dict[str, Manufacturer] = Field(
        default_factory=dict, json_schema_extra={"x-visible-keys": [SiteName.OFFICIAL]}
    )
    """OfficialCrawler 的番号前缀→域名路由."""

    route_by_number: bool = Field(
        default=True,
        json_schema_extra={"x-visible-keys": _SITES_WITH_NUMBER_ROUTING},
        description="按番号前缀路由: 只有番号前缀落在内置前缀表或下方补充前缀内才查该专属站; 关闭则每部片都查",
    )
    """片商专属站 (``_SITES_WITH_NUMBER_ROUTING``) 的路由开关; ``False`` = 不限制 (旧行为). 内置表见 ``crawlers.number_prefix_data``."""

    fallback_route: bool = Field(
        default=True,
        json_schema_extra={"x-visible-keys": _SITES_WITH_NUMBER_ROUTING},
        description="兜底放行: 其它来源都没有结果时, 即使番号前缀不在前缀表内也再试一次该专属站 (结果须核对番号, 并记为待审)",
    )
    """片商专属站的兜底开关; 前缀表是离线导出的, 新厂牌不在表内时靠它不漏刮. ``route_by_number`` 为 ``False`` 时无意义."""

    extra_number_prefixes: list[str] = Field(
        default_factory=list,
        json_schema_extra={"x-visible-keys": _SITES_WITH_NUMBER_ROUTING},
        description="补充前缀, 并入内置前缀表: 厂牌字母前缀 (如 ABW, 忽略大小写与开头数字段); 以 re: 开头的项按正则匹配整个番号",
    )

    @field_validator("extra_number_prefixes")
    @classmethod
    def _normalize_extra_prefixes(cls, v: list[str]) -> list[str]:
        """去空白与空项并去重; ``re:`` 项必须是合法正则."""
        out: list[str] = []
        for item in v:
            text = item.strip()
            if not text or text in out:
                continue
            if text.startswith("re:"):
                try:
                    re.compile(text[3:])
                except re.error as exc:
                    msg = f"extra_number_prefixes 的正则非法 {text!r}: {exc}"
                    raise ValueError(msg) from exc
            out.append(text)
        return out

    rate_limit: float | None = Field(default=2, ge=0.01, le=100)
    """req/s (频率, 不是间隔: 0.25 即每 4 秒一次). 全局 network.rate_limits 有此站点域名时全局优先."""

    jitter_seconds: float = Field(
        default=0,
        ge=0,
        le=600,
        description="相邻两次请求的间隔在基础间隔 (1 / 限速) 之上再加 0 到这个数之间的随机秒数, 让节奏不呈固定节拍; 0 = 不加",
    )
    """每次请求的间隔 = ``1 / rate_limit`` + ``[0, jitter_seconds]`` 内的均匀随机数 (拟人节奏). 只对该站点自己的限速有效."""

    hourly_limit: int | None = Field(
        default=None,
        ge=0,
        le=100000,
        description="该站点每小时最多发出的请求数 (滚动 60 分钟); 0 / 留空 = 不限 (javdb / javlibrary 留空为站点默认). 超出后该站这次刮削被跳过, 不算失败也不熔断",
    )
    daily_limit: int | None = Field(
        default=None,
        ge=0,
        le=1000000,
        description="该站点每天最多发出的请求数 (滚动 24 小时); 0 / 留空 = 不限 (javdb / javlibrary 留空为站点默认). 超出后该站这次刮削被跳过, 不算失败也不熔断",
    )
    """请求预算按站计数, 跨重启保留 (数据目录下的 ``site_state.json``), 只数真正发出的请求 (重试、换指纹重发各算一次)."""

    on_demand: bool = Field(
        default=False,
        description="按需抓取: 该站不在每部片的主流程里请求, 改为第三段: 只有权威来源没有结果、简介 / 竖版封面 / 缩略图 / 剧照 / 非男优演员有一项为空、或身份核对存疑 (disputed / held) 时才请求",
    )
    """开启后该站从路由的第一、二段挪到第三段 (复用兜底来源的触发、身份互证与只补空字段, 见 ``aggregate.rescue``). 评分单独不触发."""

    on_demand_late: bool = Field(
        default=False,
        json_schema_extra={
            "x-visible-when": {"field": "on_demand", "in": ["true"]}
        },  # 前端按 String(值) 比较, 布尔是 "true"
        description="按需抓取站放到第三段的第二轮: 先请求别的按需站 / 兜底来源, 它们已把触发原因要补的字段补上就不再请求本站; 身份核对存疑或旧快照复查时照常请求. 只在开启「按需抓取」时有效 (javdb 默认开)",
    )
    """(fork) 见 ``aggregate/on_demand_gate.py``: 请求配额紧的站 (javdb) 放到第二轮, 少耗配额; 代价是需要它的片要先等第一轮."""

    merge_variant_stills: bool = Field(  # (fork) 上游 PR #921 同名设置
        default=False,
        json_schema_extra={"x-visible-keys": _SITES_WITH_VARIANT_STILLS},
        description="合并同番号分卷 (正片编号加一个字母, 如 1sgki00013a) 的封面与剧照: 正片页只放一部分剧照时能补全; 每个分卷多一次请求",
    )
    """(fork) 见 ``crawlers/sites/dmm_variant_stills.py``. 按文件片长换成某一卷时不合并别的卷."""

    search_miss_cid_probes: int = Field(  # (fork)
        default=2,
        ge=1,
        le=10,
        json_schema_extra={"x-visible-keys": _SITES_WITH_MONO_PROBES},
        description="检索查不到时按系列清单与 r18 镜像给的 DVD 商品编号直接打开详情页: 没有文件片长时最多试几个 (有文件片长时候选全部打开, 按片长挑)",
    )
    """(fork) 见 ``DmmCrawler._mirror_mono_fallback``."""

    max_concurrency: int | None = Field(
        default=None,
        ge=0,
        le=64,
        description="该站点同时在途的请求上限; 0 = 明确不限, 留空 = 站点默认 (多数站不限, javdb 为 1). 与限速独立: 限速管相邻请求开始的间隔, 它管同时在途的个数",
    )

    languages: list[str] = Field(
        default_factory=lambda: list(WIKI_LANGUAGES),
        json_schema_extra=_languages_schema,
        description="词条语言优先级, 依序取第一个有正文的词条",
    )
    """座位对全部来源通用 (名称不绑定维基), 当前取值集合来自维基支持的词条版本.

    只决定取哪一版维基词条正文, 不减少 Wikidata 的检索语言; 留空则回退默认优先级; 由 WikipediaActorCrawler 与 (fork) TmdbActorCrawler 读取.
    """

    @field_validator("languages")
    @classmethod
    def _supported_languages(cls, v: list[str], info: ValidationInfo) -> list[str]:
        languages = list(dict.fromkeys(v))
        if not languages:
            msg = f"{info.field_name} 至少要保留一种语言"
            raise ValueError(msg)
        unsupported = [lang for lang in languages if lang not in WIKI_LANGUAGES]
        if unsupported:
            msg = f"{info.field_name} 不支持 {', '.join(unsupported)}; 可选: {', '.join(WIKI_LANGUAGES)}"
            raise ValueError(msg)
        return languages

    # (fork) 代理池: 以下四项见 ``net/proxy_pool.py`` 与 ``docs/dev/proxy-pool.md`` (放在类末尾, 减少与上游新增字段的冲突)
    proxy_exits: list[str] = Field(
        default_factory=list,
        json_schema_extra={"x-widget": "ProxyExitPicker", "x-single-keys": [str(s) for s in SITES_WITHOUT_EXIT_SCOPE]},
        description="该站点直连 HTTP 请求用的出口 (有序): 出口名、direct (直连)、global (全局代理)、@pool (池里全部可用出口). 留空 = 沿用「使用代理 / 专用代理」, 无账号站另看「默认出口」. 填了之后「使用代理 / 专用代理」对直连 HTTP 不再生效; 浏览器渲染与 solver 不走出口池. javdb / javlibrary / javstash / stashdb 一个账号固定一个出口, 只能选一个",
    )
    rate_limit_scope: Literal["site", "exit"] = Field(
        default="exit",
        json_schema_extra={"x-visible-keys": SITES_WITH_SCOPE_CHOICE, "x-visible-when": SCOPE_VISIBLE_WHEN},
        description="限速按谁算: site = 整站共用一个限速; exit = 每个出口 (公网 IP) 各按站点限速算一份. 只在配了出口时有效; 账号站、要过盾的站、配了 cookie 或 API 密钥的站固定整站一份",
    )
    sticky_exit: bool = Field(
        default=True,
        json_schema_extra={"x-visible-keys": SITES_WITH_EXIT_SCOPE, "x-visible-when": EXIT_VISIBLE_WHEN},
        description="粘性出口: 同一站点始终走同一个出口 (登录态、会话、按 IP 限速的站点要开), 只在该出口连不上时才换, 429 只冷却不换出口. 关闭则每次请求选最空闲的出口, 被限速 (429) 时立即换下一个. javdb / javlibrary 固定粘性",
    )
    exit_region: Literal["any", "jp", "non_jp"] = Field(
        default="any",
        json_schema_extra={"x-visible-when": EXIT_VISIBLE_WHEN},
        description="只用这个地区的出口 (any 不限; jp 只用日本出口; non_jp 只用非日本出口). 直连与全局代理地区未知, 选了 jp / non_jp 就不参与",
    )
    accounts: dict[str, SiteAccount] = Field(
        default_factory=dict,
        json_schema_extra={"x-visible-keys": SITES_WITH_ACCOUNTS, "x-hidden": True},  # 在「账号与密钥」页改
        description="(fork) 这个站的其他账号, 键是账号名 (小写字母、数字、_、-). 站点本身的 Cookie / 登录 / 出口是主账号; 每次刮削选一个空闲的账号, 整次刮削用它的 Cookie、出口和限速",
    )

    @field_validator("accounts")
    @classmethod
    def _validate_account_names(cls, value: dict[str, SiteAccount]) -> dict[str, SiteAccount]:
        return validate_account_names(value)


_SITE_CONFIG_DEFAULTS: dict[SiteName, dict[str, Any]] = {
    # seesaawiki.jp 对抓取很敏感. (fork) 实际发出间隔由主机门定: 每个 IP 5 秒.
    SiteName.SOUGOUWIKI: {"rate_limit": 0.33},
    # (fork) xslist 默认后端只有过盾服务 (solver, 与 javlibrary 连同一个服务), 连不上服务时同 javlibrary 走角落小窗.
    # 同时一个请求、约每 3 秒一次 (用户 12-27 定).
    # (fork, Q391) waap 现行值 (与类默认相同); 没有站点、账号或 IP 限速的依据要降 (未核实), 用户 12-31 定保持.
    SiteName.WAAP: {"rate_limit": 2.0},
    SiteName.XSLIST: {"rate_limit": 0.34, "max_concurrency": 1, "browser_backend": [BrowserBackendName.SOLVER]},
    # 网页存档直连 (不走日本出口) 且每 4 秒一次 (``archive.org`` 对批量访问敏感).
    # (fork) 代理池里有可用出口时改走池, 每个出口 (公网 IP) 各按 0.25 req/s 算一份 (见 ``config/proxy_exits.py::SITE_FIELD_FILL_MISSING``); 池为空则仍直连.
    SiteName.WAYBACK_DMM: {
        "use_proxy": False,
        "rate_limit": 0.25,
        "proxy_exits": ["direct", "@pool"],
        "rate_limit_scope": "exit",
    },
    SiteName.WAYBACK_MGSTAGE: {
        "use_proxy": False,
        "rate_limit": 0.25,
        "proxy_exits": ["direct", "@pool"],
        "rate_limit_scope": "exit",
    },
    SiteName.WAYBACK_OFFICIAL: {
        "use_proxy": False,
        "rate_limit": 0.25,
        "proxy_exits": ["direct", "@pool"],
        "rate_limit_scope": "exit",
    },
    # 兜底来源 wiki 类: AV-wiki 直连可达, 素人系総合 wiki 的作品查询 (1081 出口被站方按 IP 403) 直连, 各约每 5 秒一次;
    # みんなのAV 作品页每 6 秒一次 (与演员资料来源合计由主机门保证).
    SiteName.AVWIKI: {"use_proxy": False, "rate_limit": 0.2},
    SiteName.SOUGOUWIKI_FILM: {"use_proxy": False, "rate_limit": 0.2},
    SiteName.MINNANO_FILM: {"rate_limit": 1 / 6},
    # (fork) javdatabase 直连可达 (无挑战页), 约每 5 秒一次 (与演员来源共用主机门).
    SiteName.JAVDATABASE: {"use_proxy": False, "rate_limit": 0.2},
    # (fork) av_league 无质询、无年龄确认; 一位演员 2 次请求 (搜索 + 演员页).
    # (fork) av-league 搜索短时间请求太密会被站点封 IP (直连第一次请求就 429, 正文是站点自己的「ページを表示できません」页, 12-18): 与 javdb 一样慢
    # (约每 10 到 30 秒一次、同时 1 个), 走日本出口 (use_proxy; 站点或默认出口有配置时按出口算限速桶).
    SiteName.AV_LEAGUE: {"use_proxy": True, "rate_limit": 0.1, "jitter_seconds": 20, "max_concurrency": 1},
    # (fork) wikidata 公开 API 直连可达, 礼貌限速约每秒一次 (主机门也限相邻请求 >= 1 秒); 一位演员最多 2 次请求, 只在已知编号时才发.
    SiteName.WIKIDATA: {"use_proxy": False, "rate_limit": 1.0},
    # (fork) TMDB 官方接口直连可达, 站方上限约每秒 40 次; 一位演员 1 到 5 次 (按编号 1 次, 按名字搜 1 次加逐个核对).
    SiteName.TMDB: {"use_proxy": False, "rate_limit": 4.0},
    # (fork) avwiki_perfect 直连可达 (seesaawiki.jp, 与 sougouwiki 两个来源共用主机门, 每个 IP 最小间隔 5 秒).
    SiteName.AVWIKI_PERFECT: {"use_proxy": False, "rate_limit": 0.2},
    # (fork) javtrailers 直连可达 (Cloudflare 代理, 无挑战页), 约每 5 秒一次.
    SiteName.JAVTRAILERS: {"use_proxy": False, "rate_limit": 0.2},
    # (fork) surugaya 要日本出口 (直连是 Cloudflare 质询): 不设 use_proxy / proxy, 与 dmm / mgstage 一样走全局代理, 用户在站点设置里填日本 HTTP 代理; 约每 6 秒一次.
    SiteName.SURUGAYA: {"rate_limit": 1 / 6},
    # (fork) jav321 只当兜底 (第三段, 缺简介或缺演员时才请求), 约每 5 秒一次; 一部片 2 次请求 (检索表单 + 详情页).
    SiteName.JAV321: {"rate_limit": 0.2},
    # (fork) jptt 直连可达 (无质询、无年龄确认、不用登录), 只在封面都没下到时请求, 一部片 1 次请求, 约每 5 秒一次.
    SiteName.JPTT: {"use_proxy": False, "rate_limit": 0.2},
    # (fork) avwikidb 只经过盾服务取页, 走直连 (clearance 绑定过盾服务的出口); 3 秒一次、同时 1 个是用户定的取值, 站点层限速没核实.
    SiteName.AVWIKIDB: {"use_proxy": False, "rate_limit": 1 / 3, "max_concurrency": 1},
    # (fork) sod_select 要日本出口 (2026-12-18 实测走 127.0.0.1:1082 日本出口返回 200): 不设 use_proxy / proxy, 与 dmm / surugaya 一样走全局代理; 站点配了出口列表时只用日本出口; 约每 5 秒一次 (详情页逐个核对品番, 先按片名搜, 搜不到退回番号, 一部片最多 10 次请求).
    SiteName.SOD_SELECT: {"rate_limit": 0.2, "exit_region": "jp"},
    # (fork) HMV 来源: HMV 是零售站, 覆盖低、只当最低优先级的兜底 (用户 12-15 定): 默认按需抓取 (第三段, 前面的来源缺字段才请求, 不是每部都请求), 每 2 秒一次.
    SiteName.HMV: {"rate_limit": 0.5, "on_demand": True},
    # (fork) fc2ppvdb 来源改指 fc2cmadb.com (``crawlers/sites/fc2cmadb.py``): 按正常浏览节奏, 约每 5 秒一次.
    SiteName.FC2PPVDB: {"rate_limit": 0.2},
    # javdb 会把「浏览速度远超正常用户」的账号临时停用 24 小时 (2026-12-12 实例: 约 7 分钟 190 次请求): 拟人节奏 (基础间隔 10 秒 + 0 到 20 秒随机, 即 10 到 30 秒),
    # 同时只发 1 个请求, 再加按小时的请求预算 (每天不设上限); 并且不是每部片都要抓, 默认按需 (第三段).
    SiteName.JAVDB: {
        "rate_limit": 0.1,
        "jitter_seconds": 20,
        "max_concurrency": 1,
        "hourly_limit": 240,
        "daily_limit": 0,  # 用户 2026-12-17 要求不设每天上限
        "on_demand": True,
        "on_demand_late": True,  # (fork) 第二轮才请求, 先看别的来源补没补上
    },
    # javlibrary 同样是登录账号 (userid / session cookie), 同样可能被停用.
    # (fork) stash-box 站点规则: 每分钟不超过 60 次; 取 40 次 / 分钟 (约每 1.5 秒一次), 同时只发 1 个请求.
    SiteName.JAVSTASH: {"rate_limit": 40 / 60, "max_concurrency": 1},
    SiteName.STASHDB: {"rate_limit": 40 / 60, "max_concurrency": 1},
    # (fork, Q486) 站点层的读取间隔: 每次 5 到 7 秒 (用户 12-30: 「JavLibrary 的读取间隔就按照现行的来。」, 现行值即这两项).
    SiteName.JAVLIBRARY: {
        "rate_limit": 0.2,
        "jitter_seconds": 2,
        "max_concurrency": 1,
        "hourly_limit": 0,  # 用户 2026-12-18 要求取消每小时与每天上限
        "daily_limit": 0,
        "on_demand": True,
    },
    # (fork) javten 整站过盾取页, 连接方式与节奏照 javlibrary (用户 12-27); 不设站点代理 (过盾服务不在本机).
    # 节奏: 每次 5 到 7 秒, 同 javlibrary 现行值 (用户 12-30: 「JavLibrary 的读取间隔就按照现行的来。」).
    # 归属 (用户 12-30: 「如果要过盾或者是有账号的，那就是按照统一计算。」): javten 要过盾, 全部请求整站一份 (``enums.CLEARANCE_SITES``).
    # 依据分三层: 站点层照 javlibrary 定 (本站自己的限制没核实); 账号层不适用 (不登录); IP 层 Cloudflare 门槛没核实.
    SiteName.JAVTEN: {"rate_limit": 0.2, "jitter_seconds": 2, "max_concurrency": 1},
}
"""个别站点的默认站点配置, 其余站点用 ``SiteConfig`` 的默认值."""


def default_site_rate(site: SiteName) -> float:
    """(fork) 这个站点的默认限速 (req/s)."""
    return SiteConfig(**_SITE_CONFIG_DEFAULTS.get(site, {})).rate_limit or 0.0


_SITE_DEFAULTS_FILL_MISSING: frozenset[SiteName] = frozenset(
    {SiteName.JAVDB, SiteName.JAVLIBRARY, SiteName.HMV, SiteName.XSLIST, SiteName.JAVTEN, SiteName.AVWIKIDB}
)  # (fork) HMV 来源; xslist / avwikidb 只走过盾服务; javten 节奏同 javlibrary
"""已有设置条目缺某键时, 这些站点用 ``_SITE_CONFIG_DEFAULTS`` 补上, 而不是退回 ``SiteConfig`` 的类默认值.

保存时与类默认值相同的字段会被省略 (``exclude_defaults``), 所以「缺键」既可能是从没改过, 也可能是用户设成了旧默认值 (2.0);
两者无法区分. javdb 的旧默认 2.0 正是引发登录失效的值, 约定缺键一律按新默认, 想要别的值就明确填不同于站点默认的数
(布尔 ``on_demand`` 明写 ``false`` 即恢复每部都抓; 预算与并发写 ``0`` 即不限)."""


PREFERABLE_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.TITLE,
    MetadataField.TAGS,
    MetadataField.RUNTIME,
    MetadataField.DIRECTORS,
    MetadataField.SERIES,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
    MetadataField.PLOT,
)
"""可设首选来源的字段: 单源标量字段 (``aggregate.SCALAR_FIELDS``) 去掉演员与发行日期; 聚合包依赖本模块, 故清单写在这里, 由测试核对."""


class PlaceholderMinBytes(SettingsModel):
    """各类图片「疑似占位图」的大小下限 (字节), 0 为这一类不按大小判. 默认值依据开发库的大小分布 (封面 p1 130 KB、
    海报 p1 10.8 KB、剧照 p1 44 KB, 小于下限的全是占位图); 演员头像 (DMM 的正常头像就只有 3~6 KB) 与小样图不能按大小判.
    默认值只在实测校准过的图源上拒绝小图 (DMM 系 / up-timely / mgstage / prestige; 开发库 N 部有码, 封面几乎都来自 awsimgsrc);
    其他图源的小图照常采用, 只记进待审清单 (原因「未校准主机的小图」)."""

    cover: int = Field(default=20000, ge=0, description="封面")
    poster: int = Field(default=6000, ge=0, description="海报")
    fanart: int = Field(default=8000, ge=0, description="剧照")
    actor: int = Field(default=0, ge=0, description="演员头像 (正常头像本来就小, 默认不按大小判)")
    other: int = Field(default=0, ge=0, description="其他 (小样图等, 默认不按大小判)")


DEFAULT_TITLE_NOISE_PATTERNS: tuple[str, ...] = (
    r"[【\[]\s*圧倒的4K映像でヌク[!！]?\s*[】\]]",
    r"[（(]\s*BOD\s*[）)]",
    r"[【\[]\s*MGSだけのおまけ映像付き(?:\s*[+＋]\s*\d+分)?\s*[】\]]",
    r"[【\[（(]\s*[A-Za-z0-9\s・]{0,12}(?:独占配信|先行配信|配信限定|限定配信|期間限定配信|期間限定|特典映像付き|特典付き|おまけ映像付き|特典DVD付き)[A-Za-z0-9\s+＋]{0,6}[】\]）)]",
    r"[【\[]\s*(?:FANZA限定|激熱価格|コスパ最[強强])\s*[】\]]",
    # (fork) 下面几条都要求整段括号只写着标注本身, 括号里另有正文的 (【健康的な部活っ子限定】【特典付きの夜】) 不动
    r"[【\[［][^】\]］]{0,60}[（(]\s*(?:FANZA|DMM|MGS(?:動画)?)?\s*限定[!！]?\s*特典(?:映像|動画)?\s*[）)]\s*[】\]］]",
    r"[【\[［（(]\s*(?:4K|8K|VR|HD|FHD|UHD|ハイビジョン|フルハイビジョン|高画質)(?:\s*(?:版|映像|画質|対応|作品))?\s*[】\]］）)]",
    r"[【\[［（(]\s*(?:4K|8K|HD|AI|高画質)?\s*(?:リマスター|リマスタリング|復刻)(?:版|作品)?\s*[】\]］）)]",
    r"[【\[［（(]\s*(?:FANZA|DMM|MGS(?:動画)?|楽天|Amazon|アマゾン)?\s*(?:数量|初回|生産|枚数|完全|店舗|通販|期間)?\s*限定(?:版|盤|生産|販売)?\s*[!！]?\s*[】\]］）)]",
    r"[【\[［（(]\s*(?:FANZA|DMM|MGS(?:動画)?)?\s*(?:SP|DVD|Blu-?ray|豪華|限定|初回限定|数量限定)?\s*[!！]?\s*特典(?:映像|DVD|ディスク|動画)?(?:\s*[0-9０-９]+\s*分)?(?:\s*(?:付き|付|版|入り))?\s*[】\]］）)]",
    r"[【\[［]\s*(?:単体(?:作品)?|総集編|ベスト(?:版)?|ベスト\s*[・/／]\s*総集編|総集編\s*[・/／]\s*ベスト)\s*[】\]］]",
    r"[【\[［]\s*(?:AV\s*)?(?:引退(?:作品|記念作品|記念|作)?|ラスト作品|最終作品)\s*[!！]*\s*[】\]］]",
    r"[【\[［]\s*(?:専属第\s*[0-9０-９一二三四五六七八九十]+\s*弾|電撃復活|緊急AV化)\s*[!！]*\s*[】\]］]",
    r"[【\[［][^】\]］]{0,30}(?:セール|[0-9０-９]+\s*[%％]\s*(?:OFF|オフ)|キャンペーン|感謝祭)[^】\]］]{0,12}[】\]］]",
    r"[【\[［]\s*夏といえば水着[!！]?\s*SODstar全員ビキニ祭\s*[】\]］]",
    r"[【\[［]\s*専属女優スペシャル[!！]?\s*[】\]］]",
)
"""标题清洗词表的默认值: 来源站拼进标题的促销 / 配信 / 特典 / 规格 (4K 等) / 版本 / 发售状态 (引退作品等) / 活动名括号标记
(整段括号, 不碰正文). 说内容的括号 (【初撮り】【完全主観】【解禁】【前編】) 不在其列."""


class ScrapingConfig(SettingsModel):
    rescue_timeout_seconds: float = Field(
        default=180.0, ge=10, le=3600, description="第三段 (缺字段才请求的来源) 取回阶段限时多少秒, 不含排队"
    )  # (fork, Q576)

    rescue_queue_max_seconds: float = Field(
        default=1200.0, ge=0, le=86400, description="第三段排队时间最多顺延多少秒, 超过记为排队超时"
    )  # (fork, Q576)
    download_resources: list[DownloadableResource] = Field(
        default_factory=lambda: [r for r in DownloadableResource if r != DownloadableResource.trailer],
        description="刮削时自动下载到 Resource 目录的资源类型",
    )
    crop_poster: bool = True
    """仅有码与无码从封面自动裁切生成海报."""

    keep_existing_images: bool = Field(
        default=True,
        description="整理时库路径上已有的封面 / 海报 / 预告片 / 剧照不覆盖, 只补缺失的; 关闭时被替换的旧文件挪进库内 .amane_trash, 可在「旧图片回收站」还原",
    )

    series_near_min_chars: int = Field(  # (fork) 清单 E-21
        default=12,
        ge=1,
        le=200,
        description="判系列名是不是片名改了几个字: 系列名至少这么多字才比",
    )
    series_near_share: float = Field(  # (fork) 清单 E-21
        default=0.75,
        gt=0,
        le=1,
        description="判系列名是不是片名改了几个字: 系列名里这么大比例以上按顺序出现在某个片名里就算",
    )

    budget_retry_max_attempts: int = Field(
        default=5,
        ge=1,
        le=50,
        description="预算用完 / 过盾失败的站点缺口, 同一部片自动补抓最多排几次 (按站 + 番号记在库里, 重启不丢); 超过后不再自动补, 只在日志里提示, 可在补抓清单里手动点; 最近一次排补抓满 7 天后重新计数",
    )

    anon_wall_threshold: int = Field(
        default=3,
        ge=1,
        le=50,
        description="没配登录 Cookie 的站 (如 javdb 游客) 在搜索页连续撞到登录墙这么多次, 就暂停整站一段冷却时间 (见下一项); 中间有一次搜索页正常就重新数. 无码条目的详情页游客本来就是登录页, 不计入",
    )
    anon_wall_cooldown_minutes: int = Field(
        default=30,
        ge=1,
        le=1440,
        description="匿名登录墙暂停整站的冷却分钟数; 到期后放一个请求探测, 探测又撞墙立刻重新暂停, 取回正常页面则恢复",
    )

    trailer_keep_days: int = Field(
        default=3,
        ge=0,
        description="整理落盘后, 预告片的本机缓存文件保留多少天再删 (记录与下载网址保留, 之后需要时可重下); 0 为到期立即清",
    )
    trailer_offload_video_threshold: int = Field(
        default=10000,
        ge=0,
        description="库里的影片数 (只数盘上存在、未标为跳过的, 分段文件按影片计一次) 超过这个数时, 整理落盘后的预告片本机缓存不等天数、下次清理时直接删 (记录与下载网址保留)",
    )

    resource_recheck_hours: int = Field(
        default=24,
        ge=0,
        le=24 * 365 * 10,
        description="强制刷新的重刮 (不用缓存) 时, 已下载过的图片 (封面 / 海报 / 剧照) 距上次核对远端超过这么多小时才再发一次 HEAD (用缓存重刮不核对, 本地有同网址的完好图片就直接复用) 比对大小与 ETag / Last-Modified, 有变化才重下; 0 为每次都核对 (不是关闭); 要关掉核对就填一个很大的数, 如 87600 (10 年). 现有图片都还没核对过, 开启后第一次重刮会给每张已下载的图各发一次 HEAD. 预告片不核对 (网址相同即跳过)",
    )

    placeholder_min_bytes: PlaceholderMinBytes = Field(default_factory=PlaceholderMinBytes)
    """按图的类别给「疑似占位图」的大小下限: 下载到的图小于它时不采用 (首次不存, 重下不替换) 并进待审清单."""

    placeholder_min_ratio: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="同一网址重下时, 新文件小于旧文件的这个比例就判为疑似占位图 (不替换旧文件, 进待审清单); 0 为不按比例判",
    )

    extrafanart_archive_fallback: bool = Field(  # (fork) 下架片剧照存档兜底
        default=True,
        description="剧照下载时, 所有来源都没下到 (例如 DMM 下架后换成占位图) 就取 DMM 剧照在网页存档 (Wayback Machine) 里的原图副本: 站点列了几张就取几张, 每张两次存档请求 (间隔不小于 4 秒, 遇限速自动退避与冷却); 关闭则不请求存档",
    )

    minnano_film_page_reuse_days: int = Field(  # (fork) minnano 已抓过的演员页不再重抓
        default=30,
        ge=0,
        le=3650,
        description="作品兜底来源 minnano_film 找作品时, 库里已有这位演员的 minnano 演员页 (演员刮削时存下的页面原文, 或网址) 就不再搜索重抓: 留存页距取页不超过这么多天时直接用它判断这部片在不在她的作品列表里 (不在 = 不发请求, 在 = 只取作品页); 没有留存页只有网址时跳过搜索直接取演员页. 0 为关闭 (每部片都按演员名搜索)",
    )

    verify_cover: bool = True
    """有码与无码挑选封面时按宽高比检查是否为封套扫描图, 不是则换下一个来源, 都不是则不自动裁切海报."""

    poster_ratio: float = Field(default=0.7, ge=0.3, le=1.0)
    """海报裁剪宽高比 (w/h). 从封面右侧裁剪生成海报. 默认 0.7 (贴近常见 379x538 / 高清海报).
    (fork) 高清封面换图前比「正面是不是同一幅画」时, 正面也按这个比例从右侧取 (``media/duga_cover.same_front``)."""

    # (fork) 来源取舍的两个容差
    cover_ratio_tolerance: float = Field(default=0.03, ge=0.0, le=0.3)
    """封面的来源排在 DMM 前面时, 它的宽高比与 DMM 封面宽高比允许的相对差 (``|a/b - 1|``), 超出就退回下一个来源.
    DMM 没有可比的封面时与夹页标准范围比 (``media/cover_check.py``). 读不出尺寸的图不采用. 判定与留痕见 ``media/cover_ratio.py``;
    只对 ``verify_cover`` 开着且允许裁切海报的类型生效.
    (fork) 高清封面换图前认现用图是不是标准封套 (800x538) 也用这个容差 (``media/cover_orient.hd_first``), 这一项不看 ``verify_cover``."""

    poster_ratio_tolerance: float = Field(default=0.05, ge=0.0, le=0.3)
    """来源海报 (不是裁切出来的) 的宽高比相对 DMM 海报的允许差, 用法同 ``cover_ratio_tolerance``; 比封面宽一点, 因为海报尺寸小、取整误差大.
    DMM 的海报是小图 (高度低于 ``cover_ratio.MIN_REFERENCE_HEIGHT``) 时不作参照, 改与 ``poster_ratio`` 比."""

    stills_same_picture_distance: int = Field(default=10, ge=0, le=32)  # (fork) 版次不同的剧照组
    """版次与文件不同的剧照组与同版次的组比画面: 两张图感知哈希 (64 位) 的汉明距离不超过它算同一画面, 同一批画面就不让位.
    实测同一画面换尺寸不超过 3, AI 重制版与原版在 17 以上. 本机缓存里两组都有图才比, 见 ``media/still_choice.py``."""

    stills_compare_count: int = Field(default=3, ge=1, le=10)  # (fork)
    """上面的比对拿版次不同那组的前几张."""

    poster_crop_skip_ratio: float = Field(default=0.9, ge=0.5, le=1.0)
    """海报裁剪跳过阈值. 当 poster 候选高度已达 thumb 高度的此比例以上时, 视为候选够用, 不再从 thumb 裁剪
    (裁剪有错位风险, 非必要不做). 默认 0.9."""

    placeholder_auto: bool = True  # (fork) 占位图自动规则
    """占位图扫描 (``POST /api/placeholders/scan``) 时按数据自动校准图源、小图与同片别站的封面比对后自动裁决、同一网址被多个番号共用判占位
    (``media/placeholder_auto.py``). 关闭后扫描不再自动判; 已有的自动裁决用 ``POST /api/placeholders/auto-undo`` 撤销."""

    poster_min_height: int = Field(default=400, ge=0, le=2000)  # (fork) 海报小图下限
    """来源海报下载后高度低于它不当选, 继续找够高的候选, 都不够高且不能裁切时才用小图兜底 (任务日志 ``poster below min height``).
    同时: 管线入口丢掉 pics 图床的 ps, 封套宽高比上限放宽到 1.65 并认 4:3 封套 (``CoverKind.JACKET_PADDED``), 不允许自动裁切的类型在
    来源海报全是小图时从封套封面裁切 (``media/poster_pick.py``). 0 为关闭, 回到旧行为."""

    poster_prefer_hires: bool = True  # (fork) 海报高清优先
    """当选的来源海报高度不到 1000 时, 多试一张没试过的 DMM 高清图床 ps, 高度达 1.5 倍且是竖版正面、过得了宽高比取舍就换成它; 关闭回到旧行为."""

    jpeg_quality: int = Field(
        default=95, ge=50, le=100, json_schema_extra={"x-hidden": True, **_apply(ApplyTiming.NEW_ITEMS)}
    )

    content_routes: dict[ContentType, list[str]] = Field(
        default_factory=lambda: {ct: [str(site) for site in _DEFAULT_CONTENT_ROUTES.get(ct, [])] for ct in ContentType},
        json_schema_extra=kv(
            {
                "x-frozen-keys": True,
                **{f"v-{k}": v for k, v in site_list_value_schema(FILM_METADATA_SITES, ordered=True).items()},
            }
        ),
    )
    """该类型实际请求的站点 ⊆ 此表; field_priority 只在表内重排.

    表内顺序同时是取值顺序: 排在前面的先取. ``local_nfo`` (旧 NFO) 不是可信来源, 只作兜底: 放在哪里都会被排到最后, 不能排在任何网上来源之前.
    """

    content_routes_seen: dict[ContentType, list[str]] = Field(
        default_factory=lambda: {ct: [str(site) for site in _DEFAULT_CONTENT_ROUTES.get(ct, [])] for ct in ContentType},
        json_schema_extra=kv(
            {
                "x-frozen-keys": True,
                "x-hidden": True,
                **{f"v-{k}": v for k, v in site_list_value_schema(FILM_METADATA_SITES, ordered=True).items()},
            }
        ),
    )
    """用户已见过的默认影片来源 (内部记录, 界面不显示): ``content_routes`` 落盘后, 此后新增的默认站不在这里就自动并入路由,
    在这里而不在路由里的 (用户删过) 不加回. 见 ``_merge_new_content_route_defaults``."""

    preferred_sites: dict[ContentType, list[str]] = Field(
        default_factory=lambda: {
            ct: [str(site) for site in _DEFAULT_PREFERRED_SITES.get(ct, [])] for ct in ContentType
        },
        json_schema_extra=kv(
            {
                "x-frozen-keys": True,
                **{f"v-{k}": v for k, v in site_list_value_schema(FILM_METADATA_SITES, ordered=True).items()},
            }
        ),
    )
    """该类型的首选来源: 对 preferred_fields 里的字段, 与 content_routes 求交后排在 field_priority 之前, 不在路由中的站无效; 仍受 field_blacklist 剔除."""

    preferred_fields: list[MetadataField] = Field(
        # 简介与标签不在默认里: 用户定片商官网优先于 DMM (官网写得最全), 按 content_routes 的顺序取.
        default_factory=lambda: [
            MetadataField.TITLE,
            MetadataField.SERIES,
            MetadataField.DIRECTORS,
            MetadataField.STUDIO,
            MetadataField.PUBLISHER,
            MetadataField.RUNTIME,
        ],
        description="首选来源适用的字段",
        json_schema_extra=_field_choices_schema(PREFERABLE_FIELDS),
    )
    """只允许单源标量字段; 演员合并多源名单, 发行日期有实体日与配信日之分, 都不适用."""

    rescue_routes: dict[ContentType, list[str]] = Field(
        default_factory=lambda: {ct: [str(site) for site in _DEFAULT_RESCUE_ROUTES.get(ct, [])] for ct in ContentType},
        json_schema_extra=kv(
            {
                "x-frozen-keys": True,
                **{f"v-{k}": v for k, v in site_list_value_schema(FILM_METADATA_SITES, ordered=True).items()},
            }
        ),
    )
    """该类型的兜底来源 (第三段, 兜底来源只补空字段): 前两段缺关键字段时按此顺序请求. 不是 ``content_routes`` 的一部分,
    也不进字段链; ``field_priority`` 里写了这些站会被忽略, ``field_blacklist[字段]`` 里列了的站不能补该字段.
    路由里带 ``SourceTrait.RESCUE`` 的站 (插件声明) 也算兜底来源, 接在这份列表后面."""

    rescue_routes_seen: dict[ContentType, list[str]] = Field(
        default_factory=lambda: {ct: [str(site) for site in _DEFAULT_RESCUE_ROUTES.get(ct, [])] for ct in ContentType},
        json_schema_extra=kv(
            {
                "x-frozen-keys": True,
                "x-hidden": True,
                **{f"v-{k}": v for k, v in site_list_value_schema(FILM_METADATA_SITES, ordered=True).items()},
            }
        ),
    )
    """用户已见过的默认兜底站 (内部记录, 界面不显示): ``rescue_routes`` 落盘后, 此后新增的默认站不在这里就自动并入路由,
    在这里而不在路由里的 (用户删过) 不加回. 见 ``_merge_new_rescue_defaults``."""

    costar_supplement: bool = Field(
        default=True,
        description="演员名单不空时也核实漏掉的共演: 前两段有来源列了不在名单里的非男共演, 就请第三段的演员来源核实; "
        "至少两个独立来源 (站点组) 列了且身份对得上的直接补进名单, 只有一个来源或身份定不下的记待审. "
        "关闭后不再为共演请求第三段来源, 也不会补进名单; 前两段只有单个站点组列了的共演仍记待审, 不会无声消失",
    )
    """名单不空时补充漏掉的共演 (``aggregate/rescue.py::judge_costar``): 名单为空时仍按兜底第三段的老规则补. 关闭后只补空名单, 不请求兜底站核实共演 (单站列的共演仍记待审)."""

    costar_gap_narrow: bool = Field(  # (fork)
        default=True,
        description=(
            "只因「演员名单可能漏人」(共演缺口) 请求兜底来源时少走一次: 官方来源 (DMM、片商官网) 的名单与当前名单人数一致就不触发; "
            "触发后只问能给完整演员表的来源 (sougouwiki_film、avbase、avwiki、minnano_film 等), 按路由顺序每两个一批, "
            "两个独立来源名单一致就不再问后面的. 关闭后回到旧行为 (有缺口就请求全部能补演员的兜底来源)"
        ),
    )

    rescue_auto_retry: bool = Field(  # (fork)
        default=True,
        description=(
            "兜底来源 (第三段) 请求失败 (质询、403、超时、429、网络错; 查无此片不算) 的片, 在该站之后又取到一次结果 (判定为恢复) 时, "
            "自动排只补抓这个站的刮削 (不整理): 只补当时打算补的字段现在仍为空的片, 每站每次最多 rescue_retry_batch 部, "
            "每部片每站最多 rescue_retry_max 次. 因浏览器失败暂停 (没发请求) 记下的失败行, 在该站首次有答复 (暂停解除) 时也自动补抓. 缺必需项而还有来源没答复过的片也按它自动联网补查. 关闭后只能手动补抓或重刮"
        ),
    )
    online_backfill: bool = Field(  # (fork)
        default=False,
        description=(
            "开了会用登录账号 (JavDB、JavLibrary 等) 自动访问这些站. "
            "缺项 (含导演、系列、评分、预告片、厂牌、演员、剧照、简介) 而还有来源没问过的影片与演员, 低优先级自动补问: 只问没答复过的来源, "
            "不整理; 有请求预算的来源最多用掉一半, 正常任务排队时让位. 关闭后立即停止 (排着的也跳过), 缺项只按必需项补查"
        ),
    )
    avwiki_alt_slug: bool = Field(  # (fork)
        default=True,
        description=(
            "AV-wiki (av-wiki.net) 兜底来源按番号拼的作品页网址第一种写法 (/ipx-193/) 打不开时, 再试 FANZA 品番写法 (/ipx00193/); "
            "多一次请求, 页面品番核对不变. 关闭后只试第一种"
        ),
    )
    rescue_resolve_filled: bool = Field(  # (fork)
        default=True,
        description=(
            "兜底失败行自动结案: 想补的字段现在都已有值 (别的站补齐了) 的未解决行, 启动时与每次刮削写库后标成已解决 "
            "(resolved_by=filled_elsewhere; 只算共演以外的缺口). 关闭后不再自动结案; 已结案的用 "
            "POST /api/maintenance/rescue-filled/revert 恢复成未解决"
        ),
    )
    rescue_fault_threshold: int = Field(  # (fork)
        default=3,
        ge=1,
        le=1000,
        description="兜底来源连续失败几部片就判定该站故障; 故障后第一次取到结果算「恢复」, 触发自动补抓",
    )
    rescue_retry_max: int = Field(  # (fork)
        default=2,
        ge=0,
        le=20,
        description="每部片每个兜底站自动补抓的次数上限 (0 = 不自动补抓)",
    )
    rescue_retry_batch: int = Field(  # (fork)
        default=200,
        ge=1,
        le=5000,
        description="站点恢复后一次最多排多少部片的自动补抓 (其余留在站点缺口里, 下次恢复或手动补抓)",
    )

    field_priority: dict[MetadataField, list[str]] = Field(
        default_factory=dict,
        json_schema_extra=kv(
            {
                "v-default": [],
                **{f"v-{k}": v for k, v in site_list_value_schema(FILM_METADATA_SITES, ordered=True).items()},
            }
        ),
    )
    """只写需要提前尝试的站点. 与该类型 content_routes 求交后前置; 不在路由中的站无效."""

    field_blacklist: dict[MetadataField, list[str]] = Field(
        default_factory=dict,
        json_schema_extra=kv(
            {
                "v-default": [],
                **{f"v-{k}": v for k, v in site_list_value_schema(FILM_METADATA_SITES, ordered=False).items()},
            }
        ),
    )
    """该字段取值时跳过这些站点. 编译时从该字段链上剔除; 不在路由中的站无效."""

    title_noise_patterns: list[str] = Field(
        default_factory=lambda: list(DEFAULT_TITLE_NOISE_PATTERNS),
        description="标题清洗词表 (正则, 每行一条): 来源站拼进标题的促销 / 配信 / 特典 / 规格 / 版本 / 活动名标记 (如【圧倒的4K映像でヌク！】、（BOD）、【4K】、【数量限定】、【引退作品】) 在聚合入口整段去掉, 只去命中的部分; 清完为空的标题不动",
    )

    @field_validator("title_noise_patterns")
    @classmethod
    def _valid_title_noise_patterns(cls, v: list[str]) -> list[str]:
        for pattern in v:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"标题清洗词表里的正则不合法: {pattern!r} ({exc})") from exc
        return [p for p in v if p.strip()]

    field_language: dict[MetadataField, Language] = Field(
        default_factory=lambda: {f: Language.ZH_CN for f in MetadataField if f in LANG_METADATA_FIELD_SET},
        json_schema_extra={"x-frozen-keys": True},
    )

    site_config: dict[str, SiteConfig] = Field(
        default_factory=lambda: {str(site): SiteConfig(**_SITE_CONFIG_DEFAULTS.get(site, {})) for site in SiteName},
        json_schema_extra=_site_config_schema_extra(),
    )
    """含影片站与演员站."""

    javten_solver_only_kept: bool = Field(default=False, json_schema_extra={"x-hidden": True})  # (fork)
    """内部记录: 用户在 javten 改回默认连接方式之后自己选了「只用 solver」; 置位后加载时不再把它当旧默认去掉."""
    image_fallback_retry_days: int = Field(default=30, ge=1, le=3650)  # (fork)
    """坏图改下后面的候选: 同一组「坏的与没下过的网址」排过一次后, 隔这么多天还没换成就再排 (当时可能只是一时下不到)."""

    @field_validator("content_routes", mode="before")
    @classmethod
    def _complete_content_routes(cls, v: Any) -> Any:
        return _complete_frozen_dict(
            v, {ct: [str(site) for site in _DEFAULT_CONTENT_ROUTES.get(ct, [])] for ct in ContentType}
        )

    @field_validator("preferred_sites", mode="before")
    @classmethod
    def _complete_preferred_sites(cls, v: Any) -> Any:
        return _complete_frozen_dict(
            v, {ct: [str(site) for site in _DEFAULT_PREFERRED_SITES.get(ct, [])] for ct in ContentType}
        )

    @field_validator("rescue_routes", mode="before")
    @classmethod
    def _complete_rescue_routes(cls, v: Any) -> Any:
        return _complete_frozen_dict(
            v, {ct: [str(site) for site in _DEFAULT_RESCUE_ROUTES.get(ct, [])] for ct in ContentType}
        )

    @model_validator(mode="before")
    @classmethod
    def _merge_new_rescue_default_sites(cls, data: Any) -> Any:
        """旧配置落盘的 ``rescue_routes`` 并入新增的默认兜底站."""
        return _merge_new_rescue_defaults(data) if isinstance(data, dict) else data

    @field_validator("content_routes_seen", mode="before")
    @classmethod
    def _complete_content_routes_seen(cls, v: Any) -> Any:
        return _complete_frozen_dict(
            v, {ct: [str(site) for site in _DEFAULT_CONTENT_ROUTES.get(ct, [])] for ct in ContentType}
        )

    @field_validator("rescue_routes_seen", mode="before")
    @classmethod
    def _complete_rescue_routes_seen(cls, v: Any) -> Any:
        return _complete_frozen_dict(
            v, {ct: [str(site) for site in _DEFAULT_RESCUE_ROUTES.get(ct, [])] for ct in ContentType}
        )

    @field_validator("field_language", mode="before")
    @classmethod
    def _complete_field_language(cls, v: Any) -> Any:
        return _complete_frozen_dict(v, {f: Language.ZH_CN for f in MetadataField if f in LANG_METADATA_FIELD_SET})

    @field_validator("site_config", mode="before")
    @classmethod
    def _complete_site_config(cls, v: Any) -> Any:
        if isinstance(v, dict):
            v = {k: _fill_site_defaults(k, val) for k, val in v.items()}
        return _complete_frozen_dict(v, {str(site): dict(_SITE_CONFIG_DEFAULTS.get(site, {})) for site in SiteName})

    @model_validator(mode="after")
    def _account_sites_keep_site_scope(self) -> Self:
        check_account_sites_scope(self.site_config)  # (fork) 代理池
        return self

    @field_validator("field_priority")
    @classmethod
    def _film_field_priority(cls, v: dict[MetadataField, list[str]]) -> dict[MetadataField, list[str]]:
        return _validate_film_field_map(v, prefix="field_priority")

    @field_validator("field_blacklist")
    @classmethod
    def _film_field_blacklist(cls, v: dict[MetadataField, list[str]]) -> dict[MetadataField, list[str]]:
        return _validate_film_field_map(v, prefix="field_blacklist")

    @field_validator("content_routes")
    @classmethod
    def _film_content_routes(cls, v: dict[ContentType, list[str]]) -> dict[ContentType, list[str]]:
        allowed = frozenset(FILM_METADATA_SITES)
        out: dict[ContentType, list[str]] = {}
        for ct, sites in v.items():
            assert_sites_allowed(sites, allowed, field=f"content_routes.{ct}", allow_external=True)
            # (fork, 2026-12-19) 旧 NFO 只在网上完全没有值时兜底: 排到路由最后, 不能排在任何网上来源前面 (V15).
            out[ct] = [*(s for s in sites if s != LOCAL_NFO_SITE), *(s for s in sites if s == LOCAL_NFO_SITE)]
        return out

    @field_validator("preferred_fields")
    @classmethod
    def _preferable_fields(cls, v: list[MetadataField]) -> list[MetadataField]:
        out: list[MetadataField] = []
        for item in v:
            if item not in PREFERABLE_FIELDS:
                allowed = ", ".join(enum_text(f) for f in PREFERABLE_FIELDS)
                reason = (
                    "演员由多个来源合并"
                    if item is MetadataField.ACTORS
                    else "发行日期有自己的规则"
                    if item is MetadataField.RELEASE
                    else "不是单源标量字段"
                )
                raise ValueError(f"「{enum_text(item)}」不能设首选来源 ({reason}); 允许的字段: {allowed}")
            if item not in out:
                out.append(item)
        return out

    @field_validator("preferred_sites")
    @classmethod
    def _film_preferred_sites(cls, v: dict[ContentType, list[str]]) -> dict[ContentType, list[str]]:
        allowed = frozenset(FILM_METADATA_SITES)
        for ct, sites in v.items():
            if SiteName.LOCAL_NFO in sites:
                raise ValueError(f"preferred_sites.{ct}: 旧 NFO 不能作首选来源 (它与网上来源的先后由来源顺序决定)")
            assert_sites_allowed(sites, allowed, field=f"preferred_sites.{ct}", allow_external=True)
        return v

    @field_validator("rescue_routes")
    @classmethod
    def _film_rescue_routes(cls, v: dict[ContentType, list[str]]) -> dict[ContentType, list[str]]:
        allowed = frozenset(FILM_METADATA_SITES)
        for ct, sites in v.items():
            assert_sites_allowed(sites, allowed, field=f"rescue_routes.{ct}", allow_external=True)
        return v

    @model_validator(mode="before")
    @classmethod
    def _drop_removed_fields(cls, data: Any) -> Any:
        """丢弃已移除的 skip_existing / write_nfo / debug_capture."""
        if isinstance(data, dict):
            data.pop("skip_existing", None)
            data.pop("write_nfo", None)
            data.pop("debug_capture", None)
        return data

    @model_validator(mode="before")
    @classmethod
    def _migrate_download_flags(cls, data: Any) -> Any:
        """download_thumb / download_extrafanart → download_resources."""
        if not isinstance(data, dict):
            return data
        has_legacy = "download_thumb" in data or "download_extrafanart" in data
        thumb = data.pop("download_thumb", None)
        extra = data.pop("download_extrafanart", None)
        if "download_resources" in data or not has_legacy:
            return data
        resources: list[DownloadableResource] = []
        if thumb is None or thumb:
            resources.extend(
                (
                    DownloadableResource.thumb,
                    DownloadableResource.poster,
                    DownloadableResource.trailer,
                )
            )
        if extra is None or extra:
            resources.append(DownloadableResource.extrafanart)
        data["download_resources"] = resources
        return data

    @model_validator(mode="before")
    @classmethod
    def _migrate_priority(cls, data: Any) -> Any:
        """default_priority 折叠进 content_routes 顺序; 去掉空 field_priority / field_blacklist."""
        if not isinstance(data, dict):
            return data

        for key in ("field_priority", "field_blacklist"):
            mapping = data.get(key)
            if isinstance(mapping, dict):
                data[key] = {k: v for k, v in mapping.items() if v}

        default_priority = data.pop("default_priority", None)
        if default_priority is None:
            return data

        order = [_site_value(s) for s in default_priority]
        routes = data.get("content_routes")
        if not isinstance(routes, dict):
            routes = {ct: [str(s) for s in sites] for ct, sites in _DEFAULT_CONTENT_ROUTES.items()}

        data["content_routes"] = {ct: _reorder_route(eligible, order) for ct, eligible in routes.items()}
        return data


LOCAL_NFO_SITE = str(SiteName.LOCAL_NFO)
"""旧 NFO 的来源名 (只作兜底, 见 ``_film_content_routes``)."""


def _validate_film_field_map(v: dict[MetadataField, list[str]], *, prefix: str) -> dict[MetadataField, list[str]]:
    allowed = frozenset(FILM_METADATA_SITES)
    out: dict[MetadataField, list[str]] = {}
    for field, sites in v.items():
        if not sites:
            continue
        assert_sites_allowed(sites, allowed, field=f"{prefix}.{field}", allow_external=True)
        if prefix == "field_priority":
            # (fork, 2026-12-19) 旧 NFO 只作兜底, 不能被提前到任何网上来源之前.
            sites = [s for s in sites if s != LOCAL_NFO_SITE]
            if not sites:
                continue
        out[field] = sites
    return out


def _site_value(site: Any) -> str:
    return str(site)


def _fill_site_defaults(key: Any, value: Any) -> Any:
    """``_SITE_DEFAULTS_FILL_MISSING`` 里的站点: 用户条目缺的键用站点默认补上 (见该常量)."""
    site = _site_value(key)
    if isinstance(value, dict):  # (fork) 代理池: 只补个别字段
        value = fill_missing_site_fields(site, value, _SITE_CONFIG_DEFAULTS)
    if not isinstance(value, dict) or site not in {str(s) for s in _SITE_DEFAULTS_FILL_MISSING}:
        return value
    defaults = _SITE_CONFIG_DEFAULTS.get(SiteName(site), {})
    # 显式写 None 与缺键同义 (TOML 存不了 None): 都按站点默认; 想要「不限」并发写 0, 想要别的限速填具体数.
    return {**defaults, **{k: v for k, v in value.items() if not (k in defaults and v is None)}}


def _apply_site_default_omission(hot: HotSettings, data: dict[str, Any]) -> None:
    """写盘前: ``_SITE_DEFAULTS_FILL_MISSING`` 站点的站点默认键按「站点默认值」判断是否省略.

    ``exclude_defaults`` 是按类默认值省略的 (rate_limit 2.0 会被省掉), 而这些站点读回时缺键补的是站点默认值 (javdb 0.2),
    用户明确填的 2.0 就会变成 0.2. 这里改成: 等于站点默认才省略, 不等就明写 (包括恰好等于类默认值的 2.0).
    """
    sites = hot.scraping.site_config
    for site_name in _SITE_DEFAULTS_FILL_MISSING:
        site = str(site_name)
        cfg = sites.get(site)
        if cfg is None:
            continue
        defaults = _SITE_CONFIG_DEFAULTS.get(site_name, {})
        for key, default in defaults.items():
            value = getattr(cfg, key)
            if value == default:
                existing = ((data.get("scraping") or {}).get("site_config") or {}).get(site)
                if isinstance(existing, dict):
                    existing.pop(key, None)
            elif value is not None:
                scraping: dict[str, Any] = data.setdefault("scraping", {})
                scraping.setdefault("site_config", {}).setdefault(site, {})[key] = value


def _complete_frozen_dict(provided: Any, defaults: dict[str, Any]) -> Any:
    """保留已知 key 的用户值, 缺的用 defaults, 未知 key 丢弃."""
    if not isinstance(provided, dict):
        return provided
    overlay = {_site_value(k): val for k, val in provided.items() if _site_value(k) in defaults}
    return {k: overlay[k] if k in overlay else copy(v) for k, v in defaults.items()}


def _reorder_route(eligible: list[Any], order: list[str]) -> list[str]:
    """未出现在 order 里的保原序接上."""
    eligible_vals = [_site_value(s) for s in eligible]
    eligible_set = set(eligible_vals)
    ordered = [s for s in order if s in eligible_set]
    leftover = [s for s in eligible_vals if s not in set(ordered)]
    return ordered + leftover


class WatermarkConfig(SettingsModel):
    enabled: bool = False
    scale: float = Field(default=0.08, ge=0.03, le=0.25)
    """角标高度 = 图高 × scale."""

    corners: dict[WatermarkKind, WatermarkCorner] = Field(
        default_factory=lambda: dict.fromkeys(WatermarkKind, WatermarkCorner.TOP_LEFT),
        json_schema_extra={"x-frozen-keys": True},
    )
    """缺 key 补左上; 未知 key 丢弃."""

    targets: list[WatermarkTarget] = Field(default_factory=lambda: [WatermarkTarget.POSTER])
    """角标打在哪些图上; 默认只打海报, 封面 (thumb) 保持干净. 空列表等于不打任何图. 旧配置没有此项时取默认."""

    @field_validator("targets")
    @classmethod
    def _dedupe_targets(cls, value: list[WatermarkTarget]) -> list[WatermarkTarget]:
        return list(dict.fromkeys(value))

    @field_validator("corners", mode="before")
    @classmethod
    def _complete_corners(cls, v: Any) -> Any:
        return _complete_frozen_dict(v, dict.fromkeys(WatermarkKind, WatermarkCorner.TOP_LEFT))


def _require_browser_engine(
    backend: BrowserBackendName, *, bsk_path: str | None = None, strict: bool = True
) -> BrowserBackendName:
    """本地引擎不在当前分发时拒绝配置, 不等到启动浏览器才报 ModuleNotFoundError."""
    if backend is BrowserBackendName.BSK:
        # 来源级覆盖看不到全局 bsk_path, 只在这一层放行, 运行期再报.
        if not strict:
            return backend
        if resolve_bsk_path(bsk_path) is None:
            raise ValueError(
                "浏览器后端 bsk 不可用: 未找到 bsk CLI, 请安装 BrowserSkill 并连接浏览器扩展, 或改用 solver"
            )
        return backend
    module = {BrowserBackendName.PATCHRIGHT: "patchright", BrowserBackendName.CAMOUFOX: "camoufox"}.get(backend)
    if module is None:
        return backend
    try:
        importlib.import_module(module)
    except ImportError as exc:
        raise ValueError(f"浏览器后端 {backend} 不可用: 当前分发未包含 {module}, 请改用 solver") from exc
    return backend


_DEFAULT_CORNER_SITES: tuple[str, ...] = ("javlibrary", "javten", "xslist")
"""(fork) 默认归角落小窗管的来源; javten、xslist 连接方式同 javlibrary (用户 12-27、12-25)."""

_OLD_CORNER_SITES: tuple[str, ...] = ("javlibrary", "javten")
"""(fork) 加 xslist 之前的默认名单: 已保存的名单与它一字不差才补上 xslist."""


class CornerWindowConfig(SettingsModel):
    """(fork) 「角落小窗」: 站点的 Cloudflare 验证后台过不去 (无头浏览器、solver 都被识破) 时, 程序在屏幕角落临时开一个小浏览器窗口 (不抢焦点、不激活),
    让验证自己通过, 拿到过盾凭证后关窗, 之后同一来源用凭证直连取页. 配了 solver 时先让 solver 过盾, 只有连不上 solver (连接失败 / 超时) 才开窗;
    连得上但没过盾不开窗. 只在 Windows 上生效, 窗口用该站「登录窗口」的同一份浏览器资料.
    声明了 ``solver_only`` 的来源只在远端过盾服务过验证, 不用角落小窗, 列进 ``sites`` 也不开窗."""

    enabled: bool = True
    """总开关; 关闭后 ``sites`` 里的来源照旧走 solver / 本地引擎."""
    sites: list[str] = Field(default_factory=lambda: list(_DEFAULT_CORNER_SITES))
    """哪些来源用角落小窗过盾 (来源名, 如 javlibrary); 只走过盾服务的来源列了也不用."""
    anchor: CornerAnchor = CornerAnchor.BOTTOM_RIGHT
    """窗口贴主屏工作区的哪个角."""
    width: int = Field(default=680, ge=360, le=1600)
    """窗口宽度 (像素)."""
    height: int = Field(default=520, ge=300, le=1200)
    """窗口高度 (像素)."""
    timeout_seconds: int = Field(default=90, ge=20, le=600)
    """一次开窗过验证的总时限 (秒, 含启动浏览器); 超时关窗并记「corner_timeout」, 之后 2 分钟内不再开窗, 连续失败由「失败暂停」接手."""
    idle_minutes: int = Field(default=0, ge=0, le=240)
    """只在你离开电脑这么多分钟之后才开窗 (开窗的十几秒里窗口会出现在屏幕角落); 没到就推迟, 影片记进兜底站失败表稍后自动补抓. 0 = 不要求离开多久 (锁屏或全屏时仍然推迟)."""
    confirm: bool = True
    """开窗前先问我: 后台刮削要开窗时不直接开, 页面顶部横幅提示, 点横幅上的「打开验证窗口」才开; 期间该站的影片记进兜底站失败表, 过了验证后自动补抓.
    关闭 = 需要时直接开窗. 「测试登录」等你自己点的检查不受影响, 照常直接开窗."""

    sites_seen: list[str] = Field(
        default_factory=lambda: list(_DEFAULT_CORNER_SITES), json_schema_extra={"x-hidden": True}
    )
    """内部记录: 用户见过的默认来源. 已落盘的 ``sites`` 只并入没见过的默认来源, 用户删过的不加回."""

    @field_validator("sites")
    @classmethod
    def _normalize_sites(cls, v: list[str]) -> list[str]:
        return [name for name in dict.fromkeys(item.strip().lower() for item in v) if name]


class BrowserConfig(SettingsModel):
    backend: list[BrowserBackendName] = Field(default_factory=list, json_schema_extra=_backend_chain_schema)
    """按顺序尝试的渲染后端: 前一个失败 (超时、挑战未过、引擎出错) 换下一个.
    填了则所有网站按此顺序; 留空则按各网站自己的 ``browser_backend``, 网站也没设时按内置默认顺序 solver → patchright → camoufox.
    不用浏览器请把网站的 ``use_browser`` 设为 ``off``; ``/api/network/browser`` 的 ``selected`` 返回生效的全局顺序 (留空时即默认顺序)."""
    bsk_path: str | None = Field(
        default=None,
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "file"},
    )
    """``bsk`` CLI 的路径; 桌面壳的 PATH 不含登录 shell 条目, 留空时从 PATH 查找."""
    timeout: int = Field(default=60000, ge=5000, le=120000)
    """页面导航默认超时 (毫秒); 单次渲染可覆盖."""
    solver_url: str = Field(
        default="http://127.0.0.1:8191",
        pattern=r"^https?://.+",
        # 站点 cookie 与代理凭据会随渲染请求发到这里: 改地址时须确认 (见 config/secrets.py 的跨段绑定)
        json_schema_extra={"x-secret": "url", "x-rebind-confirm": True},
    )
    """FlareSolverr 兼容服务地址; 仅 ``solver`` 后端使用. 服务不允许暴露到公网."""
    solver_concurrency: int = Field(default=2, ge=1, le=16)
    """同时发给 solver 的页面请求数上限 (全站合计). 服务不支持会话时同一网站也并行; 支持会话时同一网站仍串行.
    改动后浏览器池重建, 已解决的会话随之丢弃."""
    solver_reuse_clearance: bool = True
    """solver 过盾成功后记下 cookie 与 UA, 同来源后续请求由本机直连 (同 UA、同族 TLS 指纹) 取页, 不再经 solver;
    遇到挑战或出错时丢弃并回退 solver. cf_clearance 绑定出口 IP, 须与 solver 同出口."""
    solver_reuse_proxy: str = Field(default="", json_schema_extra={"x-secret": "url"})
    """直连复用所用代理; 留空不走代理 (与 solver 同出口, 如 solver 与本程序在同一网络)."""

    challenge_reprobe_minutes: int = Field(default=10, ge=0, le=1440)
    """``use_browser=auto`` 的来源被质询挡住后改走浏览器 / solver 并记住 12 小时; 记住期间每隔这么多分钟放一个请求直连重试一次
    (solver 手里有可复用的 clearance 时不重试): 通了就回到直连, 又被拦则续记. 0 关闭 (一直记满 12 小时)."""

    failure_pause_threshold: int = Field(default=5, ge=0, le=100)  # (fork, Q229)
    """同一来源经浏览器 / solver 连续这么多次全部后端都没拿到可用页面后暂停该来源; 0 关闭."""
    corner_window: CornerWindowConfig = Field(default_factory=CornerWindowConfig)  # (fork)
    failure_pause_minutes: int = Field(default=30, ge=0, le=1440)  # (fork, Q229)
    """暂停多久 (分钟); 到期放一个请求试探, 通了解除, 又失败则时间翻倍 (最长见 ``failure_pause_max_minutes``). 暂停期间该来源的取页直接失败、不发请求, 影片记进兜底站失败表, 恢复后自动补抓; 0 关闭."""
    failure_pause_max_minutes: int = Field(default=60, ge=1, le=1440)  # (fork)
    """翻倍最长到多少分钟; 起始暂停 (``failure_pause_minutes``) 设得比它还大时, 一直按起始值."""

    @field_validator("backend", mode="before")
    @classmethod
    def _migrate_single_backend(cls, v: object) -> object:
        """旧单选值: ``off`` → 空列表, 其余 → 只含它的列表."""
        if isinstance(v, str):
            return [] if v == BrowserBackendName.OFF else [v]
        return v

    @field_validator("backend")
    @classmethod
    def _normalize_backends(cls, v: list[BrowserBackendName]) -> list[BrowserBackendName]:
        """去重并丢弃 ``off``, 保持顺序."""
        return [b for b in dict.fromkeys(v) if b is not BrowserBackendName.OFF]

    @model_validator(mode="after")
    def _engine_available(self) -> BrowserConfig:
        # 只严格校验首选后端; 其余后端运行期启动失败会被当作该后端失败并切到下一个.
        if self.backend:
            _require_browser_engine(self.backend[0], bsk_path=self.bsk_path)
        return self


class SurfsharkConfig(SettingsModel):
    """(fork) Surfshark 账号的 WireGuard 密钥, 以及用多个节点访问不登录的网站的设置 (``enabled`` 起).

    密钥由用到 Surfshark 的功能共用, 都经程序自带的 mihomo 连接. 说明见 ``docs/dev/proxy-pool.md``「Surfshark 节点」."""

    private_key: str = Field(
        default="",
        json_schema_extra={"x-secret": True},
        description=(
            "Surfshark 的 WireGuard 私钥, 44 个字符, 各个城市通用. 在 Surfshark 网站的手动设置 (Manual setup) 里选 WireGuard 生成; "
            "已经在别的软件里用着的, 复制那里的私钥即可"
        ),
    )
    address: str = Field(
        default="10.14.0.2",
        description="Surfshark 分配的隧道地址, 就是它的配置文件里 Address 那一项 (不带 /16). 一般不用改",
    )
    enabled: bool = Field(
        default=False,
        description="有任务访问下面的网站时, 由本程序启动 mihomo 连接几个 Surfshark 节点, 和原线路轮流使用; 没有任务时自动断开",
    )
    sites: list[NodeSite] = Field(
        default=["av_league"],
        description="哪些网站使用这些节点",
    )
    node_count: int = Field(default=10, ge=1, le=16, description="同时使用几个节点")  # (fork, Q486) 用户定 10
    total_multiple: float = Field(
        default=10.0,  # (fork, Q486) 用户定 10
        ge=1.0,
        le=10.0,
        description="一个网站的合计访问频率最多是单个 IP 的几倍, 原线路也计算在内. 每个 IP 自己的频率不变. 有些网站的上限更低 (みんなのAV 最多 4 倍)",
    )
    max_barred: int = Field(
        default=0,
        ge=0,
        le=500,
        description="一个网站 24 小时内拦下这么多节点后, 不再为它换新的; 0 表示不限制, 直到列表里的节点都试过",
    )
    nodes: list[str] = Field(
        default_factory=list,
        json_schema_extra={"x-widget": "SurfsharkNodePicker"},
        description="优先使用的节点 (日本节点除外); 留空或数量不够时自动挑选: 最近 7 天不好用次数少的在前, 次数相同时选负载低的; 不选虚拟位置",
    )
    skip_nodes: list[str] = Field(
        default_factory=list,
        json_schema_extra={"x-widget": "SurfsharkNodePicker"},
        description="不使用的节点. 其他程序 (如 v2rayN) 用同一把密钥时, 它正在用的节点必须填在这里, 否则两边会互相断线",
    )
    in_use_urls: list[str] = Field(
        default_factory=list,
        description=(
            "代理软件 (Clash / mihomo 内核) 的查询地址, 如 http://127.0.0.1:9090/proxies/名称. "
            "这里读到的正在使用的节点自动避开; 软件没有运行时不影响使用. 只有两边用同一把密钥时才需要填写"
        ),
    )
    idle_minutes: int = Field(default=10, ge=1, le=240, description="多少分钟没有访问上面的网站就断开节点")

    @field_validator("private_key", "address")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @field_validator("nodes", "skip_nodes")
    @classmethod
    def _tidy_nodes(cls, value: list[str]) -> list[str]:
        return [code for code in dict.fromkeys(item.strip().lower() for item in value) if code]

    @field_validator("in_use_urls")
    @classmethod
    def _check_urls(cls, value: list[str]) -> list[str]:
        urls = [url for url in dict.fromkeys(item.strip() for item in value) if url]
        for url in urls:
            if not url.startswith(("http://", "https://")):
                raise ValueError(f"查询地址要以 http:// 或 https:// 开头: {url}")
        return urls


class NetworkConfig(SettingsModel):
    minnano_interval_seconds: float = Field(
        default=6.0,
        ge=1,
        le=600,
        description="みんなのAV 每个 IP 相邻两次请求至少相隔多少秒. 默认是实测没被拦的频率, 调快没核实, 可能被按 IP 拦",
    )  # (fork, Q576)

    minnano_total_multiple: float = Field(
        default=4.0,
        ge=1,
        le=64,
        description="みんなのAV 用节点时, 整站合计频率最多是单个 IP 的几倍. 4 倍是本项目取的值, 没核实",
    )  # (fork, Q576)

    seesaawiki_interval_seconds: float = Field(
        default=5.0,
        ge=1,
        le=600,
        description="seesaawiki.jp (三个 wiki 来源合计) 每个 IP 相邻两次请求至少相隔多少秒. 默认是实测没被拦的频率, 调快没核实, 可能被按 IP 拦",
    )  # (fork, Q576)

    archive_min_interval_seconds: float = Field(
        default=4.0, ge=0.5, le=600, description="网页存档每个出口相邻两次请求至少相隔多少秒"
    )  # (fork, Q576)

    archive_429_wait_seconds: float = Field(
        default=30.0, ge=1, le=600, description="网页存档 429 没带等待时间时, 等多少秒再试一次"
    )  # (fork, Q576)

    archive_429_wait_max_seconds: float = Field(
        default=60.0, ge=1, le=600, description="网页存档为一次 429 最长等多少秒"
    )  # (fork, Q576)

    archive_queue_limit_seconds: float = Field(
        default=600.0, ge=10, le=86400, description="网页存档请求排一次队最多等多少秒"
    )  # (fork, Q576)

    archive_queue_total_seconds: float = Field(
        default=900.0, ge=10, le=86400, description="一个兜底站一部片累计最多排队多少秒"
    )  # (fork, Q576)

    archive_cooldown_seconds: float = Field(
        default=60.0, ge=1, le=3600, description="网页存档两次 429 且没带等待时间时, 暂停多少秒"
    )  # (fork, Q576)

    archive_cooldown_max_seconds: float = Field(
        default=3600.0, ge=1, le=86400, description="网页存档按对方要求暂停时最长多少秒"
    )  # (fork, Q576)

    archive_all_cooling_wait_seconds: float = Field(
        default=60.0, ge=0, le=3600, description="网页存档的出口全在休息时, 等多少秒以内就等, 否则放弃"
    )  # (fork, Q576)

    archive_exit_cooldown_seconds: float = Field(
        default=30.0, ge=1, le=600, description="网页存档某个出口被限速后第一次休息多少秒 (之后 2 倍、4 倍)"
    )  # (fork, Q576)

    archive_exit_cooldown_max_seconds: float = Field(
        default=600.0, ge=1, le=86400, description="网页存档单个出口最长休息多少秒"
    )  # (fork, Q576)

    archive_max_exit_tries: int = Field(
        default=3, ge=1, le=20, description="网页存档一次请求最多换几个出口"
    )  # (fork, Q576)
    proxy: str | None = Field(
        default=None,
        json_schema_extra={"x-secret": "url", "x-secret-bound-to": _SOLVER_URL_PATH, "x-rebind-confirm": True},
    )
    """全局代理; 凭据会写进 solver 的请求体, 所以绑定 ``network.browser.solver_url``."""
    proxy_exits: dict[str, ProxyExit] = Field(
        default_factory=dict,
        description="代理池: 出口名 → 出口. 站点在「出口」里按名字挑选 (或用 @pool 取全部); 不配置则不启用, 行为同旧版",
    )
    """(fork) 见 ``net/proxy_pool.py``; 出口名的格式与保留名由 ``_validate_proxy_exit_names`` 检查."""
    default_exits: list[str] = Field(  # (fork) 限速桶: 无账号站按出口分担
        default_factory=list,
        json_schema_extra={"x-widget": "ProxyExitPicker"},
        description="无账号站的默认出口: 站点没选自己的出口、原本走全局代理 (开着「使用代理」、没填专用代理)、没配 cookie 和 API key 时, 改走这些出口, 每个出口 (公网 IP) 各按站点限速算一份, 请求交给最先空出来的出口. 例外: seesaawiki.jp 的三个来源 (sougouwiki、sougouwiki_film、avwiki_perfect) 都没配出口、专用代理、cookie 时, 关了「使用代理」的也会用直连加默认出口. javdb / javlibrary 不受影响. 要日本 IP 的站 (DMM 等) 也会走这里, 只填与全局代理同地区的出口. 留空 = 不启用",
    )
    """(fork) 见 ``net/proxy_pool.py::ExitRouter.from_config`` 与 ``docs/dev/proxy-pool.md``「无账号站的默认出口」; 写法同站点的 ``proxy_exits``."""
    timeout: float = Field(default=20.0, ge=5.0, le=300.0)
    max_retries: int = Field(default=2, ge=0, le=10)
    """首次请求之外的重试次数 (``2`` → 最多发 3 次请求); 0 表示不重试. 名字为兼容既有配置保留."""
    max_clients: int = Field(default=50, ge=5, le=500, json_schema_extra={"x-hidden": True})
    host_gate_actor_first: bool = True
    """(fork) 几个来源共用一个主机门 (minnano、seesaawiki.jp、javdatabase) 时, 演员刮削的请求先于影片刮削取到下一个发出时刻;
    影片请求等满 60 秒后与演员同级, 不会饿死. 间隔、在途上限、冷却不变. 关闭 = 全部按先来后到."""
    challenge_rotations: int = Field(default=8, ge=0, le=12)
    """(fork) 收到 Cloudflare 质询 (403 + cf-mitigated) 时, 转交浏览器 / solver 之前先换几个没试过的 TLS 指纹重发; 0 = 不换, 直接转交.
    换指纹也要拿限速许可. 只是指纹被拒时换了就过, 不暂停代理出口; 默认把池里没试过的指纹都试一遍; 全部指纹都被质询的站 (JavLibrary) 试遍后记住 (7 天内不再逐个试), 直接转交."""
    rate_header_adapt: bool = True
    """(fork) 站点响应带了 ``X-RateLimit-*`` / ``RateLimit-*`` / ``Retry-After`` 时, 限速器按它自适应 (剩余额度低时放慢、用完等到重置、429 / 503 按
    ``Retry-After`` 等); 没带这些头的站点不受影响. 见 ``net/rate_headers.py``. 关闭 = 只记录、不据此等待."""
    rate_header_slow_fraction: float = Field(default=0.2, ge=0.0, le=1.0)
    """(fork) 剩余额度占总额度的比例不超过它就开始放慢 (把剩下的额度摊到重置之前)."""
    rate_header_max_wait_seconds: float = Field(default=300.0, ge=1.0, le=3600.0)
    """(fork) 按响应头单次最多等多久 (秒); 站点说要等更久也只等这么久."""
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    surfshark: SurfsharkConfig = Field(default_factory=SurfsharkConfig)  # (fork)

    rate_limits: dict[str, Annotated[float, Field(gt=0, le=100)]] = Field(default_factory=dict)
    """主机名 → 每秒请求数. 优先级高于站点配置; 键规范化为小写主机名 (去掉协议、路径与端口), 与出站请求的限速查找同一写法."""

    default_rate_limit: float = Field(default=5, ge=0.1, le=100)
    """只对没有出现在 network.rate_limits 与站点设置里的主机生效 (如图片 CDN); 多数站点自带默认限速, 不受它影响."""

    tls_insecure_hosts: list[str] = Field(default_factory=list)
    """HTTPS 证书校验失败也照常连接的主机名 (含其子域名), 默认空 = 全部校验. 只给证书确有问题、又确认可信的站点用;
    放行后该主机的连接不防中间人. 键规范化为小写主机名 (去掉协议、路径与端口). 内网 ``http://`` 服务不涉及证书, 不用填."""

    @field_validator("proxy_exits")
    @classmethod
    def _validate_proxy_exit_names(cls, value: dict[str, ProxyExit]) -> dict[str, ProxyExit]:
        return validate_exit_names(value)

    @field_validator("tls_insecure_hosts", mode="before")
    @classmethod
    def _normalize_tls_hosts(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        hosts = [_normalize_host(str(item)) for item in value if str(item).strip()]
        return list(dict.fromkeys(h for h in hosts if h))

    @field_validator("rate_limits", mode="before")
    @classmethod
    def _normalize_rate_limit_hosts(cls, value: object) -> object:
        """键规范化为 ``httpx.URL(url).host`` 的写法, 否则限速查找命中不了; 规范化后重复的键以后者为准."""
        if not isinstance(value, dict):
            return value
        return {_normalize_host(key): rate for key, rate in value.items()}


DEFAULT_MAX_PARKED = 200  # (fork)
"""(fork) 同时让位的任务数默认上限: 够一大批刮削同时在 javdb 前排队; 让位中的任务只占内存与一个任务日志句柄."""
MAX_PARKED_LIMIT = 500  # (fork)


class WorkerConfig(SettingsModel):
    resume_on_start: Literal["ask", "continue", "restart"] = "continue"  # (fork, Q617)
    """启动时队列里还有上次没做完的刮削 / 整理任务怎么办. ask: worker 先暂停, 在任务页问你; continue: 直接接着跑;
    restart: 取消它们, 把还没整理落盘的影片重新刮削 (不复用网页缓存, 译文缓存保留)."""

    concurrency: int = Field(default=10, ge=1, le=64)
    poll_interval: float = Field(default=2.0, ge=0.1, le=10, json_schema_extra={"x-hidden": True})
    start_interval: float = Field(default=2, ge=0, le=60)  # (fork, Q486) 用户 12-17 定 2 秒
    """认领并启动一个任务后, 等待此秒数再认领下一个; 0 表示不等. 用于错开同时起跑的任务, 避免瞬时峰值.
    离线刮削除外 (不联网, 不等也不计时)."""

    shutdown_timeout: float = Field(default=3, ge=0, le=120.0, json_schema_extra={"x-hidden": True})

    start_interval_exempt_types: list[TaskType] = Field(default_factory=list)
    """不受 ``start_interval`` 限制的任务类型 (默认空: 除离线刮削外, 所有类型都要等). 例如填整理: 整理几乎不联网, 可连续认领,
    刮削照旧按间隔 (间隔只按受限类型计时, 整理不会推迟下一次刮削); 仍受并发上限约束. 改动即时生效."""

    type_concurrency: dict[TaskType, Annotated[int, Field(ge=1, le=64)]] = Field(default_factory=dict)
    """按任务类型另设同时运行的上限 (仍不超过 ``concurrency``); 未列出的类型只受 ``concurrency`` 限制, 默认空.
    内置默认另有几条不在此处显示: 演员简介翻译限为 1 (本机模型一次翻一段)、演员刮削限为 4 (总速度由 javdb 限速决定;
    在限速门前排队的会让出工作位, 不计入上限) 等, 见 ``scheduler/worker.py`` 的 ``DEFAULT_TYPE_CONCURRENCY``; 这里列出同一类型则以这里为准.
    例如整理免了启动间隔后填 ``{organize = 4}``: 免得几十部同时往 NAS 写图片. 改动即时生效."""

    offline_scrape_concurrency: int = Field(default=8, ge=1, le=64)  # (fork)
    """(fork) 离线刮削 (整库重算写回等, 不联网) 同时运行的上限 (仍不超过 ``concurrency`` 与刮削的类型上限). 离线刮削不受
    ``start_interval`` 限制, 也不推迟下一次联网任务. 改动即时生效."""

    library_io_timeout_seconds: int = Field(default=30, ge=1, le=600)  # (fork, Q425)
    """(fork) 片库读写多少秒没有任何进展就当网络盘卡住. 只读的查询放下不等, 任务按盘没有响应处理; 写盘不放下, 告警栏提示、任务接着等,
    期间这个库不起新的写任务. 改动即时生效."""

    fair_share: bool = True  # (fork)
    """(fork) 工作位公平分配: 每种有排队任务的类型至少保证 ``fair_share_slots`` 个工作位, 不让优先级高的大批量类型 (整批刮削) 把别的类型
    (演员刮削等, 用的是另一批站点) 一直挡在后面. 交互 / 管理任务 (优先级高于 0) 照旧最先; 同一类型内部照旧按优先级排; 类型上限、
    ``held_types``、互斥组照常生效. 关闭 = 全局严格按优先级认领 (旧行为). 改动即时生效."""

    fair_share_slots: int = Field(default=2, ge=1, le=16)  # (fork)
    """(fork) ``fair_share`` 开着时每种有排队任务的类型保底的工作位个数; 受 ``concurrency`` 与 ``type_concurrency`` 限制."""

    max_parked: int | None = Field(default=None, ge=0, le=MAX_PARKED_LIMIT)
    """(fork) 工作位软让位 (``concurrency/net_activity.py``): 任务里的请求全在限速门前排队 (等 javdb 等站的限速许可) 满 3 秒就让出工作位,
    最多这么多个同时让位 (让位中的任务仍是「运行中」, 只是不占并发名额, 不需要那个站的任务可以先开始). 限速按站点、账号、出口各算一份,
    在项目层面跨任务共享, 并发数只管同时真正在干活的任务. 0 = 关闭 (同上游: 排队也占着工作位); 留空 = ``DEFAULT_MAX_PARKED``
    (本 fork 的默认, 即打开). 改动经重建 worker 生效."""

    @property
    def effective_max_parked(self) -> int:
        """实际的让位上限: 留空取 ``DEFAULT_MAX_PARKED``."""
        return DEFAULT_MAX_PARKED if self.max_parked is None else self.max_parked

    interactive_priority: int = Field(default=10, ge=0, le=100)  # (fork) 交互任务排在批量刮削前面
    """(fork) 用户在界面上手动点出来的任务 (重审、手动查重 / 同步、弃置、系列刷新、单个演员刮削等, 见 ``scheduler/interactive.py``) 入队时的优先级;
    批量刮削、自动查重排出的任务保持 0. 0 = 关闭 (同上游: 与批量刮削按创建时间排队). 暂停、``held_types``、互斥组、类型上限、``start_interval``
    对它们照常生效. 路由每次读设置, 改动即时生效; 排队中的存量在启动时按本设置校正."""

    held_types: list[TaskType] = Field(default_factory=list)
    """列在这里的任务类型不被 worker 认领 (排队中的留在队列里), 已在运行的不受影响; 改动即时生效, 无需重启.
    用于只放行一部分任务 (例如只让刮削跑, 挡住整理与演员资料). 也可经 ``POST /tasks/worker/hold|release`` 修改."""


class WatcherConfig(SettingsModel):
    use_polling: bool = Field(default=False, json_schema_extra=_apply(ApplyTiming.RESTART))
    """轮询观察器代替原生 OS 事件. NAS/NFS、Docker Desktop (macOS)、WSL2 等 inotify 不可靠时启用."""

    poll_interval_seconds: float = Field(default=60.0, ge=1.0, le=3600.0, json_schema_extra=_apply(ApplyTiming.RESTART))
    """(fork) 轮询模式下每隔多少秒把监视的目录整个走一遍. 上游固定 1 秒: 片库在 NAS 上时每秒遍历整棵目录树,
    一直占着一个线程, 和刮削 / 离线重算抢 CPU. 新文件最迟这么久后被发现. 只在 ``use_polling`` 开时生效."""

    debounce_seconds: float = Field(default=3.0, ge=0.5, le=30.0, json_schema_extra=_apply(ApplyTiming.RESTART))
    """文件变动后等待此时间再处理, 避免重复触发."""

    media_extensions: list[str] = Field(
        default_factory=lambda: [".mp4", ".mkv", ".avi", ".wmv", ".flv", ".mov", ".ts", ".iso", ".strm"],
        json_schema_extra=_apply(ApplyTiming.RESTART),
    )
    """视频扩展名. 观察器只在启动时读取, 须重启; 扫描、刷新与整理在重建后即用新值. 规范化为小写、带前导点、去重."""

    @field_validator("media_extensions")
    @classmethod
    def _normalize_extensions(cls, value: list[str]) -> list[str]:
        """扫描按 ``path.suffix.lower()`` 匹配, 写成 ``mp4`` 或 ``MP4`` 会让所有视频匹配不到而无报错."""
        normalized: list[str] = []
        for raw in value:
            ext = raw.strip().lower()
            if not ext.lstrip("."):
                raise ValueError("扩展名不能为空")
            if "/" in ext or "\\" in ext:
                raise ValueError(f"扩展名不能含路径分隔符: {raw!r}")
            normalized.append(ext if ext.startswith(".") else f".{ext}")
        return list(dict.fromkeys(normalized))


SizeUnit = Literal["KB", "MB", "GB"]
_UNIT_BYTES: dict[str, int] = {"KB": 1024, "MB": 1024**2, "GB": 1024**3}


_MAX_SIZE_BYTES = 10 * 1024**4
"""日志容量设置的字节上限 (10 TB)."""
_MAX_SIZE_VALUE = _MAX_SIZE_BYTES // 1024
"""「数值 + 单位」的数值上限 (按最小单位 KB 算正好 10 TB); 同时挡住 inf / 极大值 (``int(value * 单位)`` 会溢出)."""


def size_bytes(value: float, unit: SizeUnit) -> int:
    """设置里「数值 + 单位」换成字节 (1 KB = 1024 B)."""
    return int(value * _UNIT_BYTES[unit])


_DEBUG_MODULE_RE = re.compile(r"amane(\.[A-Za-z_][A-Za-z0-9_]*)*")


class LoggingConfig(SettingsModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(default="INFO")
    debug_modules: list[str] = Field(
        default_factory=list,
        description=(
            "按模块临时开 DEBUG: 填模块名 (如 amane.aggregate.engine, 包含它下面的子模块), 这些模块的 DEBUG 日志照记, 其余仍按上面的日志级别. "
            "排查完删掉即可; 即时生效, 不用重启"
        ),
    )
    debug_capture: bool = False
    """打开时每个任务始终落盘 HTTP 请求/响应日志与文本类正文; 关闭时仅任务失败才落盘.

    图片 / 视频以外的二进制 (音频、压缩包、未知 octet-stream) 一律只记元信息."""
    debug_capture_images: bool = False
    """同时保存图片正文 (image/*); 对失败任务的抓包同样生效."""
    debug_capture_videos: bool = False
    """同时保存视频正文 (video/*、mp4 / m3u8 分片等); 对失败任务的抓包同样生效."""
    capture_body_max_mb: int = Field(  # (fork)
        default=256,
        ge=1,
        le=10240,
        description="每个任务在内存里留存的 HTTP 响应正文上限 (MB); 超过后丢掉最早的正文, 只留元信息并标明",
    )
    retention_days: int = Field(
        default=7,
        ge=1,
        le=3650,
        description="日志保留天数: 日志总量超过「这个量以内全部保留」时, 删掉早于这么多天的任务日志与轮转出去的旧日志",
    )
    app_log_keep_days: int = Field(
        default=7,
        ge=0,
        le=3650,
        description=(
            "app.log / request.log 至少保留几天: 最后写入在这么多天以内的历史文件, 超过了保留个数 (AMANE_LOG_BACKUPS) 也不丢, "
            "也不按上一项的天数清 (总量上限仍然有效). 0 = 只按个数"
        ),
    )
    keep_below_value: float = Field(
        default=1,
        gt=0,
        le=_MAX_SIZE_VALUE,
        allow_inf_nan=False,
        description="日志总量在这个量以内时全部保留, 不按天数删 (单位见下一项)",
    )
    keep_below_unit: SizeUnit = "GB"
    max_total_value: float = Field(
        default=30,
        gt=0,
        le=_MAX_SIZE_VALUE,
        allow_inf_nan=False,
        description="日志总量的上限: 超过时从最旧的开始删, 直到不超过它 (不管天数; 单位见下一项)",
    )
    max_total_unit: SizeUnit = "GB"

    @field_validator("debug_modules")
    @classmethod
    def _debug_modules_shape(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for item in value:
            name = item.strip()
            if not name:
                continue
            if not _DEBUG_MODULE_RE.fullmatch(name):
                raise ValueError(f"模块名必须是 amane 开头的点分写法 (如 amane.aggregate.engine): {item!r}")
            if name not in out:
                out.append(name)
        return out

    @property
    def keep_below_bytes(self) -> int:
        return size_bytes(self.keep_below_value, self.keep_below_unit)

    @property
    def max_total_bytes(self) -> int:
        return size_bytes(self.max_total_value, self.max_total_unit)

    @model_validator(mode="after")
    def _keep_below_not_above_max(self) -> Self:
        if self.max_total_bytes > _MAX_SIZE_BYTES:
            raise ValueError("日志总量的上限不能超过 10 TB")
        if self.keep_below_bytes > self.max_total_bytes:
            raise ValueError("「这个量以内全部保留」不能大于日志总量的上限")
        return self


def _test_mode_default() -> bool:
    """开发版 (环境变量 ``AMANE_DEV=1``) 默认开启, 其余默认关闭.

    每次构造时读取: 持久化只写与默认值不同的字段, 因此开发版里用户关掉后重启仍是关,
    正式版里打开后重启仍是开.
    """
    return os.environ.get("AMANE_DEV") == "1"


class TestModeConfig(SettingsModel):
    __test__ = False

    enabled: bool = Field(
        default_factory=_test_mode_default,
        description="对媒体库里文件的每一步改动记账, 原文件不真删, 之后可一键全部撤回或确认后清空记录. 数据库不退回",
    )


def _default_rar_path() -> str:
    """Windows 取 WinRAR 的默认安装位置, 其余系统取 PATH 里的 ``rar``."""
    return r"C:\Program Files\WinRAR\Rar.exe" if sys.platform == "win32" else "rar"


def _default_preset_reasons() -> list[str]:
    return ["不好看", "画质差", "有更好的版本", "不喜欢演员"]


class DiscardPackKind(StrEnum):
    """(fork) 用钥匙表加密的压缩包种类. 弃置产生前三种, 各自可以单独设密码; ``ARCHIVE`` 是网盘上的原档 (不是弃置片), 用默认密码."""

    VIDEO = "video"
    DATA = "data"
    INTERNAL = "internal"
    ARCHIVE = "archive"


class DiscardKey(SettingsModel):
    """(fork) 钥匙表里的一把钥匙. ``id`` 随机生成, 不能由密码推出; 压缩包记录它, 轮换后据此找回密码."""

    id: str
    password: str = Field(json_schema_extra={"x-secret": True})
    added_at: str = ""
    """启用时间 (带时区的 ISO 8601)."""


class DiscardConfig(SettingsModel):
    """弃置影片: 视频打成 rar 放进等待上传的文件夹, 再从媒体库移走."""

    rar_path: str = Field(
        default_factory=_default_rar_path,
        description="rar 命令行程序 (Rar.exe, 不是 WinRAR.exe); 只写程序名时到 PATH 里找",
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "file"},
    )
    archive_root: str = Field(
        default="",
        description=(
            "等待上传文件夹: 弃置影片的 rar 放在这里. 必须是已存在的目录的绝对路径, 不能在任何媒体库之内, "
            "也不能把媒体库包在里面; 留空时弃置功能不可用"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    password: str = Field(
        default="",
        description=(
            "rar 密码; 留空不加密. 非空时同时加密数据与文件名, 任务日志与任务记录不会出现它. "
            "改密码后, 旧密码会自动保留用于解开之前的压缩包."
        ),
        json_schema_extra={"x-secret": True},
    )
    video_password: str = Field(
        default="",
        description="(fork) 视频 rar 的密码; 留空就用上面的默认密码 (四项都空则不加密).",
        json_schema_extra={"x-secret": True},
    )
    data_password: str = Field(
        default="",
        description="(fork) .data 包的密码; 留空就用上面的默认密码 (三项都空则不加密).",
        json_schema_extra={"x-secret": True},
    )
    internal_password: str = Field(
        default="",
        description="(fork) .internal 包的密码; 留空就用上面的默认密码 (三项都空则不加密).",
        json_schema_extra={"x-secret": True},
    )
    previous_passwords: list[SecretText] = Field(
        default_factory=list,
        description="改过密码之后留下的旧 rar 密码 (撤销弃置时用来解开旧压缩包); 三项密码共用, 由设置保存时自动维护",
        json_schema_extra={"x-hidden": True, "x-server-managed": True},
    )
    keys: list[DiscardKey] = Field(
        default_factory=list,
        description="(fork) 钥匙表: 用过的每个密码一把钥匙; 保存设置时自动维护, 经 /api/discard/keys 查看与删除",
        json_schema_extra={"x-hidden": True, "x-server-managed": True},
    )
    recovery_percent: int = Field(
        default=3, ge=0, le=10, description="rar 恢复记录占比 (-rr), 抵御压缩包局部损坏; 0 关闭"
    )
    preset_reasons: list[str] = Field(
        default_factory=_default_preset_reasons, description="弃置对话框里可选的原因; 填写新原因时会自动加入这里"
    )

    @field_validator("rar_path", "archive_root", "password", "video_password", "data_password", "internal_password")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @field_validator("previous_passwords")
    @classmethod
    def _clean_previous(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(item.strip() for item in value if item.strip()))

    def current_passwords(self) -> dict[DiscardPackKind, str]:
        return {kind: self.password_for(kind) for kind in DiscardPackKind}

    def known_passwords(self) -> list[str]:
        """全部已知密码 (当前的在前), 去重且不含空串."""
        current = (self.password, self.video_password, self.data_password, self.internal_password)
        stored = [key.password for key in self.keys]
        return list(dict.fromkeys(item for item in (*current, *stored, *self.previous_passwords) if item))

    def password_for(self, kind: DiscardPackKind) -> str:
        """这种包打包时用的密码: 单独设了就用单独的, 否则默认密码 ``password``."""
        own = {
            DiscardPackKind.VIDEO: self.video_password,
            DiscardPackKind.DATA: self.data_password,
            DiscardPackKind.INTERNAL: self.internal_password,
            DiscardPackKind.ARCHIVE: "",
        }[kind]
        return own or self.password

    def key_id_for(self, password: str) -> str | None:
        return next((key.id for key in self.keys if password and key.password == password), None)

    def find_password(self, key_id: str | None, fingerprint: str | None) -> str | None:
        """解开一个包用的密码: 先按钥匙编号, 找不到再按指纹在已知密码里找. 两样都没有即没加密 (空串);
        记录指向一把找不到的钥匙返回 ``None`` (调用方报错停下, 不拿别的钥匙试). 指纹比对是慢哈希, 放线程里调."""
        if key_id is None and fingerprint is None:
            return ""
        by_id = next((key.password for key in self.keys if key_id is not None and key.id == key_id), None)
        if by_id is not None:
            return by_id
        if fingerprint is None:
            return None
        return next((word for word in self.known_passwords() if password_matches_fingerprint(word, fingerprint)), None)

    @field_validator("rar_path")
    @classmethod
    def _require_rar_path(cls, value: str) -> str:
        if not value:
            raise ValueError("rar 程序路径不能为空")
        return value

    @field_validator("archive_root")
    @classmethod
    def _require_absolute_root(cls, value: str) -> str:
        if value and not Path(value).is_absolute():
            raise ValueError("等待上传文件夹必须是绝对路径")
        return value

    @field_validator("preset_reasons")
    @classmethod
    def _clean_reasons(cls, value: list[str]) -> list[str]:
        """去首尾空白、去空、去重 (保序)."""
        return list(dict.fromkeys(item.strip() for item in value if item.strip()))


class LegacyCleanupConfig(SettingsModel):
    """清除整理后留在源目录里的旧文件 (旧刮削器与媒体服务器留下的 NFO、图片、预告片等).

    默认全部关闭: 关着时清除任务与预览一律拒绝, 整理也不会顺带清除. 清除只是把文件挪进源库的回收目录
    (可还原), 旧 NFO 另在数据目录留一份底.
    """

    enabled: bool = Field(
        default=False,
        description=(
            "允许清除旧文件. 关闭时媒体库页面的「清除旧文件」不可用, 任务也会被拒绝. "
            "清除只把文件挪进源库的回收目录, 可以还原"
        ),
    )
    after_organize: bool = Field(
        default=False,
        description="整理成功后自动清除这部片留在源目录里的旧文件; 只在「允许清除旧文件」也打开时生效. 清除失败不影响整理",
    )
    remove_empty_dirs: bool = Field(
        default=True,
        description=(
            "清除后删掉因此变空的番号文件夹 (只剩 Thumbs.db / desktop.ini / .DS_Store 也算空, 一并挪进回收目录). "
            "库根与回收目录永远不删"
        ),
    )


class TrashConfig(SettingsModel):
    """库内回收目录 (``.amane_trash``) 里「删除」内容的自动清理.

    删除不再永久: 清单删除与零散删除的文件整个挪进库内回收目录 (同卷改名, 可在回收站还原), 到这里设的期限或
    容量才永久清理. 只管删除挪进来的批次; 旧图片回收站等其它批次不自动清理.
    """

    retention_days: int = Field(
        default=30,
        ge=0,
        le=3650,
        description="删除后在回收目录里保留的天数, 超过即永久清理. 0 表示不按时间清理 (只能在回收站里手动清空)",
    )
    max_gb: float = Field(
        default=0,
        ge=0,
        le=1_000_000,
        description="每个媒体库的回收目录里删除内容的容量上限 (GB), 超过时从最旧的开始永久清理. 0 表示不按容量清理",
    )
    clear_list_timeout_seconds: int = Field(  # (fork)
        default=30,
        ge=1,
        le=600,
        description="在数据页清空媒体库回收目录时, 先列一遍目录最多等几秒; 超过就当网络盘没有响应, 这次不清",
    )
    clear_entry_timeout_seconds: int = Field(  # (fork)
        default=600,
        ge=1,
        le=86_400,
        description="在数据页清空媒体库回收目录时, 多少秒没有任何进展 (一个文件都没数完、删完) 就当网络盘没有响应, 停下不再删",
    )


class UndoConfig(SettingsModel):
    """(fork) 修改记录 (删除与改动之前的留档) 保留多久."""

    retention_days: int = Field(
        default=180, ge=0, le=3650, description="修改记录保留的天数, 过期连留档一起清掉, 之后恢复不了. 0 表示一直保留"
    )
    max_gb: float = Field(
        default=2, ge=0, le=1_000_000, description="留档总量超过这么多 GB 时, 从最旧的已恢复记录开始清. 0 表示不限"
    )


class BackupConfig(SettingsModel):
    """(fork) 数据库备份: 每天做一次; 分层保留与自动清理 (``db/backup_retention``) 暂停用."""

    enabled: bool = Field(
        default=True,
        description="每天自动备份主库. 目前只增不删, 旧备份要自己移走 (数据目录的 backups 子目录)",
    )
    daily_other_max_gb: float = Field(
        default=0,
        ge=0,
        le=1_000_000,
        allow_inf_nan=False,
        description=(
            "默认 0 = 关 (译文、合集、声纹三个库不受这项管, 总是每天备份). 设成大于 0 后, 主库以外不超过这么大 (GB) 的库 (sources.db 等) 也每天备份, 每天新增的量约等于"
            "这些库的大小之和 (设 2 时大约 1~4 GB). 不管这项怎么设, 升级结构前都会备份"
        ),
    )
    daily_other_keep: int = Field(
        default=0,
        ge=0,
        le=100,
        description=(
            "默认 0 = 不删, 其它库的每日备份只增不删 (译文、合集、声纹三个库例外: 和主库一套分层保留, 最近 3 份、前 4 天每天 1 份、前 3 周每周 1 份, 超备份总量上限时只留最近 3 份). 设成 N 后每个库只留最近 N 份, 更早的每日备份直接删除 "
            "(只删这项功能做的每日副本, 不碰主库的备份和升级前备份)"
        ),
    )
    auto_cleanup: bool = Field(
        default=False,
        description="按保留规则移走、删除过期备份 (含手动清理与封存备份的操作). 补好之前不开, 界面上不显示",
        json_schema_extra={"x-hidden": True},
    )
    # (fork) 下面 4 个保留项只在自动清理开着时起作用, 随 auto_cleanup 一起不在界面上显示.
    keep_last: int = Field(
        default=3,
        ge=1,
        le=100,
        description="每个库最近这么多份备份始终保留, 总量超限也不删",
        json_schema_extra={"x-hidden": True},
    )
    keep_days: int = Field(
        default=4,
        ge=0,
        le=366,
        description="每个库最近这么多个有备份的日子, 每天保留最后一份",
        json_schema_extra={"x-hidden": True},
    )
    keep_weeks: int = Field(
        default=3,
        ge=0,
        le=520,
        description="每个库最近这么多个有备份的星期 (周一起算), 每周保留最后一份",
        json_schema_extra={"x-hidden": True},
    )
    max_total_gb: float = Field(
        default=20,
        ge=0,
        le=1_000_000,
        allow_inf_nan=False,
        description="全部库的备份合计上限 (GB, 不含回收文件夹), 超过时先清其它库的旧备份, 还超才清主库的, 各库最近几份不动. "
        "0 表示不限",
        json_schema_extra={"x-hidden": True},
    )
    over_keep_days: int = Field(
        default=2,
        ge=0,
        le=366,
        description="超过总量上限要减主库备份时, 最近这么多份每日备份不删 (最多到按天保留的份数)",
        json_schema_extra={"x-hidden": True},
    )
    over_keep_weeks: int = Field(
        default=1,
        ge=0,
        le=260,
        description="超过总量上限要减主库备份时, 每日备份之外最近这么多份每周备份不删",
        json_schema_extra={"x-hidden": True},
    )


class SourcesPurgeScope(StrEnum):
    SUPERSEDED_ONLY = "superseded_only"
    """只清已被新版本取代、且取代时间早于保留期的旧快照; 每个对象每个站的当前快照不清."""
    ALL = "all"
    """当前快照也可以清 (超过保留期没再观测到的); 第二层在用的快照与回填来的唯一最新一份 (``superseded_by = 0``) 仍永不清."""


class SourcesConfig(SettingsModel):
    """第一层来源库 (``sources.db`` 与详情页原文库 ``raw-pages.db``) 的保留期清理.

    清理默认只在「数据」页手动触发 (``auto_purge`` 开了才每天最多自动一次). 被清的内容先打成回收包放进数据目录的 ``archive``,
    保留 ``trash.retention_days`` 天内可以一键还原; 第二层 (``lineage.db``) 当前行引用的快照、测试模式开着时都不清.
    """

    retention_days: int = Field(
        default=183,
        ge=1,
        le=3650,
        description="保留天数: 取代 (或最后一次观测) 时间早于它才会被清理. 默认 183 天 (约 6 个月)",
    )
    purge_scope: SourcesPurgeScope = Field(
        default=SourcesPurgeScope.SUPERSEDED_ONLY,
        description=(
            '清理范围. "superseded_only" (默认, 推荐) 只清已被替换的旧版本; "all" 当前版本超过保留期没再出现过的也清, '
            "但第二层还在引用的、以及回填来的唯一最新一份始终保留. 与自动清理同时开着时, 每天会自动清掉超期的当前版本, 不经预览和确认"
        ),
    )
    auto_purge: bool = Field(
        default=False,
        description=(
            "自动清理: 开启后每天最多自动清一次 (与手动相同的清理); 关闭 (默认) 时只在「日志与数据 › 占用与清理」手动清. "
            '范围为 "all" 时同时开着, 每天会自动清掉超期的当前版本, 不经预览和确认'
        ),
    )

    miss_page_retention_days: int = Field(  # (fork)
        default=30,
        ge=0,
        le=3650,
        description=(
            "「搜不到」时存下的搜索页保留天数: 超过它、且之后同一网址又有一次「搜不到」的自动清掉 (每天一次, 与上面的自动清理开关无关, "
            "可在回收包里还原); 最新的一份不清. 0 = 不单独设, 跟上面的保留天数走, 也不单独自动清"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_retention_months(cls, data: Any) -> Any:
        """旧键 ``retention_months`` (月) 换成 ``retention_days`` (天): 一个月按 30.4375 天四舍五入, 上限夹在 3650.

        只有「大于等于 1 的整数 (不含 bool)」才换算; 其他值 (0、负数、小数、字符串、bool) 不夹成 1 天, 也不悄悄收成能用的值,
        一律抛校验错误, ``load_lenient`` 对这类非法值照原有办法处理 (不剔除, 照常抛出).
        新键已存在时旧键直接丢弃 (以新键为准). 旧键只在磁盘上的旧配置里出现过, 不能被 ``load_lenient`` 当未知键悄悄丢掉.
        """
        if not isinstance(data, dict) or "retention_months" not in data:
            return data
        migrated = dict(data)
        months = migrated.pop("retention_months")
        if "retention_days" not in migrated:
            if isinstance(months, int) and not isinstance(months, bool) and months >= 1:
                migrated["retention_days"] = min(3650, round(months * 30.4375))
            else:
                # 不能原样塞给 retention_days: pydantic 宽松模式会把 "6" / 6.0 / True 悄悄收成 6 / 6 / 1 天
                raise ValueError(f"旧键 retention_months 必须是大于等于 1 的整数 (月), 收到 {months!r}")
        return migrated


class SrConfig(SettingsModel):
    enabled: bool = False
    """是否允许批量超分任务 (``poster_upscale``) 运行. 刮削主流程不再超分, 与此开关无关."""

    max_dim_threshold: int = Field(default=1200, ge=64, le=8192)
    """最长边 max(w,h) 小于此值才超分."""

    max_bytes_threshold: int = Field(default=2 * 1024**2, ge=64 * 1024, le=64 * 1024**2)
    min_short_side: int = Field(default=800, ge=64, le=8192)
    """短边 min(w,h) 小于此值才超分. 与 ``max_dim_threshold`` / ``max_bytes_threshold`` 并存, 三个条件须同时满足
    (最长边小于最大尺寸、短边小于此值、文件不超过最大字节); 调大它等于放宽「短边」一侧的限制."""
    outscale: Literal[2, 3, 4] = 4
    """实际放大倍数. 模型原生倍率与之不同时先按原生倍率放大, 再用 Lanczos 缩到 ``原图尺寸 × outscale``."""
    preset: SrPreset = SrPreset.WAIFU_PHOTO_2X
    output_format: Literal["jpg", "png", "webp"] = "jpg"
    tile: int = Field(default=0, ge=0, le=4096)
    """传给工具 ``-t`` 的分块大小; 0 为自动 (注意不是「不分块」). 显存吃紧时可填 200 / 400 / 512 等:
    实测分块大小不影响画质 (无接缝, 平均差约 0.25/255)."""
    jpeg_quality: int = Field(default=92, ge=50, le=100)
    """jpg / webp 输出的编码质量 (png 无损, 不使用)."""
    tta: bool = Field(default=False, json_schema_extra={"x-hidden": True})

    concurrency: int = Field(default=2, ge=1, le=16)
    """同时运行的超分进程数上限 (全局, 跨任务). 热改后新值对之后的启动生效, 已在跑的不收缩."""

    actor_avatar: bool = False
    """演员头像是否也超分 (``upscale`` 任务). 关闭时头像资源一律跳过, 开启后与其它图片同一套阈值、模型与倍数;
    成品另存, 原图保留, 参数与原图哈希记在资源的 ``meta["sr"]``. 海报超分 (``poster_upscale``) 只处理海报, 与此开关无关."""


PROMPT_MAX_LENGTH = 2000
"""单条提示词长度上限, 避免超长文本撑大 TOML 与设置表单."""

PromptText = Annotated[str, Field(max_length=PROMPT_MAX_LENGTH, json_schema_extra={"x-long": True})]
"""提示词文本框: ``x-long`` 声明多行, 顶层字段与 dict 值共用同一控制符."""


type TranslatableField = Literal[MetadataField.TITLE, MetadataField.PLOT, MetadataField.TAGS]
"""翻译功能支持的字段. 系列不翻译: 文件夹名与 NFO 合集都用原文."""


def _default_translate_fields() -> list[TranslatableField]:
    # (fork) 默认不翻标题: NFO 标题写番号加日文原名 (要求清单 A-01)
    return [MetadataField.PLOT, MetadataField.TAGS]


_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class LocalServiceConfig(SettingsModel):
    """本机翻译服务 (如 Ollama) 的启停配置. 只在 ``llm.base_url`` 指向本机时生效; Amane 从不自动拉起它, 只响应界面上的启停操作.

    命令只能来自这里: 启停接口的请求体不接受命令或参数.
    """

    enabled: bool = False
    """关闭时设置页不显示启停卡片, 启停接口一律拒绝."""
    command: str = Field(default="", validate_default=True)
    """可执行文件的完整路径 (或 PATH 里的名字); 中止服务时用它核对监听端口的进程确实是它. 启用时留空, 保存会自动探测填入."""
    args: list[str] = Field(default_factory=lambda: ["serve"], json_schema_extra={"x-secret": "args"})
    env: dict[str, str] = Field(default_factory=dict, json_schema_extra={"x-secret": "env"})
    """追加 / 覆盖的环境变量 (如 ``OLLAMA_MODELS``); 变量名只许字母数字下划线.

    Linux / macOS 上服务继承 Amane 的环境再叠加它; Windows 上服务由 WMI 创建, 拿到的是当前用户的登录环境 (系统变量加用户变量, 与双击快捷方式起的程序看到的一样), 不含 Amane 进程里另设的变量 (如代理), 要的变量都写在这里.
    """
    log_file: str = ""
    """服务输出追加写到哪里; 空 = 日志目录下的 ``translation-service.log``; 相对路径相对日志目录.

    非空时须以 ``.log`` 结尾、不含 ``..``; 不许落在数据目录里 (那里是数据库与设置).
    """
    start_timeout: float = Field(default=60.0, ge=1, le=600)
    """启动后等它能响应 ``/api/version`` 的秒数."""

    @field_validator("command", "log_file")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("command", "log_file")
    @classmethod
    def _no_nul_text(cls, value: str) -> str:
        if chr(0) in value:
            raise ValueError("路径不能含空字符")
        return value

    @field_validator("log_file")
    @classmethod
    def _log_file_shape(cls, value: str) -> str:
        if not value:
            return value
        if not value.lower().endswith(".log"):
            raise ValueError("日志文件必须以 .log 结尾")
        if ".." in re.split(r"[\\/]", value):
            raise ValueError("日志文件路径不能含 ..")
        return value

    @field_validator("args")
    @classmethod
    def _args_no_nul(cls, value: list[str]) -> list[str]:
        if any("\0" in arg for arg in value):
            raise ValueError("启动参数不能含空字符")
        return value

    @field_validator("env")
    @classmethod
    def _env_names(cls, value: dict[str, str]) -> dict[str, str]:
        for key, val in value.items():
            if not _ENV_NAME_RE.fullmatch(key) or "\0" in val:
                raise ValueError(f"环境变量名不合法: {key!r}")
        return value

    @field_validator("command")
    @classmethod
    def _command_required_when_enabled(cls, value: str, info: ValidationInfo) -> str:
        if info.data.get("enabled") and not value:
            raise ValueError(
                "启用启停管理需要知道服务程序在哪: 没能自动找到, 请点「自动检测」或填写可执行文件的完整路径 (例如 Ollama 的 ollama.exe)"
            )
        return value


FALLBACK_AUTO = "auto"
"""(fork) 备用型号的默认取值: 主用那一档的上一版; 主用不是 Claude 型号时等于不用备用."""


def _normalize_fallback(value: str) -> str:
    """(fork) 备用型号的写法: 去掉首尾空白, ``auto`` 不分大小写; 空串 = 不用备用, 其余当型号名原样保留."""
    text = value.strip()
    return FALLBACK_AUTO if text.lower() == FALLBACK_AUTO else text


class TranslationProvider(StrEnum):
    """(fork, Q586) 翻译请求走哪里."""

    API = "api"
    """按 api_type 调用 HTTP 接口 (默认, 本机模型)."""
    CLAUDE_CLI = "claude_cli"
    """本机已登录订阅的 Claude Code (``claude -p``), 型号见 ``llm.cli_model``; 程序位置与超时用 ``nfo_import.cli_*``."""


class LLMConfig(SettingsModel):
    """凭据放 Hot, 可在 UI 修改并热生效. 与 agent section 隔离."""

    retry_hold_streak: int = Field(
        default=2, ge=1, le=100, description="简介译文连续几次不合格起, 队尾的重译任务开始等"
    )  # (fork, Q576)

    retry_hold_base_seconds: float = Field(
        default=30.0, ge=0, le=3600, description="开始等时等多少秒, 之后每再不合格一次翻倍"
    )  # (fork, Q576)

    retry_hold_max_seconds: float = Field(
        default=300.0, ge=0, le=86400, description="重译任务最长等多少秒"
    )  # (fork, Q576)

    enabled: bool = False
    """关闭时刮削管线跳过翻译步骤. 须同时配置 ``api_key`` 才会翻译, 缺密钥与关闭等效."""

    translate_fields: list[TranslatableField] = Field(default_factory=_default_translate_fields)
    """支持标题、简介与标签. 标签按译名表翻译 (``handlers/tag_translation.py``); 其余取值校验失败, 从磁盘加载时剔除."""

    system_prompt: str | None = Field(default=None, max_length=PROMPT_MAX_LENGTH, json_schema_extra={"x-long": True})
    """自定义 system 提示词的指令部分; 空白等价于未配置, 使用内置.

    可用 ``{target_lang}`` 引用目标语言名; 字段说明与输出约束由 Amane 追加, 不受此值影响.
    """

    field_prompts: dict[TranslatableField, PromptText] = Field(default_factory=dict)
    """逐字段覆盖内置字段说明, 键只能是标题、简介与标签; 值为空白的条目等价于未配置.

    可用 ``{target_lang}`` 引用目标语言名. 未列出的字段使用内置说明.
    """

    api_key: str | None = Field(default=None, json_schema_extra={"x-secret": True, "x-secret-bound-to": "base_url"})
    """为空时即使 enabled 也不翻译."""

    provider: TranslationProvider = TranslationProvider.API  # (fork, Q586)
    """翻译走接口 (本机模型) 还是 Claude 订阅 (清单 A-03, 用户 12-27); 改了不整体重译."""
    cli_model: str = "claude-sonnet-latest"  # (fork, Q586)
    """``provider`` 为订阅时用的型号; 罗马字原文也用它 (``english_model`` 只对接口方式生效)."""
    api_type: ApiType = ApiType.CHAT
    base_url: str = Field(default="https://api.openai.com/v1", json_schema_extra={"x-secret": "url"})
    model: str = Field(default="", json_schema_extra={"x-widget": "ModelPicker"})  # (fork) 可选「最新型号」
    english_model: str = Field(default="", json_schema_extra={"x-widget": "ModelPicker"})
    """(fork) 原文是罗马字 (英文等, 没有假名与汉字) 时改用的模型, 与 ``model`` 同一服务地址与密钥; 空 = 都用 ``model``.
    只会日译中的模型 (如 sakura, 模板把一切原文当日文) 遇到英文常原样吐回. 本机服务一次只装得下一个模型时, 换模型要先卸再装 (各数秒)."""
    fallback_model: str = Field(
        default=FALLBACK_AUTO, json_schema_extra={"x-widget": "ModelPicker", "x-fallback-of": "model"}
    )
    """(fork) 主模型拒答或出错时改用的备用型号, 与 ``model`` 同一服务地址与密钥; ``english_model`` 出问题时也按这一项.

    ``auto`` = 同一档的上一版 (英文模型按它自己的档算; 不是 Claude 型号时等于不用备用); 空 = 不用备用;
    也可写具体型号或 ``claude-<档>-previous``.
    """
    rate_limit: float = Field(default=2.0, ge=0.1, le=100)
    """与站点限速隔离."""

    max_concurrency: int = Field(default=2, ge=1, le=64)
    """同时在途的翻译请求数上限, 超出的请求排队等候, 不会因排队超时. 本机 Ollama 设成与它的槽位数 (``OLLAMA_NUM_PARALLEL``) 相同: 多了只在服务那边排队, 少了槽位空着."""

    timeout: float = Field(default=60.0, gt=0, le=3600)
    """单次请求超时秒数, 约为正常用时的数倍余量; 排队等并发名额的时间不计入; 超时自动重试一次.

    本机 14B 模型翻一段简介正常 1~5 秒, 冷加载模型约 10 秒, 故默认 60 秒不取紧.
    """

    refusal_english_max_chars: int = Field(default=DEFAULT_ENGLISH_MAX_CHARS, ge=80, le=5000)
    """(fork) 开头像拒答的英文答复, 不超过这么多字符 (且不超过 4 句) 才认作拒答; 超过的当成译文写入, 包括真的长篇英文拒答."""

    local_service: LocalServiceConfig = Field(default_factory=LocalServiceConfig)

    # (fork, E-21) 译后检查与人名保护的阈值
    check_min_lost_number: int = Field(default=3, ge=1, le=100000)
    """原文里不小于它的数 (年份除外) 在译文里没了就排重译."""

    check_min_invented_number: int = Field(default=10, ge=1, le=100000)
    """译文里不小于它、原文推不出的阿拉伯数字算凭空多出, 译文不采用."""

    check_min_hiragana_alias: int = Field(default=4, ge=2, le=20)
    """演员的全平假名别名至少这么长才要求译文原样保留 (短的多半和普通词同形); 来源署名用这个值减 1 (至少 2)."""

    @field_validator("translate_fields")
    @classmethod
    def _dedupe_fields(cls, value: list[TranslatableField]) -> list[TranslatableField]:
        return list(dict.fromkeys(value))

    @field_validator("fallback_model")
    @classmethod
    def _strip_fallback_model(cls, value: str) -> str:
        return _normalize_fallback(value)

    @field_validator("system_prompt")
    @classmethod
    def _blank_system_prompt_is_unset(cls, value: str | None) -> str | None:
        """空白提示词与未配置等价, 避免把空白串写进 TOML."""
        if value is None:
            return None
        return value.strip() or None

    @field_validator("field_prompts")
    @classmethod
    def _blank_field_prompts_are_unset(cls, value: dict[TranslatableField, str]) -> dict[TranslatableField, str]:
        """空白条目与缺席等价, 与可增减 key 的 dict 编码语义一致."""
        return {field: text.strip() for field, text in value.items() if text.strip()}


class AgentThinkingMode(StrEnum):
    """会话可覆盖; 全局为新建会话的回退默认."""

    OFF = "off"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"


class AgentConfig(SettingsModel):
    """与 llm 翻译 section 分离: 凭据/模型/限速各自独立."""

    api_type: ApiType = ApiType.RESPONSE
    api_key: str | None = Field(default=None, json_schema_extra={"x-secret": True, "x-secret-bound-to": "base_url"})
    base_url: str = Field(default="https://api.openai.com/v1", json_schema_extra={"x-secret": "url"})
    """可指向自建/第三方代理; anthropic 须填 Anthropic 端点."""

    model: str = Field(default="gpt-4o-mini", json_schema_extra={"x-widget": "ModelPicker"})  # (fork) 可选「最新型号」
    thinking: AgentThinkingMode | None = None
    """新建会话的回退默认; None 表示不传 thinking. 会话可在 meta 覆盖."""

    max_tokens: int = Field(default=128_000, ge=1)
    """单次回复的输出上限. 超过模型上限时上游拒绝请求."""

    retry_initial_s: float = Field(default=1.0, ge=0.1, le=60.0)
    """请求失败后的首次退避; 此后按固定倍数递增, 且不超过 ``retry_max_s``."""

    retry_max_s: float = Field(default=60.0, ge=1.0, le=600.0)
    """单次退避上限. 重试不设次数上限, 由用户停止回合终止."""

    sql_timeout_ms: int = Field(default=5000, ge=50, le=60_000, json_schema_extra={"x-hidden": True})
    """只读 SQL 执行超时 (毫秒), 不计建连; 到期即中断语句."""

    result_cache_ttl_s: int = Field(default=3600, ge=60, le=86_400, json_schema_extra={"x-hidden": True})
    """过期后按 SQL 重新执行."""

    result_cache_max_entries: int = Field(default=64, ge=1, le=1000, json_schema_extra={"x-hidden": True})
    history_ttl_s: int = Field(default=3600, ge=60, le=86_400, json_schema_extra={"x-hidden": True})
    """逐出后可从 data_dir messages.json 装回."""

    history_max_sessions: int = Field(default=32, ge=1, le=500, json_schema_extra={"x-hidden": True})

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_fields(cls, data: Any) -> Any:
        """丢弃已移除的 enabled / max_retries."""
        if isinstance(data, dict):
            data.pop("enabled", None)
            data.pop("max_retries", None)
        return data


_VALUE_PLACEHOLDER = "{value}"
_PLACEHOLDER_RE = re.compile(r"\{[^{}]*\}")


_VALUELESS_CATEGORIES = frozenset({NfoTagCategory.SUBTITLE, NfoTagCategory.DISCARDED})
"""没有值的类别: 写法原样写入, 不含 ``{value}``."""

_FILE_VALUE_CATEGORIES = frozenset({NfoTagCategory.DEFINITION, NfoTagCategory.FRAME_RATE})
"""补丁要按写法认出自己写的标签, 因此写法不能只是 ``{value}``."""


class NfoTagRule(SettingsModel):
    """一类标签的写法: 写进哪个元素, 以及标签文本的模板 (``{value}`` 代表该类的值).

    元素为 ``none`` 或模板为空都表示该类不写.
    """

    element: NfoTagElement
    template: str = ""

    @field_validator("template")
    @classmethod
    def _strip_template(cls, value: str) -> str:
        return value.strip()

    @property
    def active(self) -> bool:
        return self.element is not NfoTagElement.NONE and bool(self.template)

    def text(self, value: str) -> str:
        """模板套上值后的标签文本 (未转义)."""
        return self.template.replace(_VALUE_PLACEHOLDER, value)


def _default_nfo_tags() -> dict[NfoTagCategory, NfoTagRule]:
    tag = NfoTagElement.TAG
    return {
        NfoTagCategory.GENRES: NfoTagRule(element=NfoTagElement.BOTH, template=_VALUE_PLACEHOLDER),
        NfoTagCategory.STUDIO: NfoTagRule(element=tag, template="片商:{value}"),
        NfoTagCategory.PUBLISHER: NfoTagRule(element=tag, template="发行商:{value}"),
        NfoTagCategory.DEFINITION: NfoTagRule(element=tag, template="分辨率:{value}"),
        NfoTagCategory.FRAME_RATE: NfoTagRule(element=tag, template="帧率:{value}"),
        NfoTagCategory.SUBTITLE: NfoTagRule(element=tag, template="中文字幕"),
        NfoTagCategory.DISCARDED: NfoTagRule(element=tag, template="弃置"),
    }


type UnresolvedGateKind = Literal[
    "nfo_field",
    "actor_field",
    "actor_unverified",
    "actor_unscraped",
    "facet_dedup",
    "tag_dedup",
    "actor_dup",
    "unmask",
    "costar",
    "image",
]
"""落盘前确认可以单独关掉的未决项类别, 取值同 ``UnresolvedKind``; 配置层不依赖数据库模型, 故用字面量 (测试核对两边一致)."""


class VersionFolder(BaseModel):
    """(fork) 一个片源文件夹是哪个版本, 子文件夹随它 (更深的规则优先)."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(default="", min_length=1, description="文件夹的完整路径, 与媒体库里填的写法一致")
    version: Literal["normal", "uncensored", "cracked", "leaked"] = Field(
        default="normal", description="normal 普通 / uncensored 无码 / cracked 破解 (含 AI 破解) / leaked 流出"
    )


class NfoConfig(SettingsModel):
    """整理时写出的 NFO 内容. 默认值保持 Kodi 通用写法; 面向 Emby 时按需调整."""

    tags: dict[NfoTagCategory, NfoTagRule] = Field(
        default_factory=_default_nfo_tags,
        description=(
            "各类标签写入的元素与写法. Emby 把 <genre> 显示为类型、<tag> 显示为标签, 两者都写会出现两份; "
            "写法里 {value} 代表该类的值 (中文字幕没有值, 写法原样写入); 留空或不写入则该类不写"
        ),
        json_schema_extra={"x-frozen-keys": True, **_apply(ApplyTiming.NEW_ITEMS)},
    )
    """缺类别补默认; 未知类别丢弃."""
    write_set: bool = Field(
        default=True,
        description="系列同时写为 <set>; Emby 会据此自动创建合集",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    male_actors: bool = Field(
        default=False,
        description=(
            "NFO 里也写男演员; 关闭时只写女演员与性别未知者: 演员库标男, 或演员库未定而站点 / 演员资料明确标男且没有女性证据的人不写"
            " (路径模板的 {actress} 同此规则)"
        ),
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    series_folder_check: bool = Field(
        default=False,
        description=("整理前检查视频所在的「系列文件夹\\番号文件夹」: 文件夹名与系列不一致时暂不整理, 转入待处理"),
    )
    duplicate_check: bool = Field(
        default=True,
        description=(
            "整理前检查库里 (所有媒体库) 是否已有同番号、同版本 (普通 / 无码 / 破解 / 流出, 分段相容) 的视频: "
            "有则暂不整理, 转入待处理, 由人工决定替换 / 保留旧的 / 两个都留"
        ),
    )
    gate_disabled_kinds: list[UnresolvedGateKind] = Field(
        default_factory=list,
        description=(
            "落盘前确认里不再挡落盘的待审类别 (默认空: 全部类别都挡, 以后新增的类别也默认挡). 影片有未关掉类别的待审项 "
            "(字段冲突、演员 / 片商 / 标签写法、打码还原、共演、封面、演员资料未刮削等) 时暂不整理: 不移动视频、不写 NFO、"
            "不动图片, 留在原处等人工处理, 处理完下次整理自动放行. 「演员身份未核实」(站点结果没有被采用) 与「演员字段待审」(身高、三围、生日等取值冲突; 整理不写这些字段; 推送演员资料时本来就不看这些待审行) 只作提示, 不论这里怎么选都不挡落盘. 改完这一项后, 到「落盘前确认」页点「重新整理已放行的片」, 把之前被挡住、现在放行的视频重新排进整理"
        ),
    )
    version_folders: list[VersionFolder] = Field(
        default_factory=list,
        description=(
            "(查重的版本) 片源文件夹各是哪个版本: 从这里进来、还没有本程序 NFO 的文件按它定. "
            "文件名上写的版本和文件夹不一致时暂不整理, 由人工确认"
        ),
    )
    lockdata: bool = Field(
        default=False,
        description="写入 <lockdata>true</lockdata>, 防止 Emby 刷新时联网覆盖",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    mpaa: str = Field(
        default="JP-18+", description="分级 <mpaa> 的取值; 留空不写", json_schema_extra=_apply(ApplyTiming.NEW_ITEMS)
    )
    backup_existing: bool = Field(
        default=True, description="覆盖已有 NFO 前改名为 .nfo.bak 保存原件 (只备份一次), 可在媒体列表一键还原"
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_tag_elements(cls, data: Any) -> Any:
        """旧配置的单一 ``tag_elements`` 迁到 ``tags.genres.element`` (``tags`` 里已显式给出 genres 时以后者为准), 旧键丢弃."""
        if not isinstance(data, dict) or "tag_elements" not in data:
            return data
        migrated = dict(data)
        legacy = migrated.pop("tag_elements")
        tags = dict(migrated["tags"]) if isinstance(migrated.get("tags"), dict) else {}
        if not any(_site_value(key) == NfoTagCategory.GENRES for key in tags):
            tags[NfoTagCategory.GENRES.value] = {"element": legacy, "template": _VALUE_PLACEHOLDER}
        migrated["tags"] = tags
        return migrated

    @field_validator("tags", mode="before")
    @classmethod
    def _complete_tags(cls, v: Any) -> Any:
        return _complete_frozen_dict(v, {key.value: rule for key, rule in _default_nfo_tags().items()})

    @field_validator("tags")
    @classmethod
    def _check_templates(cls, tags: dict[NfoTagCategory, NfoTagRule]) -> dict[NfoTagCategory, NfoTagRule]:
        for category, rule in tags.items():
            if not rule.template:
                continue
            if category in _VALUELESS_CATEGORIES:
                others = [p for p in _PLACEHOLDER_RE.findall(rule.template) if p != _VALUE_PLACEHOLDER]
                if others:
                    raise ValueError(f"{enum_text(category)}的写法不能含 {{value}} 以外的占位符: {others[0]}")
                if _VALUE_PLACEHOLDER in rule.template:
                    raise ValueError(f"{enum_text(category)}没有值, 写法不能含 {_VALUE_PLACEHOLDER} 占位符")
            elif rule.template.count(_VALUE_PLACEHOLDER) != 1:
                raise ValueError(f"{enum_text(category)}的写法必须恰好包含一次 {_VALUE_PLACEHOLDER} 占位符")
            elif category in _FILE_VALUE_CATEGORIES and rule.template.replace(_VALUE_PLACEHOLDER, "").strip() == "":
                raise ValueError(
                    f"{enum_text(category)}的写法需要在 {_VALUE_PLACEHOLDER} 前后加上文字, 以便与影片类型标签区分"
                )
        return tags

    @field_validator("mpaa")
    @classmethod
    def _strip_mpaa(cls, value: str) -> str:
        return value.strip()


class NfoLlmProvider(StrEnum):
    """旧 NFO 裁决器的请求方式."""

    API = "api"
    """按 api_type 调用 HTTP 接口, 需要 api_key."""
    CLAUDE_CLI = "claude_cli"
    """调用本机已登录订阅的 Claude Code 无界面模式 (``claude -p``), 不需要 api_key."""


class LlmTask(StrEnum):
    """(fork) 用 ``nfo_import`` 那组大模型接口的后台任务; ``nfo_import.task_models`` 的键."""

    FIELDS = "fields"
    """旧 NFO 字段裁决."""
    UNMASK = "unmask"
    """打码还原."""
    REVIEW_SUGGEST = "review_suggest"
    """共演 / 演员资料来源的待审建议."""
    FACET_DEDUP = "facet_dedup"
    """分类重名查重."""
    GENRE = "genre"
    """标签类别判定."""
    SERIES_KIND = "series_kind"
    """系列种类判定."""


class TaskModel(SettingsModel):
    """(fork) 单项任务对统一设置 (``nfo_import``) 的覆盖; 各项缺省即跟随统一. API 地址与密钥只有统一那一份."""

    provider: NfoLlmProvider | None = None
    """``None`` = 跟随统一."""
    model: str = ""
    """空 = 跟随统一."""
    fallback_model: str | None = None
    """``None`` = 跟随统一; 空串 = 这项不用备用; 其余写法同 ``NfoImportConfig.fallback_model``."""

    @field_validator("model")
    @classmethod
    def _strip_model(cls, value: str) -> str:
        return value.strip()

    @field_validator("fallback_model")
    @classmethod
    def _strip_fallback_model(cls, value: str | None) -> str | None:
        return None if value is None else _normalize_fallback(value)


class NfoImportConfig(SettingsModel):
    """旧 NFO 导入与大模型裁决的设置; 凭据与翻译 (llm) 分开配置.

    (fork, 2026-12-19) 旧 NFO 不是可信来源: 导入只在网上完全没有某个字段的值时兜底 (来源记 ``local_nfo``), 不再与网上值比谁对,
    也不再问大模型 / 转人工, 所以「按来源顺序定值的字段」(``order_fields``) 已删除. 大模型裁决仍供别处 (分类去重等) 使用.
    """

    auto_on_scrape: bool = Field(
        default=False,
        description="刮削媒体库里的文件时自动读取旁边的旧 NFO 并与网上数据比对 (等同批量「导入旧 NFO」); 找不到旧 NFO 时照常刮削",
    )
    llm_enabled: bool = False
    provider: NfoLlmProvider = Field(
        default=NfoLlmProvider.API, description="裁决请求方式: api 为 HTTP 接口 (需密钥); claude_cli 为本机 Claude Code"
    )
    api_key: str | None = Field(default=None, json_schema_extra={"x-secret": True, "x-secret-bound-to": "base_url"})
    api_type: ApiType = ApiType.ANTHROPIC
    base_url: str = Field(default="https://api.anthropic.com", json_schema_extra={"x-secret": "url"})
    model: str = Field(default="claude-opus-latest", json_schema_extra={"x-widget": "ModelPicker"})
    """``claude-<档>-latest`` 总是用这一档的最新型号 (``utils/claude_models.py``)."""
    fallback_model: str = Field(
        default=FALLBACK_AUTO, json_schema_extra={"x-widget": "ModelPicker", "x-fallback-of": "model"}
    )
    """(fork) 主用型号拒答或出错时改用的备用型号.

    ``auto`` = 同一档的上一版 (主用不是 Claude 型号时等于不用备用); 空 = 不用备用; 也可写具体型号或 ``claude-<档>-previous``.
    写得和主用一样时不换.
    """
    fallback_skip_minutes: int = Field(
        default=30, ge=0, le=1440, description="主用型号不存在或下线后, 这么多分钟内直接用备用型号, 不再先问主用"
    )
    task_models: dict[LlmTask, TaskModel] = Field(
        default_factory=dict,
        description="各项大模型任务单独用的方式与型号; 没改的跟随统一设置",
        json_schema_extra={"x-widget": "TaskModelTable"},
    )
    """(fork) 只记覆盖了的任务; 删掉某项时 PATCH 给 ``null``."""
    rate_limit: float = Field(default=2.0, ge=0.1, le=100)
    """与站点限速隔离."""
    min_confidence: float = Field(default=0.8, ge=0, le=1)
    """大模型给出的把握程度低于此值时转人工审核."""
    cli_path: str | None = Field(
        default=None,
        description="claude 可执行文件路径; 留空则在 PATH 中查找",
        json_schema_extra=_visible_when("provider", [NfoLlmProvider.CLAUDE_CLI]),
    )
    cli_max_concurrency: int = Field(
        default=5,
        ge=1,
        le=16,
        description="同时运行的 claude 进程数",
        json_schema_extra=_visible_when("provider", [NfoLlmProvider.CLAUDE_CLI]),
    )
    cli_timeout: float = Field(
        default=180.0,
        ge=10,
        le=1800,
        description="单次 claude 调用的超时 (秒)",
        json_schema_extra=_visible_when("provider", [NfoLlmProvider.CLAUDE_CLI]),
    )
    cli_workdir: str | None = Field(
        default=None,
        description="claude 的工作目录, 须为空的专用目录; 留空为系统临时目录下的 amane-claude-cli",
        json_schema_extra=_visible_when("provider", [NfoLlmProvider.CLAUDE_CLI]),
    )

    @field_validator("fallback_model")
    @classmethod
    def _strip_fallback_model(cls, value: str) -> str:
        return _normalize_fallback(value)

    @field_validator("cli_path", "cli_workdir")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


type FacetDedupAutoKind = Literal["studio", "publisher", "series", "actor", "tag", "director"]
"""可以自动合并大模型分组的分类, 取值同 ``FacetKind``; 配置层不依赖数据库模型, 故用字面量."""


def _default_variant_auto_merge_kinds() -> list[FacetDedupAutoKind]:
    return ["director"]


def _default_llm_auto_merge_kinds() -> list[FacetDedupAutoKind]:
    return ["studio", "publisher", "actor", "director", "series"]


_LEGACY_SEEN_LLM_AUTO_MERGE_KINDS: list[str] = ["studio", "publisher", "actor"]
"""本机制加入前的默认分类 (不含 ``director`` 与 ``series``); 之后新增默认分类只改 ``_default_llm_auto_merge_kinds``, 不要动这份."""


class UnmaskConfig(SettingsModel):
    """刮削时还原来源站打码 (和谐) 的字词 (标题、系列、简介原文); 判定规则见 ``aggregate/unmask.py``."""

    enabled: bool = Field(
        default=True,
        description="刮削时还原被打码的字词 (如「痴●」还原成「痴漢」); 每处用了什么依据记在影片上",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    lexicon_auto: bool = Field(
        default=True,
        description="别的来源都没有原文时, 词表唯一 / 上下文 / 规则选出的字作参考交大模型判 (不再直接填); 关闭后同样交大模型判, 只是不把选出的字当推荐写进题面; 同片证据选出的字仍作参考",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    maker_masks: bool = Field(
        default=True,
        description="也还原片商自己的伏字 (チ○ポ、マ○コ 等, 片商官网同样打码)",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    min_confidence: float = Field(  # (fork)
        default=0.8,
        ge=0,
        le=1,
        description="问大模型时它给每个候选打把握度: 恰好一个达到这个值就填它, 两个以上达到则进待审; 一个都没达到时, 最高分不低于「最低填入把握度」才填最高的 (并列进待审)",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    min_fill_confidence: float = Field(  # (fork)
        default=0.2,
        ge=0,
        le=1,
        description="问大模型时, 没有候选达到「直接填的把握度」, 最高分也要不低于这个值才填它; 低于它进待审 (模型认为都不对; 库里已有旧字的审核期间保留旧字). 用户 12-31 定下限 0.2",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    tags: bool = Field(
        default=True,
        description="补回来源站整词删掉的敏感类别 (DMM 日文分类不给 レイプ、輪姦、痴漢 等): 片商官网或 DMM 系 (DMM、r18dev、MGS) 自己的类别给了就补, 收录站要两个以上给了才补, 只有一个收录站给的不补、记待审 (审核页可逐条补上); 依据 (来源与分级) 记在还原记录里",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    minor_words: bool = Field(
        default=True,
        description="(已弃用, 恒为开) 中学生、JK、ロリ 等是营销话术, 与别的词一样照常还原; 这个开关不再起作用",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )

    @field_validator("minor_words", mode="before")
    @classmethod
    def _minor_words_always_on(cls, _value: object) -> bool:
        return True

    fallback_model: str = Field(
        default="claude-sonnet-5-5",
        description="打码还原的备用型号: 裁决型号这次没给出可用的答复时 (拒答或内容审核拦截、超时、过载、服务端错误、接口返回错误、型号不可用、CLI 出错、答复不是约定的 JSON、少答题或空答), 同样的问题改问它一次; 额度到顶、限流、连不上、登录或密钥被拒、请求过大、本机无法运行 claude 时不换; 留空不用备用. 「大模型任务」表里给打码还原单独设了备用型号时以表里的为准",
    )
    """(fork) 用户 12-31「Opus 拒答换 Sonnet」."""

    @field_validator("fallback_model")
    @classmethod
    def _strip_fallback_model(cls, value: str) -> str:
        return _normalize_fallback(value)

    tag_exclude_sources: list[SiteName] = Field(
        default_factory=list,
        description="补回被删的类别时不采信这些来源 (比如发现某个收录站的类别不可靠); 已刮的影片重刮后生效",
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )


type FacetNameSourceName = Literal["manual", "dmm", "en", "ja"]
"""片商 / 厂牌显示名的取值来源, 取值同 ``db/facet_names.NameSource``: manual 是人手建的 alias 的目标, dmm 是库里属于这个牌子的片在 DMM 快照里最常见的写法, en / ja 是 r18dev 牌子的英文 / 日文名."""


def _default_studio_order() -> list[FacetNameSourceName]:
    return ["manual", "en", "ja"]


def _default_publisher_order() -> list[FacetNameSourceName]:
    return ["manual", "dmm", "ja"]


def _unique_order(value: list[FacetNameSourceName]) -> list[FacetNameSourceName]:
    if not value:
        raise ValueError("至少要有一个取值来源")
    if len(set(value)) != len(value):
        raise ValueError("取值来源不能重复")
    return value


class FacetNamesExclude(SettingsModel):
    """按分类列出的写法: 它们和只差全半角、标点 (比对键相同) 的写法, 「同步片商 / 厂牌名」都不写自动规则、不改名不并入; 已有的这类自动规则同步时删掉 (库里的名字不改回)."""

    studio: list[str] = Field(
        default_factory=list, description="片商里保持原样的写法; 只差全半角、标点的写法也一并保持原样"
    )
    publisher: list[str] = Field(
        default_factory=list, description="厂牌 (发行商) 里保持原样的写法; 只差全半角、标点的写法也一并保持原样"
    )

    @field_validator("studio", "publisher")
    @classmethod
    def _clean(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(name.strip() for name in value if name.strip()))


class FacetNamesConfig(SettingsModel):
    """片商 / 厂牌显示名映射: 同一个牌子 (按 r18dev 的 maker_id / label_id) 在库里只用一个名字.

    口径 (用户 12-12 定): 片商用 r18dev 英文名, 厂牌用日文名 (DMM 本来写英文的照原样), 以后手动加了中文名的中文优先;
    认不出来或对应不唯一的保持原名. 需要配置 r18dev 本地库, 没配置时不做事.
    """

    enabled: bool = Field(
        default=True,
        description="允许「同步片商 / 厂牌名」任务改规则与库里的名字; 关闭后任务只记一条日志, 已有规则照常生效",
    )
    studio_order: list[FacetNameSourceName] = Field(
        default_factory=_default_studio_order,
        description="片商显示名的取值顺序: manual 手动加的名字 (中文), dmm 库里 DMM 快照里最常见的写法, en r18dev 英文名, ja 日文名; 取第一个有值的",
    )
    publisher_order: list[FacetNameSourceName] = Field(
        default_factory=_default_publisher_order,
        description="厂牌 (发行商) 显示名的取值顺序, 写法同 studio_order; 默认取 DMM 的写法 (SODSTAR、MONROE 这类 DMM 原样的写法), 库里没有 DMM 快照的牌子用 r18dev 日文名",
    )
    sync_after_r18_import: bool = Field(
        default=True, description="r18dev 数据包导入成功后自动同步一次片商 / 厂牌名 (需同时开启 enabled)"
    )

    exclude: FacetNamesExclude = Field(
        default_factory=FacetNamesExclude,
        description="保持原样的名字 (按分类列写法): 这个写法和只差全半角、标点的写法都不写自动规则、不改名不并入; 已有的这类自动规则同步时删掉 (库里已改的名字不改回)",
    )

    @field_validator("studio_order", "publisher_order")
    @classmethod
    def _check_order(cls, value: list[FacetNameSourceName]) -> list[FacetNameSourceName]:
        return _unique_order(value)


class FacetDedupConfig(SettingsModel):
    """分类重名查重 (片商 / 发行商 / 系列 / 演员 / 标签 / 导演); 大模型凭据沿用 ``nfo_import``, 不另设."""

    min_confidence: float = Field(
        default=0.8,
        ge=0,
        le=1,
        description="大模型给出的把握程度达到此值的重名组列进审核页的「建议批量确认」(一键确认整批, 不再直接合并); 低于它的逐条看",
    )
    batch_confirm_threshold: float = Field(  # (fork)
        default=0.8,
        ge=0,
        le=1,
        description=(
            "待处理页「建议批量确认」的门槛: 大模型给过建议名、把握程度达到此值的待审组单独列出, 可一键确认一整批 "
            "(按各自的建议名合并, 每组仍可单独撤销); 低于它的照旧逐条看. 实际取它与「自动合并所需把握」(min_confidence) 里较小的一个, 两道门槛之间不留空档"
        ),
    )
    auto_merge: bool = Field(
        default=True,
        description=(
            "把握程度够高的重名组自动合并; 关闭后全部进审核页 (含比对键相同的组). 系列里「大模型明确判不同」的候选同样受它管: 关闭后进审核页并附模型理由; "
            "「两边 DMM 系列编号互不相同」判不同的 (程序依据, 记为「程序判定不同」) 不受它影响, 照旧记录"
        ),
    )
    sync_nfo: bool = Field(
        default=True,
        description=(
            "用户自己发起的合并、改名、删除分类 (含撤销) 后, 同步改写受影响影片的 NFO (片商、发行商、系列、演员、导演、标签的名字); "
            "自动排的查重与演员重算不写媒体库, 只把这些 NFO 标成「需要重写」"
        ),
    )
    actor_name_check: bool = Field(
        default=True,
        description="演员查重时逐个到 sougouwiki 核对艺名 (改成最新艺名、并入重复的演员); 每个演员约需几秒, 演员多时较久",
    )
    llm_auto_merge_kinds: list[FacetDedupAutoKind] = Field(
        default_factory=_default_llm_auto_merge_kinds,
        json_schema_extra={"x-hidden": True},  # (fork) 停用了就不摆在界面上
        description="(已停用: 大模型分出的重名组一律进审核页, 把握高的列进「建议批量确认」; 规则判定的 (比对键相同、只差装饰符号、读音注释) 照旧直接合并)",
    )
    llm_auto_merge_kinds_seen: list[FacetDedupAutoKind] = Field(
        default_factory=_default_llm_auto_merge_kinds,
        json_schema_extra={"x-hidden": True},
    )
    """用户已见过的默认自动合并分类 (内部记录, 界面不显示): ``llm_auto_merge_kinds`` 落盘后, 此后新增的默认分类不在这里就自动并入, 用户去掉的不加回."""
    serial_tag_exclude: list[str] = Field(  # (fork)
        default_factory=lambda: ["Over", "Under", "Top", "Best", "Age"],
        description=(
            "标签末尾带前导 0 的期号 (如 StaffPicks03 / StaffPicks06) 去掉期号后合并成同一个标签; 前缀 (忽略大小写) 在这个清单里的不合并 "
            "(这类数字多半是年龄 / 名次等不同的含义). 不带前导 0 的数字 (Over30 / Over40) 本来就不合并"
        ),
    )
    serial_tag_min_variants: int = Field(  # (fork)
        default=2,
        ge=2,
        le=20,
        description="同一个前缀下至少要有几个不同期号的标签 (带前导 0 的序号标签) 才合并成不带期号的标签",
    )
    actor_single_source_min: int = Field(  # (fork)
        default=1,
        ge=0,
        le=5,
        description=(
            "演员只有一个信息源也可以合并 / 认作同一人 (用户 2026-12-18 定): 有这么多部可对照的作品 (sougouwiki 页面的独立作品; "
            "站点 id 核对则是交叉署名条数) 且没有别的来源冲突就用, 依据写进记录. 只有名字、没有作品可对照的占位式来源不适用, 仍进审核页. "
            "0 = 关闭, 沿用旧口径 (sougouwiki 要 2 部独立作品; 站点 id 要至少两个站点组一致)"
        ),
    )
    variant_auto_merge_kinds: list[FacetDedupAutoKind] = Field(  # (fork)
        default_factory=_default_variant_auto_merge_kinds,
        description=(
            "写法变体 (平假名 / 片假名、罗马字与假名互转、长音差异) 与读音注释写法 (「X（エックス）」与「X」) "
            "自动合并的分类; 不在其中的分类照旧进审核页. 默认只有导演: 导演名只差写法是同一个人; 演员同名可能是不同的人, 默认不开"
        ),
    )
    variant_auto_min_confidence: float = Field(  # (fork)
        default=0.8,
        ge=0,
        le=1,
        description=(
            "写法变体自动合并的最低把握度: 假名互转 0.9, 罗马字与假名对应 0.8, 前后颠倒的罗马字与靠外部读音配对的 0.7. "
            "默认 0.8 即只自动合并前两类"
        ),
    )
    auto_after_batch: bool = Field(  # (fork)
        default=True,
        description=(
            "一批刮削 (批量提交、重新刮削、扫描后刮削; 做完的刮削 / 刷新任务不少于 5 条, 且没有别的刮削在跑) 全部做完后, "
            "自动跑一次导演与演员的重名查重和演员站点 id 核对; 只自动合并强证据 (比对键相同、站点 id 多处一致), "
            "不调大模型, 打码还原与相近写法一律进审核页; 不核对演员艺名 (要核对请手动提交演员查重); "
            "系列、制作商、发行商、标签也各查一次: 不靠大模型的自动合并照做 (比对键、DMM 系列编号、期号、复合片商、写法变体、打码还原), "
            "相近写法留给手动查重; "
            "自动合并后会照常排 NFO 同步 (受「合并、改名、删除分类后同步改写 NFO」管, 会改 NFO 文件里的名字)"
        ),
    )


class VideoInfoConfig(SettingsModel):
    """视频文件信息 (画面大小、帧率、片长) 的补读与片长核对."""

    probe_concurrency: int = Field(
        default=2, ge=1, le=8, description="「补读视频信息」任务同时读取的文件数; NAS 网络盘不宜调高"
    )
    duration_tolerance_percent: float = Field(
        default=10.0, ge=0, le=100, description="片长核对容差的比例 (占标称片长的百分比); 与分钟数取较大者"
    )
    duration_tolerance_minutes: float = Field(
        default=5.0, ge=0, le=600, description="片长核对容差的绝对分钟数; 与比例算出的值取较大者"
    )
    edition_tolerance_percent: float = Field(
        default=5.0,
        ge=0,
        le=100,
        description="(fork) 判版次时文件实测片长与来源片长的容差比例 (占来源片长的百分比); 与分钟数取较大者. 超出且判不出版次的记版次待审",
    )
    edition_tolerance_minutes: float = Field(
        default=3.0, ge=0, le=600, description="(fork) 判版次容差的绝对分钟数; 与比例算出的值取较大者"
    )


class ReviewsConfig(SettingsModel):
    """(fork) 冲突审核的通用设置."""

    rejudge_frozen_scope: bool = Field(
        default=True,
        description=(
            "重审「预估后执行」按预估冻结的范围做: 预估时存下判过的行, 执行只处理这些行, 批量刮削在跑时新建的待审行不再让整批作废 (409 / 过期); "
            "预估后被改动的行只跳过这一行并列出。关闭后回到整批核对 (预估后只要有一行变化, 整批作废)"
        ),
    )


class ReleaseService(StrEnum):
    """(fork) 商品所在的柜台: DMM 配信 / 通販 / 租赁."""

    DIGITAL = "digital"
    MONO = "mono"
    RENTAL = "rental"


class ReleaseVersionCategory(BaseModel):
    """(fork) 一种影片版本. 三个条件都留空 = 只能手动选; 填了的条件同时满足的来源商品才算这个版本."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", min_length=1, description="版本名称 (影片详情页显示与手动选择用, 不能重名)")
    sites: list[SiteName] = Field(default_factory=list, description="来源站: 商品来自这些站才算 (留空 = 不限站)")
    services: list[ReleaseService] = Field(
        default_factory=list, description="柜台: 配信 (digital) / 通販 (mono) / 租赁 (rental) (留空 = 不限)"
    )
    kinds: list[EditionKind] = Field(
        default_factory=list,
        description="版次: standard 普通版 / packaging 包装版 / special 特典版 / split 分割版 / remaster 重制版 / reissue 再版 / bluray 蓝光版 / rental 租赁版 (留空 = 不限)",
    )


_DMM_SITES: list[SiteName] = [SiteName.DMM, SiteName.R18DEV, SiteName.WAYBACK_DMM]
_STANDARD_KINDS = [EditionKind.STANDARD, EditionKind.PACKAGING]


def _default_release_versions() -> list[ReleaseVersionCategory]:
    def cat(
        name: str,
        sites: list[SiteName] | None = None,
        services: list[ReleaseService] | None = None,
        kinds: list[EditionKind] | None = None,
    ) -> ReleaseVersionCategory:
        return ReleaseVersionCategory(name=name, sites=sites or [], services=services or [], kinds=kinds or [])

    return [
        cat("DMM 数字版", _DMM_SITES, [ReleaseService.DIGITAL], _STANDARD_KINDS),
        cat("DVD", _DMM_SITES, [ReleaseService.MONO], _STANDARD_KINDS),
        cat("蓝光", kinds=[EditionKind.BLURAY]),
        cat("DMM AI 重制版", _DMM_SITES, kinds=[EditionKind.REMASTER]),
        cat("DMM 特典版", _DMM_SITES, kinds=[EditionKind.SPECIAL]),
        cat("MGSTAGE", [SiteName.MGSTAGE, SiteName.WAYBACK_MGSTAGE], kinds=_STANDARD_KINDS),
        cat("MGSTAGE 特典版", [SiteName.MGSTAGE, SiteName.WAYBACK_MGSTAGE], kinds=[EditionKind.SPECIAL]),
        cat("租赁版", kinds=[EditionKind.RENTAL]),
        cat("分割版", kinds=[EditionKind.SPLIT]),
        cat("再版", kinds=[EditionKind.REISSUE]),
        cat("DOD"),
    ]


class ReleaseVersionsConfig(SettingsModel):
    """(fork) 影片版本 (DMM 数字版、DVD、蓝光、MGSTAGE 特典版...): 只在影片详情显示与手动选择, 不写进 NFO."""

    categories: list[ReleaseVersionCategory] = Field(
        default_factory=_default_release_versions,
        description=(
            "版本登记表, 按顺序匹配: 与文件片长吻合的来源商品里, 排在前面的版本先认; 片长相同分不出时取靠前的, 其余列为「也可能是」. "
            "条件都留空的版本 (如 DOD) 只能在影片详情里手动选"
        ),
    )

    @field_validator("categories")
    @classmethod
    def _unique_names(cls, value: list[ReleaseVersionCategory]) -> list[ReleaseVersionCategory]:
        names = [item.name.strip() for item in value]
        if not all(names):
            raise ValueError("版本名称不能为空")
        duplicated = sorted({name for name in names if names.count(name) > 1})
        if duplicated:
            raise ValueError(f"版本名称重复: {', '.join(duplicated)}")
        return [item.model_copy(update={"name": item.name.strip()}) for item in value]


MDCX_ACTOR_MAPPING_URL = (
    "https://raw.githubusercontent.com/sqzw-x/mdcx/master/resources/mapping_table/mapping_actor.xml"
)
"""(fork) MDCx 社区维护的演员中文名对照表 (GPL-3.0): 只按日文名一列精确匹配, 是公认中文名的一个来源."""

# 片名是否机翻由 translate_title 控制, 不在这里选.
MachineNameKind = Literal[NameKind.ACTOR, NameKind.SERIES, NameKind.STUDIO, NameKind.PUBLISHER]


def _default_machine_kinds() -> list[MachineNameKind]:
    """片商默认不机翻 (保持英文牌子名)."""
    return [NameKind.ACTOR, NameKind.SERIES, NameKind.PUBLISHER]


class NameZhConfig(SettingsModel):
    """(fork) 名称中文版: 演员 / 系列 / 片商 / 厂牌 (可选片名) 多一个中文版, 只用于界面显示与写 NFO.

    刮削、查重、映射、系列补全等一切按名字查找或比对的地方都用原名, 原名与它的取值规则不变 (``amane.localized_names``).
    """

    enabled: bool = Field(
        default=False,
        description=(
            "生成名称中文版并在界面、NFO 里可选使用; 取值顺序 手动 > 公认 (多个独立来源一致) > 字形转换 (不含假名的名字) > 机翻. "
            "关闭时界面与 NFO 只用原名, 已生成的中文版保留"
        ),
    )
    target: Literal[Language.ZH_CN, Language.ZH_TW] = Field(default=Language.ZH_CN, description="中文版用简体还是繁体")
    translate_title: bool = Field(
        default=False,
        description="片名也生成中文版 (机翻, 全库耗时长, 在定时时段里分批跑); 只是多一个选项, 片库默认仍显示日文 (见「片名显示」)",
    )
    machine_kinds: list[MachineNameKind] = Field(
        default_factory=_default_machine_kinds,
        description=(
            "没有公认中文名、也不能按字形转换的名字, 用本机大模型翻译的种类 (界面标「机翻」); "
            "片商默认不机翻 (保持英文牌子名). 片名由「片名也生成中文版」控制"
        ),
    )
    min_sources: int = Field(
        default=2, ge=2, le=5, description="公认中文名至少要几个独立来源给出同一个写法; 只有一个来源的不采用"
    )
    mdcx_actor_url: str = Field(
        default=MDCX_ACTOR_MAPPING_URL, description="MDCx 演员中文名对照表的下载地址 (每 7 天更新一次)"
    )
    cron: str = Field(
        default="0 1 * * *",
        description="机翻定时生成的 cron (本机时间, 5 段); 默认每天凌晨 1 点开始. 手动、公认与字形转换不等定时, 新名字入库就生成",
    )
    machine_minutes: int = Field(
        default=300, ge=10, le=1440, description="每次定时机翻最多跑多少分钟, 没翻完的留到下一次"
    )
    nfo_title: NameNfoChoice = Field(
        default=NameNfoChoice.ORIGINAL,
        description="NFO 的片名写原名还是中文版; 写中文版时 originaltitle 写日文原名",
    )
    nfo_actors: NameNfoChoice = Field(
        default=NameNfoChoice.ORIGINAL,
        description="NFO 的演员名写原名还是中文版; 写中文版时推送头像也用同一个名字找人",
    )
    nfo_series: NameNfoChoice = Field(
        default=NameNfoChoice.ORIGINAL, description="NFO 的系列 (含合集名) 写原名还是中文版; 文件夹名不受影响"
    )
    nfo_studio: NameNfoChoice = Field(default=NameNfoChoice.ORIGINAL, description="NFO 的片商写原名还是中文版")
    nfo_publisher: NameNfoChoice = Field(default=NameNfoChoice.ORIGINAL, description="NFO 的厂牌写原名还是中文版")
    display_names: NameDisplay = Field(
        default=NameDisplay.DUAL,
        description="片库与演员页里演员 / 系列 / 片商 / 厂牌名的显示方式: 中文和原名都显示、只显示中文 (没有中文版时显示原名)、只显示原名",
    )
    display_title: NameDisplay = Field(default=NameDisplay.ORIGINAL, description="片名的显示方式, 默认只显示日文原名")

    @field_validator("machine_kinds")
    @classmethod
    def _dedup_kinds(cls, value: list[MachineNameKind]) -> list[MachineNameKind]:
        return list(dict.fromkeys(value))

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        text = value.strip()
        if not croniter.is_valid(text):
            raise ValueError(f"无效的 cron 表达式: {value}")
        return text


class FileMarksConfig(SettingsModel):
    """(fork) 更新模式的自动「更新文件标记」: 扫描发现已整理影片的生效中字值变了, 就排一个任务就地校正 NFO 与 poster / thumb 角标."""

    auto_update: bool = Field(
        default=False,
        description=(
            "扫描时发现已整理 (库里有 NFO、所在库不是待整理的源库) 的影片「中字」生效值变了 (无→有或有→无), "
            "自动排一个更新文件标记任务, 就地改 NFO 的中字标签与 poster / thumb 角标 (会写文件, 旧图进可还原的回收批次); "
            "刚入库未整理的影片不触发; 关闭时扫描与现在完全一样"
        ),
    )
    settle_seconds: int = Field(
        default=10,
        ge=0,
        le=3600,
        description=(
            "字幕文件最近一次修改距今不足这么多秒时视为还在复制, 本次扫描不记录变化 (留到下次扫描), 0 为不等待; "
            "字幕是小文本 (复制通常不到 1 秒), 10 秒足够覆盖慢盘与网络盘; "
            "库里已有上次记录的字幕, 大小与记录一致且已过 2 秒的提前算稳定 (新放进来的字幕没有记录, 要等满设定的秒数)"
        ),
    )


class MediaServerConfig(SettingsModel):
    """Emby / Jellyfin 人物推送; url 与 api_key 齐备才启用."""

    url: str | None = Field(
        default=None, description="服务器地址, 含协议、端口与可选子路径", json_schema_extra={"x-secret": "url"}
    )
    api_key: str | None = Field(
        default=None,
        description="管理员 API Key",
        json_schema_extra={"x-secret": True, "x-secret-bound-to": "url"},
    )
    verify_tls: bool = Field(default=True, description="校验 HTTPS 证书; 自签名证书可关闭")
    # (fork) 读播放记录的分页
    playback_page_size: int = Field(
        default=500, ge=20, le=2000, description="读 Emby 播放记录时一次请求多少个影片条目; 服务器吃力或超时时调小"
    )
    # (fork) 整理时带走 Emby 缩略图轨
    carry_bif: bool = Field(
        default=False,
        description=(
            "整理时把 Emby 生成的进度条缩略图 (视频名-320-10.bif 一类) 随视频带走, 按视频的新名改名. "
            "关闭时它留在源目录, Emby 会对新位置重新读视频生成"
        ),
    )

    @field_validator("url")
    @classmethod
    def _normalize_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().rstrip("/")
        if not normalized.startswith(("http://", "https://")):
            raise ValueError("media_server.url 必须以 http:// 或 https:// 开头")
        return normalized

    @field_validator("api_key")
    @classmethod
    def _normalize_api_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.api_key)


LEGACY_SEEN_PROFILE_SITES: list[str] = [
    str(s)
    for s in default_profile_sites(ACTOR_PROFILE_SITES)
    if s not in (SiteName.AV_LEAGUE, SiteName.WIKIDATA, SiteName.DMM, SiteName.TMDB, SiteName.XSLIST)
]
"""本机制加入前的默认资料来源 (不含 ``av_league`` / ``wikidata`` / ``dmm`` / ``tmdb`` / ``xslist``); 之后新增默认站只改 ``ACTOR_PROFILE_SITES`` 注册, 不要动这份."""

BirthdayTier = Literal["official", "personal", "agency", "dmm_profile", "high", "low", "wiki"]
"""生日来源档次名, 由高到低 (顺序与说明见 ``aggregate.actor_identity.BIRTHDAY_TIER_NAMES``)."""

LEGACY_BIRTHDAY_TIERS: dict[str, BirthdayTier] = {
    "minnano": "high",
    "av_league": "high",
    "javdb": "high",
    "stashdb": "high",
    "javstash": "high",
    "avbase": "low",
    "javdatabase": "low",
    "wikipedia": "low",
    "wikidata": "low",
    "avwiki_perfect": "low",
    "sougouwiki": "low",
    "theporndb": "low",
}
"""12-19 之前的默认档次表 (官方档是空的): 设置里存着的恰好是它就当没改过, 换成新的默认表."""

PREV_BIRTHDAY_TIERS: dict[str, BirthdayTier] = {
    **dict.fromkeys(
        (
            "dmm",
            "wayback_dmm",
            "r18dev",
            "official",
            "wayback_official",
            "mgstage",
            "prestige",
            "deeps",
            "gloryquest",
            "nagae",
            "waap",
            "mousouzoku",
            "aurora",
            "sod_select",
        ),
        "official",
    ),
    **dict.fromkeys(("av_league", "minnano", "wikidata", "javstash"), "high"),
    **dict.fromkeys(
        ("javdb", "stashdb", "avbase", "javdatabase", "wikipedia", "avwiki_perfect", "sougouwiki", "theporndb"), "low"
    ),
}
"""12-19 的默认档次表 (官方 / 高可信 / 低可信三档): 设置里存着的恰好是它就当没改过, 换成 12-20 的五档表 (用户 12-20 定)."""

DEFAULT_BIRTHDAY_TIERS: dict[str, BirthdayTier] = {
    # 1 片商官方页面 (作品页 / 女优介绍页; 用户 12-20 定). 这两个键是站类别, 不是站名: ``official`` 涵盖全部声明了
    # ``CrawlerProfile.studio_official`` 的片商官方站, ``wayback_official`` 涵盖它们的网页存档镜像 (``mirror_of``);
    # 新增片商站声明标记就自动归档 (见 ``crawlers/site_roles.birthday_category``), 不在这里逐站点名. 单个站点写进表里则覆盖类别.
    "official": "official",
    "wayback_official": "official",
    # 2 女优本人 X / Instagram (personal 档)、3 事务所官网模特介绍页 (agency 档): 还没有爬虫, 表键必须是已有的站名, 先只在档次名里留位置
    # 4 FANZA / DMM 女优档案 (r18dev 的女优资料取自 DMM)
    "dmm": "dmm_profile",
    "wayback_dmm": "dmm_profile",
    "r18dev": "dmm_profile",
    # 用户没列的聚合站: 高可信 AV-LEAGUE、minnano-av、javstash; 其余低可信
    "av_league": "high",
    "minnano": "high",
    "javstash": "high",
    "javdb": "low",
    "stashdb": "low",
    "avbase": "low",
    "javdatabase": "low",
    "avwiki_perfect": "low",
    "sougouwiki": "low",
    "theporndb": "low",
    "xslist": "low",
    # 5 Wikipedia / Wikidata (最低)
    "wikipedia": "wiki",
    "wikidata": "wiki",
}
"""各演员资料站的生日可信度默认表 (``actor_scraping.birthday_source_tiers`` 可改); 不在表里的站按低可信算 (其余聚合站). 生日先比档次, 同档内按独立来源组多数表决."""


_WARNED_TIER_SITES: set[str] = set()
"""``birthday_source_tiers`` 里已警告过的未知键 (进程内): 设置每次加载都会过校验, 同一个键只记一次."""


class ActorScrapingConfig(SettingsModel):
    """资料来源顺序填空, 头像来源优先."""

    xslist_concurrent_actors: int = Field(
        default=2, ge=1, le=16, description="同时用 xslist 查询的演员刮削任务数"
    )  # (fork, Q576)

    profile_sites: list[SiteName] = Field(
        default_factory=lambda: default_profile_sites(ACTOR_PROFILE_SITES),  # (fork) 顺序见 profile_order.py
        json_schema_extra=site_list_schema(ACTOR_PROFILE_SITES, ordered=True),
        description="资料来源顺序 (单源字段填空优先级); 仅演员资料来源",
    )
    profile_sites_seen: list[str] = Field(
        default_factory=lambda: [str(s) for s in default_profile_sites(ACTOR_PROFILE_SITES)],
        json_schema_extra={"x-hidden": True},
    )
    """用户已见过的默认资料来源 (内部记录, 界面不显示): ``profile_sites`` 落盘后, 此后新增的默认站不在这里就自动并入,
    在这里而不在列表里的 (用户删过) 不加回."""
    birthday_source_tiers: dict[str, BirthdayTier] = Field(
        default_factory=lambda: dict(DEFAULT_BIRTHDAY_TIERS),
        description=(
            "演员生日来源的可信度档次, 由高到低: official 片商官方页面 > personal 女优本人 X / Instagram > agency 事务所官网 > dmm_profile FANZA / DMM 女优档案 > "
            "high 高可信聚合站 > low 低可信聚合站 > wiki Wikipedia / Wikidata. 先比档次, 同档内按独立来源组多数表决; "
            "抄录站 (avwiki_perfect / sougouwiki / javdatabase 抄 minnano) 与被抄的站算同一票; official 与 wayback_official 是站类别 (全部片商官方站 / 它们的网页存档, 新增片商站自动归入), 单个站写进表里则覆盖类别; 表里没有的站按低可信. 前四档 (官方档) 只差年份时以官方为准; 单一来源与别的取值差一年以上仍转人工审"
        ),
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )

    @field_validator("birthday_source_tiers", mode="after")
    @classmethod
    def _refresh_legacy_birthday_tiers(cls, value: dict[str, BirthdayTier]) -> dict[str, BirthdayTier]:
        """存着的恰好是 12-19 之前的默认表 (官方档为空、javdb 算高可信) 就当没改过: 换成新的默认表 (用户 12-19 定的分档)."""
        return dict(DEFAULT_BIRTHDAY_TIERS) if value in (LEGACY_BIRTHDAY_TIERS, PREV_BIRTHDAY_TIERS) else value

    height_review_gap_cm: int = Field(
        default=10,
        ge=1,
        le=50,
        description=(
            "各站身高相差不到这么多厘米不进待审 (身高常被官方改、也会长高 / 有误差): 先按来源可信度分档 (官方 > 高可信 > 低可信), "
            "同档按独立来源多数, 再同票按资料来源顺序取; 相差达到这么多厘米仍进待审"
        ),
    )
    identity_min_foreign_films: int = Field(
        default=3,
        ge=1,
        le=50,
        json_schema_extra={"x-hidden": True},  # (fork) 停用了就不摆在界面上
        description="(已停用, 只为兼容旧设置保留) 旧口径按零重合的影片部数判「不是同一人」; 现在改按「官方出演者名单冲突的比例」判, 见 identity_foreign_conflict_ratio",
    )
    identity_foreign_conflict_ratio: float = Field(
        default=0.25,
        ge=0.0,
        le=1.0,
        description=(
            "资料站页面作品表里, 库里有完整官方出演者名单 (片商官网 / DMM 等) 的影片叫「可核对片」; 某部可核对片的官方名单没有这个演员、列的是库里另一位确认不是同一人的演员, 算一部冲突. "
            "冲突片数占可核对片数超过这个比例、且冲突不少于 2 部时, 判页面「不是同一人」(零重合本身不算冲突, 不进审核); 页面已有作品重合却冲突超过这个比例的, 是页面混了别人的作品, 按页面主名归属处置"
        ),
    )
    identity_short_name_min_films: int = Field(
        default=2,
        ge=1,
        le=50,
        description="(fork) 库里她的影片少于这么多部时, 短名零重合页面不按生日身高冲突判别人或待审 (片太少, 零重合说明不了什么)",
    )
    identity_birth_year_conflict: int = Field(
        default=1,
        ge=1,
        le=20,
        description="(fork) 资料站页面的生日年份与两个以上独立来源一致的年份差到这么多年算冲突 (短名零重合页面与罗马字主名页面用)",
    )
    identity_height_conflict_cm: int = Field(
        default=4,
        ge=1,
        le=30,
        description="(fork) 资料站页面的身高与两个以上独立来源一致的身高差到这么多厘米算冲突 (用处同上)",
    )
    identity_female_only_sites: list[str] = Field(
        default_factory=lambda: ["javdatabase", "avwiki_perfect", "sougouwiki", "gfriends", "av_league", "minnano"],
        description="只收录女演员的资料站: 性别未知的演员, 这些站用作品对上了身份, 就据此判为女性并记下依据",
    )
    identity_ts_genres: list[str] = Field(
        default_factory=lambda: ["ニューハーフ", "男の娘", "女装", "TS", "シーメール", "変性", "人妖", "伪娘", "变性"],
        description="官方类型标签: 演员出演的影片带这些标签 (或演员有变性 / 伪娘标记) 时, 只凭 JavLibrary 演员栏不判为女性 (该栏只列女演员, 但 TS 也会列进去)",
    )
    identity_virtual_genres: list[str] = Field(
        default_factory=lambda: ["AI生成", "AI作品", "AI", "生成AI", "AI美女", "AIグラビア"],
        description="官方类型标签: 影片带这些标签即 AI 作品, 只出演这类作品的演员判为「虚拟」(不去资料站补真人资料)",
    )
    identity_virtual_makers: list[str] = Field(
        default_factory=list, description="AI 作品专门的片商 / 厂牌名 (影片的片商与它相同即视为 AI 作品)"
    )
    identity_virtual_title_keywords: list[str] = Field(
        default_factory=lambda: ["AI生成", "AIが", "AI美女", "AIグラビア", "生成AI"],
        description="影片标题含这些关键词时视为 AI 作品",
    )
    identity_virtual_keyword_min_films: int = Field(
        default=2,
        ge=1,
        le=20,
        description="只靠标题关键词判 AI 作品 (没有官方类型标签 / 片商命中) 时, 演员至少要有几部影片命中才判为「虚拟」; 只有 1 部标题带 AI 字样的合集不会被判成虚拟",
    )
    identity_anonymous_patterns: list[str] = Field(
        default_factory=lambda: [
            r"^[A-Za-zＡ-Ｚａ-ｚ](?:[・.．･\s]?[A-Za-zＡ-Ｚａ-ｚ]){0,3}[・.．･]?\s*(?:さん|サン|ちゃん|君|くん)$"
        ],
        description="匿名占位名的正则 (如「N・Yさん」「Aさん」: 首字母加敬称): 命中的不是可识别的名字, 不刮资料、不参与合并",
    )
    identity_official_extra_min_groups: int = Field(
        default=2,
        ge=1,
        le=10,
        description="影片演员名单里, 官方来源 (DMM 等) 的出演者栏没有、而库里有的演员: 至少被这么多个非官方的独立来源组列出才保留 (默认 2, 与不看官方名单时的口径一致: 官方常只列主演, 没列不算反证)",
    )
    birthday_placeholder_cross_check: bool = Field(
        default=True,
        description="占位日期的交叉检验: 候选占位日期 (如 07-07) 只有在「同一演员在别的来源给出同年份但不同月日」的比例够高时才判为占位, 真实生日会与别的来源一致",
    )
    birthday_placeholder_cross_min_pairs: int = Field(
        default=3, ge=1, le=100000, description="交叉检验里, 候选占位日期至少要有这么多位演员同时有别的来源的生日可对照"
    )
    birthday_placeholder_cross_min_conflict_ratio: float = Field(
        default=0.6, ge=0.0, le=1.0, description="可对照的演员里「同年份但月日不同」的比例至少达到多少才判为占位"
    )
    dmm_affiliate_api_id: str = Field(
        default="",
        description="(预留) DMM アフィリエイト API 的 api_id; 目前官方出演名单走免登录的 GraphQL, 申请到 api_id / affiliate_id 后再填 (ItemList / ActressSearch)",
        json_schema_extra={"x-secret": True},
    )
    dmm_affiliate_id: str = Field(
        default="",
        description="(预留) DMM アフィリエイト API 的 affiliate_id (形如 xxxx-990); 目前不使用, 留空",
    )
    birthday_placeholder_detect: bool = Field(
        default=True,
        description=(
            "按站统计生日分布, 识别占位写法 (只知道年份时写成同一个「月-日」, 只知道年月时写成同一个「日」, 如 minnano 的 11 月 30 日): "
            "命中占位的值降精度 (整个月日是占位 -> 只记年份; 只有日是占位 -> 只记年月), 只参与年份 / 年月的表决; "
            "只有某个来源给出的、不是占位的确切日期且与表决出的年份一致, 才写完整日期"
        ),
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    birthday_placeholder_md_factor: float = Field(
        default=5.0,
        ge=1.0,
        le=1000.0,
        description="某站某个「月-日」出现次数达到均匀分布期望的这么多倍 (且不少于下面的最少次数) 就判为该站的占位日期",
    )
    birthday_placeholder_day_factor: float = Field(
        default=2.5,
        ge=1.0,
        le=1000.0,
        description="某站某个「日」(去掉已判为占位的月-日之后) 出现次数达到均匀分布期望的这么多倍就判为该站「只知道年月」的占位写法",
    )
    birthday_placeholder_min_sample: int = Field(
        default=200, ge=1, le=1_000_000, description="某站至少有这么多个完整生日才统计它的占位写法 (样本太少不判)"
    )
    birthday_placeholder_min_count: int = Field(
        default=8, ge=1, le=1_000_000, description="判为占位的「月-日」或「日」至少要出现这么多次"
    )
    birthday_placeholder_refresh_days: int = Field(
        default=7, ge=1, le=365, description="占位统计结果的缓存天数: 超过后演员刮削 / 重算时按全库快照重新统计一次"
    )
    birthday_placeholder_manual: list[str] = Field(
        default_factory=list,
        description=(
            "手工补充各站的占位写法, 每项「站点:MM-DD」(整个月日是占位, 如 minnano:11-30) 或「站点:DD」(只有日是占位, 如 minnano:30); "
            "与自动统计的结果合并生效"
        ),
        json_schema_extra=_apply(ApplyTiming.NEW_ITEMS),
    )
    image_sites: list[SiteName] = Field(
        default_factory=lambda: list(ACTOR_IMAGE_SITES),
        json_schema_extra=site_list_schema(ACTOR_IMAGE_SITES, ordered=True),
        description="头像来源顺序 (优先于资料来源附图); 仅演员头像来源",
    )
    javdb_mode: Literal["on_demand", "always"] = Field(  # (fork)
        default="on_demand",
        description=(
            "javdb 在演员刮削里的用法: on_demand = 只在其它站都没命中、缺头像、或用户手动重刮时才请求 "
            "(已有的 javdb 旧快照照常参与); always = 每次都请求 (旧行为)"
        ),
    )
    fill_only_mode: Literal["on_demand", "always"] = Field(  # (fork)
        default="on_demand",
        description=(
            "只填空来源 avwiki_perfect 在演员刮削里的用法 (它与 sougouwiki 同在 seesaawiki.jp, 主机串行限速): "
            "on_demand = 只在其它站和库里合起来档案字段 (生日 / 身高 / 三围 / 罩杯) 仍有空、其它站取值互相矛盾、某个字段只有一个独立来源给值、或手动重刮 / 补抓时才请求 "
            "(已有的旧快照照常参与); always = 每次都请求 (旧行为)"
        ),
    )
    cache_max_age_days: int = Field(
        default=30,
        ge=0,
        description=(
            "演员刮削复用库里站点快照 (use_cache 含 metadata) 的最长天数: 某个站的快照超过这么久就对这个站重新请求 "
            "(请求不到仍退回旧快照), 没超过就复用、不请求. 快照时间优先取第一层来源库 (sources.db) 当前快照的取得时间, "
            "没有就看快照自带的取得时间, 都没有按过期算. 0 = 不看时间 (只要有快照就复用, 旧行为). "
            "离线重算身份 (offline) 与手动选的强制刷新不受它影响. 它也是站点对某位演员答「没有」后不再问的期限和启动补排的间隔 (0 时按 30 天)"
        ),
    )
    identity_name_link_min: int = Field(  # (fork) 清单 E-21
        default=2,
        ge=1,
        le=20,
        description="页面上展示名以外的名字, 与展示名的联系 (同页列名的独立来源组、官方署名括号、影片交替署名) 够这么多处才照用",
    )
    off_era_before_days: int = Field(  # (fork) 清单 E-21
        default=365, ge=1, le=36500, description="单一来源署名: 本片比她已知最早作品早这么多天以上算年代对不上, 待审"
    )
    off_era_after_days: int = Field(  # (fork) 清单 E-21
        default=1825, ge=1, le=36500, description="单一来源署名: 本片比她已知最晚作品晚这么多天以上算年代对不上, 待审"
    )
    overview_min_sentences: int = Field(  # (fork) 清单 E-21
        default=3,
        ge=1,
        le=100,
        description="minnano 简介没有经历句时, 以句号结尾的句子不到这么多句算不成介绍",
    )
    overview_paragraph_chars: int = Field(  # (fork) 清单 E-21
        default=80, ge=1, le=2000, description="简介去掉首尾空白后达到这么多字算有成段内容"
    )
    recut_prefix_ratio: float = Field(  # (fork) 清单 E-21
        default=0.9,
        gt=0,
        le=1,
        description="认再版: 同番号前缀里查得明的收录关系这么大比例以上是切自旧作时, 查不到的作品也按再版算",
    )
    recut_prefix_min_samples: int = Field(  # (fork) 清单 E-21
        default=5, ge=1, le=10000, description="认再版: 上一项至少要有这么多例查得明的收录关系才作数"
    )
    reissue_prefix_ratio: float = Field(  # (fork) 清单 E-21
        default=0.5,
        gt=0,
        le=1,
        description="认再版: 同番号前缀里认出的再版占这么大比例以上时, 这个前缀其余作品也不作依据",
    )
    reissue_prefix_min_works: int = Field(  # (fork) 清单 E-21
        default=10, ge=1, le=10000, description="认再版: 上一项认出的再版至少要有这么多部才作数"
    )
    repost_gap_days: int = Field(  # (fork) 清单 E-21
        default=200,
        ge=1,
        le=3650,
        description=(
            "定演员现名时认「重新上架」: 同一番号、片名对得上的作品, 别的来源写的发行日期早这么多天以上时, "
            "按最早的那个日期算这部作品的使用时间"
        ),
    )
    name_period_gap_days: int = Field(  # (fork) 清单 E-21
        default=365,
        ge=1,
        le=3650,
        description=(
            "定演员现名时: 同一名字相邻两部单人作品相隔这么多天以内算连续在用; 更久之后又署上的另算一段. "
            "两个名字的时间段有交集即重叠 (不改名, 进待审)"
        ),
    )
    retry_exhausted_days: int = Field(  # (fork) 清单 E-21
        default=7,
        ge=1,
        le=365,
        description="演员某个站请求一直失败、密排的次数 (1 小时 / 6 小时) 用完后, 每隔这么多天再试一次",
    )
    misfiled_merge_min_films: int = Field(  # (fork) 清单 E-21
        default=2,
        ge=1,
        le=100,
        description=(
            "撤回靠错挂的片做成的自动合并: 合并依据的重合作品里, 来源署着被并那一位的不到这么多部才算依据不成立"
        ),
    )
    costar_oldest_margin_days: int = Field(  # (fork) 清单 E-21
        default=31,
        ge=0,
        le=3650,
        description=(
            "核对共演时, 本片发行日比演员作品表里最早的作品还早这么多天以上, 表里的同番号不算本片 (只对按时间分页的站)"
        ),
    )
    download_images: bool = True
    auto_scrape: bool = True
    """影片刮削成功后自动入队该片演员的 ACTOR_SCRAPE; 已刮过的 Actor 跳过."""

    auto_push: bool = Field(default=False, description="演员刮削成功后自动将该演员推送到媒体服务器")
    """媒体服务器未配置时静默跳过."""

    withdraw_untrusted: bool = Field(  # (fork)
        default=True,
        description=(
            "演员刮削时某个站被判身份不可信 (没有作品证据且页面主名无佐证 / 疑似错人 / 同名异人) 后, "
            "把这个站此前写进演员档案的别名与字段 (生日、身材、简介等) 撤回: 别名移出, 字段回退到可信来源或清空; "
            "原值记在纠正记录里可还原, 锁定的字段与别名不动. 关闭则只是本次不采用, 旧值留着"
        ),
    )

    defer_slow_sites: bool = Field(  # (fork)
        default=True,
        description=(
            "演员刮削里 javdb 这类按账号限速的站排队等许可超过下面的秒数时, 先完成别的站并保存, 不再等它: "
            "javdb 记成没取到 (原因 queue_timeout), 另排一个低优先级的补抓任务, 之后只请求它 (其它站用已存的快照), "
            "它独有的别名与性别照样补上. 关闭则一直等 (旧行为)"
        ),
    )
    defer_max_wait_seconds: int = Field(  # (fork)
        default=20,
        ge=1,
        le=600,
        description="演员刮削里按账号限速的站累计排队满这么多秒就改为稍后补抓 (「先完成别的站」开着时才用; 搜到演员页后取详情页不受它限制)",
    )

    gfriends_repo: str = Field(
        default="https://github.com/gfriends/gfriends",
        description="gFriends GitHub 仓库 URL",
        json_schema_extra={"x-secret": "url"},
    )

    @field_validator("birthday_placeholder_manual")
    @classmethod
    def _placeholder_manual(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for item in v:
            site, sep, rule = item.strip().partition(":")
            site, rule = site.strip(), rule.strip()
            if not sep or not site:
                raise ValueError(f"占位写法要写成「站点:MM-DD」或「站点:DD」: {item}")
            if re.fullmatch(r"\d{1,2}-\d{1,2}", rule):
                month, day = (int(x) for x in rule.split("-"))
                if not (1 <= month <= 12 and 1 <= day <= 31):
                    raise ValueError(f"无效的月-日: {item}")
                rule = f"{month:02d}-{day:02d}"
            elif re.fullmatch(r"\d{1,2}", rule) and 1 <= int(rule) <= 31:
                rule = f"{int(rule):02d}"
            else:
                raise ValueError(f"占位写法只能是 MM-DD 或 DD: {item}")
            entry = f"{site}:{rule}"
            if entry not in out:
                out.append(entry)
        return out

    @field_validator("profile_sites")
    @classmethod
    def _actor_profile_sites(cls, v: list[SiteName]) -> list[SiteName]:
        return assert_sites_allowed(v, frozenset(ACTOR_PROFILE_SITES), field="profile_sites")

    @field_validator("birthday_source_tiers", mode="before")
    @classmethod
    def _merge_birthday_tiers(cls, v: Any) -> Any:
        """落盘的档次表与默认表合并 (保存的值覆盖默认, 此后新增的站自动有默认档次); 键限定为演员资料站, 不认识的键记 warning 后忽略."""
        if not isinstance(v, dict):
            return v
        allowed = {str(site) for site in ACTOR_PROFILE_SITES} | set(BIRTHDAY_CATEGORY_KEYS)
        derived = STUDIO_OFFICIAL_SITES | OFFICIAL_ARCHIVE_SITES
        kept: dict[str, Any] = {}
        for key, tier in v.items():
            name = _site_value(key)
            if name in allowed:
                kept[name] = tier
            elif name in derived:
                # 旧版把片商站逐个写进默认表 (值都是 official): 与类别一致的当没改过, 丢掉让类别生效; 用户改过的当单站覆盖留下.
                if tier != "official":
                    kept[name] = tier
            elif name not in _WARNED_TIER_SITES:
                _WARNED_TIER_SITES.add(name)  # 同一个未知键只在它出现 (设置改动) 时记一次, 不随每次加载重复
                logger.warning("birthday_source_tiers: unknown site ignored", site=name)
        if {_site_value(key): tier for key, tier in v.items()} in (LEGACY_BIRTHDAY_TIERS, PREV_BIRTHDAY_TIERS):
            return dict(DEFAULT_BIRTHDAY_TIERS)  # 存着的恰好是旧默认表: 当没改过, 用新的默认表
        return {**DEFAULT_BIRTHDAY_TIERS, **kept}

    @field_validator("image_sites")
    @classmethod
    def _actor_image_sites(cls, v: list[SiteName]) -> list[SiteName]:
        return assert_sites_allowed(v, frozenset(ACTOR_IMAGE_SITES), field="image_sites")


class SemanticConfig(SettingsModel):
    """封面与剧照语义检索. 模型身份由 ``semantic/models.py`` 的清单决定, 不随配置变化."""

    auto_maintain: bool = Field(default=False, description="条目图片变化后立即增量索引; 打开时视觉模型常驻")


class RatingMode(StrEnum):
    """综合评分的取值方式."""

    WEIGHTED = "weighted"
    PRIORITY = "priority"


class RatingConfig(SettingsModel):
    """影片综合评分. 派生值只在写入元数据与本 section 变化时重算, 契约见 docs/dev/data-model.md."""

    mode: RatingMode = Field(
        default=RatingMode.WEIGHTED,
        description="综合: 各来源按评分人数加权并做贝叶斯修正; 按优先级: 只取字段优先级最高来源的评分",
    )
    prior_mean: float = Field(default=5.0, ge=0, le=10, description="先验均分 (0-10), 评分人数不足时综合分向它靠拢")
    min_votes: int = Field(default=10, ge=0, description="贝叶斯修正的先验权重 (等效票数); 0 表示不修正")
    assumed_votes: int = Field(default=20, ge=1, description="来源不提供评分人数时按多少人计")
    max_votes_per_site: int = Field(
        default=100, ge=0, description="单个来源计入加权的人数上限, 避免大站压过其余来源; 0 表示不封顶"
    )


class FeatureTagsConfig(SettingsModel):
    """功能标签: 某项功能按名称占用的用户标签, 键是功能标识, 值是标签名.

    名称只是锚点: 改名不重命名既有标签, 也不迁移已有标记, 之后的操作落在新名上.
    """

    favorite: str = Field(default="收藏", description="影片与演员收藏写入的用户标签名")

    @field_validator("favorite")
    @classmethod
    def _require_name(cls, value: str) -> str:
        """去掉首尾空白后必须非空: 空名解析不出任何标签, 也不能表达「关闭」."""
        name = value.strip()
        if not name:
            raise ValueError("功能标签名不能为空")
        return name


class CompletenessConfig(SettingsModel):
    """影片信息完整度: 哪些项算「必需」. 片库的「缺必需项」「来源没有」筛选、卡片标记与自动联网补查按它算."""

    required: list[CompletenessItem] = Field(
        default_factory=lambda: [
            CompletenessItem.TITLE,
            CompletenessItem.PLOT,
            CompletenessItem.RELEASE,
            CompletenessItem.RUNTIME,
            CompletenessItem.STUDIO,
            CompletenessItem.ACTORS,
            CompletenessItem.TAGS,
            CompletenessItem.THUMB,
            CompletenessItem.POSTER,
        ],
        description="必需的信息项; 缺其中任何一项的影片算信息不完整",
    )

    @field_validator("required")
    @classmethod
    def _dedupe(cls, value: list[CompletenessItem]) -> list[CompletenessItem]:
        return list(dict.fromkeys(value))


class LibraryDefaultsConfig(SettingsModel):
    """新建媒体库表单的默认路径模板. None 表示沿用内置默认; 只影响表单预填, 不改既有媒体库."""

    video_template: str | None = Field(default=None, description="视频路径模板")
    thumb_template: str | None = Field(default=None, description="缩略图路径模板")
    poster_template: str | None = Field(default=None, description="海报路径模板")
    fanart_template: str | None = Field(default=None, description="背景图路径模板")
    extrafanart_template: str | None = Field(default=None, description="剧照目录模板")
    extrafanart_name_template: str | None = Field(default=None, description="剧照文件名模板")
    nfo_template: str | None = Field(default=None, description="NFO 路径模板")
    trailer_template: str | None = Field(default=None, description="预告片路径模板")
    subtitle_template: str | None = Field(default=None, description="字幕路径模板")

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_subtitle_default(cls, data: Any) -> Any:
        """旧默认字幕模板 (字幕名取源文件名, 视频带 -C 改名后字幕失配) 恰好原样出现时换成新默认.

        配置没有版本号, 这里按等值替换: 用户自定义过的值不会等于旧默认, 不受影响.
        字面量写死而不引用 organize 常量, 避免迁移依据随常量再改而漂移.
        """
        if isinstance(data, dict) and data.get("subtitle_template") == "{link_dir}/{raw_srt_name}.{ext}":
            return {**data, "subtitle_template": "{link_dir}/{video_name}{srt_suffix}.{ext}"}
        return data


class UiFeature(StrEnum):
    """(fork) 设置里可隐藏入口的上游功能. 只影响界面入口, 接口与页面本身不变; 插件页不在其内."""

    AGENT = "agent"
    FEEDS = "feeds"
    SAVED_QUERIES = "saved_queries"
    MANUAL = "manual"
    COMMENTS = "comments"
    PLAYBACK = "playback"


class UiConfig(SettingsModel):
    """(fork) 界面显示: 勾掉不用的上游功能后, 导航项与页面内入口隐藏, 默认全部显示; 预告片点开时要不要出声."""

    hidden_features: list[UiFeature] = Field(
        default_factory=list,
        description="隐藏入口的功能: 助理对话、订阅、查询预设、手册、评论、在线播放. 只隐藏入口, 不删功能也不关接口",
    )
    trailer_muted: bool = Field(
        default=True,
        description="预告片点开时先静音, 播放中可以随时打开声音. 关闭 = 按上次的音量播放",
    )
    cover_marks: list[CoverMarkStyle] = Field(
        default_factory=list,
        max_length=500,
        json_schema_extra={"x-hidden": True},
        description="封面标记: 每个标记改过的显示、位置、大小、字体与颜色, 没列出的用默认. 在「封面标记」页里改",
    )

    @field_validator("hidden_features")
    @classmethod
    def _dedupe_features(cls, value: list[UiFeature]) -> list[UiFeature]:
        return list(dict.fromkeys(value))

    @field_validator("cover_marks")
    @classmethod
    def _merge_cover_marks(cls, value: list[CoverMarkStyle]) -> list[CoverMarkStyle]:
        return merge_duplicate_marks(value)


class AccessConfig(SettingsModel):
    """(fork) 谁能打开本服务: 本机永远可以, 别的设备须在 ``allowed_networks`` 的网段里. 判定见 ``api/client_access.py``."""

    allowed_networks: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_NETWORKS),
        json_schema_extra={"x-long": True},
        description="允许访问的网段 (如 192.168.0.0/16, 也可以写单个地址). 本机永远可以访问; 不在这些网段里的设备打开页面、调用接口都会被拒绝. 留空 = 只有本机能用. 改完立即生效",
    )

    allowed_hosts: list[str] = Field(
        default_factory=list,
        json_schema_extra={"x-long": True},
        description="访问地址里允许出现的主机名 (防别的网页借域名指到本机). localhost、IP 地址和本机电脑名不用写; 用域名或别的名字打开本服务 (如反向代理) 时加在这里. 改完立即生效",
    )
    ui_session_days: int = Field(default=30, ge=1, le=365, description="浏览器配对后多少天不用就失效 (用着会自动续期)")
    ui_session_max: int = Field(
        default=20, ge=1, le=200, description="最多同时保留几个已配对的浏览器; 超出时撤掉最久没用的"
    )
    ui_launch_nonce_seconds: int = Field(
        default=120, ge=30, le=900, description="本机拉起配对页的一次性链接多少秒内有效"
    )
    ui_launch_interval_seconds: int = Field(default=10, ge=1, le=600, description="本机拉起配对页至少间隔多少秒")
    ui_pair_request_minutes: int = Field(
        default=10, ge=1, le=60, description="另一台设备申请配对的 6 位码多少分钟内有效"
    )
    ui_pending_limit: int = Field(default=3, ge=1, le=20, description="同时最多几个没完成的配对链接或配对申请")
    ui_approve_max_failures: int = Field(default=10, ge=3, le=50, description="输错配对码几次后锁定批准")
    ui_approve_lock_minutes: int = Field(
        default=10, ge=1, le=240, description="输错配对码锁定多少分钟 (也是累计错误次数的时间窗)"
    )
    unattended_default_hours: int = Field(default=12, ge=1, le=168, description="打开无人模式时默认选中的时长 (小时)")

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _normalize_allowed_hosts(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        return list(dict.fromkeys(_normalize_host(item) for item in value if not isinstance(item, str) or item.strip()))

    @field_validator("allowed_networks", mode="before")
    @classmethod
    def _normalize_networks(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        return normalize_networks(value)


class SeriesShelfConfig(SettingsModel):
    """(fork) 系列的显示: 片库「系列」页签海报模式 (每个系列一行, 放不下时左右翻) 与系列封面, 由前端读取; ``min_films`` 由后端读取."""

    min_films: int = Field(default=2, ge=1, le=5, description="系列至少有几部影片才算启用")  # (fork, Q576)

    mosaic_cover: bool = Field(
        default=True,
        description="系列封面用最新 4 部拼成 2x2 (分类页与系列补全的海报); 不足 4 部或关闭时显示最新一部",
    )
    edge_hover_flip: bool = Field(
        default=False,
        description="鼠标停在一行最左或最右那部影片上一段时间后自动往前 / 往后翻; 关闭时只有两边的箭头区能翻",
    )
    edge_hover_seconds: int = Field(
        default=3,
        ge=1,
        le=30,
        json_schema_extra={"x-visible-when": {"field": "edge_hover_flip", "in": ["true"]}},
        description="停多少秒才开始自动翻 (停在两边的箭头区上不用等)",
    )


class CommunityCastConfig(SettingsModel):
    """(fork) FC2 社区记载 (``community_cast/``) 的界面选项."""

    open_fc2_page: bool = Field(
        default=True,
        description="演员页的 FC2 作品编号, 片库里没有的点击时在新标签页打开 FC2 官方商品页; 片库里有的仍进影片页",
    )


class PerformerFlagConfig(SettingsModel):
    """(fork) 变性/伪娘类演员 (ニューハーフ / 男の娘 / 女装子) 标记: 名单来源同步与判定. 只标记、提示与筛选, 不删片、不弃置."""

    enabled: bool = Field(
        default=True,
        description="启用标记: 同步名单来源、刮削保存后重算标记; 关闭后不再请求名单来源也不再重算, 已有标记保留",
    )
    av_somurie: bool = Field(default=True, description="使用 av-somurie 的演员名单与出演作品 (WordPress 公开接口)")
    nhpedia: bool = Field(default=True, description="使用 NHpedia 的演员名单、别名与作品 (逐个演员页, 分批取)")
    av_somurie_min_kept_ratio: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "av-somurie 这次拿到的演员分类数、全量对账重新见到的已登记出处数, 低于库里现有的这个比例时当作接口异常, "
            "不据此标移除; 0 = 只挡一个都没拿到"
        ),
    )
    auto_sync: bool = Field(
        default=True, description="按「同步间隔」自动同步名单来源; 关闭后只在手动点「立即同步」时同步"
    )
    sync_interval_days: int = Field(default=7, ge=1, le=365, description="自动同步的间隔 (天)")
    nhpedia_pages_per_run: int = Field(
        default=150,
        ge=1,
        le=2000,
        description="NHpedia 每次同步最多取多少个演员页 (每页间隔不小于 10 秒; 首次要分多次取完)",
    )
    nhpedia_refresh_days: int = Field(default=30, ge=1, le=365, description="NHpedia 演员页取过之后多少天再取一次")
    recompute_min_interval_minutes: int = Field(
        default=10,
        ge=1,
        le=1440,
        description="刮削 / 改别名之后重算标记的最短间隔 (分钟): 期间的变动只记「待重算」, 到点合成一次全量重算",
    )
    recompute_max_wait_hours: int = Field(
        default=72,
        ge=1,
        le=720,
        description="有刮削在排队或运行时重算先等着; 等超过这么多小时就照样重算",
    )
    min_common_works: int = Field(
        default=2,
        ge=1,
        le=20,
        description="按作品确认演员时, 名单条目与这位演员至少要有几部共同作品 (只有 1 部多半是同台合演, 不是同一个人)",
    )
    min_common_ratio: float = Field(
        default=0.3,
        ge=0.0,
        le=1.0,
        description="共同作品占「名单条目所列作品数」与「库内这个名字的出演作品数」中较小者的最低比例",
    )
    small_entry_max_works: int = Field(
        default=2,
        ge=0,
        le=10,
        description="名单条目只列这么多部及以下作品时, 改按「主名完全一致 (不能靠别名) 且所列作品全部重合」确认",
    )
    short_name_max_len: int = Field(
        default=2,
        ge=0,
        le=6,
        description="只同名、没有作品证据时, 名字 (去空格后) 不超过这么多字的视为短名 / 常见名, 不提示",
    )


class CompilationConfig(SettingsModel):
    """(fork) 合集识别: 找出短片合并、精选总集编与重新剪辑, 以及它们各收录了哪些片."""

    enabled: bool = Field(default=True, description="启用合集识别: 片库有新片或每隔一天重算一次; 关闭后已有结果保留")
    lookup: bool = Field(
        default=True,
        description="到 avbase 补查片库里还不知道收录关系的影片, 顺带给封面偏小的影片找 DUGA 的大封面; 关闭后只用刮削时已取到的数据",
    )
    lookup_requests: int = Field(
        default=300, ge=1, le=5000, description="每次补查约发多少个请求 (每个间隔约 6 秒), 满了就停; 没查完的下次接着查"
    )
    folder: str = Field(
        default="",
        description=(
            "整理时, 没有系列的总集编放进哪个文件夹, 不分 2D、VR、FC2、素人. 还不是媒体库时, 第一次整理会按来源库的模板建一个. "
            "没填时照常按单集或系列放. 只对整理方式是「移动」的媒体库有效"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    series_folder: str = Field(
        default="",
        description="整理时, 属于某个系列的总集编放进哪个文件夹, 里面先按系列名分. 没填时放进上面那个文件夹",
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    discard_folder: str = Field(
        default="",
        description=(
            "整理时, 内容已在库、可弃置候选的单集片放进哪个文件夹, 例如建一个「待弃置单集」文件夹. "
            "只放可弃置候选; 内容相同的两部都留在原处. 只移动, 不删除, 弃置仍由你决定. 没填时照常放. 只对整理方式是「移动」的媒体库有效"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    discard_series_folder: str = Field(
        default="",
        description=(
            "整理时, 属于某个系列的可弃置候选放进哪个文件夹, 例如建一个「待弃置系列」文件夹. "
            "只放可弃置候选; 内容相同的两部都留在原处. 没填时放进上面那个文件夹"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    folder_kinds: list[CompilationKind] = Field(
        default_factory=lambda: [CompilationKind.CLIPS, CompilationKind.SELECTION],
        description=(
            "哪几种算总集编, 要单独放: clips 短片合并 / selection 精选总集编 / recut 重新剪辑. 115 归档的「只收总集编」也按它. "
            "重新剪辑不在这里时照单集、系列放; 是可弃置候选的进待弃置"
        ),
    )

    sound_take: bool = Field(
        default=True,
        description=(
            "转码时取声纹: 影片转好以后, 读一遍本机的成品取出声纹 (一部约 1 分钟, 不用显卡, 不用 AI), 失败了也不影响转码. "
            "两部片的声纹能比出一部是不是收录了另一部"
        ),
    )
    sound_find: bool = Field(
        default=True, description="取完声纹自动和可能有收录关系的片比一次. 关着时只在详情页点「用声纹重新核对」才比"
    )
    sound_fill: SoundScope = Field(
        default=SoundScope.RELATED,
        description=(
            "给片库里现有的影片补取声纹: off 不补 / related 只补总集编和可能收录在里面的片 / all 全部. "
            "每部要把视频文件从头到尾读一遍, 1080p 一部约 1–2 分钟; 一万部左右的片库全部补取要连续读一周以上, 声纹约占 35 GB"
        ),
    )
    sound_hours_start: int = Field(default=2, ge=0, le=23, description="补取声纹从几点开始")
    sound_hours_end: int = Field(
        default=8, ge=0, le=23, description="补取声纹到几点为止. 和开始的时间相同 = 全天都可以"
    )
    list_in_plot: bool = Field(
        default=False,
        description="NFO 的简介末尾写上收录了哪些番号, Emby 里就能看到. 只写网站写明的和已证实的, 不写推断的",
    )

    @field_validator("folder", "series_folder", "discard_folder", "discard_series_folder")
    @classmethod
    def _strip_folder(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _folders_apart(self) -> Self:
        named = (
            ("总集编", self.folder),
            ("总集编系列", self.series_folder),
            ("待弃置", self.discard_folder),
            ("待弃置系列", self.discard_series_folder),
        )
        for (first, one), (second, other) in combinations([item for item in named if item[1]], 2):
            if path_is_under(one, other) or path_is_under(other, one):
                raise ValueError(f"「{first}」与「{second}」的文件夹不能相同, 也不能一个在另一个里面")
        return self


class SeriesImageInterval(StrEnum):
    """(fork) 系列补全下图的等待方式."""

    FIXED = "fixed"
    RANDOM = "random"


class SeriesImageDownload(SettingsModel):
    """(fork) 系列补全刷新时从一个网站下作品封面与剧照的节奏."""

    parallel: bool = Field(default=False, description="几部作品同时下; 关闭时一部一部下")
    workers: int = Field(default=4, ge=2, le=16, description="多线程时同时下几部作品; 关闭多线程时不用")
    interval: SeriesImageInterval = Field(
        default=SeriesImageInterval.FIXED, description="每张图下载前的等待: 固定秒数, 或在两个秒数之间随机取"
    )
    interval_s: float = Field(default=0.0, ge=0.0, le=60.0, description="固定等待的秒数; 随机时是下限. 0 = 不等")
    interval_max_s: float = Field(default=0.0, ge=0.0, le=60.0, description="随机等待的上限秒数; 固定时不用")

    @model_validator(mode="after")
    def _check_random_range(self) -> Self:
        if self.interval is SeriesImageInterval.RANDOM and self.interval_max_s < self.interval_s:
            raise ValueError("随机等待的上限不能小于下限")
        return self


SERIES_IMAGE_SITES: tuple[SiteName, ...] = (SiteName.DMM, SiteName.MGSTAGE)
"""(fork) 系列补全图片来自哪些网站 (DMM 一览与 r18 行的图都在 DMM 图床, MGSTAGE 一览的图在 MGSTAGE 图床)."""


def _default_series_image_download() -> dict[str, SeriesImageDownload]:
    return {str(site): SeriesImageDownload(parallel=True) for site in SERIES_IMAGE_SITES}


class SeriesCatalogConfig(SettingsModel):
    """(fork) 系列补全."""

    image_download: dict[str, SeriesImageDownload] = Field(
        default_factory=_default_series_image_download,
        description="刷新清单时各网站下作品图片的节奏; 实际速度还受「按主机限速」约束 (图床默认每秒 5 次)",
        json_schema_extra={"x-frozen-keys": True},
    )
    """键固定为 ``SERIES_IMAGE_SITES``: 缺的补默认 (多线程), 未知键丢弃. 以后接入的来源默认一部一部下 (``SeriesImageDownload()``)."""

    @field_validator("image_download", mode="before")
    @classmethod
    def _complete_image_download(cls, v: Any) -> Any:
        return _complete_frozen_dict(v, _default_series_image_download())

    def pace(self, site: str) -> SeriesImageDownload:
        """``site`` 的下图节奏; 没登记的网站一部一部下、不等."""
        return self.image_download.get(site) or SeriesImageDownload()


class JavlibrarySyncConfig(SettingsModel):
    """(fork) JavLibrary 状态同步: 读账号的三份清单, 与本地对出差异, 按用户的决定写账号."""

    enabled: bool = Field(
        default=False,
        json_schema_extra={"x-hidden": True},  # 在「JavLibrary 同步」面板里用开关改, 不进通用表单
        description="总开关. 关闭时不读也不写 JavLibrary (含定时同步); 写接口的参数对应关系实测核对之前保持关闭",
    )
    include_deleted: bool | None = Field(
        default=None,
        json_schema_extra={"x-hidden": True},
        description="已停用 (账号写入改为逐条审批差异, 用户 12-28); 保留只为读旧配置",
    )
    interval_min_s: int = Field(default=15, ge=5, le=3600, description="写入时每部片之间间隔的下限 (秒, 随机取值)")
    interval_max_s: int = Field(default=30, ge=5, le=3600, description="写入时每部片之间间隔的上限 (秒, 随机取值)")
    list_interval_min_s: int = Field(default=5, ge=2, le=3600, description="读取清单翻页的间隔下限 (秒, 随机取值)")
    list_interval_max_s: int = Field(default=10, ge=2, le=3600, description="读取清单翻页的间隔上限 (秒, 随机取值)")
    cron: str = Field(
        default="0 4 * * *", description="定时同步的 cron (本机时间, 5 段); 默认每天凌晨 4 点. 总开关关闭时不触发"
    )

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        text = value.strip()
        if not croniter.is_valid(text):
            raise ValueError(f"无效的 cron 表达式: {value}")
        return text

    @model_validator(mode="after")
    def _ordered_intervals(self) -> Self:
        if self.interval_max_s < self.interval_min_s:
            raise ValueError("interval_max_s 不能小于 interval_min_s")
        if self.list_interval_max_s < self.list_interval_min_s:
            raise ValueError("list_interval_max_s 不能小于 list_interval_min_s")
        return self


class ForumConfig(SettingsModel):
    """(fork) 论坛下载 (x1080x / x999x): 按番号搜帖、下载附件、抽出链接清单. 登录态在专属的浏览器配置目录里, 不进设置."""

    window_check_seconds: float = Field(
        default=0.25, ge=0.08, le=10, description="论坛浏览器窗口移到屏幕外之后, 每隔多少秒检查一次"
    )  # (fork, Q576)

    enabled: bool = Field(
        default=False,
        description="总开关. 关闭时不读也不请求论坛 (含每天北京时间 0:10 的定时任务); 登录窗口不受它限制",
    )
    base_url: str = Field(
        default="https://www.x999x.me",
        json_schema_extra={"x-secret": "url"},
        description="论坛地址 (站点换域名时改)",
    )
    login_username: str | None = Field(
        default=None,
        description="登录窗口自动填写的用户名; 不用于后台任务",
        json_schema_extra={"x-secret": True, "x-secret-bound-to": ["base_url", "proxy"]},
    )
    login_password: str | None = Field(
        default=None,
        description="登录窗口自动填写的密码; 不用于后台任务",
        json_schema_extra={"x-secret": True, "x-secret-bound-to": ["base_url", "proxy"]},
    )
    daily_limit_per_board: int = Field(
        default=55,
        ge=0,
        le=1000,
        description="每个板块每天自动下载的次数上限 (站方每板块每天 55 次, 北京时间 0 点重置); 0 = 不下载也不搜索 (任务直接跳过, 不发请求)",
    )
    cron: str = Field(
        default="10 16 * * *",
        description="定时搜索的 cron (5 段); 按本机时间还是 UTC 看 cron_local. 总开关关闭时不触发",
    )
    cron_local: bool = Field(
        default=False,
        description="定时搜索的 cron 按本机时间写 (跟随夏令时); 关 = 按 UTC. 新装默认开, 每天 04:00",
    )
    request_gap_min_s: int = Field(default=15, ge=5, le=3600, description="两次页面请求之间间隔的下限 (秒, 随机取值)")
    request_gap_max_s: int = Field(default=30, ge=5, le=3600, description="两次页面请求之间间隔的上限 (秒, 随机取值)")
    search_min_interval_s: int = Field(
        default=30,
        ge=0,
        le=600,
        description="两次搜索之间至少间隔多少秒 (站方每搜一次要冷却 30 秒到 2 分钟); 与上面的随机间隔取较长者",
    )
    search_cooldown_default_s: int = Field(
        default=120,
        ge=10,
        le=600,
        description="搜索被冷却、但页面没写要等几秒时的等待秒数 (之后只重试一次)",
    )
    search_cooldown_max_s: int = Field(
        default=180,
        ge=10,
        le=600,
        description="搜索冷却等待的封顶秒数 (页面写的秒数再加几秒余量, 超过它按它等)",
    )
    source_priority: list[ForumSource] = Field(
        default_factory=lambda: [
            ForumSource.SUBTITLE,
            ForumSource.MAGNET,
            ForumSource.ED2K_115_VIDEO,
            ForumSource.ED2K_115_ARCHIVE,
            ForumSource.BAIDU_QR,
            ForumSource.BAIDU_LINK,
            ForumSource.FICHIER,
        ],
        description="链接来源的优先级 (靠前的优先); 下载页的「只显示第一个有结果的源」按这个顺序取",
        json_schema_extra={"x-ordered": True},
    )
    post_order: ForumPostOrder = Field(
        default=ForumPostOrder.QUALITY_FIRST,
        description="下载页里同一番号的几个帖子怎么排, 论坛自动下载也按这个次序花次数: quality_first = 清晰度高的在前 (按下面的清晰度优先级), 同清晰度有字幕的在前 (默认); subtitle_first = 有外挂字幕的帖子在前. 外挂字幕文件两种顺序下都保留",
    )
    quality_priority: list[ForumQuality] = Field(
        default_factory=lambda: [
            ForumQuality.Q8K_60FPS,
            ForumQuality.Q8K,
            ForumQuality.Q4K_60FPS,
            ForumQuality.Q4K,
            ForumQuality.Q1440P_60FPS,
            ForumQuality.Q1440P,
            ForumQuality.Q1080P_60FPS,
            ForumQuality.Q1080P,
            ForumQuality.Q720P_60FPS,
            ForumQuality.Q720P,
            ForumQuality.UNKNOWN,
        ],
        description="帖子清晰度的优先级 (靠前的优先, 从帖子标题里的 8K / 4K / 1440P (2K) / 1080P / 720P 与 60FPS 标记判断); 没列出的排在最后, 标题里没有标记的算「未知」",
        json_schema_extra={"x-ordered": True},
    )
    stop_min_quality: ForumQuality = Field(
        default=ForumQuality.Q1080P,
        description="追踪的停止条件之一: 论坛链接 / 片库里的视频至少达到这个清晰度才算「够了」(60 帧不另算, 同一档); 只找到更低画质的继续每周搜到截止. 片库里已有达到目标的视频也自动停止追踪",
    )
    stop_require_subtitle: bool = Field(
        default=True,
        description="追踪的停止条件之一: 是否还要有中文字幕 (论坛有外挂字幕文件或标题标明中字; 片库里视频带中字). 关掉就只看清晰度",
    )
    window_mode: ForumWindowMode = Field(
        default=ForumWindowMode.OFFSCREEN,
        description="后台任务的浏览器窗口: offscreen = 有窗口但放在屏幕外 (站点的人机验证在无头模式下过不去); visible = 显示在屏幕上; headless = 无头",
    )
    idle_minutes: int = Field(
        default=0,  # (fork, Q588) 搜索由点击 / 定时触发, 不按「离开电脑」
        ge=0,
        le=240,
        description="Windows 上「屏外」模式的后台任务只在你离开电脑这么多分钟之后才启动浏览器 (启动与过人机验证的十几秒里窗口会出现在屏幕右下角并抢走前台); 默认 0 = 搜索由点击或定时触发, 不要求离开电脑 (锁屏或全屏时仍然推迟). 大于 0 时没到就推迟, 15 分钟后自动再试 (手动「立即搜索」也一样)",
    )
    keepalive_hours: int = Field(
        default=24,
        ge=0,
        le=720,
        description="保持登录: 登录着、超过这么多小时没用过论坛时, 开一次会员页续期 (不搜不下). 0 = 不续期",
    )
    keepalive_idle_minutes: int = Field(
        default=10,
        ge=1,
        le=240,
        description="保持登录续期只在你离开电脑这么多分钟之后才做 (续期会开浏览器窗口); 与上面「离开电脑多久后才跑」取较长者, 锁屏或全屏时照常推迟; 屏幕上可见的窗口模式下续期也改用屏外窗口",
    )
    keepalive_retry_minutes: int = Field(
        default=60, ge=5, le=1440, description="保持登录续期没做成时, 隔这么多分钟再试"
    )
    proxy: str | None = Field(
        default=None,
        json_schema_extra={"x-secret": "url"},
        description="论坛专用代理; 空 = 直连 (这个站平时就是直连访问)",
    )

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        text = value.strip()
        if not croniter.is_valid(text):
            raise ValueError(f"无效的 cron 表达式: {value}")
        return text

    @field_validator("source_priority")
    @classmethod
    def _unique_sources(cls, value: list[ForumSource]) -> list[ForumSource]:
        if len(set(value)) != len(value):
            raise ValueError("source_priority 里的来源不能重复")
        return value

    @field_validator("quality_priority")
    @classmethod
    def _unique_qualities(cls, value: list[ForumQuality]) -> list[ForumQuality]:
        if len(set(value)) != len(value):
            raise ValueError("quality_priority 里的清晰度不能重复")
        return value

    @model_validator(mode="after")
    def _ordered_gap(self) -> Self:
        if self.request_gap_max_s < self.request_gap_min_s:
            raise ValueError("request_gap_max_s 不能小于 request_gap_min_s")
        return self

    def ordered_qualities(self) -> list[ForumQuality]:
        """清晰度优先级顺序. 设置里没列出的档 (后来新增的) 按默认顺序插在它默认前一档的后面 (前面没有列出的档就插在最前),
        ``unknown`` (标题里没有标记) 没列出时排在最后."""
        order = [q for q in ForumQuality if q is not ForumQuality.UNKNOWN]
        result = list(self.quality_priority)
        for index, quality in enumerate(order):
            if quality in result:
                continue
            before = next((q for q in reversed(order[:index]) if q in result), None)
            result.insert(result.index(before) + 1 if before is not None else 0, quality)
        if ForumQuality.UNKNOWN not in result:
            result.append(ForumQuality.UNKNOWN)
        return result

    def ordered_sources(self) -> list[ForumSource]:
        """优先级顺序; 设置里没列出的来源按声明顺序排在最后, 但 ``subtitle`` (外挂字幕, 后加的来源) 没列出时排在最前."""
        listed = list(self.source_priority)
        if ForumSource.SUBTITLE not in listed:
            listed.insert(0, ForumSource.SUBTITLE)
        return [*listed, *(s for s in ForumSource if s not in listed)]


_CLOUD115_BAD_NAME_CHARS = frozenset('\\/:*?"<>|')
"""115 不允许出现在文件夹名里的字符."""


def _cloud115_folder_path(value: str) -> str:
    """规范成 ``/a/b`` (去首尾空白与多余的斜杠); 根目录本身不能填."""
    parts = [part.strip() for part in value.replace("\\", "/").split("/") if part.strip()]
    if not parts:
        raise ValueError("文件夹路径不能为空, 也不能是根目录")
    return "/" + "/".join(parts)


def _cloud115_folder_name(value: str) -> str:
    text = value.strip()
    if not text or text in {".", ".."} or any(ch in _CLOUD115_BAD_NAME_CHARS for ch in text):
        raise ValueError('只写一个文件夹名, 不能含 \\ / : * ? " < > |')
    return text


class Cloud115ArchiveGroup(BaseModel):
    """(fork) 归档文件夹下的一个分组. 填了的条件都符合的片归它."""

    model_config = ConfigDict(extra="forbid")

    folder: str = Field(default="", min_length=1, description="文件夹名; 要分两层时写成「无码/系列」")
    types: list[ContentType] = Field(default_factory=list, description="只收这些内容类型的片 (留空 = 不限)")
    formats: list[WorkFormat] = Field(default_factory=list, description="只收 2d 或 vr 的片 (留空 = 不限)")
    series: Cloud115SeriesRule = Field(
        default=Cloud115SeriesRule.ANY, description="any = 不限; series = 只收有系列的; single = 只收单集片"
    )
    compilation: bool = Field(
        default=False, description="只收总集编 (哪几种算, 见 compilation.folder_kinds). 关 = 不看是不是总集编"
    )
    discard: bool = Field(
        default=False,
        description="只收待弃置 (内容已在库的可弃置候选). 关 = 不看是不是待弃置. 不能和「只收总集编」同时开",
    )
    split_by: Cloud115GroupSplit = Field(
        default=Cloud115GroupSplit.PREFIX,
        description=(
            "里面再分一层文件夹: series = 按系列名; prefix = 按番号前缀; seller = 按 FC2 卖家; none = 不分, 直接放番号文件夹"
        ),
    )

    @field_validator("folder")
    @classmethod
    def _valid_folder(cls, value: str) -> str:
        return "/".join(_cloud115_folder_name(part) for part in value.strip().strip("/").split("/"))

    @model_validator(mode="after")
    def _series_split_needs_series(self) -> Self:
        if self.split_by is Cloud115GroupSplit.SERIES and self.series is not Cloud115SeriesRule.SERIES:
            raise ValueError(f"「{self.folder}」按系列名分文件夹时, 只能收有系列的片")
        return self

    @model_validator(mode="after")
    def _one_kind_of_aside(self) -> Self:
        if self.discard and self.compilation:
            raise ValueError(f"「{self.folder}」不能同时只收总集编和只收待弃置")
        return self


def _discard_groups() -> list[Cloud115ArchiveGroup]:
    """(fork) 待弃置的两组, 排在最前面: 是总集编的可弃置候选也归它们."""
    return [
        Cloud115ArchiveGroup(
            folder="待弃置/系列",
            series=Cloud115SeriesRule.SERIES,
            discard=True,
            split_by=Cloud115GroupSplit.SERIES,
        ),
        Cloud115ArchiveGroup(folder="待弃置/单集", discard=True),
    ]


def _compilation_groups() -> list[Cloud115ArchiveGroup]:
    """总集编的两组, 排在其他分组前面: VR、FC2、素人的总集编也归它们."""
    return [
        Cloud115ArchiveGroup(
            folder="总集编/系列",
            series=Cloud115SeriesRule.SERIES,
            compilation=True,
            split_by=Cloud115GroupSplit.SERIES,
        ),
        Cloud115ArchiveGroup(folder="总集编/单集", compilation=True),
    ]


def _default_cloud115_groups() -> list[Cloud115ArchiveGroup]:
    def pair(
        parent: str, types: list[ContentType] | None = None, formats: list[WorkFormat] | None = None
    ) -> list[Cloud115ArchiveGroup]:
        types, formats = types or [], formats or []
        return [
            Cloud115ArchiveGroup(
                folder=f"{parent}系列",
                types=types,
                formats=formats,
                series=Cloud115SeriesRule.SERIES,
                split_by=Cloud115GroupSplit.SERIES,
            ),
            Cloud115ArchiveGroup(
                folder=f"{parent}单集", types=types, formats=formats, series=Cloud115SeriesRule.SINGLE
            ),
        ]

    fc2 = Cloud115ArchiveGroup(folder="FC2", types=[ContentType.FC2], split_by=Cloud115GroupSplit.SELLER)
    return [
        *_discard_groups(),
        *_compilation_groups(),
        fc2,
        *pair("VR/", formats=[WorkFormat.VR]),
        *pair("素人/", types=[ContentType.AMATEUR]),
        *pair(""),
    ]


class Cloud115Grade(StrEnum):
    """(fork) 来源的级别, 由高到低. 同一番号有几份时先用级别高的 (``cloud115.versions.Version.level``)."""

    OFFICIAL = "official"
    SHARED = "shared"
    CLEANED = "cleaned"
    CONVERTED = "converted"


class Cloud115Source(BaseModel):
    """(fork) 片源的一种来源, 对应番号文件夹里的一个子文件夹 (``cloud115.versions``)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        default="", min_length=1, description="来源名, 如 DMM. 改名后把旧名字加进识别词, 已归档的才认得出"
    )
    label: str = Field(default="原版", description="接在来源名后面合成文件夹名, 如「DMM-原版」; 留空时文件夹就叫来源名")
    words: list[str] = Field(
        default_factory=list, description="识别词: 文件夹名里有其中一个就算这个来源 (不分大小写); 留空 = 只能手动选"
    )
    grade: Cloud115Grade = Field(
        default=Cloud115Grade.OFFICIAL,
        description="级别: official 官方原版 / shared 网友分享的原版 / cleaned 去掉广告水印的 / converted 转过码的. 同一番号有几份时先打包、先取回级别高的",
    )
    review: bool = Field(
        default=False, description="先放「待审核」: 这个来源的片先移到归档文件夹里的「待审核」, 你在 115 上看过再归档"
    )

    @model_validator(mode="before")
    @classmethod
    def _grade_from_label(cls, data: object) -> object:
        """没写级别时 (有级别以前存下的登记表) 按后缀: 写着无水印的不是原版."""
        if isinstance(data, dict) and "grade" not in data and "无水印" in str(data.get("label", "")):
            return {**data, "grade": Cloud115Grade.CLEANED}
        return data

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        return _cloud115_folder_name(value)

    @field_validator("label")
    @classmethod
    def _valid_label(cls, value: str) -> str:
        return _cloud115_folder_name(value) if value.strip() else ""

    @field_validator("words")
    @classmethod
    def _clean_words(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(word.strip() for word in value if word.strip()))


class Cloud115CrackModel(BaseModel):
    """(fork) 一种 AI 破解模型, 文件夹为「AI破解-<名称>版」."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", min_length=1, description="模型名, 如 L2DX; 文件名或文件夹名里有它就算")
    words: list[str] = Field(default_factory=list, description="这个模型的别的写法")

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        return _cloud115_folder_name(value)

    @field_validator("words")
    @classmethod
    def _clean_words(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(word.strip() for word in value if word.strip()))


class Cloud115FolderRule(BaseModel):
    """(fork) 用户给一个 115 文件夹定的来源, 对它的子文件夹也生效 (更近的优先)."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(default="", min_length=1, description="从根目录写起的路径")
    version: str = Field(default="", description="来源名, 或「AI破解-<模型名>」「破解」; 留空 = 不定来源")
    transcoded: bool = Field(default=False, description="里面是转码后的文件 (NAS 备份), 归到来源的「NAS版」")

    @field_validator("path")
    @classmethod
    def _valid_path(cls, value: str) -> str:
        return _cloud115_folder_path(value)


def _default_cloud115_sources() -> list[Cloud115Source]:
    """次序就是内容相同的几份留哪一份的次序: 说得更具体的在前."""
    return [
        Cloud115Source(name="DMM", words=["DMM", "FANZA"]),
        Cloud115Source(name="MGSTAGE-月额"),
        Cloud115Source(name="MGSTAGE-非月额"),
        Cloud115Source(name="MGSTAGE", words=["MGSTAGE", "MGS"]),
        Cloud115Source(name="R18", words=["R18"]),
        Cloud115Source(name="IKOA", words=["IKOA"]),
        Cloud115Source(name="无码流出", words=["无码流出", "無碼流出"]),
        Cloud115Source(name="ISO", words=["ISO"]),
        Cloud115Source(name="1080", words=["1080官方"]),
        Cloud115Source(name="JavBus", label="无水印版", words=["JavBus"]),
        Cloud115Source(name="馒头论坛", grade=Cloud115Grade.SHARED, words=["馒头"]),
        Cloud115Source(
            name="馒头论坛-无水印版", label="", grade=Cloud115Grade.CLEANED, words=["无广告水印版 - 馒头论坛"]
        ),
        Cloud115Source(name="ISO转MP4", label="", grade=Cloud115Grade.CONVERTED, words=["ISO转MP4"]),
        Cloud115Source(name="字幕", label="", words=["外挂字幕", "外掛字幕"]),
    ]


class Cloud115Config(SettingsModel):
    """(fork) 115 网盘整理: 登录、盘点、清理垃圾与完全相同的副本、按番号归档. 登录得到的 cookie 存在数据目录的会话文件里, 不进设置.
    说明见 ``docs/dev/cloud115.md``."""

    read_retry_waits: str = Field(
        default="5,15,45,90,180,300",
        pattern=r"^\s*\d+(\s*,\s*\d+)*\s*$",
        max_length=100,
        description="后台任务读 115 连不上时, 每次重发前等待的秒数, 逗号分隔",
    )  # (fork, Q576)

    repack_parallel: int = Field(
        default=1, ge=1, le=8, description="解压、校验与打包同时做几份 (同一块硬盘上并着做更慢)"
    )  # (fork, Q576)

    login_username: str | None = Field(
        default=None,
        description="115 账号或手机号. 和密码都填了就能用账号密码登录, 登录过期时自动重新登录一次",
        json_schema_extra={"x-secret": True, "x-secret-bound-to": "proxy"},
    )
    login_password: str | None = Field(
        default=None,
        description="115 密码",
        json_schema_extra={"x-secret": True, "x-secret-bound-to": "proxy"},
    )
    login_app: Cloud115LoginApp = Field(
        default=Cloud115LoginApp.TV,
        description=(
            "登录占用 115 的哪个登录位 (同一登录位同时只能一处在线, 后登录的把先登录的挤下线): "
            "tv = 电视端 (默认), wechatmini / alipaymini = 微信 / 支付宝小程序. 网页端与 115浏览器、手机 App 的登录位不提供"
        ),
    )
    list_api: Cloud115ListApi = Field(
        default=Cloud115ListApi.WEB,
        description="列目录用的接口: web = 网页接口 (默认, 字段全); app = 手机接口 (网页接口被风控时的备选)",
    )
    include_paths: list[str] = Field(
        default_factory=list,
        description=(
            "要盘点和整理的 115 文件夹 (从根目录写起的路径, 如 /影片). 只处理这些文件夹和归档文件夹, "
            "别的文件夹不列出、不删、不移; 留空时不能盘点"
        ),
    )
    exclude_paths: list[str] = Field(
        default_factory=list,
        description="上面这些文件夹里要跳过的子文件夹 (从根目录写起的路径, 如 /影片/游戏): 里面的东西不列出、不整理、不清理",
    )
    archive_root: str = Field(
        default="Amane",
        min_length=1,
        max_length=80,
        description=(
            "Amane 在 115 上的顶层文件夹 (建在根目录下), 整理好的片都放在里面: 先按下面的分组, 再一部片一个文件夹"
        ),
    )
    archive_mode: Literal["copy", "move"] = Field(
        default="copy",
        description=(
            "归档时怎么处理归档文件夹以外的原文件. copy = 复制到归档位置 (默认): 原文件夹里的东西一个都不移动、改名、删除、新建, "
            "两份都占 115 的空间. move = 移过去, 原位置不留. 从 copy 改回 move 以后, 复制过的原文件会列进「完全相同的副本」, "
            "删不删由你决定"
        ),
    )
    trusted_paths: list[str] = Field(
        default_factory=list,
        description=(
            "内容核实过的 115 文件夹 (连同子文件夹): 里面的片按番号归档到下面的分组. 别处的片只凭文件名认番号, 不保证内容对得上, "
            "放进「未核实」的文件夹并保留原文件名. 手动填过番号的文件算核实过"
        ),
    )
    archive_groups: list[Cloud115ArchiveGroup] = Field(
        default_factory=_default_cloud115_groups,
        description=(
            "顶层文件夹下的分组, 按顺序匹配, 一部片归第一个符合的. 新增类别就加一行, 条件更窄的排前面. "
            "改了以后, 已归档的片在下次整理时移到新位置"
        ),
    )
    unsorted_folder: str = Field(
        default="未分类",
        min_length=1,
        max_length=80,
        description="哪个分组都不符合的片放在这个文件夹里, 多半是片库里没有、也查不到属于哪个系列的",
    )
    unverified_folder: str = Field(
        default="未核实",
        min_length=1,
        max_length=80,
        description=(
            "没核实过的片放在这个文件夹里, 按 <番号前缀>/<番号>/<原文件名> 存放 (FC2 先按卖家分; 认得出来源的多一层来源文件夹)"
        ),
    )
    sources: list[Cloud115Source] = Field(
        default_factory=_default_cloud115_sources,
        description=(
            "来源登记表: 番号文件夹里每个来源一个子文件夹, 如「DMM-原版」, 转码后的放「DMM-NAS版」. 按识别词看原来的文件夹名, "
            "认不出的先放「待审核」, 也可以在「115 网盘」页的「来源」里定. 内容完全相同的几份留排在前面的来源"
        ),
    )
    crack_models: list[Cloud115CrackModel] = Field(
        default_factory=lambda: [Cloud115CrackModel(name="L2DX")],
        description=(
            "AI 破解模型: 115 上放「AI破解-L2DX版」, 片库里加「AI破解」和模型名两个标签. "
            "看得出是破解、看不出模型的放「破解版」"
        ),
    )
    folder_rules: list[Cloud115FolderRule] = Field(
        default_factory=list, description="给 115 文件夹定的来源. 在「115 网盘」页的「来源」里改更方便"
    )
    page_size: int = Field(default=500, ge=32, le=1150, description="列目录时每页取多少项 (115 每页最多 1150)")
    request_gap_min_s: float = Field(
        default=2.0, ge=0.5, le=120.0, description="两次请求 115 之间间隔的下限 (秒, 随机取值)"
    )
    request_gap_max_s: float = Field(
        default=5.0, ge=0.5, le=120.0, description="两次请求 115 之间间隔的上限 (秒, 随机取值)"
    )
    ops_per_run: int = Field(
        default=300,
        ge=1,
        le=5000,
        description="执行整理时一次最多做多少步 (删除、移动、改名、新建文件夹各算一步); 没做完的再点一次「执行」接着做",
    )
    video_extensions: list[str] = Field(
        default_factory=lambda: [
            ".mp4",
            ".mkv",
            ".avi",
            ".wmv",
            ".flv",
            ".mov",
            ".ts",
            ".m2ts",
            ".iso",
            ".rmvb",
            ".rm",
            ".mpg",
            ".mpeg",
            ".m4v",
            ".webm",
            ".vob",
            ".3gp",
        ],
        description="算作视频的扩展名",
    )
    subtitle_extensions: list[str] = Field(
        default_factory=lambda: [".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"],
        description="算作字幕的扩展名 (这一版只盘点, 不整理)",
    )
    junk_extensions: list[str] = Field(
        default_factory=lambda: [
            ".url",
            ".lnk",
            ".apk",
            ".exe",
            ".mht",
            ".chm",
            ".bat",
            ".cmd",
            ".scr",
            ".vbs",
            ".htm",
            ".html",
        ],
        description="算作垃圾的扩展名 (网址快捷方式、安装包、网页等); 「清理垃圾」把它们删到 115 回收站",
    )
    junk_keywords: list[str] = Field(
        default_factory=lambda: [
            "最新地址",
            "防屏蔽",
            "地址发布",
            "永久地址",
            "宣传",
            "广告",
            "扫码",
            "加群",
            "直播",
            "福利",
        ],
        description="文件名含这些词且不超过下面的大小上限时算作垃圾 (下载站夹带的宣传文件)",
    )
    junk_keyword_max_mb: int = Field(
        default=200,
        ge=0,
        le=100_000,
        description="按关键词判垃圾时的文件大小上限 (MB): 更大的不算, 免得把名字里恰好带这些词的正片删掉; 0 = 关键词规则不生效",
    )
    proxy: str | None = Field(
        default=None,
        json_schema_extra={"x-secret": "url"},
        description="访问 115 用的代理; 空 = 直连",
    )
    repack_downloads: int = Field(
        default=5,
        ge=1,
        le=5,
        description="后台重新打包时同时下载的线程数 (115 最多 5 个). 别的任务在用硬盘时自动减半",
    )
    repack_uploads: int = Field(
        default=5,
        ge=1,
        le=10,
        description="后台重新打包时同时上传的线程数 (115 的客户端最多 5 个, 实测 10 个也收). 别的任务在用硬盘时不降",
    )
    repack_daily_gb: int = Field(
        default=0,
        ge=0,
        le=100_000,
        description="后台重新打包 24 小时内最多上传多少 GB, 到了就等; 0 = 不限. 上传太多可能被 115 限制",
    )
    repack_folder: str = Field(
        default="",
        description=(
            "后台重新打包、上传和取回用的本机临时文件夹, 下载、解压、打包都在里面 (自动建 amane-repack 与 amane-transfer 子文件夹). "
            "必须是已存在的文件夹, 不能在媒体库里; 留空放在程序的数据文件夹里"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    fetch_folder: str = Field(
        default="",
        description=(
            "从 115 取回的影片放在本机哪个文件夹, 每部片一个番号文件夹. 放在开着监控的媒体库里就会自动入库. 没填时不能取回"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    cloud_folder: str = Field(
        default="/云下载/Amane",
        description=(
            "论坛的链接交给 115 云下载时存到网盘的哪个文件夹 (从根目录写起), 每部片一个番号文件夹. 不盘点也不整理里面的文件"
        ),
    )
    replace_blocking_tasks: bool = Field(
        default=False,
        description=(
            "重下时自动撤掉挡路的旧离线任务. 115 说下载列表里已有同样的任务、而那条任务的结果不能用时, 打开后直接撤掉它并重新新建 "
            "(只撤下载列表里的记录, 不删已下载的文件; 原来就有的任务也会撤); 关着时停下等你确认"
        ),
    )
    upload_discards: bool = Field(
        default=False,
        description="弃置影片后, 把打好的包自动排队传到 115; 关着时在影片页或「115 网盘 → 传输」里手动传",
    )
    repack_max_gb: int = Field(default=200, ge=1, le=100_000, description="临时文件夹最多占多少 GB")
    repack_proxy: str | None = Field(
        default=None,
        json_schema_extra={"x-secret": "url"},
        description="后台下载和上传用的代理; 空 = 用上面访问 115 的代理. 填了专用线路时不用它传文件",
    )
    repack_download_direct: bool = Field(
        default=False,
        description="后台下载不走代理或专用线路, 只有上传走; 直连下载够快时可以省一半流量",
    )
    repack_line_city: str = Field(
        default="",
        description=(
            "后台打包的专用线路连 Surfshark 的哪个城市, 要先在「网络」里填 Surfshark 的密钥. 打包时由本程序连接、单独占一个临时端口, "
            "用完就停, 不影响其他代理软件; 下载和上传都走它. 留空 = 用上面的代理. 不要选别的软件正在用的城市: 同一把密钥连同一个城市会互相断线"
        ),
        json_schema_extra={"x-widget": "SurfsharkNodePicker"},
    )

    @field_validator("include_paths", "exclude_paths", "trusted_paths")
    @classmethod
    def _normalize_paths(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(_cloud115_folder_path(item) for item in value if item.strip()))

    @field_validator("cloud_folder")
    @classmethod
    def _valid_cloud_folder(cls, value: str) -> str:
        return "/" + "/".join(_cloud115_folder_name(part) for part in _cloud115_folder_path(value)[1:].split("/"))

    @field_validator("archive_root", "unsorted_folder", "unverified_folder")
    @classmethod
    def _valid_folder_name(cls, value: str) -> str:
        return _cloud115_folder_name(value)

    @field_validator("repack_folder", "fetch_folder")
    @classmethod
    def _strip_folder(cls, value: str) -> str:
        return value.strip()

    @field_validator("repack_line_city")
    @classmethod
    def _tidy_line_city(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("archive_groups", mode="before")
    @classmethod
    def _add_new_groups(cls, value: object) -> object:
        """有待弃置、总集编分组以前存下的分组表: 在最前面加上缺的 (待弃置在前), 其余不动.
        存过一次之后每组都带 ``discard`` 与 ``compilation``, 用户删掉的不再加回."""
        if not isinstance(value, list) or not value or not all(isinstance(group, dict) for group in value):
            return value
        new: list[Cloud115ArchiveGroup] = []
        for key, build in (("discard", _discard_groups), ("compilation", _compilation_groups)):
            if not any(key in group for group in value):
                new += build()
        taken = {str(group.get("folder", "")).strip().casefold() for group in value}
        added = [group.model_dump() for group in new if group.folder.casefold() not in taken]
        return [*added, *value]

    @model_validator(mode="after")
    def _distinct_groups(self) -> Self:
        names = [group.folder for group in self.archive_groups] + [self.unsorted_folder, self.unverified_folder]
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError("归档分组、「未分类」与「未核实」的文件夹名不能重复")
        if any(name.casefold().startswith(f"{self.unverified_folder.casefold()}/") for name in names):
            raise ValueError(f"归档分组不能放在「{self.unverified_folder}」里面")
        return self

    @model_validator(mode="after")
    def _distinct_versions(self) -> Self:
        folders = [f"{source.name}-{source.label}" if source.label else source.name for source in self.sources]
        for label, names in (
            ("来源名", [source.name for source in self.sources]),
            ("来源的文件夹名", folders),
            ("破解模型名", [model.name for model in self.crack_models]),
            ("定了来源的文件夹", [rule.path for rule in self.folder_rules]),
        ):
            repeated = sorted({name for name in names if [n.casefold() for n in names].count(name.casefold()) > 1})
            if repeated:
                raise ValueError(f"{label}不能重复: {', '.join(repeated)}")
        reserved = [source.name for source in self.sources if source.name.casefold().startswith(("ai破解", "破解"))]
        if reserved:
            raise ValueError(f"破解的版本在「破解模型」里登记, 不能作来源: {', '.join(reserved)}")
        return self

    @model_validator(mode="after")
    def _archive_not_excluded(self) -> Self:
        if f"/{self.archive_root}" in self.exclude_paths:
            raise ValueError("归档文件夹不能同时设成跳过")
        if self.cloud_folder.casefold() == f"/{self.archive_root}".casefold():
            raise ValueError("云下载不能直接存在归档文件夹里, 要换一个文件夹或在里面再建一层")
        return self

    @model_validator(mode="after")
    def _ordered_gap(self) -> Self:
        if self.request_gap_max_s < self.request_gap_min_s:
            raise ValueError("request_gap_max_s 不能小于 request_gap_min_s")
        return self


class TranscodeProfile(SettingsModel):
    """(fork) 一个画质档位; 各项怎么用见 ``transcode/quality.py::Goal``."""

    max_loss: float = Field(
        default=2.0,
        ge=0.5,
        le=20.0,
        description=(
            "画质分 (VMAF, 满分 100) 平均最多比这部片能达到的最好成绩低几分. 数字越小画质越好、文件越大. "
            "一般认为差 6 分左右才看得出来"
        ),
    )
    max_loss_worst: float = Field(
        default=5.0, ge=0.5, le=40.0, description="取的几个片段里, 最差的那一段最多比它能达到的最好成绩低几分"
    )
    good_enough: float = Field(
        default=91.0, ge=60.0, le=100.0, description="画质分到了这个数就算达标, 不再为更高的分数加码率"
    )
    beat_library: bool = Field(
        default=True,
        description=(
            "片库里已经有这部时, 转出来至少比那份好一点 (仍不超过能达到的最好成绩减去允许低的分数). "
            "关掉后只按上面三项选, 转出来比片库现有的差也能换进片库"
        ),
    )

    @model_validator(mode="after")
    def _worst_not_stricter(self) -> Self:
        if self.max_loss_worst < self.max_loss:
            raise ValueError("最差的片段允许低的分数不能比平均的少")
        return self


def _default_transcode_profiles() -> dict[str, TranscodeProfile]:
    return {"小": TranscodeProfile(), "大": TranscodeProfile(max_loss=1.0, max_loss_worst=3.0, good_enough=95.0)}


class TranscodeConfig(SettingsModel):
    """(fork) 视频转码: 用显卡把原档转成更小的 10 bit H265. 说明见 ``docs/dev/transcode.md``."""

    output_folder: str = Field(
        default="",
        description=(
            "转好的影片放在本机哪个文件夹, 每部片一个番号文件夹. 转码时的临时文件也在里面 (自动建 amane-transcode 子文件夹). "
            "必须是已存在的文件夹, 不能在媒体库里. 没填时不转码"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    # profiles 要排在 profile 前面: 校验 profile 时要读到它.
    profiles: dict[str, TranscodeProfile] = Field(
        default_factory=_default_transcode_profiles,
        description="画质档位: 每个档位是一组画质要求. 可以改、加、删、改名",
        json_schema_extra={"x-renamable": True},
    )
    profile: str = Field(
        default="小",
        validate_default=True,
        description="转码现在用哪个画质档位. 改了只影响还没选好画质的影片",
        json_schema_extra={"x-widget": "TranscodeProfilePicker"},
    )
    remind_size_percent: int = Field(
        default=80, ge=1, le=100, description="转好的文件大于原档的百分之几时提醒, 只提醒, 不影响能不能换"
    )
    hours_start: int = Field(default=0, ge=0, le=23, description="从几点开始允许转码")
    hours_end: int = Field(default=0, ge=0, le=23, description="到几点为止. 和开始的时间相同 = 全天都可以")
    hardware_decode: bool = Field(
        default=True, description="用显卡解码, 转码更快、少占处理器. 显卡解不了的格式自动改用处理器"
    )
    score_threads: int = Field(default=6, ge=1, le=64, description="算画质分时用几个处理器线程")
    min_free_memory_gb: int = Field(
        default=6, ge=0, le=256, description="电脑剩下的内存少于多少 GB 时先不转码, 等有空了再接着做; 0 = 不检查"
    )
    auto_fetched: bool = Field(
        default=False,
        description="从 115 取回的原档自动排队转码; 关着时在「转码」页里挑. 取回时标明是转码过的不排",
    )
    take_repacked: bool = Field(
        default=False,
        description=(
            "115 后台重新打包时, 把解开的原档留下来转码, 不用另外下载. 只留片库里有的影片, 同一番号只留来源级别最高的一份; "
            "转完就删掉, 115 上的原档不动"
        ),
    )
    take_max_gb: int = Field(
        default=300, ge=10, le=100_000, description="为转码留下的原档最多占多少 GB. 占满以后, 后台重新打包先等转码"
    )
    source_folder: str = Field(
        default="",
        description=(
            "为转码取回的原视频放在本机哪个文件夹, 下面按来源、番号分子文件夹. 空着时照旧放在 115 取回影片的文件夹"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    replaced_folder: str = Field(
        default="",
        description=(
            "替换时先把片库里旧的影片和刮削内容存到这个文件夹, 下面按来源、番号分子文件夹. "
            "必须是已存在的文件夹, 不能在媒体库里. 没填时不能替换"
        ),
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )
    upload_replaced: bool = Field(
        default=False,
        description=(
            "开着时: 旧的影片和刮削内容先传到 115 (v00), 核对好才换进片库, 新的写好以后再传 (v01), 放进对应来源的「NAS版」文件夹, "
            "两份都核对一致后删掉本机的原视频、转好的与旧的. 关着时在「转码」页里选传还是删"
        ),
    )

    @field_validator("output_folder", "replaced_folder", "source_folder")
    @classmethod
    def _strip_folder(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="before")
    @classmethod
    def _drop_removed_fields(cls, data: Any) -> Any:
        """丢弃已移进画质档位的 max_loss / max_loss_worst / good_enough, 与已删的 min_saving_percent."""
        if isinstance(data, dict):
            data.pop("max_loss", None)
            data.pop("max_loss_worst", None)
            data.pop("good_enough", None)
            data.pop("min_saving_percent", None)
        return data

    @field_validator("profiles")
    @classmethod
    def _named_profiles(cls, value: dict[str, TranscodeProfile]) -> dict[str, TranscodeProfile]:
        if not value:
            raise ValueError("至少要有一个画质档位")
        if any(not name.strip() for name in value):
            raise ValueError("画质档位的名字不能是空的")
        return value

    @field_validator("profile")
    @classmethod
    def _existing_profile(cls, value: str, info: ValidationInfo) -> str:
        profiles = info.data.get("profiles")
        if profiles is not None and value not in profiles:
            raise ValueError(f"没有叫「{value}」的画质档位, 请在「现在用的画质档位」里另选一个")
        return value

    @property
    def chosen(self) -> TranscodeProfile:
        """现在用的画质档位."""
        return self.profiles[self.profile]


class AutoUpdatable(StrEnum):
    """(fork) 可以自动更新的依赖项; 值是依赖项的 id (``dependencies/registry.py``)."""

    MIHOMO = "mihomo"
    OLLAMA = "ollama"
    WAIFU2X = "waifu2x"
    CLAUDE = "claude"
    FFMPEG = "ffmpeg"


class DependenciesConfig(SettingsModel):
    """(fork) 依赖项的检查与更新."""

    check_updates: bool = Field(default=True, description="定期检查有没有新版. 关闭后只在点「检查更新」时检查")
    check_every_days: int = Field(default=7, ge=1, le=90, description="每隔几天检查一次")
    auto_update: list[AutoUpdatable] = Field(
        default_factory=list,
        description="检查到新版后自动更新这些; 没选的只提醒. 正在使用时等空闲再更新, 新版试运行不通过就继续用原来的版本",
    )


class HotSettings(SettingsModel):
    """运行时可更新, 持久化到 TOML. 所有层级 extra=forbid, 未知字段须校验失败."""

    @model_validator(mode="before")
    @classmethod
    def _drop_removed_sections(cls, data: Any) -> Any:
        """丢弃已移除的 paths section."""
        if isinstance(data, dict):
            data.pop("paths", None)
        return data

    @model_validator(mode="before")
    @classmethod
    def _migrate_debug_capture(cls, data: Any) -> Any:
        """scraping.debug_capture → logging.debug_capture."""
        if not isinstance(data, dict):
            return data
        scraping = data.get("scraping")
        if not isinstance(scraping, dict) or "debug_capture" not in scraping:
            return data
        flag = scraping.pop("debug_capture")
        logging = data.get("logging")
        if not isinstance(logging, dict):
            logging = {}
            data["logging"] = logging
        logging.setdefault("debug_capture", flag)
        return data

    @model_validator(mode="before")
    @classmethod
    def _migrate_browser_timeout(cls, data: Any) -> Any:
        """network.browser_timeout → network.browser.timeout."""
        if not isinstance(data, dict):
            return data
        network = data.get("network")
        if not isinstance(network, dict) or "browser_timeout" not in network:
            return data
        timeout = network.pop("browser_timeout")
        browser = network.get("browser")
        if not isinstance(browser, dict):
            browser = {}
            network["browser"] = browser
        browser.setdefault("timeout", timeout)
        return data

    scraping: ScrapingConfig = ScrapingConfig()
    unmask: UnmaskConfig = UnmaskConfig()
    rating: RatingConfig = RatingConfig()
    media_server: MediaServerConfig = MediaServerConfig()
    nfo: NfoConfig = NfoConfig()
    nfo_import: NfoImportConfig = NfoImportConfig()
    facet_dedup: FacetDedupConfig = FacetDedupConfig()
    facet_names: FacetNamesConfig = Field(default_factory=FacetNamesConfig)
    video_info: VideoInfoConfig = VideoInfoConfig()
    actor_scraping: ActorScrapingConfig = ActorScrapingConfig()
    agent: AgentConfig = AgentConfig()
    network: NetworkConfig = NetworkConfig()
    sr: SrConfig = SrConfig()
    semantic: SemanticConfig = SemanticConfig()
    feature_tags: FeatureTagsConfig = FeatureTagsConfig()
    completeness: CompletenessConfig = Field(default_factory=CompletenessConfig)
    library_defaults: LibraryDefaultsConfig = LibraryDefaultsConfig()
    watermark: WatermarkConfig = WatermarkConfig()
    llm: LLMConfig = LLMConfig()
    r18: R18Config = R18Config()
    watcher: WatcherConfig = WatcherConfig()
    worker: WorkerConfig = WorkerConfig()
    logging: LoggingConfig = LoggingConfig()
    test_mode: TestModeConfig = Field(default_factory=TestModeConfig)
    discard: DiscardConfig = Field(default_factory=DiscardConfig)
    legacy_cleanup: LegacyCleanupConfig = Field(default_factory=LegacyCleanupConfig)
    dependencies: DependenciesConfig = Field(default_factory=DependenciesConfig)  # (fork)
    trash: TrashConfig = Field(default_factory=TrashConfig)
    undo: UndoConfig = Field(default_factory=UndoConfig)  # (fork)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    backup: BackupConfig = Field(default_factory=BackupConfig)  # (fork) 数据库备份保留
    performer_flag: PerformerFlagConfig = Field(default_factory=PerformerFlagConfig)  # (fork)
    compilation: CompilationConfig = Field(default_factory=CompilationConfig)  # (fork)
    community_cast: CommunityCastConfig = Field(default_factory=CommunityCastConfig)  # (fork)
    ui: UiConfig = Field(default_factory=UiConfig)  # (fork)
    access: AccessConfig = Field(default_factory=AccessConfig)  # (fork) 允许访问的网段
    series_shelf: SeriesShelfConfig = Field(default_factory=SeriesShelfConfig)  # (fork)
    javlibrary_sync: JavlibrarySyncConfig = Field(default_factory=JavlibrarySyncConfig)  # (fork)
    forum: ForumConfig = Field(default_factory=ForumConfig)  # (fork)
    cloud115: Cloud115Config = Field(default_factory=Cloud115Config)  # (fork) 115 网盘整理
    transcode: TranscodeConfig = Field(default_factory=TranscodeConfig)  # (fork) 视频转码
    series_catalog: SeriesCatalogConfig = Field(default_factory=SeriesCatalogConfig)  # (fork)
    file_marks: FileMarksConfig = Field(default_factory=FileMarksConfig)  # (fork)
    reviews: ReviewsConfig = Field(default_factory=ReviewsConfig)  # (fork)
    release_versions: ReleaseVersionsConfig = Field(default_factory=ReleaseVersionsConfig)  # (fork)
    name_zh: NameZhConfig = Field(default_factory=NameZhConfig)  # (fork)
    plugins: dict[str, PluginConfig] = Field(default_factory=dict, json_schema_extra={"x-hidden": True})

    @classmethod
    def load_lenient(cls, data: dict[str, Any]) -> HotSettings:
        """加载磁盘上的配置 (config.toml、任务记录的 config.hot.json): 旧版遗留的未知键与不再支持的取值剔除并记 warning.

        校验的严格程度与 PATCH 相同, 只是把「未知键」「不在枚举内的字典键」、``_LENIENT_LIST_PATHS`` 里的
        列表项与 (fork) 封面标记的非法取值这几类错误改为剔除后重试, 其余校验错误照常抛出. 旧文件因此不会让应用起不来;
        被剔除的键在下次保存时自然从文件消失.
        """
        working = _merge_new_defaults_on_load(deepcopy(data))
        for _ in range(_MAX_LENIENT_ROUNDS):
            try:
                return cls.model_validate(deepcopy(working))
            except ValidationError as exc:
                if not _strip_invalid(working, exc):
                    raise
        return cls.model_validate(working)

    def tag_glyph_target(self) -> Language | None:
        """标签翻译已开启且标签的目标语言是中文时返回该语言, 否则 ``None``.

        开启条件与刮削翻译一致: 大模型已启用并配了密钥, 且 ``llm.translate_fields`` 含标签.
        写库归并与查重据此只认目标字形的标签写法 (见 ``utils/glyphs.py``).
        """
        if not (self.llm.enabled and self.llm.api_key and MetadataField.TAGS in self.llm.translate_fields):
            return None
        target = self.scraping.field_language.get(MetadataField.TAGS)
        return target if target in (Language.ZH_CN, Language.ZH_TW) else None


def _stale_tier_keys(data: dict[str, Any]) -> bool:
    """(fork) 设置文件的生日来源档次表里有已经不认识的站."""
    section = data.get("actor_scraping")
    tiers = section.get("birthday_source_tiers") if isinstance(section, dict) else None
    known = {str(site) for site in ACTOR_PROFILE_SITES} | set(BIRTHDAY_CATEGORY_KEYS)
    known |= {str(site) for site in STUDIO_OFFICIAL_SITES | OFFICIAL_ARCHIVE_SITES}
    return isinstance(tiers, dict) and any(str(key) not in known for key in tiers)


def _merge_new_defaults_on_load(data: dict[str, Any]) -> dict[str, Any]:
    """磁盘上已落盘的列表并入此后新增的默认项 (只在从磁盘加载时做, 代码里直接构造设置对象不受影响): 资料来源、影片来源路由、自动合并分类.
    ``*_seen`` 记用户见过的默认项, 用户删过的不加回."""
    scraping = data.get("scraping")
    if isinstance(scraping, dict):
        data["scraping"] = _merge_new_content_route_defaults(scraping)
    _merge_javten_like_javlibrary(data)
    actor = data.get("actor_scraping")
    if isinstance(actor, dict):
        data["actor_scraping"] = _merge_new_list_defaults(
            actor,
            "profile_sites",
            "profile_sites_seen",
            [str(s) for s in default_profile_sites(ACTOR_PROFILE_SITES)],
            LEGACY_SEEN_PROFILE_SITES,
        )
    dedup = data.get("facet_dedup")
    if isinstance(dedup, dict):
        data["facet_dedup"] = _merge_new_list_defaults(
            dedup,
            "llm_auto_merge_kinds",
            "llm_auto_merge_kinds_seen",
            list(_default_llm_auto_merge_kinds()),
            _LEGACY_SEEN_LLM_AUTO_MERGE_KINDS,
        )
    return data


_OLD_JAVTEN_BACKEND: list[str] = [str(BrowserBackendName.SOLVER)]
"""(fork) javten 旧的默认后端链 (只用过盾服务)."""


def _merge_javten_like_javlibrary(data: dict[str, Any]) -> None:
    """(fork) javten 连接方式改回同 javlibrary (用户 12-27), 升级已落盘的设置:

    - ``browser_backend`` 与旧默认完全一样 (只有 solver) 的去掉, 回到默认后端链; 别的取值是用户改的, 不动.
      之后用户自己再选「只用 solver」时, 保存会记下 ``scraping.javten_solver_only_kept``, 不再去掉.
    - 角落小窗名单里有 javlibrary、而用户没见过 javten 这个默认项时并入 javten.
    - 名单与旧默认 ``[javlibrary, javten]`` 一字不差、而用户没见过 xslist 时并入 xslist; 改过的名单不动 (设置页提示可自己加).
    """
    scraping = data.get("scraping")
    if isinstance(scraping, dict) and not scraping.get("javten_solver_only_kept"):
        sites = scraping.get("site_config")
        entry = sites.get(str(SiteName.JAVTEN)) if isinstance(sites, dict) else None
        if isinstance(entry, dict) and entry.get("browser_backend") == _OLD_JAVTEN_BACKEND:
            del entry["browser_backend"]
    network = data.get("network")
    browser = network.get("browser") if isinstance(network, dict) else None
    corner = browser.get("corner_window") if isinstance(browser, dict) else None
    if not isinstance(corner, dict) or not isinstance(corner.get("sites"), list):
        return
    seen = corner.get("sites_seen")
    seen = list(seen) if isinstance(seen, list) else ["javlibrary"]
    javten = str(SiteName.JAVTEN)
    if javten not in seen and "javlibrary" in corner["sites"] and javten not in corner["sites"]:
        corner["sites"] = [*corner["sites"], javten]
    xslist = str(SiteName.XSLIST)
    if xslist not in seen and corner["sites"] == list(_OLD_CORNER_SITES):
        corner["sites"] = [*corner["sites"], xslist]
    corner["sites_seen"] = list(dict.fromkeys([*seen, *_DEFAULT_CORNER_SITES]))


_MAX_LENIENT_ROUNDS = 20

_LENIENT_LIST_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {("llm", "translate_fields"), ("ui", "hidden_features")}
)  # (fork) ui
"""加载时允许按项剔除非法取值的列表字段 (路径为该字段在 ``HotSettings`` 里的位置)."""


def _strip_invalid(data: dict[str, Any], exc: ValidationError) -> bool:
    """按校验错误剔除 ``data`` 里的未知键等项并记 warning; 返回是否剔除了东西."""
    list_removals: dict[tuple[Any, ...], list[int]] = {}
    removed = False
    for error in exc.errors():
        loc = tuple(error["loc"])
        if loc == ("transcode", "profile") and _use_first_profile(data):  # (fork)
            removed = True
            continue
        if error["type"] == "extra_forbidden":
            target, reason = loc, "unknown key"
        elif loc and loc[-1] == "[key]":
            target, reason = loc[:-1], "unsupported key"
        elif loc and isinstance(loc[-1], int) and tuple(str(p) for p in loc[:-1]) in _LENIENT_LIST_PATHS:
            list_removals.setdefault(loc[:-1], []).append(loc[-1])
            continue
        elif loc[:2] == ("ui", "cover_marks") and len(loc) == 4 and isinstance(loc[2], int):  # (fork) 封面标记只管样子
            if loc[3] == "id":
                list_removals.setdefault(loc[:2], []).append(loc[2])
                continue
            target, reason = loc, "unsupported value"
        else:
            continue
        container = _locate(data, target[:-1])
        if isinstance(container, dict) and target[-1] in container:
            del container[target[-1]]
            logger.warning("config key removed on load", key=".".join(str(p) for p in target), reason=reason)
            removed = True
    for path, indexes in list_removals.items():
        items = _locate(data, path)
        if not isinstance(items, list):
            continue
        for index in sorted(set(indexes), reverse=True):
            if index < len(items):
                value = items.pop(index)
                logger.warning(
                    "config key removed on load",
                    key=".".join(str(p) for p in path),
                    value=str(value),
                    reason="unsupported value",
                )
                removed = True
    return removed


def _use_first_profile(data: dict[str, Any]) -> bool:
    """(fork) 配置文件里「现在用的画质档位」不存在时改用第一个, 不让程序起不来."""
    section = data.get("transcode")
    if not isinstance(section, dict):
        return False
    profiles = section.get("profiles", _default_transcode_profiles())
    if not isinstance(profiles, dict) or not profiles:
        return False
    first = next(iter(profiles))
    if section.get("profile") == first:
        return False
    logger.warning("unknown transcode profile replaced on load", value=str(section.get("profile")), used=str(first))
    section["profile"] = first
    return True


def _locate(data: Any, path: tuple[Any, ...]) -> Any:
    """沿 ``path`` 取出嵌套容器; 路径不存在 (校验前的迁移改写过结构) 时返回 ``None``."""
    node = data
    for part in path:
        in_dict = isinstance(node, dict) and part in node
        in_list = isinstance(node, list) and isinstance(part, int) and 0 <= part < len(node)
        if not (in_dict or in_list):
            return None
        node = node[part]
    return node


def _unwrap(annotation: Any) -> Any:
    """剥掉 ``Annotated`` 与 (可选的) ``Union`` / ``X | None``: 只剩一个非 None 成员时返回它, 否则原样返回."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _unwrap(get_args(annotation)[0])
    if origin is Union or origin is UnionType:
        members = [arg for arg in get_args(annotation) if arg is not type(None)]
        return _unwrap(members[0]) if len(members) == 1 else annotation
    return annotation


def _is_model(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _deep_merge(base: dict[str, Any], patch: dict[str, Any], model: type[BaseModel] | None = None) -> dict[str, Any]:
    """按配置模型合并补丁, 三种字段分别处理:

    - 字段类型是 pydantic 子模型 (含 Optional): 递归逐键合并, 任意深度不丢同段其他键.
    - 字段类型是 ``dict[str, 模型]`` (``plugins``、``scraping.site_config``): 按键合并; 条目已存在时按条目的模型递归合并
      (规则同子模型, 同一条目里补丁没给的键保留, 条目内 ``dict[str, 标量]`` 如 cookie 仍整体替换), 条目不存在时整条新建.
      补丁只带一个条目、或只带条目里一个字段时其余都保留 (PATCH 单个字段不会把这个站的 cookie / 限额打回默认).
      条目值给 ``None`` 是删除这个条目 (设置页删掉一个代理出口 / 其他账号时这样提交).
    - 其余 (标量 / list / ``dict[str, 标量]`` 如 ``network.rate_limits``): 整体替换, 补丁里省略的条目即被删除.

    没给 model 时 (未知段) 同样整体替换. patch 中有而 base 中没有的 key 一并纳入.
    """
    result = dict(base)
    fields = model.model_fields if model is not None else {}
    for key, value in patch.items():
        annotation = _unwrap(fields[key].annotation) if key in fields else None
        if _is_model(annotation) and isinstance(base.get(key), dict) and isinstance(value, dict):
            result[key] = _deep_merge(base[key], value, annotation)
            continue
        if (
            get_origin(annotation) is dict
            and _is_model(_unwrap(get_args(annotation)[-1]))
            and isinstance(base.get(key), dict)
            and isinstance(value, dict)
        ):
            entry_model = _unwrap(get_args(annotation)[-1])
            merged_entries = dict(base[key])
            for name, entry in value.items():
                old = merged_entries.get(name)
                if entry is None:
                    merged_entries.pop(name, None)
                elif isinstance(old, dict) and isinstance(entry, dict):
                    merged_entries[name] = _deep_merge(old, entry, entry_model)
                else:
                    merged_entries[name] = entry
            result[key] = merged_entries
            continue
        result[key] = value
    return result


def _sync_discard_keys(current: dict[str, Any], merged: dict[str, Any]) -> None:
    """钥匙表补齐: 改掉的旧密码、当前四项密码与历史 ``previous_passwords`` 里每个值都有一把钥匙 (已有的不重复), 然后清空历史列表.

    可重复跑: 同一批值第二次什么也不加, 编号与启用时间不变.
    """
    section = merged.get("discard")
    if not isinstance(section, dict):
        return
    before = current.get("discard") or {}
    names = ("password", "video_password", "data_password", "internal_password")
    keys = [dict(item) for item in section.get("keys") or []]
    seen = {str(item.get("password") or "") for item in keys}
    words = [
        *(section.get("previous_passwords") or []),
        *(before.get(name) for name in names),
        *(section.get(name) for name in names),
    ]
    now = datetime.now(UTC).isoformat(timespec="seconds")
    for word in words:
        value = str(word or "").strip()
        if value and value not in seen:
            keys.append({"id": secrets.token_hex(4), "password": value, "added_at": now})
            seen.add(value)
    section["keys"] = keys
    section["previous_passwords"] = []


def _drop_stale_cookie_expires(current: dict[str, Any], merged: dict[str, Any]) -> None:
    """站点 (与它的其他账号) ``cookie`` 里某项的值被改成别的值, 而补丁没有同时给它新的过期时间时, 删掉它旧的 ``cookie_expires`` 记录.

    过期时间属于旧值; 留着会让新值被当成已过期而不发送, 或继承旧的到期时间. 「导入 Cookie」自己写了新过期时间
    (记录与现有的不同) 或已清掉该项时不受影响.
    """
    old_sites = (current.get("scraping") or {}).get("site_config")
    new_sites = (merged.get("scraping") or {}).get("site_config")
    if not isinstance(old_sites, dict) or not isinstance(new_sites, dict):
        return
    pairs = [(old_sites.get(site), new) for site, new in new_sites.items()]
    for old, new in list(pairs):  # (fork) 多账号站的其他账号各有自己的 cookie
        if isinstance(old, dict) and isinstance(new, dict):
            accounts, saved = new.get("accounts") or {}, old.get("accounts") or {}
            if isinstance(accounts, dict) and isinstance(saved, dict):
                pairs.extend((saved.get(name), account) for name, account in accounts.items())
    for old, new in pairs:
        if not isinstance(old, dict) or not isinstance(new, dict):
            continue
        old_cookie, new_cookie = old.get("cookie") or {}, new.get("cookie") or {}
        old_expires, new_expires = old.get("cookie_expires") or {}, new.get("cookie_expires")
        if not isinstance(new_expires, dict) or not isinstance(new_cookie, dict):
            continue
        kept = dict(new_expires)  # 不改动调用方传入的补丁
        for name, value in new_cookie.items():
            if name in old_cookie and old_cookie[name] != value and kept.get(name) == old_expires.get(name):
                kept.pop(name, None)
        for name in [n for n in kept if n not in new_cookie]:  # cookie 项被删掉后, 它的过期记录不留
            del kept[name]
        new["cookie_expires"] = kept


@dataclass(frozen=True)
class ConfigSnapshot:
    hot: HotSettings
    file_bytes: bytes | None


_NEW_INSTALL_SETTINGS: dict[str, Any] = {
    "worker": {"held_types": [TaskType.ORGANIZE.value]},  # 整理只由用户本人在软件里发起 (放行)
    "forum": {"cron": "0 4 * * *", "cron_local": True},  # 论坛每天当地 04:00 搜
}
"""(fork) 只在新装 (还没有配置文件) 时明写进去的设置. 不改字段默认值: 已有的配置文件里与默认相同的项是省略的, 改默认值会改变它们的含义."""


class ConfigManager:
    """热重载配置. 加载优先级: TOML 文件值 > 代码默认值."""

    def __init__(self, cold: ColdSettings, hot: HotSettings) -> None:
        self._cold = cold
        # (fork) 本次启动时的设置: 与当前值比对, 找出改了但要重启才生效的项 (见 ``restart_pending``).
        self._startup_hot = hot
        self._set_hot(hot)

    def _set_hot(self, hot: HotSettings) -> None:
        """换入当前配置, 并把其中的密钥值登记给日志兜底脱敏 (只读收集, 见 ``secret_scrub``)."""
        self._hot = hot
        register_secrets(hot.model_dump(mode="json"))
        register_lan_hosts(hot.model_dump(mode="json"))  # (fork) 助理遮蔽局域网主机名
        set_english_max_chars(hot.llm.refusal_english_max_chars)  # (fork) 译文拒答判定
        register_version_folders((rule.path, rule.version) for rule in hot.nfo.version_folders)  # (fork) 查重与整理用

    @property
    def cold(self) -> ColdSettings:
        return self._cold

    @property
    def hot(self) -> HotSettings:
        return self._hot

    @property
    def startup_hot(self) -> HotSettings:
        """(fork) 本次启动时加载的设置; 进程不重启就不变."""
        return self._startup_hot

    @classmethod
    def with_cold(cls, cold: ColdSettings | None = None) -> ConfigManager:
        """TOML 不存在时写入默认文件再加载."""
        if cold is None:
            cold = ColdSettings()
        ensure_outside_source_checkout(cold.data_dir)

        config_path = cold.config_path

        if config_path.exists():
            with open(config_path, "rb") as f:
                toml_data = tomllib.load(f)
        else:
            toml_data = {}
            config_path.parent.mkdir(parents=True, exist_ok=True)
            default_content = HotSettings().model_dump(mode="json", exclude_none=True, exclude_defaults=True)
            default_content |= _NEW_INSTALL_SETTINGS
            cls._write_toml(config_path, default_content)
            toml_data = default_content

        hot = HotSettings.load_lenient(toml_data)

        manager = cls(cold=cold, hot=hot)
        if _stale_tier_keys(toml_data):  # (fork) 旧版留下的档次键: 启动时从文件里清掉, 之后各子任务不再各报一次
            manager._persist(hot)
        return manager

    def update(self, patch: HotSettings | dict, *, confirm_clear: Collection[str] = ()) -> None:
        """校验通过后持久化并交换引用. 校验失败不改动当前配置. ``confirm_clear`` 见 ``preview``."""
        if isinstance(patch, HotSettings):
            patch = patch.model_dump(exclude_unset=True)
        if not patch:
            return

        new_hot = self.preview(patch, confirm_clear=confirm_clear)
        # (fork) 确认过的清空也记下来 (只有路径): 以后查「谁把登录清了」有据可查.
        cleared = check_clears(HotSettings, self._hot.model_dump(), new_hot.model_dump(), confirm_clear)

        self._persist(new_hot)
        old_hot = self._hot
        self._set_hot(new_hot)
        log_settings_change(
            old_hot.model_dump(mode="json"), new_hot.model_dump(mode="json")
        )  # (fork) 审计: 只记字段路径
        if cleared:
            logger.warning("saved settings cleared", paths=cleared)

    def ensure_discard_keys(self) -> bool:
        """(fork) 启动时把当前与历史密码补进钥匙表 (可重复跑); 有改动才落盘, 返回是否改了."""
        current = self._hot.model_dump()
        merged = deepcopy(current)
        _sync_discard_keys(current, merged)
        if merged["discard"] == current["discard"]:
            return False
        new_hot = HotSettings(**merged)
        self._persist(new_hot)
        self._set_hot(new_hot)
        return True

    def snapshot(self) -> ConfigSnapshot:
        """记下当前内存配置与 config.toml 的原始字节, 供 ``restore`` 在后续步骤失败时整体回退."""
        path = self._cold.config_path
        return ConfigSnapshot(hot=self._hot, file_bytes=path.read_bytes() if path.exists() else None)

    def restore(self, snapshot: ConfigSnapshot) -> None:
        """把内存配置与 config.toml 恢复到 ``snapshot`` 记下的状态; 文件按原字节写回."""
        path = self._cold.config_path
        if snapshot.file_bytes is None:
            path.unlink(missing_ok=True)
        else:
            fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=".config_", suffix=".toml.tmp")
            with os.fdopen(fd, "wb") as f:
                f.write(snapshot.file_bytes)
            Path(tmp_path).replace(path)
        self._set_hot(snapshot.hot)

    def preview(self, patch: HotSettings | dict, *, confirm_clear: Collection[str] = ()) -> HotSettings:
        """校验补丁但不持久化, 也不改动当前配置.

        (fork) 会清空已保存的凭据 / 出口、而路径不在 ``confirm_clear`` 里时抛 ``ClearConfirmRequired`` (``config/clear_guard.py``)."""
        if isinstance(patch, HotSettings):
            patch = patch.model_dump(exclude_unset=True)
        if not patch:
            return self._hot.model_copy(deep=True)
        current = self._hot.model_dump()
        merged = _deep_merge(current, patch, HotSettings)
        _sync_discard_keys(current, merged)
        _drop_stale_cookie_expires(current, merged)
        result = HotSettings(**merged)
        check_clears(HotSettings, current, result.model_dump(), confirm_clear)  # (fork)
        return result

    def _persist(self, hot: HotSettings) -> None:
        """临时文件 + os.replace."""
        config_path = self._cold.config_path
        config_path.parent.mkdir(parents=True, exist_ok=True)

        data = hot.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
        _apply_site_default_omission(hot, data)
        scraping_data = data.get("scraping")
        if isinstance(scraping_data, dict) and "rescue_routes" in scraping_data:
            # 路由落盘时 seen 必须一并落盘 (它等于当前默认时会被 exclude_defaults 略去, 之后新增默认站就分不清用户删过哪些)
            scraping_data["rescue_routes_seen"] = hot.model_dump(mode="json")["scraping"]["rescue_routes_seen"]
        javten = hot.scraping.site_config.get(SiteName.JAVTEN)
        if javten is not None and [str(b) for b in javten.browser_backend] == _OLD_JAVTEN_BACKEND:
            # (fork) 用户现在自己选了只用 solver: 记下来, 下次加载不当成旧默认去掉
            data.setdefault("scraping", {})["javten_solver_only_kept"] = True
        corner = (data.get("network") or {}).get("browser", {}).get("corner_window")
        if isinstance(corner, dict) and "sites" in corner:  # (fork) 名单落盘时「见过的默认项」一并落盘
            corner["sites_seen"] = hot.network.browser.corner_window.sites_seen
        full = hot.model_dump(mode="json")
        # 同理: 列表 / 路由落盘时「已见过的默认项」一并落盘, 之后新增的默认项才分得清用户删过哪些
        for section, key, seen_key in (
            ("scraping", "content_routes", "content_routes_seen"),
            ("actor_scraping", "profile_sites", "profile_sites_seen"),
            ("facet_dedup", "llm_auto_merge_kinds", "llm_auto_merge_kinds_seen"),
        ):
            part = data.get(section)
            if isinstance(part, dict) and key in part:
                part[seen_key] = full[section][seen_key]
        cloud115 = data.get("cloud115")
        if isinstance(cloud115, dict) and "archive_groups" in cloud115:
            # (fork) 每组都写明: 没有这两个键的分组表是有总集编 / 待弃置分组以前存下的, 读回时会补上 (见 Cloud115Config)
            for saved, group in zip(cloud115["archive_groups"], hot.cloud115.archive_groups, strict=True):
                saved["compilation"] = group.compilation
                saved["discard"] = group.discard
        apply_site_field_omission(hot.scraping.site_config, _SITE_CONFIG_DEFAULTS, data)  # (fork) 代理池
        self._write_toml(config_path, data)

    @staticmethod
    def _write_toml(path: Path, data: dict[str, dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)

        fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=".config_", suffix=".toml.tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                tomli_w.dump(data, f)
            Path(tmp_path).replace(path)
        except BaseException:
            with contextlib.suppress(OSError):
                Path(tmp_path).unlink()
            raise
