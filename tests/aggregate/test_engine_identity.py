"""测试聚合引擎的站级身份核对: 被排除的站不进任何取值路径, raw 仍保留快照."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate, build_graph, cache_only_sites, execute_graph, rejudge_identity_marks
from amane.aggregate.stale import StalePlan, merge_raw_keep_stale
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import MetadataField, SiteName
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_identity import fns004, midv023

BUS, LIB, DMM, R18, OFF, MG = (str(s) for s in ("javbus", "javlibrary", "dmm", "r18dev", "official", "mgstage"))


def _with_extras(results: dict[str, MediaMetadata]) -> dict[str, MediaMetadata]:
    """给每站补上评分 / 来源链接 / 剧照, 便于验证拼接类字段."""
    out: dict[str, MediaMetadata] = {}
    for key, meta in results.items():
        site = key.split(":")[0]
        out[site] = meta.model_copy(
            update={
                "score": 7.0,
                "score_max": 10.0,
                "source_url": f"http://{site}/x",
                "external_id": f"id-{site}",
                "extrafanart": [f"http://{site}/e1.jpg", f"http://{site}/e2.jpg"],
                "poster_urls": [f"http://{site}/p.jpg"],
                "thumb_urls": [f"http://{site}/t.jpg"],
            }
        )
    return out


def _midv() -> dict[str, MediaMetadata]:
    return _with_extras(midv023())


def _crawlers(data: dict[str, MediaMetadata]) -> dict[str, MockCrawler]:
    return {site: MockCrawler(meta) for site, meta in data.items()}


def _priority(sites: list[str]) -> defaultdict:
    return defaultdict(lambda: list(sites))


class TestExcludedSources:
    @pytest.mark.asyncio
    async def test_midv023_javbus_and_javlibrary_do_not_leak(self) -> None:
        data = _midv()
        order = [BUS, LIB, DMM, R18, OFF]
        result = await aggregate(SearchQuery("MIDV-023"), _crawlers(data), _priority(order))
        meta = result.metadata
        assert meta.series is None
        assert meta.title is not None and meta.title.startswith("媚薬漬け")
        assert meta.field_sources["title"] == DMM
        assert set(meta.extrafanart_urls) == {DMM, R18, OFF}
        assert {s.site for s in meta.scores} == {DMM, R18, OFF}
        assert set(meta.source_urls) == {DMM, R18, OFF}
        assert set(meta.external_ids) == {DMM, R18, OFF}
        assert not any(BUS in url or LIB in url for url in meta.poster_urls + meta.thumb_urls)
        assert meta.release == "2022-01-04"
        # 被排除站的快照不进 raw, 下游按 raw 现算的路径不会把错片带回来.
        assert set(result.raw) == {DMM, R18, OFF}
        # 快照不丢: 带 _identity 标记放进 identity_raw (由调用方随 raw 落库).
        assert set(result.identity_raw) == {BUS, LIB}
        assert result.identity_raw[BUS]["_identity"]["state"] == "excluded"
        assert result.identity_raw[BUS]["_identity"]["conflicts_with"] == [DMM, R18, OFF]
        assert result.identity_raw[BUS]["title"] == data[BUS].title
        assert {item["site"] for item in result.excluded_sources} == {BUS, LIB}
        bus = next(item for item in result.excluded_sources if item["site"] == BUS)
        assert bus["conflicts_with"] == [DMM, R18, OFF]
        assert set(bus["dimensions"]) >= {"date", "runtime", "actors"}

    @pytest.mark.asyncio
    async def test_fns004_javlibrary_excluded_from_aggregated_fields(self) -> None:
        data = _with_extras(fns004())
        order = [DMM, R18, MG, LIB, BUS]
        result = await aggregate(SearchQuery("FNS-004"), _crawlers(data), _priority(order))
        meta = result.metadata
        assert LIB not in meta.extrafanart_urls
        assert LIB not in meta.source_urls
        assert LIB not in {s.site for s in meta.scores}
        assert [item["site"] for item in result.excluded_sources] == [LIB]
        assert not result.excluded_sources[0]["needs_review"]

    @pytest.mark.asyncio
    async def test_cached_snapshots_are_excluded_too(self) -> None:
        data = _midv()
        cache = {site: meta.model_dump() for site, meta in data.items()}
        crawlers = _crawlers(data)
        result = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority([BUS, LIB, DMM, R18, OFF]), cache=cache)
        assert all(not c.fetch_calls for c in crawlers.values())
        assert result.metadata.series is None
        assert set(result.metadata.extrafanart_urls) == {DMM, R18, OFF}
        assert {item["site"] for item in result.excluded_sources} == {BUS, LIB}

    @pytest.mark.asyncio
    async def test_no_exclusion_leaves_result_untouched(self) -> None:
        data = {k: v for k, v in _with_extras(fns004()).items() if k != LIB}
        result = await aggregate(SearchQuery("FNS-004"), _crawlers(data), _priority([DMM, R18, MG, BUS]))
        assert result.excluded_sources == []
        assert set(result.metadata.source_urls) == {DMM, R18, MG, BUS}

    @pytest.mark.asyncio
    async def test_excluded_site_does_not_supply_scalars_even_when_first(self) -> None:
        data = _midv()
        result = await aggregate(SearchQuery("MIDV-023"), _crawlers(data), _priority([BUS, LIB, DMM, R18, OFF]))
        for field in (MetadataField.TITLE, MetadataField.ACTORS, MetadataField.RELEASE, MetadataField.RUNTIME):
            assert result.field_sources[field] not in (BUS, LIB)
        assert [a.name for a in result.metadata.actors] == ["高橋しょう子"]


class TestSecondPhase:
    @pytest.mark.asyncio
    async def test_second_phase_site_excluded_without_changing_phase_one(self) -> None:
        data = _midv()
        order = [DMM, R18, OFF, BUS]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({k: v for k, v in data.items() if k in order})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({BUS}))
        assert set(state.excluded) == {BUS}
        assert state.result.series is None
        assert set(state.result.extrafanart_urls) == {DMM, R18, OFF}
        assert state.result.field_sources["title"] == DMM

    @pytest.mark.asyncio
    async def test_second_phase_site_that_agrees_is_kept(self) -> None:
        data = _with_extras(fns004())
        order = [DMM, MG, BUS]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({k: v for k, v in data.items() if k in order})
        state = await execute_graph(graph, crawlers, SearchQuery("FNS-004"), deferred_sites=frozenset({BUS}))
        assert state.excluded == {}
        assert BUS in state.result.source_urls

    @pytest.mark.asyncio
    async def test_phase_one_identity_does_not_wait_for_second_phase(self) -> None:
        """第一段已排除的站在第二段之后仍排除, 且第二段新站的核对不改第一段结论."""
        data = _midv()
        order = [BUS, DMM, R18, OFF, LIB]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({k: v for k, v in data.items() if k in order})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({LIB}))
        assert set(state.excluded) == {BUS, LIB}


def test_site_name_values_match_literals() -> None:
    assert {BUS, LIB, DMM, R18, OFF, MG} == {
        str(SiteName.JAVBUS),
        str(SiteName.JAVLIBRARY),
        str(SiteName.DMM),
        str(SiteName.R18DEV),
        str(SiteName.OFFICIAL),
        str(SiteName.MGSTAGE),
    }


class TestDisputedSources:
    @pytest.mark.asyncio
    async def test_tie_without_authority_keeps_everything_and_records_dispute(self) -> None:
        data = _midv()
        crawlers = _crawlers({"javdb": data[DMM], "javbus": data[BUS]})
        result = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority(["javdb", BUS]))
        assert result.excluded_sources == []
        assert [item["site"] for item in result.identity_disputes] == [BUS]
        assert set(result.raw) == {"javdb", BUS}
        # 平票: 存疑标记只落在排后的站, 谁对谁错不知道 -> 不让位 (否则结果随站点顺序变)
        assert set(result.metadata.source_urls) == {"javdb", BUS}

    @pytest.mark.asyncio
    async def test_tie_result_does_not_depend_on_site_order(self) -> None:
        data = _midv()
        crawlers = _crawlers({"javdb": data[DMM], "javbus": data[BUS]})
        a = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority(["javdb", BUS]))
        b = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority([BUS, "javdb"]))
        assert set(a.metadata.source_urls) == set(b.metadata.source_urls) == {"javdb", BUS}
        assert set(a.metadata.external_ids) == set(b.metadata.external_ids)
        assert {s.site for s in a.metadata.scores} == {s.site for s in b.metadata.scores}

    @pytest.mark.asyncio
    async def test_two_authorities_exclude_aggregators_on_the_wrong_film(self) -> None:
        """dmm 与 official 来自不同站点组, 互相印证: 两个聚合站即使彼此同一片也被确定排除."""
        data = _midv()
        crawlers = _crawlers({"javdb": data[BUS], BUS: data[BUS], DMM: data[DMM], OFF: data[OFF]})
        result = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority(["javdb", BUS, DMM, OFF]))
        assert {item["site"] for item in result.excluded_sources} == {"javdb", BUS}
        assert result.identity_disputes == []
        assert set(result.raw) == {DMM, OFF}
        assert result.metadata.field_sources["title"] == DMM
        assert result.metadata.series is None

    @pytest.mark.asyncio
    async def test_dmm_and_r18dev_are_one_group_not_two_confirming_authorities(self) -> None:
        """dmm 与 r18dev 是同一份数据: 两个聚合站彼此同一片却与它们不同时, 仍是单锚的存疑 (MOON-003 的形状)."""
        data = _midv()
        crawlers = _crawlers({"javdb": data[BUS], BUS: data[BUS], DMM: data[DMM], R18: data[R18]})
        result = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority(["javdb", BUS, DMM, R18]))
        assert result.excluded_sources == []
        assert {item["site"] for item in result.identity_disputes} == {"javdb", BUS}

    @pytest.mark.asyncio
    async def test_single_authority_with_two_aggregators_on_another_film_only_disputes(self) -> None:
        data = _midv()
        crawlers = _crawlers({"javdb": data[BUS], BUS: data[BUS], DMM: data[DMM]})
        result = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority(["javdb", BUS, DMM]))
        assert result.excluded_sources == []
        assert {item["site"] for item in result.identity_disputes} == {"javdb", BUS}
        assert set(result.raw) == {"javdb", BUS, DMM}

    @pytest.mark.asyncio
    async def test_second_phase_authority_conflicting_with_anchor_reopens_phase_one_exclusions(self) -> None:
        """第一段 dmm 错、javdb 对 (javdb 被排除); 第二段 official 对、与 dmm 不同: 排除全部转为存疑, 标量重新取值."""
        data = _midv()
        # dmm 认错片 (数据取 javbus 那部), javdb / official 是对的.
        # 片长与另两个来源相同: 否则三个快照里它是片长离群值, 会被版次判定当成分割版降级 (这里测的是身份, 不是版次).
        wrong_dmm = data[BUS].model_copy(update={"source_url": "http://dmm/x", "runtime": data[DMM].runtime})
        order = [DMM, "javdb", OFF]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({DMM: wrong_dmm, "javdb": data[DMM], OFF: data[OFF]})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({OFF}))
        assert state.excluded == {}
        assert set(state.disputed) == {"javdb", OFF}
        assert state.identity_frozen
        # 标量按全部结果重新取值 (链首 dmm), 拼接字段含全部来源.
        assert state.result.field_sources["title"] == DMM
        assert set(state.result.source_urls) == {DMM, "javdb", OFF}

        result = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority(order), deferred_sites=frozenset({OFF}))
        assert result.excluded_sources == []
        assert set(result.raw) == {DMM, "javdb", OFF}
        assert {item["site"] for item in result.identity_disputes} == {"javdb", OFF}

    @pytest.mark.asyncio
    async def test_second_phase_mirror_authority_does_not_confirm_the_deferred_exclusion(self) -> None:
        """第一段 dmm 单锚 + 两个聚合站扎堆在另一部片上 (推迟); 第二段 r18dev 与 dmm 同一片, 但同组不算独立印证: 仍只是存疑."""
        data = _midv()
        order = [DMM, "javdb", BUS, R18]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({DMM: data[DMM], "javdb": data[BUS], BUS: data[BUS], R18: data[R18]})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({R18}))
        assert state.excluded == {}
        assert set(state.disputed) == {"javdb", BUS}

        crawlers = _crawlers({DMM: data[DMM], "javdb": data[BUS], BUS: data[BUS], OFF: data[OFF]})
        graph = build_graph(_priority([DMM, "javdb", BUS, OFF]), {})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({OFF}))
        assert set(state.excluded) == {"javdb", BUS}

    @pytest.mark.asyncio
    async def test_reopen_when_chain_head_is_the_excluded_site(self) -> None:
        """路由 [javdb 对, dmm 错], 第二段 official 对: 撤销后标量来自链首 javdb (title / series).
        错的 dmm 不给系列: 它给了的话系列只认官方来源 (``series_gate``), 与撤销无关."""
        data = _midv()
        wrong_dmm = data[BUS].model_copy(update={"series": None})
        order = ["javdb", DMM, OFF]
        graph = build_graph(_priority(order), {})
        right = data[DMM].model_copy(update={"series": "正确系列"})
        crawlers = _crawlers({"javdb": right, DMM: wrong_dmm, OFF: data[OFF]})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({OFF}))
        assert state.excluded == {}
        assert state.result.field_sources["title"] == "javdb"
        assert state.result.field_sources["series"] == "javdb"
        assert state.result.title == right.title
        assert state.result.series == "正确系列"

    @pytest.mark.asyncio
    async def test_second_phase_authority_confirms_anchor_and_excludes_clustered_aggregators(self) -> None:
        """单权威锚 dmm, javdb / javbus 扎堆说另一片 (存疑); 第二段 official 与 dmm 同一片 => 改为确定排除并重取值."""
        data = _midv()
        wrong = data[BUS]
        order = ["javdb", BUS, DMM, OFF]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({"javdb": wrong, BUS: wrong, DMM: data[DMM], OFF: data[OFF]})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({OFF}))
        assert {k.split(":")[0] for k in state.excluded} == {"javdb", BUS}
        assert state.disputed == {}
        assert state.result.field_sources["title"] == DMM
        assert state.result.series is None

    @pytest.mark.asyncio
    async def test_second_phase_authority_disagreeing_with_anchor_keeps_clustered_aggregators_disputed(self) -> None:
        """第二段 official 与锚 dmm 不同片 (而与聚合站同片): 不排除, 全部存疑."""
        data = _midv()
        wrong = data[BUS]
        order = ["javdb", BUS, DMM, OFF]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({"javdb": wrong, BUS: wrong, DMM: data[DMM], OFF: wrong})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({OFF}))
        assert state.excluded == {}
        assert set(state.disputed) == {"javdb", BUS, OFF}

    @pytest.mark.asyncio
    async def test_second_phase_authority_disagreeing_with_anchor_reopens_definite_exclusions(self) -> None:
        """单权威锚 dmm 错: javdb / javbus 扎堆 (推迟), javlibrary 是第三部 (第一段确定排除).
        第二段 official 与锚不同片 => 锚不可信, 第一段的确定排除也转为存疑, 标量按全部结果重取 (链首 javlibrary)."""
        data = _midv()
        wrong_dmm = data[BUS].model_copy(update={"runtime": data[DMM].runtime})  # 片长一致: 不让版次判定降级它
        right = data[DMM]
        third = MediaMetadata(
            number="MIDV-023",
            title="まったく別の作品のタイトルですよね",
            release="2016-06-01",
            runtime=data[DMM].runtime,
            actors=[FilmActor(name="誰かさん")],
            source_url="http://javlibrary/x",
        )
        order = [LIB, "javdb", BUS, DMM, OFF]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({LIB: third, "javdb": right, BUS: right, DMM: wrong_dmm, OFF: data[OFF]})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({OFF}))
        assert state.excluded == {}
        assert state.deferred == {}
        assert {LIB, "javdb", BUS, OFF} <= set(state.disputed)
        assert all(item.needs_review for item in state.disputed.values())
        assert state.result.field_sources["title"] == LIB
        assert LIB in state.result.source_urls

        result = await aggregate(SearchQuery("MIDV-023"), crawlers, _priority(order), deferred_sites=frozenset({OFF}))
        assert result.excluded_sources == []
        assert LIB in result.raw

    @pytest.mark.asyncio
    async def test_dispute_in_phase_one_freezes_phase_two(self) -> None:
        data = _midv()
        order = ["javdb", BUS, LIB]
        graph = build_graph(_priority(order), {})
        crawlers = _crawlers({"javdb": data[DMM], BUS: data[BUS], LIB: data[LIB]})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({LIB}))
        assert state.excluded == {}
        assert set(state.disputed) == {BUS}


class TestRomanizedFieldAcrossPhases:
    """日文口径的系列: 罗马字候选在两段取值里的去留与取值说明."""

    SERIES = MetadataField.SERIES

    def _graph(self, chain: list[str]):
        from amane.enums import Language

        priority = _priority([DMM, "javdb", OFF])
        priority[self.SERIES] = chain
        return build_graph(priority, {self.SERIES: Language.JP})

    @pytest.mark.asyncio
    async def test_romanized_first_phase_yields_to_japanese_in_second_phase(self) -> None:
        """第一段只有罗马字, 第二段 (推迟的站) 有日文写法: 取日文, 且没有 romanized_only 说明.

        没有 ``not interrupted`` 时第一段就会定下罗马字, 第二段不再取值."""
        data = _midv()
        first = data[DMM].model_copy(update={"series": "Roman Series"})
        second = data[OFF].model_copy(update={"series": "日本語シリーズ"})
        graph = self._graph([DMM, OFF])
        crawlers = _crawlers({DMM: first, "javdb": data["javdb"] if "javdb" in data else data[DMM], OFF: second})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({OFF}))
        assert state.result.series == "日本語シリーズ"
        assert state.result.field_sources["series"] == OFF
        assert "series" not in state.field_notes

    @pytest.mark.asyncio
    async def test_reset_after_second_phase_conflict_keeps_a_single_note(self) -> None:
        """第二段权威站与第一段锚冲突、标量重新取值: 重置前记下的说明随之清掉, 重新取值只留一条."""
        data = _midv()
        wrong_dmm = data[BUS].model_copy(update={"source_url": "http://dmm/x", "series": "Roman Series"})
        graph = self._graph([DMM])
        crawlers = _crawlers({DMM: wrong_dmm, "javdb": data[DMM], OFF: data[OFF]})
        state = await execute_graph(graph, crawlers, SearchQuery("MIDV-023"), deferred_sites=frozenset({OFF}))
        assert state.identity_frozen
        assert state.result.series == "Roman Series"
        assert state.field_notes["series"] == [f"romanized_only:{DMM}"]


class TestOfflineRejudge:
    """离线重算 / 离线采用 (只读快照): 旧的 ``_identity`` 标记按现行规则重判, 不直接沿用 (零请求)."""

    @staticmethod
    def _cache(data: dict[str, MediaMetadata], marked: dict[str, str]) -> dict[str, dict]:
        from amane.aggregate.stale import identity_mark

        out: dict[str, dict] = {}
        for site, meta in data.items():
            snap = meta.model_dump()
            if site in marked:
                snap["_identity"] = identity_mark(marked[site], "2026-12-11T00:00:00+00:00")
            out[site] = snap
        return out

    @staticmethod
    async def _run(data: dict[str, MediaMetadata], cache: dict[str, dict], *, rejudge: bool):
        from amane.aggregate import cache_only_sites, rejudge_identity_marks

        order = [DMM, R18, OFF, BUS, LIB]
        crawlers = _crawlers(data)
        with cache_only_sites(list(crawlers)), rejudge_identity_marks(rejudge):
            state = await execute_graph(
                build_graph(_priority(order), {}), crawlers, SearchQuery("MIDV-023"), db_cache=cache
            )
        assert all(not c.fetch_calls for c in crawlers.values())  # 零请求
        return state

    @pytest.mark.asyncio
    async def test_old_excluded_mark_that_current_rules_would_release_is_released_offline(self) -> None:
        """旧标记把 r18dev 排除了, 但按现行规则它与 dmm / official 同一部: 沿用旧标记时它不进聚合, 重判后放行."""
        data = _midv()
        cache = self._cache(data, {R18: "excluded"})
        kept = await self._run(data, cache, rejudge=False)
        assert R18 not in kept.usable or kept.usable[R18] is None
        judged = await self._run(data, cache, rejudge=True)
        assert judged.usable.get(R18) is not None
        assert R18 not in judged.excluded

    @pytest.mark.asyncio
    async def test_old_excluded_mark_that_current_rules_still_exclude_stays_excluded_offline(self) -> None:
        """javbus / javlibrary 与 dmm 等是另一部片: 重判后仍被排除 (标记随新结果写出), 不进聚合."""
        data = _midv()
        cache = self._cache(data, {BUS: "excluded", LIB: "excluded"})
        judged = await self._run(data, cache, rejudge=True)
        assert {BUS, LIB} <= set(judged.excluded)
        assert judged.usable.get(BUS) is None or BUS in judged.excluded
        assert judged.result.title is not None and judged.result.title.startswith("媚薬漬け")

    @pytest.mark.asyncio
    async def test_narrowed_exclusion_left_by_the_old_nfo_is_rejudged_offline(self) -> None:
        """(fork) reason=nfo_narrowed 的排除依据里掺了旧 NFO (清单 A-16): 离线重判去掉标记, 与没有这个标记时结果相同."""
        from amane.aggregate.stale import NARROWED_REASON, identity_mark

        data = _midv()
        cache = self._cache(data, {})
        cache[R18]["_identity"] = identity_mark("excluded", "2026-12-11T00:00:00+00:00", {"reason": NARROWED_REASON})
        judged = await self._run(data, cache, rejudge=True)
        unmarked = await self._run(data, self._cache(data, {}), rejudge=True)
        assert judged.usable.get(R18) is not None
        assert set(judged.excluded) == set(unmarked.excluded)


class TestOfflineRejudgeRescueSites:
    @pytest.mark.asyncio
    async def test_rescue_site_with_an_old_conflicting_exclusion_is_rejudged_offline(self) -> None:
        """兜底来源 (avwiki 等) 旧标记带冲突维度 (``rescue_conflict``): 离线重算也按现行规则重判; 没核实 (``rescue_unsure``) 的不放行;
        掺了旧 NFO 证人的去掉标记重判; 不重算时都仍是排除."""
        from amane.aggregate import cache_only_sites, rejudge_identity_marks
        from amane.aggregate.identity import WITNESS_BASIS, WITNESS_SITE
        from amane.aggregate.stale import identity_mark

        data = _midv()
        data["avwiki"] = data[DMM].model_copy(update={"series": None})
        plain = identity_mark(
            "excluded",
            "2026-12-11T00:00:00+00:00",
            {"reason": "rescue_conflict", "conflicts_with": [DMM], "dimensions": ["actors"], "main_sites": [DMM]},
        )
        unsure = identity_mark("excluded", "2026-12-11T00:00:00+00:00", {"reason": "rescue_unsure"})
        tainted = identity_mark(
            "excluded",
            "2026-12-11T00:00:00+00:00",
            {"conflicts_with": [DMM, WITNESS_SITE], "dimensions": ["actors"], "main_sites": [DMM]},
        )
        assert WITNESS_BASIS  # 没写 basis 且冲突对象含 file_witness = 旧 NFO 加别的站一起判的

        async def run(mark: dict, rejudge: bool):
            cache = {site: meta.model_dump() for site, meta in data.items()}
            cache["avwiki"]["_identity"] = mark
            crawlers = _crawlers(data)
            with cache_only_sites(list(crawlers)), rejudge_identity_marks(rejudge):
                return await execute_graph(
                    build_graph(_priority([DMM, R18, OFF, "avwiki"]), {}),
                    crawlers,
                    SearchQuery("MIDV-023"),
                    db_cache=cache,
                )

        assert (await run(plain, False)).usable.get("avwiki") is None
        assert (await run(unsure, True)).usable.get("avwiki") is None
        released = await run(plain, True)
        assert released.usable.get("avwiki") is not None and "avwiki" not in released.excluded
        judged = await run(tainted, True)
        assert judged.usable.get("avwiki") is not None and "avwiki" not in judged.excluded


class TestLegacyIdentityMarks:
    """(fork) 没有 ``reason`` 的旧格式身份标记: 离线重判时一律重判一次, 第三段有没有请求那个站都一样."""

    @staticmethod
    def _film(**kw: object) -> MediaMetadata:
        base: dict[str, object] = {
            "number": "ABC-001",
            "title": "ある晴れた日の長い散歩道を歩く記録",
            "release": "2022-01-04",
            "runtime": 120,
            "actors": ["山田花子"],
            "plot": "散歩の記録",
            "poster_urls": ["http://x/p.jpg"],
            "thumb_urls": ["http://x/t.jpg"],
            "extrafanart": ["http://x/e.jpg"],
        }
        return MediaMetadata.model_validate({**base, **kw})

    @staticmethod
    def _mark(**kw: object) -> dict:
        return {
            "state": "excluded",
            "at": "2026-12-15T00:00:00+00:00",
            "site": "avbase",
            "conflicts_with": [DMM],
            "dimensions": ["date"],
            "main_sites": [DMM],
            **kw,
        }

    async def _run(self, cache: dict, *, rejudge: bool = True):
        data = {site: self._film() for site in (DMM, R18, OFF, "avbase")}
        crawlers = _crawlers(data)
        with cache_only_sites(list(crawlers)), rejudge_identity_marks(rejudge):
            return await aggregate(
                SearchQuery("ABC-001"), crawlers, _priority([DMM, R18, OFF]), cache=cache, rescue_sites=["avbase"]
            )

    def _cache(self, mark: dict | None, *, stale: bool = True, **rescue: object) -> dict:
        cache = {site: self._film().model_dump() for site in (DMM, R18, OFF)}
        cache["avbase"] = self._film(**rescue).model_dump()
        if mark is not None:
            cache["avbase"]["_identity"] = mark
        if stale:
            cache["avbase"]["_stale"] = {"at": "2026-12-20T00:00:00+00:00", "reason": "not_fetched"}
        return cache

    @pytest.mark.asyncio
    @pytest.mark.parametrize("empty", [{}, {"conflicts_with": [], "dimensions": []}])
    async def test_same_film_loses_the_mark_and_stays_clean(self, empty: dict) -> None:
        cache = self._cache(self._mark(**empty), release="2022-01-14")
        first = await self._run(cache)
        assert "_identity" not in first.identity_raw["avbase"]
        assert "avbase" in first.rejudged_keys and first.excluded_sources == []
        assert first.field_sources["release"] != "avbase"
        merged = merge_raw_keep_stale(
            cache,
            {**first.raw, **first.identity_raw},
            StalePlan(at="2026-12-26T00:00:00+00:00", rejudged_sites=first.rejudged_keys),
        )
        assert "_identity" not in merged["avbase"]
        second = await self._run(merged)
        assert "avbase" not in second.identity_raw and "avbase" not in second.rejudged_keys
        assert second.metadata == first.metadata

    @pytest.mark.asyncio
    async def test_another_film_gets_a_mark_with_a_reason(self) -> None:
        cache = self._cache(
            self._mark(),
            title="全く別の海辺の旅行を撮った映像その二",
            release="2019-03-01",
            runtime=240,
            actors=["佐藤良子"],
        )
        first = await self._run(cache)
        mark = first.identity_raw["avbase"]["_identity"]
        assert mark["state"] == "excluded" and mark["reason"] == "rescue_conflict" and mark["comparisons"]
        merged = merge_raw_keep_stale(
            cache,
            {**first.raw, **first.identity_raw},
            StalePlan(at="2026-12-26T00:00:00+00:00", rejudged_sites=first.rejudged_keys),
        )
        second = await self._run(merged)
        assert "avbase" not in second.identity_raw and "avbase" not in second.raw

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra",
        [{"basis": "user_witness"}, {"reason": "rescue_unsure"}],
    )
    async def test_marks_with_a_basis_or_reason_are_left_alone(self, extra: dict) -> None:
        result = await self._run(self._cache(self._mark(**extra)))
        assert "avbase" not in result.identity_raw and "avbase" not in result.rejudged_keys

    @pytest.mark.asyncio
    async def test_nothing_happens_without_offline_rejudge(self) -> None:
        result = await self._run(self._cache(self._mark()), rejudge=False)
        assert "avbase" not in result.identity_raw and "avbase" not in result.rejudged_keys


class TestSeriesGateTrust:
    """系列闸里「身份没定下的站」: 只降级时主群的官方站照旧优先, 锚被质疑才全部不可信."""

    @staticmethod
    def _state(**kw):
        from amane.aggregate.engine import ExecutionState

        state = ExecutionState(number="MIDV-023")
        state.fetched = {DMM: None, "r18dev": None, "javdb": None}
        for key, value in kw.items():
            setattr(state, key, value)
        return state

    def test_only_a_demoted_authority_keeps_the_confirmed_main_group_official(self) -> None:
        from amane.aggregate.engine import _identity_unsettled_sites

        state = self._state(identity_frozen=True, main_sites=(DMM, "javdb"), disputed={"r18dev": object()})
        assert _identity_unsettled_sites(state) == {"r18dev"}  # dmm 照旧官方优先

    def test_frozen_without_a_main_group_or_with_a_doubted_anchor_trusts_nobody(self) -> None:
        from amane.aggregate.engine import _identity_unsettled_sites

        everything = {DMM, "r18dev", "javdb"}
        assert _identity_unsettled_sites(self._state(identity_frozen=True, main_sites=())) == everything
        assert (
            _identity_unsettled_sites(self._state(identity_frozen=True, main_sites=(DMM,), anchor_doubted=True))
            == everything
        )

    def test_settled_identity_only_distrusts_disputed_sites(self) -> None:
        from amane.aggregate.engine import _identity_unsettled_sites

        assert _identity_unsettled_sites(self._state(main_sites=(DMM,), disputed={"javdb": object()})) == {"javdb"}


class TestOfflineRejudgeKeepsWitnessMarks:
    @pytest.mark.asyncio
    async def test_rescue_site_excluded_by_the_user_witness_stays_excluded_offline(self) -> None:
        """用户文件证据 / 手改值定的排除 (basis user_witness) 站级核对重算不出来: 兜底来源离线重判时保留标记, 不进聚合."""
        from amane.aggregate import cache_only_sites, rejudge_identity_marks
        from amane.aggregate.identity import USER_WITNESS_BASIS
        from amane.aggregate.stale import identity_mark

        data = _midv()
        data["avwiki"] = data[DMM].model_copy(update={"series": None})
        cache = {site: meta.model_dump() for site, meta in data.items()}
        cache["avwiki"]["_identity"] = identity_mark(
            "excluded",
            "2026-12-11T00:00:00+00:00",
            {"conflicts_with": [DMM], "dimensions": ["title"], "basis": USER_WITNESS_BASIS},
        )
        crawlers = _crawlers(data)
        with cache_only_sites(list(crawlers)), rejudge_identity_marks(True):
            state = await execute_graph(
                build_graph(_priority([DMM, R18, OFF, "avwiki"]), {}), crawlers, SearchQuery("MIDV-023"), db_cache=cache
            )
        assert state.usable.get("avwiki") is None


class TestOfflineRejudgeRescueClassMarksOnWebSites:
    @pytest.mark.asyncio
    async def test_excluded_mark_left_by_the_rescue_judgement_is_not_released_offline(self) -> None:
        """(fork) 普通站 (非兜底来源) 的排除标记是兜底判定「没核实」(``rescue_unsure`` / ``rescue_no_reference``) 留下的: 离线重判不放行 (``rescue_conflict`` 照旧重判), 否则这个站会被选成标题 / 发行日的来源 (NHDTB-432 的 hmv)."""
        from amane.aggregate.stale import identity_mark

        data = _midv()
        for reason, released in (
            ("rescue_unsure", False),
            ("rescue_no_reference", False),
            ("rescue_conflict", True),
            ("other", True),
        ):
            cache = TestOfflineRejudge._cache(data, {})
            cache[R18]["_identity"] = identity_mark("excluded", "2026-12-11T00:00:00+00:00", {"reason": reason})
            judged = await TestOfflineRejudge._run(data, cache, rejudge=True)
            assert (judged.usable.get(R18) is not None) is released, reason
