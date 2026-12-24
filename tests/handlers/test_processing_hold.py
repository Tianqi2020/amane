"""(fork) 「暂停处理」守门: 每个会处理单部影片的任务类型都要有一条「暂停的片确实没被处理」的证明用例.

``COVERAGE`` 把全部任务类型登记一遍; 新增类型没登记、或登记的测试函数不存在, 第一个用例就失败.
"""

from __future__ import annotations

import asyncio
import importlib
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest

import tests.handlers.test_legacy_cleanup as legacy
import tests.handlers.test_poster_upscale as poster
import tests.semantic.test_service as sem
from amane.config import HotSettings, ScrapingConfig
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.models import SeriesWork
from amane.db.models import FacetKind, MediaFileStatus, TaskType
from amane.db.repo_types import FacetRename
from amane.db.repos import HoldEntry
from amane.enums import NameKind
from amane.handlers import (
    CleanupHandler,
    CleanupPayload,
    DiscardDataPackHandler,
    DiscardDataPackPayload,
    DiscardMovieNfoHandler,
    DiscardMovieNfoPayload,
    DiscardRestoreHandler,
    GenreCanonicalizePayload,
    LegacyCleanupPayload,
    LibraryTaskLocks,
    NfoFieldSyncHandler,
    NfoFieldSyncPayload,
    NfoTagRepairPayload,
    OrganizeHandler,
    OrganizePayload,
    PosterUpscaleHandler,
    PosterUpscalePayload,
    RecomputePayload,
    RefreshHandler,
    RefreshPayload,
    RescrapeHandler,
    RescrapePayload,
    ScanMode,
    ScrapeHandler,
    ScrapePayload,
    SeriesRefreshHandler,
    SeriesRefreshPayload,
    TestModeUndoHandler,
    UpscaleHandler,
    UpscalePayload,
    VideoInfoBackfillHandler,
    VideoInfoBackfillPayload,
)
from amane.handlers import upscale as upscale_mod
from amane.handlers.facet_dedup import load_series_evidence
from amane.handlers.forum_search import ForumSearchHandler
from amane.handlers.models import ForumSearchPayload, NameLocalizePayload
from amane.handlers.name_localize import NameLocalizeHandler
from amane.handlers.semantic import SemanticIndexHandler, SemanticIndexPayload
from amane.parsing import ContentType
from amane.sr.run import SrResult
from tests.forum.test_executor import FakeGateway as ForumGateway
from tests.forum.test_executor import Post
from tests.forum.test_handler_auto import _add as forum_add
from tests.forum.test_handler_auto import _handler as forum_handler
from tests.handlers import test_discard, test_genre_canon, test_nfo_tag_repair, test_video_duration
from tests.handlers.sandbox_support import Factory, ForbiddenClient, hot
from tests.handlers.test_discard_data_pack_backfill import _discard_without_pack
from tests.handlers.test_discard_movie_nfo import NFO as MOVIE_NFO
from tests.handlers.test_discard_movie_nfo import _discarded, _library
from tests.handlers.test_nfo_field_sync import NEW, OLD
from tests.handlers.test_nfo_field_sync import NFO as SYNC_NFO
from tests.handlers.test_nfo_field_sync import _film as sync_film
from tests.handlers.test_recompute import _first_scrape, _recompute, layers
from tests.handlers.test_series_refresh import _FakeImages, _source
from tests.handlers.test_test_mode_e2e import _World
from tests.helpers import NUMBER_ONLY_TEMPLATE, tree_snapshot
from tests.javlibrary_sync.test_executor import Clock as SyncClock
from tests.javlibrary_sync.test_executor import FakeGateway as SyncGateway
from tests.javlibrary_sync.test_executor import _executor as sync_executor
from tests.javlibrary_sync.test_executor import _film as jl_film
from tests.javlibrary_sync.test_want import Clock as WantClock
from tests.javlibrary_sync.test_want import FakeSite, _pending
from tests.javlibrary_sync.test_want import _executor as want_executor
from tests.localized_names.test_generate import FakeTranslator

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.library.journal import ChangeJournal
    from amane.lineage.store import LineageStore
    from amane.media import ResourceStore
    from amane.sources.store import SourcesStore

__all__ = ["layers"]

HELD = "ZZT-901"
FREE = "ZZT-902"

_HERE = "tests.handlers.test_processing_hold::"
_API = "tests.api.test_processing_hold_api::"
_115 = "tests.cloud115.test_processing_hold_cloud115::"

#: 任务类型 → 证明它会查暂停的测试; ``None:`` 开头的是「不涉及」的理由.
COVERAGE: dict[TaskType, str] = {
    TaskType.SCRAPE: _HERE + "test_scrape_skips_held",
    TaskType.ORGANIZE: _HERE + "test_organize_skips_held",
    TaskType.REFRESH: _HERE + "test_refresh_queues_nothing_for_held",
    TaskType.CLEANUP: _HERE + "test_cleanup_keeps_held_rows",
    TaskType.UPSCALE: _HERE + "test_upscale_skips_held",
    TaskType.POSTER_UPSCALE: _HERE + "test_poster_upscale_skips_held",
    TaskType.SEMANTIC_INDEX: _HERE + "test_semantic_index_skips_held",
    TaskType.RESCRAPE: _HERE + "test_rescrape_skips_held",
    TaskType.SERIES_REFRESH: _HERE + "test_series_refresh_downloads_no_images_for_held",
    TaskType.NFO_FIELD_SYNC: _HERE + "test_nfo_field_sync_skips_held",
    TaskType.VIDEO_INFO_BACKFILL: _HERE + "test_video_info_backfill_skips_held",
    TaskType.FILE_MARKS: _API + "test_file_marks_task_skips_held",
    TaskType.NFO_TAG_REPAIR: _HERE + "test_nfo_tag_repair_skips_held",
    TaskType.GENRE_CANONICALIZE: _HERE + "test_genre_canonicalize_skips_held",
    TaskType.JAVLIBRARY_SYNC: _HERE + "test_javlibrary_sync_writes_nothing_for_held",
    TaskType.JAVLIBRARY_WANT: _HERE + "test_javlibrary_want_writes_nothing_for_held",
    TaskType.FORUM_SEARCH: _HERE + "test_forum_search_skips_held",
    TaskType.REVIEW_REJUDGE: _API + "test_review_rejudge_skips_held",
    TaskType.CLOUD115_APPLY: _115 + "test_cloud115_apply_leaves_held_files",
    TaskType.TRANSCODE_REPLACE: "tests.transcode.test_replace::test_held_films_are_not_replaced",
    TaskType.TEST_MODE_UNDO: _HERE + "test_test_mode_undo_leaves_held",
    TaskType.LEGACY_CLEANUP: _HERE + "test_legacy_cleanup_skips_held",
    TaskType.DISCARD: _HERE + "test_discard_skips_held",
    TaskType.DISCARD_RESTORE: _HERE + "test_discard_restore_skips_held",
    TaskType.DISCARD_MOVIE_NFO: _HERE + "test_discard_movie_nfo_skips_held",
    TaskType.DISCARD_DATA_PACK: _HERE + "test_discard_data_pack_skips_held",
    TaskType.RECOMPUTE: _HERE + "test_recompute_skips_held",
    TaskType.NAME_LOCALIZE: _HERE + "test_name_localize_sends_no_held_title",
    TaskType.FACET_DEDUP: _HERE + "test_facet_dedup_evidence_has_no_held_title",
    TaskType.DELETE: "None: 用户手动删除, 不挡",
    TaskType.R18_IMPORT: "None: 把外部库整库导入本机镜像, 不处理片库里的单部影片",
    TaskType.ACTOR_SCRAPE: "None: 按演员刮削, 只写演员资料",
    TaskType.ACTOR_PUSH: "None: 只写媒体服务器的人物条目",
    TaskType.ACTOR_OVERVIEW_TRANSLATE: "None: 只翻译演员简介",
    TaskType.ACTOR_DUP_MERGE: "None: 合并演员实体, 只改库里的演员关系",
    TaskType.SCAN_INVALID: "None: 只读遍历, 只产出清单",
    TaskType.SEMANTIC_BENCHMARK: "None: 抽样测速, 不写向量库",
    TaskType.FACET_NAMES_SYNC: "None: 按本机来源改库里的系列 / 片商名字 (NFO 另走会查暂停的同步任务), 不对外发送",
    TaskType.TAG_TRANSLATION_REPAIR: "None: 按标签词表改库里的标签名, 不调大模型",
    TaskType.TAG_TRANSLATE_LEFTOVER: "None: 只把标签词本身送翻译, 不含影片信息",
    TaskType.SOURCES_BACKFILL: "None: 只读主库与磁盘, 只写来源库",
    TaskType.SOURCES_PAGES_CHECK: "None: 只读对账",
    TaskType.LINEAGE_BACKFILL: "None: 只读主库与译文缓存, 只写来历库",
    TaskType.OUTPUTS_CHECK: "None: 只读核对",
    TaskType.OUTPUTS_STALE_CHECK: "None: 只读检查",
    TaskType.PERFORMER_FLAG_SYNC: "None: 同步演员名单, 不按影片请求",
    TaskType.PERFORMER_FLAG_RECOMPUTE: "None: 只用已存名单重算标记表",
    TaskType.CLOUD115_SCAN: "None: 只读列出网盘",
    TaskType.COMPILATION_SYNC: "tests.compilation.test_library::test_held_films_are_neither_looked_up_nor_tagged",
}


def test_every_task_type_is_registered_with_an_existing_proof() -> None:
    assert set(COVERAGE) == set(TaskType)
    for task_type, entry in COVERAGE.items():
        if entry.startswith("None:"):
            assert entry.removeprefix("None:").strip(), task_type
            continue
        module, name = entry.split("::")
        assert callable(getattr(importlib.import_module(module), name, None)), f"{task_type}: {entry}"


async def _hold(repo: Repository, *numbers: str) -> None:
    await repo.add_processing_holds([HoldEntry(n) for n in numbers], initialize=True)


@pytest.mark.asyncio(loop_scope="function")
async def test_scrape_skips_held(repo: Repository, resource_store: ResourceStore) -> None:
    await _hold(repo, HELD)
    factory = Factory({})
    handler = ScrapeHandler(
        repo=repo,
        factory=factory,
        resource_store=resource_store,
        pipeline_config=hot(["dmm"]),
        web_client=ForbiddenClient(),  # type: ignore[arg-type]
    )
    factory.get = AsyncMock(side_effect=AssertionError("暂停的片不该去抓"))  # type: ignore[method-assign]

    result = await handler.handle(ScrapePayload(number=HELD, content_type=ContentType.CENSORED))

    assert result.success and result.result is not None and result.result.held == 1
    assert await repo.get_metadata_by_number(HELD) is None
    factory.get.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_skips_held(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    video = root / "in" / f"{HELD}.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"v")
    lib = await repo.create_library(name="t", path=str(root), video_template=NUMBER_ONLY_TEMPLATE, write_nfo=True)
    assert lib.id is not None
    meta = await repo.upsert_metadata(number=HELD)
    await repo.create_media_file(
        lib.id, path=str(video), number=HELD, metadata_id=meta.id, status=MediaFileStatus.SCRAPED
    )
    await _hold(repo, HELD)
    before = tree_snapshot(root)

    result = await OrganizeHandler(repo, HotSettings(), resource_store, None).handle(
        OrganizePayload(library_id=lib.id, path=str(root))
    )

    assert result.success and result.result is not None
    assert (result.result.held, result.result.organized) == (1, 0)
    assert video.read_bytes() == b"v" and not list(root.rglob("*.nfo"))
    assert [p for p in tree_snapshot(root) if p.endswith(".mp4")] == [p for p in before if p.endswith(".mp4")]


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_queues_nothing_for_held(repo: Repository, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    for number in (HELD, FREE):
        (root / f"{number}.mp4").write_bytes(b"v")
    lib = await repo.create_library(name="t", path=str(root))
    assert lib.id is not None
    await _hold(repo, HELD)

    result = await RefreshHandler(repo).handle(RefreshPayload(library_id=lib.id, path=str(root), scan={ScanMode.add}))

    assert result.success and result.result is not None and result.result.held == 1
    assert [f.payload["number"] for f in result.followups or []] == [FREE]


@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_keeps_held_rows(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib = await repo.create_library(name="t", path=str(tmp_path / "lib"))
    assert lib.id is not None
    ids = []
    for number in (HELD, FREE):
        row = await repo.create_media_file(lib.id, path=str(tmp_path / "gone" / f"{number}.mp4"), number=number)
        assert row.id is not None
        ids.append(row.id)
    await _hold(repo, HELD)

    result = await CleanupHandler(repo, resource_store).handle(
        CleanupPayload(remove_missing_files=True, remove_unreferenced_resources=False)
    )

    assert result.result is not None and (result.result.held, result.result.files_removed) == (1, 1)
    assert await repo.get_media_file(ids[0]) is not None
    assert await repo.get_media_file(ids[1]) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_upscale_skips_held(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[Path] = []

    async def run(inp: Path, out: Path, *args: object, **kwargs: object) -> SrResult:
        ran.append(inp)
        return SrResult(success=False, output=out)

    monkeypatch.setattr(upscale_mod, "run_SR", run)
    url = await poster._poster(resource_store, "held", (800, 538))
    await repo.upsert_metadata(HELD, poster_urls=[url])
    await _hold(repo, HELD)
    cfg = HotSettings()
    cfg.sr.enabled = True

    result = await UpscaleHandler(resource_store, cfg, repo=repo).handle(UpscalePayload())

    assert result.result is not None and result.result.held >= 1
    assert result.result.upscaled == 0 and ran == []


@pytest.mark.asyncio(loop_scope="function")
async def test_poster_upscale_skips_held(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[Path] = []

    async def run(inp: Path, out: Path, *args: object, **kwargs: object) -> SrResult:
        ran.append(inp)
        return SrResult(success=False, output=out)

    monkeypatch.setattr(poster.mod, "run_SR", run)
    lib_id, root = await poster._setup(repo, tmp_path)
    await poster._film(repo, lib_id, root, HELD, await poster._poster(resource_store, "p", (800, 538)))
    await _hold(repo, HELD)
    before = tree_snapshot(root)

    result = await PosterUpscaleHandler(repo, resource_store, poster._cfg()).handle(PosterUpscalePayload())

    assert result.result is not None and result.result.held == 1
    assert ran == [] and tree_snapshot(root) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_semantic_index_skips_held(repo: Repository, tmp_path: Path) -> None:
    store = sem.ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")
    held = await repo.upsert_metadata(number=HELD, poster_urls=["http://example.com/a.jpg"])
    free = await repo.upsert_metadata(number=FREE, poster_urls=["http://example.com/b.jpg"])
    await sem._seed_image(repo, store, held, "http://example.com/a.jpg", 10)
    await sem._seed_image(repo, store, free, "http://example.com/b.jpg", 20)
    await _hold(repo, HELD)
    service = sem._service(repo, store)

    try:
        result = await SemanticIndexHandler(service).handle(SemanticIndexPayload())

        assert result.result is not None and (result.result.held, result.result.indexed) == (1, 1)
        hits = await service.search("红色", limit=5)
        assert [hit.metadata_id for hit in hits] == [free.id]
    finally:
        service.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_skips_held(repo: Repository) -> None:
    await repo.upsert_metadata(number=HELD)
    await repo.upsert_metadata(number=FREE)
    await _hold(repo, HELD)

    result = await RescrapeHandler(repo).handle(RescrapePayload())

    assert result.result is not None and (result.result.held, result.result.submitted) == (1, 1)
    assert [f.payload["number"] for f in result.followups or []] == [FREE]


@pytest.mark.asyncio(loop_scope="function")
async def test_series_refresh_downloads_no_images_for_held(repo: Repository) -> None:
    await repo.upsert_metadata("ZZT-001", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    await _hold(repo, HELD)
    source = _source()
    source.list_works.return_value = [SeriesWork(number=HELD), SeriesWork(number=FREE)]
    images = _FakeImages({HELD: "cached", FREE: "cached"})
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source

    result = await SeriesRefreshHandler(repo, factory, images).handle(SeriesRefreshPayload())  # type: ignore[arg-type]

    assert result.success and result.result is not None and result.result.held == 1
    assert images.numbers == [FREE]


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_field_sync_skips_held(repo: Repository, tmp_path: Path) -> None:
    lib_root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(lib_root))
    assert library.id is not None
    meta_id, _, nfo = await sync_film(repo, library.id, lib_root, HELD, nfo=SYNC_NFO)
    await _hold(repo, HELD)

    result = await NfoFieldSyncHandler(repo, HotSettings()).handle(
        NfoFieldSyncPayload(
            renames=[FacetRename(kind=FacetKind.STUDIO, old=OLD, new=NEW)],
            metadata_ids=[meta_id],
            reorganize=True,
        )
    )

    assert result.result is not None and (result.result.held, result.result.patched) == (1, 0)
    assert result.followups == []
    assert nfo.read_text(encoding="utf-8") == SYNC_NFO


@pytest.mark.asyncio(loop_scope="function")
async def test_video_info_backfill_skips_held(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = test_video_duration._Probe({f"{HELD}.mp4": test_video_duration._size(100.0)})
    test_video_duration._patch(monkeypatch, probe)
    lib = await repo.create_library(name="t", path=str(tmp_path))
    assert lib.id is not None
    (tmp_path / f"{HELD}.mp4").write_bytes(b"v")
    row = await repo.create_media_file(lib.id, path=str(tmp_path / f"{HELD}.mp4"), number=HELD)
    assert row.id is not None
    await _hold(repo, HELD)

    result = await VideoInfoBackfillHandler(repo, HotSettings()).handle(VideoInfoBackfillPayload())

    assert result.result is not None and (result.result.held, result.result.probed) == (1, 0)
    assert probe.calls == []
    fresh = await repo.get_media_file(row.id)
    assert fresh is not None and fresh.duration is None


@pytest.mark.asyncio
async def test_nfo_tag_repair_skips_held(repo: Repository) -> None:
    tags = ["中文字幕", "ハイビジョン", "MIDE", "OL·4P", "单体作品"]
    await test_nfo_tag_repair._seed(repo, {HELD: tags})
    await _hold(repo, HELD)

    result = await test_nfo_tag_repair._handler(repo).handle(NfoTagRepairPayload())

    assert result.result is not None and (result.result.held, result.result.films_changed) == (1, 0)
    assert await test_nfo_tag_repair._tags_of(repo, HELD) == tags
    assert await test_nfo_tag_repair._syncs(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_genre_canonicalize_skips_held(repo: Repository) -> None:
    tags = ["羞辱", "辱め", "拉拉队"]
    await test_genre_canon._seed(repo, {HELD: tags})
    await _hold(repo, HELD)

    result = await test_genre_canon._handler(repo).handle(GenreCanonicalizePayload(use_llm=False))

    assert result.result is not None and (result.result.held, result.result.films_changed) == (1, 0)
    assert await test_genre_canon._tags_of(repo, HELD) == tags


@pytest.mark.asyncio(loop_scope="function")
async def test_javlibrary_sync_writes_nothing_for_held(repo: Repository) -> None:
    await jl_film(repo, HELD)
    await _hold(repo, HELD)
    gateway = SyncGateway(site={HELD: "1"})

    report = await sync_executor(repo, gateway, SyncClock()).run()

    assert report.held >= 1
    assert gateway.writes == []


@pytest.mark.asyncio(loop_scope="function")
async def test_javlibrary_want_writes_nothing_for_held(repo: Repository) -> None:
    await _pending(repo, HELD)
    await _hold(repo, HELD)
    site = FakeSite({HELD: False})

    report = await want_executor(repo, site, WantClock()).run()

    assert report.held == 1
    assert site.calls == [] and site.writes == []


@pytest.mark.asyncio(loop_scope="function")
async def test_forum_search_skips_held(repo: Repository, tmp_path: Path) -> None:
    gateway = ForumGateway({HELD: [("r1", Post(HELD))]})
    handler, _ = forum_handler(repo, tmp_path, gateway)
    assert isinstance(handler, ForumSearchHandler)
    await forum_add(repo, HELD)
    await _hold(repo, HELD)

    result = await handler.handle(ForumSearchPayload())

    assert result.success and result.result is not None and result.result.held == 1
    assert gateway.searches == [] and gateway.downloads == []


@pytest.mark.asyncio(loop_scope="function")
async def test_forum_search_does_nothing_before_the_list_is_initialized(repo: Repository, tmp_path: Path) -> None:
    gateway = ForumGateway({HELD: [("r1", Post(HELD))]})
    handler, _ = forum_handler(repo, tmp_path, gateway)
    await forum_add(repo, HELD)

    result = await handler.handle(ForumSearchPayload())

    assert result.result is not None and result.result.skipped
    assert gateway.searches == [] and gateway.downloads == []


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_undo_leaves_held(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, test_mode_journal: ChangeJournal
) -> None:
    world = _World(repo, resource_store, tmp_path)
    await world.build()
    await world.organize()
    assert not world.src.exists()
    await _hold(repo, "MIDV-123")
    before = tree_snapshot(world.root / "Studio")

    result = await world.undo()

    assert result.result is not None and result.result.held >= 1
    assert not world.src.exists()
    assert tree_snapshot(world.root / "Studio") == before


@pytest.mark.asyncio(loop_scope="function")
async def test_legacy_cleanup_skips_held(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    env = legacy._Env(repo, resource_store, tmp_path)
    await env.build()
    await env.add_film(folder=HELD, number=HELD)
    directory = env.leave_legacy(HELD, names=(f"{HELD}.nfo", "poster.jpg"))
    settings = legacy._hot()
    await env.organize(settings)
    preview = await env.preview(settings)
    assert preview.plans
    await _hold(repo, HELD)
    before = tree_snapshot(directory)

    result = await env.handler(settings).handle(
        LegacyCleanupPayload(
            library_id=env.src.id or 0,
            preview_id=preview.preview_id,
            include=[plan.inputs.media_file_id for plan in preview.plans],
        )
    )

    assert result.result is not None and (result.result.held, result.result.moved) == (1, 0)
    assert tree_snapshot(directory) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_skips_held(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await test_discard._make(repo, tmp_path, fake_rar)
    await _hold(repo, "ABC-123")

    result = await case.discard().handle(case.payload())

    assert result.success and result.result is not None and result.result.held == 1
    case.untouched()
    assert case.archives() == [] and (await case.refreshed()).discarded_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_restore_skips_held(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await test_discard._make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    await _hold(repo, "ABC-123")

    result = await case.restore().handle(test_discard.DiscardRestorePayload(metadata_id=case.payload().metadata_id))

    assert result.success and result.result is not None and result.result.held == 1
    assert not case.videos[0].exists()
    assert (await case.refreshed()).discarded_at is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_movie_nfo_skips_held(repo: Repository, tmp_path: Path) -> None:
    library, root = await _library(repo, tmp_path)
    folder = root / HELD
    await _discarded(repo, library, folder, HELD)
    (folder / f"{HELD}.nfo").write_text(MOVIE_NFO, encoding="utf-8")
    await _hold(repo, HELD)

    result = await DiscardMovieNfoHandler(repo, HotSettings()).handle(DiscardMovieNfoPayload())

    assert result.result is not None and (result.result.held, result.result.written) == (1, 0)
    assert not (folder / "movie.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_data_pack_skips_held(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await test_discard._make(repo, tmp_path, fake_rar)
    await _discard_without_pack(case)
    await _hold(repo, "ABC-123")

    result = await DiscardDataPackHandler(case.repo, case.hot).handle(DiscardDataPackPayload())

    assert result.result is not None and (result.result.held, result.result.written) == (1, 0)
    assert not list(case.root.rglob("*.data"))


@pytest.mark.asyncio
async def test_recompute_skips_held(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    metadata_id = await _first_scrape(repo, resource_store)
    await _hold(repo, "MOON-003")
    handler, _ = _recompute(repo, resource_store)

    result = await handler.handle(RecomputePayload(scope="metadata_ids", metadata_ids=[metadata_id]))

    assert result.success and result.result is not None
    assert (result.result.held, result.result.total) == (1, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_name_localize_sends_no_held_title(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata(HELD, title="暂停の片名")
    await repo.upsert_metadata(FREE, title="普通の片名")
    await _hold(repo, HELD)
    settings = HotSettings(scraping=ScrapingConfig())
    settings.name_zh.enabled = True
    settings.name_zh.translate_title = True
    translator = FakeTranslator({"普通の片名": "普通片名", "暂停の片名": "不该出现"})
    handler = NameLocalizeHandler(repo, settings, cast("Any", translator), None, data_dir=tmp_path)

    result = await handler.handle(NameLocalizePayload(kinds=[NameKind.TITLE], machine=True))

    assert result.result is not None and result.result.held == 1
    assert all(call[0] != "暂停の片名" for call in translator.calls)
    assert translator.calls, "没暂停的片名照常送翻译"


@pytest.mark.asyncio(loop_scope="function")
async def test_facet_dedup_evidence_has_no_held_title(repo: Repository) -> None:
    """系列查重给大模型的片名样例取自这份依据."""
    await repo.upsert_metadata(HELD, series="系列甲", title="暂停の片名")
    await repo.upsert_metadata(FREE, series="系列甲", title="普通の片名")
    await _hold(repo, HELD)

    evidence, _ = await load_series_evidence(repo)

    assert list(evidence.titles["系列甲"]) == ["普通の片名"]


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_restore_hold_added_while_waiting_for_the_lock(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await test_discard._make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    locks = LibraryTaskLocks()
    handler = DiscardRestoreHandler(repo, case.hot, library_locks=locks)
    held_locks = [await locks.get(library.id or 0) for library in await repo.list_libraries()]
    for lock in held_locks:
        await lock.acquire()
    task = asyncio.create_task(
        handler.handle(test_discard.DiscardRestorePayload(metadata_id=case.payload().metadata_id))
    )
    await asyncio.sleep(0.5)
    await _hold(repo, "ABC-123")
    for lock in held_locks:
        lock.release()

    result = await task

    assert result.success and result.result is not None and result.result.held == 1
    assert not case.videos[0].exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_restore_hold_added_during_extraction(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await test_discard._make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    handler = case.restore()
    original = handler._prepare_internal

    async def prepare_then_hold(metadata_id, record):
        out = await original(metadata_id, record)
        await _hold(repo, "ABC-123")
        return out

    monkeypatch.setattr(handler, "_prepare_internal", prepare_then_hold)

    result = await handler.handle(test_discard.DiscardRestorePayload(metadata_id=case.payload().metadata_id))

    assert result.success and result.result is not None and result.result.held == 1
    assert not case.videos[0].exists()
    assert (await case.refreshed()).discarded_at is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_undo_checks_before_every_entry(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    test_mode_journal: ChangeJournal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(repo, resource_store, tmp_path)
    await world.build()
    await world.organize()
    original = TestModeUndoHandler._undo_one
    calls: list[str] = []

    async def undo_then_hold(self, entry, blocked):
        outcome = await original(self, entry, blocked)
        calls.append(f"{entry.path} {entry.dest}")
        await _hold(repo, "MIDV-123")
        return outcome

    monkeypatch.setattr(TestModeUndoHandler, "_undo_one", undo_then_hold)

    result = await world.undo()

    assert result.result is not None and result.result.held >= 1
    assert not [call for call in calls[1:] if "MIDV-123" in call], "加标记之后不应再动这部片的文件"


@pytest.mark.asyncio
async def test_subtitle_rejudge_skips_held(repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    library = await repo.create_library(name="s", path=str(tmp_path))
    media = await repo.create_media_file(library.id or 0, path=str(tmp_path / f"{HELD}.mp4"), number=HELD)

    async def outdated(*args, **kwargs):
        return [media]

    monkeypatch.setattr(repo, "media_with_outdated_subtitles", outdated)
    judged = AsyncMock()
    monkeypatch.setattr("amane.handlers.video_info_backfill.judge_external_subtitle", judged)
    await _hold(repo, HELD)

    result = await VideoInfoBackfillHandler(repo, HotSettings()).handle(VideoInfoBackfillPayload(subtitles_only=True))

    assert result.result is not None and result.result.held == 1
    judged.assert_not_awaited()
