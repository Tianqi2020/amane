"""(fork) 罗马字主名页另有两条独立依据时照用; 零重合短名页与多来源一致的生日身高冲突时不照用."""

from __future__ import annotations

from typing import Any

import pytest

from amane.aggregate.actor_identity import (
    BODY_HELD,
    NAME_BACKED,
    SiteStatus,
    body_contradiction,
    build_film_refs,
    merge_actor_checked,
    resolve_site_results,
)
from amane.aggregate.actor_identity_rules import IdentityRules
from amane.aggregate.actor_withdraw import plan_withdrawal
from amane.aggregate.birthday_precision import table_from_entries
from amane.config import ActorScrapingConfig
from amane.crawlers.actor import ActorMetadata
from amane.enums import SiteName

_ORDER = ["minnano", "avbase", "javstash", "stashdb", "javdatabase", "xslist"]


def _page(name: str, **values: Any) -> ActorMetadata:
    return ActorMetadata(name=name, **values)


def _resolve(results: dict[str, ActorMetadata | None], display: str, films: int = 2, **kwargs: Any):
    refs = build_film_refs([(f"LIB-00{i}", ["t"], "2020-01-01") for i in range(1, films + 1)])
    return resolve_site_results(results, refs, display_name=display, order=_ORDER, **kwargs)


def _named(birthday: str = "1994-03-27", **stash: Any) -> dict[str, ActorMetadata | None]:
    page = {"aliases": ["星野花子"], "birthday": birthday, "height": 160, **stash}
    return {
        "minnano": _page(
            "星野花子",
            birthday="1994-03-27",
            height=160,
            provider_ids={"minnano": "https://www.minnano-av.com/actress5.html"},
        ),
        "avbase": _page("星野花子", birthday="1994-03-27", height=160),
        "javstash": _page("星野花子", birthday="1994-03-27", height=160),
        "stashdb": _page("Hanako Hoshino", **page),
    }


def test_latin_page_is_used_when_its_japanese_name_and_birthday_agree() -> None:
    res = _resolve(_named(provider_ids={"stashdb": "u1", "imdb": "nm1"}), "星野花子")
    assert res.status["stashdb"] is SiteStatus.ACCEPTED
    assert res.assessments["stashdb"].detail[NAME_BACKED]
    assert "stashdb" in res.fill_only_sites  # 不参加计票
    results = _named(provider_ids={"stashdb": "u1"}, aliases=["星野花子", "はな"])
    merged = merge_actor_checked(
        results, _resolve(results, "星野花子"), profile_sites=[SiteName(s) for s in _ORDER], image_sites=[]
    )
    assert "はな" not in merged.aliases
    assert merged.provider_ids["stashdb"] == "u1"


def test_latin_page_is_used_when_its_minnano_id_points_to_an_adopted_page() -> None:
    res = _resolve(_named("", provider_ids={"minnano": "https://www.minnano-av.com/actress5.html"}), "星野花子")
    assert res.status["stashdb"] is SiteStatus.ACCEPTED


@pytest.mark.parametrize(
    "stash",
    [
        {"birthday": ""},  # 只有名字
        {"birthday": "", "provider_ids": {"minnano": "https://www.minnano-av.com/actress9.html"}},  # 编号指向别的页
        {"birthday": "1990-01-02"},  # 生日对不上
        {"height": 175},  # 身高与两组一致值冲突
        {"aliases": ["別の名前"]},  # 页上没有展示名
    ],
)
def test_latin_page_needs_both_and_no_counter(stash: dict[str, Any]) -> None:
    res = _resolve(_named(**stash), "星野花子")
    assert res.status["stashdb"] is not SiteStatus.ACCEPTED


@pytest.mark.parametrize("stash", [{}, {"birthday": "", "provider_ids": {"javstash": "j1"}}])
def test_the_same_stash_box_data_cannot_back_itself(stash: dict[str, Any]) -> None:
    page = {"aliases": ["星野花子"], "birthday": "1994-03-27", **stash}
    results: dict[str, ActorMetadata | None] = {
        "javstash": _page("星野花子", birthday="1994-03-27", provider_ids={"javstash": "j1"}),
        "stashdb": _page("Hanako Hoshino", **page),
    }
    assert _resolve(results, "星野花子").status["stashdb"] is not SiteStatus.ACCEPTED


def test_placeholder_birthday_is_not_the_same_day() -> None:
    table = table_from_entries((), ["minnano:11-30"])
    results = _named("1994-11-30")
    for site in ("minnano", "avbase", "javstash"):
        page = results[site]
        assert page is not None
        results[site] = page.model_copy(update={"birthday": "1994-11-30"})
    assert _resolve(results, "星野花子").status["stashdb"] is SiteStatus.ACCEPTED
    assert _resolve(results, "星野花子", placeholders=table).status["stashdb"] is not SiteStatus.ACCEPTED


@pytest.mark.parametrize(
    ("key", "theirs", "mine"),
    [
        ("minnano", "https://www.minnano-av.com/actress5.html", "https://www.minnano-av.com/actress9.html"),
        ("imdb", "nm1", "nm2"),
    ],
)
def test_a_different_id_than_an_adopted_page_is_counter_evidence(key: str, theirs: str, mine: str) -> None:
    results = _named(provider_ids={key: mine})
    page = results["minnano"]
    assert page is not None
    results["minnano"] = page.model_copy(update={"provider_ids": {key: theirs}})
    assert _resolve(results, "星野花子").status["stashdb"] is not SiteStatus.ACCEPTED


def test_a_lone_imdb_difference_is_ignored_when_minnano_agrees() -> None:
    url = "https://www.minnano-av.com/actress5.html"
    results = _named(provider_ids={"minnano": url, "imdb": "nm2"})
    page = results["minnano"]
    assert page is not None
    results["minnano"] = page.model_copy(update={"provider_ids": {"minnano": url, "imdb": "nm1"}})
    assert _resolve(results, "星野花子").status["stashdb"] is SiteStatus.ACCEPTED


def test_a_page_only_lacking_backing_is_marked_and_a_disproved_one_is_not() -> None:
    weak = _resolve(_named("1994-05-05"), "星野花子")
    assert "stashdb" in weak.lacking_sites
    results = _named("1994-05-05", provider_ids={"imdb": "nm2"})
    page = results["minnano"]
    assert page is not None
    results["minnano"] = page.model_copy(update={"provider_ids": {"imdb": "nm1"}})
    assert "stashdb" not in _resolve(results, "星野花子").lacking_sites


@pytest.mark.parametrize(("unproven", "withdrawn"), [((), True), (("stashdb",), False)])
def test_values_from_a_page_only_lacking_backing_are_kept(unproven: tuple[str, ...], withdrawn: bool) -> None:
    plan = plan_withdrawal(
        display_name="星野花子",
        aliases=[],
        field_sources={"birthplace": "stashdb"},
        values={"birthplace": "東京都"},
        untrusted={"stashdb": "unused"},
        snapshots={"stashdb": _page("Hanako", provider_ids={"stashdb": "u1"})},
        provider_ids={"stashdb": "u1"},
        unproven=unproven,
    )
    assert bool(plan.fields) is withdrawn
    assert bool(plan.provider_ids) is withdrawn


def test_backed_latin_page_writes_only_its_own_id() -> None:
    results = _named(provider_ids={"stashdb": "u1", "freeones": "https://www.freeones.com/x", "imdb": "nm1"})
    merged = merge_actor_checked(
        results, _resolve(results, "星野花子"), profile_sites=[SiteName(s) for s in _ORDER], image_sites=[]
    )
    assert merged.provider_ids["stashdb"] == "u1"
    assert not {"freeones", "imdb"} & merged.provider_ids.keys()


def test_a_passive_site_alone_does_not_excuse_a_body_conflict() -> None:
    pages = {
        "stashdb": _page("Hanako", birthday="1992-10-10"),
        "minnano": _page("星野花子", birthday="1995-10-01"),
        "avbase": _page("星野花子", birthday="1995-10-01"),
        "xslist": _page("星野花子", birthday="1992-10-09"),
    }
    assert body_contradiction("stashdb", pages["stashdb"], pages, IdentityRules())


def test_latin_page_of_a_short_display_name_is_not_backed() -> None:
    results: dict[str, ActorMetadata | None] = {
        "minnano": _page("はな", birthday="1994-03-27"),
        "stashdb": _page("Hana", aliases=["はな"], birthday="1994-03-27"),
    }
    assert _resolve(results, "はな").status["stashdb"] is not SiteStatus.ACCEPTED


def test_latin_page_without_a_japanese_name_needs_birthday_and_shared_works() -> None:
    works = ["AB-001", "AB-002", "AB-003", "AB-004"]

    def run(numbers: list[str], birthday: str) -> SiteStatus:
        results: dict[str, ActorMetadata | None] = {
            "avbase": _page("夏野花子", birthday="1995-08-30", film_numbers=works),
            "javdatabase": _page("Hanako Natsuno", birthday=birthday, film_numbers=numbers),
        }
        res = _resolve(results, "夏野花子", known_names={"Hanako Natsuno": frozenset()})
        return res.status["javdatabase"]

    assert run(works[:3], "1995-08-30") is SiteStatus.ACCEPTED
    assert run(works[:2], "1995-08-30") is not SiteStatus.ACCEPTED
    assert run(works[:3], "1995-09-30") is not SiteStatus.ACCEPTED


def _short(**xslist: Any) -> dict[str, ActorMetadata | None]:  # xslist 是资料被动的站, 自己也要受查
    return {
        "minnano": _page("はな", birthday="1990-03-06", height=157),
        "javstash": _page("はな", birthday="1990-03-06", height=157),
        "xslist": _page("はな", film_numbers=["ZZ-999"], **xslist),
    }


@pytest.mark.parametrize(
    ("xslist", "status"),
    [
        ({"birthday": "1993-02-15", "height": 163}, SiteStatus.FOREIGN),
        ({"birthday": "1993-02-15", "height": 157}, SiteStatus.HELD),
        ({"birthday": "1990-03-06", "height": 163}, SiteStatus.HELD),
        ({"birthday": "1990-09-09", "height": 159}, SiteStatus.ACCEPTED),
    ],
)
def test_zero_overlap_short_name_page_against_agreeing_sources(xslist: dict[str, Any], status: SiteStatus) -> None:
    assert _resolve(_short(**xslist), "はな").status["xslist"] is status


def test_short_name_body_needs_films_and_an_unexplained_value() -> None:
    results = _short(birthday="1993-02-15")
    held = _resolve(results, "はな")
    assert held.status["xslist"] is SiteStatus.HELD
    assert held.assessments["xslist"].detail[BODY_HELD]
    assert "xslist" not in held.closures  # 留给人看, 程序不结案
    assert _resolve(results, "はな", films=1).status.get("xslist") is not SiteStatus.HELD
    pages = {s: m for s, m in results.items() if m is not None}
    carrier = {"javdb": _page("はな", birthday="1993-02-16")}  # 另一来源组的已采用页给着这个生日 (差一天)
    assert body_contradiction("xslist", pages["xslist"], pages, IdentityRules())
    assert not body_contradiction("xslist", pages["xslist"], pages, IdentityRules(), carrier)


def test_conflict_thresholds_are_configurable() -> None:
    results = _short(birthday="1993-02-15", height=163)
    pages = {s: m for s, m in results.items() if m is not None}
    loose = IdentityRules.from_config(
        ActorScrapingConfig(identity_birth_year_conflict=5, identity_height_conflict_cm=10)
    )
    assert body_contradiction("xslist", pages["xslist"], pages, IdentityRules())
    assert not body_contradiction("xslist", pages["xslist"], pages, loose)


def test_a_body_held_page_is_still_closed_when_its_films_rule_her_out() -> None:
    results = _short(birthday="1993-02-15")
    page = results["xslist"]
    assert page is not None
    results["xslist"] = page.model_copy(
        update={"film_numbers": [f"OTH-{i:03d}" for i in range(1, 9)], "films_complete": True}
    )
    minnano = results["minnano"]
    assert minnano is not None
    results["minnano"] = minnano.model_copy(update={"film_numbers": ["LIB-001", "LIB-002", "LIB-003"]})
    res = _resolve(results, "はな")
    assert res.status["xslist"] is SiteStatus.HELD
    assert "xslist" in res.closures
