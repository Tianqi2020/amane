"""页面不是她一个人的整页不用: 按罗马字归页的资料站 (javdatabase) 日文主名没有依据说是她的; 一页混着两个人的."""

from __future__ import annotations

import dataclasses

import pytest

from amane.aggregate.actor_identity import (
    Evidence,
    FilmRefs,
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
        pytest.param(PAGE, None, "花野みく", False, id="another-name-nothing-to-compare"),
        pytest.param(PAGE.model_copy(update={"birthday": None}), HERS, "花野みく", False, id="no-birthday"),
        pytest.param(PAGE.model_copy(update={"name": "花野みく"}), HERS, "花野みく", True, id="her-name"),
        pytest.param(PAGE, HERS.model_copy(update={"aliases": ["華野美久"]}), "花野みく", True, id="listed-elsewhere"),
        pytest.param(
            PAGE,
            ActorMetadata(name="別の人", aliases=["華野美久"], film_numbers=["ZZZ-001"]),
            "花野みく",
            False,
            id="listed-only-on-an-unproven-page",
        ),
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


@pytest.mark.parametrize("credit", ["華野美久", "別の人"])
def test_film_credit_with_the_page_name_keeps_the_page(credit: str) -> None:
    refs = dataclasses.replace(LIBRARY, cast_hits=((identity_key(credit), ("AAA-001",)),))
    accepted = _resolve(PAGE, None, refs=refs).status["javdatabase"] is SiteStatus.ACCEPTED
    assert accepted is (credit == PAGE.name)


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
