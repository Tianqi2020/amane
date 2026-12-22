"""(fork) 「暂停处理」的接口、列表筛选, 以及要靠应用环境的两个任务与启动顺序."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI

import tests.api.test_file_marks as fm
from amane.app import bootstrap
from amane.app.holds_import import HOLDS_FILE, skip_while_holds_broken
from amane.config import HotSettings
from amane.db.holds import HoldReason
from amane.db.models import ImageReviewStatus, TaskStatus, TaskType
from amane.db.repos import HoldEntry
from amane.db.repository import Repository
from amane.handlers import FileMarksPayload, ReviewRejudgeHandler, ReviewRejudgePayload
from amane.reviews.rejudge.protocol import RejudgeKind
from tests.api.test_auto_file_marks import ZH_SRT, _enable, _handler, _scan
from tests.api.test_file_marks import _snapshot
from tests.api.test_review_rejudge import _low_res_review

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.app.runtime import AppRuntime

pytestmark = pytest.mark.asyncio(loop_scope="function")

app = fm.app
runtime = fm.runtime
fake_client = fm.fake_client
probe = fm.probe
make_case = fm.make_case


async def test_holds_endpoints(client: AsyncClient, stop_worker: None) -> None:
    empty = (await client.get("holds")).json()
    assert empty == {"state": "NOT_INITIALIZED", "import_error": None, "items": []}

    added = await client.post("holds", json={"numbers": ["ZZT-901", "zzt901"], "note": "n"})
    assert added.status_code == 200 and added.json() == {"added": 1, "unmatched": ["ZZT-901", "zzt901"]}
    assert (await client.get("holds")).json()["state"] == "NOT_INITIALIZED"
    assert (await client.post("holds", json={"numbers": [" "]})).status_code == 422
    assert (await client.post("holds/initialize")).status_code == 204
    body = (await client.get("holds")).json()
    assert body["state"] == "READY" and [i["number"] for i in body["items"]] == ["ZZT-901"]
    hold_id = body["items"][0]["id"]

    assert (await client.post(f"holds/{hold_id}/release", json={})).status_code == 422
    assert (await client.post(f"holds/{hold_id}/release", json={"basis": "  "})).status_code == 422
    assert (await client.post("holds/999/release", json={"basis": "x"})).status_code == 404
    released = await client.post(f"holds/{hold_id}/release", json={"basis": "核对过"})
    assert released.status_code == 200 and released.json()["release_basis"] == "核对过"
    assert (await client.get("holds")).json()["items"] == []
    assert len((await client.get("holds", params={"include_released": True})).json()["items"]) == 1


async def test_metadata_list_filter_and_held_field(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    held = await repo.upsert_metadata("ZZT-901", title="a")
    free = await repo.upsert_metadata("ZZT-902", title="b")
    await repo.initialize_processing_holds()
    await client.post("holds", json={"numbers": ["ZZT-901"]})

    only = (await client.get("metadata", params={"processing_hold": True})).json()
    assert [i["id"] for i in only["items"]] == [held.id] and only["total"] == 1
    everything = (await client.get("metadata")).json()["items"]
    assert {i["id"]: i["held"] for i in everything} == {held.id: True, free.id: False}
    assert (await client.get(f"metadata/{held.id}")).json()["metadata"]["held"] is True


async def test_file_marks_task_skips_held(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    _enable(runtime)
    case = await make_case()
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    await seed_library.initialize_processing_holds()
    await seed_library.add_processing_holds([HoldEntry("ABC-123")])
    before = _snapshot(case.folder)

    result = await _handler(runtime, seed_library).handle(FileMarksPayload.model_validate(task.payload))

    assert result.success and result.result is not None and result.result.held == 1
    assert _snapshot(case.folder) == before


async def test_review_rejudge_skips_held(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    review_id = await _low_res_review(repo)
    await repo.initialize_processing_holds()
    preview = (await client.post("reviews/image/rejudge", json={})).json()["preview"]
    await client.post("holds", json={"numbers": ["API-1"]})

    result = await ReviewRejudgeHandler(repo, HotSettings()).handle(
        ReviewRejudgePayload(kind=RejudgeKind.IMAGE, token=preview["token"])
    )

    assert result.success and result.result is not None
    assert (result.result.held, result.result.applied) == (1, {})
    row = await repo.get_image_review(review_id)
    assert row is not None and row.status is ImageReviewStatus.PENDING


async def test_holds_file_is_imported_before_tasks_are_recovered(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "data" / HOLDS_FILE).write_text("number,reason,note\nZZT-901,other,\n", encoding="utf-8")
    order: list[str] = []
    real_import = bootstrap.import_holds_file
    real_recover = Repository.recover_interrupted_tasks

    async def import_holds(*args: Any) -> bool:
        order.append("holds")
        return await real_import(*args)

    async def recover(self: Repository, *args: Any, **kwargs: Any) -> Any:
        order.append("recover")
        return await real_recover(self, *args, **kwargs)

    monkeypatch.setattr(bootstrap, "import_holds_file", import_holds)
    monkeypatch.setattr(Repository, "recover_interrupted_tasks", recover)

    async with app.router.lifespan_context(app):
        assert await app.state.runtime.repo.is_held("ZZT-901")

    assert order[:2] == ["holds", "recover"]


@pytest.mark.asyncio
async def test_add_reports_numbers_not_in_library_and_rejects_blank_rows(
    client: AsyncClient, stop_worker: None
) -> None:
    bad = await client.post("holds", json={"numbers": ["ZZT-950", "–"]})
    assert bad.status_code == 422
    assert (await client.get("holds")).json()["items"] == []
    added = (await client.post("holds", json={"numbers": ["ZZT-950"]})).json()
    assert added == {"added": 1, "unmatched": ["ZZT-950"]}
    assert (await client.get("holds")).json()["items"][0]["matched"] is False


@pytest.mark.asyncio
async def test_release_queues_an_offline_recompute(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    film = await repo.upsert_metadata(number="ZZT-970", title="t")
    await client.post("holds", json={"numbers": ["ZZT-970"]})
    hold_id = (await client.get("holds")).json()["items"][0]["id"]

    assert (await client.post(f"holds/{hold_id}/release", json={"basis": "核对过"})).status_code == 200

    tasks = await repo.find_tasks(task_types=[TaskType.RECOMPUTE], statuses=[TaskStatus.QUEUED])
    assert [t.payload["metadata_ids"] for t in tasks] == [[film.id]]


@pytest.mark.asyncio
async def test_held_film_images_are_not_downloaded(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://images.example.invalid/zzt-971.jpg"
    await repo.upsert_metadata(number="ZZT-971", title="t", poster_urls=[url])
    await repo.add_processing_holds([HoldEntry("ZZT-971", HoldReason.OTHER)])
    calls: list[str] = []

    async def acquire(*args, **kwargs):
        calls.append(args[0])

    monkeypatch.setattr(app.state.runtime.resource_store, "acquire", acquire)

    response = await client.get("resources/proxy", params={"url": url})

    assert response.status_code == 404 and calls == []


@pytest.mark.asyncio
async def test_group_hooks_do_nothing_while_the_list_file_is_broken(repo: Repository) -> None:
    called: list[list[int]] = []

    async def hook(groups):
        called.append(list(groups))

    guarded = skip_while_holds_broken(repo, hook)
    await repo.set_processing_hold_import_error("bad")
    await guarded([1])
    assert called == []
    await repo.initialize_processing_holds()
    await guarded([2])
    assert called == [[2]]
