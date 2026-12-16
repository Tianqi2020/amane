"""演员字段待审的重审: 独立来源多数表决 / 身体数据平票按来源顺序 / 生日平票仍待审 / 身份未核实的作品表复核."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_identity import TIEBREAK_FIELDS
from amane.db.models import ActorFieldReviewKind, ActorFieldReviewStatus
from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft
from amane.enums import ActorField
from amane.reviews.rejudge.actor_field import vote_for_candidates
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

ORDER = ["minnano", "avbase", "wikipedia", "javdb", "sougouwiki"]


def test_vote_strict_majority_by_independent_groups() -> None:
    # avbase 与 wikipedia 同组只算一票: minnano + javdb 两票对一票
    vote = vote_for_candidates(
        "birthday",
        {"1990-01-01": ["minnano", "javdb"], "1991-01-01": ["avbase", "wikipedia"]},
        order=ORDER,
    )
    assert vote is not None and vote.winner == "1990-01-01" and vote.tiebreak == ""


def test_vote_copying_group_ties_with_a_single_site() -> None:
    vote = vote_for_candidates(
        "birthday", {"1990-01-01": ["minnano"], "1991-01-01": ["avbase", "wikipedia"]}, order=ORDER
    )
    assert vote is not None and vote.conflict and vote.winner is None  # 生日平票仍冲突


def test_vote_body_data_tie_uses_source_order() -> None:
    cand = {"88": ["javdb"], "99": ["minnano"]}
    vote = vote_for_candidates("hip", cand, order=ORDER)
    assert vote is not None and vote.winner == 99 and vote.winner_site == "minnano" and vote.tiebreak == "priority"
    # 来源顺序换了, 取值跟着换
    flipped = vote_for_candidates("hip", cand, order=["javdb", "minnano"])
    assert flipped is not None and flipped.winner == 88


def test_vote_work_evidence_breaks_the_tie_before_order() -> None:
    cand = {"88": ["javdb"], "99": ["minnano"]}
    vote = vote_for_candidates("hip", cand, order=ORDER, confirmed_sites=frozenset({"javdb"}))
    assert vote is not None and vote.winner == 88 and vote.tiebreak == ""


def test_vote_unknown_field_or_bad_value() -> None:
    assert vote_for_candidates("cup", {"E": ["a"]}, order=ORDER) is None
    assert vote_for_candidates("hip", {"abc": ["minnano"]}, order=ORDER) is None
    assert "birthday" not in TIEBREAK_FIELDS


async def _actor(repo: Repository, name: str, **fields: object) -> int:
    await repo.upsert_metadata(f"RJ-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    for key, value in fields.items():
        setattr(actor, key, value)
    await repo.save_actor(actor)
    return actor.id


def _nz(counts: dict[str, int]) -> dict[str, int]:
    return {k: v for k, v in counts.items() if v}


def _raw(*sites: str) -> dict[str, dict[str, object]]:
    return {site: {"name": "x"} for site in sites}


async def test_conflict_majority_is_adopted_and_resolved(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", birthday="1980-01-01", raw=_raw("minnano", "javdb", "avbase"))
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                "birthday",
                ActorFieldReviewKind.CONFLICT,
                {"1980-01-01": ["minnano"], "1990-05-05": ["javdb", "avbase"]},
                "1980-01-01",
                "冲突",
            )
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 1}
    result = await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    assert result.applied == {"auto": 1}
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_majority")
    assert row.candidates == {"1980-01-01": ["minnano"], "1990-05-05": ["javdb", "avbase"]}  # 各方候选保留
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1990-05-05" and actor.field_sources["birthday"] == "javdb"
    await assert_no_forbidden_tasks(repo)


async def test_conflict_body_tie_adopts_priority_site_birthday_tie_stays(repo: Repository) -> None:
    actor_id = await _actor(repo, "乙", hip=88, birthday="1980-01-01", raw=_raw("minnano", "javdb"))
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                "hip", ActorFieldReviewKind.CONFLICT, {"88": ["javdb"], "99": ["minnano"]}, 88, "冲突"
            ),
            ActorFieldReviewDraft(
                "birthday",
                ActorFieldReviewKind.CONFLICT,
                {"1980-01-01": ["javdb"], "1981-01-01": ["minnano"]},
                "1980-01-01",
                "冲突",
            ),
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"auto": 1, "keep": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    rows = {r.field: r for r in await repo.list_actor_field_reviews(actor_id=actor_id)}
    assert (rows["hip"].status, rows["hip"].resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_priority")
    assert rows["birthday"].status is ActorFieldReviewStatus.PENDING
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.hip == 99 and actor.birthday == "1980-01-01"


async def test_locked_field_is_withdrawn_not_overwritten(repo: Repository) -> None:
    actor_id = await _actor(repo, "丙", hip=70, raw=_raw("minnano", "javdb"))
    await repo.set_actor_locks(actor_id, [ActorField.HIP])
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("hip", ActorFieldReviewKind.CONFLICT, {"88": ["javdb"], "99": ["minnano"]}, 70, "冲突")],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert _nz(p.counts) == {"withdraw": 1}
    await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.hip == 70


async def test_unverified_site_with_new_overlap_needs_rescrape(repo: Repository) -> None:
    actor_id = await _actor(
        repo,
        "丁",
        raw={
            "javdb": {"name": "别人", "film_numbers": ["RJ-丁"]},
            "minnano": {"name": "别人", "film_numbers": ["ZZZ-1"]},
        },
    )
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft("source:javdb", ActorFieldReviewKind.UNVERIFIED, {}, None, "未核实"),
            ActorFieldReviewDraft("source:minnano", ActorFieldReviewKind.UNVERIFIED, {}, None, "未核实"),
        ],
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    rows = {r.field: r for r in await repo.list_actor_field_reviews(actor_id=actor_id)}
    assert outcome_of(p, rows["source:javdb"].id or 0) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, rows["source:minnano"].id or 0) is RejudgeOutcome.KEEP
    result = await run(repo, RejudgeKind.ACTOR_FIELD, token=p.token)
    assert result.applied == {}  # 离线不替它合并资料, 也不改行
    assert all(
        r.status is ActorFieldReviewStatus.PENDING for r in await repo.list_actor_field_reviews(actor_id=actor_id)
    )
