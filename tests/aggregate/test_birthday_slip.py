"""各站生日只错开一天: 弱页面计票、占位日期的前后一天、按来源组数定是哪一天."""

from fractions import Fraction

import pytest

from amane.aggregate.actor_identity import (
    DEFAULT_BIRTHDAY_TIERS,
    FilmRefs,
    LibraryValue,
    resolve_site_results,
    source_group,
)
from amane.aggregate.birthday_precision import PlaceholderTable
from amane.aggregate.birthday_slip import (
    agreeing_sites,
    better_day,
    days_apart,
    outnumbering_sites,
    pooled_days,
    shifted_birthday,
    slipped_placeholders,
    widest_backed,
)
from amane.crawlers.actor import ActorMetadata

ORDER = ["minnano", "javstash", "stashdb", "avbase", "javdatabase", "sougouwiki"]
PLACEHOLDERS = PlaceholderTable({"minnano": frozenset({"11-30"}), "javdatabase": frozenset({"11-30"})})


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("1992-12-31", "1993-01-01", 1),
        ("1992-12-20", "1992-12-20", 0),
        ("1992-00-00", "1992-12-20", None),
        ("1992", "1992-12-20", None),
        (None, "1992-12-20", None),
        ("", "", None),
    ],
)
def test_days_apart(a: str | None, b: str | None, expected: int | None) -> None:
    assert days_apart(a, b) == expected


@pytest.mark.parametrize(
    ("birthdays", "expected"),
    [
        pytest.param({"a": "1992-12-20", "b": "1992-12-21"}, {"b"}, id="差一天"),
        pytest.param({"a": "1992-12-20", "b": "1992-12-22"}, set(), id="差两天"),
        pytest.param({"a": "1992-12-20", "b": "1995-12-20", "c": "1995-12-21"}, {"b"}, id="只差年份"),
        pytest.param({"a": "1992-11-30", "b": "1995-11-30", "c": "1992-11-30"}, {"c"}, id="占位的月日不同年份不算"),
        pytest.param({"a": "1992-11-30", "d": "1991-02-07", "c": "1992-11-30"}, {"c"}, id="只有一个来源组写了确切日期"),
        pytest.param(
            {"a": "1992-11-30", "d": "1991-02-07", "e": "1991-02-07", "c": "1992-11-30", "b": "1991-02-07"},
            {"b"},
            id="两个来源组写同一个确切日期时占位的不算",
        ),
        pytest.param(
            {"d": "1991-12-01", "e": "1991-12-01", "b": "1991-11-30", "c": "1992-11-30"},
            {"b"},
            id="占位恰是那个确切日期的前一天",
        ),
        pytest.param({"a": None, "b": "1992-12-22", "c": "1992-12-22"}, set(), id="弱页面之间一致不算"),
        pytest.param({"a": "1992-00-00", "b": "1992-00-00", "c": "1995-00-00"}, set(), id="只有年份看不出是哪一天"),
    ],
)
def test_agreeing_sites(birthdays: dict[str, str | None], expected: set[str]) -> None:
    assert agreeing_sites({"b", "c"}, birthdays, lambda _site, day: day.endswith("11-30"), source_group) == expected


@pytest.mark.parametrize(
    ("birthdays", "expected"),
    [
        pytest.param({"javstash": "1990-11-29"}, {"javstash": ("1990-11-29", "1990-00-00")}, id="占位日期的前一天"),
        pytest.param({"av_league": "1990-11-30"}, {}, id="同一天但这个站不拿它当占位"),
        pytest.param({"javstash": "1990-12-01"}, {}, id="占位日期的后一天: 只会早不会晚"),
        pytest.param({"javstash": "1990-11-29", "avbase": "1990-11-29"}, {}, id="写前一天的来源组更多"),
        pytest.param({"javstash": "1991-11-29"}, {}, id="另一年"),
        pytest.param({"javstash": "1990-11-28"}, {}, id="差两天"),
        pytest.param({"javstash": None}, {}, id="没有生日"),
    ],
)
def test_slipped_placeholders(birthdays: dict[str, str | None], expected: dict[str, tuple[str, str]]) -> None:
    demoted = {"minnano": ("1990-11-30", "1990-00-00"), "sougouwiki": ("1990-11-30", "1990-00-00")}
    given = {"minnano": "1990-11-30", "sougouwiki": "1990-11-30", **birthdays}
    assert slipped_placeholders(given, demoted, source_group) == expected


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        pytest.param({"1990-01-18": ["javstash"], "1990-01-19": ["minnano", "avbase"]}, "1990-01-19", id="来源组更多"),
        pytest.param(
            {"1990-01-18": ["javstash"], "1990-01-19": ["minnano", "sougouwiki"]}, "1990-01-19", id="组数相同看站数"
        ),
        pytest.param({"1990-01-18": ["javstash"], "1990-01-19": ["avbase"]}, "1990-01-19", id="站数相同看作品核对通过"),
        pytest.param({"1990-01-18": ["javstash"], "1990-01-19": ["stashdb"]}, "1990-01-18", id="都相同保留原来的"),
        pytest.param({"1990-01-18": ["javstash"], "1990-01-20": ["minnano", "avbase"]}, "1990-01-18", id="差两天不比"),
        pytest.param({"1990-01-18": ["javstash"], "1990-01-17": ["minnano", "avbase"]}, "1990-01-18", id="前一天不比"),
        pytest.param(
            {"1990-01-18": ["minnano", "javstash"], "1990-01-19": ["avbase", "javdatabase", "sougouwiki"]},
            "1990-01-18",
            id="同组以原站写的为准: 抄录站多也不算票",
        ),
        pytest.param(
            {"1990-01-18": ["javdatabase"], "1990-01-19": ["avwiki_perfect"]}, "1990-01-19", id="早的只有常早一天的站"
        ),
        pytest.param(
            {"1990-01-18": ["javstash", "stashdb"], "1990-01-19": ["minnano", "javdatabase"]},
            "1990-01-19",
            id="两边都有常早一天的站",
        ),
        pytest.param(  # (fork, Q538) xslist 进计票前已先挪过一天 (``shifted_birthday``), 这里不再挪第二次
            {"1990-01-18": ["xslist"], "1990-01-19": ["wikipedia"]}, "1990-01-18", id="xslist已先挪过"
        ),
        pytest.param({}, "1990-01-18", id="没有站给出"),
        pytest.param({"1990-00-00": ["minnano", "avbase"]}, "1990-01-18", id="不完整的日期不算"),
    ],
)
def test_better_day(given: dict[str, list[str]], expected: str) -> None:
    assert better_day("1990-01-18", given, source_group, {"avbase"}) == expected


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        pytest.param(
            {"1990-01-18": ["minnano"], "1995-05-05": ["javstash", "stashdb"]}, {"1995-05-05"}, id="来源组更多"
        ),
        pytest.param(
            {"1990-01-18": ["minnano"], "1995-05-05": ["javstash"]}, {"1990-01-18", "1995-05-05"}, id="一样多"
        ),
        pytest.param(
            {"1990-01-18": ["minnano"], "1995-05-05": ["javstash"], "1995-05-06": ["avbase"]},
            {"1995-05-05"},
            id="只差一天的算在一起",
        ),
        pytest.param(
            {"1990-00-00": ["minnano"], "1995-00-00": ["javstash", "avbase"], "1995-05-05": []},
            {"1995-00-00"},
            id="只有年份的按相同算",
        ),
        pytest.param(
            {"1975-03-03": ["minnano"], "1978-03-03": ["avbase"], "1977-05-30": ["javstash"]},
            {"1975-03-03"},
            id="只差年份的也算支持",
        ),
        pytest.param(
            {"1991-10-10": ["minnano", "avbase"], "1994-10-10": ["javstash"]},
            {"1991-10-10"},
            id="月日一样时看同一年的",
        ),
        pytest.param(
            {"1997-06-09": ["minnano", "avbase", "av_league"], "1996-06-09": ["javstash"], "1996-06-08": ["stashdb"]},
            {"1997-06-09"},
            id="只差年份又错开一天: 两边都算支持",
        ),
    ],
)
def test_widest_backed(given: dict[str, list[str]], expected: set[str]) -> None:
    values = [value for value, sites in given.items() if {"minnano", "javstash"} & set(sites)]
    assert widest_backed(values, given, source_group) == expected


@pytest.mark.parametrize(
    ("birthdays", "library", "expected"),
    [
        pytest.param(
            {"javstash": "1990-01-18", "avbase": "1990-01-19", "sougouwiki": "1990-01-19"},
            None,
            ("1990-01-19", "avbase", 2, ""),
            id="档次高的站自己错开一天: 按来源组数",
        ),
        pytest.param(
            {"javstash": "1990-03-18", "avbase": "1990-01-19", "sougouwiki": "1990-01-19"},
            None,
            ("1990-03-18", "javstash", 1, ""),
            id="不是错开一天: 照旧先比档次",
        ),
        pytest.param(
            {"prestige": "1990-01-18", "avbase": "1990-01-19", "sougouwiki": "1990-01-19"},
            None,
            ("1990-01-18", "prestige", 1, ""),
            id="官方档给的日期不改",
        ),
        pytest.param(
            {"javstash": "1990-11-29", "minnano": "1990-11-30", "javdatabase": "1990-11-30"},
            None,
            ("1990-00-00", "minnano", 2, ""),
            id="占位日期的前一天也只算年份",
        ),
        pytest.param(
            {"minnano": "1990-12-01", "avbase": "1990-12-01", "javdatabase": "1990-11-30"},
            None,
            ("1990-12-01", "minnano", 1, ""),
            id="占位日期的后一天是确切日期",
        ),
        pytest.param(
            {"avbase": "1990-01-19", "sougouwiki": "1990-01-19"},
            LibraryValue("1990-01-18", "javstash"),
            ("1990-01-19", "avbase", 2, ""),
            id="库内值差一天: 来源组数多的照旧胜出",
        ),
        pytest.param(
            {"minnano": "1990-01-19", "javstash": "1993-05-05", "stashdb": "1993-05-05"},
            None,
            ("1990-01-19", "minnano", 1, "priority"),
            id="同档打平: 按资料来源顺序",
        ),
    ],
)
def test_vote_settles_on_the_day_most_groups_give(
    birthdays: dict[str, str], library: LibraryValue | None, expected: tuple[str, str, int, str]
) -> None:
    """各站页面都按作品核对通过 (番号重合)."""
    films = ["AAA-001", "AAA-002"]
    results = {site: ActorMetadata(name="つぼみ", birthday=day, film_numbers=films) for site, day in birthdays.items()}
    vote = resolve_site_results(
        results,
        FilmRefs(numbers=frozenset({"aaa001", "aaa002"})),
        display_name="つぼみ",
        order=["prestige", *ORDER],
        library={"birthday": library} if library else None,
        tiers=DEFAULT_BIRTHDAY_TIERS,
        placeholders=PLACEHOLDERS,
    ).votes["birthday"]
    assert (vote.winner, vote.winner_site, vote.groups, vote.tiebreak) == expected


@pytest.mark.parametrize(
    ("confirmed", "expected"),
    [
        pytest.param(
            {"avwiki_perfect": "1994-12-05", "javdatabase": "1994-08-04", "avbase": "1994-08-04"},
            ("1994-08-04", "backing"),
            id="不按来源顺序取 minnano",
        ),
        pytest.param(
            {"avwiki_perfect": "1994-12-05", "javdatabase": "1994-08-04", "avbase": "1994-12-05"},
            ("1994-12-05", "backing"),
            id="页面主名对得上的一方支持少, 不取",
        ),
    ],
)
def test_tie_between_weak_pages_follows_the_confirmed_pages(
    confirmed: dict[str, str], expected: tuple[str, str]
) -> None:
    """minnano 与 javstash 只凭名字采用, 生日各与一个核对通过的页面相同; 只有 javstash 的页面主名是展示名. 打平时取核对通过的来源组更多的."""
    films = ["AAA-001", "AAA-002"]
    results = {
        **{
            site: ActorMetadata(name="つぼみ", aliases=["花野みお"], birthday=day, film_numbers=films)
            for site, day in confirmed.items()
        },
        "minnano": ActorMetadata(name="花野みお", aliases=["つぼみ"], birthday="1994-12-05"),
        "javstash": ActorMetadata(name="つぼみ", birthday="1994-08-04"),
    }
    vote = resolve_site_results(
        results,
        FilmRefs(numbers=frozenset({"aaa001", "aaa002"})),
        display_name="つぼみ",
        order=[*ORDER, "avwiki_perfect"],
        tiers=DEFAULT_BIRTHDAY_TIERS,
    ).votes["birthday"]
    assert (vote.winner, vote.tiebreak) == expected
    assert "作品核对通过的来源支持更多" in vote.tie_reason


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        pytest.param({"2001-04-25": 1, "2000-08-25": 1, "2000-08-24": 1}, {"2000-08-25", "2000-08-24"}, id="错开一天"),
        pytest.param(
            {"2001-04-25": 1, "2000-08-25": 1, "2000-08-23": 1},
            {"2001-04-25", "2000-08-25", "2000-08-23"},
            id="差两天是两个日期",
        ),
        pytest.param(
            {"2001-04-25": 1, "2000-08-25": 1, "2000-08-24": 0},
            {"2001-04-25", "2000-08-25", "2000-08-24"},
            id="没计票的一天不加票",
        ),
        pytest.param({"2001-04-25": 3, "2000-08-25": 1, "2000-08-24": 1}, {"2001-04-25"}, id="多数写同一天"),
        pytest.param({"1992-00-00": 1, "1992-12-20": 1}, {"1992-00-00", "1992-12-20"}, id="只有年份看不出是哪一天"),
        pytest.param({"1992-12-20": 1}, {"1992-12-20"}, id="只有一个日期"),
    ],
)
def test_pooled_days(days: dict[str, int], expected: set[str]) -> None:
    values = list(days)
    assert {values[i] for i in pooled_days(values, [(Fraction(n),) for n in days.values()])} == expected


@pytest.mark.parametrize(
    ("birthdays", "expected"),
    [
        pytest.param(
            {"av_league": "2001-04-25", "avbase": "2000-08-25", "minnano": "2000-08-25", "javstash": "2000-08-24"},
            "2000-08-25",
            id="同档两家错开一天: 二比一",
        ),
        pytest.param(
            {"av_league": "2001-04-25", "avbase": "2000-08-25", "minnano": "2000-08-25"},
            "2001-04-25",
            id="同档一比一: 作品核对通过的一方",
        ),
        pytest.param(
            {
                "av_league": "2001-04-25",
                "avbase": "2000-08-25",
                "javdb": "2000-08-25",
                "stashdb": "2000-08-25",
            },
            "2001-04-25",
            id="低档再多也不压高档",
        ),
    ],
)
def test_same_birthday_a_day_apart_is_one_ballot_box(birthdays: dict[str, str], expected: str) -> None:
    """minnano 与 javstash 只凭名字采用, 生日和核对通过的 avbase 相同 (或早一天): 两票合起来压过另一家同档的."""
    films = ["AAA-001", "AAA-002"]
    results = {
        site: ActorMetadata(name="つぼみ", birthday=day, film_numbers=[] if site in {"minnano", "javstash"} else films)
        for site, day in birthdays.items()
    }
    vote = resolve_site_results(
        results,
        FilmRefs(numbers=frozenset({"aaa001", "aaa002"})),
        display_name="つぼみ",
        order=[*ORDER, "av_league", "javdb"],
        tiers=DEFAULT_BIRTHDAY_TIERS,
    ).votes["birthday"]
    assert vote.winner == expected


@pytest.mark.parametrize(
    ("birthdays", "expected"),
    [
        pytest.param({"minnano": "1997-07-07", "javstash": "1997-07-06"}, "1997-07-07", id="两家错开一天: 两个来源"),
        pytest.param({"minnano": "1997-07-07"}, None, id="只有一家: 转人工审"),
        pytest.param({"minnano": "1997-07-07", "javstash": "1997-07-05"}, None, id="差两天是两个日期"),
    ],
)
def test_a_day_apart_counts_as_a_second_source_against_the_stored_value(
    birthdays: dict[str, str], expected: str | None
) -> None:
    """新值与库里没核对过的旧值差一年以上时要两个来源: 写早一天的那家也算."""
    films = ["AAA-001", "AAA-002"]
    results = {site: ActorMetadata(name="つぼみ", birthday=day, film_numbers=films) for site, day in birthdays.items()}
    vote = resolve_site_results(
        results,
        FilmRefs(numbers=frozenset({"aaa001", "aaa002"})),
        display_name="つぼみ",
        order=ORDER,
        stored={"birthday": LibraryValue("1996-07-07", "av_league")},
        tiers=DEFAULT_BIRTHDAY_TIERS,
    ).votes["birthday"]
    assert (vote.winner, vote.single_source) == (expected, expected is None)


_THREE = {"minnano": "1999-10-06", "javstash": "1997-10-05", "wikipedia": "1998-10-06"}


@pytest.mark.parametrize(
    ("birthdays", "direct", "expected"),
    [
        pytest.param({**_THREE, "avbase": "2001-09-30"}, set(), set(_THREE), id="几个来源组同月日"),
        pytest.param({**_THREE, "avbase": "2001-09-30"}, {"avbase"}, set(), id="核对通过的页面直接对上她的片"),
        pytest.param(
            {**_THREE, "avbase": "2001-09-30", "javdb": "2001-09-30"}, {"javdb"}, set(), id="有一家是直接对上的"
        ),
        pytest.param(
            {**_THREE, "avbase": "2001-09-30", "javdb": None}, {"javdb"}, set(_THREE), id="直接对上的没写生日"
        ),
        pytest.param(
            {"wikipedia": "1998-10-06", "wikidata": "1998-10-06", "avbase": "2001-09-30"},
            set(),
            set(),
            id="同一来源组的只算一家",
        ),
        pytest.param(
            {**_THREE, "wikipedia": "1998-10-08", "avbase": "2001-09-30"},
            set(),
            {"minnano", "javstash"},
            id="月日不同的那家不算",
        ),
        pytest.param(
            {"minnano": "1999-10-06", "javstash": "1999-10-04", "avbase": "2001-09-30"}, set(), set(), id="差两天"
        ),
        pytest.param(
            {"minnano": "1999-11-30", "javstash": "1997-11-30", "wikipedia": "1998-11-30", "avbase": "2001-09-30"},
            set(),
            set(),
            id="占位的不算",
        ),
        pytest.param({**_THREE, "avbase": None}, set(), set(_THREE), id="转一手的没写生日"),
        pytest.param(
            {"minnano": "1998-10-06", "wikipedia": "1998-10-06", "javdb": "1998-11-30"},
            {"javdb"},
            {"minnano", "wikipedia"},
            id="直接对上的只知道年份, 年份相同",
        ),
        pytest.param(
            {"minnano": "1998-10-06", "wikipedia": "1998-10-06", "javdb": "1996-11-30"},
            {"javdb"},
            set(),
            id="直接对上的只知道年份, 年份不同",
        ),
    ],
)
def test_outnumbering_sites(birthdays: dict[str, str | None], direct: set[str], expected: set[str]) -> None:
    weak = birthdays.keys() - {"avbase", "javdb"}
    placeholder = lambda _site, day: day.endswith("11-30")  # noqa: E731
    assert outnumbering_sites(weak, birthdays, direct, placeholder, source_group) == expected


@pytest.mark.parametrize(
    ("own_film", "name", "others", "expected"),
    [
        pytest.param(False, "山田花子", {}, "1999-10-06", id="avbase 只与别的页面作品重合"),
        pytest.param(True, "山田花子", {}, "2001-09-30", id="avbase 直接对上她的片"),
        pytest.param(False, "山田華子", {}, "2001-09-30", id="弱页面的主名不是展示名"),
        pytest.param(
            False,
            "山田花子",
            {"stashdb": ActorMetadata(name="Hanako Yamada", aliases=["山田花子"], birthday="1997-10-05")},
            "1999-10-06",
            id="另有一页主名是罗马字",
        ),
        pytest.param(
            False,
            "山田花子",
            {"javdb": ActorMetadata(name="山田花子", birthday="2001-09-30")},
            "1999-10-06",
            id="另有一页只凭名字、日期同 avbase",
        ),
        pytest.param(
            False,
            "山田花子",
            {"av_league": ActorMetadata(name="山田花子", birthday="2001-09-30")},
            "2001-09-30",
            id="同档打平, 看核对通过的页面",
        ),
    ],
)
def test_relayed_page_does_not_settle_the_birthday_alone(
    own_film: bool, name: str, others: dict[str, ActorMetadata], expected: str
) -> None:
    """avbase 的作品表和她库里的片一部都不重合, 只和 sougouwiki 重合: 它的生日压不过三家以她为主名的页面."""
    films = ["AAA-001", "BBB-001", "BBB-002", "BBB-003"]
    results = {
        "sougouwiki": ActorMetadata(name="山田花子", film_numbers=films),
        "avbase": ActorMetadata(
            name="山田花子", birthday="2001-09-30", film_numbers=films if own_film else [*films[1:], "CCC-001"]
        ),
        **{site: ActorMetadata(name=name, aliases=["山田花子"], birthday=day) for site, day in _THREE.items()},
        **others,
    }
    vote = resolve_site_results(
        results,
        FilmRefs(numbers=frozenset({"aaa001"})),
        display_name="山田花子",
        order=[*ORDER, "wikipedia", "av_league", "javdb"],
        tiers=DEFAULT_BIRTHDAY_TIERS,
    ).votes["birthday"]
    assert vote.winner == expected


@pytest.mark.parametrize(
    ("site", "value", "expected"),
    [
        ("xslist", "1990-01-18", "1990-01-19"),
        ("xslist", "1990-12-31", "1991-01-01"),
        ("xslist", "1990-00-00", "1990-00-00"),
        ("xslist", None, None),
        ("javstash", "1990-01-18", "1990-01-18"),
    ],
)
def test_q538_shifted_birthday(site: str, value: str | None, expected: str | None) -> None:
    assert shifted_birthday(site, value) == expected
