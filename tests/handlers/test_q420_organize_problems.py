"""(fork) 整理里做不成的步骤要说出来, 读不出不当「没有」 (Q420-Q422)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from amane import failures, task_issues
from amane.app.alerts import AlertBoard
from amane.config import HotSettings
from amane.db.models import Library, MediaFile, Metadata, OrganizeIntent
from amane.db.repository import Repository
from amane.handlers.file import _carry_over_subtitles, _organized_note, execute_file_operations
from amane.handlers.protocol import TaskResult
from amane.library import TrashBatch, TrashBatchKind
from amane.media import ResourceStore
from amane.organize import MoveMode, PlaceOutcome, legacy_assets, legacy_cleanup, resolve_paths, subtitles, worklog
from amane.parsing import parse_file_info
from amane.utils.path import path_key


@pytest.fixture
def board() -> Iterator[AlertBoard]:
    board = AlertBoard()
    failures.bind(board)
    yield board
    failures.bind(None)


async def _collect(body: Any) -> TaskResult[Any]:
    class _Handler:
        async def handle(self, _payload: object) -> TaskResult[Any]:
            await body()
            return TaskResult(True, result={})

    return await task_issues.run_collecting(_Handler(), {})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_failed_subtitle_is_reported(
    resource_store: ResourceStore, tmp_path: Path, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")
    (src.parent / "MIDV-123.srt").write_text("x")
    root = tmp_path / "lib"
    library = Library(name="t", path=str(root), video_template="{number}/{number}.{ext}")
    meta = Metadata(number="MIDV-123")
    monkeypatch.setattr(
        subtitles,
        "execute_organize",
        SimpleNamespace(sync=lambda **_kw: SimpleNamespace(outcome=PlaceOutcome.FAILED, error="磁盘满", dest=None)),
    )
    done: list[Any] = []

    async def body() -> None:
        done.append(
            await execute_file_operations(
                media_file=MediaFile(path=str(src), path_key=path_key(src), library_id=1),
                metadata=meta,
                paths=resolve_paths(library, meta, ext="mp4", source_path=src),
                move_mode=MoveMode.COPY,
                resource_store=resource_store,
                file_info=parse_file_info(src),
                download_images=False,
                write_nfo=False,
                config=HotSettings(),
                library=library,
            )
        )

    result = await _collect(body)

    [fop] = done
    assert fop.outcome is PlaceOutcome.PLACED
    assert [item.source.name for item in fop.subtitle_failures] == ["MIDV-123.srt"]
    assert [(w.subject, w.reason) for w in result.warnings] == [("MIDV-123 MIDV-123.srt", "磁盘满")]
    assert [a.key for a in board.items()] == ["background_failure:organize_subtitle"]
    assert "部分完成: 字幕没搬成 1 个" in _organized_note("", [], fop.subtitle_failures)


# --- 读不出不当「只有本片」/「没有链接」 ---


def _two_titles(tmp_path: Path) -> Path:
    directory = tmp_path / "shared"
    directory.mkdir()
    (directory / "ABC-001.mp4").write_bytes(b"v")
    (directory / "XYZ-999.mp4").write_bytes(b"v")
    return directory


def test_sole_title_reads_the_directory_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = _two_titles(tmp_path)
    real = os.scandir
    calls: list[int] = []

    def flaky(path: Any = ".") -> Any:
        if Path(path) == directory:
            calls.append(1)
            if len(calls) > 1:
                raise OSError("盘断开")
        return real(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", flaky)
        assert not legacy_assets.sole_title(directory, directory / "ABC-001.mp4")


@pytest.mark.asyncio
async def test_sole_title_records_why_it_claims_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = _two_titles(tmp_path)

    def broken(*_args: object) -> Any:
        raise OSError("盘断开")

    async def body() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", broken)
            assert not legacy_assets.sole_title(directory, directory / "ABC-001.mp4")

    result = await _collect(body)
    assert [w.subject for w in result.warnings] == ["shared"]


def test_unreadable_level_in_the_chain_is_a_problem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "lib"
    empty = root / "src" / "AAA-001"
    empty.mkdir(parents=True)
    level = root / "src"
    real = Path.lstat

    def lstat(self: Path) -> os.stat_result:
        if self == level:
            raise OSError("盘断开")
        return real(self)

    monkeypatch.setattr(Path, "lstat", lstat)
    reason = legacy_cleanup.LegacySkipReason.OTHER_VERSION_UNKNOWN
    assert legacy_cleanup._chain_problem(empty, root) is reason
    batch = TrashBatch.start(TrashBatchKind.LEGACY_CLEANUP)
    assert not legacy_cleanup._prune_dir(empty, batch, root)
    assert empty.is_dir()


@pytest.mark.asyncio
async def test_unusable_source_templates_are_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> Any:
        raise ValueError("模板写错了")

    monkeypatch.setattr(legacy_assets, "resolve_companion_paths", broken)

    async def body() -> None:
        legacy_assets.find_legacy_assets(
            tmp_path / "AAA-001.mp4", Metadata(number="AAA-001"), Library(name="t", path=str(tmp_path))
        )

    result = await _collect(body)
    assert [w.subject for w in result.warnings] == ["AAA-001"]


# --- 整理记录被占用时不逐行重读排队文件 ---


@pytest.mark.asyncio
async def test_locked_worklog_does_not_reread_the_queue_per_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, data_dir = tmp_path / "lib", tmp_path / "data"
    root.mkdir()
    reads: list[Path] = []
    real_read = Path.read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == worklog.PENDING_FILENAME:
            reads.append(self)
        return real_read(self, *args, **kwargs)

    def refuse(*_args: object) -> None:
        raise PermissionError("被占用")

    log = worklog.OrganizeWorklog(root, None, "lib", str(root), data_dir)
    with monkeypatch.context() as locked:
        locked.setattr(worklog, "_write_rows", refuse)
        locked.setattr(Path, "read_text", read_text)
        for i in range(30):
            await log.record(worklog.WorkResult.ORGANIZED, number=f"N-{i}", source="s")
    assert len(reads) <= 1

    await log.record(worklog.WorkResult.ORGANIZED, number="LAST", source="s")
    text = (root / worklog.WORK_LOG_FILENAME).read_text(encoding="utf-8-sig")
    assert text.index(",N-0,") < text.index(",N-29,") < text.index(",LAST,")
    assert (data_dir / worklog.PENDING_FILENAME).read_text(encoding="utf-8") == ""


def test_folder_unread_at_snapshot_claims_nothing_later(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """整理开始时没读出的目录: 之后读得出也不认领共用文件 (别的版本可能已经挪走)."""
    d = tmp_path / "src"
    d.mkdir()
    video = d / "BBB-002.mp4"
    video.write_bytes(b"b")

    def broken(*_args: object) -> object:
        raise PermissionError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", broken)
        snapshot = legacy_assets.snapshot_titles({d}, [".mp4"])
    key = path_key(d)
    assert snapshot == {key: frozenset({legacy_assets.UNREAD_TITLES})}
    assert not legacy_assets.sole_title(d, video, [".mp4"], snapshot[key])
    assert legacy_assets.sole_title(d, video, [".mp4"])


@pytest.mark.asyncio
async def test_a_failed_subtitle_is_reported_when_carrying_over(
    repo: Repository, tmp_path: Path, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """整理被打断后补字幕那条路, 没搬成同样要说出来."""
    root = tmp_path / "lib"
    library = await repo.create_library(
        video_template="{number}/{number}.{ext}", name="lib", path=str(root), write_nfo=False, copy_resources=[]
    )
    assert library.id is not None
    film = await repo.upsert_metadata("MIDV-123")
    placed = root / "MIDV-123" / "MIDV-123.mp4"
    placed.parent.mkdir(parents=True)
    placed.write_bytes(b"v")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "MIDV-123.srt").write_text("x")
    media = await repo.create_media_file(library.id, path=str(placed), number="MIDV-123", metadata_id=film.id)
    intent = OrganizeIntent(
        media_file_id=media.id or 0,
        source_path=str(inbox / "MIDV-123.mp4"),
        dest_path=str(placed),
        library_root=str(root),
    )
    monkeypatch.setattr(
        subtitles,
        "execute_organize",
        SimpleNamespace(sync=lambda **_kw: SimpleNamespace(outcome=PlaceOutcome.FAILED, error="磁盘满", dest=None)),
    )

    async def body() -> None:
        await _carry_over_subtitles(repo, media, intent, library, None, None)

    result = await _collect(body)

    assert ("MIDV-123 MIDV-123.srt", "磁盘满") in [(w.subject, w.reason) for w in result.warnings]
