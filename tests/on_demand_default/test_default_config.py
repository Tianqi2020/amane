"""默认配置 (javdb / javlibrary 按需抓取开) 下经 ScrapeHandler 的行为: 没触发时旧快照照常参与字段聚合、
限速排队不计入第三段时限、主路由建不出来时退回并告警. 本目录不套 ``javdb_always_requested``."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate import engine as engine_mod
from amane.aggregate.stale import STALE_MARK
from amane.config import HotSettings, NfoImportConfig
from amane.crawlers.models import MediaMetadata
from amane.crawlers.queue_clock import current_queue_clock
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers import scrape as scrape_mod
from amane.handlers.models import CacheKind
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "ABC-123"


def _film(**kw: Any) -> MediaMetadata:
    base: dict[str, Any] = {
        "number": NUMBER,
        "title": "朝の散歩と夏の約束",
        "release": "2018-08-19",
        "runtime": 148,
        "actors": ["試験花子"],
    }
    return MediaMetadata.model_validate({**base, **kw})


def _complete(**kw: Any) -> MediaMetadata:
    """简介 / 封面 / 缩略图 / 剧照 / 演员都不缺: 不触发按需站."""
    return _film(
        plot="あらすじ",
        poster_urls=["http://dmm/p.jpg"],
        thumb_urls=["http://dmm/t.jpg"],
        extrafanart=["http://dmm/e.jpg"],
        **kw,
    )


def _javdb_film() -> MediaMetadata:
    return _film(tags=["ドラマ", "単体"], series="夏シリーズ", thumb_urls=["http://db/t.jpg"])


class _Crawler:
    def __init__(self, result: MediaMetadata | None, *, delay: float = 0.0) -> None:
        self.result = result
        self.delay = delay
        self.calls = 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        if self.delay:
            clock = current_queue_clock()
            if clock is not None:
                clock.begin()  # 模拟在限速排队 (WebClient 排队时做的事)
            await asyncio.sleep(self.delay)
            if clock is not None:
                clock.end()
        return self.result


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]) -> None:
        self.crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        wanted = set(names)
        return {name: c for name, c in self.crawlers.items() if name in wanted}


def _handler(repo: Repository, store: ResourceStore, crawlers: dict[str, _Crawler]) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=_Factory(crawlers),
        resource_store=store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False)),
        adjudicator=None,
    )


def _payload(*, cache: bool) -> ScrapePayload:
    return ScrapePayload(
        number=NUMBER,
        content_type=ContentType.CENSORED,
        media_file_id=None,
        use_cache={CacheKind.metadata} if cache else set(),
    )


def test_default_config_has_on_demand_on() -> None:
    from amane.enums import SiteName

    config = HotSettings().scraping.site_config
    assert config[SiteName.JAVDB].on_demand is True and config[SiteName.JAVLIBRARY].on_demand is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cache", [True, False], ids=["cache_mode", "refresh_mode"])
async def test_untriggered_on_demand_site_keeps_old_snapshot_in_field_chain(
    repo: Repository, resource_store: ResourceStore, cache: bool
) -> None:
    # javdb 独有的两个字段 (标签、导演) 用来看旧快照是否还在字段链里; 系列不用它验: 系列闸不取单个第三方站给的系列
    javdb = _Crawler(_javdb_film().model_copy(update={"directors": ["試験監督"]}))
    dmm = _Crawler(_complete())  # 权威来源齐全: 按需站不触发
    handler = _handler(repo, resource_store, {"dmm": dmm, "javdb": javdb})
    await handler.handle(_payload(cache=False))
    assert javdb.calls == 0
    seeded = await handler.handle(
        ScrapePayload(
            number=NUMBER,
            content_type=ContentType.CENSORED,
            media_file_id=None,
            use_cache={CacheKind.metadata},
            only_sites=["javdb"],
        )
    )  # 点名补抓 javdb: 库里有了它的快照
    assert seeded.success and seeded.result is not None
    assert javdb.calls == 1 and seeded.result.field_sources["tags"] == "javdb"
    before = await repo.get_metadata_by_number(NUMBER)
    assert before is not None and before.tags and before.directors

    second = await handler.handle(_payload(cache=cache))
    assert second.success and second.result is not None
    assert javdb.calls == 1  # 没发请求
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None
    assert after.tags == before.tags and after.directors == before.directors  # 旧快照照常参与聚合, 标签 / 导演没丢
    assert second.result.field_sources["tags"] == "javdb" and second.result.field_sources["directors"] == "javdb"
    assert STALE_MARK not in after.raw["javdb"]  # 冻结原样, 不打失败标记
    assert any(
        item.site == "javdb" and item.reason == "on_demand_not_triggered" for item in second.result.rescue_report
    )


@pytest.mark.asyncio
async def test_rate_limit_queueing_does_not_count_against_rescue_timeout(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine_mod, "RESCUE_TIMEOUT", 0.3)
    javdb = _Crawler(_javdb_film(), delay=0.8)  # 排队 0.8 秒, 超过 (被调小的) 时限, 但全是排队时间
    handler = _handler(repo, resource_store, {"dmm": _Crawler(_film()), "javdb": javdb})
    result = await handler.handle(_payload(cache=False))
    assert result.success and result.result is not None
    assert result.result.field_sources["tags"] == "javdb"
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and STALE_MARK not in meta.raw["javdb"]


@pytest.mark.asyncio
async def test_main_route_unbuildable_falls_back_to_requesting_and_alerts(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts: list[tuple[str, dict[str, Any]]] = []

    class _Board:
        def raise_alert(self, code: str, key: str, severity: str, **params: Any) -> None:
            alerts.append((code, {"key": key, "severity": severity, **params}))

        def clear(self, key: str) -> None:
            alerts.append(("clear", {"key": key}))

    monkeypatch.setattr(scrape_mod, "_alert_sink", _Board())
    javdb = _Crawler(_javdb_film())
    handler = _handler(repo, resource_store, {"javdb": javdb})  # 主路由 (dmm 等) 一个都建不出来
    result = await handler.handle(_payload(cache=False))
    assert result.success and result.result is not None
    assert javdb.calls == 1  # 退回成每部都请求
    assert result.result.field_sources["title"] == "javdb"
    assert alerts == [("on_demand_fallback", {"key": "on_demand_fallback", "severity": "warning", "sites": "javdb"})]


@pytest.mark.asyncio
async def test_on_demand_triggers_are_written_into_the_task_summary(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """M5: 任务摘要里有按需站这次的触发原因计数 (请求了记各触发原因, 没触发记 not_triggered)."""
    from amane.observability.recorder import Recorder, _recorder_ctx

    def new_recorder(name: str) -> Recorder:
        root = tmp_path / name
        root.mkdir()
        rec = Recorder(root, 1)
        _recorder_ctx.set(rec)
        return rec

    javdb = _Crawler(_javdb_film())
    handler = _handler(repo, resource_store, {"dmm": _Crawler(_film()), "javdb": javdb})  # dmm 没简介: 触发
    token = _recorder_ctx.set(None)
    try:
        rec = new_recorder("t1")
        assert (await handler.handle(_payload(cache=False))).success
        triggers = rec.summary.on_demand_triggers
        assert (
            set(triggers) == {"javdb"} and triggers["javdb"] and all(count == 1 for count in triggers["javdb"].values())
        )
        assert "no_plot" in triggers["javdb"] or "no_poster" in triggers["javdb"]

        handler2 = _handler(repo, resource_store, {"dmm": _Crawler(_complete()), "javdb": _Crawler(_javdb_film())})
        rec = new_recorder("t2")
        assert (await handler2.handle(_payload(cache=False))).success
        assert rec.summary.on_demand_triggers == {"javdb": {"not_triggered": 1}}
    finally:
        _recorder_ctx.reset(token)


@pytest.mark.asyncio
async def test_javdb_runs_in_the_second_round_by_default(repo: Repository, resource_store: ResourceStore) -> None:
    """(fork) 默认配置 javdb 的 on_demand_late 开: 缺演员时 javlibrary (第一轮) 补上了, javdb 不再请求, 报告 filled_by_earlier."""
    dmm = _Crawler(_complete(actors=[]))
    javlibrary = _Crawler(_film(actors=["試験花子"], thumb_urls=["http://lib/t.jpg"]))
    javdb = _Crawler(_javdb_film())
    handler = _handler(repo, resource_store, {"dmm": dmm, "javlibrary": javlibrary, "javdb": javdb})
    result = await handler.handle(_payload(cache=False))
    assert result.success and result.result is not None
    assert javlibrary.calls == 1 and javdb.calls == 0
    assert any(item.site == "javdb" and item.reason == "filled_by_earlier" for item in result.result.rescue_report), (
        result.result.rescue_report
    )
