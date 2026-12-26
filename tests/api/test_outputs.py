"""GET /outputs、GET /outputs/summary、POST /outputs/check."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.library import fsops
from amane.library.outputs import OutputsStore, output_key, output_owner, set_outputs

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_list_and_summary(client: AsyncClient, store: OutputsStore, tmp_path: Path) -> None:
    empty = (await client.get("outputs/summary")).json()
    assert empty["current"] == 0 and empty["unrecorded"] == 0 and empty["last_check"] is None
    assert store.path is not None and not store.path.exists()  # 只读接口不建文件

    root = tmp_path / "lib"
    root.mkdir()
    a, b = root / "a.nfo", root / "b.jpg"
    with output_owner(metadata_id=11, number="A-1"):
        fsops.create(a, lambda: a.write_text("x"), library_root=root)
        fsops.create(a, lambda: a.write_text("yy"), library_root=root)
    with output_owner(metadata_id=12):
        fsops.create(b, lambda: b.write_bytes(b"jpg"), library_root=root, kind="poster")
    store.note_failure(root / "lost", "write", RuntimeError("locked"))

    listing = (await client.get("outputs", params={"metadata_id": 11})).json()
    assert listing["total"] == 1 and listing["items"][0]["action"] == "replace"
    assert listing["items"][0]["number"] == "A-1" and listing["items"][0]["has_content"] is True
    history = (await client.get("outputs", params={"metadata_id": 11, "include_history": True})).json()
    assert history["total"] == 2
    assert (await client.get("outputs", params={"kind": "poster"})).json()["total"] == 1
    assert (await client.get("outputs", params={"check_status": "nope"})).status_code == 422

    summary = (await client.get("outputs/summary")).json()
    assert summary["current"] == 2 and summary["total"] == 3 and summary["present"] == 2
    assert summary["unrecorded"] == 1 and summary["by_kind"] == {"nfo": 1, "poster": 1}


@pytest.mark.asyncio(loop_scope="function")
async def test_check_submits_one_task_at_a_time(
    client: AsyncClient, store: OutputsStore, stop_worker: None, repo: Repository
) -> None:
    first = await client.post("outputs/check", json={"max_per_second": 5})
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type is TaskType.OUTPUTS_CHECK and task.payload["max_per_second"] == 5
    assert (await client.post("outputs/check", json={})).status_code == 409
    assert (await client.post("outputs/check", json={"max_per_second": 0})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_present_only_and_unrecorded_since_last_check(
    client: AsyncClient, store: OutputsStore, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    keep, gone = root / "keep.nfo", root / "gone.nfo"
    with output_owner(metadata_id=21):
        fsops.create(keep, lambda: keep.write_text("x"), library_root=root)
        fsops.create(gone, lambda: gone.write_text("y"), library_root=root)
        fsops.remove(gone, library_root=root)
    listing = (await client.get("outputs", params={"metadata_id": 21})).json()
    assert listing["total"] == 2
    present = (await client.get("outputs", params={"metadata_id": 21, "present_only": True})).json()
    assert [Path(i["path"]).name for i in present["items"]] == ["keep.nfo"]

    store.note_failure(root / "lost", "write", RuntimeError("locked"))
    summary = (await client.get("outputs/summary")).json()
    assert summary["unrecorded"] == 1 and summary["unrecorded_since_check"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_unrecorded_since_check_counts_from_last_check(
    client: AsyncClient, store: OutputsStore, repo: Repository, stop_worker: None
) -> None:
    from amane.handlers import OutputsCheckResult
    from tests.helpers import finish_task

    store.note_failure("a", "write", RuntimeError("1"))
    store.note_failure("b", "write", RuntimeError("2"))
    task = await repo.create_task(TaskType.OUTPUTS_CHECK, {})
    assert task.id is not None
    await finish_task(repo, task.id, OutputsCheckResult(unrecorded=store.unrecorded).model_dump(mode="json"))
    store.note_failure("c", "write", RuntimeError("3"))
    summary = (await client.get("outputs/summary")).json()
    assert (summary["unrecorded"], summary["unrecorded_since_check"]) == (3, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_disabled_manifest_endpoints_return_empty_not_500(client: AsyncClient) -> None:
    previous = set_outputs(OutputsStore(None))
    try:
        listing = await client.get("outputs")
        summary = await client.get("outputs/summary")
    finally:
        set_outputs(previous)
    assert listing.status_code == 200 and listing.json()["total"] == 0
    assert summary.status_code == 200 and summary.json()["enabled"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_scoped_check_does_not_reset_unrecorded_baseline(
    client: AsyncClient, store: OutputsStore, repo: Repository, stop_worker: None
) -> None:
    """只核对一部片 / 一个库的核对不清零「上次核对以来」的基线, 只有全库核对才清零."""
    from amane.handlers import OutputsCheckResult
    from tests.helpers import finish_task

    store.note_failure("a", "write", RuntimeError("1"))
    full = await repo.create_task(TaskType.OUTPUTS_CHECK, {})
    assert full.id is not None
    await finish_task(repo, full.id, OutputsCheckResult(unrecorded=store.unrecorded).model_dump(mode="json"))
    store.note_failure("b", "write", RuntimeError("2"))
    scoped = await repo.create_task(TaskType.OUTPUTS_CHECK, {"metadata_id": 5})
    assert scoped.id is not None
    await finish_task(repo, scoped.id, OutputsCheckResult(unrecorded=store.unrecorded).model_dump(mode="json"))
    store.note_failure("c", "write", RuntimeError("3"))
    summary = (await client.get("outputs/summary")).json()
    assert summary["last_check"]["task_id"] == scoped.id
    assert (summary["unrecorded"], summary["unrecorded_since_check"]) == (3, 2)


@pytest.mark.asyncio(loop_scope="function")
async def test_only_scoped_checks_leave_baseline_at_zero(
    client: AsyncClient, store: OutputsStore, repo: Repository, stop_worker: None
) -> None:
    from amane.handlers import OutputsCheckResult
    from tests.helpers import finish_task

    store.note_failure("a", "write", RuntimeError("1"))
    scoped = await repo.create_task(TaskType.OUTPUTS_CHECK, {"library_id": 1})
    assert scoped.id is not None
    await finish_task(repo, scoped.id, OutputsCheckResult(unrecorded=1).model_dump(mode="json"))
    summary = (await client.get("outputs/summary")).json()
    assert (summary["unrecorded"], summary["unrecorded_since_check"]) == (1, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_check_submits_one_task_and_lists_results(
    client: AsyncClient, store: OutputsStore, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    first = await client.post("outputs/stale-check", json={"library_id": None})
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type is TaskType.OUTPUTS_STALE_CHECK
    assert (await client.post("outputs/stale-check", json={})).status_code == 409
    assert (await client.get("outputs/stale", params={"status": "nope"})).status_code == 422

    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    with output_owner(metadata_id=11, number="A-1"):
        fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    row = store.current_row(output_key(nfo))
    assert row is not None
    store.save_staleness(
        [(row["id"], "2026-12-16T00:00:00", None, "stale_values", json.dumps(["title", "tags"]), "值变了: tags、title")]
    )
    listed = (await client.get("outputs/stale", params={"status": "needs_rewrite"})).json()
    assert listed["total"] == 1 and listed["items"][0]["changed_fields"] == ["title", "tags"]
    assert listed["items"][0]["number"] == "A-1"
    assert (await client.get("outputs/stale", params={"status": "current"})).json()["total"] == 0
    summary = (await client.get("outputs/summary")).json()
    assert summary["stale_counts"] == {"stale_values": 1}
    item = (await client.get("outputs", params={"metadata_id": 11})).json()["items"][0]
    assert item["stale_status"] == "stale_values" and item["has_basis"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_list_unchecked_returns_rows_with_empty_status(
    client: AsyncClient, store: OutputsStore, tmp_path: Path
) -> None:
    """M3: status=unchecked 列出还没做过过期检查的 NFO, status / checked_at 为空, 不能 500."""
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "u.nfo"
    with output_owner(metadata_id=21, number="U-1"):
        fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    response = await client.get("outputs/stale", params={"status": "unchecked"})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["number"] == "U-1" and item["status"] is None and item["checked_at"] is None
    assert item["changed_fields"] == []
