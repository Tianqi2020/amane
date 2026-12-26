"""(fork) 页面主名不是她、又没有作品证据的来源页面按规则定 (``aggregate/actor_unverified.py``); 全部用合成数据."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_identity import (
    PAGE_ID_OWNER,
    Evidence,
    FilmRefs,
    SiteStatus,
    build_film_refs,
    merge_actor_checked,
    resolve_site_results,
)
from amane.aggregate.actor_unverified import GENERIC_CHAIN, NO_EVIDENCE, unbacked_generic_chain
from amane.aggregate.birthday_precision import PlaceholderTable
from amane.crawlers.actor import ActorMetadata

ORDER = ["minnano", "avbase", "wikipedia", "javdb"]
NAME = "星野かなで"


def _refs(*numbers: str) -> FilmRefs:
    return build_film_refs((n, [], "2020-01-01") for n in numbers)


def _verified(**more: object) -> ActorMetadata:
    return ActorMetadata(name=NAME, film_numbers=["LIB-001", "LIB-002", "OUT-100"], **more)  # type: ignore[arg-type]


def _other(**more: object) -> ActorMetadata:
    return ActorMetadata(name="星野奏", aliases=[NAME], birthday="1990-05-05", **more)  # type: ignore[arg-type]


def _resolve(page: ActorMetadata, verified: ActorMetadata | None = None, refs: FilmRefs | None = None):
    results = {"minnano": verified or _verified(), "javdb": page}
    return resolve_site_results(results, refs or _refs("LIB-001", "LIB-002"), display_name=NAME, order=ORDER)


def test_page_id_given_by_verified_page_adopts() -> None:
    res = _resolve(
        _other(provider_ids={"javdb": "Ab1"}, film_numbers=["ZZZ-001"]),
        _verified(provider_ids={"javdb": "https://example.invalid/actors/Ab1"}),
    )
    assert res.status["javdb"] is SiteStatus.ACCEPTED
    assert res.assessments["javdb"].evidence is Evidence.CONFIRMED and "javdb" not in res.closures


def test_films_shared_with_verified_page_adopt() -> None:
    res = _resolve(_other(film_numbers=["OUT-100", "ZZZ-001"]), _verified(birthday="1990-05-05"))
    assert res.status["javdb"] is SiteStatus.ACCEPTED


def test_one_shared_film_without_corroboration_stays_pending() -> None:
    res = _resolve(_other(film_numbers=["OUT-100", "ZZZ-001"]))
    assert res.status["javdb"] is not SiteStatus.ACCEPTED and "javdb" not in res.closures


def test_generic_name_needs_two_shared_films() -> None:
    page = ActorMetadata(name="Kanade", aliases=[NAME], film_numbers=["OUT-100"])
    assert _resolve(page).status["javdb"] is not SiteStatus.ACCEPTED


def test_page_that_never_names_her_needs_three_shared_films() -> None:
    page = ActorMetadata(name="別の名前", film_numbers=["OUT-100"])
    assert _resolve(page).status["javdb"] is not SiteStatus.ACCEPTED


def test_complete_film_list_without_overlap_says_how_many_were_compared() -> None:
    page = _other(film_numbers=["ZZZ-001", "ZZZ-002", "ZZZ-003"], films_complete=True)
    res = _resolve(page)
    code, reason, _ = res.closures["javdb"]
    assert res.status["javdb"] is SiteStatus.HELD and code == NO_EVIDENCE and "3 部" in reason


def test_one_or_two_comparable_films_only_means_no_evidence() -> None:
    # 库里 1 部 + 核对通过页面没有别的作品: 能比的片不到 3 部
    page = _other(film_numbers=["ZZZ-001"], films_complete=True)
    verified = ActorMetadata(name=NAME, film_numbers=["LIB-001"])
    res = _resolve(page, verified, _refs("LIB-001"))
    assert res.closures["javdb"][0] == NO_EVIDENCE


def test_nothing_verified_stays_unadopted_with_reason() -> None:
    res = resolve_site_results(
        {"javdb": _other(film_numbers=["ZZZ-001"]), "minnano": ActorMetadata(name=NAME, height=160)},
        _refs("LIB-001"),
        display_name=NAME,
        order=ORDER,
    )
    assert res.status["javdb"] is SiteStatus.HELD
    code, reason, digest = res.closures["javdb"]
    assert code == NO_EVIDENCE and "没有证据" in reason and digest


def test_same_name_page_is_used_as_before() -> None:
    res = _resolve(ActorMetadata(name=NAME, birthday="1990-05-05"))
    assert res.status["javdb"] is SiteStatus.ACCEPTED and not res.closures


def test_digest_changes_with_new_evidence() -> None:
    first = _resolve(_other(film_numbers=["ZZZ-001"])).closures["javdb"][2]
    second = _resolve(_other(film_numbers=["ZZZ-001", "ZZZ-002"])).closures["javdb"][2]
    assert first != second


def _chained(page: ActorMetadata, placeholders: PlaceholderTable | None = None):
    """``page`` (tmdb) 的编号写在核对通过的 wikipedia 页上; 另两个来源组把她的生日写成同一天."""
    results = {
        "minnano": _verified(birthday="1986-12-11"),
        "javstash": _verified(birthday="1986-12-11"),
        "wikipedia": _verified(provider_ids={"tmdb": "99"}),
        "tmdb": page,
    }
    res = resolve_site_results(
        results, _refs("LIB-001", "LIB-002"), display_name=NAME, order=list(results), placeholders=placeholders
    )
    merged = merge_actor_checked(results, res, profile_sites=list(results), image_sites=[])
    return res, merged


def _linked(**more: object) -> ActorMetadata:
    return ActorMetadata(**{"name": "架空葉子", "provider_ids": {"tmdb": "99"}, **more})  # type: ignore[arg-type]


def test_page_id_page_with_other_name_and_birthday_is_someone_else() -> None:
    res, merged = _chained(_linked(birthday="1995-06-15"))
    assert res.status["tmdb"] is SiteStatus.FOREIGN and res.assessments["tmdb"].detail[PAGE_ID_OWNER]
    reason = res.reasons["tmdb"]
    assert "架空葉子" in reason and "1995-06-15" in reason and "wikipedia" in reason
    assert "架空葉子" not in merged.aliases


@pytest.mark.parametrize(
    ("birthday", "placeholders"),
    [
        (None, None),
        ("1986-12-11", None),
        ("1995-06-15", PlaceholderTable(month_days={"tmdb": frozenset({"06-15"})})),
    ],
)
def test_page_id_page_with_only_another_name_is_used(
    birthday: str | None, placeholders: PlaceholderTable | None
) -> None:
    res, _ = _chained(_linked(birthday=birthday), placeholders)
    assert res.status["tmdb"] is SiteStatus.ACCEPTED and res.assessments["tmdb"].detail["chain"] == "page_id"


def test_page_id_page_that_names_her_is_used_despite_birthday() -> None:
    res, _ = _chained(_linked(aliases=[NAME], birthday="1995-06-15"))
    assert res.status["tmdb"] is SiteStatus.ACCEPTED and res.assessments["tmdb"].detail["chain"] == "page_id"


def test_film_chain_ignores_name_and_birthday() -> None:
    films = {"架空の夏休み特別編": "2021-05-01", "架空の秋の旅行記録": "2021-09-01", "架空の冬の温泉日記": "2021-12-01"}
    library_only = {"film_numbers": ["LIB-001", "LIB-002"], "film_dates": films}
    results = {
        "minnano": ActorMetadata(name=NAME, birthday="1986-12-11", **library_only),  # type: ignore[arg-type]
        "javstash": ActorMetadata(name=NAME, birthday="1986-12-11", **library_only),  # type: ignore[arg-type]
        "tmdb": _linked(provider_ids={}, birthday="1995-06-15", film_dates=films),
    }
    res = resolve_site_results(results, _refs("LIB-001", "LIB-002"), display_name=NAME, order=list(results))
    assert res.status["tmdb"] is SiteStatus.ACCEPTED and res.assessments["tmdb"].detail["chain"] == "films"


def test_page_id_page_that_names_her_in_brackets_is_used() -> None:
    res, _ = _chained(_linked(aliases=[f"架空葉子({NAME})"], birthday="1995-06-15"))
    assert res.status["tmdb"] is SiteStatus.ACCEPTED and res.assessments["tmdb"].detail["chain"] == "page_id"


@pytest.mark.parametrize(
    ("library_film", "birthday", "adopted"),
    [
        pytest.param(False, None, False, id="零共同影片、没有生日: 不收"),
        pytest.param(False, "1990-05-05", True, id="生日对得上"),
        pytest.param(True, None, True, id="有共同影片"),
    ],
)
@pytest.mark.parametrize("through_chain", [True, False], ids=["作品表链", "跨站作品号重合放行"])
def test_generic_name_does_not_take_another_persons_page_by_film_chain(
    library_film: bool, birthday: str | None, adopted: bool, through_chain: bool
) -> None:
    hers_only, alt = ["OUT-100", "OUT-101", "OUT-102"], ["ALT-200", "ALT-201", "ALT-202"]
    films = alt if through_chain else hers_only
    hers = ActorMetadata(name="かな", film_numbers=["LIB-001", "LIB-002", *hers_only], birthday="1990-05-05")
    page = ActorMetadata(
        name="架空別人",
        aliases=["かな"],
        film_numbers=[*films, *(["LIB-001"] if library_film else [])],
        birthday=birthday,
    )
    results = {"minnano": hers, "javdb": page}
    if through_chain:  # 旁证页自己靠跨站放行认下, ``page`` 只和它的作品表重合
        results["javstash"] = ActorMetadata(name="かな", film_numbers=[*hers_only, *alt])
    res = resolve_site_results(results, _refs("LIB-001", "LIB-002"), display_name="かな", order=ORDER)
    assert (res.status["javdb"] is SiteStatus.ACCEPTED) is adopted
    assert (GENERIC_CHAIN in res.assessments["javdb"].detail) is not adopted


def test_main_name_written_in_the_other_kana_backs_a_generic_name() -> None:
    hers = ActorMetadata(name="NAOMI", aliases=["なおみ"], film_numbers=["LIB-001", "LIB-002", "OUT-100"])
    page = ActorMetadata(name="ナオミ", aliases=["NAOMI"], film_numbers=["OUT-100"])
    assert not unbacked_generic_chain(page, "NAOMI", (), [hers])
    for other in ("架空別人", "なおみ（熟女）", "가나다"):
        assert unbacked_generic_chain(page.model_copy(update={"name": other}), "NAOMI", (), [hers])
