"""动作计算: 在库 / 弃置 / 删掉 三种处境 × 「删掉的片」三种设置 × 账号现状, 删掉要有归档证据且只撤账本里为真的项."""

import pytest

from amane.crawlers.parsing import fold_number
from amane.javlibrary_sync.codes import fold_key
from amane.javlibrary_sync.plan import (
    Action,
    FilmStatus,
    LedgerMarks,
    LibraryFilm,
    Plan,
    StateKind,
    plan_actions,
)

OWN, WATCH = StateKind.OWNED, StateKind.WATCHED
PRESENT, DISCARDED, DELETED = FilmStatus.PRESENT, FilmStatus.DISCARDED, FilmStatus.DELETED

# 账号现状: (已拥有, 看过了)
NONE, OWNED_ONLY, BOTH, WATCHED_ONLY = (False, False), (True, False), (True, True), (False, True)
KEY = "ABC-001"
WROTE_BOTH = LedgerMarks(True, True)


def _run(
    status: FilmStatus,
    include_deleted: bool | None,
    jl: tuple[bool, bool],
    marks: LedgerMarks = WROTE_BOTH,
    *,
    evidence: bool = True,
    played: bool = True,
) -> Plan:
    library = {} if status is DELETED else {KEY: LibraryFilm(KEY, discarded=status is DISCARDED)}
    ledger = {KEY: marks} if status is DELETED else {}
    return plan_actions(
        library,
        ledger,
        {KEY} if jl[0] else set(),
        {KEY} if jl[1] else set(),
        include_deleted,
        {KEY} if evidence else set(),
        {KEY} if played else set(),
    )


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
        (BOTH, set()),  # 看过了只加不减: 弃置也不撤
        (WATCHED_ONLY, {(OWN, True)}),
    ],
    ids=["jl-none", "jl-owned", "jl-both", "jl-watched"],
)
def test_discarded_and_unplayed_film_is_owned_and_watched_is_never_touched(
    include_deleted: bool | None, jl: tuple[bool, bool], expected: set[tuple[StateKind, bool]]
) -> None:
    assert _acts(_run(DISCARDED, include_deleted, jl, played=False)) == expected


@pytest.mark.parametrize("status", [PRESENT, DISCARDED], ids=["present", "discarded"])
@pytest.mark.parametrize(
    ("jl", "expected"),
    [(NONE, {(OWN, True)}), (OWNED_ONLY, set()), (BOTH, set()), (WATCHED_ONLY, {(OWN, True)})],
    ids=["jl-none", "jl-owned", "jl-both", "jl-watched"],
)
def test_unplayed_film_only_gets_owned(
    status: FilmStatus, jl: tuple[bool, bool], expected: set[tuple[StateKind, bool]]
) -> None:
    """有影片记录就是拥有 (含只有资料与弃置); 没播放过的片不标看过了, 账号上已有的看过了也不撤."""
    assert _acts(_run(status, None, jl, played=False)) == expected


@pytest.mark.parametrize(
    ("include_deleted", "jl", "expected", "pending"),
    [
        (True, BOTH, {(OWN, False)}, 0),  # 删掉的片只撤拥有, 看过了不撤
        (True, OWNED_ONLY, {(OWN, False)}, 0),
        (True, WATCHED_ONLY, set(), 0),
        (False, BOTH, set(), 0),
        (None, BOTH, set(), 1),
        (None, OWNED_ONLY, set(), 1),
    ],
    ids=["include-both", "include-owned", "include-watched", "exclude-both", "undecided-both", "undecided-owned"],
)
def test_deleted_film_follows_setting_and_undecided_only_counts(
    include_deleted: bool | None, jl: tuple[bool, bool], expected: set[tuple[StateKind, bool]], pending: int
) -> None:
    plan = _run(DELETED, include_deleted, jl)

    assert _acts(plan) == expected
    assert (plan.deleted_pending, plan.deleted_total) == (pending, 1)
    assert all(a.status is DELETED for a in plan.actions)


@pytest.mark.parametrize("include_deleted", [True, False, None])
def test_deleted_film_with_clear_account_has_nothing_to_undo_and_row_is_stale(include_deleted: bool | None) -> None:
    plan = _run(DELETED, include_deleted, NONE)

    assert plan.actions == () and (plan.deleted_total, plan.deleted_pending) == (0, 0)
    assert plan.stale_ledger == (KEY,)


@pytest.mark.parametrize(
    ("marks", "jl", "expected"),
    [
        (LedgerMarks(True, None), BOTH, {(OWN, False)}),
        (LedgerMarks(None, True), BOTH, set()),  # 只写过看过了: 看过了不撤, 没有要撤的拥有
        (LedgerMarks(True, False), BOTH, {(OWN, False)}),
        (LedgerMarks(None, None), BOTH, set()),
        (LedgerMarks(False, False), OWNED_ONLY, set()),
        (LedgerMarks(True, True), WATCHED_ONLY, set()),
    ],
    ids=[
        "only-owned-written",
        "only-watched-written",
        "watched-was-removed-before",
        "never-written",
        "all-false",
        "owned-gone-already",
    ],
)
def test_deleted_film_only_undoes_marks_our_ledger_says_we_set(
    marks: LedgerMarks, jl: tuple[bool, bool], expected: set[tuple[StateKind, bool]]
) -> None:
    assert _acts(_run(DELETED, True, jl, marks)) == expected


@pytest.mark.parametrize("include_deleted", [True, False, None])
def test_missing_from_library_without_deletion_archive_is_not_a_deletion(include_deleted: bool | None) -> None:
    plan = _run(DELETED, include_deleted, BOTH, evidence=False)

    assert plan.actions == () and (plan.deleted_total, plan.deleted_pending) == (0, 0)
    assert plan.stale_ledger == ()  # 账号上还有标记: 不能清账本


def test_unrelated_account_marks_and_stable_order() -> None:
    library = {"B-2": LibraryFilm("B-2", False), "A-1": LibraryFilm("A-1", True)}
    plan = plan_actions(
        library,
        ledger={"A-1": LedgerMarks(True, True), "Z-9": LedgerMarks(True, True)},
        jl_owned={"A-1", "X-5"},  # X-5: 用户自己标的, 库里与账本都没有, 不能碰
        jl_watched={"A-1"},
        include_deleted=True,
        deleted_evidence={"Z-9"},
        played={"B-2"},
    )

    assert plan.actions == (
        Action("B-2", OWN, True, PRESENT),
        Action("B-2", WATCH, True, PRESENT),
    ), plan
    # Z-9 有归档、在账本里、账号上又没有标记: 没有动作, 账本行清掉
    assert (plan.deleted_total, plan.deleted_pending) == (0, 0)
    assert plan.stale_ledger == ("Z-9",)


@pytest.mark.parametrize(
    ("library_key", "jl_key"),
    [("ABC-001", "abc001"), ("ABC-001", "ABC 001"), ("abc-001", "ABC-001"), ("ABC-001", "ABC-001")],
)
def test_keys_are_compared_folded_like_is_same_number(library_key: str, jl_key: str) -> None:
    plan = plan_actions({library_key: LibraryFilm(library_key, False)}, {}, {jl_key}, {jl_key}, None)

    assert plan.actions == ()


def test_fold_key_matches_the_crawler_fold() -> None:
    for sample in ("ABC-001", "ssis 961", "FC2-PPV-123", "010115_001", " x-1 "):
        assert fold_key(sample) == fold_number(sample)


def test_empty_inputs() -> None:
    assert plan_actions({}, {}, set(), set(), None) == Plan(actions=(), deleted_pending=0, deleted_total=0)
