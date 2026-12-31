"""/provenance: 各步骤过期数与过期影片列表."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.build_info import code_version
from amane.db.repos import StageEntry
from amane.observability.provenance import ProvenanceStage, snapshots

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _seed(app: FastAPI, repo: Repository, number: str, stages: list[ProvenanceStage], *, code: str) -> int:
    """按当前生效的设置记录这些步骤, 模拟「改设置之前刮出来的影片」."""
    meta = await repo.upsert_metadata(number)
    assert meta.id is not None
    current = snapshots(app.state.runtime.config.hot, stages)
    await repo.record_provenance(
        meta.id,
        code_version=code,
        task_id=7,
        stages={s.value: StageEntry(snap.fingerprint, snap.values) for s, snap in current.items()},
    )
    return meta.id


def _stage(body: dict, name: str) -> dict:
    return next(item for item in body["stages"] if item["stage"] == name)


@pytest.mark.asyncio(loop_scope="function")
async def test_summary_counts_follow_settings_changes(client: AsyncClient, app: FastAPI, repo: Repository) -> None:
    await _seed(app, repo, "ABC-001", [ProvenanceStage.AGGREGATE, ProvenanceStage.TRANSLATE], code=code_version())
    await _seed(app, repo, "ABC-002", [ProvenanceStage.AGGREGATE], code="old-code")
    await repo.upsert_metadata("ABC-003")

    body = (await client.get("provenance/summary")).json()
    assert body["code_version"] == code_version()
    assert (body["total"], body["without_record"]) == (3, 1)
    assert [item["stage"] for item in body["stages"]] == ["aggregate", "translate", "images", "legacy_nfo", "nfo_write"]
    aggregate = _stage(body, "aggregate")
    assert (aggregate["recorded"], aggregate["unrecorded"]) == (2, 1)
    assert (aggregate["stale_settings"], aggregate["stale_code"]) == (0, 1)
    assert _stage(body, "translate")["stale_settings"] == 0
    old_fingerprint = _stage(body, "translate")["fingerprint"]

    # 只改翻译步骤的设置: 该步骤过期数 +1, 其余步骤不变.
    assert (await client.patch("config", json={"llm": {"model": "new-model"}})).status_code == 200
    after = (await client.get("provenance/summary")).json()
    assert _stage(after, "translate")["stale_settings"] == 1
    assert _stage(after, "translate")["fingerprint"] != old_fingerprint
    assert _stage(after, "aggregate")["stale_settings"] == 0

    # 不属于任何步骤的设置不产生过期.
    assert (await client.patch("config", json={"network": {"timeout": 77.0}})).status_code == 200
    again = (await client.get("provenance/summary")).json()
    assert [(i["stage"], i["stale_settings"]) for i in again["stages"]] == [
        (i["stage"], i["stale_settings"]) for i in after["stages"]
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_list_reports_changed_keys(client: AsyncClient, app: FastAPI, repo: Repository) -> None:
    first = await _seed(app, repo, "ABC-001", [ProvenanceStage.TRANSLATE], code=code_version())
    await _seed(app, repo, "ABC-002", [ProvenanceStage.AGGREGATE], code=code_version())
    recorded = snapshots(app.state.runtime.config.hot, [ProvenanceStage.TRANSLATE])[ProvenanceStage.TRANSLATE]

    assert (await client.get("provenance/stale", params={"stage": "translate"})).json()["items"] == []

    resp = await client.patch(
        "config", json={"llm": {"model": "new-model"}, "scraping": {"field_language": {"title": "jp"}}}
    )
    assert resp.status_code == 200
    body = (await client.get("provenance/stale", params={"stage": "translate", "limit": 10})).json()
    assert body["total"] == 1
    assert body["fingerprint"] != recorded.fingerprint
    (item,) = body["items"]
    assert item["metadata_id"] == first
    assert item["number"] == "ABC-001"
    assert item["recorded_fingerprint"] == recorded.fingerprint
    assert item["task_id"] == 7
    assert item["code_version"] == code_version()
    assert item["recorded_at"] is not None
    assert item["changed_keys"] == ["llm.model", "scraping.field_language.title"]

    paged = (await client.get("provenance/stale", params={"stage": "translate", "limit": 1, "offset": 1})).json()
    assert (paged["items"], paged["total"]) == ([], 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_model_version_upgrade_is_not_a_settings_change(
    client: AsyncClient, app: FastAPI, repo: Repository
) -> None:
    """换型号版本、改裁决用的模型都不算「受影响的片」; 换别家模型仍算, 且「全部重做」只选到它们."""
    for body in ({"llm": {"model": "claude-opus-5-5"}}, {"nfo_import": {"model": "claude-opus-5-5"}}):
        assert (await client.patch("config", json=body)).status_code == 200
    await _seed(app, repo, "ABC-001", list(ProvenanceStage), code=code_version())

    upgraded = {"llm": {"model": "claude-opus-latest"}, "nfo_import": {"model": "claude-sonnet-latest"}}
    assert (await client.patch("config", json=upgraded)).status_code == 200
    body = (await client.get("provenance/summary")).json()
    assert {i["stage"]: i["stale_settings"] for i in body["stages"]} == dict.fromkeys(
        (stage.value for stage in ProvenanceStage), 0
    )
    assert (await client.get("provenance/stale", params={"stage": "translate"})).json()["total"] == 0
    seen = (await client.get("provenance/stale", params={"stage": "translate"})).json()["seen"]
    redo = await client.post("provenance/redo", json={"stage": "translate", "all_stale": True, "seen": seen})
    assert redo.json()["requested"] == 0

    assert (await client.patch("config", json={"llm": {"model": "qwen3:14b"}})).status_code == 200
    body = (await client.get("provenance/stale", params={"stage": "translate"})).json()
    assert [item["changed_keys"] for item in body["items"]] == [["llm.model"]]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"stage": "nope"},
        {"stage": "translate", "limit": 0},
        {"stage": "translate", "limit": 501},
        {"stage": "translate", "offset": -1},
    ],
    ids=["missing-stage", "unknown-stage", "limit-zero", "limit-too-large", "negative-offset"],
)
async def test_stale_rejects_bad_params(client: AsyncClient, params: dict[str, str | int]) -> None:
    assert (await client.get("provenance/stale", params=params)).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_deleting_metadata_removes_its_provenance(client: AsyncClient, app: FastAPI, repo: Repository) -> None:
    metadata_id = await _seed(app, repo, "ABC-001", [ProvenanceStage.AGGREGATE], code=code_version())
    assert await repo.delete_metadata(metadata_id)
    assert await repo.get_provenance(metadata_id) is None
    assert (await client.get("provenance/summary")).json()["without_record"] == 0
