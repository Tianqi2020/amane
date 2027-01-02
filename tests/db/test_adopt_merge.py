"""(fork) Q337: 并进排着的离线采用时的分组与来源记录; Q554: 清单没记下的写盘也认得是自己写的."""

from pathlib import Path

import pytest

from amane.db.models import TaskGroupKind
from amane.db.repository import Repository
from amane.handlers.models import ScrapePayload
from amane.library import outputs


def _adopt(run_id: str | None = None) -> ScrapePayload:
    return ScrapePayload(number="ABC-001", offline=True, no_organize=True, adopt_run_id=run_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_merged_adopt_keeps_its_group_and_records_every_source(repo: Repository) -> None:
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", {})
    (first,) = await repo.submit_adopt_scrapes([_adopt("r1")], group_id=group.id)
    (again,) = await repo.submit_adopt_scrapes([_adopt()], source="costar_adopt")
    (third,) = await repo.submit_adopt_scrapes([_adopt("r2")])
    assert first.id is not None and first.id == again.id == third.id
    task = await repo.get_task(first.id)
    assert task is not None and task.group_id == group.id
    assert task.payload["adopt_run_id"] == "r1" and task.payload["adopt_also"] == ["costar_adopt", "r2"]
    other = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", {})
    await repo.submit_adopt_scrapes([_adopt("r2")], group_id=other.id)
    task = await repo.get_task(first.id)
    assert task is not None and task.group_id == other.id and task.payload["adopt_also"] == ["costar_adopt", "r2"]


def test_a_write_the_manifest_missed_is_still_our_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outputs, "noted_unrecorded", lambda path, sha256: sha256 == "abc")
    monkeypatch.setattr(outputs, "is_recorded_file", lambda path, sha256: False)
    assert outputs.is_own_file(tmp_path / "a.nfo", "abc")
    assert not outputs.is_own_file(tmp_path / "a.nfo", "def")
