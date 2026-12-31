"""POST /provenance/redo: 步骤到任务的对应、去重、all_stale、没有文件的影片, 以及重做后来历指纹更新 (端到端)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.build_info import code_version
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.db.models import TaskStatus, TaskType
from amane.db.repos import StageEntry
from amane.enums import SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.observability.provenance import ProvenanceStage, snapshots

if TYPE_CHECKING:
    from collections.abc import Iterable

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository
    from amane.media import ResourceStore

S = ProvenanceStage


async def _seed(app: FastAPI, repo: Repository, number: str, stages: Iterable[S] = tuple(S)) -> int:
    """按当前生效的设置记录这些步骤, 模拟「改设置之前刮出来的影片」."""
    meta = await repo.upsert_metadata(number)
    assert meta.id is not None
    current = snapshots(app.state.runtime.config.hot, list(stages))
    await repo.record_provenance(
        meta.id,
        code_version=code_version(),
        task_id=7,
        stages={s.value: StageEntry(snap.fingerprint, snap.values) for s, snap in current.items()},
    )
    return meta.id


async def _redo(client: AsyncClient, stage: S, **body: Any) -> dict[str, Any]:
    if body.get("all_stale") and "seen" not in body:  # (fork) 带上看到的过期清单版本
        listed = await client.get("provenance/stale", params={"stage": stage.value})
        body["seen"] = listed.json()["seen"]
    resp = await client.post("provenance/redo", json={"stage": stage.value, **body})
    assert resp.status_code == 202, resp.text
    return resp.json()


async def _tasks(repo: Repository, task_type: TaskType) -> list[dict[str, Any]]:
    return [dict(t.payload) for t in await repo.find_tasks(task_types=[task_type])]


@pytest.mark.asyncio(loop_scope="function")
async def test_request_needs_exactly_one_scope(client: AsyncClient, stop_worker: None) -> None:
    for body in ({"stage": "images"}, {"stage": "images", "metadata_ids": [1], "all_stale": True}):
        assert (await client.post("provenance/redo", json=body)).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("stage", "use_cache"),
    [(S.AGGREGATE, []), (S.TRANSLATE, ["metadata"]), (S.IMAGES, ["metadata", "trans"])],
)
async def test_scrape_stages_dispatch_scrape_without_file(
    client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None, stage: S, use_cache: list[str]
) -> None:
    meta_id = await _seed(app, repo, "ABC-001")
    body = await _redo(client, stage, metadata_ids=[meta_id, meta_id, 9999])
    assert (body["requested"], body["dispatched"], body["missing"], body["already_queued"]) == (2, 1, 1, 0)
    assert len(body["task_ids"]) == 1
    (payload,) = await _tasks(repo, TaskType.SCRAPE)
    assert payload["number"] == "ABC-001"
    assert sorted(payload["use_cache"]) == use_cache
    assert payload["media_file_id"] is None
    assert "legacy_nfo" not in payload


@pytest.mark.asyncio(loop_scope="function")
async def test_dedup_respects_how_much_a_queued_scrape_redoes(
    client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None
) -> None:
    meta_id = await _seed(app, repo, "ABC-001")
    assert (await _redo(client, S.IMAGES, metadata_ids=[meta_id]))["dispatched"] == 1
    assert (await _redo(client, S.IMAGES, metadata_ids=[meta_id]))["already_queued"] == 1
    # 只用缓存的排队刮削不含重译, 也不含重爬: 照常再派.
    assert (await _redo(client, S.TRANSLATE, metadata_ids=[meta_id]))["dispatched"] == 1
    assert (await _redo(client, S.AGGREGATE, metadata_ids=[meta_id]))["dispatched"] == 1
    # 不用缓存的整步重做已包含重译与图片, 也不覆盖更弱的排队载荷.
    again = await _redo(client, S.TRANSLATE, metadata_ids=[meta_id])
    assert (again["dispatched"], again["already_queued"]) == (0, 1)
    assert len(await _tasks(repo, TaskType.SCRAPE)) == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_running_scrape_counts_as_active(
    client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None
) -> None:
    meta_id = await _seed(app, repo, "ABC-001")
    assert (await _redo(client, S.AGGREGATE, metadata_ids=[meta_id]))["dispatched"] == 1
    claimed = await repo.claim_next_task()
    assert claimed is not None
    assert claimed.status is TaskStatus.RUNNING
    assert (await _redo(client, S.AGGREGATE, metadata_ids=[meta_id]))["already_queued"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_all_stale_only_picks_stale_for_that_stage(
    client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None
) -> None:
    await _seed(app, repo, "ABC-001")
    assert (await client.patch("config", json={"llm": {"model": "new-model"}})).status_code == 200
    await _seed(app, repo, "ABC-002")  # 改设置之后记录的: 不过期
    await repo.upsert_metadata("ABC-003")  # 没有记录: 不算过期

    body = await _redo(client, S.TRANSLATE, all_stale=True)
    assert (body["requested"], body["dispatched"]) == (1, 1)
    assert [p["number"] for p in await _tasks(repo, TaskType.SCRAPE)] == ["ABC-001"]
    # 设置没动过的步骤没有过期的片.
    assert (await _redo(client, S.AGGREGATE, all_stale=True))["requested"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_legacy_nfo_needs_a_file(client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None) -> None:
    await repo.create_library(name="lib", path="/")
    with_file = await _seed(app, repo, "ABC-001")
    without_file = await _seed(app, repo, "ABC-002")
    older = await repo.create_media_file(library_id=1, path="/a/ABC-001.mp4", metadata_id=with_file)
    await repo.create_media_file(library_id=1, path="/a/ABC-001-b.mp4", metadata_id=with_file)

    body = await _redo(client, S.LEGACY_NFO, metadata_ids=[with_file, without_file])
    assert (body["dispatched"], body["no_file"]) == (1, 1)
    (payload,) = await _tasks(repo, TaskType.SCRAPE)
    assert payload["legacy_nfo"] is True
    assert payload["media_file_id"] == older.id
    assert sorted(payload["use_cache"]) == ["metadata", "trans"]
    # 排队的是带旧 NFO 的刮削: 再点不重复派; 普通刮削不算.
    assert (await _redo(client, S.LEGACY_NFO, metadata_ids=[with_file]))["already_queued"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_write_organizes_files_in_place(
    client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None
) -> None:
    final = await repo.create_library(name="final", path="/final")
    staging = await repo.create_library(name="staging", path="/staging", organize_target_id=final.id)
    assert final.id is not None and staging.id is not None
    placed = await _seed(app, repo, "ABC-001")
    two_files = await _seed(app, repo, "ABC-002")
    waiting = await _seed(app, repo, "ABC-003")
    bare = await _seed(app, repo, "ABC-004")
    f1 = await repo.create_media_file(library_id=final.id, path="/final/ABC-001.mp4", metadata_id=placed)
    f2 = await repo.create_media_file(library_id=final.id, path="/final/ABC-002.mp4", metadata_id=two_files)
    f3 = await repo.create_media_file(library_id=final.id, path="/final/ABC-002-b.mp4", metadata_id=two_files)
    await repo.create_media_file(library_id=staging.id, path="/staging/ABC-003.mp4", metadata_id=waiting)

    body = await _redo(client, S.NFO_WRITE, metadata_ids=[placed, two_files, waiting, bare])
    assert (body["dispatched"], body["no_file"], body["already_queued"]) == (2, 2, 0)
    (payload,) = await _tasks(repo, TaskType.ORGANIZE)
    assert payload["library_id"] == final.id
    assert sorted(payload["media_file_ids"]) == sorted(i for i in (f1.id, f2.id, f3.id) if i is not None)
    assert payload["write_nfo"] is None

    again = await _redo(client, S.NFO_WRITE, metadata_ids=[placed, two_files])
    assert (again["dispatched"], again["already_queued"]) == (0, 2)
    assert len(await _tasks(repo, TaskType.ORGANIZE)) == 1


class _Crawler:
    name = SiteName.JAVDB

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        return MediaMetadata.model_validate({"number": "ABC-001", "title": "T", "actors": ["A"], "studio": "S"})


class _Factory:
    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: _Crawler() for name in names if name == "javdb"}


@pytest.mark.asyncio(loop_scope="function")
async def test_redo_then_run_clears_stale(
    client: AsyncClient, app: FastAPI, repo: Repository, resource_store: ResourceStore, stop_worker: None
) -> None:
    meta_id = await _seed(app, repo, "ABC-001")
    config = app.state.runtime.config
    # 聚合步骤的设置: 改一项, 该片变为过期.
    assert (await client.patch("config", json={"r18": {"db_name": "other_db"}})).status_code == 200
    listed = (await client.get("provenance/stale", params={"stage": "aggregate"})).json()
    assert [item["metadata_id"] for item in listed["items"]] == [meta_id]

    body = await _redo(client, S.AGGREGATE, all_stale=True)
    assert body["dispatched"] == 1
    (task,) = await repo.find_tasks(task_types=[TaskType.SCRAPE])
    handler = ScrapeHandler(repo=repo, factory=_Factory(), resource_store=resource_store, pipeline_config=_hot(config))
    result = await handler.handle(ScrapePayload.model_validate(task.payload))
    assert result.success is True

    after = (await client.get("provenance/stale", params={"stage": "aggregate"})).json()
    assert after["items"] == []
    summary = (await client.get("provenance/summary")).json()
    aggregate = next(item for item in summary["stages"] if item["stage"] == "aggregate")
    assert aggregate["stale_settings"] == 0


def _hot(config: Any) -> HotSettings:
    return config.hot


@pytest.mark.asyncio(loop_scope="function")
async def test_redo_of_sibling_carries_variant_and_dispatches_both(
    client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None
) -> None:
    """同号两部片: 兄弟条目的重做载荷带 variant, 主条目与兄弟条目同批重做时两条都派发 (番号大小写不计)."""
    main_id = await _seed(app, repo, "ABC-001")
    sibling = await repo.upsert_metadata("abc-001", variant="2009")
    assert sibling.id is not None
    body = await _redo(client, S.AGGREGATE, metadata_ids=[main_id, sibling.id])
    assert (body["dispatched"], body["already_queued"]) == (2, 0)
    payloads = sorted(await _tasks(repo, TaskType.SCRAPE), key=lambda p: p.get("variant", ""))
    assert [p.get("variant", "") for p in payloads] == ["", "2009"]
    # 再重做一次: 各自已有排队任务, 都不再派.
    again = await _redo(client, S.AGGREGATE, metadata_ids=[main_id, sibling.id])
    assert (again["dispatched"], again["already_queued"]) == (0, 2)


@pytest.mark.asyncio(loop_scope="function")
async def test_queued_file_scrape_counts_for_the_files_own_entry(
    client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None
) -> None:
    """实测 C: 兄弟条目的文件有排队中的刮削 (载荷没有 variant): 只算兄弟条目已有任务, 主条目的重做照常派发."""
    main_id = await _seed(app, repo, "ABC-001")
    sibling = await repo.upsert_metadata("ABC-001", variant="2009")
    assert sibling.id is not None
    library = await repo.create_library(name="lib", path="C:/x")
    assert library.id is not None
    media = await repo.create_media_file(library.id, path="C:/x/ABC-001.mp4", number="ABC-001", metadata_id=sibling.id)
    assert media.id is not None
    await repo.submit_scrape_tasks([ScrapePayload(number="ABC-001", media_file_id=media.id, use_cache=set())])
    main = await _redo(client, S.AGGREGATE, metadata_ids=[main_id])
    assert (main["dispatched"], main["already_queued"]) == (1, 0)
    other = await _redo(client, S.AGGREGATE, metadata_ids=[sibling.id])
    assert (other["dispatched"], other["already_queued"]) == (0, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_all_stale_needs_the_listed_version(client: AsyncClient, stop_worker: None) -> None:
    """(fork) 不带版本不当全部; 版本对不上什么都不做."""
    body = {"stage": "translate", "all_stale": True}
    assert (await client.post("provenance/redo", json=body)).status_code == 422
    assert (await client.post("provenance/redo", json=body | {"seen": "old"})).status_code == 409
