"""系列清单作品种类的规则判定 (纯函数): 合集 / 分割版 / 重发 / 版本; 规则定不下的进 cases."""

import pytest

from amane.crawlers.series_kinds import KindEntry, classify_kinds, normalize_title
from amane.db.models import SeriesWorkKind

BEST = (6003,)
LONG = (6012,)
SERIES = "モニタリングAV"
TAIL_A = "まったく違う展開のストーリーがここから始まる前編の物語で見どころが満載です" * 2
TAIL_B = "別の女優が登場する後編は舞台も変わり新しい仲間との出会いが描かれていきます" * 2
TAIL_C = "さらに続く第三話ではこれまでの伏線が回収されて意外な結末へと向かっていきます" * 2
LONG_TITLE = "終電を逃した素人大学生限定 男女の友達同士が深夜のネットカフェで朝までハメ撮りSEXに挑戦！激イキ連続絶頂！"


def _e(number: str, title: str | None, release: str | None = "2020-01-01", *, runtime: int | None = None, cats=()):
    return KindEntry(number, None, title, release, runtime, tuple(cats))


@pytest.mark.parametrize(
    ("title", "series", "expected"),
    [
        pytest.param(None, "", "", id="no-title"),
        pytest.param("モニタリングAV 終電を逃した！", "モニタリングAV", "終電を逃した", id="series-prefix-and-punct"),
        pytest.param("【FANZA限定】ＡＢＣ　ｄｅｆ（BOD）", "", "abcdef", id="brackets-fullwidth"),
        pytest.param("【AIリマスター版】女教師", "", "女教師", id="remaster-noise"),
        pytest.param("他のモニタリングAV 内容", "モニタリングAV", "他のモニタリングav内容", id="prefix-only-at-start"),
    ],
)
def test_normalize_title(title: str | None, series: str, expected: str) -> None:
    assert normalize_title(title, series) == expected


@pytest.mark.parametrize(
    ("title", "cats", "runtime", "kind", "asked"),
    [
        pytest.param("2枚組10時間ベスト", BEST, None, SeriesWorkKind.COMPILATION, False, id="tag-keyword"),
        pytest.param("普通の作品名です", BEST, 300, SeriesWorkKind.COMPILATION, False, id="tag-runtime"),
        pytest.param("普通の作品名です", BEST + LONG, None, SeriesWorkKind.COMPILATION, False, id="tag-long-category"),
        pytest.param("2枚組10時間ベスト", (), 600, SeriesWorkKind.COMPILATION, False, id="keyword-runtime-no-tag"),
        pytest.param("2枚組10時間ベスト", (), 120, None, True, id="keyword-only-asks-llm"),
        pytest.param("普通の作品名です", BEST, 120, None, True, id="tag-only-asks-llm"),
        pytest.param(
            "【AIリマスター版】ベスト",
            BEST + LONG,
            300,
            SeriesWorkKind.REISSUE,
            False,
            id="remaster-is-reissue-not-compilation",
        ),
        pytest.param("完全ノーカット版 総集編", BEST, 300, None, False, id="uncut-is-not-compilation"),
        pytest.param("天皇杯ベスト32 激闘の記録", (), 120, None, False, id="best32-is-not-a-keyword"),
        pytest.param("24時間種付けOK 特別企画", (), 120, None, False, id="24-hours-is-not-a-keyword"),
        pytest.param("普通の作品名です", (), 120, None, False, id="plain"),
        pytest.param("ベストセラー作家の秘密", (), 120, None, False, id="katakana-follows-best"),
        # 英文 Best 不分大小写; 是单词的一部分 (Bestseller) 不算.
        pytest.param(
            "作品名 Complete Memorial Best 24人480分",
            LONG,
            479,
            SeriesWorkKind.COMPILATION,
            False,
            id="mixed-case-best",
        ),
        pytest.param(
            "Plan Best Of Collection 8 Hours Vol.01", (), 474, SeriesWorkKind.COMPILATION, False, id="english-best-of"
        ),
        pytest.param("My Best Friend Story", (), 110, None, True, id="english-best-short-asks-llm"),
        pytest.param("Bestseller Story", (), 300, None, False, id="best-inside-word"),
    ],
)
def test_compilation_rules(title: str, cats: tuple[int, ...], runtime: int | None, kind, asked: bool) -> None:
    out = classify_kinds([_e("AAA-001", title, runtime=runtime, cats=cats)], "")
    verdict = out.verdicts.get("AAA-001")
    assert (verdict.kind if verdict else None) == kind
    assert ("AAA-001" in out.cases) is asked


def test_split_finds_original_by_shared_title_start() -> None:
    """连号、标题开头相同、更早发售且更长的原片 -> 分割版, 原片番号记在 of."""
    rows = [
        _e("ORG-098", f"{SERIES} {LONG_TITLE}合計58回！", "2017-03-19", runtime=120),
        _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=40),
        _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=41),
        _e("SPL-4603", f"{LONG_TITLE} あすか", "2026-11-20", runtime=42),
        _e("OTH-001", "全然違う作品のタイトルです。長めに書く", "2018-01-01", runtime=100),
    ]
    out = classify_kinds(rows, SERIES)
    assert {n: (v.kind, v.of) for n, v in out.verdicts.items()} == dict.fromkeys(
        ("SPL-4601", "SPL-4602", "SPL-4603"), (SeriesWorkKind.SPLIT, "ORG-098")
    )
    assert not out.cases


def test_split_at_exactly_seventy_percent_is_split() -> None:
    rows = [
        _e("ORG-098", f"{LONG_TITLE}合計58回", "2017-03-19", runtime=100),
        _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=70),
        _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=30),
    ]
    out = classify_kinds(rows, "")
    assert {n for n, v in out.verdicts.items() if v.kind is SeriesWorkKind.SPLIT} == {"SPL-4601", "SPL-4602"}


@pytest.mark.parametrize(
    ("rows", "case_numbers"),
    [
        pytest.param(
            [
                _e("ORG-098", f"{LONG_TITLE}合計58回", "2017-03-19", runtime=120),
                _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=130),
                _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=125),
            ],
            {"SPL-4601", "SPL-4602"},
            id="not-shorter-than-original",
        ),
        pytest.param(
            [
                _e("ORG-098", f"{LONG_TITLE}合計58回", "2017-03-19", runtime=None),
                _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=40),
                _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=40),
            ],
            {"SPL-4601", "SPL-4602"},
            id="original-runtime-unknown-goes-to-llm",
        ),
        pytest.param(
            [
                _e("ORG-098", f"{LONG_TITLE}合計58回", "2017-03-19", runtime=120),
                _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=None),
                _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=40),
            ],
            {"SPL-4601", "SPL-4602"},
            id="one-part-runtime-unknown-goes-to-llm",
        ),
        pytest.param(
            [
                _e("ORG-098", f"{LONG_TITLE}合計58回", "2017-03-19", runtime=120),
                _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=115),
                _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=118),
            ],
            {"SPL-4601", "SPL-4602"},
            id="sequel-only-a-few-minutes-shorter",
        ),
        pytest.param(
            [
                _e("ORG-098", f"{LONG_TITLE}合計58回", "2017-03-19", runtime=120),
                _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=85),
                _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=40),
            ],
            {"SPL-4601", "SPL-4602"},
            id="one-part-above-seventy-percent",
        ),
        pytest.param(
            [_e("SPL-4601", f"{LONG_TITLE} みはる"), _e("SPL-4602", f"{LONG_TITLE} みゆき")],
            {"SPL-4601", "SPL-4602"},
            id="no-original-in-catalog",
        ),
        pytest.param(
            [
                _e("ORG-098", f"{LONG_TITLE}合計58回", "2017-03-19", runtime=120),
                _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=40),
                _e("SPL-4603", f"{LONG_TITLE} あすか", "2026-11-20", runtime=40),
            ],
            set(),
            id="numbers-not-consecutive",
        ),
        pytest.param(
            [
                _e("ORG-098", f"{LONG_TITLE}合計58回", "2026-12-01", runtime=120),
                _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=40),
                _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=40),
            ],
            {"SPL-4601", "SPL-4602"},
            id="original-must-be-earlier",
        ),
        pytest.param(
            [
                _e("ORG-001", "短い題名です", "2017-01-01"),
                _e("SPL-001", "短い題名です", "2018-01-01"),
                _e("SPL-002", "短い題名です", "2018-01-01"),
            ],
            {"SPL-001", "SPL-002"},
            id="short-titles-are-not-compared-loosely",
        ),
        pytest.param(
            [
                _e("ORG-098", f"{LONG_TITLE}1 {TAIL_A}", "2017-03-19", runtime=120),
                _e("SPL-4601", f"{LONG_TITLE}2 {TAIL_B}", "2026-11-20", runtime=40),
                _e("SPL-4602", f"{LONG_TITLE}3 {TAIL_C}", "2026-11-20", runtime=40),
            ],
            None,
            id="sequels-diverge-at-the-number",
        ),
    ],
)
def test_split_needs_all_conditions(rows: list[KindEntry], case_numbers: set[str] | None) -> None:
    out = classify_kinds(rows, "")
    assert not any(v.kind is SeriesWorkKind.SPLIT for v in out.verdicts.values())
    if case_numbers is not None:
        assert {n for n in out.cases if n.startswith("SPL")} == case_numbers


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param(
            [_e("ABC-001", "作品名の例です。これは長い"), _e("TKABC-001", "【FANZA限定】作品名の例です。これは長い")],
            {"TKABC-001": "ABC-001"},
            id="tk-prefix-existing-rule",
        ),
        pytest.param(
            [_e("ABC-002", "作品名の例です。これは長い"), _e("RABC-002", "作品名の例です。これは長い")],
            {"RABC-002": "ABC-002"},
            id="r-prefix-same-title",
        ),
        pytest.param(
            [_e("ABC-003", "作品名の例です。これは長い"), _e("RABC-003", "全く別のタイトルが付いた作品です")],
            {},
            id="r-prefix-different-title-is-independent",
        ),
        pytest.param(
            [_e("ABC-004", "作品名の例です。これは長い"), _e("ABC-004RE", "作品名の例です。これは長い")],
            {"ABC-004RE": "ABC-004"},
            id="re-suffix",
        ),
        pytest.param([_e("RABC-005", "作品名の例です。これは長い")], {}, id="no-base-in-catalog"),
        pytest.param(
            [
                _e("SHKD-612", "作品名の例です。これは長い", "2015-10-24"),
                _e("SHK-612", "作品名の例です。これは長い", "2015-11-24"),
            ],
            {"SHK-612": "SHKD-612"},
            id="d-label-later-one-is-the-edition",
        ),
        pytest.param(
            [
                _e("SHK-613", "作品名の例です。これは長い", "2015-10-24"),
                _e("SHKD-613", "作品名の例です。これは長い", "2015-11-24"),
            ],
            {"SHKD-613": "SHK-613"},
            id="d-label-direction-follows-release",
        ),
        pytest.param(
            [
                _e("SHK-614", "作品名の例です。これは長い", "2015-10-24"),
                _e("SHKD-614", "全く別のタイトルが付いた作品です", "2015-11-24"),
                _e("SHKD-615", "作品名の例です。これは長い", "2015-11-24"),
            ],
            {},
            id="d-label-needs-same-digits-and-title",
        ),
        pytest.param(
            [_e("ABC-006", "作品名の例です。これは長い"), _e("ABC-006BOD", "作品名の例です。これは長い （BOD）")],
            {"ABC-006BOD": "ABC-006"},
            id="bod-existing-rule",
        ),
    ],
)
def test_edition_rules(rows: list[KindEntry], expected: dict[str, str]) -> None:
    out = classify_kinds(rows, "")
    assert {n: v.of for n, v in out.verdicts.items() if v.kind is SeriesWorkKind.EDITION} == expected


def test_reissue_by_title_needs_remaster_and_an_earlier_same_title() -> None:
    rows = [
        _e("OLD-001", "女教師 中出し20連発 立花里子", "2012-01-01"),
        _e("NEW-001", "【AIリマスター】女教師 中出し20連発 立花里子", "2025-01-01"),
        _e("NEW-002", "【AIリマスター】誰とも重ならない作品名です", "2025-01-01"),
        _e("DUP-001", "女教師 中出し20連発 立花里子", "2024-01-01"),
    ]
    out = classify_kinds(rows, "")
    # AI リマスター 的标题没有同标题原片也算重发 (原片番号未知); 没有标记的同标题作品 (DUP-001) 只能交大模型.
    assert {n: (v.kind, v.of) for n, v in out.verdicts.items()} == {
        "NEW-001": (SeriesWorkKind.REISSUE, "OLD-001"),
        "NEW-002": (SeriesWorkKind.REISSUE, None),
    }
    # 同标题但不是 AI 重制: 规则定不下, 问大模型 (带上疑似原片).
    assert out.cases["DUP-001"].origin == "OLD-001"
    assert "NEW-002" not in out.cases


REPUBLISHED = "夫の部下たちに朝昼晩と何度も中出しされた妻 夫婦人質事件"


def _a(number: str, release: str, actors: tuple[str, ...] = (), runtime: int | None = None, title: str = REPUBLISHED):
    return KindEntry(number, None, title, release, runtime, (), actors)


@pytest.mark.parametrize(
    ("later", "earlier", "kind"),
    [
        # 换厂牌 / 番号再发同一部片: 标题相同, 出演者有交集 (写法差全角空格也算) 或片长几乎相同
        (_a("NEW-001", "2020-12-01", ("みひな",)), _a("OLD-001", "2020-11-01", ("みひな",)), SeriesWorkKind.REISSUE),
        (
            _a("NEW-001", "2020-12-01", ("みひな 　",)),
            _a("OLD-001", "2020-11-01", ("みひな",)),
            SeriesWorkKind.REISSUE,
        ),
        (_a("NEW-002", "2021-01-01", runtime=118), _a("OLD-002", "2020-01-01", runtime=120), SeriesWorkKind.REISSUE),
        (_a("NEW-003", "2021-01-01", runtime=230), _a("OLD-003", "2020-01-01", runtime=219), SeriesWorkKind.REISSUE),
        # 没有佐证: 出演者不同、片长差得多、一边不明, 只能交大模型
        (_a("NEW-004", "2021-01-01", ("別人",)), _a("OLD-004", "2020-01-01", ("みひな",)), None),
        (_a("NEW-005", "2021-01-01", runtime=60), _a("OLD-005", "2020-01-01", runtime=120), None),
        (_a("NEW-006", "2021-01-01", runtime=120), _a("OLD-006", "2020-01-01"), None),
        (_a("NEW-007", "2021-01-01", ("",)), _a("OLD-007", "2020-01-01", ("",)), None),
        # 两边都列了出演者却没交集: 【】里换了角色名的续作, 片长再接近也不算
        (_a("NEW-009", "2021-01-01", ("別人",), 135), _a("OLD-009", "2020-01-01", ("みひな",), 131), None),
        # 号码相同、只多特典尾巴: 规则直接定为特典版, 不按同标题当重发
        (
            _a("OLD-010-V", "2021-01-01", runtime=180),
            _a("OLD-010", "2020-01-01", runtime=180),
            SeriesWorkKind.EDITION,
        ),
        # 标题不同 (续作只差编号) 不比
        (
            _a("NEW-008", "2021-01-01", ("みひな",), title=REPUBLISHED + "2"),
            _a("OLD-008", "2020-01-01", ("みひな",)),
            "different",
        ),
    ],
)
def test_same_title_republished_needs_shared_actor_or_runtime(
    later: KindEntry, earlier: KindEntry, kind: SeriesWorkKind | str | None
) -> None:
    out = classify_kinds([later, earlier], "")
    assert earlier.number not in out.verdicts and earlier.number not in out.cases  # 更早的那部是原片
    if kind == "different":
        assert later.number not in out.verdicts and later.number not in out.cases
    elif kind is None:
        assert later.number not in out.verdicts
        assert out.cases[later.number].origin == earlier.number
    else:
        verdict = out.verdicts[later.number]
        assert (verdict.kind, verdict.of) == (kind, earlier.number)
        assert ("换番号再发" if kind is SeriesWorkKind.REISSUE else "特典版") in verdict.reason


def _r(number: str, cid: str, release: str, runtime: int = 120, actors: tuple[str, ...] = ()) -> KindEntry:
    return KindEntry(number, cid, REPUBLISHED, release, runtime, (), actors)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # 厂商把同一部片换个番号出租赁版 (cid 尾带 r): 租赁版晚出、先出都是它算版本, 通常版是正片
        pytest.param(
            [_r("REN-964", "164ren964r", "2020-12-24", 128), _r("SEL-946", "sel00946", "2020-11-23", 129)],
            {"REN-964": "SEL-946"},
            id="rental-later",
        ),
        pytest.param(
            [_r("REN-507", "164ren507r", "2016-03-25", 96), _r("SEL-455", "sel00455", "2016-04-24", 95)],
            {"REN-507": "SEL-455"},
            id="rental-earlier",
        ),
        # 同标题的通常版有几部: 配发售日最近的那部 (同一字母段的两部要有共同出演者才算重发)
        pytest.param(
            [
                _r("REN-100", "1ren100r", "2020-06-01"),
                _r("SEL-001", "sel00001", "2019-01-01", actors=("甲",)),
                _r("SEL-099", "sel00099", "2020-05-01", actors=("甲",)),
            ],
            {"REN-100": "SEL-099", "SEL-099": "SEL-001"},
            id="nearest-release",
        ),
        # 出演者不同: 不是同一部片, 不配对 (交大模型)
        pytest.param(
            [
                _r("REN-200", "1ren200r", "2020-06-01", actors=("甲",)),
                _r("SEL-200", "sel00200", "2020-05-01", actors=("乙",)),
            ],
            {},
            id="different-actors",
        ),
        # 两部都是租赁版: 没有通常版可配, 按先后判重发
        pytest.param(
            [
                _r("REN-310", "1ren310r", "2020-06-01", actors=("甲",)),
                _r("REN-300", "1ren300r", "2020-05-01", actors=("甲",)),
            ],
            {"REN-310": "REN-300"},
            id="both-rental",
        ),
    ],
)
def test_rental_twin_with_another_number_is_an_edition(rows: list[KindEntry], expected: dict[str, str]) -> None:
    out = classify_kinds(rows, "")
    assert {number: verdict.of for number, verdict in out.verdicts.items()} == expected
    for number, verdict in out.verdicts.items():
        rental = number.startswith("REN-") and not expected.get(number, "").startswith("REN-")
        assert verdict.kind is (SeriesWorkKind.EDITION if rental else SeriesWorkKind.REISSUE)
        assert ("租赁版" in verdict.reason) is rental


def test_classification_is_deterministic_and_independent_of_input_order() -> None:
    rows = [
        _e("ORG-098", f"{LONG_TITLE}合計58回", "2017-03-19", runtime=120),
        _e("SPL-4601", f"{LONG_TITLE} みはる", "2026-11-20", runtime=40),
        _e("SPL-4602", f"{LONG_TITLE} みゆき", "2026-11-20", runtime=40),
    ]
    forward = classify_kinds(rows, "")
    backward = classify_kinds(list(reversed(rows)), "")
    assert forward.verdicts == backward.verdicts


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        pytest.param(
            ("SACE-022", "1sace00022ai", "【AIリマスター】作品名の例です。長めの題名"), "SACE-022", id="cid-suffix-ai"
        ),
        pytest.param(
            ("NSPS-334", "nsps00334ai", "【AIリマスター版】作品名の例です。長めの題名"),
            "NSPS-334",
            id="same-number-no-origin",
        ),
        pytest.param(
            ("NAGAE-025", "nagae00025", "【AIリマスター版】作品名の例です。長めの題名"), None, id="title-marker-only"
        ),
        pytest.param(("MAI-001", "mai00001", "作品名の例です。長めの題名の作品"), "-", id="mai-label-is-not-ai"),
        pytest.param(("ABC-123", "abc00123", "ふつうの作品名です、長めの題名の作品"), "-", id="plain"),
    ],
)
def test_ai_remaster_is_reissue_without_origin_in_catalog(entry: tuple[str, str, str], expected: str | None) -> None:
    number, cid, title = entry
    out = classify_kinds([KindEntry(number, cid, title, "2024-01-01", None, ())], "")
    if expected == "-":
        assert number not in out.verdicts
        return
    verdict = out.verdicts[number]
    assert verdict.kind is SeriesWorkKind.REISSUE
    assert verdict.of == (expected if expected != number else None) or (expected == number and verdict.of is None)


def test_ai_remaster_finds_same_title_origin_when_cid_has_no_suffix() -> None:
    rows = [
        _e("AAA-001", "作品名の例です。長めの題名の作品", "2015-01-01"),
        KindEntry("BBB-002", "bbb00002", "【AIリマスター版】作品名の例です。長めの題名の作品", "2024-01-01", None, ()),
    ]
    out = classify_kinds(rows, "")
    assert (out.verdicts["BBB-002"].kind, out.verdicts["BBB-002"].of) == (SeriesWorkKind.REISSUE, "AAA-001")


@pytest.mark.parametrize(
    ("series", "plain", "d_label", "title"),
    [
        # 用户在系列清单里看到的真实形态: 去掉系列名后标题只剩几个字, 规范化标题比不了.
        pytest.param("奴●色のステージ", "RB-910", "RBD-910", "奴●色のステージ40", id="rb-910"),
        pytest.param("マゾに目覚めた女", "RB-919", "RBD-919", "マゾに目覚めた女8 榎本美咲", id="rb-919"),
        pytest.param("", "SSP-113", "SSPD-113", "ＳＳＰ　タイトル", id="whitespace-and-width-normalised"),
    ],
)
def test_d_label_edition_with_short_normalised_title(series: str, plain: str, d_label: str, title: str) -> None:
    rows = [_e(d_label, title, "2018-08-07"), _e(plain, title, "2019-02-24")]
    out = classify_kinds(rows, series)
    assert {n: (v.kind, v.of) for n, v in out.verdicts.items()} == {plain: (SeriesWorkKind.EDITION, d_label)}


def test_d_label_short_title_needs_identical_raw_title_and_no_empty_titles() -> None:
    rows = [_e("RBD-920", "奴●色のステージ41", "2018-08-07"), _e("RB-920", "奴●色のステージ42", "2019-02-24")]
    assert classify_kinds(rows, "奴●色のステージ").verdicts == {}
    # 没有标题的两条不能算同一商品.
    assert classify_kinds([_e("RBD-921", None), _e("RB-921", None, "2019-02-24")], "").verdicts == {}
    assert classify_kinds([_e("RBD-922", ""), _e("RB-922", "", "2019-02-24")], "").verdicts == {}


def test_d_label_mask_symbols_are_normalised() -> None:
    rows = [_e("MIGD-100", "奴●隷", "2018-01-01"), _e("MIG-100", "奴○隷", "2019-01-01")]
    assert list(classify_kinds(rows, "").verdicts) == ["MIG-100"]


@pytest.mark.parametrize(
    ("rows", "number", "origin"),
    [
        # 4K リマスター: 番号多出前缀、同号同标题的作品是原片
        (
            [
                KindEntry("ABW-294", "118abw294", "作品名の例です。長めの題名の作品", "2015-01-01", None, ()),
                KindEntry(
                    "KABW-294", "kabw294", "作品名の例です。長めの題名の作品【4Kリマスター】", "2024-01-01", None, ()
                ),
            ],
            "KABW-294",
            "ABW-294",
        ),
        # 【…アウトレット…】【プレイバック】一类的再版: 清单里更早的同标题作品是原片
        (
            [
                _e("AAA-001", "作品名の例です。長めの題名の作品", "2015-01-01"),
                _e("PBA-002", "【プレイバック】作品名の例です。長めの題名の作品", "2023-01-01"),
            ],
            "PBA-002",
            "AAA-001",
        ),
        # 再版标记但找不到原片: 仍是重发, 原片空着
        ([_e("OUT-001", "【アウトレット】誰とも重ならない作品名です", "2023-01-01")], "OUT-001", None),
    ],
)
def test_marked_reissue_variants(rows: list[KindEntry], number: str, origin: str | None) -> None:
    verdict = classify_kinds(rows, "").verdicts[number]
    assert (verdict.kind, verdict.of) == (SeriesWorkKind.REISSUE, origin)


def test_reissue_marker_inside_unrelated_brackets_is_ignored() -> None:
    """「再販」等词不在【】里时只是标题内容."""
    out = classify_kinds([_e("ABC-001", "再販売の店で出会った女の子の作品名", "2020-01-01")], "")
    assert "ABC-001" not in out.verdicts


STORY = "宣伝部の新人社員が初めての撮影に挑戦する長編ドキュメント"


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param(
            [_e("ABCD-344", STORY, "2026-01-06"), _e("ABCD-344-V", f"【特典版】{STORY}", "2026-01-06")],
            {"ABCD-344-V": "ABCD-344"},
            id="special-same-day",
        ),
        pytest.param(
            [_e("ABCD-344", STORY), _e("ABCD-344EX", "まったく別の片名がついた特典版")],
            {"ABCD-344EX": "ABCD-344"},
            id="special-marker-with-other-title",
        ),
        pytest.param(
            [_e("ABCD-344", STORY), _e("ABCD-344-SP", "まったく別の片名がついた続編の作品")],
            {},
            id="special-suffix-needs-title-or-marker",
        ),
        pytest.param([_e("ABCD-344-V", f"【特典版】{STORY}")], {}, id="special-without-base"),
        pytest.param(
            [_e("STARS-228", STORY), _e("STARSBD-228", f"{STORY}（ブルーレイディスク）", "2020-05-01")],
            {"STARSBD-228": "STARS-228"},
            id="bluray-label",
        ),
        pytest.param(
            [
                _e("ABCD-304", f"【特典版】{STORY}"),
                _e("ABCD-304-V", f"【特典版】{STORY}", "2020-02-01"),
                _e("ABCDBD-304-V", f"【特典版】{STORY}", "2020-02-01"),
            ],
            {"ABCD-304-V": "ABCD-304", "ABCDBD-304-V": "ABCD-304"},
            id="bluray-of-special-points-at-plain-number",
        ),
        pytest.param([_e("STARS-228", STORY), _e("STARSBD-229", STORY)], {}, id="bluray-label-needs-same-number"),
        pytest.param(
            [_e("STARS-228", STORY), _e("STARSBD-228", "まったく別の片名がついた作品です")],
            {},
            id="bluray-label-needs-same-title",
        ),
        # 去掉 BD 后字母段只剩一个字母: 不当成蓝光版 (``ABD`` 不是 ``A`` 的蓝光版).
        pytest.param([_e("A-001", STORY), _e("ABD-001", STORY)], {}, id="bluray-label-too-short"),
    ],
)
def test_special_and_bluray_editions(rows: list[KindEntry], expected: dict[str, str]) -> None:
    outcome = classify_kinds(rows)
    editions = {
        number: verdict.of for number, verdict in outcome.verdicts.items() if verdict.kind is SeriesWorkKind.EDITION
    }
    assert editions == expected
    for number in expected:
        assert number not in outcome.cases


PLAN = "新人社員が初めての出張先で取引先の担当者と会議に臨む"
PLOT = "限られた時間の中で資料を作り直し最後の発表まで走り切る長い一日の記録"
CUT = f"{PLAN}！急な予定変更で{PLOT}！"
"""配信柜台改写过的分割版共同标题: 原片标题中间插了一段, 开头对不上原片."""


def _cut(number: str, name: str, release: str = "2026-10-23", runtime: int | None = 40) -> KindEntry:
    return _e(number, f"{CUT} {name}", release, runtime=runtime)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param(
            [
                _e("ORG-091", f"{SERIES} {PLAN}！{PLOT}！合計8組", "2017-03-07", runtime=165),
                _cut("DIG-4401", "みはる"),
                _cut("DIG-4402", "みゆき"),
            ],
            {"DIG-4401": ("split", "ORG-091"), "DIG-4402": ("split", "ORG-091")},
            id="rewritten-title-finds-the-original",
        ),
        pytest.param(
            [
                _e("ORG-091", f"{PLAN}！{PLOT}！前編", "2017-03-07", runtime=165),
                _e("ORG-092", f"{PLAN}！{PLOT}！後編", "2017-04-07", runtime=165),
                _cut("DIG-4401", "みはる"),
                _cut("DIG-4402", "みゆき"),
            ],
            {"DIG-4401": ("case", None), "DIG-4402": ("case", None)},
            id="two-equally-close-originals-are-ambiguous",
        ),
        pytest.param(
            [
                _e("ORG-091", f"{PLAN}！まったく別の場所で起きた出来事を追いかける続編", "2017-03-07", runtime=165),
                _cut("DIG-4401", "みはる"),
                _cut("DIG-4402", "みゆき"),
            ],
            {"DIG-4401": ("case", None), "DIG-4402": ("case", None)},
            id="sharing-only-the-plan-name-is-not-enough",
        ),
        pytest.param(
            [
                _e("ORG-091", f"{PLAN}！{PLOT}！合計8組", "2026-10-23", runtime=165),
                _cut("DIG-4401", "みはる"),
                _cut("DIG-4402", "みゆき"),
            ],
            {"DIG-4401": ("case", "ORG-091"), "DIG-4402": ("case", "ORG-091")},
            id="same-day-original-goes-to-llm-with-a-hint",
        ),
        pytest.param(
            [
                _e("ORG-091", f"{PLAN}！{PLOT}！合計8組", "2017-03-07", runtime=165),
                _cut("DIG-4401", "みはる", runtime=150),
                _cut("DIG-4402", "みゆき", runtime=40),
            ],
            {"DIG-4401": ("case", "ORG-091"), "DIG-4402": ("case", "ORG-091")},
            id="rewritten-but-not-clearly-shorter",
        ),
    ],
)
def test_split_with_rewritten_title(rows: list[KindEntry], expected: dict[str, tuple[str, str | None]]) -> None:
    """标题改写过的分割版: 共同标题的大段出现在唯一一部更早、更长的作品标题里才由规则定."""
    out = classify_kinds(rows, SERIES)
    got = {}
    for number in expected:
        if (verdict := out.verdicts.get(number)) is not None:
            assert verdict.kind is SeriesWorkKind.SPLIT and "改写过" in verdict.reason
            got[number] = ("split", verdict.of)
        elif (case := out.cases.get(number)) is not None:
            got[number] = ("case", case.origin)
    assert got == expected
    if expected["DIG-4401"] == ("case", "ORG-091"):
        assert "ORG-091" in out.cases["DIG-4401"].why  # 给大模型的提示里带上疑似原片


STORIES = (
    "営業部の新人が初めての大口契約を目指して先輩と一緒に地方の工場を回る三日間の記録",
    "料理教室の生徒たちが年末の発表会に向けて新しいメニューを考え試作を重ねる日々の記録",
    "山あいの温泉宿を受け継いだ若い女将が常連客と一緒に古い祭りを復活させる物語の全編",
    "大学の映画サークルが卒業制作の撮影場所を探して海沿いの町を歩き回る夏休みの全記録",
)


def _split_label_rows(with_second_batch: bool) -> list[KindEntry]:
    """SPL 一批批是原片按人切开的分割版; 第 3 批原片不在清单, 第 4 部单独一部."""
    rows = [_e("ORG-001", f"{STORIES[0]}合計8組", "2017-01-01", runtime=200)]
    rows += [_e(f"SPL-10{i}", f"{STORIES[0]} 名{i}", "2026-01-01", runtime=40) for i in range(1, 4)]
    if with_second_batch:
        rows.append(_e("ORG-002", f"{STORIES[1]}合計8組", "2017-02-01", runtime=200))
        rows += [_e(f"SPL-20{i}", f"{STORIES[1]} 名{i}", "2026-02-01", runtime=40) for i in range(1, 4)]
    rows += [_e(f"SPL-30{i}", f"{STORIES[2]} 名{i}", "2026-03-01", runtime=40) for i in range(1, 3)]
    rows.append(_e("ORG-004", f"{STORIES[3]}合計8組", "2017-04-01", runtime=200))
    rows.append(_e("SPL-401", f"{STORIES[3]} 名1", "2026-04-01", runtime=50))
    rows.append(_e("SPL-501", "どの作品とも似ていない単発の題名がここに入ります", "2026-05-01", runtime=50))
    return rows


@pytest.mark.parametrize(
    ("with_second_batch", "expected"),
    [
        # 6/9 部按原片判为分割版: 找不到原片的一批与单独一部 (有原片且明显更短) 也判分割版; 没有原片的单独一部不动.
        (True, {"SPL-301": ("split", None), "SPL-302": ("split", None), "SPL-401": ("split", "ORG-004")}),
        # 只有 3 部: 不到门槛, 照旧交大模型, 单独一部不判.
        (False, {"SPL-301": ("case", None), "SPL-302": ("case", None)}),
    ],
)
def test_split_label_covers_batches_without_original(
    with_second_batch: bool, expected: dict[str, tuple[str, str | None]]
) -> None:
    out = classify_kinds(_split_label_rows(with_second_batch), "")
    got = {}
    for number in ("SPL-301", "SPL-302", "SPL-401", "SPL-501"):
        if (verdict := out.verdicts.get(number)) is not None:
            assert verdict.kind is SeriesWorkKind.SPLIT and verdict.reason.startswith("SPL 在本清单")
            got[number] = ("split", verdict.of)
        elif (case := out.cases.get(number)) is not None:
            got[number] = ("case", case.origin)
    assert got == expected


# --- (fork) 换番号再发: 系列名占了标题大半 ---

_SERIES = "とても長い系列名のシリーズ"


def _same(number: str, release: str, *, actors: tuple[str, ...] = ("甲野花子",), runtime: int = 120, cid=None, tail=""):
    return KindEntry(number, cid, f"{_SERIES}2 甲野花子{tail}", release, runtime, (), actors)


@pytest.mark.parametrize(
    ("other", "kind"),
    [
        pytest.param(_same("BBB-101", "2022-05-18", cid="164bbb101r"), SeriesWorkKind.EDITION, id="rental"),
        pytest.param(
            _same("BBB-101", "2022-05-18", tail="（ブルーレイディスク）"), SeriesWorkKind.EDITION, id="bluray"
        ),
        pytest.param(_same("BBB-101", "2022-05-18"), SeriesWorkKind.REISSUE, id="renumbered"),
        pytest.param(_same("BBB-101", "2022-05-18", runtime=200), None, id="different-runtime"),
        pytest.param(_same("BBB-101", "2022-05-18", actors=("乙野花子",)), None, id="different-actress"),
        pytest.param(_same("BBB-101", "2022-05-18", actors=()), None, id="unknown-cast"),
        pytest.param(_same("BBB-101", "2022-05-18", tail="【後編】"), None, id="second-part"),
        pytest.param(_same("AAA-002", "2022-05-18"), None, id="same-label"),
    ],
)
def test_renumbered_twin(other: KindEntry, kind: SeriesWorkKind | None) -> None:
    out = classify_kinds([_same("AAA-001", "2022-04-09"), other], _SERIES)
    verdict = out.verdicts.get(other.number)
    assert (verdict.kind if verdict else None) == kind
    assert "AAA-001" not in out.verdicts


def test_earlier_rental_still_gives_way_to_the_plain_product() -> None:
    rows = [_same("BBB-101", "2010-01-01", cid="164bbb101r"), _same("AAA-001", "2010-02-01")]
    out = classify_kinds(rows, _SERIES)
    assert out.verdicts["BBB-101"].of == "AAA-001"
    assert "AAA-001" not in out.verdicts


@pytest.mark.parametrize(
    ("title", "actors", "kind", "asked"),
    [
        pytest.param("作品名 BEST8時間", 8, SeriesWorkKind.COMPILATION, False, id="best-hours"),
        pytest.param("人気10作品フルコンプリート", 0, SeriesWorkKind.COMPILATION, False, id="full-complete"),
        pytest.param("作品名 All 45 Titles", 0, SeriesWorkKind.COMPILATION, False, id="all-titles"),
        pytest.param("作品名 BEST8時間", 1, None, True, id="one-actress-asks-llm"),
        pytest.param("中出しコンプリートミッションに挑戦", 0, None, False, id="complete-mission-is-one-film"),
    ],
)
def test_more_compilation_wordings(title: str, actors: int, kind: SeriesWorkKind | None, asked: bool) -> None:
    cast = tuple(f"演者{i}" for i in range(actors))
    out = classify_kinds([KindEntry("AAA-001", None, title, "2020-01-01", 480, (), cast)], "")
    verdict = out.verdicts.get("AAA-001")
    assert (verdict.kind if verdict else None) == kind
    assert ("AAA-001" in out.cases) is asked


def test_uncut_compilation_needs_category_length_and_cast() -> None:
    cast = ("甲", "乙", "丙")
    title = "作品名 総集編ノーカット版"
    out = classify_kinds([KindEntry("AAA-001", None, title, "2020-01-01", 600, tuple(BEST), cast)], "")
    assert out.verdicts["AAA-001"].kind is SeriesWorkKind.COMPILATION


def _f(
    number: str, title: str, runtime: int, actors: int = 0, cats: tuple[int, ...] = (), release: str = "2020-01-01"
) -> KindEntry:
    cast = tuple(f"演者{i}" for i in range(actors))
    return KindEntry(number, None, title, release, runtime, cats, cast)


@pytest.mark.parametrize(
    "entry",
    [
        _f("ATAD-078", "あなた、許して…。完全保存版001", 1196, 10),
        _f("ATAD-087", "あなた、許して…。完全保存版002", 1325, 10),
        _f("ATAD-106", "奴隷色のステージ 完全ノーカット版003", 829, 6),
        _f("ATKD-217", "貞操帯の女 完全ノーカット版001", 469, 5),
        _f("ATAD-154", "女教師玩具化計画 完全ノーカット9時間", 541, 4, (6003, 6012)),
        _f("DVDES-999", "【福袋】一般男女モニタリングAV 人気10作品全編ノーカット収録！ 44人！ 2333分！", 2334),
        _f("MIBD-344", "女教師 レイプ 輪姦BEST4時間2", 239, 5),
        _f("ONSD-656", "鮮明高画質 交わる体液、超濃密セックス8時間", 478, 15),
        _f("ONSD-712", "鮮明高画質 交わる体液、激濃密セックス8時間", 478, 22),
        _f("ONSD-760", "鮮明高画質 交わる体液、極濃密セックス8時間", 478, 18),
    ],
    ids=lambda e: e.number,
)
def test_japanese_compilation_wordings(entry: KindEntry) -> None:
    out = classify_kinds([entry], "")
    assert out.verdicts[entry.number].kind is SeriesWorkKind.COMPILATION


@pytest.mark.parametrize(
    "entry",
    [
        # 单部新拍长片与员工企划
        _f("DVDMS-172", "一般男女モニタリングAV 連続射精プロジェクトが480分完全保存版スペシャルで始動", 482),
        _f("SDMM-101", "【マジックミラー号25周年記念作品】「カップル限定」8時間", 482),
        _f("SDJS-030", "SOD女子社員 男女混合20人vs20人 真夏の水泳大会4時間SP", 245, 20, (6012,)),
        _f("SDMU-344", "マジックミラー号 出演交渉336時間！AVデビュー", 239, 12),
        _f("SNIS-759", "交わる体液、濃密セックス 完全ノーカット4本番", 143, 1),
        _f("HFD-099", "女医in…2 朝まで密室調教性交 4時間", 240, 4),
        _f("DVDMS-313", "一般男女モニタリングAV 完全撮り下ろし8時間の特別版", 481, 12),
        _f("SDMU-654", "全て新作撮りおろし！SOD女子社員 8時間スペシャル", 485, 12),
        _f("DVDES-661", "限定新企画9つをドーンとALL新作撮り下ろし！！ 2枚組8時間", 481, 12),
        _f("AAA-300", "作品名 完全保存版 300分", 300, 4),
        _f("AAA-480", "作品名 完全保存版480分", 480, 4),
        _f("AAA-120", "作品名 完全ノーカット版 120分", 120, 4),
    ],
    ids=lambda e: e.number,
)
def test_long_single_films_stay_original(entry: KindEntry) -> None:
    out = classify_kinds([entry], "")
    assert entry.number not in out.verdicts
    assert entry.number not in out.cases


@pytest.mark.parametrize(
    "entry",
    [
        _f("ATAD-141", "あなた、許して…。完全保存版007", 413, 1),
        _f("NSBB-006", "美女だらけの中出しドキュメントSP", 948, 1),
    ],
    ids=lambda e: e.number,
)
def test_long_collection_with_one_performer_asks_llm(entry: KindEntry) -> None:
    out = classify_kinds([entry], "")
    assert entry.number not in out.verdicts
    assert entry.number in out.cases


def test_same_label_with_only_runtime_evidence_is_not_a_rule_reissue() -> None:
    title = "免許合宿NTR ～女子大生の彼女とチャラ男の最低な浮気中出し映像～"
    rows = [
        _f("PRED-059", title, 120, 1, release="2018-03-25"),
        _f("PRED-127", title, 119, release="2018-12-29"),
        _f("PRED-148", title + "（PRED-148）", 120, release="2019-05-04"),
    ]
    out = classify_kinds(rows, "")
    assert out.verdicts == {}
    assert out.cases["PRED-127"].origin == "PRED-059"
    assert "PRED-148" not in out.cases


def test_remaster_without_ai_is_not_called_ai() -> None:
    """(fork) 标题只写リマスター、没写 AI 的重发, 理由里不写成 AI 重制."""
    rows = [
        _e("AAA-001", "作品名の例です。長めの題名の作品", "2015-01-01"),
        _e("BBB-002", "作品名の例です。長めの題名の作品 リマスター版", "2024-01-01"),
    ]

    verdict = classify_kinds(rows, "").verdicts["BBB-002"]

    assert (verdict.kind, verdict.of) == (SeriesWorkKind.REISSUE, "AAA-001")
    assert verdict.reason == "リマスター, 与 AAA-001 同标题"


@pytest.mark.parametrize(
    ("first", "second"), [("【前編】", "【後編】"), ("[上巻]", "[下巻]"), ("【第1話】", "【第2話】")]
)
def test_part_markers_keep_two_halves_apart(first: str, second: str) -> None:
    """(fork, Q604) 上下篇只差分部标记: 规范化后不能变成同一个标题."""
    assert normalize_title(f"{first}架空の物語") != normalize_title(f"{second}架空の物語")
    assert normalize_title("【数量限定】架空の物語") == normalize_title("架空の物語")
