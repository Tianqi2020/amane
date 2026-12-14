"""动作计算: 在库 / 弃置 / 删掉 三种处境 × 「删掉的片」三种设置 × 账号现状."""

import pytest

from amane.javlibrary_sync.plan import Action, FilmStatus, LibraryFilm, Plan, StateKind, plan_actions

OWN, WATCH = StateKind.OWNED, StateKind.WATCHED
PRESENT, DISCARDED, DELETED = FilmStatus.PRESENT, FilmStatus.DISCARDED, FilmStatus.DELETED

# 账号现状: (已拥有, 看过了)
NONE, OWNED_ONLY, BOTH, WATCHED_ONLY = (False, False), (True, False), (True, True), (False, True)


def _run(status: FilmStatus, include_deleted: bool | None, jl: tuple[bool, bool]) -> Plan:
    key = "ABC-001"
    library = {} if status is DELETED else {key: LibraryFilm(key, discarded=status is DISCARDED)}
    ledger = [key] if status is DELETED else []
    return plan_actions(library, ledger, {key} if jl[0] else set(), {key} if jl[1] else set(), include_deleted)


def _acts(plan: Plan) -> set[tuple[StateKind, bool]]:
    return {(a.kind, a.add) for a in plan.actions}


@pytest.mark.parametrize("include_deleted", [True, False, None], ids=["include", "exclude", "undecided"])
@pytest.mark.parametrize(
    ("jl", "expected"),
    [
        (NONE, {(OWN, True), (WATCH, True)}),
        (OWNED_ONLY, {(WATCH, True)}),
        (BOTH, set()),
        (WATCHED_ONLY, {(OWN, True)}),
    ],
    ids=["jl-none", "jl-owned", "jl-both", "jl-watched"],
)
def test_present_film_wants_owned_and_watched_regardless_of_deleted_setting(
    include_deleted: bool | None, jl: tuple[bool, bool], expected: set[tuple[StateKind, bool]]
) -> None:
    assert _acts(_run(PRESENT, include_deleted, jl)) == expected


@pytest.mark.parametrize("include_deleted", [True, False, None], ids=["include", "exclude", "undecided"])
@pytest.mark.parametrize(
    ("jl", "expected"),
    [
        (NONE, {(OWN, True)}),
        (OWNED_ONLY, set()),
        (BOTH, {(WATCH, False)}),
        (WATCHED_ONLY, {(OWN, True), (WATCH, False)}),
    ],
    ids=["jl-none", "jl-owned", "jl-both", "jl-watched"],
)
def test_discarded_film_keeps_owned_and_loses_watched(
    include_deleted: bool | None, jl: tuple[bool, bool], expected: set[tuple[StateKind, bool]]
) -> None:
    assert _acts(_run(DISCARDED, include_deleted, jl)) == expected


@pytest.mark.parametrize(
    ("include_deleted", "jl", "expected", "pending"),
    [
        (True, BOTH, {(OWN, False), (WATCH, False)}, 0),
        (True, OWNED_ONLY, {(OWN, False)}, 0),
        (True, WATCHED_ONLY, {(WATCH, False)}, 0),
        (True, NONE, set(), 0),
        (False, BOTH, set(), 0),
        (False, NONE, set(), 0),
        (None, BOTH, set(), 1),
        (None, OWNED_ONLY, set(), 1),
        (None, NONE, set(), 0),
    ],
    ids=[
        "include-both",
        "include-owned",
        "include-watched",
        "include-already-clear",
        "exclude-both",
        "exclude-clear",
        "undecided-both",
        "undecided-owned",
        "undecided-clear",
    ],
)
def test_deleted_film_follows_setting_and_undecided_only_counts(
    include_deleted: bool | None, jl: tuple[bool, bool], expected: set[tuple[StateKind, bool]], pending: int
) -> None:
    plan = _run(DELETED, include_deleted, jl)

    assert _acts(plan) == expected
    assert plan.deleted_pending == pending
    assert plan.deleted_total == 1
    assert all(a.status is DELETED for a in plan.actions)


def test_unrelated_account_marks_and_stable_order() -> None:
    library = {"B-2": LibraryFilm("B-2", False), "A-1": LibraryFilm("A-1", True)}
    plan = plan_actions(
        library,
        ledger_numbers=["A-1", "Z-9"],
        jl_owned={"A-1", "X-5"},  # X-5: 用户自己标的, 库里与账本都没有, 不能碰
        jl_watched={"A-1"},
        include_deleted=True,
    )

    assert plan.actions == (
        Action("A-1", WATCH, False, DISCARDED),
        Action("B-2", OWN, True, PRESENT),
        Action("B-2", WATCH, True, PRESENT),
    ), plan
    # Z-9 在账本里、不在库里、账号上又没有标记: 算删掉的片, 但没有动作
    assert (plan.deleted_total, plan.deleted_pending) == (1, 0)


def test_empty_inputs() -> None:
    assert plan_actions({}, [], set(), set(), None) == Plan(actions=(), deleted_pending=0, deleted_total=0)
