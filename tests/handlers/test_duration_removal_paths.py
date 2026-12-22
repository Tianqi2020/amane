"""片长核对第 3 轮: 删文件行的各条路径收口到 ``recheck_after_removal`` (外键开着的生产引擎下验)、多段副本凑齐前暂缓整理、
改番号重刮核对旧影片、不判与相符分开、重判出错时整理不放行、补排失败只记日志、任务分组."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from amane.config import HotSettings, ScrapingConfig, VideoInfoConfig
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.models import MediaMetadata
from amane.db.engine import create_async_engine_from_path
from amane.db.models import (
    IdentityReviewKind,
    IdentityReviewStatus,
    MediaFileStatus,
    TaskGroupKind,
    TaskStatus,
    TaskType,
)
from amane.db.repository import Repository
from amane.db.task_group_context import current_group_id
from amane.events import EventBus
from amane.handlers import (
    DeleteHandler,
    DeletePayload,
    OrganizeHandler,
    OrganizePayload,
    ScanInvalidHandler,
    ScanInvalidPayload,
    ScrapeHandler,
    ScrapePayload,
    duration_review,
)
from amane.handlers._common import refresh_video_info
from amane.handlers.duration_review import check_durations
from amane.handlers.identity import identity_gate
from amane.library import InventoryStore
from amane.observability.models import OrganizeConflictReason
from amane.scheduler.service import WatcherService
from tests.handlers.test_scrape_chain import FakeCrawler
from tests.helpers import NUMBER_ONLY_TEMPLATE
from tests.schema_template import copy_schema

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from amane.media import ResourceStore
    from amane.net.http import WebClient

DEFAULT = VideoInfoConfig()
MIN = 60.0
SRC = Path(__file__).resolve().parents[2] / "src" / "amane"


# --- 收口: 每个删 media_files 行的调用都接了重判 ---

_DELETERS = {
    "delete_media_file",
    "batch_delete_media_files",
    "delete_missing_media_file",
    "apply_metadata_discard",
    "_drop_indexed",  # 整理前清一行: 由它的调用方重判
}
_RECHECKS = {"recheck_after_removal", "check_durations"}
# 不重判的删除点及理由 (改这里要写清为什么剩下的分段不需要重判).
_EXEMPT = {
    # 整理提交: 文件被挪走 / 行被占用行接替, 不是少了一段; 整理途中重判会把同一份副本还没挪的分段误判成不符.
    ("handlers/file.py", "commit_organized_media_file"),
    # 只清一行并把结果交给调用方, 调用方全部清完后一起重判 (它在 _DELETERS 里, 漏判由调用方那一条报出).
    ("handlers/file.py", "_drop_indexed"),
}
# 直接写 DELETE media_files 的仓储方法: 都要在 _DELETERS 里 (返回 RemovedMediaFiles), 删库除外 (整库删, 副本按库分组).
_ROW_DELETE_METHODS = {"batch_delete_media_files", "delete_missing_media_file", "apply_metadata_discard"}


def _calls(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            if isinstance(func, ast.Attribute):
                names.add(func.attr)
            elif isinstance(func, ast.Name):
                names.add(func.id)
    return names


def _functions(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def test_every_media_row_deletion_rechecks_durations() -> None:
    """``src`` 里每个调删行方法的函数也调了重判; 新增删除路径漏接时这里先红 (前两轮修补就是漏了路径)."""
    missing: list[str] = []
    seen = 0
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith("db/"):
            continue  # 仓储层自己就是删除方法
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in _functions(tree):
            calls = _calls(func)
            if not calls & _DELETERS:
                continue
            # 只算直接写在本函数里的 (嵌套函数单独算).
            seen += 1
            if (rel, func.name) in _EXEMPT:
                continue
            if not calls & _RECHECKS:
                missing.append(f"{rel}::{func.name}")
    assert seen >= 8  # 监视器、扫描、整理清理、清理任务、删除任务、媒体 API ×2、重复审核、弃置、整理提交
    assert not missing, f"删了 media_files 行却没重判片长: {missing}"


def test_only_known_repo_methods_delete_media_rows() -> None:
    """仓储层里写 ``delete(MediaFile)`` 的只有返回 ``RemovedMediaFiles`` 的那几个方法 (外加删库)."""
    owners: set[str] = set()
    for path in (SRC / "db").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in _functions(tree):
            for sub in ast.walk(func):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id in {"sqla_delete", "delete"}
                    and sub.args
                    and isinstance(sub.args[0], ast.Name)
                    and sub.args[0].id == "MediaFile"
                ):
                    owners.add(func.name)
    assert owners <= _ROW_DELETE_METHODS, owners - _ROW_DELETE_METHODS


# --- 外键开着的生产引擎 ---


@pytest_asyncio.fixture
async def fk_repo(tmp_path: Path) -> AsyncGenerator[Repository]:
    db_path = tmp_path / "fk.db"
    copy_schema(db_path)
    engine = await create_async_engine_from_path(db_path)
    async with engine.connect() as conn:
        assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar() == 1
    yield Repository(engine)
    await engine.dispose()


async def _dur(repo: Repository, media_id: int):
    return await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)


async def _three_parts(repo: Repository, root: Path, **library: object) -> tuple[int, int, list[int]]:
    """标称 120 分、三段各 30 分的影片 (文件都在磁盘上): 片长不符, 审核挂在 cd1 上."""
    root.mkdir(parents=True, exist_ok=True)
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE,
        name="t",
        path=str(root),
        write_nfo=False,
        **library,  # type: ignore[arg-type]
    )
    meta = await repo.upsert_metadata(number="MMM-001", runtime=120)
    assert lib.id is not None and meta.id is not None
    ids = []
    for index in (1, 2, 3):
        video = root / f"MMM-001-cd{index}.mp4"
        video.write_bytes(b"v")
        media = await repo.create_media_file(
            lib.id,
            path=str(video),
            number="MMM-001",
            metadata_id=meta.id,
            duration=30 * MIN,
            status=MediaFileStatus.SCRAPED,
        )
        assert media.id is not None
        ids.append(media.id)
    await check_durations(repo, DEFAULT)
    review = await _dur(repo, ids[0])
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    return lib.id, meta.id, ids


async def _assert_rest_held(repo: Repository, removed: int, rest: list[int]) -> None:
    assert await repo.get_media_file(removed) is None
    assert await _dur(repo, removed) is None  # 外键开着: 审核随行级联删除 (这正是要重判的原因)
    for media_id in rest:
        media = await repo.get_media_file(media_id)
        assert media is not None
        held = await identity_gate(repo, media)
        assert held is not None and held.kind is IdentityReviewKind.DURATION


@pytest.mark.asyncio(loop_scope="function")
async def test_fk_watcher_delete_keeps_remaining_parts_held(fk_repo: Repository, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    _, _, (cd1, cd2, cd3) = await _three_parts(fk_repo, root)
    service = WatcherService(fk_repo, EventBus(), video_info=lambda: DEFAULT)
    (root / "MMM-001-cd1.mp4").unlink()
    await service._on_file_deleted(root / "MMM-001-cd1.mp4")
    await _assert_rest_held(fk_repo, cd1, [cd2, cd3])


@pytest.mark.asyncio(loop_scope="function")
async def test_fk_delete_task_keeps_remaining_parts_held(fk_repo: Repository, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    lib_id, _, (cd1, cd2, cd3) = await _three_parts(fk_repo, root, blacklist_patterns=["MMM-001-cd1"])
    store = InventoryStore()
    scan = ScanInvalidPayload(library_id=lib_id)
    await scan.resolve(fk_repo)
    scanned = await ScanInvalidHandler(fk_repo, HotSettings(), store).handle(scan)
    assert scanned.result is not None
    result = await DeleteHandler(fk_repo, store, HotSettings()).handle(
        DeletePayload(library_id=lib_id, inventory_id=scanned.result.inventory_id)
    )
    assert result.success and result.result is not None and result.result.indexed == 1
    assert not (root / "MMM-001-cd1.mp4").exists()
    await _assert_rest_held(fk_repo, cd1, [cd2, cd3])


@pytest.mark.asyncio(loop_scope="function")
async def test_fk_organize_prune_keeps_remaining_parts_held(
    fk_repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """整理的清理删掉不在磁盘上的 cd1 行后重判: cd2 / cd3 仍被拦, 不会在同一次整理里被放走."""
    root = tmp_path / "lib"
    lib_id, _, (cd1, cd2, cd3) = await _three_parts(fk_repo, root)
    (root / "MMM-001-cd1.mp4").unlink()
    handler = OrganizeHandler(fk_repo, HotSettings(), resource_store, cast("WebClient", object()))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[cd1, cd2, cd3]))
    assert result.success and result.result is not None
    assert (result.result.organized, result.result.conflicted) == (0, 2)
    assert {c.reason for c in result.result.conflicts} == {OrganizeConflictReason.identity_unconfirmed}
    await _assert_rest_held(fk_repo, cd1, [cd2, cd3])


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_skips_affected_files_when_recheck_fails(
    fk_repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理后重判出错: 这次不放行受影响影片的文件 (计入跳过), 别的影片照常整理."""
    root = tmp_path / "lib"
    lib_id, _, (cd1, cd2, cd3) = await _three_parts(fk_repo, root)
    other_meta = await fk_repo.upsert_metadata(number="OOO-001", runtime=100)
    assert other_meta.id is not None
    (root / "OOO-001.mp4").write_bytes(b"v")
    other = await fk_repo.create_media_file(
        lib_id,
        path=str(root / "OOO-001.mp4"),
        number="OOO-001",
        metadata_id=other_meta.id,
        duration=100 * MIN,
        status=MediaFileStatus.SCRAPED,
    )
    assert other.id is not None
    (root / "MMM-001-cd1.mp4").unlink()

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(duration_review, "check_durations", boom)
    handler = OrganizeHandler(fk_repo, HotSettings(), resource_store, cast("WebClient", object()))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[cd1, cd2, cd3, other.id]))
    assert result.success and result.result is not None
    assert (result.result.organized, result.result.skipped, result.result.conflicted) == (1, 2, 0)
    assert (root / "MMM-001-cd2.mp4").exists() and (root / "MMM-001-cd3.mp4").exists()


# --- 多段副本凑齐前暂缓自动整理; 凑齐后补排; 手动整理是出口 ---


async def _half_scraped(repo: Repository, root: Path, runtime: int) -> tuple[int, int, int]:
    """cd1 已刮削挂上影片, cd2 还没刮削 (没挂影片); 各 30 分."""
    root.mkdir(parents=True, exist_ok=True)
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(root), write_nfo=False, auto_organize=True
    )
    meta = await repo.upsert_metadata(number="SSS-001", title="T", runtime=runtime)
    assert lib.id is not None and meta.id is not None
    ids = []
    for index, metadata_id in ((1, meta.id), (2, None)):
        video = root / f"SSS-001-cd{index}.mp4"
        video.write_bytes(b"v")
        media = await repo.create_media_file(
            lib.id,
            path=str(video),
            number="SSS-001",
            metadata_id=metadata_id,
            duration=30 * MIN,
            status=MediaFileStatus.SCRAPED if metadata_id else MediaFileStatus.PENDING,
        )
        assert media.id is not None
        ids.append(media.id)
    await check_durations(repo, DEFAULT)
    assert await _dur(repo, ids[0]) is None  # 没凑齐: 不判, 不建审核
    return lib.id, ids[0], ids[1]


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_organize_defers_parts_until_copy_complete(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    lib_id, cd1, _ = await _half_scraped(repo, root, 60)
    handler = OrganizeHandler(repo, HotSettings(), resource_store, cast("WebClient", object()))
    auto = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[cd1], skip_organized=True))
    assert auto.result is not None and (auto.result.organized, auto.result.conflicted) == (0, 1)
    assert [c.reason for c in auto.result.conflicts] == [OrganizeConflictReason.segments_pending]
    assert (root / "SSS-001-cd1.mp4").exists()
    assert await _dur(repo, cd1) is None  # 暂缓不建审核

    # 出口: 手动整理不受暂缓限制 (剩下的分段刮不成时用).
    manual = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[cd1]))
    assert manual.result is not None and (manual.result.organized, manual.result.conflicted) == (1, 0)
    assert not (root / "SSS-001-cd1.mp4").exists()


def _scrape_handler(repo: Repository, number: str, runtime: int) -> ScrapeHandler:
    metadata = MediaMetadata.model_validate({"number": number, "title": "T", "runtime": runtime})
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_crawlers.return_value = {"javdb": FakeCrawler(metadata)}
    return ScrapeHandler(repo, factory, AsyncMock(), HotSettings(scraping=ScrapingConfig(field_priority={})))


@pytest.mark.asyncio(loop_scope="function")
async def test_last_part_scraped_releases_deferred_parts(repo: Repository, tmp_path: Path) -> None:
    """最后一段刮完、核对相符: 为先刮完被暂缓的 cd1 补排自动整理; cd2 自己由刮削的整理后继负责."""
    lib_id, cd1, cd2 = await _half_scraped(repo, tmp_path / "lib", 60)
    result = await _scrape_handler(repo, "SSS-001", 60).handle(
        ScrapePayload(number="SSS-001", media_file_id=cd2, use_cache=set())
    )
    assert result.success
    assert [f.payload["media_file_ids"] for f in result.followups if f.task_type is TaskType.ORGANIZE] == [[cd2]]
    queued = await repo.list_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.ORGANIZE])
    assert [(t.payload["library_id"], t.payload["media_file_ids"], t.payload["skip_organized"]) for t in queued] == [
        (lib_id, [cd1], True)
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_last_part_scraped_with_mismatch_holds_whole_copy(repo: Repository, tmp_path: Path) -> None:
    """凑齐后片长不符: 建审核拦整份副本, 不补排."""
    _, cd1, cd2 = await _half_scraped(repo, tmp_path / "lib", 120)
    result = await _scrape_handler(repo, "SSS-001", 120).handle(
        ScrapePayload(number="SSS-001", media_file_id=cd2, use_cache=set())
    )
    assert result.success
    review = await _dur(repo, cd1)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert await repo.list_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.ORGANIZE]) == []
    for media_id in (cd1, cd2):
        media = await repo.get_media_file(media_id)
        assert media is not None and await identity_gate(repo, media) is not None


# --- 改番号重刮: 旧影片那边少了一段, 也核对 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_renumber_rescrape_rechecks_previous_film(repo: Repository, tmp_path: Path) -> None:
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), write_nfo=False)
    old = await repo.upsert_metadata(number="RRR-001", title="T", runtime=60)
    assert lib.id is not None and old.id is not None
    ids = []
    for index in (1, 2):
        media = await repo.create_media_file(
            lib.id, path=str(tmp_path / f"RRR-001-cd{index}.mp4"), metadata_id=old.id, duration=30 * MIN
        )
        assert media.id is not None
        ids.append(media.id)
    await check_durations(repo, DEFAULT)
    assert await _dur(repo, ids[0]) is None  # 两段合计 60 分, 相符

    # cd2 其实是另一部 (30 分): 改番号重刮后挂到新影片, 旧影片只剩 cd1 (30 / 60 分) 要转为不符.
    result = await _scrape_handler(repo, "RRR-002", 30).handle(
        ScrapePayload(number="RRR-002", media_file_id=ids[1], use_cache=set())
    )
    assert result.success
    moved = await repo.get_media_file(ids[1])
    assert moved is not None and moved.metadata_id != old.id
    review = await _dur(repo, ids[0])
    assert review is not None and review.status is IdentityReviewStatus.PENDING and review.metadata_id == old.id


# --- 其余 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_review_records_task_group_and_confirm_returns_to_it(repo: Repository, tmp_path: Path) -> None:
    """任务里新建的片长审核记下所在的请求分组; 补排的整理是自动整理 (skip_organized) 并回到那一组."""
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), auto_organize=True
    )
    meta = await repo.upsert_metadata(number="GGG-001", runtime=120)
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id,
        path=str(tmp_path / "GGG-001.mp4"),
        metadata_id=meta.id,
        duration=30 * MIN,
        status=MediaFileStatus.SCRAPED,
    )
    assert media.id is not None
    group = await repo.create_task_group(TaskGroupKind.SUBMIT)
    token = current_group_id.set(group.id)
    try:
        await check_durations(repo, DEFAULT)
    finally:
        current_group_id.reset(token)
    review = await _dur(repo, media.id)
    assert review is not None and review.group_id == group.id

    task_ids = await duration_review.enqueue_organize_for_files(repo, [media.id], group_id=review.group_id)
    task = await repo.get_task(task_ids[0])
    assert task is not None and task.group_id == group.id and task.payload["skip_organized"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_unjudgeable_keeps_pending_and_ambiguous_alike(repo: Repository, tmp_path: Path) -> None:
    """任一段时长缺失 (不判) 与相符分开: 待审不撤、不补排."""
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), auto_organize=True
    )
    meta = await repo.upsert_metadata(number="UUU-001", runtime=120)
    assert lib.id is not None and meta.id is not None
    ids = []
    for index in (1, 2):
        media = await repo.create_media_file(
            lib.id,
            path=str(tmp_path / f"UUU-001-cd{index}.mp4"),
            metadata_id=meta.id,
            duration=30 * MIN,
            status=MediaFileStatus.SCRAPED,
        )
        assert media.id is not None
        ids.append(media.id)
    await check_durations(repo, DEFAULT)
    assert await _dur(repo, ids[0]) is not None
    await repo.update_media_file(ids[1], duration=None)  # 内容换了, 新时长还没读出
    summary = await check_durations(repo, DEFAULT, [meta.id])
    assert (summary.cleared, summary.organize_tasks) == (0, [])
    review = await _dur(repo, ids[0])
    assert review is not None and review.status is IdentityReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_requeue_after_withdraw_is_logged_not_raised(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), auto_organize=True
    )
    meta = await repo.upsert_metadata(number="WWW-001", runtime=100)
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id,
        path=str(tmp_path / "WWW-001.mp4"),
        metadata_id=meta.id,
        duration=130 * MIN,
        status=MediaFileStatus.SCRAPED,
    )
    assert media.id is not None
    await check_durations(repo, DEFAULT)
    await repo.update_media_file(media.id, duration=100 * MIN)

    async def boom(*_args: object, **_kwargs: object) -> list[int]:
        raise RuntimeError("queue down")

    monkeypatch.setattr(duration_review, "enqueue_organize_for_files", boom)
    summary = await check_durations(repo, DEFAULT)
    assert (summary.cleared, summary.organize_tasks) == (1, [])


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_video_info_survives_duration_check_error(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from amane.parsing import VideoSize

    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    meta = await repo.upsert_metadata(number="VVV-001", runtime=100)
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(tmp_path / "VVV-001.mp4"), metadata_id=meta.id, duration=100 * MIN
    )

    async def probe(_path: Path) -> VideoSize:
        return VideoSize(width=1920, height=1080, frame_rate=25.0, duration=130 * MIN)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr("amane.handlers._common.probe_video_size", probe)
    monkeypatch.setattr("amane.handlers._common.check_durations", boom)
    size = await refresh_video_info(repo, media, DEFAULT)
    assert size is not None and media.duration == 130 * MIN  # 时长照常写回, 核对出错不让这一项失败
