"""来源顺序: 旧 NFO 冲突按顺序定值 (不问大模型)、标题与简介的首选来源、打码还原不了时换来源."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.config.manager import UnmaskConfig
from amane.crawlers.models import MediaMetadata
from amane.enums import MetadataField, SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.llm.adjudicator import Adjudication, Choice, IdentityQuestion, IdentityRuling, Ruling, SameFilm
from amane.parsing import ContentType

if TYPE_CHECKING:
    from pathlib import Path

    from amane.aggregate.reconcile import FieldComparison
    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField
DMM, JAVDB, OFFICIAL, NFO_SITE = str(SiteName.DMM), str(SiteName.JAVDB), str(SiteName.OFFICIAL), str(SiteName.LOCAL_NFO)

NFO = """<?xml version="1.0" encoding="UTF-8"?>
<movie>
  <num>ABC-123</num>
  <title>ABC-123 中文标题</title>
  <plot>旧简介</plot>
  <studio>旧片商</studio>
  <actor><name>演员甲</name></actor>
</movie>
"""


class _Crawler:
    def __init__(self, **fields: object) -> None:
        self._fields = {"number": "ABC-123", **fields}

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(self._fields)


class _Factory:
    def __init__(self, crawlers: Mapping[str, object]) -> None:
        self._crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {name: crawler for name, crawler in self._crawlers.items() if name in set(names)}


class _Adjudicator:
    def __init__(self) -> None:
        self.calls: list[list[MetadataField]] = []
        self.identity_calls: list[list[MetadataField]] = []

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        self.calls.append([c.field for c in conflicts])
        return {c.field: Ruling(choice=Choice.NFO, confidence=0.95, reason="译文") for c in conflicts}

    async def adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication:
        self.identity_calls.append([c.field for c in conflicts])
        rulings = {c.field: Ruling(choice=Choice.NFO, confidence=0.95, reason="译文") for c in conflicts}
        return Adjudication(
            rulings=rulings, identity=IdentityRuling(same_film=SameFilm.NO, confidence=0.95, reason="x")
        )


def _handler(
    repo: Repository,
    resource_store: ResourceStore,
    crawlers: Mapping[str, object],
    *,
    adjudicator: _Adjudicator | None = None,
    routes: list[str] | None = None,
    anchors: dict[ContentType, list[str]] | None = None,
    preferred_fields: list[MetadataField] | None = None,
    unmask: bool = True,
    minor_words: bool = True,
) -> ScrapeHandler:
    scraping: dict[str, object] = {}
    if routes is not None:
        scraping["content_routes"] = {"censored": routes}
    if anchors is not None:
        scraping["preferred_sites"] = anchors
    if preferred_fields is not None:
        scraping["preferred_fields"] = preferred_fields
    hot = HotSettings(
        scraping=ScrapingConfig.model_validate(scraping),
        nfo_import=NfoImportConfig(),
        unmask=UnmaskConfig(enabled=unmask).model_copy(
            update={"minor_words": minor_words}
        ),  # 设置层已恒为开, 测试直接改字段造「还原不了」,
    )
    return ScrapeHandler(
        repo=repo,
        factory=_Factory(crawlers),
        resource_store=resource_store,
        pipeline_config=hot,
        adjudicator=adjudicator,
    )


async def _media(repo: Repository, tmp_path: Path, nfo: str | None = NFO) -> int:
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    if nfo is not None:
        (video.parent / "ABC-123.nfo").write_text(nfo, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    return media.id


def _payload(media_id: int | None, *, legacy: bool = True) -> ScrapePayload:
    return ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, media_file_id=media_id, legacy_nfo=legacy)


_MASKED = "女子●生とJ●"
_CLEAN = "女子高生とJK"

_ONLINE = {"title": "日本語タイトル", "plot": "日本語のあらすじ", "studio": "新片商", "actors": ["演员甲"]}


# --- 解锁 ---


@pytest.mark.asyncio
async def test_upsert_releases_locks_in_the_same_write(repo: Repository) -> None:
    """解锁随写值在同一个事务里完成: 写进了新值锁就解开了; 没有 release_locks 时锁照旧挡住写入."""
    meta = await repo.upsert_metadata("ABC-123", title="旧")
    assert meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TITLE}, by_user=False)  # 旧导入锁 (没有用户记录)

    kept = await repo.upsert_metadata("ABC-123", title="新")
    released = await repo.upsert_metadata("ABC-123", title="新", release_locks={F.TITLE: ("旧", None)})

    assert kept.title == "旧" and "title" in kept.locked_fields
    assert released.title == "新" and "title" not in released.locked_fields


# --- 导入旧 NFO 时打码换来源 ---

_NFO_CLEAN = "女子校生とJK"
_NFO_JP = NFO.replace("<title>ABC-123 中文标题</title>", f"<title>{_NFO_CLEAN}</title>")


@pytest.mark.asyncio
async def test_swap_skips_locked_fields_without_warning(repo: Repository, resource_store: ResourceStore) -> None:
    """锁定字段库值不变, 不换来源也不记「改用」提示."""
    first = _handler(repo, resource_store, {DMM: _Crawler(title=_CLEAN)}, routes=[DMM, JAVDB])
    await first.handle(_payload(None, legacy=False))
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TITLE})
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title="まったく違う書き方のタイトルです")}
    handler = _handler(repo, resource_store, crawlers, routes=[DMM, JAVDB])

    result = await handler.handle(_payload(None, legacy=False))

    assert result.result is not None and not [w for w in result.result.warnings if "打码还原不了" in w]
    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None and after.title == _CLEAN


# --- 标题与简介的首选来源 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("anchors", "dmm", "title", "source"),
    [
        # 首选来源有值: 排在官网之前.
        ({ContentType.CENSORED: [DMM]}, {"title": "DMM 标题", "plot": "DMM 简介"}, "DMM 标题", DMM),
        # 没有设置首选来源: 按路由顺序 (官网在前).
        ({ContentType.CENSORED: []}, {"title": "DMM 标题", "plot": "DMM 简介"}, "官网标题", OFFICIAL),
        # 首选来源标题为空: 往后取官网.
        ({ContentType.CENSORED: [DMM]}, {"title": "", "plot": ""}, "官网标题", OFFICIAL),
        # 首选来源的标题是乱码: 往后取官网.
        ({ContentType.CENSORED: [DMM]}, {"title": "タイトル�", "plot": "DMM 简介"}, "官网标题", OFFICIAL),
    ],
)
async def test_text_anchor_prefers_configured_site(
    repo: Repository,
    resource_store: ResourceStore,
    anchors: dict[ContentType, list[str]],
    dmm: dict[str, str],
    title: str,
    source: str,
) -> None:
    crawlers = {OFFICIAL: _Crawler(title="官网标题", plot="官网简介"), DMM: _Crawler(**dmm)}
    handler = _handler(repo, resource_store, crawlers, routes=[OFFICIAL, DMM], anchors=anchors)

    result = await handler.handle(_payload(None, legacy=False))

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.title == title
    assert meta.field_sources["title"] == source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "studio", "title"),
    [
        # 只列片商: 片商取 DMM, 标题仍按路由顺序取官网.
        ([F.STUDIO], "DMM 片商", "官网标题"),
        ([F.TITLE], "官网片商", "DMM 标题"),
        ([], "官网片商", "官网标题"),
    ],
)
async def test_preferred_fields_limit_where_anchor_applies(
    repo: Repository, resource_store: ResourceStore, fields: list[MetadataField], studio: str, title: str
) -> None:
    crawlers = {
        OFFICIAL: _Crawler(title="官网标题", studio="官网片商"),
        DMM: _Crawler(title="DMM 标题", studio="DMM 片商"),
    }
    handler = _handler(
        repo,
        resource_store,
        crawlers,
        routes=[OFFICIAL, DMM],
        anchors={ContentType.CENSORED: [DMM]},
        preferred_fields=fields,
    )

    await handler.handle(_payload(None, legacy=False))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.studio, meta.title) == (studio, title)


@pytest.mark.asyncio
async def test_text_anchor_is_inert_outside_route(repo: Repository, resource_store: ResourceStore) -> None:
    crawlers = {OFFICIAL: _Crawler(title="官网标题"), DMM: _Crawler(title="DMM 标题")}
    handler = _handler(repo, resource_store, crawlers, routes=[OFFICIAL], anchors={ContentType.CENSORED: [DMM]})

    await handler.handle(_payload(None, legacy=False))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.field_sources["title"] == OFFICIAL


# --- 打码还原不了时换来源 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clean", "title", "source", "pending_records"),
    [
        # 后面的来源干净: 换过去, 不留待审记录.
        (_CLEAN, _CLEAN, JAVDB, 0),
        # 后面的来源也有打码: 原样保留, 进审核.
        ("別の書き方の女子●生タイトルです", _MASKED, DMM, 1),
        # 后面的来源是乱码: 不换.
        (_CLEAN + "�", _MASKED, DMM, 1),
    ],
)
async def test_masked_field_swaps_to_clean_source(
    repo: Repository, resource_store: ResourceStore, clean: str, title: str, source: str, pending_records: int
) -> None:
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title=clean)}
    handler = _handler(
        repo, resource_store, crawlers, routes=[DMM, JAVDB], anchors={ContentType.CENSORED: [DMM]}, minor_words=False
    )

    result = await handler.handle(_payload(None, legacy=False))

    assert result.success is True and result.result is not None
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert (meta.title, meta.field_sources["title"]) == (title, source)
    records = [r for r in await repo.list_unmask_records(meta.id) if r.field == F.TITLE]
    assert len(records) == pending_records
    swapped = [w for w in result.result.warnings if "打码还原不了" in w]
    assert bool(swapped) is (source == JAVDB)
    if swapped:
        assert DMM in swapped[0] and JAVDB in swapped[0]


@pytest.mark.asyncio
async def test_masked_field_not_swapped_when_unmask_disabled(repo: Repository, resource_store: ResourceStore) -> None:
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title=_CLEAN)}
    handler = _handler(repo, resource_store, crawlers, routes=[DMM, JAVDB], unmask=False)

    await handler.handle(_payload(None, legacy=False))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == _MASKED


@pytest.mark.asyncio
async def test_masked_field_restored_in_place_with_default_settings(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """默认设置 (含 minor_words) 下 ``女子●生`` 在原位还原, 来源不变, 不触发换来源."""
    crawlers = {DMM: _Crawler(title=_MASKED), JAVDB: _Crawler(title=_CLEAN)}
    handler = _handler(repo, resource_store, crawlers, routes=[DMM, JAVDB], anchors={ContentType.CENSORED: [DMM]})

    result = await handler.handle(_payload(None, legacy=False))

    assert result.success is True and result.result is not None
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == _CLEAN and meta.field_sources["title"] == DMM
    assert not [w for w in result.result.warnings if "打码还原不了" in w]
