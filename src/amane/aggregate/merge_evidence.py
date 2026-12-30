"""(fork) 两个演员条目「能不能当同一人」的两项证据口径; 纯函数, 不读库.

- 错挂片: 一部片各网上来源的出演名单只署另一位的名字、没有一个来源署挂着它的这一位, 它不能当两人重合的证据, 也说明它挂错了人.
- 两条官方记录: 两边的 DMM 女优编号不同, 资料站又各给两人单立一个条目 (编号不同, 没有一个相同).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping

from .actor_dup import normalize_id
from .actor_identity import identity_key, source_group
from .actor_merge import NON_INDEPENDENT_SITES
from .actor_site_ids import credit_parts
from .name_keyed_pages import NOT_OWN_PAGE_SITES
from .stale import current_sources

__all__ = ["misfiled", "name_keys", "separate_official_entries", "written_groups", "written_names"]

_NOT_ENTRY_KEYS = NOT_OWN_PAGE_SITES | {"fanza", "twitter", "instagram"}


def name_keys(names: Iterable[str]) -> set[str]:
    """名字 (含 ``甲（乙）`` 的各段) 的比对键."""
    return {k for n in names if n for part in credit_parts(n) if (k := identity_key(part))}


def written_names(raw: object) -> set[str]:
    """影片 ``raw`` 里网上各来源 (旧 NFO 等 ``NON_INDEPENDENT_SITES`` 不算) 出演名单写着的名字."""
    found: set[str] = set()
    if not isinstance(raw, Mapping):
        return found
    for site, snapshot in current_sources(dict(raw)).items():
        actors = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
        if site.split(":", 1)[0] in NON_INDEPENDENT_SITES or not isinstance(actors, list):
            continue
        for item in actors:
            if isinstance(item, Mapping) and isinstance(name := item.get("name"), str):
                found.update(credit_parts(name))
    return found


def misfiled(raw: object, own: Collection[str], theirs: Collection[str]) -> bool:
    """这部片挂在 ``own`` 名下, 来源却只署 ``theirs`` (比对键). 来源没写名单的不算."""
    written = name_keys(written_names(raw))
    return bool(written & set(theirs)) and not written & set(own)


def written_groups(raw: object, keys: Collection[str]) -> set[str]:
    """出演名单里写着 ``keys`` (比对键) 之一的独立来源组 (口径同 ``written_names``)."""
    found: set[str] = set()
    if not isinstance(raw, Mapping):
        return found
    for site, snapshot in current_sources(dict(raw)).items():
        base = site.split(":", 1)[0]
        actors = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
        if base in NON_INDEPENDENT_SITES or not isinstance(actors, list):
            continue
        names = [n for item in actors if isinstance(item, Mapping) and isinstance(n := item.get("name"), str)]
        if name_keys(names) & set(keys):
            found.add(source_group(base.removesuffix("_film")))
    return found


def separate_official_entries(
    dmm_a: Collection[str],
    dmm_b: Collection[str],
    ids_a: Mapping[str, object] | None,
    ids_b: Mapping[str, object] | None,
) -> str | None:
    """两边 DMM 女优编号不同、资料站各有独立条目时返回说明, 否则 ``None``.

    任一个资料站给两边同一个编号就不算 (那个站认为是一个人); 一边没有 DMM 编号也不算."""
    if not dmm_a or not dmm_b or set(dmm_a) & set(dmm_b):
        return None
    apart: list[str] = []
    for key in sorted((set(ids_a or {}) & set(ids_b or {})) - _NOT_ENTRY_KEYS):
        one, two = normalize_id(key, (ids_a or {})[key]), normalize_id(key, (ids_b or {})[key])
        if not one or not two:
            continue
        if one == two:
            return None
        apart.append(key)
    if not apart:
        return None
    return (
        f"DMM 女优编号不同 ({'、'.join(sorted(dmm_a))} / {'、'.join(sorted(dmm_b))}), "
        f"{'、'.join(apart)} 给两人各有独立条目"
    )
