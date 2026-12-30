"""(fork, Q336) 演员表改动依据记录的骨架: 前后差、事件键、行编解码、写入取代与去重、读取、原因模板、范围补充."""

from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path

import aiosqlite
import pytest
import pytest_asyncio

from amane.lineage import cast_changes as cc
from amane.lineage import runtime as lineage_runtime
from amane.lineage.cast_changes import (
    CastChange,
    CastChangeFilter,
    CastMember,
    CastTrigger,
    Certainty,
    ChangeKind,
    ChangeReview,
    CostarTransition,
    CoverageGap,
    HighBasis,
    LowBasis,
    PageListing,
    Reason,
    ReviewVerdict,
    SiteListing,
    Track,
    TriggerKind,
    diff_cast,
    event_key,
)
from amane.lineage.guard import current_scope, lineage_write


def _kinds(changes: list[CastChange]) -> list[tuple[str, str, str | None]]:
    return [(str(c.change), c.person, c.person_before) for c in changes]


# --------------------------------------------------------------------------------------------------------------------
# diff_cast
# --------------------------------------------------------------------------------------------------------------------


def test_add_and_remove_by_name() -> None:
    changes = diff_cast(["佐々木あき", "持田茜"], ["佐々木あき", "桐山桜子"], metadata_id=7, number="RBD-886")
    assert _kinds(changes) == [("added", "桐山桜子", None), ("removed", "持田茜", None)]
    added, removed = changes
    assert added.before_list == ("佐々木あき", "持田茜") and added.after_list == ("佐々木あき", "桐山桜子")
    assert added.metadata_id == 7 and added.number == "RBD-886" and added.track is Track.CAST
    assert added.reason is Reason.UNEXPLAINED and added.certainty is Certainty.RECORDED
    assert removed.person_key == cc.person_key("持田茜")


def test_order_only_change_is_not_recorded() -> None:
    assert diff_cast(["A", "B", "C"], ["C", "A", "B"]) == []


def test_same_actor_new_display_name_is_renamed() -> None:
    [change] = diff_cast([CastMember("しじみ", 797)], [CastMember("持田茜", 797)])
    assert change.change is ChangeKind.RENAMED
    assert (change.person, change.person_before, change.actor_id) == ("持田茜", "しじみ", 797)
    assert change.person_key == change.person_key_before == "actor:797"


def test_unknown_actor_id_is_a_wildcard() -> None:
    assert diff_cast([CastMember("持田茜", None)], [CastMember("持田茜", 797)]) == []
    assert diff_cast([CastMember("持田茜", 797)], [CastMember("持田茜", None)]) == []


def test_same_name_other_actor_is_relinked() -> None:
    [change] = diff_cast([CastMember("ゆい", 1)], [CastMember("ゆい", 2)])
    assert change.change is ChangeKind.RELINKED
    assert (change.actor_id, change.actor_id_before) == (2, 1)
    assert (change.person_key, change.person_key_before) == ("actor:2", "actor:1")


def test_explicit_rename_pairs_without_actor_ids() -> None:
    [change] = diff_cast(["旧名"], ["新名"], renames={"旧名": "新名"})
    assert change.change is ChangeKind.RENAMED and change.person_before == "旧名"
    assert change.person_key == cc.person_key("新名") and change.person_key_before == cc.person_key("旧名")
    assert _kinds(diff_cast(["旧名"], ["新名"])) == [("added", "新名", None), ("removed", "旧名", None)]


def test_spelling_only_difference_is_renamed() -> None:
    [change] = diff_cast(["ＡＢＣ"], ["ABC"])
    assert change.change is ChangeKind.RENAMED and change.person_before == "ＡＢＣ"


def test_actor_id_pairing_wins_over_name() -> None:
    changes = diff_cast([CastMember("X", 1)], [CastMember("X", 2), CastMember("Y", 1)])
    assert _kinds(changes) == [("added", "X", None), ("renamed", "Y", "X")]


def test_duplicate_names_pair_by_position() -> None:
    assert _kinds(diff_cast(["A", "A"], ["A"])) == [("removed", "A", None)]
    assert _kinds(diff_cast(["A"], ["A", "A"])) == [("added", "A", None)]


def test_person_key_forms() -> None:
    assert cc.person_key("x", 5) == "actor:5"
    assert cc.person_key("ＡＢＣ") == cc.person_key("abc")
    assert cc.person_key("ＡＢＣ").startswith("name:")


# --------------------------------------------------------------------------------------------------------------------
# event_key
# --------------------------------------------------------------------------------------------------------------------


def test_event_key_is_stable_and_discriminates() -> None:
    key = event_key(1, 10, "actor:5", "added", anchor=cc.values_anchor(100))
    assert key == event_key(1, 10, "actor:5", ChangeKind.ADDED, anchor="fv:100")
    assert len(key) == 64
    others = {
        event_key(2, 10, "actor:5", "added", anchor="fv:100"),
        event_key(1, 11, "actor:5", "added", anchor="fv:100"),
        event_key(1, 10, "actor:6", "added", anchor="fv:100"),
        event_key(1, 10, "actor:5", "removed", anchor="fv:100"),
        event_key(1, 10, "actor:5", "added", anchor="fv:101"),
        event_key(None, 10, "actor:5", "added", anchor="fv:100"),
    }
    assert key not in others and len(others) == 6


def test_event_key_needs_an_anchor() -> None:
    with pytest.raises(ValueError, match="anchor"):
        event_key(1, 10, "actor:5", "added", anchor="")


def test_anchor_forms() -> None:
    assert cc.emptied_anchor(9) == "fv-empty:9"
    assert cc.costar_anchor("pending", "adopted", "2026-12-30T08:00:00+00:00") == (
        "costar:pending>adopted@2026-12-30T08:00:00+00:00"
    )


# --------------------------------------------------------------------------------------------------------------------
# 行编解码、写入、读取
# --------------------------------------------------------------------------------------------------------------------


def _full_change() -> CastChange:
    [base] = diff_cast(["佐々木あき", "持田茜"], ["佐々木あき"], metadata_id=7, number="RBD-886")
    return replace(
        base,
        reason=Reason.PAGE_COUNTER,
        reason_text=cc.render_reason_text(Reason.PAGE_COUNTER, counter="javdb 资料页覆盖本片发行日却没有本片"),
        signal="page_counter",
        listings=(SiteListing(site="avbase", group="avbase", written="しじみ", url="https://example.invalid/a"),),
        pages=(PageListing(site="javdb", actor_id=797, verdict="accepted"),),
        counter=(
            CoverageGap(
                site="javdb",
                actor_id=797,
                low="2017-09-02",
                low_basis=LowBasis.FILMS_OLDEST,
                high="2026-12-30",
                high_basis=HighBasis.ASSESSED_AT,
                release="2018-01-01",
                listed_count=40,
                neighbors=("RBD-884", "RBD-887"),
            ),
        ),
        costar=CostarTransition(status_before="adopted", status_after="pending", reason_after="single_source"),
        triggered_by=CastTrigger(
            kind=TriggerKind.RULE_RERUN, task_id=3, run_id="46efd43b10d7", rule_change_ids=("PR470",), refs={"k": 1}
        ),
        certainty=Certainty.RECONSTRUCTED,
        evidence_from=("recompute:46efd43b10d7",),
        searched=("backup:x.bak",),
        judgment_id=10,
        task_id=3,
        occurred_at="2026-12-30T09:14:00+00:00",
        anchor=cc.values_anchor(100),
        source="scrape",
        decided_by="task:3",
    )


def test_row_round_trip() -> None:
    change = _full_change()
    row = cc.change_to_row(change)
    assert row["event_key"] == event_key(7, 10, change.person_key, "removed", anchor="fv:100")
    assert row["track"] == "cast" and row["change"] == "removed"
    stored = {
        **row,
        "id": 1,
        "created_at": "2026-12-30T10:00:00+00:00",
        "superseded_at": None,
        "superseded_by": None,
        "code_version": "x",
        "source": change.source,
        "decided_by": change.decided_by,
        "note": None,
    }
    decoded = cc.decode_row(stored)
    assert decoded.change == change and decoded.current and decoded.id == 1


def test_occurred_at_defaults_to_now() -> None:
    [change] = diff_cast([], ["A"])
    row = cc.change_to_row(replace(change, anchor="fv:1"))
    assert row["occurred_at"]


def test_every_reason_has_a_template() -> None:
    assert set(cc.REASON_TEXT) == set(Reason)
    grouped = cc.ADD_REASONS | cc.REMOVE_REASONS | cc.RENAME_REASONS | cc.COSTAR_REASONS | cc.FALLBACK_REASONS
    assert grouped == set(Reason)


def test_render_reason_text_drops_empty_parentheses() -> None:
    assert cc.render_reason_text(Reason.MANUAL) == "手改或接口写入"
    assert cc.render_reason_text(Reason.MANUAL, decided_by="ui") == "手改或接口写入（ui）"
    assert cc.render_reason_text("not_a_code") == "not_a_code"


@pytest_asyncio.fixture
async def conn(tmp_path: Path) -> AsyncGenerator[aiosqlite.Connection]:
    async with aiosqlite.connect(tmp_path / "lineage.db") as c:
        await cc.ensure_cast_tables(c)
        yield c


def _change(person: str, kind: ChangeKind, *, at: str, anchor: str, actor_id: int | None = None) -> CastChange:
    return CastChange(
        metadata_id=1,
        number="A-1",
        change=kind,
        person=person,
        person_key=cc.person_key(person, actor_id),
        actor_id=actor_id,
        occurred_at=at,
        anchor=anchor,
        source="scrape",
    )


@pytest.mark.asyncio
async def test_write_supersedes_by_occurred_time_and_dedupes(conn: aiosqlite.Connection) -> None:
    first = _change("A", ChangeKind.ADDED, at="2026-12-20T00:00:00+00:00", anchor="fv:1", actor_id=5)
    later = _change("A", ChangeKind.REMOVED, at="2026-12-25T00:00:00+00:00", anchor="fv:9", actor_id=5)
    outcome = await cc.record_cast_changes(conn, [first, later])
    assert len(outcome.ids) == 2 and outcome.skipped == 0
    again = await cc.record_cast_changes(conn, [first])
    assert again.ids == () and again.skipped == 1

    # 补记插进历史: 比当前行早, 一写进去就是历史行
    middle = _change("A", ChangeKind.ADDED, at="2026-12-22T00:00:00+00:00", anchor="fv:5", actor_id=5)
    [middle_id] = (await cc.record_cast_changes(conn, [middle])).ids
    rows = await cc.list_for_movie(conn, 1)
    assert [r.change.anchor for r in rows] == ["fv:1", "fv:5", "fv:9"]
    current = [r for r in rows if r.current]
    assert [r.change.anchor for r in current] == ["fv:9"]
    assert next(r for r in rows if r.id == middle_id).superseded_by == current[0].id


@pytest.mark.asyncio
async def test_tracks_do_not_supersede_each_other(conn: aiosqlite.Connection) -> None:
    added = _change("A", ChangeKind.ADDED, at="2026-12-20T00:00:00+00:00", anchor="fv:1", actor_id=5)
    status = replace(
        _change("A", ChangeKind.COSTAR_STATUS, at="2026-12-21T00:00:00+00:00", anchor="", actor_id=5),
        anchor=cc.costar_anchor("pending", "adopted", "2026-12-21T00:00:00+00:00"),
        reason=Reason.COSTAR_DECIDED,
    )
    await cc.record_cast_changes(conn, [added, status])
    current = await cc.list_for_movie(conn, 1, current_only=True)
    assert {r.change.track for r in current} == {Track.CAST, Track.COSTAR}


@pytest.mark.asyncio
async def test_rename_with_new_key_retires_the_old_key(conn: aiosqlite.Connection) -> None:
    [added] = diff_cast([], ["旧名"], metadata_id=1, number="A-1")
    [renamed] = diff_cast(["旧名"], ["新名"], metadata_id=1, number="A-1", renames={"旧名": "新名"})
    await cc.record_cast_changes(
        conn,
        [
            replace(added, occurred_at="2026-12-20T00:00:00+00:00", anchor="fv:1"),
            replace(renamed, occurred_at="2026-12-21T00:00:00+00:00", anchor="fv:2", reason=Reason.ACTOR_RENAME),
        ],
    )
    current = await cc.list_for_movie(conn, 1, current_only=True)
    assert [(r.change.change, r.change.person) for r in current] == [(ChangeKind.RENAMED, "新名")]


@pytest.mark.asyncio
async def test_readers(conn: aiosqlite.Connection) -> None:
    await cc.record_cast_changes(
        conn,
        [
            _change("A", ChangeKind.ADDED, at="2026-12-20T00:00:00+00:00", anchor="fv:1", actor_id=5),
            replace(
                _change("B", ChangeKind.REMOVED, at="2026-12-21T00:00:00+00:00", anchor="fv:2", actor_id=6),
                reason=Reason.NO_SOURCE_LISTS,
                certainty=Certainty.RECONSTRUCTED,
            ),
        ],
    )
    assert [r.change.person for r in await cc.list_for_actor(conn, 5)] == ["A"]
    rows, total = await cc.list_all(conn, CastChangeFilter(reasons=("unexplained",)))
    assert total == 1 and rows[0].change.person == "A"
    rows, total = await cc.list_all(conn, page=1, page_size=1)
    assert total == 2 and [r.change.person for r in rows] == ["B"]
    assert await cc.count_by_reason(conn) == {"unexplained": 1, "no_source_lists": 1}


@pytest.mark.asyncio
async def test_readers_without_table(tmp_path: Path) -> None:
    async with aiosqlite.connect(tmp_path / "empty.db") as c:
        assert await cc.list_for_movie(c, 1) == []
        assert await cc.list_all(c) == ([], 0)
        assert await cc.reviews_for(c, ["PR1"], number="A-1") == []


@pytest.mark.asyncio
async def test_change_reviews_import_once(conn: aiosqlite.Connection) -> None:
    review = ChangeReview(
        rule_change_id="PR470",
        number="RBD-886",
        field="actors",
        person="持田茜",
        before_value="佐々木あき, 持田茜",
        after_value="佐々木あき",
        verdict=ReviewVerdict.UNSURE,
        reason="说不出原来错在哪",
        reviewer="演员问题",
        review_file="cast-470.txt",
        review_file_sha="abc",
        item_no=1,
    )
    assert len((await cc.record_change_reviews(conn, [review])).ids) == 1
    assert (await cc.record_change_reviews(conn, [review])).skipped == 1
    [row] = await cc.reviews_for(conn, ["PR470"], number="RBD-886")
    assert row["verdict"] == "unsure" and row["decided_by"] == "演员问题"


# --------------------------------------------------------------------------------------------------------------------
# annotate_cast (范围补充)
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_annotate_cast_records_on_the_scope_only() -> None:
    lineage_runtime.annotate_cast("A-1", reason=Reason.ACTOR_RENAME)  # 范围外: 什么也不做
    async with lineage_write("facet_rewrite", manual_record=True):
        lineage_runtime.annotate_cast(reason=Reason.ACTOR_RENAME, renames={"旧": "新"}, refs={"actor_id": 5})
        lineage_runtime.annotate_cast("A-1", "", refs={"correction": 1})
        lineage_runtime.annotate_cast("A-1", "", reason=Reason.ACTOR_SPLIT, refs={"plan": 2})
        sc = current_scope()
        assert sc is not None
        whole = sc.cast_notes[("*", "")]
        assert (whole.reason, whole.renames, whole.refs) == ("actor_rename", {"旧": "新"}, {"actor_id": 5})
        film = sc.cast_notes[("A-1", "")]
        assert (film.reason, film.refs) == ("actor_split", {"correction": 1, "plan": 2})
