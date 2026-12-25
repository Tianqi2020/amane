"""PR 87 审查后的修复: 没被采用的兜底结果不借性别 / 不当演员证据、规则表在多个候选间传递, 以及第三段的并发请求等."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from amane.aggregate import aggregate, engine
from amane.aggregate.rescue import evidence_raw
from amane.crawlers import archive
from amane.crawlers.archive import ArchiveGate
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.queue_clock import QueueClock
from amane.db.facet_rules import RuleEntry
from amane.db.models import FacetRuleAction
from amane.enums import ActorGender, MetadataField
from amane.net.errors import FailureReason, SourceError
from tests.aggregate.test_engine import BLOCKED_SERIES, MockCrawler, _rule_loader, _rules
from tests.aggregate.test_rescue import ACTRESS, AVB, BUS, DB, DMM, NUMBER, WB, WBO, _film, _priority


def _u(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.UNKNOWN) for n in names]


async def _run(crawlers: dict, rescue: list[str], **kw: object):
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority([DMM, DB, BUS]),
        rescue_sites=rescue,
        **kw,  # type: ignore[arg-type]
    )


class TestGenderBorrowing:
    @pytest.mark.asyncio
    async def test_unused_rescue_result_never_decides_gender(self) -> None:
        # 主群给「試験花子」性别未知; 兜底站通过核对但一个字段都没被采用, 它把同名人标成男优 -> 不能借给最终名单.
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(actors=_u(ACTRESS), plot=None))}
        liar = _film(actors=[FilmActor(name=ACTRESS, gender=ActorGender.MALE)], plot=None)
        result = await _run({**main, WB: MockCrawler(liar)}, [WB])
        assert [(a.name, a.gender) for a in result.metadata.actors] == [(ACTRESS, ActorGender.UNKNOWN)]
        assert result.rescue_accepted == []

    @pytest.mark.asyncio
    async def test_earlier_rescue_gender_is_not_evidence_for_a_later_site(self) -> None:
        # 前一个兜底站把「試験花子」标男优, 后一个站 (只有她一个非男优名字) 不能因此被判成演员对不上而丢掉.
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(actors=_u(ACTRESS), plot=None))}
        first = _film(actors=[FilmActor(name=ACTRESS, gender=ActorGender.MALE)], plot=None)
        second = _film(actors=_u(ACTRESS), plot="あらすじ")
        result = await _run({**main, WB: MockCrawler(first), WBO: MockCrawler(second)}, [WB, WBO])
        assert result.metadata.plot == "あらすじ"
        assert result.metadata.actors[0].gender == ActorGender.UNKNOWN

    @pytest.mark.asyncio
    async def test_adopted_rescue_source_may_still_give_gender(self) -> None:
        # 被采用 (这里补了演员) 的兜底来源给的性别照常借用.
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(actors=[], plot="あらすじ"))}
        good = _film(actors=[FilmActor(name="女優乙", gender=ActorGender.FEMALE)])
        result = await _run({**main, WB: MockCrawler(good)}, [WB])
        assert [(a.name, a.gender) for a in result.metadata.actors] == [("女優乙", ActorGender.FEMALE)]


class TestEvidenceActors:
    @pytest.mark.asyncio
    async def test_evidence_keeps_only_adopted_names(self) -> None:
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(actors=[], plot="あらすじ"))}
        crawlers = {
            **main,
            WB: MockCrawler(_film(actors=_u("甲", "乙"))),
            AVB: MockCrawler(_film(actors=_u("甲"))),
        }
        result = await _run(crawlers, [WB, AVB])
        final = [a.name for a in result.metadata.actors]
        assert final == ["甲"]
        evidence = evidence_raw(
            result.raw,
            result.field_sources,
            rescue_ids={WB, AVB},
            added_actors=result.actor_sources,
            final_actors=final,
        )
        for key in (WB, AVB):
            assert [a["name"] for a in evidence[key]["actors"]] == ["甲"], key
        # 采用了该名字的兜底键都记进任务结果的 rescue_fields.
        assert result.rescue_fields["actors"] == [WB, AVB]


class TestRulesCarryOver:
    @pytest.mark.asyncio
    async def test_blocked_series_is_blocked_for_every_candidate(self) -> None:
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(series=None))}
        crawlers = {
            **main,
            WB: MockCrawler(_film(series=BLOCKED_SERIES)),
            WBO: MockCrawler(_film(series=BLOCKED_SERIES)),
        }
        rules = _rules({("series", BLOCKED_SERIES): RuleEntry(FacetRuleAction.BLOCK)})
        result = await _run(crawlers, [WB, WBO], load_rules=_rule_loader(rules))
        assert result.metadata.series is None
        assert "series" not in result.metadata.field_sources


class TestConcurrentCollect:
    @pytest.mark.asyncio
    async def test_sites_are_fetched_concurrently_but_judged_in_route_order(self) -> None:
        order: list[str] = []
        in_flight: list[str] = []
        peak = 0

        class Slow(MockCrawler):
            def __init__(self, name: str, delay: float, data: MediaMetadata) -> None:
                super().__init__(data)
                self.name, self.delay = name, delay

            async def fetch(self, query, options=None):
                nonlocal peak
                in_flight.append(self.name)
                peak = max(peak, len(in_flight))
                await asyncio.sleep(self.delay)
                in_flight.remove(self.name)
                order.append(self.name)
                return await super().fetch(query, options)

        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(release=None, actors=[ACTRESS]))}
        crawlers = {
            **main,
            WB: Slow(WB, 0.4, _film(release="2018-08-19", plot="前者")),
            WBO: Slow(WBO, 0.4, _film(release="2013-02-01", plot="后者")),
        }
        result = await _run(crawlers, [WB, WBO])
        assert peak == 2  # 并发: 两个请求同时在途
        assert order  # 都请求了
        # 判定顺序仍按路由: 后者与前者 (已通过) 日期差一年 -> 后者被丢弃.
        record = next(item for item in result.excluded_sources if item["site"] == WBO)
        assert WB in record["conflicts_with"]
        assert result.metadata.plot == "前者"

    @pytest.mark.asyncio
    async def test_timeout_only_limits_the_request_phase(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine, "RESCUE_TIMEOUT", 0.3)

        class Slow:
            async def fetch(self, query, options=None):
                await asyncio.sleep(30)

        main = {DMM: MockCrawler(None), DB: MockCrawler(_film())}
        crawlers = {**main, WB: MockCrawler(_film(plot="先到的")), WBO: Slow()}
        result = await _run(crawlers, [WB, WBO])
        assert result.metadata.plot == "先到的"
        by_site = {r["site"]: r["status"] for r in result.rescue_report}
        assert by_site[WB] == "accepted" and by_site[WBO] == "timeout"


class TestNoReference:
    @pytest.mark.asyncio
    async def test_no_main_data_still_requests_but_single_result_needs_review(self) -> None:
        # 主链全落空: 兜底照常请求 (旧行为是整段跳过); 只有一个兜底站给结果、没有别的印证 -> 不写字段, 转身份待审.
        rescue = MockCrawler(_film(plot="x"))
        result = await _run({DMM: MockCrawler(None), DB: MockCrawler(None), WB: rescue}, [WB])
        assert len(rescue.fetch_calls) == 1
        (report,) = result.rescue_report
        assert report["status"] == "discarded" and report["reason"] == "rescue_unverified"
        assert result.metadata.plot is None
        assert [d["site"] for d in result.identity_disputes] == [WB]


class TestNotFoundIsNotAFailure:
    @pytest.mark.asyncio
    async def test_not_found_does_not_enter_failed(self) -> None:
        class Missing:
            async def fetch(self, query, options=None):
                raise SourceError(FailureReason.NOT_FOUND)

        result = await _run({DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None)), WB: Missing()}, [WB])
        assert WB not in result.failed_sites
        assert result.rescue_report[0]["status"] == "not_found"


class TestActorSourceUrls:
    @pytest.mark.asyncio
    async def test_source_url_recorded_when_only_actors_were_filled(self) -> None:
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(actors=[], plot="あらすじ"))}
        rescue = _film(actors=_u("女優乙"), source_url="https://example.test/w/1")
        result = await _run({**main, WB: MockCrawler(rescue)}, [WB])
        assert result.metadata.source_urls[WB] == "https://example.test/w/1"


class TestTagsSource:
    def test_tags_source_matches_the_adopted_value(self) -> None:
        from amane.aggregate.rescue import choose_scalar

        choice = choose_scalar(MetadataField.TAGS, [(WB, ["x"]), (WBO, ["y"]), (AVB, ["y"])])
        assert choice is not None
        assert choice.order[0] == WBO and choice.supporters == (WBO, AVB)

    def test_tags_without_agreement_use_the_first(self) -> None:
        from amane.aggregate.rescue import choose_scalar

        choice = choose_scalar(MetadataField.TAGS, [(WB, ["x"]), (WBO, ["y"])])
        assert choice is not None and choice.order[0] == WB and choice.supporters == (WB,)


class TestRescueMark:
    @pytest.mark.asyncio
    async def test_requested_rescue_snapshots_are_marked_and_recognised_without_a_name_list(self) -> None:
        from amane.aggregate.rescue import RESCUE_MARK, is_rescue_snapshot

        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None))}
        result = await _run({**main, "plugin_rescue": MockCrawler(_film(plot="あらすじ"))}, ["plugin_rescue"])
        assert result.raw["plugin_rescue"][RESCUE_MARK] is True
        assert RESCUE_MARK not in result.raw[DB]
        # 插件站不在内置清单里, 靠快照标记也认得出来.
        assert is_rescue_snapshot("plugin_rescue", result.raw["plugin_rescue"], rescue_ids=())
        assert not is_rescue_snapshot(DB, result.raw[DB], rescue_ids=())


class TestPrefixSkippedPrimary:
    @pytest.mark.asyncio
    async def test_prefix_skipped_authoritative_site_does_not_trigger_rescue(self) -> None:
        class OnlyOwnPrefix(MockCrawler):
            def accepts(self, query) -> bool:
                return False

            def routes_by_prefix(self) -> bool:
                return True

        full = _film(plot="あらすじ", poster_urls=["p"], thumb_urls=["t"], extrafanart=["e"], series="s", tags=["t"])
        rescue = MockCrawler(_film(plot="x"))
        crawlers = {DMM: OnlyOwnPrefix(None), DB: MockCrawler(full), WB: rescue}
        # 单来源名单会触发共演核实 (Q142), 这里只看前缀跳过本身: 关掉共演补充.
        result = await _run(crawlers, [WB], costar_supplement=False)
        assert rescue.fetch_calls == [] and result.rescue_sources == []


class TestCancellation:
    @pytest.mark.asyncio
    async def test_cancelling_aggregate_cancels_every_fetch_task(self) -> None:
        started: list[str] = []
        cancelled: list[str] = []
        finished: list[str] = []

        class Hang:
            def __init__(self, name: str) -> None:
                self.name = name

            async def fetch(self, query, options=None):
                started.append(self.name)
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    cancelled.append(self.name)
                    raise
                finished.append(self.name)

        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None))}
        crawlers = {**main, WB: Hang(WB), WBO: Hang(WBO)}
        outer = asyncio.create_task(_run(crawlers, [WB, WBO]))
        for _ in range(200):
            if len(started) == 2:
                break
            await asyncio.sleep(0.01)
        assert sorted(started) == sorted([WB, WBO])
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        assert sorted(cancelled) == sorted([WB, WBO]) and finished == []
        assert asyncio.all_tasks() == {asyncio.current_task()}


class TestRescueProgress:
    @pytest.mark.asyncio
    async def test_progress_is_reported_as_each_site_finishes(self) -> None:
        marks: list[tuple[str, bool]] = []
        release = asyncio.Event()

        class Gate:
            async def fetch(self, query, options=None):
                await release.wait()
                return _film(plot="遅い")

        async def on_progress(current: int, total: int, message: str = "") -> None:
            if message == "rescue":
                marks.append((message, release.is_set()))

        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None))}
        crawlers = {**main, WB: MockCrawler(_film(plot="速い")), WBO: Gate()}
        task = asyncio.create_task(_run(crawlers, [WB, WBO], on_progress=on_progress))
        for _ in range(200):
            if marks:
                break
            await asyncio.sleep(0.01)
        assert marks == [("rescue", False)]  # 快的站完成就报, 不等慢的
        release.set()
        await task
        assert len(marks) == 2


class TestGateQueueNotCounted:
    """共享主机门前的排队时间不计入每站 180 秒取回时限, 且排队有上限; 两者都记进 rescue_report."""

    @staticmethod
    def _gated(gate: ArchiveGate, name: str, hold: float, film: MediaMetadata):
        class Gated:
            async def fetch(self, query, options=None):
                async def work() -> MediaMetadata:
                    await asyncio.sleep(hold)
                    return film

                return await gate.run(0.0, work, queue_limit=archive.GATE_QUEUE_LIMIT)

        return Gated()

    @pytest.mark.asyncio
    async def test_queueing_does_not_use_up_the_fetch_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine, "RESCUE_TIMEOUT", 0.45)
        gate = ArchiveGate()
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None))}
        crawlers = {
            **main,
            WB: self._gated(gate, WB, 0.3, _film(plot="甲")),
            WBO: self._gated(gate, WBO, 0.3, _film(plot="甲")),
        }
        result = await _run(crawlers, [WB, WBO])
        by_site = {r["site"]: r for r in result.rescue_report}
        # 第二站总共用了约 0.6 秒 (> 0.45), 其中 0.3 秒是排队: 不超时.
        assert by_site[WB]["status"] == "accepted" and by_site[WBO]["status"] in ("accepted", "unused")
        assert "queue_seconds" not in by_site[WB] or by_site[WB]["queue_seconds"] is None
        assert 0.2 <= by_site[WBO]["queue_seconds"] < 0.6

    @pytest.mark.asyncio
    async def test_own_slowness_still_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine, "RESCUE_TIMEOUT", 0.2)
        gate = ArchiveGate()
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None))}
        crawlers = {**main, WB: self._gated(gate, WB, 30, _film(plot="甲"))}
        result = await _run(crawlers, [WB])
        (report,) = result.rescue_report
        assert report["status"] == "timeout" and report["reason"] == "fetch_timeout"

    @pytest.mark.asyncio
    async def test_queue_limit_is_recorded_as_queue_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(archive, "GATE_QUEUE_LIMIT", 0.15)
        gate = ArchiveGate()
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None))}
        crawlers = {
            **main,
            WB: self._gated(gate, WB, 0.6, _film(plot="甲")),
            WBO: self._gated(gate, WBO, 0.01, _film(plot="甲")),
        }
        result = await _run(crawlers, [WB, WBO])
        by_site = {r["site"]: r for r in result.rescue_report}
        assert by_site[WB]["status"] == "accepted"
        assert by_site[WBO]["status"] == "timeout" and by_site[WBO]["reason"] == "queue_timeout"
        assert by_site[WBO]["queue_seconds"] >= 0.14


class TestGateReasons:
    def test_queue_timeout_label_requires_matching_final_failure(self) -> None:
        clock = QueueClock()
        clock.abort = "queue_timeout"
        assert engine._gate_abort_reason(clock, FailureReason.TIMEOUT) == "queue_timeout"
        # 门放弃过, 但最终失败是别的原因 (后来的请求撞上别的错误): 不标排队超时.
        assert engine._gate_abort_reason(clock, FailureReason.NETWORK) is None
        assert engine._gate_abort_reason(clock, None) is None
        clock.abort = "cooldown"
        assert engine._gate_abort_reason(clock, FailureReason.RATE_LIMITED) == "cooldown"
        assert engine._gate_abort_reason(clock, FailureReason.TIMEOUT) is None
        clock.abort = None
        assert engine._gate_abort_reason(clock, FailureReason.TIMEOUT) is None

    @pytest.mark.asyncio
    async def test_cooldown_is_reported(self) -> None:
        gate = ArchiveGate()
        gate.cool_down(60)
        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None))}

        class Cooled:
            async def fetch(self, query, options=None):
                return await gate.run(0.0, AsyncMock())

        result = await _run({**main, WB: Cooled()}, [WB])
        (report,) = result.rescue_report
        assert report["status"] == "failed" and report["reason"] == "cooldown"

    @pytest.mark.asyncio
    async def test_browser_paused_is_reported_without_a_first_layer_attempt(self) -> None:
        """Q229: 浏览器池暂停了来源 (没发请求): 兜底报告记 failed + browser_paused, 第一层不记尝试."""
        from amane.net.errors import BROWSER_PAUSED_DETAIL, SourceError

        class Paused:
            async def fetch(self, query, options=None):
                raise SourceError(FailureReason.CLOUDFLARE_CHALLENGE, detail=BROWSER_PAUSED_DETAIL)

        main = {DMM: MockCrawler(None), DB: MockCrawler(_film(plot=None))}
        result = await _run({**main, WB: Paused()}, [WB])
        (report,) = result.rescue_report
        assert report["status"] == "failed" and report["reason"] == "browser_paused"
        assert not [a for a in result.attempts if a.key == WB]

        clock = QueueClock()
        clock.abort = BROWSER_PAUSED_DETAIL
        assert engine._gate_abort_reason(clock, FailureReason.CLOUDFLARE_CHALLENGE) == BROWSER_PAUSED_DETAIL
        assert engine._gate_abort_reason(clock, FailureReason.TIMEOUT) is None
