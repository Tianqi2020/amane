"""清除整理后留下的旧文件: 整理记录、预览、任务、开关拦截与整理里的自动清除."""

from __future__ import annotations

import asyncio
import csv
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane import task_issues
from amane.config import HotSettings, LegacyCleanupConfig, NfoConfig
from amane.db.models import MediaFileStatus
from amane.enums import MoveMode
from amane.handlers import (
    DISABLED_MESSAGE,
    LegacyCleanupHandler,
    LegacyCleanupPayload,
    LegacyCleanupStore,
    LibraryTaskLocks,
    OrganizeHandler,
    OrganizePayload,
    build_preview,
    legacy_cleanup,
)
from amane.handlers.legacy_cleanup import backfill_history_from_worklog
from amane.handlers.models import LegacyCleanupResult, OrganizeResult
from amane.library import (
    TRASH_DIRNAME,
    RestoreItem,
    RestoreOutcome,
    TrashBatch,
    TrashBatchKind,
    list_image_trash,
    restore_from_trash,
)
from amane.library.rules import WORK_LOG_FILENAME
from amane.organize.legacy_cleanup import LegacySkipReason
from tests.helpers import LOAD_TOLERANT_TIMEOUT, wait_until

if TYPE_CHECKING:
    from amane.db.models import Library
    from amane.db.repository import Repository
    from amane.media import ResourceStore

OLD = (datetime.now(UTC) - timedelta(days=30)).timestamp()
NUMBER = "AARM-165"
LEGACY_NAMES = (
    "AARM-165.nfo",
    "AARM-165-poster.jpg",
    "AARM-165-thumb.jpg",
    "AARM-165-fanart.jpg",
    "AARM-165-trailer.mp4",
    "AARM-165-320-10.bif",
    "AARM-165-mediainfo.xml",
    "poster.jpg",
    "movie.nfo",
)


def _hot(*, enabled: bool = True, after_organize: bool = False, remove_empty_dirs: bool = True) -> HotSettings:
    return HotSettings(
        nfo=NfoConfig(gate_disabled_kinds=["actor_unscraped"]),
        legacy_cleanup=LegacyCleanupConfig(
            enabled=enabled, after_organize=after_organize, remove_empty_dirs=remove_empty_dirs
        ),
    )


def _old(path: Path, content: bytes = b"old") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (OLD, OLD))
    return path


class _Env:
    """源库 (整理去向: 已整理库) + 一部已刮削的片, 源目录里带着旧刮削器留下的文件."""

    def __init__(self, repo: Repository, store: ResourceStore, tmp: Path) -> None:
        self.repo = repo
        self.store = store
        self.tmp = tmp
        self.src_root = tmp / "src"
        self.done_root = tmp / "done"
        self.data_dir = tmp / "data"
        self.locks = LibraryTaskLocks()
        self.previews = LegacyCleanupStore()
        self.src: Library
        self.done: Library
        self.media_id = 0

    async def build(self, *, in_place: bool = False, move_mode: MoveMode = MoveMode.MOVE) -> None:
        self.src_root.mkdir()
        self.done_root.mkdir()
        if in_place:
            self.src = await self.repo.create_library(
                name="源库",
                path=str(self.src_root),
                video_template="{number}/{number}.{ext}",
                write_nfo=True,
                move_mode=move_mode,
            )
            self.done = self.src
        else:
            self.done = await self.repo.create_library(
                name="已整理", path=str(self.done_root), video_template="{number}/{number}.{ext}", write_nfo=True
            )
            self.src = await self.repo.create_library(
                name="源库",
                path=str(self.src_root),
                video_template="{number}/{number}.{ext}",
                write_nfo=False,
                organize_target_id=self.done.id,
                move_mode=move_mode,
            )

    async def add_film(self, folder: str = "AARM-165", number: str = NUMBER, stem: str | None = None) -> int:
        stem = stem or number
        video = _old(self.src_root / folder / f"{stem}.mp4", b"video")
        meta = await self.repo.upsert_metadata(number=number, studio="S1")
        media = await self.repo.create_media_file(
            self.src.id or 0,
            path=str(video),
            number=number,
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta.id,
        )
        assert media.id is not None
        self.media_id = media.id
        return media.id

    def leave_legacy(self, folder: str = "AARM-165", names: tuple[str, ...] = LEGACY_NAMES) -> Path:
        directory = self.src_root / folder
        for name in names:
            _old(directory / name)
        _old(directory / "extrafanart" / "fanart1.jpg")
        return directory

    async def organize(self, hot: HotSettings, *, data_dir: Path | None = ...) -> OrganizeResult:  # type: ignore[assignment]
        handler = OrganizeHandler(
            self.repo,
            hot,
            self.store,
            None,
            library_locks=self.locks,
            data_dir=self.data_dir if data_dir is ... else data_dir,
        )
        result = await handler.handle(OrganizePayload(library_id=self.src.id or 0, path=str(self.src_root)))
        assert result.success is True, result.error
        assert result.result is not None
        return result.result

    def handler(self, hot: HotSettings) -> LegacyCleanupHandler:
        return LegacyCleanupHandler(self.repo, self.previews, hot, data_dir=self.data_dir, library_locks=self.locks)

    async def preview(self, hot: HotSettings):
        return await build_preview(self.repo, self.src, hot, store=self.previews)

    async def run(self, hot: HotSettings, preview_id: str, include: list[int] | None = None) -> LegacyCleanupResult:
        """``include`` 缺省时选中预览里的全部影片."""
        if include is None:
            preview = self.previews.get(preview_id)
            include = [plan.inputs.media_file_id for plan in preview.plans] if preview is not None else []
        result = await self.handler(hot).handle(
            LegacyCleanupPayload(library_id=self.src.id or 0, preview_id=preview_id, include=include)
        )
        assert result.success is True, result.error
        assert result.result is not None
        return result.result


@pytest.fixture
def env(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> _Env:
    return _Env(repo, resource_store, tmp_path)


# --- 整理记录 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_leaves_a_persistent_history_row(env: _Env) -> None:
    await env.build()
    media_id = await env.add_film()
    source = (await env.repo.get_media_file(media_id)).path  # type: ignore[union-attr]
    await env.organize(_hot(enabled=False))

    rows = await env.repo.list_organize_history(media_file_id=media_id)
    assert len(rows) == 1
    (row,) = rows
    assert row.source_path == source
    assert Path(row.dest_path) == env.done_root / NUMBER / f"{NUMBER}.mp4"
    assert row.source_library_id == env.src.id and row.dest_library_id == env.done.id
    assert row.number == NUMBER and row.metadata_id is not None
    assert row.cleaned_at is None and row.backfilled is False
    # 整理意图已清除, 记录仍在
    assert await env.repo.get_organize_intent(media_id) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_without_a_path_change_leaves_no_history(env: _Env) -> None:
    await env.build(in_place=True)
    video = _old(env.src_root / NUMBER / f"{NUMBER}.mp4", b"video")
    meta = await env.repo.upsert_metadata(number=NUMBER)
    media = await env.repo.create_media_file(
        env.src.id or 0, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    await env.organize(_hot(enabled=False))
    assert media.id is not None
    assert await env.repo.list_organize_history(media_file_id=media.id) == []


# --- 预览与执行 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_preview_then_execute_moves_into_trash_and_can_be_restored(env: _Env) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy()
    hot = _hot()
    await env.organize(hot)
    assert directory.is_dir()  # 整理自己的清理只管腾空的目录; 旧文件还在, 目录不空

    preview = await env.preview(hot)
    assert [plan.inputs.number for plan in preview.plans] == [NUMBER]
    assert preview.reported == []
    names = sorted(item.path.name for item in preview.plans[0].files)
    assert names == sorted([*LEGACY_NAMES, "fanart1.jpg"])

    result = await env.run(hot, preview.preview_id)
    assert (result.films, result.moved, result.failed, result.skipped) == (1, len(names), 0, 0)
    assert result.dirs_removed == 2 and len(result.batches) == 1  # extrafanart 与番号文件夹
    assert not directory.exists() and env.src_root.is_dir()
    # 成品原封不动
    assert (env.done_root / NUMBER / f"{NUMBER}.mp4").read_bytes() == b"video"
    assert (env.done_root / NUMBER / f"{NUMBER}.nfo").is_file()
    # 旧 NFO 留底: 三份内容相同的 .nfo 只存一份 + 索引
    kept = list((env.data_dir / "legacy_files" / "nfo").glob("*.nfo"))
    assert len(kept) == 1
    index_lines = (env.data_dir / "legacy_files" / "index.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(index_lines) == 2  # AARM-165.nfo 与 movie.nfo
    # 已记为清除: 再预览没有东西
    again = await env.preview(hot)
    assert again.plans == [] and again.reported == []
    rows = await env.repo.list_organize_history(media_file_id=env.media_id)
    assert rows[0].cleaned_at is not None and rows[0].cleanup_batch == result.batches[0]
    # 回收目录里列得出来, 整批还原
    listing = await list_image_trash(env.src_root)
    assert [b.manifest.kind for b in listing.batches] == [TrashBatchKind.LEGACY_CLEANUP]
    restored = await restore_from_trash(
        env.src_root,
        [RestoreItem(batch=listing.batches[0].name, path=e.path) for e in listing.batches[0].entries],
        TrashBatch.start(TrashBatchKind.RESTORE),
    )
    assert {r.outcome for r in restored} == {RestoreOutcome.RESTORED}
    assert sorted(p.name for p in directory.rglob("*") if p.is_file()) == sorted([*LEGACY_NAMES, "fanart1.jpg"])


@pytest.mark.asyncio(loop_scope="function")
async def test_disabled_setting_blocks_the_task_and_touches_nothing(env: _Env) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy()
    await env.organize(_hot())
    preview = await env.preview(_hot())

    result = await env.handler(_hot(enabled=False)).handle(
        LegacyCleanupPayload(library_id=env.src.id or 0, preview_id=preview.preview_id, include=[])
    )
    assert result.success is False and result.error == DISABLED_MESSAGE
    assert (directory / "AARM-165.nfo").exists()
    assert preview.executed is False
    # 默认设置整体关闭
    assert HotSettings().legacy_cleanup.model_dump() == {
        "enabled": False,
        "after_organize": False,
        "remove_empty_dirs": True,
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_task_is_limited_to_the_preview_and_single_use(env: _Env) -> None:
    await env.build()
    await env.add_film()
    env.leave_legacy()
    hot = _hot()
    await env.organize(hot)
    preview = await env.preview(hot)
    handler = env.handler(hot)

    unknown = await handler.handle(LegacyCleanupPayload(library_id=env.src.id or 0, preview_id="nope", include=[]))
    assert unknown.success is False and "预览不存在" in (unknown.error or "")
    other = await handler.handle(
        LegacyCleanupPayload(library_id=env.done.id or 0, preview_id=preview.preview_id, include=[])
    )
    assert other.success is False and "不一致" in (other.error or "")
    expired = LegacyCleanupStore(now=lambda: datetime.now(UTC) + timedelta(hours=2))
    expired.put(preview)
    gone = await LegacyCleanupHandler(env.repo, expired, hot).handle(
        LegacyCleanupPayload(library_id=env.src.id or 0, preview_id=preview.preview_id, include=[])
    )
    assert gone.success is False and "过期" in (gone.error or "")

    await env.run(hot, preview.preview_id)
    twice = await handler.handle(
        LegacyCleanupPayload(library_id=env.src.id or 0, preview_id=preview.preview_id, include=[])
    )
    assert twice.success is False and "已经执行过" in (twice.error or "")


@pytest.mark.asyncio(loop_scope="function")
async def test_excluded_films_are_left_alone(env: _Env) -> None:
    await env.build()
    await env.add_film("AARM-165", "AARM-165")
    keep_dir = env.leave_legacy("AARM-165")
    go_id = await env.add_film("BBBB-001", "BBBB-001")
    go_dir = env.src_root / "BBBB-001"
    for name in ("BBBB-001.nfo", "BBBB-001-poster.jpg"):
        _old(go_dir / name)
    hot = _hot()
    await env.organize(hot)
    preview = await env.preview(hot)
    assert [p.inputs.number for p in preview.plans] == ["AARM-165", "BBBB-001"]

    result = await env.run(hot, preview.preview_id, include=[go_id])
    assert (result.films, result.excluded) == (1, 1)
    assert (keep_dir / "AARM-165.nfo").exists()
    assert not go_dir.exists()
    rows = {r.number: r for r in await env.repo.list_organize_history_by_source_library(env.src.id or 0)}
    assert rows["AARM-165"].cleaned_at is None and rows["BBBB-001"].cleaned_at is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_files_changed_after_preview_are_skipped_and_reported(env: _Env) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo", "AARM-165-poster.jpg", "AARM-165-thumb.jpg"))
    hot = _hot()
    await env.organize(hot)
    preview = await env.preview(hot)
    (directory / "AARM-165-poster.jpg").write_bytes(b"the user replaced this one")
    (directory / "AARM-165-thumb.jpg").unlink()

    result = await env.run(hot, preview.preview_id)
    assert result.moved == 2  # nfo + fanart1.jpg
    assert {s.reason for s in result.skips} == {LegacySkipReason.CHANGED.value}
    assert result.skipped == 2
    assert (directory / "AARM-165-poster.jpg").read_bytes() == b"the user replaced this one"
    # 没清干净的片不记为已清除, 下次预览还会报告
    rows = await env.repo.list_organize_history(media_file_id=env.media_id)
    assert rows[0].cleaned_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_film_level_gates_report_without_touching_files(env: _Env) -> None:
    """成品核对 (视频、新 NFO)、源视频已不在、记录是否过期: 任何一条不通过, 整部片都不动."""
    await env.build()
    await env.add_film("AARM-165", "AARM-165")
    env.leave_legacy("AARM-165", ("AARM-165.nfo",))
    await env.add_film("BBBB-001", "BBBB-001")
    _old(env.src_root / "BBBB-001" / "BBBB-001.nfo")
    moved_id = await env.add_film("CCCC-001", "CCCC-001")
    _old(env.src_root / "CCCC-001" / "CCCC-001.nfo")
    hot = _hot()
    await env.organize(hot)
    # BBBB-001: 新 NFO 被人删了; CCCC-001: 库里的路径之后又变了
    (env.done_root / "BBBB-001" / "BBBB-001.nfo").unlink()
    await env.repo.update_media_file_path(moved_id, str(env.done_root / "elsewhere.mp4"))
    preview = await env.preview(hot)
    assert [p.inputs.number for p in preview.plans] == ["AARM-165"]
    reasons = {p.inputs.number: p.film_skip for p in preview.reported}
    assert reasons == {"BBBB-001": LegacySkipReason.NFO_MISSING, "CCCC-001": LegacySkipReason.NOT_CURRENT}
    await env.run(hot, preview.preview_id)
    assert (env.src_root / "BBBB-001" / "BBBB-001.nfo").exists()
    assert (env.src_root / "CCCC-001" / "CCCC-001.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_source_video_back_at_the_source_path_blocks_cleanup(env: _Env) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo",))
    hot = _hot()
    await env.organize(hot)
    _old(directory / "AARM-165.mp4", b"another copy")  # 用户又把视频放回了源路径
    preview = await env.preview(hot)
    assert preview.plans == []
    assert [(p.film_skip, p.inputs.number) for p in preview.reported] == [
        (LegacySkipReason.SOURCE_VIDEO_PRESENT, NUMBER)
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_files_added_after_organizing_and_leftover_subtitles_are_reported_not_moved(env: _Env) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo",))
    hot = _hot()
    await env.organize(hot)
    _old(directory / "AARM-165.chs.srt", b"sub")  # 整理没带走的残留字幕
    # 整理之后用户又放进来的海报
    fresh = directory / "AARM-165-poster.jpg"
    fresh.write_bytes(b"new")
    future = (datetime.now(UTC) + timedelta(days=1)).timestamp()
    os.utime(fresh, (future, future))

    preview = await env.preview(hot)
    (plan,) = preview.plans
    assert sorted(item.path.name for item in plan.files) == ["AARM-165.nfo", "fanart1.jpg"]
    assert {(s.path.name if s.path else "", s.reason) for s in plan.skips} == {
        ("AARM-165-poster.jpg", LegacySkipReason.NEWER),
        ("AARM-165.chs.srt", LegacySkipReason.SUBTITLE_LEFT),
    }
    await env.run(hot, preview.preview_id)
    assert fresh.read_bytes() == b"new" and (directory / "AARM-165.chs.srt").exists()
    assert directory.is_dir()  # 里面还有不动的文件, 目录保留


# --- 整理里的自动清除 ---


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("hot", "cleaned"),
    [
        pytest.param(_hot(enabled=False, after_organize=True), False, id="enabled_off"),
        pytest.param(_hot(enabled=True, after_organize=False), False, id="after_organize_off"),
        pytest.param(_hot(enabled=True, after_organize=True), True, id="both_on"),
    ],
)
async def test_auto_cleanup_only_runs_when_both_switches_are_on(env: _Env, hot: HotSettings, cleaned: bool) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy()
    result = await env.organize(hot)
    assert result.organized == 1
    if cleaned:
        assert not directory.exists()
        assert result.legacy_cleaned == len(LEGACY_NAMES) + 1 and result.legacy_cleanup_problems == 0
        rows = await env.repo.list_organize_history(media_file_id=env.media_id)
        assert rows[0].cleaned_at is not None
        notes = [r["说明"] for r in _records(env.done_root)]
        assert any("已清除旧文件" in note for note in notes)
    else:
        assert (directory / "AARM-165.nfo").exists()
        assert (result.legacy_cleaned, result.legacy_cleanup_problems) == (0, 0)
        assert not (env.src_root / TRASH_DIRNAME).exists()


def _records(root: Path) -> list[dict[str, str]]:
    with (root / WORK_LOG_FILENAME).open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_cleanup_failure_does_not_fail_the_organize(env: _Env) -> None:
    """旧 NFO 没法留底 (没有数据目录): 这个 NFO 不挪, 其余照清, 整理照常成功, 说明里写出来."""
    await env.build()
    await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo", "AARM-165-poster.jpg"))
    result = await env.organize(_hot(after_organize=True), data_dir=None)
    assert result.organized == 1 and result.failed == 0
    assert result.legacy_cleanup_problems == 1 and result.legacy_cleaned >= 1
    assert (directory / "AARM-165.nfo").exists()
    assert not (directory / "AARM-165-poster.jpg").exists()
    (record,) = _records(env.done_root)
    assert record["结果"] == "已整理"
    assert "nfo_retain_failed" in record["说明"]
    assert (env.done_root / NUMBER / f"{NUMBER}.mp4").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_cleanup_in_place_never_removes_the_new_products(env: _Env) -> None:
    """原地整理: 源目录就是去向目录. 新 NFO 等成品留着, 旧视频名 (AARM-165-C) 的旧文件清掉."""
    await env.build(in_place=True)
    await env.add_film("AARM-165", NUMBER, stem="AARM-165-C")
    directory = env.src_root / "AARM-165"
    for name in ("AARM-165-C.nfo", "AARM-165-C-poster.jpg", "AARM-165-C-trailer.mp4"):
        _old(directory / name)
    result = await env.organize(_hot(after_organize=True))
    assert result.organized == 1 and result.legacy_cleanup_problems == 0
    assert (directory / "AARM-165.mp4").exists()
    assert (directory / "AARM-165.nfo").is_file()  # 新 NFO (成品)
    for name in ("AARM-165-C.nfo", "AARM-165-C-poster.jpg", "AARM-165-C-trailer.mp4"):
        assert not (directory / name).exists()
    assert result.legacy_cleaned == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_cleanup_uses_the_task_start_snapshot_for_shared_directories(env: _Env) -> None:
    """一个目录放两部片: 无前缀的 poster.jpg / extrafanart 不认领 (前一部片移走后后一部也不会误认)."""
    await env.build()
    shared = env.src_root / "multi"
    for number in ("AAAA-001", "BBBB-002"):
        await env.add_film("multi", number)
        _old(shared / f"{number}.nfo")
    _old(shared / "poster.jpg")
    _old(shared / "extrafanart" / "fanart1.jpg")
    result = await env.organize(_hot(after_organize=True))
    assert result.organized == 2 and result.legacy_cleaned == 2
    assert (shared / "poster.jpg").exists() and (shared / "extrafanart" / "fanart1.jpg").exists()
    assert not (shared / "AAAA-001.nfo").exists() and not (shared / "BBBB-002.nfo").exists()


# --- 补读整理记录 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_from_worklog_is_tolerant(env: _Env) -> None:
    """功能上线前整理过的片: 从去向库根的整理记录 (CSV) 补整理记录; 坏行、对不上的行跳过."""
    await env.build()
    media_id = await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo",))
    source_video = (await env.repo.get_media_file(media_id)).path  # type: ignore[union-attr]
    # 整理一次, 然后抹掉整理记录, 模拟「功能上线前整理过」.
    await env.organize(_hot(enabled=False))
    row = (await env.repo.list_organize_history(media_file_id=media_id))[0]
    from sqlalchemy import delete as sql_delete

    from amane.db.models import OrganizeHistory

    async with env.repo._write_session() as session:
        await session.exec(sql_delete(OrganizeHistory))
        await session.commit()
    assert await env.repo.list_organize_history(media_file_id=media_id) == []

    worklog = env.done_root / WORK_LOG_FILENAME
    original = worklog.read_text(encoding="utf-8-sig")
    worklog.write_text(
        original
        + "垃圾行\n"
        + "2026-01-01 00:00:00,别的库,X-1,/x/y.mp4,已整理,/x/z.mp4,\n"
        + f"not-a-time,源库,{NUMBER},{source_video},已整理,{row.dest_path},\n"
        + f"2026-01-01 00:00:00,源库,GONE-1,{source_video},已整理,{env.done_root / 'gone.mp4'},\n",
        encoding="utf-8-sig",
    )
    added = await backfill_history_from_worklog(env.repo, env.src)
    assert added == 1
    (restored,) = await env.repo.list_organize_history(media_file_id=media_id)
    assert restored.backfilled is True and restored.source_path == source_video and restored.dest_path == row.dest_path
    assert await backfill_history_from_worklog(env.repo, env.src) == 0  # 幂等

    preview = await env.preview(_hot())
    assert [p.inputs.number for p in preview.plans] == [NUMBER]
    assert directory.exists()


# --- 复核后的修正 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_other_version_in_the_source_directory_blocks_preview_and_execution(env: _Env) -> None:
    """同一部片的另一个版本还没整理: 它的旧文件不能被挪走; 预览之后才出现也一样 (持锁后重新判定)."""
    await env.build()
    await env.add_film("AARM-165", NUMBER, stem="AARM-165-C")
    directory = env.leave_legacy(names=("AARM-165-C.nfo", "AARM-165-C-poster.jpg", "poster.jpg"))
    hot = _hot()
    await env.organize(hot)

    # 预览时就在: 整部片报告, 不清除
    _old(directory / "AARM-165.mp4", b"another version")
    blocked = await env.preview(hot)
    assert blocked.plans == []
    (reported,) = blocked.reported
    assert reported.film_skip is LegacySkipReason.OTHER_VERSION_PRESENT

    # 预览时没有, 执行前才出现: 重新判定拦下, 一个文件也不动
    (directory / "AARM-165.mp4").unlink()
    preview = await env.preview(hot)
    assert len(preview.plans) == 1
    _old(directory / "AARM-165.mp4", b"another version")
    result = await env.run(hot, preview.preview_id)
    assert result.moved == 0
    assert [skip.reason for skip in result.skips] == [LegacySkipReason.OTHER_VERSION_PRESENT.value]
    assert (directory / "AARM-165-C.nfo").exists() and (directory / "poster.jpg").exists()
    rows = await env.repo.list_organize_history_by_source_library(env.src.id or 0)
    assert all(row.cleaned_at is None for row in rows)


@pytest.mark.asyncio(loop_scope="function")
async def test_only_included_films_run_and_files_changed_since_preview_are_dropped_by_the_replan(env: _Env) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo", "AARM-165-poster.jpg"))
    hot = _hot()
    await env.organize(hot)
    preview = await env.preview(hot)

    nothing = await env.run(hot, preview.preview_id, include=[])
    assert nothing.moved == 0 and nothing.excluded == 1
    assert (directory / "AARM-165.nfo").exists()

    preview = await env.preview(hot)
    (directory / "AARM-165-poster.jpg").write_bytes(b"rewritten after the preview, longer")
    result = await env.run(hot, preview.preview_id)
    assert (directory / "AARM-165-poster.jpg").exists() and not (directory / "AARM-165.nfo").exists()
    assert result.moved == 2 and result.skipped == 1  # NFO 与剧照挪走, 改写过的海报留下
    rows = await env.repo.list_organize_history_by_source_library(env.src.id or 0)
    assert rows[0].cleaned_at is None  # 有文件没清掉, 不记为已清除


@pytest.mark.asyncio(loop_scope="function")
async def test_files_that_come_back_after_a_cleanup_can_be_cleaned_again(env: _Env) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo",))
    hot = _hot()
    await env.organize(hot)
    preview = await env.preview(hot)
    await env.run(hot, preview.preview_id)
    rows = await env.repo.list_organize_history_by_source_library(env.src.id or 0)
    assert rows[0].cleaned_at is not None

    # 从回收目录还原 / 撤回: 文件回到源目录
    _old(directory / "AARM-165.nfo")
    again = await env.preview(hot)
    assert [p.inputs.number for p in again.plans] == [NUMBER]
    result = await env.run(hot, again.preview_id)
    assert result.moved == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_vanished_source_directory_counts_as_clean_and_is_not_reported(env: _Env) -> None:
    await env.build()
    await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo",))
    hot = _hot()
    await env.organize(hot)
    for child in directory.iterdir():
        if child.is_dir():
            for sub in child.iterdir():
                sub.unlink()
            child.rmdir()
        else:
            child.unlink()
    directory.rmdir()
    preview = await env.preview(hot)
    assert preview.plans == [] and preview.reported == [] and len(preview.clean_history_ids) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_cancelled_auto_cleanup_still_writes_the_worklog_row(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    await env.build()
    await env.add_film()
    env.leave_legacy(names=("AARM-165.nfo",))

    async def cancelled(*_args: object, **_kwargs: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(OrganizeHandler, "_auto_clean", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await env.organize(_hot(after_organize=True))
    (record,) = _records(env.done_root)
    assert record["结果"] == "已整理"
    assert "取消" in record["说明"]
    assert (env.done_root / NUMBER / f"{NUMBER}.mp4").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_ignores_bad_rows_and_mismatched_numbers(env: _Env) -> None:
    await env.build()
    media_id = await env.add_film()
    env.leave_legacy(names=("AARM-165.nfo",))
    source_video = (await env.repo.get_media_file(media_id)).path  # type: ignore[union-attr]
    await env.organize(_hot(enabled=False))
    row = (await env.repo.list_organize_history(media_file_id=media_id))[0]
    from sqlalchemy import delete as sql_delete

    from amane.db.models import OrganizeHistory

    async def forget() -> None:
        async with env.repo._write_session() as session:
            await session.exec(sql_delete(OrganizeHistory))
            await session.commit()

    worklog = env.done_root / WORK_LOG_FILENAME
    original = worklog.read_text(encoding="utf-8-sig")
    header = original.splitlines()[0]
    await forget()

    def write(*lines: str) -> None:
        worklog.write_text("\n".join([header, *lines]) + "\n", encoding="utf-8-sig")

    # 只有时间解析不了的行: 不收 (不能拿当前时间顶替整理时刻)
    write(f"not-a-time,源库,{NUMBER},{source_video},已整理,{row.dest_path},")
    assert await backfill_history_from_worklog(env.repo, env.src) == 0
    # 番号和影片对不上: 不收
    write(f"2026-01-01 00:00:00,源库,OTHER-1,{source_video},已整理,{row.dest_path},")
    assert await backfill_history_from_worklog(env.repo, env.src) == 0
    # 好行在前、坏行在后: 坏行盖不掉好行
    write(
        f"2026-01-01 00:00:00,源库,{NUMBER},{source_video},已整理,{row.dest_path},",
        f"not-a-time,源库,{NUMBER},{tmp_other(source_video)},已整理,{row.dest_path},",
    )
    assert await backfill_history_from_worklog(env.repo, env.src) == 1
    (restored,) = await env.repo.list_organize_history(media_file_id=media_id)
    assert restored.source_path == source_video and restored.organized_at.year == 2026


def tmp_other(path: str) -> str:
    return str(Path(path).with_name("other.mp4"))


@pytest.mark.asyncio(loop_scope="function")
async def test_unresolvable_neighbour_products_skip_the_whole_film(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """同目录另一部影片的成品路径算不出, 就无法排除成品: 这部片整个不清除, 并在预览里报告."""
    from amane.handlers import legacy_cleanup as module

    await env.build()
    await env.add_film()
    directory = env.leave_legacy(names=("AARM-165.nfo", "AARM-165-poster.jpg"))
    hot = _hot()
    await env.organize(hot)
    neighbour = _old(directory / "NEIGH-001.mp4", b"video")
    meta = await env.repo.upsert_metadata(number="NEIGH-001", studio="S1")
    await env.repo.create_media_file(
        env.src.id or 0,
        path=str(neighbour),
        number="NEIGH-001",
        status=MediaFileStatus.SCRAPED,
        metadata_id=meta.id,
    )
    original = module.resolve_companion_paths

    def fail_for_neighbour(library, metadata, video, **kwargs):
        if Path(video).name.startswith("NEIGH"):
            raise ValueError("template cannot be rendered")
        return original(library, metadata, video, **kwargs)

    monkeypatch.setattr(module, "resolve_companion_paths", fail_for_neighbour)
    preview = await env.preview(hot)
    assert preview.plans == []
    (reported,) = preview.reported
    assert reported.film_skip is LegacySkipReason.NEIGHBOUR_UNRESOLVED
    assert (directory / "AARM-165.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_products_are_rendered_with_the_film_actor_genders(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """算成品位置 (同目录各片的成品、去向 NFO) 用与整理写出同一份性别表: 模板的 {actress} 才对得上真正的成品."""
    from amane.enums import ActorGender
    from amane.handlers import legacy_cleanup as module

    await env.build(in_place=True)
    await env.add_film("AARM-165", NUMBER, stem="AARM-165-C")
    raw: dict[str, dict[str, object]] = {
        "javdb": {"actors": [{"name": "Lead", "gender": "female"}, {"name": "Guy", "gender": "male"}]}
    }
    await env.repo.upsert_metadata(number=NUMBER, studio="S1", actors=["Guy", "Lead"], raw=raw)
    _old(env.src_root / "AARM-165" / "AARM-165-C.nfo")
    await env.organize(_hot())
    seen: list[object] = []
    original = module.resolve_companion_paths

    def spy(library, metadata, video, **kwargs):
        seen.append(kwargs.get("actor_genders"))
        return original(library, metadata, video, **kwargs)

    monkeypatch.setattr(module, "resolve_companion_paths", spy)
    await env.preview(_hot())
    assert len(seen) >= 2
    assert all(isinstance(g, dict) and g.get("Guy") is ActorGender.MALE for g in seen)


async def _cancel_inside_film(
    env: _Env, monkeypatch: pytest.MonkeyPatch, *, fail: bool = False
) -> tuple[LegacyCleanupHandler, LegacyCleanupPayload, asyncio.Task]:
    """跑清除任务, 第一部挪文件的线程里停住时取消, 再放行 (``fail`` 时这一部随后出错)."""
    hot = _hot()
    preview = await env.preview(hot)
    include = [plan.inputs.media_file_id for plan in preview.plans]
    handler = env.handler(hot)
    payload = LegacyCleanupPayload(library_id=env.src.id or 0, preview_id=preview.preview_id, include=include)
    entered, release = threading.Event(), threading.Event()
    real = legacy_cleanup.execute_film

    def blocked(*args, **kwargs):
        entered.set()
        release.wait(LOAD_TOLERANT_TIMEOUT)
        if fail:
            raise OSError("network share gone")
        return real(*args, **kwargs)

    monkeypatch.setattr(legacy_cleanup, "execute_film", blocked)
    task = asyncio.create_task(task_issues.run_collecting(handler, payload))
    await wait_until(entered.is_set)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait({task}, timeout=LOAD_TOLERANT_TIMEOUT)
    return handler, payload, task


async def _cleaned_at(env: _Env, media_id: int) -> datetime | None:
    (row,) = await env.repo.list_organize_history(media_file_id=media_id)
    return row.cleaned_at


async def _organized_films(env: _Env, *numbers: str) -> dict[str, int]:
    await env.build()
    ids = {}
    for number in numbers:
        ids[number] = await env.add_film(number, number)
        env.leave_legacy(number, names=(f"{number}.nfo",))
    await env.organize(_hot())
    return ids


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_while_moving_the_last_film_is_recorded_done(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """(Q610) 挪的途中取消且后面没有别的片: 挪完、记清除、按完成记, 结果里写明取消来晚了."""
    ids = await _organized_films(env, NUMBER)

    _handler, _payload, task = await _cancel_inside_film(env, monkeypatch)

    result = task.result()
    assert result.success, result.error
    assert result.result is not None and result.result.films == 1 and result.result.batches
    assert [w.code for w in result.warnings] == ["cancel_too_late"]
    assert await _cleaned_at(env, ids[NUMBER]) is not None
    assert not (env.src_root / NUMBER / f"{NUMBER}.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_with_films_left_stops_after_the_current_one(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """(Q610) 后面还有片时取消: 手上这部做完并记清除, 任务仍记取消, 结果有已清部数和批次."""
    ids = await _organized_films(env, NUMBER, "AARM-166")

    handler, payload, task = await _cancel_inside_film(env, monkeypatch)

    assert task.cancelled()
    assert await _cleaned_at(env, ids[NUMBER]) is not None
    assert await _cleaned_at(env, ids["AARM-166"]) is None
    assert (env.src_root / "AARM-166" / "AARM-166.nfo").exists()
    partial = handler.failure_result(payload)
    assert partial is not None
    assert (partial.films, partial.moved, len(partial.batches)) == (1, 2, 1)  # 每部: NFO 和一张剧照
    (row,) = await env.repo.list_organize_history(media_file_id=ids[NUMBER])
    assert row.cleanup_batch == partial.batches[0]


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_with_a_failing_last_film_stays_cancelled(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = await _organized_films(env, NUMBER)

    handler, payload, task = await _cancel_inside_film(env, monkeypatch, fail=True)

    assert task.cancelled()
    assert await _cleaned_at(env, ids[NUMBER]) is None
    partial = handler.failure_result(payload)
    assert partial is not None and (partial.films, partial.failed) == (0, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_before_moving_moves_nothing(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = await _organized_films(env, NUMBER, "AARM-166")
    hot = _hot()
    preview = await env.preview(hot)
    handler = env.handler(hot)
    payload = LegacyCleanupPayload(
        library_id=env.src.id or 0, preview_id=preview.preview_id, include=list(ids.values())
    )
    entered = asyncio.Event()

    async def stuck(*_args: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(handler, "_replan", stuck)
    task = asyncio.create_task(task_issues.run_collecting(handler, payload))
    await asyncio.wait_for(entered.wait(), LOAD_TOLERANT_TIMEOUT)
    task.cancel()
    await asyncio.wait({task}, timeout=LOAD_TOLERANT_TIMEOUT)

    assert task.cancelled()
    for number, media_id in ids.items():
        assert (env.src_root / number / f"{number}.nfo").exists()
        assert await _cleaned_at(env, media_id) is None
    assert handler.failure_result(payload) is None


@pytest.mark.parametrize(
    ("step", "films", "done", "cleaned"),
    [
        ("execute_film", 1, True, True),  # 最后一部清到一半: 清完, 按完成记
        ("plan_history_rows", 1, True, False),  # 清除还没动手: 不再清, 整理按完成记 (Q100)
        ("execute_film", 2, False, True),  # 后面还有片: 手上这部清完并记下, 记取消
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_during_auto_cleanup(
    env: _Env, monkeypatch: pytest.MonkeyPatch, step: str, films: int, done: bool, cleaned: bool
) -> None:
    """(Q610) 整理里的自动清除: 挪了的一定记清除; 整理全做完了的任务按完成记."""
    await env.build()
    for number in (NUMBER, "AARM-166")[:films]:
        await env.add_film(number, number)
        env.leave_legacy(number, names=(f"{number}.nfo",))
    entered, release = threading.Event(), threading.Event()
    stuck = asyncio.Event()
    real = getattr(legacy_cleanup, step)

    def blocked_move(*args, **kwargs):
        entered.set()
        release.wait(LOAD_TOLERANT_TIMEOUT)
        return real(*args, **kwargs)

    async def blocked_plan(*_args, **_kwargs):
        entered.set()
        await stuck.wait()

    monkeypatch.setattr(legacy_cleanup, step, blocked_move if step == "execute_film" else blocked_plan)
    handler = OrganizeHandler(
        env.repo, _hot(after_organize=True), env.store, None, library_locks=env.locks, data_dir=env.data_dir
    )
    payload = OrganizePayload(library_id=env.src.id or 0, path=str(env.src_root))
    task = asyncio.create_task(task_issues.run_collecting(handler, payload))
    await wait_until(entered.is_set)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait({task}, timeout=LOAD_TOLERANT_TIMEOUT)

    assert task.cancelled() is not done
    rows = await env.repo.list_organize_history_by_source_library(env.src.id or 0)
    assert [row.cleaned_at is not None for row in rows] == [cleaned]
    (first, *_) = _records(env.done_root)
    if done:
        result = task.result().result
        assert result is not None and result.cancelled_after_finish
        assert (result.legacy_cleaned > 0) is cleaned
        assert result.legacy_cleanup_problems == (0 if cleaned else 1)
        assert ("已清除旧文件" if cleaned else "任务取消") in first["说明"]


@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_submitted_twice_keeps_each_task_its_own_progress(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q610) 同一份预览提交两次: 排在后面、什么都没做的那个取消时, 拿不到前一个的进度."""
    await _organized_films(env, NUMBER, "AARM-166")
    hot = _hot()
    preview = await env.preview(hot)
    include = [plan.inputs.media_file_id for plan in preview.plans]
    handler = env.handler(hot)
    payload = LegacyCleanupPayload(library_id=env.src.id or 0, preview_id=preview.preview_id, include=include)
    again = payload.model_copy()
    entered, release = threading.Event(), threading.Event()
    real = legacy_cleanup.execute_film

    def blocked(*args, **kwargs):
        entered.set()
        release.wait(LOAD_TOLERANT_TIMEOUT)
        return real(*args, **kwargs)

    monkeypatch.setattr(legacy_cleanup, "execute_film", blocked)
    first = asyncio.create_task(task_issues.run_collecting(handler, payload))
    await wait_until(entered.is_set)
    second = asyncio.create_task(task_issues.run_collecting(handler, again))
    await asyncio.sleep(0.2)
    second.cancel()
    await asyncio.wait({second}, timeout=LOAD_TOLERANT_TIMEOUT)
    assert second.cancelled()
    assert handler.failure_result(again) is None

    first.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait({first}, timeout=LOAD_TOLERANT_TIMEOUT)
    partial = handler.failure_result(payload)
    assert partial is not None and partial.films == 1
