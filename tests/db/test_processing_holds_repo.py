"""(fork) 「暂停处理」的归一键与仓库层."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy.exc import OperationalError

from amane.db.holds import ProcessingHoldUnavailable, hold_key
from amane.db.models import TaskType
from amane.db.repos import HoldEntry

if TYPE_CHECKING:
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
async def test_an_empty_library_has_no_marks(repo: Repository) -> None:
    assert not (await repo.processing_hold_snapshot()).holds("ZZT-901")
    assert await repo.held_numbers(["ZZT-901"]) == set()


@pytest.mark.asyncio(loop_scope="function")
async def test_release_needs_a_basis_and_only_happens_once(repo: Repository) -> None:
    assert await repo.add_processing_holds([HoldEntry("ZZT-901"), HoldEntry("zzt901")]) == 1
    [row] = await repo.list_processing_holds()
    assert row.id is not None and await repo.is_held("ZZT00901")
    with pytest.raises(ValueError, match="依据"):
        await repo.release_processing_hold(row.id, "  ")

    assert await repo.release_processing_hold(row.id, "核对过登记资料") is not None

    snapshot = await repo.processing_hold_snapshot()
    assert not snapshot.holds("ZZT-901")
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
    await repo.add_processing_holds([HoldEntry("ZZT-901")])

    tasks = await repo.create_tasks(TaskType.SCRAPE, [{"number": "ZZT-901"}, {"number": "ZZT-902"}])

    assert [t.payload["number"] for t in tasks] == ["ZZT-902"]
    assert (await repo.create_task(TaskType.SCRAPE, {"number": "ZZT-901"})).id is not None
