"""刮削写库前解开确认过时的锁: 旧译文留下的中文标题、旧导入留下的配信日; 以及取自旧 NFO 的标题照常翻译."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig
from amane.crawlers.models import MediaMetadata
from amane.db.models import Metadata
from amane.db.repo_types import WriteMode
from amane.enums import Language, MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


async def legacy_lock(repo: Repository, metadata_id: int, *fields: str, sources: dict[str, str] | None = None) -> None:
    """模拟升级前旧版本导入留下的锁: 直接写锁集合与来源, 不留用户记录 (``user_locked_fields`` 为空)."""
    async with repo._session() as session:
        row = await session.get(Metadata, metadata_id)
        assert row is not None
        row.locked_fields = sorted({*row.locked_fields, *fields})
        row.user_locked_fields = [f for f in row.user_locked_fields if f in row.locked_fields]
        if sources:
            row.field_sources = {**(row.field_sources or {}), **sources}
        await session.commit()


F = MetadataField
JA_TITLE = "テスト作品の題名"
ZH_TITLE = "这是测试作品的标题"

NFO = f"""<movie><num>ABC-123</num><title>{JA_TITLE}</title><premiered>2021-07-22</premiered></movie>"""


class Online:
    def __init__(
        self, release: str = "2021-07-22", physical: str | None = "2021-07-22", digital: str | None = "2021-07-13"
    ):
        self.fields = {"release": release, "release_physical": physical, "release_digital": digital}

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate({"number": "ABC-123", "title": JA_TITLE, **self.fields})


class Factory:
    def __init__(self, crawler: object) -> None:
        self._crawler = crawler

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {"javdb": self._crawler}


class ChineseTranslator:
    def __init__(self) -> None:
        self.calls: list[tuple[str, MetadataField]] = []

    async def translate(self, text, target, field, *, use_cache=True, glossary=()):
        self.calls.append((text, field))
        return ZH_TITLE


class CachedOutputs:
    """只认一条标题译文的翻译器替身: 实现 ``is_cached_output``."""

    def __init__(self, outputs: set[str]) -> None:
        self.outputs = outputs

    async def translate(self, text, target, field, *, use_cache=True, glossary=()):
        return None

    async def is_cached_output(self, text: str, field: MetadataField) -> bool:
        return field is F.TITLE and text in self.outputs


def _config(*, title_language: Language, translate: bool = False) -> HotSettings:
    config = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=True))
    config.scraping.field_language = {F.TITLE: title_language}
    config.llm.translate_fields = [F.TITLE] if translate else []
    return config


async def _media(repo: Repository, tmp_path: Path, *, with_nfo: bool) -> int:
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    if with_nfo:
        (video.parent / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    return media.id


async def _stored(
    repo: Repository, *, title: str, release: str, locked: list[MetadataField], legacy: bool = False
) -> int:
    """``legacy`` 为真: 锁是旧版本导入留下的 (没有用户记录); 否则是用户在界面上点的."""
    meta = await repo.upsert_metadata("ABC-123", title=title, release=release)
    assert meta.id is not None
    if legacy:
        await legacy_lock(repo, meta.id, *map(str, locked))
    else:
        await repo.set_metadata_locks(meta.id, locked)
    return meta.id


def _payload(media_id: int) -> ScrapePayload:
    return ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, media_file_id=media_id)


def _handler(
    repo: Repository, store: ResourceStore, config: HotSettings, online: Online, translator=None, adjudicator=None
) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=Factory(online),
        resource_store=store,
        pipeline_config=config,
        translator=translator,
        adjudicator=adjudicator,
    )


@pytest.mark.asyncio
async def test_locked_translated_title_is_replaced_by_japanese(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    await _stored(repo, title=ZH_TITLE, release="2021-07-13", locked=[F.TITLE], legacy=True)
    media_id = await _media(repo, tmp_path, with_nfo=False)

    result = await _handler(repo, resource_store, _config(title_language=Language.JP), Online()).handle(
        _payload(media_id)
    )

    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.title == JA_TITLE


@pytest.mark.asyncio
async def test_user_locked_translated_looking_title_is_never_replaced(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """用户在界面上锁了一个中文标题 (与旧译文长得一样): 没有旧导入的证据, 刮削不解锁、不换值, 用户记录也还在."""
    meta_id = await _stored(repo, title=ZH_TITLE, release="2021-07-13", locked=[F.TITLE])
    media_id = await _media(repo, tmp_path, with_nfo=False)

    await _handler(repo, resource_store, _config(title_language=Language.JP), Online()).handle(_payload(media_id))

    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.title == ZH_TITLE
    assert F.TITLE in meta.locked_fields and "title" in meta.user_locked_fields


@pytest.mark.asyncio
async def test_locked_title_kept_when_target_is_chinese(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    await _stored(repo, title=ZH_TITLE, release="2021-07-13", locked=[F.TITLE])
    media_id = await _media(repo, tmp_path, with_nfo=False)

    await _handler(repo, resource_store, _config(title_language=Language.ZH_CN), Online()).handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == ZH_TITLE and F.TITLE in meta.locked_fields


@pytest.mark.asyncio
async def test_locked_japanese_title_edited_by_user_stays(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    await _stored(repo, title="手で直した日本語の題名", release="2021-07-13", locked=[F.TITLE])
    media_id = await _media(repo, tmp_path, with_nfo=False)

    await _handler(repo, resource_store, _config(title_language=Language.JP), Online()).handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == "手で直した日本語の題名"


@pytest.mark.asyncio
async def test_locked_digital_release_replaced_by_physical_on_legacy_import(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    await _stored(repo, title=JA_TITLE, release="2021-07-13", locked=[F.RELEASE], legacy=True)
    media_id = await _media(repo, tmp_path, with_nfo=True)

    await _handler(repo, resource_store, _config(title_language=Language.JP), Online()).handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert (meta.release, meta.release_physical, meta.release_digital) == ("2021-07-22", "2021-07-22", "2021-07-13")


@pytest.mark.asyncio
async def test_locked_release_kept_without_legacy_import(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    await _stored(repo, title=JA_TITLE, release="2021-07-13", locked=[F.RELEASE])
    media_id = await _media(repo, tmp_path, with_nfo=False)

    await _handler(repo, resource_store, _config(title_language=Language.JP), Online()).handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.release == "2021-07-13" and F.RELEASE in meta.locked_fields


@pytest.mark.asyncio
async def test_locked_release_with_other_date_stays(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """库里的日期不是网上的配信日 (用户改过): 不碰."""
    await _stored(repo, title=JA_TITLE, release="2020-01-01", locked=[F.RELEASE])
    media_id = await _media(repo, tmp_path, with_nfo=True)

    await _handler(repo, resource_store, _config(title_language=Language.JP), Online()).handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.release == "2020-01-01"


@pytest.mark.asyncio
async def test_online_title_wins_over_a_different_legacy_nfo_title(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """网上标题与旧 NFO 写法有差别时取网上的 (旧 NFO 不是可信来源, 2026-12-19); 旧 NFO 的标题不送翻译."""
    nfo_title = JA_TITLE + "（完全版）"
    video = tmp_path / "ABC-123" / "ABC-123.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    (video.parent / "ABC-123.nfo").write_text(
        f"<movie><num>ABC-123</num><title>{nfo_title}</title><premiered>2021-07-22</premiered></movie>",
        encoding="utf-8",
    )
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    translator = ChineseTranslator()
    handler = _handler(
        repo,
        resource_store,
        _config(title_language=Language.ZH_CN, translate=True),
        Online(),
        translator=translator,
    )

    await handler.handle(_payload(media.id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.field_sources.get("title") == "javdb"
    assert meta.title != nfo_title
    assert (nfo_title, F.TITLE) not in translator.calls


@pytest.mark.asyncio
async def test_title_from_legacy_nfo_is_translated_like_any_title(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """网上完全没有标题时才兜底用旧 NFO 的标题; 它和别的标题一样按普通标题翻译 (「旧 NFO 标题不翻译」的前提已不存在)."""
    from amane.aggregate.models import AggregatedMetadata

    config = _config(title_language=Language.ZH_CN, translate=True)
    meta = AggregatedMetadata(number="ABC-123", title=JA_TITLE, field_sources={"title": "local_nfo"})
    translator = ChineseTranslator()
    await _handler(repo, resource_store, config, Online(), translator=translator)._translate_metadata(
        meta, config.scraping.field_language, True, translator=translator, hot=config
    )
    assert (JA_TITLE, F.TITLE) in translator.calls and meta.title == ZH_TITLE


@pytest.mark.asyncio
async def test_locked_pure_kanji_japanese_title_stays(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """用户手改的纯汉字日文标题 (无假名): 不像中文、也不是缓存里的译文, 不解锁."""
    await _stored(repo, title="東京の夜景", release="2021-07-13", locked=[F.TITLE])
    media_id = await _media(repo, tmp_path, with_nfo=False)

    await _handler(repo, resource_store, _config(title_language=Language.JP), Online()).handle(_payload(media_id))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == "東京の夜景" and F.TITLE in meta.locked_fields


@pytest.mark.asyncio
async def test_locked_title_equal_to_cached_translation_is_released(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """库里的标题恰是翻译缓存里的一条标题译文 (即便是纯汉字): 认作旧译文, 解锁."""
    await _stored(repo, title="東京の夜景", release="2021-07-13", locked=[F.TITLE], legacy=True)
    media_id = await _media(repo, tmp_path, with_nfo=False)
    translator = CachedOutputs({"東京の夜景"})

    await _handler(repo, resource_store, _config(title_language=Language.JP), Online(), translator=translator).handle(
        _payload(media_id)
    )

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == JA_TITLE


@pytest.mark.asyncio
async def test_locked_chinese_title_written_by_hand_stays(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """来源记为手动写入的标题: 即便只有中文写法也是用户定的, 不当旧译文解锁."""
    meta = await repo.upsert_metadata("ABC-123", title="手写的中文标题", release="2021-07-13")
    assert meta.id is not None
    await repo.set_metadata_locks(meta.id, [F.TITLE])
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title="手写的中文标题")
    media_id = await _media(repo, tmp_path, with_nfo=False)

    await _handler(repo, resource_store, _config(title_language=Language.JP), Online()).handle(_payload(media_id))

    after = await repo.get_metadata_by_number("ABC-123")
    assert after is not None and after.title == "手写的中文标题" and F.TITLE in after.locked_fields
