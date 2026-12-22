"""(fork) 「暂停处理」的归一键、仓库层与清单文件导入."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from amane.app.holds_import import HOLDS_FILE, HoldFileError, import_holds_file, read_holds_file
from amane.db.holds import HoldListState, ProcessingHoldUnavailable, hold_key
from amane.db.models import TaskType
from amane.db.repos import HoldEntry

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("ZZT-901", "zzt901"),
        ("ZZT-901", "ZZT 901"),
        ("ZZT-090", "ZZT-00090"),
        ("259ZZT-901", "ZZT-901"),
        ("FC2-PPV-1234567", "FC2-1234567"),
    ],
)
def test_hold_key_folds_spellings(left: str, right: str) -> None:
    assert hold_key(left) == hold_key(right)


def test_hold_key_keeps_different_numbers_apart_and_ignores_blank() -> None:
    assert hold_key("ZZT-901") != hold_key("ZZT-902")
    assert hold_key("  ") == ""


@pytest.mark.asyncio(loop_scope="function")
async def test_before_initialization_the_strict_check_raises_and_local_flows_see_no_marks(repo: Repository) -> None:
    snapshot = await repo.processing_hold_snapshot()

    assert snapshot.state is HoldListState.NOT_INITIALIZED
    with pytest.raises(ProcessingHoldUnavailable):
        snapshot.holds("ZZT-901")
    assert await repo.held_numbers(["ZZT-901"]) == set()


@pytest.mark.asyncio(loop_scope="function")
async def test_ready_stays_ready_after_everything_is_released(repo: Repository) -> None:
    await repo.initialize_processing_holds()
    assert await repo.add_processing_holds([HoldEntry("ZZT-901"), HoldEntry("zzt901")]) == 1
    [row] = await repo.list_processing_holds()
    assert row.id is not None and await repo.is_held("ZZT00901")
    with pytest.raises(ValueError, match="依据"):
        await repo.release_processing_hold(row.id, "  ")

    assert await repo.release_processing_hold(row.id, "核对过登记资料") is not None

    snapshot = await repo.processing_hold_snapshot()
    assert snapshot.state is HoldListState.READY and not snapshot.holds("ZZT-901")
    assert await repo.release_processing_hold(row.id, "再来一次") is None
    assert len(await repo.list_processing_holds(include_released=True)) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_read_failure_raises_instead_of_answering_no(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> object:
        raise OperationalError("select", {}, Exception("disk I/O error"))

    monkeypatch.setattr(repo, "_session", broken)

    for read in (repo.processing_hold_snapshot(), repo.held_numbers(["ZZT-901"]), repo.list_processing_holds()):
        with pytest.raises(ProcessingHoldUnavailable):
            await read


@pytest.mark.asyncio(loop_scope="function")
async def test_bulk_scrape_submission_drops_held_and_single_submission_keeps_it(repo: Repository) -> None:
    await repo.add_processing_holds([HoldEntry("ZZT-901")], initialize=True)

    tasks = await repo.create_tasks(TaskType.SCRAPE, [{"number": "ZZT-901"}, {"number": "ZZT-902"}])

    assert [t.payload["number"] for t in tasks] == ["ZZT-902"]
    assert (await repo.create_task(TaskType.SCRAPE, {"number": "ZZT-901"})).id is not None


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"number,reason\nZZT-901,other\n", id="缺列"),
        pytest.param(b"number,reason,note\nZZT-901,other,\n,other,\n", id="空番号"),
        pytest.param("number,reason,note\nZZT-901,随便,\n".encode(), id="原因不认识"),
        pytest.param("number,reason,note\nZZT-901,other,备注\n".encode("gbk"), id="编码错"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_broken_file_imports_nothing_and_blocks_reads(repo: Repository, tmp_path: Path, content: bytes) -> None:
    path = tmp_path / HOLDS_FILE
    path.write_bytes(content)
    with pytest.raises(HoldFileError):
        read_holds_file(path)

    with capture_logs() as logs:
        assert await import_holds_file(repo, tmp_path) is False

    assert path.exists() and await repo.list_processing_holds() == []
    status = await repo.processing_hold_status()
    assert status.import_error and status.state is HoldListState.NOT_INITIALIZED
    assert (await repo.processing_hold_snapshot()).state is HoldListState.NOT_INITIALIZED
    with pytest.raises(ProcessingHoldUnavailable):
        await repo.held_numbers(["ZZT-901"])
    assert "ZZT-901" not in str(logs)
    # 文件拿走了, 错误还在: 下次启动照旧不放行
    path.unlink()
    assert await import_holds_file(repo, tmp_path) is False


@pytest.mark.asyncio(loop_scope="function")
async def test_good_file_is_imported_once_and_renamed(repo: Repository, tmp_path: Path) -> None:
    await repo.add_processing_holds([HoldEntry("ZZT-901")])
    (tmp_path / HOLDS_FILE).write_text(
        "number,reason,note\nzzt901,age_unverified,\nZZT-902,other,x\n", encoding="utf-8-sig"
    )

    with capture_logs() as logs:
        assert await import_holds_file(repo, tmp_path) is True

    assert [row.number for row in await repo.list_processing_holds()] == ["ZZT-901", "ZZT-902"]
    assert (await repo.processing_hold_snapshot()).state is HoldListState.READY
    assert not (tmp_path / HOLDS_FILE).exists()
    assert len(list(tmp_path.glob("processing-holds.imported-*.csv"))) == 1
    assert "zzt901" not in str(logs).lower()
    assert await import_holds_file(repo, tmp_path) is True


@pytest.mark.asyncio
async def test_row_with_only_a_dash_rejects_the_whole_file(repo, tmp_path):
    (tmp_path / "processing-holds.csv").write_text(
        "number,reason,note\nZZT-960,other,\n-,other,\n", encoding="utf-8"
    )
    assert await import_holds_file(repo, tmp_path) is False
    assert await repo.list_processing_holds() == []
    assert (await repo.processing_hold_snapshot()).state is HoldListState.NOT_INITIALIZED
