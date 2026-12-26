"""(fork) 演员取值与出演名单规则: 用户定过的值、单一来源改生日、合集与单部重合、作品大量重合、影片侧佐证."""

import pytest

from amane.aggregate.actor_conflict_settle import settle_conflict, settle_votes, user_decided
from amane.aggregate.actor_identity import (
    LIBRARY_SITE,
    FieldVote,
    LibraryValue,
    assess_film_overlap,
    build_film_refs,
)
from amane.aggregate.actor_unverified import chain_evidence
from amane.crawlers.actor import ActorMetadata


def _settle(
    field: str, metas: dict[str, ActorMetadata], value: object, *, verified: bool = False, decided: bool = False
):
    return settle_conflict(
        field,
        metas,
        evidence={},
        stored=LibraryValue(value, "minnano"),
        order=list(metas),
        verified=verified,
        decided=decided,
    )


def test_verified_library_measurement_counts_as_a_vote() -> None:
    metas = {"javdb": ActorMetadata(name="甲", hip=96)}
    assert _settle("hip", metas, 88, verified=True) is None


def test_a_value_the_user_decided_is_never_replaced() -> None:
    metas = {s: ActorMetadata(name="甲", hip=96) for s in ("javdb", "avbase")}
    assert _settle("hip", metas, 88) is not None
    assert _settle("hip", metas, 88, decided=True) is None


@pytest.mark.parametrize(
    ("sources", "restored"),
    [({"hip#basis": "manual|minnano|88"}, {}), ({}, {"hip": [88]}), ({"hip": "manual"}, {})],
)
def test_user_decided(sources: dict[str, str], restored: dict[str, list[object]]) -> None:
    assert set(user_decided({"hip": 88}, sources, restored)) == {"hip"}
    assert not user_decided({"hip": 90}, {"hip#basis": "manual|minnano|88"}, {"hip": [88]})


def test_lone_source_cannot_move_a_birthday_by_years() -> None:
    metas = {"minnano": ActorMetadata(name="甲", birthday="1990-05-05")}
    stored = LibraryValue("1995-05-05", "javdb")
    found = settle_conflict("birthday", metas, evidence={}, stored=stored, order=["minnano", "javdb"])
    assert found is None or found.winner == "1995-05-05"


def _page(numbers: list[str], **kw: object) -> ActorMetadata:
    return ActorMetadata(name="架空旧名", aliases=["架空花子"], film_numbers=numbers, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("numbers", "extra", "shared", "weak"),
    [
        (["AA-1", "AA-2"], [], set(), True),  # 两部、没有旁证
        (["AA-1", "BB-9"], ["BB-9"], {"aa1"}, True),  # 合集不算
        (["AA-1", "AA-2", "AA-3"], [], set(), False),
        (["AA-1", "BB-1", "BB-2"], ["BB-1", "BB-2"], set(), False),  # 和别的已采用页面合计够
    ],
)
def test_one_or_two_common_films_need_corroboration(
    numbers: list[str], extra: list[str], shared: set[str], weak: bool
) -> None:
    verified = {"avbase": ActorMetadata(name="架空花子", film_numbers=["AA-1", "AA-2", "AA-3"])}
    adopted = {"minnano": ActorMetadata(name="架空花子", film_numbers=extra)}
    refs = build_film_refs([])
    proof = chain_evidence("javdb", _page(numbers), verified, refs, "架空花子", adopted=adopted, shared=shared)
    assert proof is None or proof.weak is weak
    assert weak or proof is not None


def test_many_common_films_with_two_source_groups_count_even_for_name_keyed_sites() -> None:
    films = ["AA-1", "AA-2", "AA-3"]
    adopted = {
        "avbase": ActorMetadata(name="架空花子", film_numbers=films),
        "minnano": ActorMetadata(name="架空花子", film_numbers=films),
    }
    proof = chain_evidence("javdatabase", _page(films), {}, build_film_refs([]), "架空花子", adopted=adopted)
    assert proof is not None and not proof.weak


def test_film_side_evidence_applies_to_pages_with_a_work_list() -> None:
    refs = build_film_refs([("AA-1", [], "2020-01-01")])
    refs = type(refs)(numbers=refs.numbers, dates=refs.dates, cast_hits=(("架空别名子", ("AA-1",)),))
    page = ActorMetadata(name="架空别名子", film_numbers=["ZZ-1"], films_complete=True)
    assert assess_film_overlap(page, refs).evidence.value == "confirmed"


@pytest.mark.parametrize(("field", "new"), [("hip", 96), ("height", 170), ("birthday", "1990-05-05")])
def test_an_agreed_winner_never_replaces_a_value_the_user_restored(field: str, new: object) -> None:
    """两组来源一致 (票不冲突) 也不换用户还原过的值: 保留现值、转待审, 写明新证据."""
    old: object = "1995-01-01" if field == "birthday" else 88
    decided = user_decided({field: old}, {}, {field: [old]})
    votes = {field: FieldVote(field, new, False, {str(new): ("avbase", "javdb")}, winner_site="avbase", groups=2)}
    settle_votes(votes, {}, evidence={}, stored={}, decided=decided, order=[])
    vote = votes[field]
    assert vote.conflict and vote.winner is None
    assert vote.candidates[str(old)] == (LIBRARY_SITE,) and vote.candidates[str(new)] == ("avbase", "javdb")
    assert str(new) in vote.settled and "avbase" in vote.settled


def test_an_agreed_winner_equal_to_the_decided_value_stays_settled() -> None:
    votes = {"hip": FieldVote("hip", 88, False, {"88": ("avbase",)}, winner_site="avbase")}
    settle_votes(votes, {}, evidence={}, stored={}, decided={"hip": 88}, order=[])
    assert not votes["hip"].conflict and votes["hip"].winner == 88
