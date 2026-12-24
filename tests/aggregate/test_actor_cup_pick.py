"""罩杯跟着选出的胸围走: 不把两个站的两次测量拼在一起."""

import pytest

from amane.aggregate.actor_identity import FilmRefs, LibraryValue, merge_actor_checked, resolve_site_results
from amane.crawlers.actor import ActorMetadata
from amane.enums import SiteName

ORDER = [SiteName.JAVDATABASE, SiteName.AV_LEAGUE, SiteName.MINNANO, SiteName.JAVSTASH]


@pytest.mark.parametrize(
    ("bodies", "stored_bust", "expected"),
    [
        pytest.param(
            {"javdatabase": (105, "J"), "av_league": (83, "C"), "minnano": (83, None)},
            None,
            ("C", "av_league"),
            id="胸围落选的站给的罩杯不用",
        ),
        pytest.param(
            {"javdatabase": (105, "J"), "av_league": (83, "D"), "minnano": (84, "C"), "javstash": (83, "C")},
            None,
            ("C", "minnano"),
            id="胸围对得上的几家里取多数",
        ),
        pytest.param(
            {"javdatabase": (105, "C"), "av_league": (83, "C"), "minnano": (83, "D")},
            None,
            ("C", "javdatabase"),
            id="对得上的站也写着同样的罩杯",
        ),
        pytest.param(
            {"javdatabase": (None, "J"), "av_league": (83, "C"), "minnano": (83, "C")},
            None,
            ("J", "javdatabase"),
            id="只写了罩杯的站照旧按顺序取",
        ),
        pytest.param(
            {"javdatabase": (105, "J"), "av_league": (83, None), "minnano": (83, None)},
            None,
            ("J", "javdatabase"),
            id="对得上的站都没写罩杯",
        ),
        pytest.param({"javdatabase": (85, "E"), "av_league": (83, "C")}, None, ("E", "javdatabase"), id="在容差之内"),
        pytest.param({"javdatabase": (105, "J"), "minnano": (83, "C")}, 83, ("C", "minnano"), id="胸围保留库里的"),
        pytest.param({"javdatabase": (105, "J")}, None, ("J", "javdatabase"), id="只有一家"),
    ],
)
def test_cup_goes_with_the_chosen_bust(
    bodies: dict[str, tuple[int | None, str | None]], stored_bust: int | None, expected: tuple[str, str]
) -> None:
    results = {
        site: ActorMetadata(name="山田花子", bust=bust, cup=cup, film_numbers=["AAA-001"])
        for site, (bust, cup) in bodies.items()
    }
    resolution = resolve_site_results(
        results,
        FilmRefs(numbers=frozenset({"aaa001"})),
        display_name="山田花子",
        order=ORDER,
        library=None if stored_bust is None else {"bust": LibraryValue(stored_bust, "manual")},
    )
    merged = merge_actor_checked(results, resolution, profile_sites=ORDER, image_sites=[])
    assert (merged.cup, merged.field_sources.get("cup")) == expected
