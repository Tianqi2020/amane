"""本地系列与清单关联的校验与清理 (fork): 联动作品错挂、0 部片的系列、指向已删系列 / 清单的关联, 以及系列合并时关联随目标走."""

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import bindparam, func, text
from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.stale import IDENTITY_MARK, STALE_MARK, current_sources
from ...crawlers.series_link import is_foreign_link, names_related
from ...enums import SiteName
from ..models import (
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    SeriesCatalogWork,
    metadata_number_matches,
)
from ..repo_types import _utcnow
from .series_namesakes import is_named, same_series_name

_SAMPLES: Final = 30
FOREIGN_LINK_ERROR: Final = "疑为联动作品"
"""联动作品错挂的结论记在关联的 ``error`` 开头; 带它的系列全量刷新时不重复解析, 依据变了除外 (``reopen_foreign``)."""
FOREIGN_RULE_VERSION: Final = 1
"""联动作品判定规则 (``crawlers/series_link.py``) 改了就加一, 旧结论随下次全量刷新重判."""


_QUOTED_CATALOG: Final = re.compile(r"DMM 系列「(.+)」对不上")


async def foreign_basis(session: AsyncSession, series_name: str, error: str | None) -> str:
    """判定依据: 规则版本 + 本地系列名下影片各来源快照给的 (系列名, 系列编号) + 相关清单现在的判定结果.

    (fork, Q239) 相关清单: 快照编号指到的, 以及结论 ``error`` 里写的那个. 记它的 (编号, 名字, 现在判不判得出错挂):
    清单改名、清单名下对得上的本地系列没了 / 改了名、判定代码变了 (忘了加版本号也算), 结论都会撤掉重判.
    """
    rows = (await session.exec(select(Metadata.raw).where(col(Metadata.series) == series_name))).all()
    pairs = {
        (str(snap.get("series")), str(snap.get("series_id")))
        for raw in rows
        for snap in current_sources(raw).values()
        if snap.get("series_id")
    }
    quoted = _QUOTED_CATALOG.search(error or "")
    related = (
        await session.exec(
            select(SeriesCatalog)
            .where(
                col(SeriesCatalog.dmm_series_id).in_([series_id for _, series_id in pairs])
                | (col(SeriesCatalog.name) == (quoted[1] if quoted else None))
            )
            .order_by(col(SeriesCatalog.dmm_series_id))
        )
    ).all()
    verdicts = [
        (
            c.dmm_series_id,
            c.name,
            is_foreign_link(series_name, c.name, await _sibling_names(session, c.id, series_name)),
        )
        for c in related
    ]
    digest = hashlib.sha1(json.dumps([sorted(pairs), verdicts], ensure_ascii=False).encode()).hexdigest()[:16]
    return f"{FOREIGN_RULE_VERSION}:{digest}"


async def _sibling_names(session: AsyncSession, catalog_id: int | None, series_name: str) -> list[str]:
    """关联在这个清单上的其它本地系列名."""
    names = await session.exec(
        select(Series.name)
        .join(SeriesCatalogLink, col(SeriesCatalogLink.series_id) == col(Series.id))
        .where(col(SeriesCatalogLink.catalog_id) == catalog_id)
    )
    return [n for n in names.all() if n != series_name]


async def reopen_foreign(session: AsyncSession) -> list[str]:
    """依据变了 (或没记过依据) 的联动作品结论撤掉, 让全量刷新重新解析; 返回系列名. 调用方持写锁并提交."""
    stmt = (
        select(SeriesCatalogLink, Series.name)
        .join(Series, col(Series.id) == col(SeriesCatalogLink.series_id))
        .where(
            col(SeriesCatalogLink.catalog_id).is_(None),
            col(SeriesCatalogLink.error).like(f"{FOREIGN_LINK_ERROR}%"),
        )
    )
    reopened: list[str] = []
    for link, name in (await session.exec(stmt)).all():
        if link.foreign_basis != await foreign_basis(session, name, link.error):
            await session.delete(link)
            reopened.append(name)
    return reopened


@dataclass
class LinkPruneReport:
    """清理 (或预演) 的结果; ``removed`` 的键是原因, 值是该原因下受影响的关联数."""

    removed: dict[str, int] = field(default_factory=dict)
    samples: list[str] = field(default_factory=list)

    def add(self, reason: str, line: str) -> None:
        self.removed[reason] = self.removed.get(reason, 0) + 1
        if len(self.samples) < _SAMPLES:
            self.samples.append(f"{reason}: {line}")

    @property
    def total(self) -> int:
        return sum(self.removed.values())


REASON_MISSING_SERIES: Final = "series_missing"
REASON_MISSING_CATALOG: Final = "catalog_missing"
REASON_NO_FILMS: Final = "no_films"
REASON_FOREIGN: Final = "foreign"


async def foreign_reason(
    session: AsyncSession, series_name: str, dmm_series_id: str, dmm_name: str | None
) -> str | None:
    """本地系列 ``series_name`` 要关联 DMM 系列 ``dmm_series_id`` 时, 是联动作品错挂就返回原因, 否则 None."""
    catalog = (
        await session.exec(select(SeriesCatalog).where(col(SeriesCatalog.dmm_series_id) == dmm_series_id))
    ).first()
    catalog_name = catalog.name if catalog is not None else dmm_name
    if catalog is None or catalog_name is None:
        return None
    if is_foreign_link(series_name, catalog_name, await _sibling_names(session, catalog.id, series_name)):
        return f"{FOREIGN_LINK_ERROR}: 名字与 DMM 系列「{catalog_name}」对不上, 该清单另有名字对得上的本地系列"
    return None


async def prune_links(session: AsyncSession, *, dry_run: bool) -> LinkPruneReport:
    """清掉无效的关联; 联动作品错挂的改记为「未解析」 (留原因, 不再关联), 其余直接删除. 调用方持写锁并提交."""
    report = LinkPruneReport()
    links = list((await session.exec(select(SeriesCatalogLink))).all())
    series = {s.id: s.name for s in (await session.exec(select(Series))).all() if s.id is not None}
    catalogs = {c.id: c for c in (await session.exec(select(SeriesCatalog))).all() if c.id is not None}
    with_films = set(
        (await session.exec(select(col(Metadata.series)).where(col(Metadata.series).is_not(None)).distinct())).all()
    )
    drop: list[int] = []
    survivors: dict[int, list[SeriesCatalogLink]] = defaultdict(list)
    for link in links:
        name = series.get(link.series_id)
        if name is None:
            report.add(REASON_MISSING_SERIES, f"系列 {link.series_id}")
            drop.append(link.series_id)
        elif link.catalog_id is not None and link.catalog_id not in catalogs:
            report.add(REASON_MISSING_CATALOG, f"{name} -> 目录 {link.catalog_id}")
            drop.append(link.series_id)
        elif link.catalog_id is not None and name not in with_films:
            report.add(REASON_NO_FILMS, f"{name} -> 目录 {link.catalog_id}")
            drop.append(link.series_id)
        elif link.catalog_id is not None:
            survivors[link.catalog_id].append(link)
    demote: list[SeriesCatalogLink] = []
    for catalog_id, group in survivors.items():
        if len(group) < 2:
            continue
        catalog = catalogs[catalog_id]
        for link in group:
            others = [series[o.series_id] for o in group if o is not link]
            if is_foreign_link(series[link.series_id], catalog.name, others):
                report.add(REASON_FOREIGN, f"{series[link.series_id]} -> 目录 {catalog_id} {catalog.name}")
                demote.append(link)
    if dry_run:
        return report
    for chunk_start in range(0, len(drop), 500):
        await session.exec(
            sqla_delete(SeriesCatalogLink).where(
                col(SeriesCatalogLink.series_id).in_(drop[chunk_start : chunk_start + 500])
            )
        )
    for link in demote:
        catalog_name = catalogs[link.catalog_id].name if link.catalog_id in catalogs else ""
        link.catalog_id = None
        link.error = f"{FOREIGN_LINK_ERROR}: 名字与 DMM 系列「{catalog_name}」对不上, 该清单另有名字对得上的本地系列"
        link.checked_at = _utcnow()
        session.add(link)
    await session.flush()
    for link in demote:  # (fork, Q239) 全部改记完再记依据: 依据里有清单名下还剩哪些系列
        link.foreign_basis = await foreign_basis(session, series[link.series_id], link.error)
        session.add(link)
    await session.flush()
    return report


async def carry_links_on_merge(session: AsyncSession, target_id: int, source_ids: Collection[int]) -> None:
    """系列合并: 目标没有清单关联时沿用来源里已解析的一条, 再删掉来源的关联, 不留重复关联."""
    target = await session.get(SeriesCatalogLink, target_id)
    if target is None or target.catalog_id is None:
        sources = (
            await session.exec(
                select(SeriesCatalogLink)
                .where(
                    col(SeriesCatalogLink.series_id).in_(list(source_ids)),
                    col(SeriesCatalogLink.catalog_id).is_not(None),
                )
                .order_by(col(SeriesCatalogLink.series_id))
            )
        ).all()
        if sources:
            if target is None:
                target = SeriesCatalogLink(series_id=target_id)
            target.catalog_id = sources[0].catalog_id
            target.error = None
            target.checked_at = _utcnow()
            session.add(target)
    await session.flush()
    await session.exec(sqla_delete(SeriesCatalogLink).where(col(SeriesCatalogLink.series_id).in_(list(source_ids))))


@dataclass(frozen=True)
class SeriesLinkEvidence:
    """一条已有关联, 与本地系列名下影片的来源快照给出的 (系列名, DMM 系列 ID)."""

    series_id: int
    series_name: str
    catalog_id: int
    dmm_series_id: str
    subscribed: bool
    error: str | None
    named_ids: frozenset[tuple[int, bool, str, str]]
    """(影片 id, 是否 DMM 页面给的, 系列名, DMM 系列 ID); 其余是 r18 镜像给的."""


# 只取快照的系列名、系列 ID 与两个标记, 不把整列 raw 读进内存. 系列 ID 只有 DMM 与 r18dev (按语言分开存) 的快照带.
_EVIDENCE_SQL = f"""
    SELECT DISTINCT l.series_id, s.name, c.id, c.dmm_series_id, c.subscribed_at IS NOT NULL, l.error,
           json_extract(j.value, '$.series'), json_extract(j.value, '$.series_id'),
           json_type(j.value, '$.{STALE_MARK}'),
           json_type(j.value, '$.{IDENTITY_MARK}'), json_extract(j.value, '$.{IDENTITY_MARK}.state'),
           m.id, j.key = :dmm, m.studio
    FROM series_catalog_links AS l
    JOIN series AS s ON s.id = l.series_id
    JOIN series_catalogs AS c ON c.id = l.catalog_id
    JOIN metadata AS m ON m.series = s.name AND m.raw IS NOT NULL, json_each(m.raw) AS j
    WHERE j.type = 'object' AND (j.key IN (:dmm, :r18dev) OR j.key LIKE :r18dev_lang)
      AND json_extract(j.value, '$.series_id') IS NOT NULL
"""


async def link_evidence(session: AsyncSession, catalog_ids: Collection[int] | None) -> list[SeriesLinkEvidence]:
    """已有关联与影片快照里的系列 ID (旧快照与身份存疑的不算); 快照没给过 ID 的关联不列. ``catalog_ids`` 为空表示全部."""
    if catalog_ids is not None and not catalog_ids:
        return []
    params: dict[str, Any] = {
        "dmm": str(SiteName.DMM),
        "r18dev": str(SiteName.R18DEV),
        "r18dev_lang": f"{SiteName.R18DEV}:%",
    }
    stmt = text(_EVIDENCE_SQL)
    if catalog_ids is not None:
        stmt = text(f"{_EVIDENCE_SQL} AND c.id IN :catalogs").bindparams(bindparam("catalogs", expanding=True))
        params["catalogs"] = list(catalog_ids)
    links: dict[int, tuple[Any, ...]] = {}
    named: dict[int, set[tuple[int, bool, str, str]]] = defaultdict(set)
    for *link, name, dmm_id, stale_type, identity_type, state, film_id, from_dmm, studio in (
        await (await session.connection()).execute(stmt, params)
    ).all():
        links[link[0]] = tuple(link)
        snapshot: dict[str, Any] = {}
        if stale_type is not None:
            snapshot[STALE_MARK] = {}
        if identity_type is not None:
            snapshot[IDENTITY_MARK] = {"state": state}
        if isinstance(name, str) and isinstance(dmm_id, str) and dmm_id and current_sources({"_": snapshot}):
            known_as = link[1] if is_named(link[1], name, studio) else name  # 按片商分开存的同名系列
            named[link[0]].add((film_id, bool(from_dmm), known_as, dmm_id))
    return [
        SeriesLinkEvidence(sid, series_name, catalog_id, dmm_series_id, bool(subscribed), error, frozenset(named[sid]))
        for sid, series_name, catalog_id, dmm_series_id, subscribed, error in links.values()
    ]


async def merged_series_ids(session: AsyncSession, catalog_id: int) -> list[str]:
    """(fork, Q534) 挂在这个清单上的本地系列并进过别的名字时, 影片快照里那些名字的 DMM 系列 ID; 清单要把它们的作品也列上.

    本地系列只能关联一个清单, 合并两个 DMM 系列后第二个的作品靠这里带进来. 只认分类规则并进来的名字 (没并过的另一个同名系列不算,
    那归 ``crawlers/series_twins.py`` 按片商认); 同一部片 DMM 页面给了的不看镜像给的; 已有清单且另有本地系列关联着的 ID 是那个系列的, 不取.
    """
    found: set[str] = set()
    own = ""
    for link in await link_evidence(session, [catalog_id]):
        own = link.dmm_series_id
        merged = (
            await session.exec(
                select(col(FacetRule.source_name)).where(
                    col(FacetRule.kind) == FacetKind.SERIES,
                    col(FacetRule.action) == FacetRuleAction.ALIAS,
                    col(FacetRule.target_name) == link.series_name,
                )
            )
        ).all()
        named = [
            (film, from_dmm, series_id)
            for film, from_dmm, name, series_id in link.named_ids
            if any(same_series_name(name, other) for other in merged)
        ]
        on_dmm = {film for film, from_dmm, _ in named if from_dmm}
        found |= {series_id for film, from_dmm, series_id in named if from_dmm or film not in on_dmm}
    found.discard(own)
    if not found:
        return []
    taken = await session.exec(
        select(col(SeriesCatalog.dmm_series_id))
        .join(SeriesCatalogLink, col(SeriesCatalogLink.catalog_id) == col(SeriesCatalog.id))
        .where(col(SeriesCatalog.dmm_series_id).in_(found))
    )
    return sorted(found - set(taken.all()))


MIN_FILM_MATCHES: Final = 2
"""按本地影片反查清单时, 至少要有这么多部本地影片出现在同一个清单里 (一部只能算巧合, 联动作品常常只有一部)."""
FILM_SHARE: Final = 0.5
"""名字与清单对得上时, 本地影片落在该清单里的比例至少这么多; 名字对不上要 ``FILM_SHARE_UNRELATED`` 与 ``MIN_FILM_MATCHES_UNRELATED`` 部."""
FILM_SHARE_UNRELATED: Final = 0.8
MIN_FILM_MATCHES_UNRELATED: Final = 3
LEAD_FACTOR: Final = 2
"""第一名的命中部数至少是第二名的这么多倍, 否则不定 (影片分散在几个清单里, 不知道属于哪个)."""


@dataclass(frozen=True)
class FilmCatalogMatch:
    catalog_id: int
    dmm_series_id: str
    name: str
    matched: int
    films: int


async def catalog_by_films(session: AsyncSession, series_name: str) -> FilmCatalogMatch | None:
    """本地系列按名字解析不出 DMM 系列 ID 时, 用它的本地影片反查: 影片的番号大多出现在哪个清单的作品里.

    门槛: 命中不少于 ``MIN_FILM_MATCHES`` 部且占本地影片的 ``FILM_SHARE`` 以上, 并且是第二名的 ``LEAD_FACTOR`` 倍以上;
    系列名与清单名对不上的要求更严 (``MIN_FILM_MATCHES_UNRELATED`` 部、``FILM_SHARE_UNRELATED``), 并且不能是联动作品错挂 (``foreign_reason``).
    """
    films = (
        await session.exec(select(func.count()).select_from(Metadata).where(col(Metadata.series) == series_name))
    ).one()
    if not films:
        return None
    rows = (
        await session.exec(
            select(col(SeriesCatalogWork.catalog_id), func.count(func.distinct(col(Metadata.id))))
            .join(Metadata, metadata_number_matches(col(SeriesCatalogWork.number)))
            .where(col(Metadata.series) == series_name)
            .group_by(col(SeriesCatalogWork.catalog_id))
        )
    ).all()
    ranked = sorted(((int(c), int(n)) for c, n in rows), key=lambda item: -item[1])
    if not ranked:
        return None
    best_id, matched = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    catalog = await session.get(SeriesCatalog, best_id)
    if catalog is None or matched < MIN_FILM_MATCHES or matched < runner_up * LEAD_FACTOR:
        return None
    share = matched / films
    related = names_related(series_name, catalog.name)
    if related and share < FILM_SHARE:
        return None
    if not related and (share < FILM_SHARE_UNRELATED or matched < MIN_FILM_MATCHES_UNRELATED):
        return None
    if await foreign_reason(session, series_name, catalog.dmm_series_id, catalog.name) is not None:
        return None
    return FilmCatalogMatch(best_id, catalog.dmm_series_id, catalog.name, matched, int(films))
