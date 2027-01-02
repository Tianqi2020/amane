"""引擎里的用户文件证据 (文件片长 / 用户手改): 排除的站不进任何取值路径, 第二段与文件对立的站同样排除."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate, build_graph, execute_graph
from amane.aggregate.identity import FileWitness, witness_view
from amane.crawlers.models import MediaMetadata, SearchQuery
from tests.aggregate.moon_data import NUMBER, file_duration, lunatics, with_extras, yonaka
from tests.aggregate.test_engine import MockCrawler

DMM, R18, LIB, BUS, DB, OFF = "dmm", "r18dev", "javlibrary", "javbus", "javdb", "official"
SCALAR = ("title", "release", "runtime", "series", "studio", "plot")


def _witness(*, minutes: float | None = 147, user: bool = False) -> FileWitness:
    """(A1) 旧 NFO 不进证据: 证据只有文件片长, 和 (user=True 时) 用户手改锁定的字段."""
    view = witness_view(yonaka()) if user else None
    return FileWitness(view=view, file_duration=file_duration(minutes) if minutes else None)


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
        assert all(item["basis"] == "file_duration" for item in result.excluded_sources)
        assert set(result.raw) == {LIB, BUS, DB}
        # 快照不丢: 带 _identity 标记.
        assert set(result.identity_raw) == {DMM, R18}
        assert result.witness is not None and result.witness["decision"] == "duration"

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
    async def test_cache_only_with_no_site_matching_the_file_excludes_nothing(self) -> None:
        """(A1) 库里只剩与文件片长都对不上的站、又没有旧 NFO 可比: 没有吻合组, 谁也不排除 (文件可能是截断 / 特典版)."""
        data = {k: v for k, v in _moon003().items() if k in (DMM, R18)}
        result = await aggregate(SearchQuery(NUMBER), _crawlers(data), _priority([DMM, R18]), witness=_witness())
        assert result.excluded_sources == [] and set(result.raw) == {DMM, R18}


class TestSecondPhase:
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
        assert state.excluded[OFF].basis == "file_duration"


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


class TestRuntimeClosestToFile:
    """(12c) 几个站的片长都在容差内但不相同 (配信 127 分、DVD 130 分, 文件 126.6 分): 取与文件对上的那个商品的片长."""

    @staticmethod
    def _sites(dvd_first: bool) -> dict[str, MediaMetadata]:
        base = yonaka()
        dvd = with_extras(base.model_copy(update={"runtime": 130}), DMM)
        digital = with_extras(base.model_copy(update={"runtime": 127}), R18)
        return {DMM: dvd, R18: digital} if dvd_first else {R18: digital, DMM: dvd}

    @pytest.mark.asyncio
    async def test_runtime_follows_the_product_closest_to_the_file(self) -> None:
        witness = _witness(minutes=126.6)
        result = await aggregate(
            SearchQuery(NUMBER, file_duration=file_duration(126.6)),
            _crawlers(self._sites(True)),
            _priority([DMM, R18]),
            witness=witness,
        )
        assert result.metadata.runtime == 127
        assert result.metadata.field_sources["runtime"] == R18

    @pytest.mark.asyncio
    async def test_runtime_keeps_source_order_when_the_gap_is_small(self) -> None:
        result = await aggregate(
            SearchQuery(NUMBER, file_duration=file_duration(128.4)),
            _crawlers(self._sites(True)),
            _priority([DMM, R18]),
            witness=_witness(minutes=128.4),
        )
        assert result.metadata.runtime == 130  # 差 1.6 与 1.4 分: 不越过取值顺序


class TestUserValuesMatchNoSource:
    """(Q591) 手改锁定的值与所有来源都对不上: 不排除、不清空, 记存疑."""

    @pytest.mark.asyncio
    async def test_every_source_stays_and_is_disputed(self) -> None:
        data = {k: v for k, v in _moon003().items() if k in (DMM, R18)}
        result = await aggregate(
            SearchQuery(NUMBER), _crawlers(data), _priority([DMM, R18]), witness=_witness(minutes=None, user=True)
        )
        assert result.excluded_sources == []
        assert result.metadata.title == lunatics().title
        assert {item["site"] for item in result.identity_disputes} == {DMM, R18}
        assert all(item["basis"] == "user_witness" for item in result.identity_disputes)
        assert result.witness is not None and result.witness["decision"] == "unmatched"

        from amane.handlers.identity import source_identity_finding

        finding = source_identity_finding(result.identity_disputes, None)
        assert finding is not None and finding.reason.startswith("你手改的")

    @pytest.mark.asyncio
    async def test_a_site_that_cannot_be_compared_is_not_a_supporter(self) -> None:
        """(fork, Q621) 多一个「比不出」的中立站, 支持方仍是空: 对立站照样记存疑, 不排除."""
        data = {k: v for k, v in _moon003().items() if k in (DMM, R18)}
        data[OFF] = MediaMetadata(number=NUMBER, source_url="https://off.example/x")
        result = await aggregate(
            SearchQuery(NUMBER), _crawlers(data), _priority([DMM, R18, OFF]), witness=_witness(minutes=None, user=True)
        )
        assert result.excluded_sources == []
        assert {DMM, R18} <= {item["site"] for item in result.identity_disputes}

    @pytest.mark.asyncio
    async def test_second_phase_site_is_not_excluded_either(self) -> None:
        data = {DMM: lunatics(), OFF: lunatics()}
        state = await execute_graph(
            build_graph(_priority([DMM, OFF]), {}),
            _crawlers(data),
            SearchQuery(NUMBER),
            deferred_sites=frozenset({OFF}),
            witness=_witness(minutes=None, user=True),
        )
        assert state.excluded == {} and set(state.disputed) == {DMM, OFF}


@pytest.mark.asyncio
async def test_q591_disputed_sources_still_supply_every_field() -> None:
    """(fork, Q591) 手改值与所有来源都对不上: 字段照常取自来源, 不清空."""
    data = {k: v for k, v in _moon003().items() if k in (DMM, R18)}
    result = await aggregate(
        SearchQuery(NUMBER), _crawlers(data), _priority([DMM, R18]), witness=_witness(minutes=None, user=True)
    )
    assert result.metadata.field_sources and result.metadata.actors and result.metadata.release
