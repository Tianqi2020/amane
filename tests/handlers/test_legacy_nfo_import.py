"""旧 NFO 兜底 (2026-12-19): 旧 NFO 不是可信来源, 只在网上完全没有值时取它 (来源记旧 NFO), 不比对、不裁决、不转人工."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import Verdict, compare_field, reconcile
from amane.config import HotSettings, NfoImportConfig
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.db.models import NfoReviewStatus
from amane.enums import ActorGender, MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.legacy_nfo import fill_missing
from amane.parsing import ContentType

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField

NFO = """<?xml version="1.0" encoding="UTF-8"?>
<movie>
  <num>ABC-123</num>
  <title>ABC-123 中文标题</title>
  <plot>旧简介</plot>
  <studio>片商</studio>
  <actor><name>演员甲</name></actor>
  <tag>剧情</tag>
  <genre>美少女·4P</genre>
</movie>
"""


class OnlineCrawler:
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "日本語タイトル", "studio": "片商", "actors": ["演员甲"], "runtime": 120}
        )


class DatesCrawler:
    """同时给出实体发售日与配信日的网上来源."""

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {
                "number": "ABC-123",
                "title": "日本語タイトル",
                "release": "2025-07-24",
                "release_physical": "2025-07-24",
                "release_digital": "2025-06-17",
            }
        )


class EmptyCrawler:
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return None


class Factory:
    def __init__(self, crawler: object) -> None:
        self._crawler = crawler

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {"javdb": self._crawler}


class SpyAdjudicator:
    """旧 NFO 不再问大模型: 任何裁决调用都算错."""

    def __init__(self) -> None:
        self.calls: list[object] = []

    async def adjudicate(self, number: str, conflicts: object) -> dict:
        self.calls.append(conflicts)
        return {}


def _handler(
    repo: Repository,
    resource_store: ResourceStore,
    crawler: object,
    adjudicator: object | None = None,
    *,
    auto_on_scrape: bool = False,
) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=Factory(crawler),
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=auto_on_scrape)),
        adjudicator=adjudicator,  # type: ignore[arg-type]
    )


async def _media(repo: Repository, tmp_path: Path, *, with_nfo: bool = True) -> int:
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    if with_nfo:
        (video.parent / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    return media.id


def _payload(media_id: int | None) -> ScrapePayload:
    return ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, media_file_id=media_id, legacy_nfo=True)


# --- 纯函数: 兜底只补网上没有的 ---


def test_fill_missing_never_overrides_an_online_value() -> None:
    meta = AggregatedMetadata(number="ABC-123", title="日本語", field_sources={"title": "dmm"})
    comparisons = [compare_field(F.TITLE, "中文标题", "日本語")]
    outcome = fill_missing(meta, comparisons)
    assert meta.title == "日本語" and meta.field_sources["title"] == "dmm"
    assert outcome.filled == [] and outcome.field_notes == {}


def test_fill_missing_takes_the_nfo_value_when_online_has_none_and_marks_the_source() -> None:
    meta = AggregatedMetadata(number="ABC-123")
    outcome = fill_missing(meta, [compare_field(F.STUDIO, "片商", None)])
    assert meta.studio == "片商" and meta.field_sources["studio"] == "local_nfo"
    assert outcome.filled == [F.STUDIO]


def test_fill_missing_leaves_actors_empty_and_marks_unknown_when_only_the_nfo_has_them() -> None:
    """网上完全没有演员: 旧 NFO 的人不写进名单, 标「演员不详」 (用户 12-17 定)."""
    meta = AggregatedMetadata(number="ABC-123")
    outcome = fill_missing(meta, [compare_field(F.ACTORS, ["乙", "甲"], None)])
    assert meta.actors == [] and F.ACTORS.value not in meta.field_sources
    assert outcome.field_notes == {"actors": ["actors_unknown"]}


def test_online_actors_are_not_replaced_even_when_the_nfo_lists_other_people() -> None:
    meta = AggregatedMetadata(
        number="ABC-123", actors=[FilmActor(name="新名", gender=ActorGender.FEMALE)], field_sources={"actors": "dmm"}
    )
    fill_missing(meta, [compare_field(F.ACTORS, ["别人"], ["新名"], {"dmm": ["新名"]})])
    assert [a.name for a in meta.actors] == ["新名"] and meta.field_sources["actors"] == "dmm"


def test_release_is_compared_like_any_other_field_and_never_ruled_by_order() -> None:
    nfo = MediaMetadata(number="ABC-123", release="2024-01-01")
    online = AggregatedMetadata(number="ABC-123", release="2025-07-24")
    comparisons = reconcile(nfo, online, {})
    release = next(c for c in comparisons if c.field is F.RELEASE)
    assert release.verdict is not Verdict.NFO_ONLY
    meta = AggregatedMetadata(number="ABC-123", release="2025-07-24", field_sources={"release": "dmm"})
    fill_missing(meta, comparisons)
    assert str(meta.release) == "2025-07-24" and meta.field_sources["release"] == "dmm"


def test_nfo_tags_are_never_compared_or_filled() -> None:
    """旧 NFO 的标签一概不用 (用户 12-27): 网上没有来源、或网上没给标签时都不比对、不补."""
    nfo = MediaMetadata(number="ABC-123", tags=["剧情", "3P・4P"])
    for online in (None, AggregatedMetadata(number="ABC-123")):
        comparisons = reconcile(nfo, online, {})
        assert F.TAGS not in {c.field for c in comparisons}
        meta = AggregatedMetadata(number="ABC-123")
        fill_missing(meta, comparisons)
        assert meta.tags == [] and "tags" not in meta.field_sources


@pytest.mark.asyncio
async def test_aggregate_from_the_nfo_alone_takes_no_tags() -> None:
    """全部网上来源都没结果、只剩旧 NFO 单站聚合时, 标题取它, 标签不取."""
    from amane.aggregate import aggregate
    from amane.aggregate.engine import compile_priority
    from amane.crawlers.models import SearchQuery
    from amane.enums import SiteName

    class NfoCrawler:
        async def fetch(self, query, options=None) -> MediaMetadata | None:
            return MediaMetadata.model_validate({"number": "ABC-123", "title": "旧标题", "tags": ["剧情"]})

    result = await aggregate(
        SearchQuery(number="ABC-123", content_type=ContentType.CENSORED),
        {SiteName.LOCAL_NFO: NfoCrawler()},
        compile_priority([SiteName.LOCAL_NFO], {}, {}),
        {},
        None,
    )
    assert result.metadata.title == "旧标题"
    assert result.metadata.tags == [] and "tags" not in result.field_sources


@pytest.mark.parametrize(("stored_source", "kept"), [("local_nfo", False), ("dmm", True)])
def test_stored_tags_taken_from_the_nfo_are_not_kept(stored_source: str, kept: bool) -> None:
    from amane.aggregate import AggregateResult
    from amane.db.models import Metadata
    from amane.handlers.scrape import _unsupplied_kept_fields

    result = AggregateResult(
        metadata=AggregatedMetadata(number="ABC-123"),
        field_sources={},
        failed_sites=[],
        sites_queried=[],
        raw={"javdb": {"title": "t"}},
        log="",
    )
    prior = Metadata(id=1, number="ABC-123", tags=["剧情"], field_sources={"tags": stored_source})
    out = _unsupplied_kept_fields(result, prior, {F.TAGS: ["javdb", "dmm"]})
    assert (F.TAGS in out) is kept
    assert list(result.metadata.tags) == (["剧情"] if kept else [])


@pytest.mark.parametrize(
    ("raw", "excluded", "stored_source", "kept"),
    [
        pytest.param({"javdb": {"title": "t"}}, [], "dmm", True, id="链上的站都没给简介: 保持"),
        pytest.param({"javdb": {"title": "t"}}, [], "local_nfo", True, id="网上找得到但没给简介: 旧 NFO 的值兜底"),
        pytest.param({}, [], "local_nfo", True, id="网上一个来源都找不到: 旧 NFO 的值照旧"),
        pytest.param({"local_nfo": {"plot": "旧NFO"}}, [], "local_nfo", True, id="只有旧 NFO 快照: 照旧"),
        pytest.param(
            {"javdb": {"title": "t"}, "wayback_mgstage": {"plot": "存档的简介"}},
            [],
            "dmm",
            True,
            id="只有链外的存档站快照里有简介 (它只补片长): 仍算没给, 保持",
        ),
        pytest.param({"javdb": {"plot": "網上"}}, [], "local_nfo", False, id="链上的站给了简介却没取上: 照规则留空"),
        pytest.param(
            {"javdb": {"title": "t"}}, [{"site": "dmm"}], "dmm", False, id="库里简介取自这次判为另一部片的站: 不保持"
        ),
        pytest.param(
            {"javdb": {"title": "t"}, "local_nfo": {"plot": "旧NFO"}},
            [],
            "wayback_dmm",
            True,
            id="旧 NFO 有值不算网上给值",
        ),
    ],
)
def test_unsupplied_kept_fields(raw: dict, excluded: list, stored_source: str, kept: bool) -> None:
    from amane.aggregate import AggregateResult
    from amane.db.models import Metadata
    from amane.handlers.scrape import _unsupplied_kept_fields

    result = AggregateResult(
        metadata=AggregatedMetadata(number="ABC-123"),
        field_sources={},
        failed_sites=[],
        sites_queried=[],
        raw=raw,
        log="",
        excluded_sources=excluded,
    )
    prior = Metadata(id=1, number="ABC-123", plot="库里简介", field_sources={"plot": stored_source})
    out = _unsupplied_kept_fields(result, prior, {F.PLOT: ["javdb", "dmm"]})
    assert (F.PLOT in out) is kept
    assert result.metadata.plot == ("库里简介" if kept else None)
    assert result.field_sources.get("plot") == (stored_source if kept else None)


# --- 经 ScrapeHandler 写库 ---


@pytest.mark.asyncio
async def test_a_web_found_film_keeps_the_nfo_plot_while_no_site_gives_one_and_gets_no_lock(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """清单 A-16 按字段兜底: 网上找得到、各站都没给简介, 以前从旧 NFO 导入的简介保持, 来源照记旧 NFO; 不加任何锁."""
    await repo.upsert_metadata(number="ABC-123", plot="旧简介", field_sources={"plot": "local_nfo"})
    handler = _handler(repo, resource_store, OnlineCrawler())

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.plot == "旧简介" and meta.field_sources["plot"] == "local_nfo"
    assert meta.field_sources["title"] != "local_nfo"
    assert meta.locked_fields == [] and meta.user_locked_fields == []


@pytest.mark.asyncio
async def test_an_online_plot_replaces_the_one_imported_from_the_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """清单 A-16: 网上一给值就换成网上的值和来源."""

    class PlotCrawler:
        async def fetch(self, query, options=None) -> MediaMetadata | None:
            return MediaMetadata.model_validate(
                {"number": "ABC-123", "title": "日本語タイトル", "plot": "網上のあらすじ"}
            )

    await repo.upsert_metadata(number="ABC-123", plot="旧简介", field_sources={"plot": "local_nfo"})
    handler = _handler(repo, resource_store, PlotCrawler())

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.plot == "網上のあらすじ" and meta.field_sources["plot"].startswith("javdb")
    assert meta.locked_fields == [] and meta.user_locked_fields == []


@pytest.mark.asyncio
async def test_online_value_wins_and_nothing_goes_to_review_or_the_model(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """网上有标题: 取网上的; 网上有这部片时旧 NFO 一律不供值 (简介网上没有也留空, 用户 12-19); 不问大模型、不留待审行、不加锁."""
    spy = SpyAdjudicator()
    handler = _handler(repo, resource_store, OnlineCrawler(), spy)

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert (meta.title, meta.plot, meta.studio, meta.runtime) == ("日本語タイトル", None, "片商", 120)
    assert meta.field_sources["title"] != "local_nfo" and "plot" not in meta.field_sources
    assert meta.locked_fields == [] and spy.calls == []
    assert "local_nfo" in meta.raw
    assert meta.tags == []  # 网上没给标签也不取旧 NFO 的 (含拼坏的 X·4P 拆出来的)
    _, total = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert total == 0
    assert result.result is not None and result.result.legacy_nfo is not None
    assert result.result.legacy_nfo.filled_from_nfo == []
    assert result.result.legacy_nfo.pending_review == [] and result.result.legacy_nfo.decided_by_llm == []


@pytest.mark.asyncio
async def test_offline_takes_the_nfo_fields_but_not_the_cast(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """网上搜不到: 字段取旧 NFO (来源记旧 NFO), 演员留空标「演员不详」, 不转待审."""
    handler = _handler(repo, resource_store, EmptyCrawler())

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.title, meta.actors) == ("中文标题", [])
    assert meta.field_sources["title"] == "local_nfo"
    assert meta.tags == [] and "tags" not in meta.field_sources  # 旧 NFO 的标签一概不用 (A-41)
    assert meta.raw["local_nfo"]["tags"]  # 第一层快照照留
    rows, _ = await repo.list_nfo_reviews()
    assert rows == []
    from amane.db.completeness import ActorsUnknown, actors_unknown

    assert actors_unknown(meta) is ActorsUnknown.NO_SITE_LIST
    assert result.result is not None and result.result.legacy_nfo is not None
    assert result.result.legacy_nfo.online_found is False
    filled = result.result.legacy_nfo.filled_from_nfo  # (fork, Q580) 演员没写进去, 不列
    assert "title" in filled and "actors" not in filled


@pytest.mark.asyncio
async def test_old_pending_review_rows_are_closed_by_the_next_scrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """以前留下的旧 NFO 待审行, 下一次刮削 / 重算按新规则结案 (清掉), 取值按网上重算."""
    from amane.db.models import NfoReviewChoice  # noqa: F401
    from amane.llm.adjudicator import Choice  # noqa: F401

    media_id = await _media(repo, tmp_path)
    handler = _handler(repo, resource_store, OnlineCrawler())
    await handler.handle(_payload(media_id))
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    from amane.db.models import NfoFieldReview

    old = NfoFieldReview(
        metadata_id=meta.id,
        field=F.TITLE,
        status=NfoReviewStatus.PENDING,
        nfo_value="中文标题",
        online_value="日本語タイトル",
        evidence={},
        reason="旧版本留下的冲突",
    )
    await repo.replace_nfo_reviews(meta.id, [old], keep=set(), preserve=set())
    assert (await repo.list_nfo_reviews(metadata_id=meta.id))[1] == 1

    await handler.handle(_payload(media_id))

    assert (await repo.list_nfo_reviews(metadata_id=meta.id))[1] == 0


@pytest.mark.asyncio
async def test_amane_own_nfo_is_not_read_as_a_legacy_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """成果清单里该 NFO 当前就是同哈希的 Amane 写入: 整份不读 (不比对、不导入、不记快照), 只记 ``own_output`` 尝试."""
    from amane.aggregate.models import AggregateResult, ObservationCollector
    from amane.library import outputs

    store = outputs.OutputsStore(tmp_path / "_data" / "outputs.db")
    store.version_source = lambda: "test-version"
    previous = outputs.set_outputs(store)
    try:
        handler = _handler(repo, resource_store, EmptyCrawler())
        media_id = await _media(repo, tmp_path)
        media = await repo.get_media_file(media_id)
        assert media is not None
        from pathlib import Path as _P

        outputs.record_write(
            _P(media.path).with_suffix(".nfo"), kind=outputs.OutputKind.NFO, library_root=tmp_path, existed=False
        )
        result = AggregateResult(
            metadata=AggregatedMetadata(number="ABC-123"),
            field_sources={},
            failed_sites=[],
            sites_queried=[],
            raw={},
            log="",
        )
        collector = ObservationCollector()
        outcome = await handler._import_legacy_nfo("ABC-123", media.path, result, collector=collector)
        assert isinstance(outcome, str) and "自己写的" in outcome
        assert result.metadata.title is None and "local_nfo" not in result.raw
        assert [o.key for o in collector.observations] == []
        assert [a.reason for a in collector.attempts] == ["own_output"]
    finally:
        outputs.set_outputs(previous)
        store.close()


@pytest.mark.asyncio
async def test_auto_on_scrape_reads_the_nfo_only_to_fill_what_is_missing(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    handler = _handler(repo, resource_store, OnlineCrawler(), auto_on_scrape=True)

    await handler.handle(
        ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, media_file_id=await _media(repo, tmp_path))
    )

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.title, meta.plot) == ("日本語タイトル", None)  # 网上有这部片: 旧 NFO 不补


@pytest.mark.asyncio
async def test_no_web_source_keeps_existing_values(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """网上一个来源都没有、库里已有条目: 旧 NFO 不覆盖库里现值 (不覆盖、不清空, 用户 12-19)."""
    await repo.upsert_metadata(
        "ABC-123", title="库里标题", plot="库里简介", field_sources={"title": "dmm", "plot": "dmm"}
    )
    handler = _handler(repo, resource_store, EmptyCrawler())

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.title, meta.plot) == ("库里标题", "库里简介")
    assert meta.field_sources.get("title") == "dmm"


@pytest.mark.parametrize(
    ("stored_source", "with_nfo", "stored_plot", "expected_plot"),
    [
        pytest.param("local_nfo", True, "库里简介", "库里简介", id="库里简介取自旧 NFO"),
        pytest.param("wayback_dmm", False, "库里简介", "库里简介", id="库里简介的来源站这次没有快照"),
        # 保持的库里值同样按现行规则去宣传套话 (库里留着的是规则改之前的写法), 来源照旧
        pytest.param("local_nfo", True, "库里简介。 *本作品中没有18岁以下的表演者。", "库里简介。", id="年龄声明去掉"),
        pytest.param(
            "local_nfo",
            False,
            "库里简介。\n\n[*图像和音频可能会失真，但这不是产品本身的缺陷，请理解]*",
            "库里简介。",
            id="画质声明去掉-没有旧NFO文件",
        ),
        pytest.param(
            "wayback_dmm",
            False,
            "库里简介。 ※当作品において18歳未満の出演者はおりません。",
            "库里简介。",
            id="日文声明去掉",
        ),
        # 特典标注同样去掉 (R-24)
        pytest.param(
            "local_nfo",
            True,
            "库里简介。【附MGS专属特典视频】40分钟",
            "库里简介。",
            id="特典标注去掉",
        ),
        # 只有套话: 去完为空, 保持库里原值 (不清空)
        pytest.param(
            "local_nfo", True, "*本作品中没有18岁以下的表演者。", "*本作品中没有18岁以下的表演者。", id="去完为空不清空"
        ),
    ],
)
@pytest.mark.asyncio
async def test_field_no_web_source_gives_keeps_the_stored_value(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    stored_source: str,
    with_nfo: bool,
    stored_plot: str,
    expected_plot: str,
) -> None:
    """网上有这部片、简介却没有一个网上来源给值: 旧 NFO 不供值, 库里已有的简介也不清空、不改记来源 (用户 12-19)."""
    await repo.upsert_metadata(
        "ABC-123", title="旧标题", plot=stored_plot, field_sources={"title": "javdb", "plot": stored_source}
    )
    handler = _handler(repo, resource_store, OnlineCrawler())

    result = await handler.handle(_payload(await _media(repo, tmp_path, with_nfo=with_nfo)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.title, meta.plot) == ("日本語タイトル", expected_plot)  # 网上给了标题: 照常替换
    assert meta.field_sources.get("plot") == stored_source


@pytest.mark.asyncio
async def test_field_a_web_source_gives_replaces_the_stored_value(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """网上来源给了简介: 库里取自旧 NFO 的简介照常换成网上的."""

    class PlotCrawler:
        async def fetch(self, query, options=None) -> MediaMetadata | None:
            return MediaMetadata.model_validate({"number": "ABC-123", "title": "日本語タイトル", "plot": "網上の説明"})

    await repo.upsert_metadata("ABC-123", title="旧标题", plot="库里简介", field_sources={"plot": "local_nfo"})
    handler = _handler(repo, resource_store, PlotCrawler())

    result = await handler.handle(_payload(await _media(repo, tmp_path)))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.plot == "網上の説明" and meta.field_sources.get("plot") == "javdb"


@pytest.mark.asyncio
async def test_import_edge_cases(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    handler = _handler(repo, resource_store, EmptyCrawler())

    result = await handler.handle(_payload(None))
    assert result.success is False
    assert result.error == "旧 NFO 导入需要视频文件"

    media_id = await _media(repo, tmp_path, with_nfo=False)
    result = await handler.handle(_payload(media_id))
    assert result.success is False
    assert result.error == "未找到 ABC-123 的元数据; 视频旁没有找到旧 NFO"


@pytest.mark.asyncio
async def test_dates_never_use_the_nfo_when_online_has_one(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _media(repo, tmp_path)
    handler = _handler(repo, resource_store, DatesCrawler())
    await handler.handle(_payload(media_id))
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and str(meta.release) == "2025-07-24"
    assert meta.field_sources["release"] != "local_nfo"


@pytest.mark.parametrize(
    ("name", "source", "title_changes", "lost"),
    [
        ("tags", "local_nfo", False, False),
        ("tags", "dmm", False, True),
        ("tags", "local_nfo", True, True),
        ("plot", "local_nfo", False, True),  # 简介按字段兜底 (A-16), 不标可撤
    ],
)
def test_only_dropping_an_nfo_tag_is_adopted_automatically(
    name: str, source: str, title_changes: bool, lost: bool
) -> None:
    """撤下旧 NFO 的标签不算丢值; 同时换了标题 (像换了片) 的留给人审; 别的字段变空仍算丢值."""
    from amane.db.models import Metadata
    from amane.handlers.rule_rerun import lost_fields
    from amane.lineage.recompute import _nfo_dropped

    stored = Metadata(number="ABC-123", plot="旧", tags=["旧"], field_sources={name: source})
    detail = {name: {"stored": "旧", "candidate": None, **_nfo_dropped(stored, name, None)}}
    changed = [name, "title"] if title_changes else [name]
    assert (lost_fields(detail, changed) == [name]) is lost


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [True, False])
async def test_broken_nfo_warns_only_when_the_import_was_asked_for(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, manual: bool
) -> None:
    """Q580: 点名导入而 NFO 解析不了, 网上刮到了: 任务警告写明; 自动读取只是顺带, 不提示."""
    media_id = await _media(repo, tmp_path, with_nfo=False)
    (tmp_path / "ABC-123" / "ABC-123.nfo").write_text("<movie><title>", encoding="utf-8")
    handler = _handler(repo, resource_store, OnlineCrawler(), auto_on_scrape=True)

    result = await handler.handle(_payload(media_id).model_copy(update={"legacy_nfo": manual}))

    assert result.success is True and result.result is not None
    assert any("旧 NFO 读不出, 已按普通刮削" in w for w in result.result.warnings) is manual


@pytest.mark.asyncio
async def test_q580_unreadable_nfo_leaves_no_import_summary(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """(fork, Q580) 点名导入读不出: 任务成功、警告写明, 不出导入汇总 (没有任何字段来自旧 NFO)."""
    media_id = await _media(repo, tmp_path, with_nfo=False)
    (tmp_path / "ABC-123" / "ABC-123.nfo").write_text("not xml", encoding="utf-8")
    handler = _handler(repo, resource_store, OnlineCrawler(), auto_on_scrape=False)

    result = await handler.handle(_payload(media_id).model_copy(update={"legacy_nfo": True}))

    assert result.success is True and result.result is not None
    assert result.result.legacy_nfo is None
    assert any("旧 NFO 读不出" in w for w in result.result.warnings)
