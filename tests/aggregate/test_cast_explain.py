"""(fork) 演员表改动的原因码 (Q336): 每个原因码各一例, 外加两张对照表的覆盖."""

from typing import Any

import pytest

from amane.aggregate.cast_explain import (
    _MALE_REMOVED,
    COSTAR_ADD_REASONS,
    COSTAR_REMOVE_REASONS,
    CastSignals,
    annotate_all,
    annotate_from_result,
    explain,
)
from amane.aggregate.engine import MALE_REMOVED_NOTE
from amane.aggregate.models import AggregatedMetadata, AggregateResult
from amane.aggregate.rescue import CostarReason
from amane.lineage.cast_changes import (
    CastChange,
    CastEvidence,
    ChangeKind,
    CostarTransition,
    CoverageGap,
    PageListing,
    Reason,
    SiteListing,
    person_key,
    render_reason_text,
)

NAME = "甲野花子"


def _change(kind: ChangeKind = ChangeKind.ADDED, person: str = NAME, **extra: Any) -> CastChange:
    return CastChange(metadata_id=1, number="X-1", change=kind, person=person, person_key=person_key(person), **extra)


def _evidence(*sites: str, written: str = NAME, pages: tuple[str, ...] = ()) -> dict[str, CastEvidence]:
    listings = tuple(SiteListing(site=s, group=s, written=written) for s in sites)
    return {NAME: CastEvidence(person=NAME, listings=listings, pages=tuple(PageListing(site=s) for s in pages))}


def _entry(status: str, reason: str | None, **extra: Any) -> dict[str, Any]:
    return {"name": NAME, "status": status, "reason": reason, "sources": ["avbase"], "groups": ["avbase"], **extra}


def test_male_note_matches_engine() -> None:
    assert _MALE_REMOVED == MALE_REMOVED_NOTE


def test_every_costar_reason_is_mapped() -> None:
    assert set(COSTAR_ADD_REASONS) | set(COSTAR_REMOVE_REASONS) == {str(r) for r in CostarReason}


ADDED: list[tuple[Reason, CastSignals]] = [
    (Reason.MULTI_SOURCE, CastSignals(evidence=_evidence("dmm", "avbase"))),
    (Reason.SINGLE_SOURCE, CastSignals(evidence=_evidence("avbase"))),
    (Reason.OFFICIAL_CAST, CastSignals(evidence=_evidence("dmm"), merge_warnings=[f"official_cast_added:{NAME}"])),
    (Reason.PROFILE_BACKED, CastSignals(costars=[_entry("adopted", "actor_pages")])),
    (Reason.AGREED_CAST, CastSignals(evidence=_evidence("dmm", "avbase"), agreed_cast=[[NAME], [NAME]])),
    (Reason.COSTAR_ADOPTED, CastSignals(evidence=_evidence("dmm"), adopted=[NAME])),
    (Reason.ALIAS_MAPPED, CastSignals(evidence=_evidence("avbase", written="しじみ"))),
]

REMOVED: list[tuple[Reason, CastSignals]] = [
    (Reason.NO_SOURCE_LISTS, CastSignals(evidence={"他": CastEvidence(person="他")})),
    (Reason.MALE_REMOVED, CastSignals(field_notes=[f"male_removed:他、{NAME}"])),
    (Reason.PAGE_COUNTER, CastSignals(evidence=_evidence("avbase"), counter={NAME: [CoverageGap(site="javdb")]})),
    (Reason.SINGLE_SOURCE_SCREENED, CastSignals(costars=[_entry("pending", "single_source")])),
    (Reason.SHORT_NAME_HELD, CastSignals(merge_warnings=[f"short_name_held:{NAME}"])),
    (Reason.OFFICIAL_COUNT_HELD, CastSignals(merge_warnings=[f"official_count_held:{NAME}"])),
    (
        Reason.IDENTITY_EXCLUDED_SOURCE,
        CastSignals(evidence=_evidence("javbus"), excluded_sources=["javbus"]),
    ),
    (Reason.MERGED_DUPLICATE, CastSignals(merge_warnings=[f"short_name_duplicate:{NAME}:甲野花子り"])),
    (Reason.COSTAR_WITHDRAWN, CastSignals(costars=[_entry("withdrawn", "superseded")])),
    (Reason.COSTAR_REVOKED, CastSignals(revoked=[NAME])),
]


@pytest.mark.parametrize(("reason", "signals"), ADDED, ids=[str(r) for r, _ in ADDED])
def test_added_reasons(reason: Reason, signals: CastSignals) -> None:
    found = explain(_change(), signals)

    assert found.reason is reason
    assert found.signal
    assert NAME in found.text or reason is Reason.MANUAL


@pytest.mark.parametrize(("reason", "signals"), REMOVED, ids=[str(r) for r, _ in REMOVED])
def test_removed_reasons(reason: Reason, signals: CastSignals) -> None:
    found = explain(_change(ChangeKind.REMOVED), signals)

    assert found.reason is reason
    assert found.signal
    assert found.text


def test_no_signal_is_unexplained() -> None:
    assert explain(_change(), CastSignals()).reason is Reason.UNEXPLAINED
    assert explain(_change(ChangeKind.REMOVED), CastSignals()).reason is Reason.UNEXPLAINED
    still_listed = CastSignals(evidence=_evidence("dmm", "avbase"))
    assert explain(_change(ChangeKind.REMOVED), still_listed).reason is Reason.UNEXPLAINED
    unknown = CastSignals(costars=[_entry("adopted", "something_new")], evidence=_evidence("dmm"))
    assert explain(_change(), unknown).reason is Reason.UNEXPLAINED


def test_signal_is_copied_and_text_comes_from_templates() -> None:
    signals = CastSignals(evidence=_evidence("avbase"), costars=[_entry("adopted", "profile_backed")])

    found = explain(_change(), signals)

    assert found.signal == "profile_backed"
    assert found.text == render_reason_text(Reason.SINGLE_SOURCE, person=NAME, sites="avbase")


def test_costar_reasons_that_templates_cannot_say() -> None:
    two = _evidence("dmm", "avbase")
    held = explain(_change(ChangeKind.REMOVED), CastSignals(evidence=two, costars=[_entry("pending", "ts_signal")]))
    assert held.reason is Reason.SINGLE_SOURCE_SCREENED
    assert "只有" not in held.text

    male = explain(_change(ChangeKind.REMOVED), CastSignals(costars=[_entry("pending", "male_protected")]))
    assert male.reason is Reason.SINGLE_SOURCE_SCREENED
    assert "没有当男优去掉" in male.text

    backed = explain(_change(), CastSignals(evidence=two, costars=[_entry("adopted", "list_backed")]))
    assert backed.reason is Reason.MULTI_SOURCE


def test_page_backed_addition_kept_pending() -> None:
    signals = CastSignals(costars=[_entry("pending", "page_unmatched_listed")], evidence=_evidence(pages=("javdb",)))

    found = explain(_change(), signals)

    assert found.reason is Reason.PROFILE_BACKED
    assert "javdb" in found.text


def test_costar_status_rows() -> None:
    transition = CostarTransition(status_before="pending", status_after="adopted", reason_after="approved")
    change = _change(ChangeKind.COSTAR_STATUS, costar=transition, decided_by="ui")

    assert explain(change, CastSignals(adopted=[NAME])).reason is Reason.COSTAR_DECIDED
    recomputed = explain(change, CastSignals())
    assert recomputed.reason is Reason.COSTAR_RECOMPUTED
    assert recomputed.signal == "approved"


def test_annotate_all_fills_only_evidence_fields() -> None:
    signals = CastSignals(
        evidence=_evidence("avbase", pages=("javdb",)),
        counter={NAME: [CoverageGap(site="javdb")]},
        evidence_from=["task_result:1", "task_result:1"],
    )
    change = _change(ChangeKind.REMOVED, before_list=(NAME,), evidence_from=("x",))

    (done,) = annotate_all([change], signals)

    assert done.listings == signals.evidence[NAME].listings
    assert done.pages == signals.evidence[NAME].pages
    assert done.counter == tuple(signals.counter[NAME])
    assert done.evidence_from == ("x", "task_result:1")
    assert (done.person, done.change, done.before_list) == (NAME, ChangeKind.REMOVED, (NAME,))


def test_annotate_from_result() -> None:
    result = AggregateResult(
        metadata=AggregatedMetadata(number="X-1"),
        field_sources={},
        failed_sites=[],
        sites_queried=[],
        raw={},
        log="",
        excluded_sources=[{"site": "javbus"}],
        cast_evidence=_evidence("javbus"),
    )

    (done,) = annotate_from_result([_change(ChangeKind.REMOVED)], result=result)

    assert done.reason is Reason.IDENTITY_EXCLUDED_SOURCE
    assert done.reason_text
