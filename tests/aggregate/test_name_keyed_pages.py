"""页面不是她一个人的整页不用: 按罗马字归页的资料站 (javdatabase) 日文主名没有依据说是她的; 一页混着两个人的."""

from __future__ import annotations

import dataclasses

import pytest

from amane.aggregate.actor_identity import (
    Evidence,
    FilmRefs,
    PageClaim,
    Resolution,
    SiteStatus,
    build_film_refs,
    identity_key,
    resolve_site_results,
)
from amane.crawlers.actor import ActorMetadata

LIBRARY = build_film_refs([("AAA-001", [], "2020-01-01")])
HERS = ActorMetadata(name="花野みく", birthday="1997-11-13", film_numbers=["AAA-001"])
PAGE = ActorMetadata(
    name="華野美久", aliases=["Miku Hanano"], birthday="1990-09-13", film_numbers=["AAA-001"], height=170
)


def _resolve(
    page: ActorMetadata, other: ActorMetadata | None = HERS, *, display: str = "花野みく", refs: FilmRefs = LIBRARY
) -> Resolution:
    return resolve_site_results(
        {"javdatabase": page, "minnano": other}, refs, display_name=display, order=["minnano", "javdatabase"]
    )


@pytest.mark.parametrize(
    ("page", "other", "display", "accepted"),
    [
        pytest.param(PAGE, HERS, "花野みく", False, id="another-name-another-birthday"),
        pytest.param(PAGE.model_copy(update={"name": "花野みく"}), HERS, "花野みく", True, id="her-name"),
        pytest.param(PAGE, HERS.model_copy(update={"aliases": ["華野美久"]}), "花野みく", True, id="listed-elsewhere"),
        pytest.param(PAGE.model_copy(update={"birthday": "1997-11-13"}), HERS, "花野みく", True, id="same-birthday"),
        pytest.param(PAGE.model_copy(update={"birthday": "1997-11-12"}), HERS, "花野みく", True, id="one-day-early"),
        pytest.param(PAGE.model_copy(update={"name": "Miku Hanano"}), HERS, "花野みく", True, id="romaji-main-name"),
        pytest.param(PAGE.model_copy(update={"name": "ナオミ"}), HERS, "NAOMI", True, id="kana-of-a-latin-name"),
    ],
)
def test_page_needs_a_reason_to_be_hers(
    page: ActorMetadata, other: ActorMetadata | None, display: str, accepted: bool
) -> None:
    resolution = _resolve(page, other, display=display)
    assert (resolution.status["javdatabase"] is SiteStatus.ACCEPTED) is accepted
    if not accepted:
        assert resolution.status["javdatabase"] is SiteStatus.UNUSED
        assert resolution.assessments["javdatabase"].evidence is Evidence.NONE
        assert "華野美久" in resolution.reasons["javdatabase"]
        assert "javdatabase" not in resolution.unvouched_sites


@pytest.mark.parametrize(
    ("page", "hers", "refs", "accepted"),
    [
        pytest.param({"birthday": None}, {}, {}, True, id="page-has-no-birthday"),
        pytest.param({}, {"birthday": None}, {}, True, id="she-has-no-birthday"),
        pytest.param({}, {}, {}, False, id="birthdays-differ"),
        pytest.param({"birthday": None}, {}, {"excluded_ids": (7,)}, False, id="the-name-is-another-library-actor"),
        pytest.param({"birthday": None, "film_numbers": ["ZZZ-001"]}, {}, {}, False, id="none-of-her-films"),
    ],
)
def test_own_film_is_enough_without_a_birthday_to_compare(
    page: dict[str, object], hers: dict[str, object], refs: dict[str, tuple[int, ...]], accepted: bool
) -> None:
    """库里她的影片就在页面作品表里、没有生日可比、名字也不是库里另一位的: 没有反证, 照旧用."""
    resolution = _resolve(
        PAGE.model_copy(update=page), HERS.model_copy(update=hers), refs=dataclasses.replace(LIBRARY, **refs)
    )
    assert (resolution.status["javdatabase"] is SiteStatus.ACCEPTED) is accepted


@pytest.mark.parametrize("credit", ["華野美久", "別の人"])
def test_film_credit_with_the_page_name_keeps_the_page(credit: str) -> None:
    refs = dataclasses.replace(LIBRARY, cast_hits=((identity_key(credit), ("AAA-001",)),))
    accepted = _resolve(PAGE, refs=refs).status["javdatabase"] is SiteStatus.ACCEPTED
    assert accepted is (credit == PAGE.name)


def test_listing_on_an_unproven_page_does_not_count() -> None:
    stranger = ActorMetadata(name="別の人", aliases=["華野美久"], film_numbers=["ZZZ-001"])
    resolution = resolve_site_results(
        {"javdatabase": PAGE, "minnano": HERS, "javdb": stranger},
        LIBRARY,
        display_name="花野みく",
        order=["minnano", "javdb", "javdatabase"],
    )
    assert resolution.status["javdatabase"] is SiteStatus.UNUSED


def test_mixed_page_does_not_vouch_for_the_other_person() -> None:
    """页面混着同音那一位的片: 不能拿这张作品表把她在别的站的页面放行给本演员."""
    films = ["AAA-001", "CCC-001", "CCC-002", "CCC-003"]
    page = PAGE.model_copy(update={"film_numbers": films})
    rival = ActorMetadata(name="華野美久", birthday="1990-09-13", film_numbers=films[1:])
    resolution = resolve_site_results(
        {"javdatabase": page, "javdb": rival, "minnano": HERS},
        LIBRARY,
        display_name="花野みく",
        order=["minnano", "javdb", "javdatabase"],
    )
    assert resolution.assessments["javdb"].evidence is not Evidence.CONFIRMED
    assert set(resolution.kept) == {"minnano"}


@pytest.mark.parametrize(
    ("listed", "adopted", "status"),
    [
        pytest.param([], False, SiteStatus.UNUSED, id="mixed-page"),
        pytest.param(["乙野みく"], False, SiteStatus.ACCEPTED, id="her-other-name-on-a-confirmed-page"),
        pytest.param([], True, SiteStatus.ACCEPTED, id="adopted-by-the-user"),
    ],
)
def test_page_of_two_people(listed: list[str], adopted: bool, status: SiteStatus) -> None:
    """一页混着两个人 (主名是库里另一位的): 作品对得上也不用, 除非别的核对通过的页面把那个名字列作她的, 或人工确认过这一页."""
    pages = {
        "minnano": HERS.model_copy(update={"aliases": listed}),
        "javdb": ActorMetadata(name="乙野みく", aliases=["花野みく"], film_numbers=["AAA-001", "BBB-001"]),
    }
    resolution = resolve_site_results(
        pages,
        LIBRARY,
        display_name="花野みく",
        order=["minnano", "javdb"],
        adopted_sites=["javdb"] if adopted else [],
        two_people={"javdb": "乙野みく", "avbase": "乙野みく"},  # 没有结果的站忽略
    )
    assert resolution.status["javdb"] is status
    assert ("two_people" in resolution.assessments["javdb"].detail) is (status is SiteStatus.UNUSED)
    assert resolution.status["minnano"] is SiteStatus.ACCEPTED


def test_adopted_page_keeps_another_main_name() -> None:
    """人工确认过「页面就是她」的: 主名对不上也照用."""
    resolution = resolve_site_results(
        {"javdatabase": PAGE, "minnano": HERS},
        LIBRARY,
        display_name="花野みく",
        order=["minnano"],
        adopted_sites=["javdatabase"],
    )
    assert resolution.status["javdatabase"] is SiteStatus.ACCEPTED


@pytest.mark.parametrize(("shared", "listed", "accepted"), [(3, True, True), (2, True, False), (3, False, False)])
def test_works_shared_with_a_verified_page_keep_the_page(shared: int, listed: bool, accepted: bool) -> None:
    """她的影片名单写过页面主名, 页面作品表又和她核对通过的页面有几部相同: 认得出是本人; 名单没写过的可能是同音的另一位."""
    works = [f"BBB-00{i}" for i in range(1, shared + 1)]
    hers = HERS.model_copy(update={"film_numbers": ["AAA-001", *works]})
    page = PAGE.model_copy(update={"birthday": None, "film_numbers": works})
    pages = {"javdatabase": page, "avbase": hers}  # javdatabase 与 minnano 算同一来源组, 这里用另一组的站
    names = ((identity_key("華野美久"), ("AAA-001",)),) if listed else ()
    refs = dataclasses.replace(LIBRARY, cast_listed=names)
    resolution = resolve_site_results(pages, refs, display_name="花野みく", order=list(pages))
    assert (resolution.status["javdatabase"] is SiteStatus.ACCEPTED) is accepted


@pytest.mark.parametrize(("birthday", "disproved"), [("1982-02-21", True), ("1992-02-21", False)])
def test_held_page_with_a_far_birthday_and_another_name_is_disproved(birthday: str, disproved: bool) -> None:
    """待审的页: 生日差很多年且名字也不是她的才算反证."""
    hers = {
        site: ActorMetadata(name="花野みく", birthday="1993-08-20", film_numbers=["AAA-001"])
        for site in ("minnano", "stashdb")  # avbase 与 wikipedia 算同一来源组
    }
    pages = {**hers, "wikipedia": ActorMetadata(name="みお", birthday=birthday)}
    claims = {"wikipedia": [PageClaim(actor_id=9, name="別の人", confirmed=False)]}
    resolution = resolve_site_results(pages, LIBRARY, display_name="花野みく", order=list(pages), page_claims=claims)
    assert resolution.status["wikipedia"] is SiteStatus.HELD
    assert ("wikipedia" in resolution.disproved_held) is disproved


@pytest.mark.parametrize("twin", [True, False])
def test_a_lone_id_gap_is_not_counter_evidence(twin: bool) -> None:
    """只差一个编号, 名字在她有作品证据的页上 (或另一页链着同一编号): 不算反证, 同编号的页照用."""
    link = "https://www.minnano-av.com/actress2.html"
    hers = ActorMetadata(
        name="花野みく",
        aliases=["華野美久"],
        film_numbers=["AAA-001"],
        provider_ids={"minnano": "https://www.minnano-av.com/actress1.html"},
    )
    pages = {
        "minnano": hers,
        "stashdb": ActorMetadata(name="Mao Asaki", aliases=["花野みく", "華野美久"], provider_ids={"minnano": link}),
    }
    if twin:
        pages["javstash"] = ActorMetadata(name="華野美久", provider_ids={"minnano": link})
    resolution = resolve_site_results(pages, LIBRARY, display_name="花野みく", order=list(pages))
    assert resolution.status["stashdb"] is not SiteStatus.UNUSED or "stashdb" in resolution.lacking_sites
    if twin:
        assert resolution.status["javstash"] is SiteStatus.ACCEPTED
