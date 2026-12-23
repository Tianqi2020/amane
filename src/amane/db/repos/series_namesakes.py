"""(fork) 不同片商的同名系列分开存: 库里的系列以名字为键, 两家片商各有一个同名系列时, 影片会全并到先入库的那个名下.

认定只看影片自己的来源快照 (身份已核对的 DMM / r18dev, DMM 页面优先) 与片商, 两条都满足才分开:

- 这部片的 DMM 系列 ID 不是库里这个名字的主人: 用这个名字的影片里, 另一个 DMM 系列 ID 的片不比它少;
- 这部片的片商没有出现在主人的影片里. 片商相同而 ID 不同是 DMM 给同一系列开了两个 ID, 不分开 (清单由 ``crawlers/series_twins.py`` 合起来).

分开的写作「名字（片商）」, 与 DMM 自己区分同名系列的写法一致; 用户把它并回去的规则照样生效. 没有系列 ID 的片认不出是哪一家的, 不动.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.stale import IDENTITY_MARK, STALE_MARK, current_sources
from ...aggregate.unmask import wildcard_either
from ...enums import SiteName
from ...utils.name_key import match_key
from ..models import Metadata

__all__ = ["is_named", "namesake_name", "namesake_series", "same_series_name"]

_SITES: Final = (str(SiteName.DMM), f"{SiteName.R18DEV}:jp", str(SiteName.R18DEV))
"""带 DMM 系列 ID 的快照, 先列的优先."""

# 只取快照的系列名、系列 ID 与两个标记, 不把整列 raw 读进内存.
_OTHERS = text(
    f"""
    SELECT m.id, m.studio, j.key, json_extract(j.value, '$.series'), json_extract(j.value, '$.series_id'),
           json_type(j.value, '$.{STALE_MARK}') IS NOT NULL, json_type(j.value, '$.{IDENTITY_MARK}'),
           json_extract(j.value, '$.{IDENTITY_MARK}.state')
    FROM metadata AS m, json_each(CASE WHEN json_valid(m.raw) THEN m.raw ELSE '{{}}' END) AS j
    WHERE m.series = :series AND m.id IS NOT :own AND m.studio IS NOT NULL
      AND j.type = 'object' AND j.key IN (:dmm, :r18_jp, :r18)
    """
)
_OTHER_STUDIO = text("SELECT 1 FROM metadata WHERE series = :series AND id IS NOT :own AND studio != :studio LIMIT 1")


def same_series_name(name: str | None, series: str | None) -> bool:
    """来源给的系列名就是库里这个系列: 写法相同, 或一方是另一方的打码写法 (DMM 系列名被和谐, 库里存的是还原后的)."""
    if not name or not series:
        return False
    left, right = match_key(name), match_key(series)
    return left == right or wildcard_either(left, right)


def namesake_name(series: str, studio: str) -> str:
    return f"{series}（{studio}）"


def is_named(series: str | None, name: str, studio: str | None) -> bool:
    """库里的系列 ``series`` 是不是来源给的系列名 ``name`` 按片商分开后的写法."""
    return bool(studio) and same_series_name(namesake_name(name, studio or ""), series)


def _series_id(sources: Mapping[str, Any], series: str) -> str | None:
    """有效快照里同名系列的 DMM 系列 ID, DMM 页面给的优先."""
    for site in _SITES:
        snapshot = sources.get(site)
        if not isinstance(snapshot, Mapping):
            continue
        name, series_id = snapshot.get("series"), snapshot.get("series_id")
        if isinstance(name, str) and series_id and same_series_name(name, series):
            return str(series_id)
    return None


async def namesake_series(session: AsyncSession, meta: Metadata, series: str) -> str:
    """影片要写入系列 ``series`` (已归到库里的写法) 时该用的名字: 那个名字是别家片商的系列时带上片商, 否则原样返回."""
    if not meta.studio or "series" in (meta.locked_fields or []):
        return series
    own = _series_id(current_sources(meta.raw), series)
    if own is None:
        return series
    connection = await session.connection()
    scope = {"series": series, "own": meta.id}
    if (await connection.execute(_OTHER_STUDIO, {**scope, "studio": meta.studio})).first() is None:
        return series
    sites = {"dmm": _SITES[0], "r18_jp": _SITES[1], "r18": _SITES[2]}
    films: dict[int, dict[str, Any]] = defaultdict(dict)
    studios: dict[int, str] = {}
    for film, studio, key, name, series_id, stale, identity, state in (
        await connection.execute(_OTHERS, {**scope, **sites})
    ).all():
        snapshot: dict[str, Any] = {"series": name, "series_id": series_id}
        if stale:
            snapshot[STALE_MARK] = {}
        if identity is not None:
            snapshot[IDENTITY_MARK] = {"state": state}
        films[film][key] = snapshot
        studios[film] = studio
    ids = {film: _series_id(current_sources(raw), series) for film, raw in films.items()}
    others = Counter(series_id for series_id in ids.values() if series_id is not None and series_id != own)
    if not others:
        return series
    # 数量相同时名字归先入库的, 新来的带片商
    owner, count = min(others.items(), key=lambda item: (-item[1], item[0]))
    if count < 1 + sum(series_id == own for series_id in ids.values()):
        return series
    if meta.studio in {studios[film] for film, series_id in ids.items() if series_id == owner}:
        return series
    return namesake_name(series, meta.studio)
