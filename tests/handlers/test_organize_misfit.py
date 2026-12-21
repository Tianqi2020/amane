"""ORGANIZE 整理到别的库: 去向库的布局、记录回写、工作文件、中断续跑与测试模式撤回."""

import csv
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import Library, MediaFileStatus
from amane.enums import LibrarySeriesKind
from amane.handlers import (
    LibraryTaskLocks,
    OrganizeHandler,
    OrganizePayload,
    TestModeUndoHandler,
    TestModeUndoPayload,
)
from amane.handlers.models import OrganizeResult
from amane.library.journal import ChangeJournal
from amane.library.rules import WORK_LOG_FILENAME, WORK_PROGRESS_FILENAME
from tests.helpers import tree_snapshot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

SERIES_TEMPLATE = "{series}/{number}/{number}.{ext}"
SINGLE_TEMPLATE = "{number}/{number}.{ext}"


class _Env:
    """源库 (单集库) 与两个暂存库: 已整理库按单集结构, 待移入库按系列结构."""

    def __init__(self, repo: Repository, store: ResourceStore, tmp_path: Path) -> None:
        self.repo = repo
        self.store = store
        self.tmp = tmp_path
        self.src_root = tmp_path / "src"
        self.done_root = tmp_path / "done"
        self.pending_root = tmp_path / "pending"
        self.locks = LibraryTaskLocks()
        self.src_id = 0
        self.done_id = 0
        self.pending_id = 0

    async def build(
        self,
        *,
        kind: LibrarySeriesKind = LibrarySeriesKind.SINGLE,
        organize_to_done: bool = True,
        src_template: str = "ZZZ/{number}.{ext}",
    ) -> None:
        with_misfit = kind is not LibrarySeriesKind.NONE
        for root in (self.src_root, self.done_root, self.pending_root):
            root.mkdir()
        done = await self.repo.create_library(
            name="已整理", path=str(self.done_root), video_template=SINGLE_TEMPLATE, write_nfo=True
        )
        pending = await self.repo.create_library(
            name="待移入", path=str(self.pending_root), video_template=SERIES_TEMPLATE, write_nfo=True
        )
        assert done.id is not None and pending.id is not None
        self.done_id, self.pending_id = done.id, pending.id
        src = await self.repo.create_library(
            name="源库",
            path=str(self.src_root),
            video_template=src_template,
            write_nfo=False,
            series_kind=kind,
            organize_target_id=self.done_id if organize_to_done else None,
            misfit_target_id=self.pending_id if with_misfit else None,
        )
        assert src.id is not None
        self.src_id = src.id

    async def add(
        self, rel: str, number: str, *, series: str | None = None, scraped: bool = True, lone: bool = False
    ) -> int:
        """``series`` 默认当成已激活的系列 (再写一部同系列的兄弟条目凑够 2 部); ``lone=True`` 只有这 1 部 (未成系列)."""
        path = self.src_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"v")
        meta_id = None
        if scraped:
            meta = await self.repo.upsert_metadata(number=number, series=series)
            meta_id = meta.id
            if series and series.strip() and not lone:
                await self.repo.upsert_metadata(number=f"{number}-SIB", series=series)
        media = await self.repo.create_media_file(
            self.src_id,
            path=str(path),
            number=number,
            status=MediaFileStatus.SCRAPED if scraped else MediaFileStatus.PENDING,
            metadata_id=meta_id,
        )
        assert media.id is not None
        return media.id

    async def organize(self) -> OrganizeResult:
        handler = OrganizeHandler(self.repo, HotSettings(), self.store, None, library_locks=self.locks)
        result = await handler.handle(OrganizePayload(library_id=self.src_id, path=str(self.src_root)))
        assert result.success is True, result.error
        assert result.result is not None
        return result.result

    def records(self, root: Path) -> list[dict[str, str]]:
        with (root / WORK_LOG_FILENAME).open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))


@pytest.fixture
def env(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> _Env:
    return _Env(repo, resource_store, tmp_path)


@pytest.mark.asyncio(loop_scope="function")
async def test_single_library_sorts_into_staging_libraries(env: _Env) -> None:
    await env.build()
    series_id = await env.add("loose/S-001.mp4", "S-001", series="ABC系列")
    single_id = await env.add("x/N-001.mp4", "N-001")
    blank_id = await env.add("y/N-003.mp4", "N-003", series="　 ")
    unscraped_id = await env.add("U-001.mp4", "U-001", scraped=False)
    trailer_id = await env.add("N-009-trailer.mp4", "N-009")
    # 去向上已被占用: 记为目标已存在, 留在原处.
    occupied_id = await env.add("o/N-002.mp4", "N-002")
    (env.done_root / "N-002").mkdir()
    (env.done_root / "N-002" / "N-002.mp4").write_bytes(b"other")

    result = await env.organize()

    assert (result.organized, result.misfit, result.conflicted, result.skipped, result.failed) == (2, 1, 1, 2, 0)
    pending_video = env.pending_root / "ABC系列" / "S-001" / "S-001.mp4"
    assert pending_video.read_bytes() == b"v"
    assert (pending_video.with_suffix(".nfo")).exists()  # 去向库的 write_nfo, 不是源库的
    assert (env.done_root / "N-001" / "N-001.mp4").exists()
    assert (env.done_root / "N-003" / "N-003.mp4").exists()
    assert not (env.src_root / "ZZZ").exists()  # 源库自己的模板没有用
    # 腾空的目录按本库根剪掉, 没动的留着.
    assert not (env.src_root / "loose").exists() and not (env.src_root / "x").exists()
    assert (env.src_root / "o" / "N-002.mp4").exists() and (env.src_root / "U-001.mp4").exists()

    moved = {
        series_id: (env.pending_id, pending_video),
        single_id: (env.done_id, env.done_root / "N-001" / "N-001.mp4"),
        blank_id: (env.done_id, env.done_root / "N-003" / "N-003.mp4"),
    }
    for media_id, (library_id, path) in moved.items():
        row = await env.repo.get_media_file(media_id)
        assert row is not None
        assert (row.library_id, row.path) == (library_id, str(path))
    for media_id in (unscraped_id, trailer_id, occupied_id):
        row = await env.repo.get_media_file(media_id)
        assert row is not None and row.library_id == env.src_id

    # 工作文件写在整理到的库根, 暂存库的另一个库根没有.
    assert not (env.pending_root / WORK_LOG_FILENAME).exists()
    assert not (env.src_root / WORK_LOG_FILENAME).exists()
    assert (env.done_root / WORK_LOG_FILENAME).read_bytes().startswith(b"\xef\xbb\xbf")
    rows = env.records(env.done_root)
    by_result = {row["结果"]: row for row in rows}
    assert len(rows) == 6 and set(rows[0]) == {"时间", "来源库", "番号", "原路径", "结果", "新路径", "说明"}
    assert {row["结果"] for row in rows} == {"已整理", "纠错移出", "未刮削跳过", "规则跳过", "目标已存在"}
    assert [row["结果"] for row in rows].count("已整理") == 2
    misfit_row = by_result["纠错移出"]
    assert (misfit_row["来源库"], misfit_row["番号"], misfit_row["新路径"]) == ("源库", "S-001", str(pending_video))
    assert misfit_row["原路径"] == str(env.src_root / "loose" / "S-001.mp4") and "待移入" in misfit_row["说明"]
    assert by_result["目标已存在"]["新路径"] == str(env.done_root / "N-002" / "N-002.mp4")

    progress = (env.done_root / WORK_PROGRESS_FILENAME).read_text(encoding="utf-8")
    assert "已整理: 2" in progress and "纠错移出: 1" in progress and "本库还剩 3 条记录" in progress
    assert f"未刮削\t{env.src_root / 'U-001.mp4'}" in progress
    assert f"已刮削待处理\t{env.src_root / 'o' / 'N-002.mp4'}" in progress
    assert str(pending_video) not in progress

    # 中断后重跑: 只有留在原库的 3 条再被处理, 已经移走的不会再出现在记录里.
    again = await env.organize()
    assert (again.organized, again.misfit, again.conflicted, again.skipped) == (0, 0, 1, 2)
    rerun = env.records(env.done_root)[len(rows) :]
    assert sorted(row["结果"] for row in rerun) == ["未刮削跳过", "目标已存在", "规则跳过"]
    assert {row["原路径"] for row in rerun} == {
        str(env.src_root / "U-001.mp4"),
        str(env.src_root / "N-009-trailer.mp4"),
        str(env.src_root / "o" / "N-002.mp4"),
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_series_library_direction_and_custom_folder_singles(env: _Env) -> None:
    """系列库里的单集片 (含 (自定义) 文件夹里的, 用户 12-18 定按单集片处理) 都进「纠错到」库."""
    await env.build(kind=LibrarySeriesKind.SERIES, organize_to_done=False, src_template=SERIES_TEMPLATE)
    # 系列库的纠错库收单集片, 按单集布局 (原先这里沿用系列布局, 单集片落进了 Unknown 文件夹).
    async with env.repo._write_session() as session:
        pending = await session.get(Library, env.pending_id)
        assert pending is not None
        pending.video_template = SINGLE_TEMPLATE
        session.add(pending)
        await session.commit()
    series_id = await env.add("ABC系列/S-001/S-001.mp4", "S-001", series="ABC系列")
    single_id = await env.add("N-001/N-001.mp4", "N-001")
    exempt_id = await env.add("(自定义)合集/N-002/N-002.mp4", "N-002")
    full_width_id = await env.add("A/（自定义）合集/N-004.mp4", "N-004", series=" ")

    result = await env.organize()

    assert (result.misfit, result.failed, result.conflicted) == (3, 0, 0)
    assert (env.pending_root / "N-001" / "N-001.mp4").exists()
    assert (env.pending_root / "N-002" / "N-002.mp4").exists()
    assert (env.pending_root / "N-004" / "N-004.mp4").exists()
    assert not (env.pending_root / "Unknown").exists() and not (env.src_root / "Unknown").exists()
    # 系列库的放错片 (单集片) 进「纠错到」库.
    for media_id in (single_id, exempt_id, full_width_id):
        row = await env.repo.get_media_file(media_id)
        assert row is not None and row.library_id == env.pending_id
    kept = await env.repo.get_media_file(series_id)
    assert kept is not None and kept.library_id == env.src_id
    # 没设「整理到」: 工作文件写在本库根.
    assert not (env.done_root / WORK_LOG_FILENAME).exists()
    rows = env.records(env.src_root)
    assert [r["结果"] for r in rows].count("纠错移出") == 3 and (env.src_root / WORK_PROGRESS_FILENAME).exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_no_targets_keeps_old_behaviour_and_writes_no_work_files(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    video = root / "in" / "N-001.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"v")
    lib = await repo.create_library(name="t", path=str(root), video_template=SINGLE_TEMPLATE, write_nfo=False)
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="N-001", series="系列")
    media = await repo.create_media_file(
        lib.id, path=str(video), number="N-001", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    handler = OrganizeHandler(repo, HotSettings(), resource_store, None, safe_dirs=None)

    outcome = await handler.handle(OrganizePayload(library_id=lib.id, path=str(root)))

    assert outcome.result is not None and (outcome.result.organized, outcome.result.misfit) == (1, 0)
    moved = await repo.get_media_file(media.id)  # type: ignore[arg-type]
    assert moved is not None and (moved.library_id, moved.path) == (lib.id, str(root / "N-001" / "N-001.mp4"))
    assert sorted(p.name for p in root.iterdir()) == ["N-001"]


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_target_directory_fails_before_touching_anything(env: _Env) -> None:
    await env.build()
    await env.add("x/N-001.mp4", "N-001")
    env.done_root.rmdir()

    handler = OrganizeHandler(env.repo, HotSettings(), env.store, None, safe_dirs=None, library_locks=env.locks)
    outcome = await handler.handle(OrganizePayload(library_id=env.src_id, path=str(env.src_root)))

    assert outcome.success is False
    assert outcome.error is not None and "已整理" in outcome.error
    assert (env.src_root / "x" / "N-001.mp4").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_undo_restores_files_path_and_library(env: _Env, test_mode_journal: ChangeJournal) -> None:
    await env.build()
    series_id = await env.add("loose/S-001.mp4", "S-001", series="ABC系列")
    single_id = await env.add("x/N-001.mp4", "N-001")
    before = tree_snapshot(env.src_root)
    originals = {}
    for media_id in (series_id, single_id):
        row = await env.repo.get_media_file(media_id)
        assert row is not None
        originals[media_id] = (row.library_id, row.path)

    await env.organize()

    assert (env.pending_root / "ABC系列" / "S-001" / "S-001.mp4").exists()
    undone = await TestModeUndoHandler(env.repo, library_locks=env.locks).handle(TestModeUndoPayload())

    assert undone.success is True and undone.result is not None
    assert (undone.result.skipped, undone.result.failed) == (0, 0)
    assert tree_snapshot(env.src_root) == before
    for media_id, (library_id, path) in originals.items():
        row = await env.repo.get_media_file(media_id)
        assert row is not None and (row.library_id, row.path) == (library_id, path)
    # 去向库里被创建的文件与目录也撤回了; 工作文件是日志, 不在撤回之列.
    assert not (env.pending_root / "ABC系列").exists() and not (env.done_root / "N-001").exists()
    assert (env.done_root / WORK_LOG_FILENAME).exists()
    # 工作文件同步 (Q95): 旧行不改, 每部追加一行「已还原」, 进度文件末尾注明.
    rows = env.records(env.done_root)
    restored = [r for r in rows if r["结果"] == "已还原"]
    assert sorted(r["番号"] for r in restored) == ["N-001", "S-001"]
    assert {r["新路径"] for r in restored} == {originals[series_id][1], originals[single_id][1]}
    assert len(rows) == 4 and {r["结果"] for r in rows[:2]} == {"已整理", "纠错移出"}
    assert "测试模式全部还原" in (env.done_root / WORK_PROGRESS_FILENAME).read_text(encoding="utf-8")
    assert not (env.pending_root / WORK_LOG_FILENAME).exists()  # 没有工作文件的库不新建


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_across_libraries_does_not_let_watcher_rescrape(
    env: _Env, test_mode_journal: ChangeJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库1 (SCRAPE + 自动整理) 的文件整理到库2 再还原: 监控看到挪回的文件也不新建行 / 不排刮削, 涉及的库都排 REFRESH."""
    from amane.db.models import TaskType
    from amane.enums import LibraryAutomation
    from amane.events import EventBus
    from amane.scheduler.service import WatcherService

    await env.build()
    await env.repo.update_library(env.src_id, automation=LibraryAutomation.SCRAPE, auto_organize=True)
    media_id = await env.add("x/N-001.mp4", "N-001")
    original = env.src_root / "x" / "N-001.mp4"
    await env.organize()
    assert not original.exists()
    service = WatcherService(env.repo, EventBus())

    real_undo_one = TestModeUndoHandler._undo_one

    async def undo_one_with_watcher(self, entry, blocked):
        outcome = await real_undo_one(self, entry, blocked)
        if original.exists():
            await service._on_file_found(original, env.src_id)  # 文件刚挪回, 监控此时看到它
        return outcome

    monkeypatch.setattr(TestModeUndoHandler, "_undo_one", undo_one_with_watcher)
    undone = await TestModeUndoHandler(env.repo, library_locks=env.locks).handle(TestModeUndoPayload())

    assert undone.success is True
    rows = await env.repo.list_media_files(library_id=env.src_id, limit=None)
    assert [(r.id, r.path) for r in rows] == [(media_id, str(original))]
    assert await env.repo.list_tasks(task_types=[TaskType.SCRAPE]) == []
    assert {f.payload["library_id"] for f in undone.followups} == {env.src_id, env.done_id, env.pending_id}


@pytest.mark.asyncio(loop_scope="function")
async def test_legacy_single_target_with_series_template_fails_series_less_file(env: _Env) -> None:
    """已存在的违规库 (单集库模板含 {series}) 不再写出 Unknown 目录: 没系列的片记失败留在原处, 有系列的 (本库判为放错库) 照旧去纠错库."""
    await env.build()
    # 保存校验会拦下这种组合, 只有旧数据里才有: 绕过仓库直接改库行.
    async with env.repo._write_session() as session:
        done = await session.get(Library, env.done_id)
        assert done is not None
        done.video_template = SERIES_TEMPLATE
        done.series_kind = LibrarySeriesKind.SINGLE
        session.add(done)
        await session.commit()
    plain_id = await env.add("a/N-001.mp4", "N-001")
    series_id = await env.add("b/S-001.mp4", "S-001", series="ABC系列")

    result = await env.organize()

    assert (result.organized, result.misfit, result.failed, result.conflicted) == (0, 1, 1, 0)
    assert not (env.done_root / "Unknown").exists() and not (env.done_root / "N-001").exists()
    assert (env.pending_root / "ABC系列" / "S-001" / "S-001.mp4").exists()
    plain = await env.repo.get_media_file(plain_id)
    assert plain is not None and plain.path == str(env.src_root / "a" / "N-001.mp4")
    assert (env.src_root / "a" / "N-001.mp4").exists()
    moved = await env.repo.get_media_file(series_id)
    assert moved is not None and moved.library_id == env.pending_id
    failed = [row for row in env.records(env.done_root) if row["结果"] == "失败"]
    assert len(failed) == 1 and failed[0]["番号"] == "N-001"
    assert "单集库只收没有系列的片" in failed[0]["说明"] and "已整理" in failed[0]["说明"]


@pytest.mark.asyncio(loop_scope="function")
async def test_template_field_without_value_is_not_written_as_unknown(env: _Env) -> None:
    """(fork) 通用规则: 路径模板引用了影片没有的资料 (不检查系列的库里 {series} 为空) 就不落盘, 不写出 Unknown 文件夹."""
    await env.build(kind=LibrarySeriesKind.NONE, organize_to_done=False, src_template=SERIES_TEMPLATE)
    plain_id = await env.add("a/N-001.mp4", "N-001")
    await env.add("b/S-001.mp4", "S-001", series="ABC系列")

    result = await env.organize()

    assert (result.organized, result.failed) == (1, 1)
    assert not (env.src_root / "Unknown").exists()
    assert (env.src_root / "ABC系列" / "S-001" / "S-001.mp4").exists()
    plain = await env.repo.get_media_file(plain_id)
    assert plain is not None and plain.path == str(env.src_root / "a" / "N-001.mp4")
    assert (env.src_root / "a" / "N-001.mp4").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_field_guard_records_reason_in_worklog(env: _Env) -> None:
    """去向库模板引用 {studio} 而影片没有片商: 记失败, 说明里写明缺什么; 有片商的照常整理."""
    await env.build(kind=LibrarySeriesKind.NONE)
    async with env.repo._write_session() as session:
        done = await session.get(Library, env.done_id)
        assert done is not None
        done.video_template = "{studio}/{number}/{number}.{ext}"
        session.add(done)
        await session.commit()
    await env.add("a/N-001.mp4", "N-001")
    meta = await env.repo.upsert_metadata(number="N-002", studio="S1")
    path = env.src_root / "b" / "N-002.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"v")
    await env.repo.create_media_file(
        env.src_id, path=str(path), number="N-002", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )

    result = await env.organize()

    assert (result.organized, result.failed) == (1, 1)
    assert not (env.done_root / "Unknown").exists()
    assert (env.done_root / "S1" / "N-002" / "N-002.mp4").exists()
    failed = [row for row in env.records(env.done_root) if row["结果"] == "失败"]
    assert len(failed) == 1 and failed[0]["番号"] == "N-001"
    assert "{studio}" in failed[0]["说明"] and "片商" in failed[0]["说明"]


@pytest.mark.asyncio(loop_scope="function")
async def test_explicit_unknown_mapping_is_not_blocked(env: _Env) -> None:
    """用映射把 Unknown 改写成别的名字 ({series|Unknown=无系列}) 是用户有意的写法, 照常整理."""
    await env.build(
        kind=LibrarySeriesKind.NONE,
        organize_to_done=False,
        src_template="{series|Unknown=无系列}/{number}/{number}.{ext}",
    )
    await env.add("a/N-001.mp4", "N-001")

    result = await env.organize()

    assert (result.organized, result.failed) == (1, 0)
    assert (env.src_root / "无系列" / "N-001").is_dir()


@pytest.mark.asyncio(loop_scope="function")
async def test_lone_series_film_is_single_in_single_library_and_nfo_has_no_series(env: _Env) -> None:
    """(fork, 12-21 系列门槛) 系列只有 1 部 (未成系列): 单集库里按单集处理 (不判放错库), NFO 不写系列."""
    await env.build()
    media_id = await env.add("loose/S-001.mp4", "S-001", series="ABC系列", lone=True)

    result = await env.organize()

    assert (result.organized, result.misfit, result.failed) == (1, 0, 0)
    row = await env.repo.get_media_file(media_id)
    assert row is not None and row.library_id == env.done_id
    nfo = (env.done_root / "S-001" / "S-001.nfo").read_text(encoding="utf-8")
    assert "<series>" not in nfo and "<set>" not in nfo
    assert not (env.pending_root / "ABC系列").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_activation_turns_the_earlier_single_into_a_misfit(env: _Env) -> None:
    """系列有了第 2 部: 已经在单集库里的那一部下次整理预演就判成放错库 (去系列库), 同时 NFO 写系列."""
    await env.build()
    media_id = await env.add("loose/S-001.mp4", "S-001", series="ABC系列", lone=True)
    await env.repo.upsert_metadata(number="S-002", series="ABC系列")  # 第 2 部 (没有文件也算 1 部)

    result = await env.organize()

    assert (result.organized, result.misfit) == (0, 1)
    row = await env.repo.get_media_file(media_id)
    assert row is not None and row.library_id == env.pending_id
    nfo = (env.pending_root / "ABC系列" / "S-001" / "S-001.nfo").read_text(encoding="utf-8")
    assert "<series>ABC系列</series>" in nfo


@pytest.mark.asyncio(loop_scope="function")
async def test_lone_series_film_in_series_library_is_a_misfit(env: _Env) -> None:
    """系列库里的未成系列片按单集片处理: 判成放错库, 去纠错库 (单集布局)."""
    await env.build(kind=LibrarySeriesKind.SERIES, organize_to_done=False, src_template=SERIES_TEMPLATE)
    async with env.repo._write_session() as session:
        pending = await session.get(Library, env.pending_id)
        assert pending is not None
        pending.video_template = SINGLE_TEMPLATE
        session.add(pending)
        await session.commit()
    lone_id = await env.add("ABC系列/S-001/S-001.mp4", "S-001", series="ABC系列", lone=True)
    full_id = await env.add("DEF系列/S-010/S-010.mp4", "S-010", series="DEF系列")

    result = await env.organize()

    assert (result.misfit, result.failed) == (1, 0)
    assert (env.pending_root / "S-001" / "S-001.mp4").exists()
    lone = await env.repo.get_media_file(lone_id)
    full = await env.repo.get_media_file(full_id)
    assert lone is not None and lone.library_id == env.pending_id
    assert full is not None and full.library_id == env.src_id
