"""(fork) 系列总览只取列、在线程里算: 结果与逐个建 ORM 对象在事件循环上算的旧写法逐字段相同, 计算期间事件循环不停."""

from __future__ import annotations

import heapq
from collections import Counter
from operator import itemgetter
from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select

from amane.crawlers.models import SeriesWork
from amane.crawlers.series_facets import WorkFormat, WorkSource
from amane.crawlers.work_editions import CatalogEntry, other_edition_numbers
from amane.crawlers.work_number import canonical_number
from amane.db.models import (
    Metadata,
    SeriesCatalog,
    SeriesCatalogWork,
    SeriesKindSource,
    SeriesWorkKind,
    SeriesWorkStatus,
    metadata_number_matches,
)
from amane.db.repos import series_catalogs as module
from amane.db.repos.series_unlisted import site_listing, unlisted_works
from tests.loop_heartbeat import heartbeat

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def reference_summaries(repo: Repository) -> list[module.SeriesCatalogSummary]:
    """改动前的算法 (原样保留作对照)."""
    async with repo._session() as session:
        catalogs = list((await session.exec(select(SeriesCatalog))).all())
        ids = [c.id for c in catalogs if c.id is not None]
        series = await repo._catalog_series(session, ids)
        stmt = select(SeriesCatalogWork, module._status_expr()).outerjoin(
            Metadata, metadata_number_matches(col(SeriesCatalogWork.number))
        )
        rows = module._one_row_per_work((await session.exec(stmt)).all())
        rows += [row for films in (await unlisted_works(session)).values() for row in films]
        entries: dict[int, list[CatalogEntry]] = {i: [] for i in ids}
        for work, _status in rows:
            entries[work.catalog_id].append(CatalogEntry(work.number, work.content_id, work.title))
        limited_by_catalog = {i: other_edition_numbers(n) for i, n in entries.items()}

        def is_limited(work: SeriesCatalogWork) -> bool:
            return (
                work.kind is not SeriesWorkKind.ORIGINAL
                or canonical_number(work.number) in limited_by_catalog[work.catalog_id]
            )

        facts: dict[int, list[Any]] = {i: [] for i in ids}
        for work, _status in rows:
            facts[work.catalog_id].append((work.title, site_listing(work), is_limited(work)))
        views = {c.id: module.catalog_view(c, facts[c.id]) for c in catalogs if c.id is not None}
        counts: dict[int, Counter[SeriesWorkStatus]] = {i: Counter() for i in ids}
        new: Counter[int] = Counter()
        total: Counter[int] = Counter()
        limited: Counter[int] = Counter()
        limited_kinds: dict[int, Counter[SeriesWorkKind]] = {i: Counter() for i in ids}
        unsure: Counter[int] = Counter()
        covers: dict[int, list[Any]] = {i: [] for i in ids}
        for work, raw_status in rows:
            catalog_id = work.catalog_id
            if not views[catalog_id].visible(work.title, site_listing(work)):
                continue
            if is_limited(work):
                limited[catalog_id] += 1
                limited_kinds[catalog_id][
                    SeriesWorkKind.EDITION if work.kind is SeriesWorkKind.ORIGINAL else work.kind
                ] += 1
                continue
            status = SeriesWorkStatus(raw_status)
            cover_key = (status is not SeriesWorkStatus.MISSING, work.release or "", work.number)
            covers[catalog_id].append((cover_key, work))
            total[catalog_id] += 1
            if module.is_kind_unsure(work):
                unsure[catalog_id] += 1
            if status is not SeriesWorkStatus.MISSING or work.in_source:
                counts[catalog_id][status] += 1
            if work.is_new:
                new[catalog_id] += 1
    summaries = [
        module.SeriesCatalogSummary(
            catalog=catalog,
            series=series[catalog.id],
            counts=counts[catalog.id],
            new=new[catalog.id],
            total=total[catalog.id],
            limited=limited[catalog.id],
            limited_kinds=limited_kinds[catalog.id],
            unsure=unsure[catalog.id],
            covers=[work for _, work in heapq.nlargest(module.COVER_CANDIDATES, covers[catalog.id], key=itemgetter(0))],
            view=views[catalog.id],
        )
        for catalog in catalogs
        if catalog.id is not None
    ]
    summaries.sort(key=lambda s: (-s.counts[SeriesWorkStatus.MISSING], s.catalog.name, s.catalog.id))
    return summaries


def comparable(summaries: list[module.SeriesCatalogSummary]) -> list[dict[str, Any]]:
    """逐字段摊开; 带上各字典的键顺序 (接口按它输出)."""
    return [
        {
            "catalog": s.catalog.model_dump(),
            "series": s.series,
            "counts": list(s.counts.items()),
            "new": s.new,
            "total": s.total,
            "limited": s.limited,
            "limited_kinds": list(s.limited_kinds.items()),
            "unsure": s.unsure,
            # 一览里没有的影片是临时对象, ``first_seen_at`` 是构造时刻, 不比.
            "covers": [w.model_dump(exclude={"first_seen_at"} if w.id is None else set()) for w in s.covers],
            "formats": (list(s.view.formats.counts.items()), s.view.formats.shown, s.view.formats.chosen),
            "sources": (list(s.view.sources.counts.items()), s.view.sources.shown, s.view.sources.chosen),
        }
        for s in summaries
    ]


async def _link(repo: Repository, name: str, dmm_id: str) -> int:
    await repo.upsert_metadata(f"SEED-{dmm_id}", series=name)
    [ref] = [r for r in await repo.list_series_without_catalog() if r.name == name]
    catalog = await repo.link_series_catalog(ref.id, dmm_id, name)
    assert catalog.id is not None
    return catalog.id


def _work(number: str, title: str, release: str | None = "2026-01-01") -> SeriesWork:
    return SeriesWork(number=number, title=title, release=release)


async def _seed(repo: Repository) -> None:
    """覆盖各分支: 其它发行形态、VR、两个来源网站、下架、新片、非正片、拿不准、片库里的与一览没有的影片、同号兄弟条目、空清单."""
    first = await _link(repo, "甲", "1")
    second = await _link(repo, "乙", "2")
    await _link(repo, "空清单", "3")
    works = [
        _work("ABC-001", "作品一"),
        _work("ABC-001BOD", "作品一（BOD）"),
        _work("TKABC-001", "【数量限定】作品一"),
        _work("ABC-002", "【VR】作品二", "2026-02-01"),
        _work("ABC-003", "作品三", None),
        _work("ABC-004", "作品四", "2026-04-01"),
        _work("ABC-005", "作品五总集编", "2026-05-01"),
    ]
    await repo.apply_series_works(first, works)
    await repo.apply_series_works(first, [*works[:5], _work("ABC-006", "新作", "2026-06-01")])
    await repo.apply_series_works(
        first, [_work("ABC-001", "作品一"), _work("MGS-001", "只有 MGStage")], site=WorkSource.MGSTAGE
    )
    await repo.apply_series_works(second, [_work(f"DEF-{i:03d}", f"乙{i}", f"2026-01-{i:02d}") for i in range(1, 9)])
    rows = {w.number: w for w in await repo.list_series_catalog_works(first)}
    async with repo._write_session() as session:
        compilation = await session.get(SeriesCatalogWork, rows["ABC-005"].id)
        unsure = await session.get(SeriesCatalogWork, rows["ABC-004"].id)
        legacy = await session.get(SeriesCatalogWork, rows["ABC-003"].id)
        assert compilation is not None and unsure is not None and legacy is not None
        compilation.kind = SeriesWorkKind.COMPILATION
        unsure.kind_source = SeriesKindSource.RULE
        unsure.kind_version = 0
        legacy.listed_on = {}  # 迁移前的旧行
        session.add_all([compilation, unsure, legacy])
        await session.commit()
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None
    for number in ("ABC-002", "def-003"):
        film = await repo.upsert_metadata(number)
        await repo.create_media_file(library.id, path=f"/lib/{number}.mp4", metadata_id=film.id)
    await repo.upsert_metadata("ABC-001")
    await repo.upsert_metadata("ABC-001", variant="2009")
    await repo.upsert_metadata("ZZZ-009", series="甲", title="一览没有的影片", release="2027-01-01")


@pytest.mark.asyncio(loop_scope="function")
async def test_same_result_as_the_orm_version(repo: Repository) -> None:
    await _seed(repo)
    expected = comparable(await reference_summaries(repo))
    actual = comparable(await repo.list_series_catalog_summaries())
    assert actual == expected
    # 样本确实走到了各分支
    [first] = [s for s in actual if s["catalog"]["name"] == "甲"]
    assert first["limited"] >= 3 and first["unsure"] >= 1 and first["new"] >= 1
    assert any(cover["id"] is None for cover in first["covers"])
    assert {WorkFormat.VR, WorkFormat.FLAT} <= set(dict(first["formats"][0]))
    assert len(actual) == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_loop_keeps_running_while_counting(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed(repo)
    async with heartbeat() as monitor:
        monkeypatch.setattr(module, "other_edition_numbers", monitor.guard(other_edition_numbers))
        await repo.list_series_catalog_summaries()
    assert monitor.alive == {"other_edition_numbers": True}
