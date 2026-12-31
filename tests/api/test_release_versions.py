"""/release-versions: 影片版本的自动识别、手动选择与片长随版本; /lineage/movie 的旧比对记录按版次复核."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.db.models import NfoFieldReview, NfoReviewStatus
from amane.enums import MetadataField

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

N = "ABC-123"
TITLE = "普通のタイトル"
SPECIAL = TITLE + "【MGSだけのおまけ映像付き+15分】"


def _raw(mgs_title: str = SPECIAL, mgs_runtime: int = 135) -> dict[str, Any]:
    return {
        "dmm": {"number": N, "title": TITLE, "runtime": 120, "external_id": "abc00123"},
        "javbus": {"number": N, "title": TITLE, "runtime": 120},
        "mgstage": {"number": N, "title": mgs_title, "runtime": mgs_runtime},
    }


async def _film(repo: Repository, *, minutes: float | None, raw: dict[str, Any] | None = None) -> int:
    meta = await repo.upsert_metadata(N, title=TITLE, runtime=120, field_sources={"runtime": "dmm"}, raw=raw or _raw())
    assert meta.id is not None
    if minutes is not None:
        lib = await repo.create_library(name="lib", path="/lib")
        assert lib.id is not None
        await repo.create_media_file(lib.id, path=f"/lib/{N}.mp4", number=N, metadata_id=meta.id, duration=minutes * 60)
    return meta.id


@pytest.mark.parametrize(
    ("minutes", "detected", "matched_sites"),
    [
        (135.1, "MGSTAGE 特典版", ["mgstage"]),
        (120.0, "DMM 数字版", ["dmm", "javbus"]),
        # 文件时长未知: 按影片片长 120 (MGS 特典版降级, 不参与)
        (None, "DMM 数字版", ["dmm", "javbus"]),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_detected_version(
    client: AsyncClient, repo: Repository, minutes: float | None, detected: str, matched_sites: list[str]
) -> None:
    metadata_id = await _film(repo, minutes=minutes)
    body = (await client.get(f"release-versions/movie/{metadata_id}")).json()
    assert (body["detected"], body["effective"], body["manual"]) == (detected, detected, None)
    assert sorted(p["site"] for p in body["products"] if p["matched"]) == matched_sites
    assert "DOD" in body["categories"] and "DOD" in body["manual_only"]
    # 下拉里各版本括号里的片长: 选它时片长取自的商品; 只能手动选的 DOD 没有对应商品, 不列
    assert body["category_minutes"]["DMM 数字版"] == 120
    assert body["category_minutes"]["MGSTAGE 特典版"] == 135
    assert "DOD" not in body["category_minutes"]


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_choice_follows_runtime_and_can_be_undone(client: AsyncClient, repo: Repository) -> None:
    metadata_id = await _film(repo, minutes=120.0)

    # 只能手动选的版本: 没有对应商品, 片长不动
    body = (await client.put(f"release-versions/movie/{metadata_id}", json={"name": "DOD"})).json()
    assert (body["manual"], body["effective"], body["detected"]) == ("DOD", "DOD", "DMM 数字版")
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.runtime == 120 and "runtime" not in (meta.locked_fields or [])

    # 选 MGS 特典版: 片长改用 MGS 那件商品的 135 并锁定
    body = (await client.put(f"release-versions/movie/{metadata_id}", json={"name": "MGSTAGE 特典版"})).json()
    assert body["effective"] == "MGSTAGE 特典版"
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    assert (meta.runtime, meta.field_sources["runtime"]) == (135, "mgstage")
    assert MetadataField.RUNTIME in (meta.locked_fields or [])

    # 撤销: 回到自动识别, 片长保持
    body = (await client.put(f"release-versions/movie/{metadata_id}", json={"name": None})).json()
    assert (body["manual"], body["effective"]) == (None, "DMM 数字版")
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.runtime == 135
    assert await repo.get_release_version_choice(metadata_id) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_choosing_a_version_closes_the_pending_edition_review(client: AsyncClient, repo: Repository) -> None:
    metadata_id = await _film(repo, minutes=None)
    review = NfoFieldReview(
        metadata_id=metadata_id,
        field=MetadataField.TITLE,
        status=NfoReviewStatus.PENDING,
        reason="规则: 版次待定: 文件与各来源片长冲突",
    )
    await repo.sync_rule_reviews(metadata_id, [review], managed=(MetadataField.TITLE,))
    assert (await repo.list_nfo_reviews(metadata_id=metadata_id, limit=10))[0]

    await client.put(f"release-versions/movie/{metadata_id}", json={"name": "DOD"})

    assert not (await repo.list_nfo_reviews(metadata_id=metadata_id, limit=10))[0]


@pytest.mark.asyncio(loop_scope="function")
async def test_invalid_requests(client: AsyncClient, repo: Repository) -> None:
    metadata_id = await _film(repo, minutes=None)
    resp = await client.put(f"release-versions/movie/{metadata_id}", json={"name": "不存在的版本"})
    assert resp.status_code == 422 and "不存在的版本" in resp.json()["detail"]
    assert await repo.get_release_version_choice(metadata_id) is None
    assert (await client.get("release-versions/movie/999999")).status_code == 404
    assert (await client.put("release-versions/movie/999999", json={"name": "DOD"})).status_code == 404
    assert (await client.put(f"release-versions/movie/{metadata_id}", json={})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_choice_removed_from_registry_and_deleted_with_film(client: AsyncClient, repo: Repository) -> None:
    metadata_id = await _film(repo, minutes=None)
    await repo.set_release_version_choice(metadata_id, "已删掉的版本")
    body = (await client.get(f"release-versions/movie/{metadata_id}")).json()
    assert (body["manual"], body["manual_known"], body["effective"]) == ("已删掉的版本", False, "已删掉的版本")
    assert await repo.delete_metadata(metadata_id)
    assert await repo.list_release_version_choices() == {}


@pytest.mark.parametrize(
    ("raw", "minutes", "field", "shown"),
    [
        # 文件就是 MGS 特典版: 取值与文件贴合, 不再列出
        (_raw(), 135.0, "runtime", False),
        # 文件时长未知, MGS 标题带加长标记: 多数站是另一版次, 不再列出
        (_raw(), None, "runtime", False),
        # 版次判不出: 照旧列出
        (_raw(mgs_title=TITLE, mgs_runtime=126), None, "runtime", True),
        # 非商品级字段不受版次影响
        (_raw(), 135.0, "directors", True),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_stored_disagreements_are_rescoped(
    app: FastAPI,
    client: AsyncClient,
    repo: Repository,
    raw: dict[str, Any],
    minutes: float | None,
    field: str,
    shown: bool,
) -> None:
    metadata_id = await _film(repo, minutes=minutes, raw=raw)
    chosen = raw["mgstage"]["runtime"] if field == "runtime" else ["甲"]
    other = 120 if field == "runtime" else ["乙"]
    await app.state.runtime.lineage_store.record_disagreements(
        [
            {
                "field": field,
                "chosen_source": "mgstage",
                "majority": {"value": other, "sites": ["dmm", "javbus"]},
                "values": {"mgstage": chosen, "dmm": other, "javbus": other},
            }
        ],
        number=N,
        metadata_id=metadata_id,
    )
    body = (await client.get(f"lineage/movie/{metadata_id}")).json()
    assert ([d["field"] for d in body["disagreements"]] == [field]) is shown
