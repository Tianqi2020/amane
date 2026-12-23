"""(fork) 每部影片在片商官网 (含 MGStage 与它们的存档) 与 DMM (含镜像) 上的系列名: 官网叫法与 DMM 叫法对照的原始数据. 只读."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import bindparam, text

from ...aggregate.actor_merge import OFFICIAL_ACTOR_SITES
from ...aggregate.stale import IDENTITY_MARK, STALE_MARK, current_sources
from ...enums import SiteName
from .base import RepositoryMixinBase

__all__ = ["FilmSeriesNames", "SeriesOfficialNamesRepoMixin"]

_DMM_FAMILY = frozenset(str(site) for site in (SiteName.DMM, SiteName.R18DEV, SiteName.WAYBACK_DMM))
_MAKER_SITES = (OFFICIAL_ACTOR_SITES | {str(SiteName.WAYBACK_MGSTAGE)}) - _DMM_FAMILY

# 只取系列名、系列 ID 与两个标记, 不把整列 raw 读进内存; r18dev 按语言分开存, 只取日文的.
_ROWS = text(
    f"""
    SELECT m.number, m.series, j.key, json_extract(j.value, '$.series'), json_extract(j.value, '$.series_id'),
           json_type(j.value, '$.{STALE_MARK}') IS NOT NULL, json_type(j.value, '$.{IDENTITY_MARK}'),
           json_extract(j.value, '$.{IDENTITY_MARK}.state')
    FROM metadata AS m, json_each(CASE WHEN json_valid(m.raw) THEN m.raw ELSE '{{}}' END) AS j
    WHERE m.discarded_at IS NULL AND j.type = 'object' AND j.key IN :sites
      AND json_type(j.value, '$.series') = 'text'
    """
).bindparams(bindparam("sites", expanding=True))


@dataclass
class FilmSeriesNames:
    """一部影片: 库里的系列名、片商官网给的系列名 (站点 → 名字)、DMM 与镜像给的系列名和系列 ID."""

    number: str
    series: str | None
    maker: dict[str, str] = field(default_factory=dict)
    dmm: set[tuple[str, str | None]] = field(default_factory=set)
    """(系列名, DMM 系列 ID); 存档页没有 ID."""


class SeriesOfficialNamesRepoMixin(RepositoryMixinBase):
    async def list_film_series_names(self) -> list[FilmSeriesNames]:
        """没弃置的影片里, 片商官网或 DMM 至少一方给了系列名的; 旧快照与身份存疑的不算."""
        sites = [*sorted(_DMM_FAMILY), f"{SiteName.R18DEV}:jp", *sorted(_MAKER_SITES)]
        async with self._session() as session:
            rows = (await (await session.connection()).execute(_ROWS, {"sites": sites})).all()
        films: dict[tuple[str, str | None], FilmSeriesNames] = {}
        for number, series, key, name, series_id, stale, identity, state in rows:
            marks: dict[str, object] = {}
            if stale:
                marks[STALE_MARK] = {}
            if identity is not None:
                marks[IDENTITY_MARK] = {"state": state}
            if not name.strip() or not current_sources({key: marks}):
                continue
            film = films.setdefault((number, series), FilmSeriesNames(number, series))
            if key.split(":", 1)[0] in _DMM_FAMILY:
                known = str(series_id).strip() if series_id is not None else ""
                film.dmm.add((name.strip(), known or None))
            else:
                film.maker[key] = name.strip()
        return list(films.values())
