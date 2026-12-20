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
    # (fork) 同号没有兄弟条目时没有线索: 旧 NFO 不是线索 (用户 12-19 定), 它的年份 / 演员 / 标题不进查询.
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
    # 线索只来自条目自己 (variant 年份与已有值), 文件旁旧 NFO 的演员 / 标题不进线索.
    assert hint == SearchHint(year=2009, title="拆出的条目")
    # 写在文件绑定的条目上, 主条目不动.
    assert (await repo.get_metadata_by_number(NUMBER, "2009")).title == "2009 年的片"  # type: ignore[union-attr]
    assert (await repo.get_metadata_by_number(NUMBER)).title == "主条目"  # type: ignore[union-attr]
    media = await repo.get_media_file(media_id)
    assert media is not None and media.metadata_id == other.id


@pytest.mark.asyncio(loop_scope="function")
async def test_wrong_film_dropped_and_falls_back_to_legacy_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """站点给的是另一部片 (年份不符): 当作没找到, 读文件旁的旧 NFO, 不报失败; 条目已有的值保持不动 (旧 NFO 不是可信来源, 不覆盖库里现值)."""
    _main, other = await _siblings(repo)
    media_id = await _video(repo, tmp_path, "a", 2009, meta_id=other.id)
    site = FilmSite(2015, "另一部片")
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert result.success, result.error
    saved = await repo.get_metadata_by_number(NUMBER, "2009")
    assert saved is not None and saved.title == "拆出的条目"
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
async def test_unbound_file_binds_sibling_by_path_year_not_nfo_year(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """按文件名 / 目录名里的年份归入兄弟条目; 旁边旧 NFO 的年份不算 (用户 12-19 定)."""
    main, other = await _siblings(repo)
    nfo_only = await _video(repo, tmp_path, "nfo-only", 2009)  # 只有 NFO 年份 (路径里没有)
    await _handler(repo, resource_store, FilmSite(2015, "主条目的片")).handle(_payload(nfo_only))
    media = await repo.get_media_file(nfo_only)
    assert media is not None and media.metadata_id == main.id
    media_id = await _video(repo, tmp_path, "a (2009)", None)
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
        await repo.set_metadata_locks(meta.id, [MetadataField.TITLE], by_user=False)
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
async def test_ambiguous_without_hint_does_not_fall_back_to_legacy_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """同号有兄弟条目、条目没有任何可比信息: 网上有候选只是分不出哪部, 不算「网上完全没有值」, 不整份用旧 NFO;
    不请求站点、不写新取值, 进身份冲突审核写明原因."""
    from amane.db.models import IdentityReviewStatus

    await repo.upsert_metadata(NUMBER)
    other = await repo.upsert_metadata(NUMBER, variant="2")
    media_id = await _video(repo, tmp_path, "a", None, meta_id=other.id)
    video = Path((await repo.get_media_file(media_id)).path)  # type: ignore[union-attr]
    video.with_suffix(".nfo").write_text("<movie><title>只有标题的 NFO</title></movie>", encoding="utf-8")
    site = FilmSite(2015, "主条目那部片")
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert site.queries == []
    assert not result.success and result.error is not None and "身份冲突审核" in result.error
    saved = await repo.get_metadata_by_number(NUMBER, "2")
    assert saved is not None and saved.title is None and not saved.raw
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert "同一个番号有多部不同的片" in review.reason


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


async def _nfo_video(repo: Repository, tmp_path: Path, nfo_body: str, meta_id: int | None) -> int:
    video = tmp_path / "lib" / "nfo" / f"{NUMBER}.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"v")
    video.with_suffix(".nfo").write_text(f"<movie>{nfo_body}</movie>", encoding="utf-8")
    media = await repo.create_media_file(1, path=str(video), number=NUMBER, metadata_id=meta_id)
    assert media.id is not None
    return media.id


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_without_year_falls_back_to_entry_release_year(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """实测 E: 旧 NFO 只有片商时年份取条目已有发行年份, 站点给另一部片 (2009) 就不写进主条目."""
    main, _other = await _siblings(repo)
    media_id = await _nfo_video(repo, tmp_path, "<title>标题</title><studio>S1</studio>", main.id)
    site = FilmSite(2009, "2009 年的片")
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    hint = site.queries[0].hint
    assert hint is not None and hint.year == 2015 and hint.studio is None  # 旧 NFO 的片商不进线索
    saved = await repo.get_metadata_by_number(NUMBER)
    assert saved is not None and saved.title == "主条目"  # 站点结果被丢; 旧 NFO 不覆盖库里现值
    assert set(saved.raw) == {"local_nfo"}
    assert result.success
    assert (await repo.get_metadata_by_number(NUMBER, "2009")).title == "拆出的条目"  # type: ignore[union-attr]


@pytest.mark.asyncio(loop_scope="function")
async def test_year_variant_beats_nfo_year(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    """variant 是用户填的年份, 旧 NFO 年份不同时以 variant 为准."""
    _main, other = await _siblings(repo)
    media_id = await _nfo_video(repo, tmp_path, "<premiered>2012-01-01</premiered>", other.id)
    site = FilmSite(2009, "2009 年的片")
    await _handler(repo, resource_store, site).handle(_payload(media_id))
    hint = site.queries[0].hint
    assert hint is not None and hint.year == 2009


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("nfo", ["<studio>S1</studio>", "<actor><name>Yua Mikami</name></actor>"])
async def test_no_year_and_no_cjk_actor_is_ambiguous(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, nfo: str
) -> None:
    """条目也没有年份, NFO 只有片商或只有罗马音演员: 区分不了, 不采用站点结果, 也不用旧 NFO 顶替, 进身份冲突审核."""
    await repo.upsert_metadata(NUMBER)
    other = await repo.upsert_metadata(NUMBER, variant="2")
    media_id = await _nfo_video(repo, tmp_path, f"<title>只有 NFO</title>{nfo}", other.id)
    site = FilmSite(2015, "主条目那部片")
    result = await _handler(repo, resource_store, site).handle(_payload(media_id))
    assert site.queries == []
    saved = await repo.get_metadata_by_number(NUMBER, "2")
    assert not result.success and saved is not None and saved.title is None


@pytest.mark.asyncio(loop_scope="function")
async def test_ambiguous_scrape_replaces_old_review_with_the_ambiguity_reason(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """区分不了时没有核对任何站点, 已有的待审不会被清成「没被查询」: 仍是待审, 原因改写成同号分不出哪一部."""
    from amane.db.models import IdentityReviewStatus, IdentityVerdict
    from amane.handlers.identity import _SOURCE_CONFLICT

    await repo.upsert_metadata(NUMBER)
    other = await repo.upsert_metadata(NUMBER, variant="2")
    assert other.id is not None
    media_id = await _nfo_video(repo, tmp_path, "<title>只有 NFO</title>", other.id)
    await repo.hold_identity(
        media_id,
        other.id,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="网上来源之间认成了不同的片, 没有足够把握判断哪边对",
        file_duration=None,
        difference_reasons=[_SOURCE_CONFLICT],
        differences=[{"site": "javdb", "field": "title"}],
    )
    result = await _handler(repo, resource_store, FilmSite(2015, "主条目那部片")).handle(_payload(media_id))
    assert not result.success
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert "同一个番号有多部不同的片" in review.reason
    # 原有的站级待审保留 (javdb 的差异行与理由), 同号未定的结论只是追加
    assert {"site": "javdb", "field": "title"} in review.differences
    assert any(row.get("site") == "same_number" or "same_number" in str(row) for row in review.differences)
    assert _SOURCE_CONFLICT in review.difference_reasons
    assert "网上来源之间认成了不同的片" in review.reason


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_sibling_with_unresolved_review_is_not_an_attach_target(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """没绑任何文件的兄弟条目、同号还有未结的重复审核: 新文件不自动归进去 (拆分要用户确认), 归主条目."""
    main, other = await _siblings(repo)
    assert main.id is not None
    held_id = await _video(repo, tmp_path, "held", None, meta_id=main.id)
    old_id = await _video(repo, tmp_path, "old", None, meta_id=main.id)
    held, old = await repo.get_media_file(held_id), await repo.get_media_file(old_id)
    assert held is not None and old is not None
    await repo.hold_duplicate(held_id, old_id, main.id, held.path, old.path)
    media_id = await _video(repo, tmp_path, "new", 2009)
    result = await _handler(repo, resource_store, FilmSite(2015, "主条目的片")).handle(_payload(media_id))
    assert result.success, result.error
    media = await repo.get_media_file(media_id)
    assert media is not None and media.metadata_id == main.id
    assert other.id is not None


def test_build_hint_skips_values_that_came_from_the_legacy_nfo() -> None:
    """兄弟条目的线索只取网上来源的已有值: 来源是旧 NFO 的片商 / 年份 / 演员 / 标题不当线索."""
    from amane.db.models import Metadata
    from amane.handlers.scrape import ScrapeHandler

    chosen = Metadata(
        number=NUMBER,
        title="旧 NFO 的标题",
        studio="旧片商",
        release="2011-01-01",
        field_sources={"title": "local_nfo", "studio": "local_nfo", "release": "local_nfo", "publisher": "dmm"},
        publisher="网上厂牌",
    )
    hint = ScrapeHandler._build_hint(chosen, "")
    assert hint is not None
    assert hint.year is None and hint.studio is None and hint.title is None
    assert hint.publisher == "网上厂牌"
