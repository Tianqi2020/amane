"""同号有兄弟条目 (两部不同的片) 时的刮削: 条目挑选、hint、站点结果过滤、旧 NFO 兜底."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from amane.config import HotSettings, ScrapingConfig
from amane.crawlers.models import MediaMetadata, SearchHint, SearchQuery
from amane.crawlers.sites.local_nfo import LocalNfoCrawler
from amane.db.models import Metadata
from amane.enums import Language, MetadataField, SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "ABC-123"


class FilmSite:
    """每次返回同一部片; 记下收到的查询."""

    name = SiteName.JAVDB

    def __init__(self, year: int, title: str, actor: str = "甲") -> None:
        self._data = {"number": NUMBER, "title": title, "release": f"{year}-05-05", "actors": [actor]}
        self.queries: list[SearchQuery] = []

    async def fetch(self, query: SearchQuery, options: Any = None) -> MediaMetadata | None:
        self.queries.append(query)
        return MediaMetadata.model_validate(self._data)


class Factory:
    def __init__(self, crawlers: dict[str, Any]) -> None:
        self._crawlers = crawlers

    async def get_crawlers(self, names: Any) -> dict[str, Any]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


def _handler(
    repo: Repository, store: ResourceStore, site: FilmSite, *, title_language: Language | None = None
) -> ScrapeHandler:
    config = HotSettings(scraping=ScrapingConfig(content_routes={ContentType.CENSORED: [SiteName.JAVDB]}))
    if title_language is not None:
        config.scraping.field_language = {MetadataField.TITLE: title_language}
    factory = Factory({"javdb": site, "local_nfo": LocalNfoCrawler(MagicMock())})
    return ScrapeHandler(repo=repo, factory=factory, resource_store=store, pipeline_config=config)


async def _video(repo: Repository, tmp_path: Path, name: str, year: int | None, *, meta_id: int | None = None) -> int:
    video = tmp_path / "lib" / name / f"{NUMBER}.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"v")
    if year is not None:
        video.with_suffix(".nfo").write_text(
            f"<movie><title>旧 NFO {year}</title><premiered>{year}-01-01</premiered>"
            "<actor><name>甲</name></actor></movie>",
            encoding="utf-8",
        )
    media = await repo.create_media_file(1, path=str(video), number=NUMBER, metadata_id=meta_id)
    assert media.id is not None
    return media.id


async def _siblings(repo: Repository) -> tuple[Metadata, Metadata]:
    main = await repo.upsert_metadata(NUMBER, title="主条目", release="2015-01-01")
    other = await repo.upsert_metadata(NUMBER, variant="2009", title="拆出的条目")
    return main, other


def _payload(media_id: int | None = None, **kwargs: Any) -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=media_id, **kwargs)


@pytest.mark.asyncio(loop_scope="function")
async def test_without_siblings_no_hint(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    site = FilmSite(2015, "唯一的片")
    media_id = await _video(repo, tmp_path, "a", 2009)
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert result.success
    assert [q.hint for q in site.queries] == [None]
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == [""]


@pytest.mark.asyncio(loop_scope="function")
async def test_bound_sibling_is_scraped_with_hint(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    _main, other = await _siblings(repo)
    media_id = await _video(repo, tmp_path, "a", 2009, meta_id=other.id)
    site = FilmSite(2009, "2009 年的片")
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert result.success
    hint = site.queries[0].hint
    assert hint == SearchHint(year=2009, actors=("甲",), title="旧 NFO 2009")
    # 写在文件绑定的条目上, 主条目不动.
    assert (await repo.get_metadata_by_number(NUMBER, "2009")).title == "2009 年的片"  # type: ignore[union-attr]
    assert (await repo.get_metadata_by_number(NUMBER)).title == "主条目"  # type: ignore[union-attr]
    media = await repo.get_media_file(media_id)
    assert media is not None and media.metadata_id == other.id


@pytest.mark.asyncio(loop_scope="function")
async def test_wrong_film_dropped_and_falls_back_to_legacy_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """站点给的是另一部片 (年份不符): 当作没找到, 改用文件旁的旧 NFO, 不报失败."""
    _main, other = await _siblings(repo)
    media_id = await _video(repo, tmp_path, "a", 2009, meta_id=other.id)
    site = FilmSite(2015, "另一部片")
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert result.success, result.error
    saved = await repo.get_metadata_by_number(NUMBER, "2009")
    assert saved is not None and saved.title == "旧 NFO 2009"
    assert set(saved.raw) == {"local_nfo"}
    assert (await repo.get_metadata_by_number(NUMBER)).title == "主条目"  # type: ignore[union-attr]


@pytest.mark.asyncio(loop_scope="function")
async def test_no_site_result_and_no_nfo_still_fails(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    _main, other = await _siblings(repo)
    media_id = await _video(repo, tmp_path, "a", None, meta_id=other.id)
    site = FilmSite(2015, "另一部片")
    # 没有旧 NFO 时 hint 只剩 variant 年份, 站点结果照样被丢, 兜底也无法读取 NFO.
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert not result.success


@pytest.mark.asyncio(loop_scope="function")
async def test_unbound_file_binds_sibling_by_nfo_year(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    _main, other = await _siblings(repo)
    media_id = await _video(repo, tmp_path, "a", 2009)
    result = await _handler(repo, resource_store, FilmSite(2009, "2009 年的片")).handle(_payload(media_id))
    assert result.success
    media = await repo.get_media_file(media_id)
    assert media is not None and media.metadata_id == other.id


@pytest.mark.asyncio(loop_scope="function")
async def test_unbound_file_without_matching_year_goes_to_main(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    main, _other = await _siblings(repo)
    handler = _handler(repo, resource_store, FilmSite(2015, "主条目的片"))
    for name, year in (("a", None), ("b", 1999)):
        media_id = await _video(repo, tmp_path, name, year)
        await handler.handle(_payload(media_id))
        media = await repo.get_media_file(media_id)
        assert media is not None and media.metadata_id == main.id


@pytest.mark.asyncio(loop_scope="function")
async def test_metadata_level_rescrape_uses_payload_variant(repo: Repository, resource_store: ResourceStore) -> None:
    """没有文件的按条目重刮: 载荷里的 variant 指明刮哪一个, hint 取自条目的年份."""
    _main, _other = await _siblings(repo)
    site = FilmSite(2009, "重刮出的 2009 年的片")
    result = await _handler(repo, resource_store, site).handle(_payload(variant="2009"))
    assert result.success
    assert site.queries[0].hint == SearchHint(year=2009, title="拆出的条目")
    assert (await repo.get_metadata_by_number(NUMBER, "2009")).title == "重刮出的 2009 年的片"  # type: ignore[union-attr]
    assert (await repo.get_metadata_by_number(NUMBER)).title == "主条目"  # type: ignore[union-attr]


def test_variant_not_serialized_when_empty() -> None:
    assert "variant" not in _payload().model_dump(mode="json")
    assert _payload(variant="2").model_dump(mode="json")["variant"] == "2"


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_lock_released_on_scraped_sibling_only(repo: Repository, resource_store: ResourceStore) -> None:
    """刮兄弟条目时只解它自己的过时锁 (旧译文标题), 主条目的锁不动."""
    zh_title = "这是测试作品的标题"
    main, other = await _siblings(repo)
    for meta in (main, other):
        assert meta.id is not None
        await repo.upsert_metadata(NUMBER, variant=meta.variant, title=zh_title)
        await repo.set_metadata_locks(meta.id, [MetadataField.TITLE])
    handler = _handler(repo, resource_store, FilmSite(2009, "二〇〇九年のテスト作品"), title_language=Language.JP)
    result = await handler.handle(_payload(variant="2009"))
    assert result.success, result.error
    sibling = await repo.get_metadata_by_number(NUMBER, "2009")
    assert sibling is not None and sibling.title == "二〇〇九年のテスト作品"
    kept = await repo.get_metadata_by_number(NUMBER)
    assert kept is not None and kept.title == zh_title and str(MetadataField.TITLE) in kept.locked_fields


@pytest.mark.asyncio(loop_scope="function")
async def test_main_rescrape_without_file_uses_own_hint(repo: Repository, resource_store: ResourceStore) -> None:
    """没有文件的按条目重刮主条目 (variant 为空): 也用主条目自己的年份作 hint, 站点给另一部片时不写进主条目."""
    await _siblings(repo)
    site = FilmSite(2009, "2009 年的片")
    result = await _handler(repo, resource_store, site).handle(_payload())
    assert not result.success
    assert site.queries[0].hint == SearchHint(year=2015, title="主条目")
    main = await repo.get_metadata_by_number(NUMBER)
    assert main is not None and main.title == "主条目"
    other = await repo.get_metadata_by_number(NUMBER, "2009")
    assert other is not None and other.title == "拆出的条目"


@pytest.mark.asyncio(loop_scope="function")
async def test_ambiguous_without_hint_uses_legacy_nfo_only(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """同号有兄弟条目、条目没有任何可比信息 (variant 是序号, 无 NFO 年份): 不采用站点结果, 只用旧 NFO."""
    await repo.upsert_metadata(NUMBER)
    other = await repo.upsert_metadata(NUMBER, variant="2")
    media_id = await _video(repo, tmp_path, "a", None, meta_id=other.id)
    video = Path((await repo.get_media_file(media_id)).path)  # type: ignore[union-attr]
    video.with_suffix(".nfo").write_text("<movie><title>只有标题的 NFO</title></movie>", encoding="utf-8")
    site = FilmSite(2015, "主条目那部片")
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert site.queries == []
    saved = await repo.get_metadata_by_number(NUMBER, "2")
    assert result.success and saved is not None and saved.title == "只有标题的 NFO"
    assert set(saved.raw) == {"local_nfo"}


@pytest.mark.asyncio(loop_scope="function")
async def test_ambiguous_without_nfo_fails_asking_for_year(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    await repo.upsert_metadata(NUMBER)
    other = await repo.upsert_metadata(NUMBER, variant="2")
    media_id = await _video(repo, tmp_path, "a", None, meta_id=other.id)
    site = FilmSite(2015, "主条目那部片")
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert not result.success and result.error is not None and "年份" in result.error
    assert site.queries == []
    saved = await repo.get_metadata_by_number(NUMBER, "2")
    assert saved is not None and saved.title is None


@pytest.mark.asyncio(loop_scope="function")
async def test_new_file_goes_to_only_remaining_sibling(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """主条目已被删或合并掉, 同号只剩一个非主条目: 新文件归到它, 不新建主条目."""
    other = await repo.upsert_metadata(NUMBER, variant="2009", title="拆出的条目")
    media_id = await _video(repo, tmp_path, "a", None)
    result = await _handler(repo, resource_store, FilmSite(2009, "2009 年的片")).handle(_payload(media_id))
    assert result.success, result.error
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == ["2009"]
    media = await repo.get_media_file(media_id)
    assert media is not None and media.metadata_id == other.id


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_named_variant_fails_without_creating(repo: Repository, resource_store: ResourceStore) -> None:
    await repo.upsert_metadata(NUMBER, title="主条目")
    site = FilmSite(2009, "2009 年的片")
    result = await _handler(repo, resource_store, site).handle(_payload(variant="2009"))
    assert not result.success and result.error is not None and "2009" in result.error
    assert site.queries == []
    assert [m.variant for m in await repo.list_metadata_by_number(NUMBER)] == [""]
