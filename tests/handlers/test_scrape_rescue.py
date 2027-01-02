"""兜底来源 (第三段) 经 ScrapeHandler: 默认有码路由带上它们, 补空字段进库, 丢弃的结果进任务载荷、不进 raw."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.stale import current_sources
from amane.api.routes.undo import _follow_reviews
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.crawlers.models import MediaMetadata
from amane.db.models import CostarStatus, TaskStatus, TaskType
from amane.enums import MetadataField, SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import ScrapePart
from amane.handlers.rule_rerun import adopt_payload
from amane.net.errors import FailureReason, SourceError
from amane.parsing import ContentType

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "ABC-123"
TITLE = "朝の散歩と夏の約束"


def _film(**kw: object) -> MediaMetadata:
    base = {"number": NUMBER, "title": TITLE, "release": "2018-08-19", "runtime": 148, "actors": ["試験花子"]}
    return MediaMetadata.model_validate({**base, **kw})


class _Crawler:
    def __init__(self, result: MediaMetadata | None) -> None:
        self._result = result
        self.calls = 0

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        self.calls += 1
        return self._result


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]) -> None:
        self.crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {name: crawler for name, crawler in self.crawlers.items() if name in set(names)}


def _handler(repo: Repository, resource_store: ResourceStore, factory: _Factory) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False)),
        adjudicator=None,
    )


def _payload() -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=None, use_cache=set())


def test_default_rescue_routes_and_main_route() -> None:
    scraping = HotSettings().scraping
    # 兜底来源单独成项, 不在 content_routes 里; 顺序即请求顺序; 其它类型为空表.
    assert scraping.rescue_routes[ContentType.CENSORED] == [
        "wayback_dmm",
        "wayback_official",
        "wayback_mgstage",  # (fork) 只在片长对不上文件时才请求
        "avwiki",
        "sougouwiki_film",
        "minnano_film",
        "avbase",
        "javdatabase",  # (fork) javdatabase 追加在 avbase 之后
        "avwiki_perfect",  # (fork) avwiki_perfect 追加在 javdatabase 之后
        "javtrailers",  # (fork) javtrailers 追加在 avwiki_perfect 之后
        "surugaya",  # (fork) surugaya 追加在 javtrailers 之后
        "jav321",  # (fork) jav321 只补简介, 追加在 surugaya 之后
        "jptt",  # (fork) jptt 只补封面, 追加在 jav321 之后
        "javten",  # (fork) javten 只补演员, 追加在 jptt 之后
        "avwikidb",  # (fork) avwikidb 只补空演员名单, 追加在末尾
    ]
    # (fork) 素人是 avwiki_perfect 的专属兜底链 (只放它); 其余类型为空.
    assert scraping.rescue_routes[ContentType.AMATEUR] == ["avwiki_perfect"]
    assert all(
        not scraping.rescue_routes[ct] for ct in ContentType if ct not in (ContentType.CENSORED, ContentType.AMATEUR)
    )
    route = scraping.content_routes[ContentType.CENSORED]
    assert not {
        "wayback_dmm",
        "wayback_official",
        "wayback_mgstage",  # (fork) 只在片长对不上文件时才请求
        "avwiki",
        "sougouwiki_film",
        "minnano_film",
        "avbase",
        "javdatabase",
        "avwiki_perfect",
        "javtrailers",
        "surugaya",
    } & {str(s) for s in route}
    assert "avwiki_perfect" not in {str(s) for s in scraping.content_routes[ContentType.AMATEUR]}
    # 兜底来源默认直连, 每 4 秒一次.
    config = scraping.site_config[SiteName.WAYBACK_DMM]
    assert config.use_proxy is False and config.rate_limit == pytest.approx(0.25)


def test_rescue_routes_complete_missing_types_and_keep_user_values() -> None:
    seen = ScrapingConfig().rescue_routes_seen  # 用户见过全部默认站: 路由原样保留, 不并入新站
    custom = ScrapingConfig(rescue_routes={ContentType.CENSORED: ["avbase"]}, rescue_routes_seen=seen)
    assert custom.rescue_routes[ContentType.CENSORED] == ["avbase"]
    assert custom.rescue_routes[ContentType.UNCENSORED] == []
    only_other = ScrapingConfig(rescue_routes={ContentType.FC2: ["wayback_dmm"]})
    # 缺的类型补默认, 没有被用户表覆盖的有码仍有默认兜底来源.
    assert only_other.rescue_routes[ContentType.CENSORED] == [
        "wayback_dmm",
        "wayback_official",
        "wayback_mgstage",  # (fork) 只在片长对不上文件时才请求
        "avwiki",
        "sougouwiki_film",
        "minnano_film",
        "avbase",
        "javdatabase",  # (fork) javdatabase 追加在 avbase 之后
        "avwiki_perfect",  # (fork) avwiki_perfect 追加在 javdatabase 之后
        "javtrailers",  # (fork) javtrailers 追加在 avwiki_perfect 之后
        "surugaya",  # (fork) surugaya 追加在 javtrailers 之后
        "jav321",  # (fork) jav321 只补简介, 追加在 surugaya 之后
        "jptt",  # (fork) jptt 只补封面, 追加在 jav321 之后
        "javten",  # (fork) javten 只补演员, 追加在 jptt 之后
        "avwikidb",  # (fork) avwikidb 只补空演员名单, 追加在末尾
    ]
    assert only_other.rescue_routes[ContentType.FC2] == ["wayback_dmm"]


@pytest.mark.asyncio
async def test_rescue_fills_empty_fields_and_is_stored_in_raw(repo: Repository, resource_store: ResourceStore) -> None:
    archived = _film(plot="存档里的あらすじ", extrafanart=["http://wb/e1.jpg"])
    factory = _Factory({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": _Crawler(archived)})

    result = await _handler(repo, resource_store, factory).handle(_payload())

    assert result.success is True and result.result is not None
    assert result.result.field_sources["plot"] == "wayback_dmm"
    assert result.result.field_sources["title"] == "javdb"
    assert result.result.excluded_sources == []
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.plot == "存档里的あらすじ"
    assert "wayback_dmm" in meta.raw
    assert meta.extrafanart_urls == {"wayback_dmm": ["http://wb/e1.jpg"]}


@pytest.mark.asyncio
async def test_different_film_is_reported_not_stored(repo: Repository, resource_store: ResourceStore) -> None:
    other = _film(release="2013-02-01", runtime=90, actors=["別人"], plot="別の片のあらすじ")
    factory = _Factory({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": _Crawler(other)})

    result = await _handler(repo, resource_store, factory).handle(_payload())

    assert result.success is True and result.result is not None
    assert [(e.site, e.reason, e.needs_review) for e in result.result.excluded_sources] == [
        ("wayback_dmm", "rescue_conflict", False)
    ]
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.plot is None
    # 快照不再删除: 保留并打 _identity 标记 (current_sources 跳过它).
    assert meta.raw["wayback_dmm"]["_identity"]["state"] == "excluded"
    assert "wayback_dmm" not in current_sources(meta.raw)


@pytest.mark.asyncio
async def test_no_request_when_nothing_is_missing(repo: Repository, resource_store: ResourceStore) -> None:
    full = _film(plot="あらすじ", poster_urls=["http://dmm/p.jpg"], thumb_urls=["http://dmm/t.jpg"], extrafanart=["e"])
    rescue = _Crawler(_film(plot="x"))
    factory = _Factory({"dmm": _Crawler(full), "javdb": _Crawler(_film()), "wayback_dmm": rescue})

    result = await _handler(repo, resource_store, factory).handle(_payload())

    assert result.success is True
    assert rescue.calls == 0


def _hot(**scraping: object) -> HotSettings:
    from amane.config import ScrapingConfig

    return HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False), scraping=ScrapingConfig(**scraping))  # type: ignore[arg-type]


def _gone_dmm(rescue: _Crawler, **extra: _Crawler) -> _Factory:
    return _Factory({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": rescue, **extra})


@pytest.mark.asyncio
async def test_rescue_still_runs_after_the_user_saved_content_routes(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """配置只存差值: 用户改过任一类路由就会把整份 content_routes 落盘 (没有 wayback 站); 兜底来源仍靠 rescue_routes 的默认值生效."""
    saved = {ct: ["dmm", "javdb"] if ct is ContentType.CENSORED else [] for ct in ContentType}
    rescue = _Crawler(_film(plot="存档简介"))
    handler = ScrapeHandler(
        repo=repo,
        factory=_gone_dmm(rescue),
        resource_store=resource_store,
        pipeline_config=_hot(content_routes=saved),
    )
    result = await handler.handle(_payload())
    assert result.success is True and result.result is not None
    assert rescue.calls == 1
    assert result.result.field_sources["plot"] == "wayback_dmm"
    assert result.result.rescue_sources == ["wayback_dmm"] and result.result.rescue_accepted == ["wayback_dmm"]


@pytest.mark.asyncio
async def test_route_member_with_rescue_trait_moves_to_the_third_phase(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """路由里混进带 RESCUE 特性的站 (例如旧版默认路由已落盘): 不进主路由与字段链, 挪到第三段."""
    asked: list[list[str]] = []

    class Spy(_Factory):
        async def get_crawlers(self, names: Iterable[str]) -> dict:
            asked.append(list(names))
            return await super().get_crawlers(names)

    rescue = _Crawler(_film(plot="存档简介"))
    factory = Spy({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": rescue})
    handler = ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=_hot(
            content_routes={
                ct: ["dmm", "javdb", "wayback_dmm"] if ct is ContentType.CENSORED else [] for ct in ContentType
            },
            rescue_routes={ct: [] for ct in ContentType},
            rescue_routes_seen=ScrapingConfig().rescue_routes_seen,
        ),
    )
    result = await handler.handle(_payload())
    assert result.result is not None and result.result.field_sources["plot"] == "wayback_dmm"
    assert asked[0] == ["dmm", "javdb"]
    assert asked[1] == ["wayback_dmm"]
    # 主路由里的站点顺序 (任务摘要) 也不含它.
    assert "wayback_dmm" not in [o.site for o in result.result.outcomes][:2]


@pytest.mark.asyncio
async def test_rescue_list_is_rescue_routes_then_route_members_without_duplicates(
    repo: Repository, resource_store: ResourceStore
) -> None:
    asked: list[list[str]] = []

    class Spy(_Factory):
        async def get_crawlers(self, names: Iterable[str]) -> dict:
            asked.append(list(names))
            return await super().get_crawlers(names)

    handler = ScrapeHandler(
        repo=repo,
        factory=Spy({"dmm": _Crawler(_film())}),
        resource_store=resource_store,
        pipeline_config=_hot(
            content_routes={
                ct: ["dmm", "wayback_official", "avbase"] if ct is ContentType.CENSORED else [] for ct in ContentType
            },
            rescue_routes={ct: ["avbase", "wayback_dmm"] if ct is ContentType.CENSORED else [] for ct in ContentType},
            rescue_routes_seen=ScrapingConfig().rescue_routes_seen,
        ),
    )
    await handler.handle(_payload())
    assert asked[0] == ["dmm"]
    assert asked[1] == ["avbase", "wayback_dmm", "wayback_official"]


@pytest.mark.asyncio
async def test_field_blacklist_limits_what_a_rescue_source_may_fill(
    repo: Repository, resource_store: ResourceStore
) -> None:
    from amane.enums import MetadataField

    rescue = _Crawler(_film(plot="存档简介", series="存档シリーズ"))
    handler = ScrapeHandler(
        repo=repo,
        factory=_gone_dmm(rescue),
        resource_store=resource_store,
        pipeline_config=_hot(field_blacklist={MetadataField.PLOT: ["wayback_dmm"]}),
    )
    result = await handler.handle(_payload())
    assert result.result is not None
    assert "plot" not in result.result.field_sources
    assert result.result.field_sources["series"] == "wayback_dmm"


@pytest.mark.asyncio
async def test_locked_fields_are_subtracted_and_a_fully_locked_entry_skips_the_request(
    repo: Repository, resource_store: ResourceStore
) -> None:
    from amane.enums import MetadataField

    meta = await repo.upsert_metadata(NUMBER, title=TITLE)
    assert meta.id is not None
    handler = _handler(repo, resource_store, _gone_dmm(_Crawler(_film(plot="x"))))
    fields = await handler._rescue_fields(NUMBER, "", ["wayback_dmm", "avbase"], HotSettings(), None)
    assert MetadataField.PLOT in fields["wayback_dmm"] and fields["avbase"] == {
        MetadataField.ACTORS,
        MetadataField.PUBLISHER,
    }

    await repo.set_metadata_locks(meta.id, {MetadataField.PLOT, MetadataField.ACTORS})
    fields = await handler._rescue_fields(NUMBER, "", ["wayback_dmm", "avbase"], HotSettings(), None)
    assert MetadataField.PLOT not in fields["wayback_dmm"] and MetadataField.ACTORS not in fields["wayback_dmm"]
    # avbase 只能补演员与厂牌 ((fork) 厂牌也能补): 演员锁了还剩厂牌; 两个都锁了就一个字段都不剩: 不请求.
    assert fields["avbase"] == {MetadataField.PUBLISHER}
    await repo.set_metadata_locks(meta.id, {MetadataField.PLOT, MetadataField.ACTORS, MetadataField.PUBLISHER})
    assert "avbase" not in await handler._rescue_fields(NUMBER, "", ["wayback_dmm", "avbase"], HotSettings(), None)

    rescue = _Crawler(_film(plot="x"))
    await repo.set_metadata_locks(meta.id, set(MetadataField))
    result = await _handler(repo, resource_store, _gone_dmm(rescue)).handle(_payload())
    assert result.success is True
    assert rescue.calls == 0


@pytest.mark.asyncio
async def test_avbase_only_fills_actors_through_the_handler(repo: Repository, resource_store: ResourceStore) -> None:
    from amane.crawlers.models import FilmActor
    from amane.enums import ActorGender

    male = FilmActor(name="男優甲", gender=ActorGender.MALE)
    dmm = _film(plot="あらすじ", poster_urls=["p"], thumb_urls=["t"], extrafanart=["e"], actors=[])
    dmm.actors = [male]
    avbase = _film(
        actors=[male, FilmActor(name="試験花子")],
        plot="avbase 简介",
        series="avbase シリーズ",
        thumb_urls=["http://a/t"],
    )
    factory = _Factory({"dmm": _Crawler(dmm), "javdb": _Crawler(_film(actors=[male])), "avbase": _Crawler(avbase)})
    result = await _handler(repo, resource_store, factory).handle(_payload())
    assert result.result is not None
    assert result.result.rescue_accepted == ["avbase"]
    assert result.result.field_sources["actors"] == "avbase"  # dmm 只列男优 = 没有演员
    assert result.result.actor_sources == {}  # 名单本身取自 avbase, 不是补入
    assert "series" not in result.result.field_sources
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.actors == ["試験花子"]
    assert meta.plot == "あらすじ"


# --- 旧 NFO 导入: 兜底站没被采用的字段不当证据 ---


def _legacy_handler(repo: Repository, resource_store: ResourceStore, adjudicator: object) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=_Factory({}),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig()),
        adjudicator=adjudicator,  # type: ignore[arg-type]
    )


def _snapshots() -> dict[str, dict]:
    same = {"number": "ABC-123", "title": "日本語タイトル", "actors": ["演员甲"], "runtime": 100, "studio": "片商"}
    bundle = {"number": "ABC-123", "title": "合集タイトル", "actors": ["别人"], "runtime": 1300, "studio": "合集社"}
    return {
        "dmm": MediaMetadata.model_validate(bundle).model_dump(),
        "javdb": MediaMetadata.model_validate(same).model_dump(),
        # 兜底站的结果 (身份核对已通过, 但字段没被采用).
        "wayback_dmm": MediaMetadata.model_validate({**same, "plot": "存档简介"}).model_dump(),
    }


def _aggregate_result(field_sources: dict[str, str]):
    from amane.aggregate.models import AggregatedMetadata, AggregateResult
    from amane.crawlers.models import FilmActor

    return AggregateResult(
        metadata=AggregatedMetadata(
            number="ABC-123", title="合集タイトル", actors=[FilmActor(name="别人")], runtime=1300, plot="x"
        ),
        field_sources=field_sources,
        failed_sites=[],
        sites_queried=[],
        raw=_snapshots(),
        log="",
    )


@pytest.mark.asyncio
async def test_judge_against_nfo_gets_evidence_without_unadopted_rescue_fields(
    repo: Repository, resource_store: ResourceStore, tmp_path
) -> None:
    from tests.handlers.test_legacy_nfo_import import _media

    handler = _legacy_handler(repo, resource_store, None)
    media_id = await _media(repo, tmp_path)
    media = await repo.get_media_file(media_id)
    assert media is not None
    seen: list[dict[str, dict]] = []
    original = handler._fallback_from_nfo

    async def spy(nfo, metadata, site_raw, *args, **kwargs):
        seen.append(site_raw)
        return await original(nfo, metadata, site_raw, *args, **kwargs)

    handler._fallback_from_nfo = spy  # type: ignore[method-assign]
    # 兜底站只被采用了简介: 它的标题 / 演员 / 时长 / 片商不能当「各站一致」的证据.
    result = _aggregate_result({"plot": "wayback_dmm"})
    summary = await handler._import_legacy_nfo("ABC-123", media.path, result)
    assert not isinstance(summary, str)
    [site_raw] = seen
    assert set(site_raw) == {"dmm", "javdb", "wayback_dmm"}
    assert site_raw["wayback_dmm"].get("plot") == "存档简介"
    assert "title" not in site_raw["wayback_dmm"] and "actors" not in site_raw["wayback_dmm"]
    assert site_raw["javdb"]["title"] == "日本語タイトル"
    # 存进库里的 raw 仍是完整快照 (取证据时才裁).
    assert result.raw["wayback_dmm"]["title"] == "日本語タイトル"


def _actors(*names: str) -> list[dict]:
    return [{"name": n, "gender": "female"} for n in names]


@pytest.mark.asyncio
async def test_costar_supplement_is_recorded_and_a_revoked_name_stays_out_on_rescrape(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """名单不空漏了共演 (Q142): javdb 与 avbase 两个独立来源都列了 -> 补进名单并留第二层记录; 撤回后重刮不再补."""
    full = _film(
        plot="あらすじ",
        poster_urls=["http://dmm/p.jpg"],
        thumb_urls=["http://dmm/t.jpg"],
        extrafanart=["http://dmm/e1.jpg"],
        actors=_actors("試験花子", "試験次郎"),
    )
    factory = _Factory(
        {
            "dmm": _Crawler(full),
            "javdb": _Crawler(_film(actors=["試験花子", "試験次郎", "深月めい"])),
            "avbase": _Crawler(_film(actors=_actors("試験花子", "試験次郎", "深月めい"))),
        }
    )
    handler = _handler(repo, resource_store, factory)

    result = await handler.handle(_payload())

    assert result.success is True and result.result is not None
    assert [(c.name, c.status) for c in result.result.costars] == [("深月めい", "adopted")]
    assert result.result.actor_sources["深月めい"] == ["javdb", "avbase"]
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    assert "深月めい" in list(meta.actors)
    records = await repo.list_costar_records(meta.id)
    assert [(r.name, r.status.value, r.groups) for r in records] == [("深月めい", "adopted", ["javdb", "avbase"])]
    # 第一层: 各来源的原始名单不动.
    assert [a["name"] for a in meta.raw["javdb"]["actors"]] == ["試験花子", "試験次郎", "深月めい"]

    await repo.revoke_costar(meta.id, "深月めい")
    again = await handler.handle(_payload())
    assert again.success is True and again.result is not None
    assert again.result.costars == []
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert "深月めい" not in list(meta.actors)


def _costar_factory() -> _Factory:
    full = _film(
        plot="あらすじ",
        poster_urls=["http://dmm/p.jpg"],
        thumb_urls=["http://dmm/t.jpg"],
        extrafanart=["http://dmm/e1.jpg"],
        actors=_actors("試験花子", "試験次郎"),
    )
    return _Factory(
        {
            "dmm": _Crawler(full),
            "javdb": _Crawler(_film(actors=["試験花子", "試験次郎", "深月めい"])),
            "avbase": _Crawler(_film(actors=_actors("試験花子", "試験次郎"))),
        }
    )


@pytest.mark.asyncio
async def test_single_source_goes_pending_and_a_user_adoption_adds_it_on_rescrape(
    repo: Repository, resource_store: ResourceStore
) -> None:
    handler = _handler(repo, resource_store, _costar_factory())
    first = await handler.handle(_payload())
    assert first.result is not None
    assert [(c.name, c.status, c.reason) for c in first.result.costars] == [("深月めい", "pending", "single_source")]
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    assert "深月めい" not in meta.actors
    row = (await repo.list_costar_records(meta.id))[0]
    assert row.id is not None
    await repo.set_costar_decision(row.id, CostarStatus.ADOPTED)

    again = await handler.handle(_payload())
    assert again.result is not None
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    assert "深月めい" in meta.actors
    assert [(r.name, r.status.value, r.reason) for r in await repo.list_costar_records(meta.id)] == [
        ("深月めい", "adopted", "approved")
    ]


@pytest.mark.asyncio
async def test_undone_adoption_leaves_the_list_after_the_offline_recompute(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """(fork, Q592) 采纳 → 按缓存重算补进名单 → 撤销 → 撤销时排的那条重算真跑一遍, 人退出来."""
    handler = _handler(repo, resource_store, _costar_factory())
    await handler.handle(_payload())
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    before = list(meta.actors)
    [row] = await repo.list_costar_records(meta.id)
    assert row.id is not None
    await repo.set_costar_decision(row.id, CostarStatus.ADOPTED)
    await handler.handle(adopt_payload(meta))
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and "深月めい" in meta.actors

    [record], _ = await repo.list_undo_records(kind="review_costar")
    assert record.id is not None
    restored = await repo.restore_undo(record.id)
    assert restored is not None
    await _follow_reviews(repo, restored)
    [task] = await repo.list_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.SCRAPE])
    await handler.handle(ScrapePayload.model_validate(task.payload))

    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.actors == before


@pytest.mark.asyncio
async def test_locked_actors_field_is_neither_supplemented_nor_recorded(
    repo: Repository, resource_store: ResourceStore
) -> None:
    handler = _handler(repo, resource_store, _costar_factory())
    await handler.handle(_payload())
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.set_metadata_locks(meta.id, [MetadataField.ACTORS])

    result = await handler.handle(_payload())

    assert result.result is not None and result.result.costars == []
    # 上一次记下的行留作历史 (撤下), 不再有待审或已补入的.
    assert {r.status for r in await repo.list_costar_records(meta.id)} <= {CostarStatus.WITHDRAWN}


class _FailingCrawler(_Crawler):
    """请求时抛出来源错误 (质询); ``recover`` 之后正常返回."""

    def __init__(self, result: MediaMetadata | None) -> None:
        super().__init__(result)
        self.broken = True

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        self.calls += 1
        if self.broken:
            raise SourceError(FailureReason.CLOUDFLARE_CHALLENGE)
        return self._result


@pytest.mark.asyncio
async def test_failed_rescue_site_is_recorded_and_only_sites_retries_it(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """(fork) Q214: 兜底站失败记进 rescue_failures; 点名补抓 (only_sites) 能请求兜底站, 取到后失败记录解决."""
    archived = _film(plot="存档里的あらすじ", extrafanart=["http://wb/e1.jpg"])
    wayback = _FailingCrawler(archived)
    factory = _Factory({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": wayback})
    handler = _handler(repo, resource_store, factory)

    first = await handler.handle(_payload())
    assert first.success is True
    assert first.result is not None
    failed = [r for r in first.result.rescue_report if r.status == "failed"]
    assert [r.site for r in failed] == ["wayback_dmm"]
    (row,) = await repo.unresolved_rescue_failures("wayback_dmm")
    assert row.reason == "cloudflare_challenge"
    calls = wayback.calls

    # 没点名它的补抓不请求兜底站; 点名了就请求, 取到后记录解决
    other = _payload().model_copy(update={"only_sites": ["javdb"], "fresh_sites": ["javdb"]})
    await handler.handle(other)
    assert wayback.calls == calls
    wayback.broken = False
    named = _payload().model_copy(update={"only_sites": ["wayback_dmm"], "fresh_sites": ["wayback_dmm"]})
    again = await handler.handle(named)
    assert again.success is True
    assert wayback.calls > calls
    assert await repo.unresolved_rescue_failures("wayback_dmm") == []


@pytest.mark.asyncio
async def test_parts_rescrape_keeps_the_rescue_chain_intact(repo: Repository, resource_store: ResourceStore) -> None:
    """(fork) 按部分重刮 / 点名补抓不裁兜底链: 兜底站补过的简介不变、没点名的兜底站不请求、兜底快照不被标 ``_stale``."""
    wayback = _Crawler(_film(plot="存档里的あらすじ"))
    factory = _Factory({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": wayback})
    handler = _handler(repo, resource_store, factory)
    assert (await handler.handle(_payload())).success is True
    calls = wayback.calls
    assert calls == 1

    for update in (
        {"parts": {ScrapePart.metadata}},
        {"parts": {ScrapePart.translation}},
        {"only_sites": ["javdb"], "fresh_sites": ["javdb"]},
    ):
        result = await handler.handle(_payload().model_copy(update=update))
        assert result.success is True and result.result is not None
        assert wayback.calls == calls  # 没点名: 只读快照, 不请求
        meta = await repo.get_metadata_by_number(NUMBER)
        assert meta is not None
        assert meta.plot == "存档里的あらすじ"
        assert "_stale" not in meta.raw["wayback_dmm"]  # 兜底快照没被标成 not_in_route
        assert meta.field_sources["plot"] == "wayback_dmm"


@pytest.mark.asyncio
async def test_parts_rescrape_keeps_supplemented_costars(repo: Repository, resource_store: ResourceStore) -> None:
    """(fork) 自动补的共演 (第二层记录与名单) 在按部分重刮后原样还在."""
    full = _film(
        plot="あらすじ",
        poster_urls=["http://dmm/p.jpg"],
        thumb_urls=["http://dmm/t.jpg"],
        extrafanart=["http://dmm/e1.jpg"],
        actors=_actors("試験花子", "試験次郎"),
    )
    factory = _Factory(
        {
            "dmm": _Crawler(full),
            "javdb": _Crawler(_film(actors=["試験花子", "試験次郎", "深月めい"])),
            "avbase": _Crawler(_film(actors=_actors("試験花子", "試験次郎", "深月めい"))),
        }
    )
    handler = _handler(repo, resource_store, factory)
    assert (await handler.handle(_payload())).success is True
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    before = [(r.name, r.status.value) for r in await repo.list_costar_records(meta.id)]
    assert before == [("深月めい", "adopted")]
    avbase_calls = factory.crawlers["avbase"].calls

    for update in ({"parts": {ScrapePart.metadata}}, {"parts": {ScrapePart.images}}):
        assert (await handler.handle(_payload().model_copy(update=update))).success is True
        assert [(r.name, r.status.value) for r in await repo.list_costar_records(meta.id)] == before
        again = await repo.get_metadata_by_number(NUMBER)
        assert again is not None and "深月めい" in list(again.actors)
        assert factory.crawlers["avbase"].calls == avbase_calls


@pytest.mark.asyncio
async def test_snapshot_only_rescue_site_is_not_reported_as_an_answer(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 按部分重刮里只读快照的兜底站不是站点的答复: 不交给失败记录 (免得清零连续失败数、误判恢复); 点名它或整部重刮才算."""
    seen: list[list[str]] = []

    async def spy(
        _repo: object, _hot: object, _meta: object, _task: object, report: list, _fields: object, **_: object
    ) -> None:
        seen.append([str(r["site"]) for r in report])

    monkeypatch.setattr("amane.handlers.scrape.record_rescue_report", spy)
    wayback = _Crawler(_film(plot="存档里的あらすじ"))
    handler = _handler(
        repo, resource_store, _Factory({"dmm": _Crawler(None), "javdb": _Crawler(_film()), "wayback_dmm": wayback})
    )
    await handler.handle(_payload())
    assert "wayback_dmm" in seen[-1]  # 整部: 请求了, 算答复

    for update in ({"parts": {ScrapePart.metadata}}, {"only_sites": ["javdb"], "fresh_sites": ["javdb"]}):
        await handler.handle(_payload().model_copy(update=update))
        assert "wayback_dmm" not in seen[-1]  # 只读快照, 不是答复
    await handler.handle(_payload().model_copy(update={"only_sites": ["wayback_dmm"]}))
    assert "wayback_dmm" in seen[-1]  # 点名了才算
