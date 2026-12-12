"""刮削 / 整理成功后写入来历: 各步骤的指纹取自处理器持有的那份设置."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import pytest

from amane.build_info import code_version
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.db.models import MediaFileStatus
from amane.enums import Language, MetadataField, SiteName
from amane.handlers import LibraryTaskLocks, OrganizeHandler, OrganizePayload, ScrapeHandler, ScrapePayload
from amane.handlers.legacy_nfo import ImportOutcome
from amane.handlers.models import LegacyNfoSummary
from amane.media.pipeline import MaterializedImages
from amane.observability.provenance import ProvenanceStage, snapshots
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

S = ProvenanceStage


class _Crawler:
    name = SiteName.JAVDB

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "MIDV-123", "title": "Mock Title", "actors": ["Actor A"], "tags": ["Drama"], "studio": "S"}
        )


class _NoResultCrawler:
    name = SiteName.JAVDB

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        return None


class _Factory:
    def __init__(self, crawler: Any) -> None:
        self._crawler = crawler

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self._crawler for name in names if name == "javdb"}


class _Translator:
    async def translate(
        self,
        value: str,
        target: Language,
        field: MetadataField,
        *,
        use_cache: bool = True,
        glossary: Sequence[str] = (),
    ) -> str:
        return value

    async def is_cached_output(self, value: str) -> bool:
        return False


def _handler(
    repo: Repository, store: ResourceStore, config: HotSettings, *, crawler: Any = None, **kwargs: Any
) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=_Factory(crawler or _Crawler()),
        resource_store=store,
        pipeline_config=config,
        **kwargs,
    )


async def _scrape(
    handler: ScrapeHandler, repo: Repository, *, path: str = "/media/MIDV-123.mp4", **payload: Any
) -> int:
    media = await repo.create_media_file(library_id=1, path=path)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED, **payload)
    )
    assert result.success is True
    assert result.result is not None
    assert result.result.metadata_id is not None
    return result.result.metadata_id


async def _stages(repo: Repository, metadata_id: int) -> dict[str, dict[str, Any]]:
    row = await repo.get_provenance(metadata_id)
    assert row is not None
    return row.stages


@pytest.mark.asyncio(loop_scope="function")
async def test_plain_scrape_records_aggregate_only(repo: Repository, resource_store: ResourceStore) -> None:
    config = HotSettings()
    metadata_id = await _scrape(_handler(repo, resource_store, config), repo)

    row = await repo.get_provenance(metadata_id)
    assert row is not None
    assert set(row.stages) == {"aggregate"}
    assert row.stages["aggregate"]["fingerprint"] == snapshots(config)[S.AGGREGATE].fingerprint
    assert row.values["aggregate"] == snapshots(config)[S.AGGREGATE].values
    assert row.code_version == code_version()
    assert row.stages["aggregate"]["code_version"] == code_version()


@pytest.mark.asyncio(loop_scope="function")
async def test_translate_images_and_legacy_nfo_stages(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_materialize(posters: list[str], thumbs: list[str], trailers: list[str], *_: Any, **__: Any) -> Any:
        return MaterializedImages(poster_urls=posters, thumb_urls=thumbs, trailer_urls=trailers)

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", fake_materialize)

    async def fake_legacy(self: ScrapeHandler, *_: Any, **__: Any) -> tuple[LegacyNfoSummary, ImportOutcome]:
        return LegacyNfoSummary(nfo_path="x.nfo"), ImportOutcome()

    monkeypatch.setattr(ScrapeHandler, "_import_legacy_nfo", fake_legacy)

    config = HotSettings()
    handler = _handler(
        repo,
        resource_store,
        config,
        translator=_Translator(),  # type: ignore[arg-type]
        web_client=object(),  # type: ignore[arg-type]
    )
    metadata_id = await _scrape(handler, repo, legacy_nfo=True)

    stages = await _stages(repo, metadata_id)
    assert set(stages) == {"aggregate", "translate", "images", "legacy_nfo"}
    expected = snapshots(config)
    for stage in (S.AGGREGATE, S.TRANSLATE, S.IMAGES, S.LEGACY_NFO):
        assert stages[stage.value]["fingerprint"] == expected[stage].fingerprint


@pytest.mark.asyncio(loop_scope="function")
async def test_image_failure_does_not_record_images(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("download failed")

    monkeypatch.setattr("amane.handlers.scrape.materialize_images", boom)
    handler = _handler(repo, resource_store, HotSettings(), web_client=object())  # type: ignore[arg-type]
    assert set(await _stages(repo, await _scrape(handler, repo))) == {"aggregate"}


@pytest.mark.asyncio(loop_scope="function")
async def test_handler_records_the_config_it_holds_not_the_latest(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """换代前领走的任务: 处理器仍持有旧配置, 记录必须是旧配置的指纹."""
    old = HotSettings()
    # 聚合步骤受 field_language 影响: 旧配置与最新配置在这一项上不同.
    latest = HotSettings.model_validate(
        {
            **old.model_dump(mode="json"),
            "scraping": {
                **old.scraping.model_dump(mode="json"),
                "field_language": {**old.scraping.field_language, MetadataField.TITLE: Language.JP},
            },
        }
    )
    assert snapshots(old)[S.AGGREGATE].fingerprint != snapshots(latest)[S.AGGREGATE].fingerprint

    metadata_id = await _scrape(_handler(repo, resource_store, old), repo)

    recorded = (await _stages(repo, metadata_id))["aggregate"]["fingerprint"]
    assert recorded == snapshots(old)[S.AGGREGATE].fingerprint
    assert recorded != snapshots(latest)[S.AGGREGATE].fingerprint


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_updates_ran_stages_and_drops_optional_stages_that_did_not_run(
    repo: Repository, resource_store: ResourceStore
) -> None:
    first = HotSettings()
    metadata_id = await _scrape(_handler(repo, resource_store, first, translator=_Translator()), repo)  # type: ignore[arg-type]
    before = await _stages(repo, metadata_id)
    assert set(before) == {"aggregate", "translate"}

    second = HotSettings.model_validate(
        {
            **first.model_dump(mode="json"),
            "scraping": {**first.scraping.model_dump(mode="json"), "content_routes": {"censored": ["javdb"]}},
        }
    )
    assert snapshots(first)[S.AGGREGATE].fingerprint != snapshots(second)[S.AGGREGATE].fingerprint
    await _scrape(_handler(repo, resource_store, second), repo, path="/media/MIDV-123-b.mp4")

    after = await _stages(repo, metadata_id)
    assert after["aggregate"]["fingerprint"] == snapshots(second)[S.AGGREGATE].fingerprint
    # 本次没翻译 (无翻译器): 旧的 translate 条目随之删除, 不再算受影响.
    assert set(after) == {"aggregate"}


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_scrape_writes_nothing(repo: Repository, resource_store: ResourceStore) -> None:
    handler = _handler(repo, resource_store, HotSettings(), crawler=_NoResultCrawler())
    media = await repo.create_media_file(library_id=1, path="/media/ZZZ-999.mp4")
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number="ZZZ-999", content_type=ContentType.CENSORED)
    )
    assert result.success is False
    assert await repo.get_metadata_by_number("ZZZ-999") is None


@pytest.mark.asyncio(loop_scope="function")
async def test_provenance_write_failure_does_not_fail_scrape(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("db locked")

    monkeypatch.setattr(repo, "record_provenance", boom)
    metadata_id = await _scrape(_handler(repo, resource_store, HotSettings()), repo)
    assert await repo.get_provenance(metadata_id) is None


# --- 整理写 NFO ---


async def _organize(repo: Repository, store: ResourceStore, tmp_path: Path, config: HotSettings, *, name: str) -> int:
    src, dst = tmp_path / f"src-{name}", tmp_path / f"dst-{name}"
    src.mkdir()
    dst.mkdir()
    library = await repo.create_library(name=name, path=str(src), video_template="{number}/{number}.{ext}")
    assert library.id is not None
    video = src / "MIDV-123.mp4"
    video.write_bytes(b"v")
    meta = await repo.upsert_metadata(number="MIDV-123", title="T")
    assert meta.id is not None
    await repo.create_media_file(
        library.id, path=str(video), number="MIDV-123", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    payload = OrganizePayload(library_id=library.id, path=str(src))
    await payload.resolve(repo)
    result = await OrganizeHandler(repo, config, store, None, library_locks=LibraryTaskLocks()).handle(payload)
    assert result.success is True, result.error
    return meta.id


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_records_nfo_write_with_the_handlers_config(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    config = HotSettings.model_validate({**HotSettings().model_dump(mode="json"), "nfo": {"mpaa": "R18"}})
    metadata_id = await _organize(repo, resource_store, tmp_path, config, name="a")

    stages = await _stages(repo, metadata_id)
    assert set(stages) == {"nfo_write"}
    assert stages["nfo_write"]["fingerprint"] == snapshots(config)[S.NFO_WRITE].fingerprint
    assert stages["nfo_write"]["fingerprint"] != snapshots(HotSettings())[S.NFO_WRITE].fingerprint


@pytest.mark.asyncio(loop_scope="function")
async def test_no_organize_payload_never_chains_organize_even_with_auto_organize(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """点选后自动排的重刮与来源追溯的一键重刮带 ``no_organize``: 库开了自动整理也不链整理 (整理只由用户本人发起); 普通刮削照常链."""
    library = await repo.create_library(name="auto", path="/auto", auto_organize=True)
    assert library.id is not None
    media = await repo.create_media_file(library.id, path="/auto/MIDV-123.mp4")
    handler = _handler(repo, resource_store, HotSettings())

    plain = await handler._auto_organize_followups(ScrapePayload(number="MIDV-123", media_file_id=media.id), media)
    flagged = await handler._auto_organize_followups(
        ScrapePayload(number="MIDV-123", media_file_id=media.id, no_organize=True), media
    )

    assert len(plain) == 1 and flagged == []
