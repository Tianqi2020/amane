"""(fork) 导演 / 厂牌待审按官方资料库编号定 (``handlers/facet_official_ids.py``); 全部用合成数据."""

from __future__ import annotations

import pytest

from amane.config import HotSettings
from amane.db.models import FacetDedupSource, FacetKind
from amane.db.repo_types import FacetGroupDraft
from amane.db.repository import Repository
from amane.handlers import facet_official_ids
from amane.handlers.facet_official_ids import judge_names
from amane.reviews.rejudge.protocol import RejudgeOutcome


def test_two_ids_with_own_works_are_two_entries() -> None:
    outcome, _, detail = judge_names(
        FacetKind.PUBLISHER, ["甲社（月）", "甲社（霧）"], {"甲社（月）": {1: 3}, "甲社（霧）": {2: 5}}
    )
    assert outcome is RejudgeOutcome.AUTO and detail == {"decline": True}


def test_only_one_side_has_works_is_a_spelling_variant() -> None:
    outcome, _, detail = judge_names(
        FacetKind.PUBLISHER, ["ACME", "エーシーエムイー"], {"ACME": {1: 3}, "エーシーエムイー": {2: 0}}
    )
    assert outcome is RejudgeOutcome.AUTO and detail["canonical"] == "ACME"


def test_titled_director_merges_into_the_plain_name_even_with_its_own_id() -> None:
    outcome, _, detail = judge_names(
        FacetKind.DIRECTOR, ["山田太郎", "テストOB 山田太郎"], {"山田太郎": {1: 30}, "テストOB 山田太郎": {2: 1}}
    )
    assert outcome is RejudgeOutcome.AUTO and detail["canonical"] == "山田太郎"


def test_family_name_is_not_a_title() -> None:
    outcome, _, detail = judge_names(FacetKind.DIRECTOR, ["山田 太郎", "太郎"], {"山田 太郎": {1: 9}, "太郎": {2: 2}})
    assert detail == {"decline": True} and outcome is RejudgeOutcome.AUTO


def test_nobody_has_works_stays_for_a_person() -> None:
    outcome, _, _ = judge_names(FacetKind.DIRECTOR, ["若山美廣", "若山美刀", "若山"], {})
    assert outcome is RejudgeOutcome.KEEP


@pytest.mark.parametrize("kind", [FacetKind.PUBLISHER, FacetKind.DIRECTOR])
def test_name_without_any_official_entry_stays_for_a_person(kind: FacetKind) -> None:
    outcome, reason, _ = judge_names(kind, ["甲社", "甲舎"], {"甲社": {1: 3}, "甲舎": {}})
    assert outcome is RejudgeOutcome.KEEP and "查不到「甲舎」" in reason


@pytest.mark.asyncio
async def test_pending_publisher_pair_is_declined_by_the_rejudge(repo: Repository, monkeypatch) -> None:
    async def works(hot: object, kind: object, names: object) -> dict[str, dict[int, int]]:
        return {"甲社（月）": {1: 3}, "甲社（霧）": {2: 5}}

    monkeypatch.setattr(facet_official_ids, "official_works", works)
    await repo.upsert_metadata("AAA-001", publisher="甲社（月）")
    await repo.upsert_metadata("AAA-002", publisher="甲社（霧）")
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.PUBLISHER,
            names=["甲社（月）", "甲社（霧）"],
            suggested_canonical="甲社（月）",
            reason="只差一个字",
            source=FacetDedupSource.RULE,
        )
    )
    assert row is not None
    await facet_official_ids.settle_pending(repo, HotSettings(), FacetKind.PUBLISHER)
    assert await repo.list_facet_dedup_declined(FacetKind.PUBLISHER) == [frozenset({"甲社（月）", "甲社（霧）"})]
