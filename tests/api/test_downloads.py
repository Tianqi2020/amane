"""/api/downloads/*: 加入 / 取消 / 重新搜索 / 马上开始与定时任务 / 按番号查; 系列页的「下载」摘要与论坛状态的只读字段."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115.classify import Classifier, match_key
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config
from amane.db.cloud115_models import Cloud115File, Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.discard import DiscardRecord
from amane.db.models import TaskType

from ..cloud115.fake import FakeCloud115

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _enable_forum(client: AsyncClient) -> None:
    assert (await client.patch("config", json={"forum": {"enabled": True}})).status_code == 200


async def test_add_list_and_by_number(client: AsyncClient) -> None:
    added = await client.post("downloads", json={"numbers": ["abc-001", "ABC-001", "def-002"], "source": "series"})

    assert added.status_code == 202
    assert [(r["number"], r["result"]) for r in added.json()["results"]] == [
        ("ABC-001", "added"),
        ("DEF-002", "added"),
    ]
    listed = (await client.get("downloads")).json()
    assert listed["total"] == 2 and listed["counts"]["active"] == 2
    item = next(i for i in listed["items"] if i["number"] == "ABC-001")
    assert (item["state"], item["phase"], item["search_mode"], item["source"]) == (
        "pending",
        "listed",
        "listed",
        "series",
    )
    assert listed["forum"]["enabled"] is False and listed["forum"]["login_state"] == "unknown"
    one = (await client.get("downloads/by-number/abc-001")).json()
    assert one["number"] == "ABC-001" and one["download"]["state"] == "pending" and not one["in_library"]
    none = (await client.get("downloads/by-number/zzz-999")).json()
    assert none["download"] is None


async def test_validation_rejects_empty_and_unknown_fields(client: AsyncClient) -> None:
    assert (await client.post("downloads", json={"numbers": []})).status_code == 422
    assert (await client.post("downloads", json={"numbers": ["x"], "source": "nope"})).status_code == 422
    assert (await client.post("downloads/start", json={"numbers": ["x"], "mode": "later"})).status_code == 422


async def test_film_with_a_video_is_refused_and_discarded_film_becomes_redownload(
    client: AsyncClient, repo: Repository
) -> None:
    library = await repo.create_library(name="库", path="/lib")
    assert library.id is not None
    meta = await repo.upsert_metadata("ABC-001", raw={})
    assert meta.id is not None
    await repo.create_media_file(library.id, path="/lib/ABC-001.mp4", number="ABC-001", metadata_id=meta.id)
    gone = await repo.upsert_metadata("DEF-002", raw={})
    assert gone.id is not None
    assert await repo.apply_metadata_discard(gone.id, DiscardRecord(reasons=["x"], archives=[]), []) is not None

    body = (await client.post("downloads", json={"numbers": ["ABC-001", "DEF-002"]})).json()

    assert {r["number"]: r["result"] for r in body["results"]} == {"ABC-001": "in_library", "DEF-002": "added"}
    redl = (await client.get("downloads/by-number/DEF-002")).json()
    assert redl["discarded"] is True and redl["download"]["kind"] == "redownload"


async def test_discarded_film_archived_on_115_counts_as_owned(client: AsyncClient, repo: Repository) -> None:
    """(fork) Q478: 弃置了且 115 上有存档的片算已拥有, 不能加入下载; 只弃置没存档的照旧「重下」."""
    for number in ("DEF-002", "GHI-003"):
        gone = await repo.upsert_metadata(number, raw={})
        assert gone.id is not None
        assert await repo.apply_metadata_discard(gone.id, DiscardRecord(reasons=["x"], archives=[]), []) is not None
    async with repo._write_session() as session:
        session.add(
            Cloud115File(
                id="1",
                parent_id="0",
                path="/DEF-002.rar",
                name="DEF-002.rar",
                is_dir=False,
                category="archive",
                match_key=match_key("DEF-002"),
            )
        )
        await session.commit()

    body = (await client.post("downloads", json={"numbers": ["DEF-002", "GHI-003"]})).json()

    assert {r["number"]: r["result"] for r in body["results"]} == {"DEF-002": "archived", "GHI-003": "added"}
    detail = (await client.get("downloads/by-number/DEF-002")).json()
    assert detail["archived"] is True and detail["download"] is None
    assert (await client.get("downloads/by-number/GHI-003")).json()["archived"] is False


async def test_owned_on_115_without_discard_cannot_be_added(client: AsyncClient, repo: Repository) -> None:
    """(fork) Q478 (RC1 N-06①): 没弃置、115 上只有压缩包的片同样算已拥有; 结果与弃置的分开, 提示不提「撤销弃置」."""
    await repo.upsert_metadata("ZZSB-003", raw={})
    async with repo._write_session() as session:
        session.add(
            Cloud115File(
                id="1",
                parent_id="0",
                path="/ZZSB-003.rar",
                name="ZZSB-003.rar",
                is_dir=False,
                category="archive",
                match_key=match_key("ZZSB-003"),
            )
        )
        await session.commit()

    body = (await client.post("downloads", json={"numbers": ["ZZSB-003"]})).json()

    assert {r["number"]: r["result"] for r in body["results"]} == {"ZZSB-003": "on_cloud"}
    detail = (await client.get("downloads/by-number/ZZSB-003")).json()
    assert (detail["cloud_only"], detail["archived"], detail["discarded"], detail["download"]) == (
        True,
        False,
        False,
        None,
    )


async def test_list_says_what_115_has(client: AsyncClient, repo: Repository, app: Any) -> None:
    await app.state.runtime.cloud115_jobs.aclose()
    cloud = FakeCloud115()
    cloud.add("/片/ABC-001.rar", size=10, sha1="A1")
    cloud.add("/片/DEF-002.jpg", size=10, sha1="A2")
    cfg = Cloud115Config(include_paths=["/片"])
    scanner = Scanner(cloud, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100)
    assert (await scanner.run()).finished
    await client.post("downloads", json={"numbers": ["ABC-001", "DEF-002"]})

    async def listed() -> dict[str, tuple[bool, str | None]]:
        items = (await client.get("downloads")).json()["items"]
        return {i["number"]: (i["on_cloud115"], i["transfer"] and i["transfer"]["status"]) for i in items}

    assert await listed() == {"ABC-001": (True, None), "DEF-002": (False, None)}
    for kind in (Cloud115JobKind.UPLOAD, Cloud115JobKind.FETCH):
        await repo.cloud115_add_job(Cloud115Job(kind=kind, number="ABC-001", match_key=match_key("ABC-001")))
    assert await listed() == {"ABC-001": (True, "pending"), "DEF-002": (False, None)}
    before = datetime.now(UTC) - timedelta(days=1)
    for number, at, status in (
        ("ABC-001", datetime.now(UTC), Cloud115JobStatus.CANCELED),
        ("DEF-002", before, Cloud115JobStatus.DONE),  # 上次下载时的
    ):
        job = Cloud115Job(kind=Cloud115JobKind.CLOUD, number=number, match_key=match_key(number), created_at=at)
        row = await repo.cloud115_add_job(job)
        assert row.id is not None
        await repo.cloud115_change_job(row.id, status=status)
    assert await listed() == {"ABC-001": (True, "pending"), "DEF-002": (False, None)}
    await repo.cloud115_add_job(
        Cloud115Job(kind=Cloud115JobKind.CLOUD, number="DEF-002", match_key=match_key("DEF-002"))
    )
    assert await listed() == {"ABC-001": (True, "pending"), "DEF-002": (False, "pending")}


async def test_start_requires_the_forum_switch_then_schedules_or_searches_now(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    await client.post("downloads", json={"numbers": ["ABC-001", "DEF-002"]})

    refused = await client.post("downloads/start", json={"numbers": ["ABC-001"], "mode": "now"})
    assert refused.status_code == 409 and refused.json()["detail"] == "forum_disabled"

    await _enable_forum(client)
    scheduled = await client.post("downloads/start", json={"numbers": ["ABC-001"], "mode": "schedule"})
    assert scheduled.status_code == 202 and scheduled.json()["task_id"] is None
    assert (await repo.forum_tracking_get("ABC-001")) is not None

    now = await client.post("downloads/start", json={"numbers": ["DEF-002"], "mode": "now"})
    task_id = now.json()["task_id"]
    assert now.status_code == 202 and task_id
    task = await repo.get_task(task_id)
    assert task is not None and task.type is TaskType.FORUM_SEARCH and task.payload["numbers"] == ["DEF-002"]
    item = next(i for i in (await client.get("downloads")).json()["items"] if i["number"] == "DEF-002")
    assert item["phase"] in {"searching", "scheduled"} and item["search_mode"] == "scheduled"


async def test_cancel_and_research(client: AsyncClient, repo: Repository) -> None:
    await client.post("downloads", json={"numbers": ["ABC-001"]})
    await _enable_forum(client)
    await client.post("downloads/start", json={"numbers": ["ABC-001"], "mode": "schedule"})

    researched = (await client.post("downloads/research", json={"numbers": ["ABC-001"]})).json()
    assert researched["results"][0]["result"] == "listed" and await repo.forum_tracking_get("ABC-001") is None

    canceled = (await client.post("downloads/cancel", json={"numbers": ["ABC-001", "ZZZ-999"]})).json()
    assert [r["result"] for r in canceled["results"]] == ["canceled", "not_active"]
    assert (await client.get("downloads")).json()["total"] == 0
    history = (await client.get("downloads", params={"status": ["canceled"]})).json()
    assert history["total"] == 1 and history["items"][0]["status"] == "canceled"


async def test_forum_tracking_download_rows_cannot_be_deleted_or_turned_manual(
    client: AsyncClient, repo: Repository
) -> None:
    await _enable_forum(client)
    await client.post("downloads", json={"numbers": ["ABC-001"]})
    await client.post("downloads/start", json={"numbers": ["ABC-001"], "mode": "schedule"})

    assert (await client.delete("forum/tracking/ABC-001")).status_code == 409
    await client.post("forum/tracking", json={"numbers": ["ABC-001"]})
    row = await repo.forum_tracking_get("ABC-001")
    assert row is not None and row.origin == "download"  # 带番号的追踪只让它到期, 不改来源


async def test_forum_status_exposes_the_verification_state_read_only(client: AsyncClient, app: Any) -> None:
    status = (await client.get("forum/status")).json()

    assert "state" in status["login"]
    assert status["login"]["state"] in {"unknown", "logged_in", "logged_out", "needs_verify"}


async def test_start_now_with_a_forum_task_already_queued_returns_no_task(
    client: AsyncClient, repo: Repository, app: Any
) -> None:
    """(Q466 G05a-19) 已有论坛任务时「马上开始」不另排: 应答 task_id 为空、番号记为已排定, 界面据此不说「马上」."""
    await _enable_forum(client)
    await app.state.runtime.stop_workers(closing=False)
    await client.post("downloads", json={"numbers": ["ABC-001", "ABC-002"]})
    first = (await client.post("downloads/start", json={"numbers": ["ABC-001"], "mode": "now"})).json()
    second = (await client.post("downloads/start", json={"numbers": ["ABC-002"], "mode": "now"})).json()

    assert first["task_id"] is not None and second["task_id"] is None
    assert [r["result"] for r in second["results"]] == ["scheduled"]
