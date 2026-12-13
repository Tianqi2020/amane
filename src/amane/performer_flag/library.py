"""库内影片 -> 判定输入 (``LibraryFilm``): 只用各站当前快照 (``aggregate.stale.current_sources``), 旧 NFO 的署名不算网上署名 (Q178).

署名口径: 片有官方署名 (DMM / r18dev / MGS / 片商官网, 演员表非空) 时只认官方署名里的名字; 没有官方署名才认任一非旧 NFO 的站.
众包站 (javbus 等) 单独列出、官方漏掉的名字不当证据, 只作为「未证实署名」记进依据 (REAL-923 的「那々未」就是这种).
带括号的署名 (``木下ひまり（花沢ひまり）``) 先拆成主名与括号别名, 每段各取比对键.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from ..aggregate.actor_merge import costar_pieces
from ..aggregate.stale import current_sources
from ..aggregate.unmask import MAKER_SITES, STORE_SITES
from ..enums import SiteName
from ..utils.name_key import match_key as _match_key
from .categories import DMM_CATEGORIES
from .judge import LibraryFilm
from .numbers import key_of_number

_LOCAL_SITE = "local_nfo"
DMM_SITES = frozenset({"dmm", "r18dev", "wayback_dmm"})
"""类目取自这些站的快照 (DMM 本站、r18dev 数据包、DMM 的网页存档)."""
_UNCENSORED_MAKER_SITES = frozenset(
    {
        SiteName.CARIBBEANCOM,
        SiteName.ONEPONDO,
        SiteName.TENMUSUME,
        SiteName.HEYZO,
        SiteName.PACOPACOMAMA,
        SiteName.MURAMURA,
        SiteName.KIN8,
        SiteName.H4610,
        SiteName.H0930,
        SiteName.C0930,
    }
)
OFFICIAL_SITES = frozenset(
    str(s)
    for s in (STORE_SITES | MAKER_SITES | _UNCENSORED_MAKER_SITES | {SiteName.WAYBACK_DMM, SiteName.WAYBACK_OFFICIAL})
)
"""官方署名来源: 平台 (DMM / r18dev / MGS) 与片商自己的演员表 (片商官网各站, 与 ``aggregate.unmask`` 的清单共用; 无码片商站); 众包站与旧 NFO 不是."""


@lru_cache(maxsize=262144)
def match_key(name: str) -> str:
    """``utils.name_key.match_key`` 的带缓存版: 全量重算时同一个署名在成千上万部片里反复出现, 比对键的转换 (繁简转换等) 是大头."""
    return _match_key(name)


def site_of(key: str) -> str:
    return key.split(":", 1)[0]


def _actor_name(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        return str(item.get("name") or "")
    return ""


def _pieces(name: str) -> dict[str, str]:
    """一个署名拆出的各写法: 比对键 -> 原写法 (主名与括号别名)."""
    out: dict[str, str] = {}
    pieces = costar_pieces(name)
    if len(pieces) > 1 and pieces[0] not in pieces[1:]:
        pieces = pieces[1:]  # 带括号的原写法拆开后不留整串
    for piece in pieces:
        key = match_key(piece)
        if key:
            out.setdefault(key, piece)
    return out


def film_from_row(metadata_id: int, number: str, raw: Mapping[str, Any] | None) -> LibraryFilm:
    official: dict[str, tuple[str, set[str]]] = {}
    other: dict[str, tuple[str, set[str]]] = {}
    dmm: dict[str, None] = {}
    for key, snapshot in current_sources(raw).items():
        site = site_of(key)
        if not isinstance(snapshot, Mapping) or site == _LOCAL_SITE:
            continue
        bucket = official if site in OFFICIAL_SITES else other
        for item in snapshot.get("actors") or ():
            name = _actor_name(item).strip()
            if not name:
                continue
            for mk, piece in _pieces(name).items():
                bucket.setdefault(mk, (piece, set()))[1].add(site)
        if site in DMM_SITES:
            for tag in snapshot.get("tags") or ():
                if isinstance(tag, str) and tag.strip() in DMM_CATEGORIES:
                    dmm[tag.strip()] = None
    if official:
        used = official
        unofficial = {mk: (piece, sorted(sites)) for mk, (piece, sites) in other.items() if mk not in official}
    else:
        used = other
        unofficial = {}
    return LibraryFilm(
        metadata_id=metadata_id,
        number=number,
        key=key_of_number(number),
        web_names=frozenset(used),
        web_writings={mk: piece for mk, (piece, _) in used.items()},
        unofficial_names={mk: tuple(sites) for mk, (_, sites) in unofficial.items()},
        unofficial_writings={mk: piece for mk, (piece, _) in unofficial.items()},
        dmm_names=tuple(dmm),
    )
