"""引擎里的用户文件证据: 排除与 held 的站不进任何取值路径, 第二段权威站不撤销证据定下的排除, held 的站不进共演补充."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate, build_graph, execute_graph
from amane.aggregate.engine import _front_sources
from amane.aggregate.identity import FileWitness, witness_view
from amane.crawlers.models import MediaMetadata, SearchQuery
from tests.aggregate.moon_data import NUMBER, file_duration, lunatics, with_extras, yonaka
from tests.aggregate.test_engine import MockCrawler

DMM, R18, LIB, BUS, DB, OFF = "dmm", "r18dev", "javlibrary", "javbus", "javdb", "official"
SCALAR = ("title", "release", "runtime", "series", "studio", "plot")


def _witness(nfo: MediaMetadata | None = None, *, minutes: float | None = 147, user: bool = False) -> FileWitness:
    nfo = nfo or yonaka()
    return FileWitness(
        view=witness_view(nfo), user=user, file_duration=file_duration(minutes) if minutes else None, nfo=nfo
    )


def _crawlers(data: dict[str, MediaMetadata]) -> dict[str, MockCrawler]:
    return {site: MockCrawler(meta) for site, meta in data.items()}


def _priority(sites: list[str]) -> defaultdict:
    return defaultdict(lambda: list(sites))


def _moon003() -> dict[str, MediaMetadata]:
    fat = lunatics(series="LUNATICSシリーズ", release_physical="2023-07-14", plot="総集編のあらすじ")
    return {
        DMM: with_extras(fat, DMM),
        R18: with_extras(fat, R18),
        LIB: with_extras(yonaka(), LIB),
        BUS: with_extras(yonaka(), BUS),
        DB: with_extras(yonaka(), DB),
    }


ORDER = [DMM, R18, LIB, BUS, DB]


class TestExcludedByWitness:
    @pytest.mark.asyncio
    async def test_unlocked_fields_never_take_values_from_the_other_film(self) -> None:
        """没锁的字段 (release 三个日期列、海报、评分、外部 ID、来源链接、系列) 不取被排除站的值."""
        result = await aggregate(
            SearchQuery(NUMBER), _crawlers(_moon003()), _priority(ORDER), witness=_witness(minutes=147)
        )
        meta = result.metadata
        assert meta.release == "2021-12-10"
        assert meta.release_digital is None and meta.release_physical is None
        assert meta.series is None and meta.plot is None
        assert meta.field_sources["title"] == LIB
        assert {s.site for s in meta.scores} == {LIB, BUS, DB}
        assert set(meta.external_ids) == {LIB, BUS, DB}
        assert set(meta.source_urls) == {LIB, BUS, DB}
        assert set(meta.extrafanart_urls) == {LIB, BUS, DB}
        assert not any(DMM in u or R18 in u for u in [*meta.poster_urls, *meta.thumb_urls])
        assert {item["site"] for item in result.excluded_sources} == {DMM, R18}
        assert all(item["basis"] == "file_witness" for item in result.excluded_sources)
        assert set(result.raw) == {LIB, BUS, DB}
        # 快照不丢: 带 _identity 标记.
        assert set(result.identity_raw) == {DMM, R18}
        assert result.witness is not None and result.witness["decision"] == "file"

    @pytest.mark.asyncio
    async def test_user_decision_excludes_even_the_authoritative_anchor_group(self) -> None:
        result = await aggregate(
            SearchQuery(NUMBER), _crawlers(_moon003()), _priority(ORDER), witness=_witness(minutes=None, user=True)
        )
        assert {item["site"] for item in result.excluded_sources} == {DMM, R18}
        assert result.identity_disputes == []
        assert result.witness is not None and result.witness["decision"] == "user"

    @pytest.mark.asyncio
    async def test_without_witness_the_wrong_anchor_group_leaks_as_before(self) -> None:
        """对照: 没有用户文件证据时 dmm 排在链首, 取值就是总集编的 (这正是 MOON-003 的错值来源)."""
        result = await aggregate(SearchQuery(NUMBER), _crawlers(_moon003()), _priority(ORDER))
        assert result.metadata.release == "2023-07-14"
        assert result.excluded_sources == []

    @pytest.mark.asyncio
    async def test_cache_only_everything_excluded_leaves_fields_empty_for_the_fallback(self) -> None:
        data = {k: v for k, v in _moon003().items() if k in (DMM, R18)}
        result = await aggregate(SearchQuery(NUMBER), _crawlers(data), _priority([DMM, R18]), witness=_witness())
        assert result.raw == {} and set(result.identity_raw) == {DMM, R18}
        meta = result.metadata
        assert meta.title is None and meta.release is None and not meta.scores and not meta.poster_urls
        assert meta.external_ids == {} and meta.source_urls == {}


class TestHeld:
    @pytest.mark.asyncio
    async def test_held_sites_supply_nothing_but_keep_their_snapshots(self) -> None:
        """(fork, A1) 只有旧 NFO 时不 held 权威站; 这里 held 的是聚合站 (javbus 是总集编那部)."""
        data = {BUS: with_extras(lunatics(series="LUNATICSシリーズ", plot="総集編のあらすじ"), BUS)}
        result = await aggregate(SearchQuery(NUMBER), _crawlers(data), _priority([BUS]), witness=_witness(minutes=None))
        assert result.excluded_sources == []
        assert {item["site"] for item in result.held_sources} == {BUS}
        assert result.witness is not None and result.witness["decision"] == "held"
        meta = result.metadata
        assert meta.title is None and meta.release is None and meta.release_digital is None
        assert not meta.scores and not meta.poster_urls and not meta.extrafanart_urls
        assert meta.external_ids == {} and meta.source_urls == {}
        assert meta.field_sources == {}
        # 快照还在 raw 里, 带 held 标记.
        assert set(result.raw) == {BUS}
        assert result.raw[BUS]["_identity"]["state"] == "held"

    @pytest.mark.asyncio
    async def test_old_nfo_alone_does_not_hold_authorities(self) -> None:
        """(fork, A1) 只有旧 NFO 与 dmm / r18dev 不同 (没有文件时长、没有网上站支持): 权威站照常供值, 记存疑待审."""
        data = {k: v for k, v in _moon003().items() if k in (DMM, R18)}
        result = await aggregate(
            SearchQuery(NUMBER), _crawlers(data), _priority([DMM, R18]), witness=_witness(minutes=None)
        )
        assert result.excluded_sources == [] and result.held_sources == []
        assert {item["site"] for item in result.identity_disputes} >= {DMM}
        assert result.metadata.title == lunatics().title

    @pytest.mark.asyncio
    async def test_held_sites_are_not_costar_sources(self) -> None:
        data = {
            DMM: with_extras(lunatics(), DMM),
            R18: with_extras(lunatics(), R18),
            LIB: with_extras(yonaka(actors=["松本いちか"]), LIB),
        }
        graph = build_graph(_priority([DMM, R18, LIB]), {})
        state = await execute_graph(
            graph,
            _crawlers(data),
            SearchQuery(NUMBER),
            witness=_witness(minutes=None, nfo=yonaka(actors=["松本いちか"])),
        )
        assert set(state.held) == {DMM, R18} and state.excluded == {}
        keys = {key for key, _ in _front_sources(graph, state)}
        assert keys == {LIB}


class TestSecondPhase:
    @pytest.mark.asyncio
    async def test_second_phase_authority_does_not_undo_the_witness_decision(self) -> None:
        """第一段: 证据排除了 dmm; 第二段 official 与 javbus 判为不同片、与旧 NFO 却比不出结论: 不撤销已定的排除."""
        nfo = yonaka(actors=[])  # 旧 NFO 没写演员: 与 official 只有片长一维冲突 (比不出结论)
        official = lunatics(
            release="2021-12-10", release_digital=None, title=yonaka().title
        )  # 与 javbus 在片长 / 演员两维冲突
        data = {DMM: lunatics(), BUS: yonaka(), OFF: official}
        graph = build_graph(_priority([DMM, BUS, OFF]), {})
        state = await execute_graph(
            graph,
            _crawlers(data),
            SearchQuery(NUMBER),
            deferred_sites=frozenset({OFF}),
            witness=_witness(nfo, minutes=147),
        )
        assert DMM in state.excluded
        assert state.disputed.keys() <= {OFF}
        assert state.result.field_sources["title"] == BUS
        assert state.result.release == "2021-12-10"
        assert set(state.disputed) == {OFF}  # 与 javbus 判为不同片的权威站只记存疑, 不撤销排除

    @pytest.mark.asyncio
    async def test_second_phase_site_opposing_the_witness_is_excluded(self) -> None:
        data = {LIB: yonaka(), BUS: yonaka(), OFF: lunatics()}
        graph = build_graph(_priority([LIB, BUS, OFF]), {})
        state = await execute_graph(
            graph,
            _crawlers(data),
            SearchQuery(NUMBER),
            deferred_sites=frozenset({OFF}),
            witness=_witness(minutes=147),
        )
        assert OFF in state.excluded
        assert state.excluded[OFF].basis == "file_witness"


class TestIdentityMarkedCache:
    @pytest.mark.asyncio
    async def test_identity_marked_snapshot_in_failure_cooldown_is_neither_requested_nor_reused(self) -> None:
        from datetime import UTC, datetime

        from amane.aggregate.stale import identity_mark

        now = datetime.now(UTC).isoformat()
        snap = lunatics().model_dump()
        snap["_identity"] = identity_mark("excluded", now)
        snap["_stale"] = {"reason": "timeout", "at": now, "tried_at": now}
        crawler = MockCrawler(yonaka())
        state = await execute_graph(
            build_graph(_priority([DMM]), {}), {DMM: crawler}, SearchQuery(NUMBER), db_cache={DMM: snap}
        )
        assert crawler.fetch_calls == []
        assert state.result.title is None

    @pytest.mark.asyncio
    async def test_skipped_identity_marked_site_is_noted_in_the_task_summary(self, tmp_path) -> None:
        """跳过 (_identity + 冷却) 的站在任务摘要里记一笔 (failed, 不带失败原因, 说明里写明原因), 不算「确定没有」."""
        from datetime import UTC, datetime

        from amane.aggregate.engine import SKIPPED_IDENTITY_COOLING_DETAIL
        from amane.aggregate.stale import identity_mark
        from amane.config import HotSettings
        from amane.db.models import Task, TaskStatus, TaskType
        from amane.observability import Recorder, SiteOutcomeKind

        now = datetime.now(UTC).isoformat()
        snap = lunatics().model_dump()
        snap["_identity"] = identity_mark("held", now)
        snap["_stale"] = {"reason": "timeout", "at": now, "tried_at": now}
        rec = Recorder.begin(
            tmp_path, Task(id=9, type=TaskType.SCRAPE, status=TaskStatus.RUNNING, payload={}), HotSettings()
        )
        try:
            await execute_graph(
                build_graph(_priority([DMM]), {}),
                {DMM: MockCrawler(yonaka())},
                SearchQuery(NUMBER),
                db_cache={DMM: snap},
            )
            rows = {row.site: row for row in rec.site_outcomes(include_unqueried=True)}
        finally:
            rec.close()
        assert rows[DMM].outcome is SiteOutcomeKind.FAILED
        assert rows[DMM].reason is None
        assert rows[DMM].detail == SKIPPED_IDENTITY_COOLING_DETAIL

    @pytest.mark.asyncio
    async def test_identity_marked_snapshot_without_cooldown_is_refetched(self) -> None:
        from amane.aggregate.stale import identity_mark

        snap = lunatics().model_dump()
        snap["_identity"] = identity_mark("excluded", "2026-12-11T00:00:00+00:00")
        crawler = MockCrawler(yonaka())
        state = await execute_graph(
            build_graph(_priority([DMM]), {}), {DMM: crawler}, SearchQuery(NUMBER), db_cache={DMM: snap}
        )
        assert len(crawler.fetch_calls) == 1
        assert state.result.title == yonaka().title


def test_identity_marked_snapshots_are_not_unmask_or_tag_evidence() -> None:
    from amane.aggregate.stale import identity_mark
    from amane.aggregate.unmask import field_sources_text
    from amane.aggregate.unmask_tags import source_tags
    from amane.enums import MetadataField

    marked = {"title": "別の片", "tags": ["巨乳"], "_identity": identity_mark("held", "2026-12-11T00:00:00+00:00")}
    plain = {"title": "同じ片", "tags": ["美少女"]}
    assert field_sources_text({"dmm": marked, "javbus": plain}, MetadataField.TITLE, None) == {"javbus": "同じ片"}
    assert set(source_tags({"dmm": marked, "javbus": plain}, None)) == {"javbus"}
