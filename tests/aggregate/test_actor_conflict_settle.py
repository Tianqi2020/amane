"""(fork) 演员生日 / 三围冲突按规则定 (``aggregate/actor_conflict_settle.py``); 全部用合成数据."""

from __future__ import annotations

from amane.aggregate.actor_conflict_settle import settle_conflict, to_metric
from amane.aggregate.actor_identity import DEFAULT_BIRTHDAY_TIERS, LIBRARY_SITE, LibraryValue
from amane.crawlers.actor import ActorMetadata

ORDER = ["minnano", "avbase", "wikipedia", "javstash", "stashdb"]


def _birthdays(**sites: str) -> dict[str, ActorMetadata]:
    return {site: ActorMetadata(name="X", birthday=day) for site, day in sites.items()}


def _settle(field: str, metas, stored=None, origin: str = "minnano"):
    return settle_conflict(
        field,
        metas,
        evidence={},
        stored=LibraryValue(stored, origin) if stored is not None else None,
        order=ORDER,
        tiers=DEFAULT_BIRTHDAY_TIERS,
    )


def test_library_birthday_backed_by_two_groups_is_kept_against_a_single_new_one() -> None:
    metas = _birthdays(minnano="1990-03-01", avbase="1995-07-02", javstash="1995-07-01")
    found = _settle("birthday", metas, "1995-07-02")
    assert found is not None and found.winner == "1995-07-02" and found.winner_site == LIBRARY_SITE


def test_year_placeholder_counts_as_support() -> None:
    metas = _birthdays(minnano="1990-03-01", avbase="1995-11-30", javstash="1995-01-01")
    found = _settle("birthday", metas, "1995-07-02")
    assert found is not None and found.winner_site == LIBRARY_SITE


def test_true_tie_stays_for_a_person() -> None:
    assert _settle("birthday", _birthdays(javstash="1990-03-01", stashdb="1995-07-02"), "1993-01-01") is None


def test_inches_are_converted() -> None:
    meta = to_metric(ActorMetadata(name="X", bust=33, waist=24, hip=35))
    assert (meta.bust, meta.waist, meta.hip) == (84, 61, 89)
    one = ActorMetadata(name="X", bust=38, waist=60, hip=90)
    assert to_metric(one) is one


def test_measurement_takes_group_majority_and_never_asks() -> None:
    metas = {
        "minnano": ActorMetadata(name="X", bust=85),
        "wikipedia": ActorMetadata(name="X", bust=92),
        "javstash": ActorMetadata(name="X", bust=92),
    }
    found = _settle("bust", metas, 85)
    assert found is not None and found.winner == 92 and found.winner_site == "wikipedia"
    tie = _settle("bust", {"javstash": ActorMetadata(name="X", bust=92), "minnano": ActorMetadata(name="X", bust=85)})
    assert tie is not None and tie.winner == 85


def test_hand_written_value_is_not_replaced() -> None:
    metas = {"minnano": ActorMetadata(name="X", hip=95)}
    assert _settle("hip", metas, 88, origin="manual") is None
