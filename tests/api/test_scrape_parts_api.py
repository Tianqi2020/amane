"""按部分重刮的提交入口: ``ScrapeRequest`` / 批量提交 / 影片批量重刮带 ``parts`` / ``only_sites`` / ``fresh_sites``."""

from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from pydantic import ValidationError

from amane.api.models import ScrapeRequest
from amane.db.models import TaskType
from amane.db.repos.tasks import _merge_queued_scrape
from amane.handlers.models import ScrapePart
from amane.observability.provenance import ProvenanceStage

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest_asyncio.fixture(autouse=True)
async def _seed_library(repo: Repository) -> None:
    if await repo.get_library(1) is None:
        await repo.create_library(name="default", path="/")


def test_default_request_keeps_the_whole_film_payload() -> None:
    payload = ScrapeRequest(number="ABC-123").build_payload(None)
    assert payload is not None
    dumped = payload.model_dump(mode="json")
    assert not ({"parts", "only_sites", "fresh_sites"} & set(dumped))  # 默认载荷不带新键
    assert payload.no_organize is False


@pytest.mark.parametrize(
    ("body", "no_organize"),
    [
        ({"parts": ["images"]}, True),  # 按部分重刮默认不排整理
        ({"parts": ["images"], "no_organize": False}, False),  # 明确给了就听它的
        ({"only_sites": ["javdb"]}, False),  # 只点名站不改整理行为 (同上游补抓)
    ],
)
def test_parts_request_defaults(body: dict[str, Any], no_organize: bool) -> None:
    payload = ScrapeRequest(number="ABC-123", **body).build_payload(None)
    assert payload is not None and payload.no_organize is no_organize


def test_request_cleans_site_names_and_rejects_unknown_parts() -> None:
    req = ScrapeRequest(number="ABC-123", only_sites=[" javdb ", "", "dmm", "javdb"], fresh_sites=["dmm "])
    assert req.only_sites == ["javdb", "dmm"] and req.fresh_sites == ["dmm"]
    with pytest.raises(ValidationError):
        ScrapeRequest.model_validate({"number": "ABC-123", "parts": ["everything"]})


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ({"number": "A"}, {"number": "A", "parts": ["images"]}, {"number": "A"}),  # 整部不被部分降级
        ({"number": "A", "parts": ["images"]}, {"number": "A"}, {"number": "A"}),  # 整部取代部分
        # 新的只含 only_sites 也是部分; 旧的整部保留, 新点名的站并进旧的 fresh_sites, 参数合并
        (
            {"number": "A", "use_cache": ["metadata", "trans"], "fresh_sites": ["x"]},
            {"number": "A", "only_sites": ["dmm"], "use_cache": ["metadata"], "legacy_nfo": True, "no_organize": True},
            {
                "number": "A",
                "use_cache": ["metadata"],
                "fresh_sites": ["x", "dmm"],
                "legacy_nfo": True,
                "no_organize": True,
            },
        ),
        (  # 旧的是只补抓指定站, 新的整部: 整部取代
            {"number": "A", "only_sites": ["dmm"]},
            {"number": "A", "use_cache": ["metadata"]},
            {"number": "A", "use_cache": ["metadata"]},
        ),
        (  # 只有一方要重置: 用那一方的字段
            {"number": "A", "reimport_reset": True, "reimport_fields": ["title"]},
            {"number": "A", "only_sites": ["dmm"]},
            {"number": "A", "reimport_reset": True, "reimport_fields": ["title"], "fresh_sites": ["dmm"]},
        ),
        (  # 两方都要重置: 并集
            {"number": "A", "parts": ["metadata"], "reimport_reset": True, "reimport_fields": ["title"]},
            {"number": "A", "parts": ["metadata"], "reimport_reset": True, "reimport_fields": ["plot"]},
            {
                "number": "A",
                "parts": ["metadata"],
                "only_sites": [],
                "fresh_sites": [],
                "reimport_reset": True,
                "reimport_fields": ["plot", "title"],
            },
        ),
        (  # 一方字段为空 = 全部字段
            {"number": "A", "reimport_reset": True},
            {"number": "A", "only_sites": ["dmm"], "reimport_reset": True, "reimport_fields": ["plot"]},
            {"number": "A", "reimport_reset": True, "fresh_sites": ["dmm"]},
        ),
        (  # 一方没有 parts (全部步骤): 并集也是全部步骤
            {"number": "A", "only_sites": ["dmm"], "readjudicate": True},
            {"number": "A", "parts": ["images"], "only_sites": ["javdb"]},
            {"number": "A", "only_sites": ["dmm", "javdb"], "fresh_sites": [], "readjudicate": True},
        ),
        (
            {"number": "A", "parts": ["images"], "only_sites": ["dmm"]},
            {"number": "A", "parts": ["translation"], "only_sites": ["javdb"], "use_cache": []},
            {
                "number": "A",
                "parts": ["images", "translation"],
                "only_sites": ["dmm", "javdb"],
                "fresh_sites": [],
                "use_cache": [],
            },
        ),
    ],
)
def test_queued_scrape_overwrite_merges_parts(
    old: dict[str, Any], new: dict[str, Any], expected: dict[str, Any]
) -> None:
    assert _merge_queued_scrape(old, new) == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_submit_and_batch_submit_carry_parts(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    await repo.upsert_metadata(number="PT-001")  # 只重做一部分要求条目已存在 (提交时校验)
    await repo.upsert_metadata(number="PT-002")
    body = {"type": "scrape", "number": "PT-001", "parts": ["images", "translation"], "only_sites": ["dmm"]}
    single = await client.post("tasks", json=body)
    assert single.status_code == 202, single.text
    payload = single.json()["payload"]
    assert sorted(payload["parts"]) == ["images", "translation"]
    assert payload["only_sites"] == ["dmm"] and payload["no_organize"] is True

    batch = await client.post("tasks/batch/submit", json={"submissions": [{**body, "number": "PT-002"}]})
    assert batch.status_code == 202, batch.text
    assert batch.json()["submitted"] == 1
    bad = await client.post("tasks", json={"type": "scrape", "number": "PT-003", "parts": ["nope"]})
    assert bad.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_metadata_batch_scrape_carries_parts(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    meta = await repo.upsert_metadata(number="PT-010")
    assert meta.id is not None
    resp = await client.post(
        "metadata/batch/scrape",
        json={"ids": [meta.id], "parts": ["metadata"], "only_sites": ["dmm"], "use_cache": []},
    )
    assert resp.status_code == 202, resp.text
    task = await repo.get_task(resp.json()["task_ids"][0])
    assert task is not None and task.type == TaskType.SCRAPE
    assert task.payload["parts"] == [ScrapePart.metadata] and task.payload["only_sites"] == ["dmm"]
    assert task.payload["no_organize"] is True
    plain = await client.post("metadata/batch/scrape", json={"ids": [meta.id]})
    plain_task = await repo.get_task(plain.json()["task_ids"][0])
    assert plain_task is not None and "parts" not in plain_task.payload and not plain_task.payload.get("no_organize")


@pytest.mark.parametrize(
    ("body", "ok"),
    [
        ({"reimport_reset": True}, True),
        ({"reimport_reset": True, "parts": ["metadata"]}, True),
        ({"reimport_reset": True, "parts": ["metadata", "images"]}, True),
        ({"reimport_reset": True, "parts": ["images"]}, False),
        ({"reimport_reset": True, "parts": ["translation"]}, False),
        ({"parts": ["images"]}, True),
    ],
)
def test_batch_reimport_reset_needs_the_metadata_part(body: dict[str, Any], ok: bool) -> None:
    from amane.api.models.metadata import MetadataBatchScrapeRequest

    if ok:
        MetadataBatchScrapeRequest.model_validate({"ids": [1], **body})
    else:
        with pytest.raises(ValidationError):
            MetadataBatchScrapeRequest.model_validate({"ids": [1], **body})


@pytest.mark.parametrize(
    ("stage", "payload", "covered"),
    [
        (ProvenanceStage.LEGACY_NFO, {"legacy_nfo": True}, True),
        (ProvenanceStage.LEGACY_NFO, {"legacy_nfo": True, "parts": ["metadata"]}, True),
        (ProvenanceStage.LEGACY_NFO, {"legacy_nfo": True, "parts": ["images"]}, False),  # 只重做图片不读旧 NFO
        (ProvenanceStage.LEGACY_NFO, {"legacy_nfo": True, "parts": ["translation"]}, False),
        (ProvenanceStage.LEGACY_NFO, {"parts": ["metadata"]}, False),
        (ProvenanceStage.IMAGES, {"parts": ["images"], "use_cache": ["metadata", "trans"]}, True),
        (ProvenanceStage.IMAGES, {"parts": ["translation"]}, False),
        (ProvenanceStage.TRANSLATE, {"parts": ["metadata"], "use_cache": ["metadata"]}, True),
    ],
)
def test_provenance_redo_cover_check(stage: ProvenanceStage, payload: dict[str, Any], covered: bool) -> None:
    from amane.api.support.provenance_redo import _scrape_covers

    assert _scrape_covers(stage)(payload) is covered


@pytest.mark.parametrize(
    ("body", "expected"), [({"parts": ["images"]}, True), ({}, False), ({"parts": ["translation"]}, False)]
)
def test_refetching_images_by_hand_ignores_the_retry_interval(body: dict, expected: bool) -> None:
    payload = ScrapeRequest(number="ABC-123", **body).build_payload(None)
    assert payload is not None and payload.refetch_images is expected


def test_whole_scrape_replacing_a_queued_refetch_keeps_it() -> None:
    old = {"number": "A", "parts": ["images"], "refetch_images": True}
    assert _merge_queued_scrape(old, {"number": "A"}) == {"number": "A", "refetch_images": True}
