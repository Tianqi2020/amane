"""GET /outputs、GET /outputs/summary、POST /outputs/check."""

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.library import fsops
from amane.library.outputs import OutputsStore, output_owner, set_outputs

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
    client: AsyncClient, store: OutputsStore, repo: Repository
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
