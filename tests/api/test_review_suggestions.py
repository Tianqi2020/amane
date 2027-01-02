"""共演 / 演员资料来源待审的「建议批量确认」接口 (用户 12-18 #4)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import ReviewSuggestionKind
from amane.db.repos.review_suggestions import SuggestionDraft

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


def _entry(name: str) -> dict:
    return {
        "name": name,
        "status": "pending",
        "reason": "single_source",
        "sources": ["javdb"],
        "groups": ["javdb"],
        "written": {"javdb": name},
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_suggest_without_llm_does_nothing_and_says_so(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="RSG-001", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("甲")])
    got = (await client.post("review-suggestions/costar/suggest")).json()
    assert got == {"asked": 0, "suggested": 0, "failed": 0, "unavailable": True}
    assert (await client.post("review-suggestions/nonsense/suggest")).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_list_and_confirm_costar_suggestions(client: AsyncClient, repo: Repository) -> None:
    """(Q431) 批量确认要带用户看到的条目, 清单打开之后新出的建议不动."""
    meta = await repo.upsert_metadata(number="RSG-002", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("甲"), _entry("乙"), _entry("丙")])
    await repo.put_review_suggestions(
        ReviewSuggestionKind.COSTAR,
        [
            SuggestionDraft(meta.id, "甲", "adopt", 0.95, "演员库里有完整资料"),
            SuggestionDraft(meta.id, "乙", "reject", 0.9, "是男优"),
            SuggestionDraft(meta.id, "丙", "adopt", 0.3, "拿不准"),
        ],
    )
    listed = (await client.get("review-suggestions/costar/batch")).json()
    assert listed["total"] == 2 and {i["subject"].split(" · ")[1] for i in listed["items"]} == {"甲", "乙"}
    assert (await client.post("review-suggestions/costar/batch-confirm", json={"items": []})).status_code == 422

    assert (await client.post("review-suggestions/costar/batch-confirm", json={})).status_code == 422
    ids = [i["ref_id"] for i in listed["items"]]
    picks = [{"ref_id": i["ref_id"], "choice": i["choice"]} for i in listed["items"]]
    flipped = [p | {"choice": "reject" if p["choice"] == "adopt" else "adopt"} for p in picks]
    stale = (await client.post("review-suggestions/costar/batch-confirm", json={"items": flipped})).json()
    assert stale["done"] == [] and sorted(stale["skipped"]) == sorted(ids)  # (fork) 结论对不上不执行
    # 清单打开之后新出的建议: 不在请求里, 不动
    await repo.put_review_suggestions(
        ReviewSuggestionKind.COSTAR, [SuggestionDraft(meta.id, "丙", "adopt", 0.99, "后来查到了")]
    )

    done = (await client.post("review-suggestions/costar/batch-confirm", json={"items": picks})).json()
    assert len(done["done"]) == 2 and done["failed"] == {} and done["skipped"] == []
    states = {i["name"]: i["status"] for i in (await client.get(f"metadata/{meta.id}/costars")).json()["items"]}
    assert states == {"甲": "adopted", "乙": "revoked", "丙": "pending"}
    assert (await client.get("review-suggestions/costar/batch")).json()["total"] == 1  # 后出的那条还在清单里
    again = (await client.post("review-suggestions/costar/batch-confirm", json={"items": picks})).json()
    assert again["done"] == [] and sorted(again["skipped"]) == sorted(ids)


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_threshold_is_the_same_min_as_facet_dedup(client: AsyncClient, repo: Repository) -> None:
    """门槛口径与分类重名一致: ``min(batch_confirm_threshold, min_confidence)`` (默认 0.8), 0.85 的建议也进清单, 不留 0.8~0.9 的空档."""
    meta = await repo.upsert_metadata(number="RSG-003", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("甲"), _entry("乙")])
    await repo.put_review_suggestions(
        ReviewSuggestionKind.COSTAR,
        [
            SuggestionDraft(meta.id, "甲", "adopt", 0.85, "有资料"),
            SuggestionDraft(meta.id, "乙", "adopt", 0.75, "拿不准"),
        ],
    )
    listed = (await client.get("review-suggestions/costar/batch")).json()
    assert listed["threshold"] == 0.8 and [i["subject"].split(" · ")[1] for i in listed["items"]] == ["甲"]
    facet = (await client.get("facet-dedup-reviews/batch-suggestions")).json()
    assert facet["threshold"] == listed["threshold"]
