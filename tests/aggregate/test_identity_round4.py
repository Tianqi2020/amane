"""身份核对第四轮: 再贩页要有正面身份印证 (BUG-023 / TEN-019 一类同号另一部片不当再贩页); 第二段新站同样要正面一致 (QBD-002);
同源站共享支持票、平票不让位 (结果与站点顺序无关, TEN-026); 版次待定按原因 (ABP-539). 快照形状取自真实数据, 番号只是样例."""

from collections import defaultdict
from typing import Any

import pytest

from amane.aggregate import aggregate
from amane.aggregate import identity as identity_mod
from amane.aggregate.edition_decision import (
    UNDECIDED_NO_MATCH,
    UNDECIDED_REMASTER,
    EditionFacts,
    decide,
    unmatched_minutes,
)
from amane.aggregate.engine import (
    ExecutionState,
    FetchGraph,
    FetchNode,
    _excluded_cast,
    _judge_phase,
    _reopen_exclusions,
    asked_rescue_sites,
    build_graph,
    execute_graph,
)
from amane.aggregate.identity import (
    NO_POSITIVE_CONFLICT_BASIS,
    NO_POSITIVE_DIMENSION,
    REISSUE_BASIS,
    FileWitness,
    Judgement,
    SiteExclusion,
    build_views,
    judge_new_sites,
    judge_sites,
    titles_identical,
)
from amane.aggregate.rescue import RescueExclusion, RescueReason, judge_rescue
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from tests.aggregate.test_engine import MockCrawler


def _m(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata.model_validate({"number": number, **kw})


def _fd(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, 5.0, 5.0)


# --- 再贩页 ---


def _urfd001() -> dict[str, MediaMetadata]:
    """URFD-001: prestige 是 2022 年的再贩页 (片商写法不同、日期晚 4 年), 标题只差空格, 片长相同."""
    n = "URFD-001"
    return {
        "dmm": _m(n, title="全国裏風俗紀行VOL.1", release="2018-11-02", runtime=240, studio="黒船", publisher="裏風俗"),
        "r18dev": _m(
            n, title="A Nationwide Sex Club Journey vol. 1", release="2018-11-02", runtime=238, studio="プレステージ"
        ),
        "javbus": _m(
            n,
            title="全国裏風俗紀行VOL.1",
            release="2018-11-02",
            runtime=238,
            studio="プレステージ",
            actors=["推川ゆうり", "水鳥文乃"],
        ),
        "prestige": _m(
            n,
            title="全国裏風俗紀行 VOL.1",
            release="2022-08-23",
            runtime=240,
            studio="プレステージ",
            publisher="裏風俗",
        ),
    }


def test_reissue_page_with_identical_title_is_reissue() -> None:
    j = judge_sites(build_views(list(_urfd001().items())), witness=FileWitness(file_duration=_fd(238.3)))
    assert "prestige" in j.reissue and "prestige" in j.main
    assert "prestige" not in j.excluded


def test_reissue_page_may_carry_an_earlier_date() -> None:
    """URFD-012: prestige 的日期 (2018) 反而比 dmm (2020) 早, 标题差番号与空格: 仍是再贩页 (不要求日期更晚)."""
    n = "URFD-012"
    results = {
        "dmm": _m(n, title="裏風俗紀行 in関東近郊　URFD-012", release="2020-03-27", runtime=279, studio="黒船"),
        "mgstage": _m(n, title="裏風俗紀行 in関東近郊", release="2020-03-27", runtime=279, studio="黒船"),
        "prestige": _m(n, title="裏風俗紀行 in 関東近郊", release="2018-10-10", runtime=279, studio="プレステージ"),
    }
    j = judge_sites(build_views(list(results.items())))
    assert "prestige" in j.reissue


def test_untitled_other_film_with_runtime_in_tolerance_is_not_reissue() -> None:
    """同号复用的另一部片 (BUG-023 类): 2008 年乙社 129 分、没有标题演员, 对 2019 年甲社 120 分. 片长在 10% 容差里, 但没有任何正面印证:
    不是再贩页, 照输家排除."""
    n = "BUG-023"
    results = {
        "dmm": _m(n, title="作品のタイトルがここに入る", release="2019-01-01", runtime=120, studio="甲社"),
        "mgstage": _m(n, title="作品のタイトルがここに入る", release="2019-01-01", runtime=120, studio="甲社"),
        "prestige": _m(n, release="2008-08-13", runtime=129, studio="乙社"),
    }
    j = judge_sites(build_views(list(results.items())))
    assert "prestige" in j.excluded and not j.reissue
    assert "prestige" not in j.main


def test_same_runtime_but_no_title_or_actor_match_is_not_reissue() -> None:
    """片长完全相同, 但标题不同、没有演员: 只是「没有冲突」, 不当再贩页."""
    n = "BUG-023"
    results = {
        "dmm": _m(n, title="作品のタイトルがここに入る", release="2019-01-01", runtime=120, studio="甲社"),
        "mgstage": _m(n, title="作品のタイトルがここに入る", release="2019-01-01", runtime=120, studio="甲社"),
        "prestige": _m(n, title="まったく別のタイトルでした", release="2008-08-13", runtime=120, studio="乙社"),
    }
    j = judge_sites(build_views(list(results.items())))
    assert "prestige" in j.excluded and not j.reissue


def test_other_prefix_page_is_not_reissue() -> None:
    """TEN-019: mgstage 登记的是 459TEN-019 (前缀不同, DIEGO 的另一部片, 79 分对 85 分): 不当再贩页, 排除, 不进主群."""
    n = "TEN-019"
    title = "「緊縛飼育～危険な毒花～1」 C/W「縄縛幻想」 かなで自由"
    results = {
        "dmm": _m(n, title=title, release="2021-02-03", runtime=85, studio="ヴァンアソシエイツ", actors=["かなで自由"]),
        "mgstage": _m(
            "459TEN-019",
            title="【SOOOO SEXY！！！】高円寺で捕獲したG乳ギャルの自宅に突撃！！",
            release="2021-05-26",
            runtime=79,
            studio="DIEGO",
        ),
        "r18dev": _m(
            n, title=title, release="2019-04-01", runtime=85, studio="ヴァンアソシエイツ", actors=["かなで自由"]
        ),
    }
    j = judge_sites(build_views(list(results.items())), witness=FileWitness(file_duration=_fd(85.0)))
    assert "mgstage" not in j.reissue
    assert "mgstage" not in j.main


def test_titles_identical_ignores_marks_and_number_but_not_volume() -> None:
    views = {
        v.site: v
        for v in build_views(
            [
                ("a", _m("X-1", title="全国裏風俗紀行VOL.1")),
                ("b", _m("X-1", title="【期間限定販売】全国裏風俗紀行 VOL.1")),
                ("c", _m("X-1", title="全国裏風俗紀行VOL.4")),
            ]
        )
    }
    assert titles_identical(views["a"], views["b"])
    assert not titles_identical(views["a"], views["c"])


def test_reissue_without_settled_rest_goes_back_to_losers(monkeypatch: pytest.MonkeyPatch) -> None:
    """其余站没定下主群时, 再贩页没有可归附的主群: 照输家排除, 不能成为没有任何处置、照常供值的站."""
    real = identity_mod._judge_plain
    calls = {"n": 0}

    def fake(*args: object, **kwargs: object) -> Judgement:
        calls["n"] += 1
        if calls["n"] > 1:
            return Judgement(main=(), excluded={}, settled=False)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(identity_mod, "_judge_plain", fake)
    j = judge_sites(build_views(list(_urfd001().items())), witness=FileWitness(file_duration=_fd(238.3)))
    assert "prestige" in j.excluded
    assert not j.reissue and "prestige" not in j.main


# --- 同源站共享支持票: TEN-026 与站点顺序无关 ---


def _ten026() -> list[tuple[str, MediaMetadata]]:
    n = "TEN-026"
    title = "緊縛飼育～危険な毒花～2 三原ほのか"
    return [
        (
            "dmm",
            _m(
                n,
                title=title,
                release="2021-02-03",
                runtime=80,
                studio="ヴァンアソシエイツ",
                publisher="TENMA",
                actors=["三原ほのか"],
            ),
        ),
        (
            "mgstage",
            _m(
                "459TEN-026",
                title="【絶頂レボリューション！！】余分な前説、ヌルい前戯、一切無し！！イキなりフルスロ",
                release="2021-11-10",
                runtime=85,
                studio="DIEGO",
                publisher="DIEGO",
            ),
        ),
        (
            "r18dev",
            _m(
                n,
                title=title,
                release="2020-03-01",
                runtime=81,
                studio="ヴァンアソシエイツ",
                publisher="TENMA",
                actors=["三原ほのか"],
            ),
        ),
        (
            "javbus",
            _m(
                n,
                title=title,
                release="2021-02-03",
                runtime=81,
                studio="ヴァンアソシエイツ",
                publisher="TENMA",
                actors=["三原ほのか"],
            ),
        ),
    ]


@pytest.mark.parametrize("order", [[0, 1, 2, 3], [2, 1, 0, 3], [1, 3, 2, 0]])
def test_family_members_share_support_so_other_film_is_excluded(order: list[int]) -> None:
    """r18dev 的日期写成另一种发行日, 与 javbus 比出 UNSURE; 但它与 dmm 同源, javbus 支持 dmm 也就支持它: 两组对一组, mgstage (另一部片)
    排除、主群定下, 不再因 r18dev 与 mgstage 一对一打平而整批不定 (那时存疑标记落在哪一站随顺序变)."""
    items = [_ten026()[i] for i in order]
    j = judge_sites(build_views(items), witness=FileWitness(file_duration=_fd(80.5)))
    assert "mgstage" in j.excluded
    assert set(j.main) == {"dmm", "r18dev", "javbus"}
    assert not j.disputed


# --- 第二段新站 ---


def _qbd002_main() -> dict[str, MediaMetadata]:
    n = "QBD-002"
    title = "制服美少女と性交 古館びわ"
    base = {"release": "2007-10-05", "studio": "ドリームチケット", "actors": ["古館びわ"], "title": title}
    return {
        "dmm": _m(n, runtime=120, **base),
        "r18dev": _m(n, runtime=114, **base),
        "waap": _m(n, runtime=120, studio="ドリームチケット", actors=["古館びわ"], title="制服美少女と性交"),
        "javlibrary": _m(n, runtime=120, **base),
        "javdb": _m(n, runtime=120, **base),
    }


def _qbd002_javbus() -> MediaMetadata:
    """javbus 给的是另一部片 (「GangナンパBus 2」, 131 分, 没有日期): 片长在容差里、片商只作旁证, 没有任何冲突也没有任何正面一致."""
    return _m("QBD-002", title="GangナンパBus 2", runtime=131, studio="グローリークエスト", publisher="QUEENBUS")


def test_second_phase_site_without_positive_match_but_hard_conflict_is_excluded() -> None:
    main_views = build_views(list(_qbd002_main().items()))
    out = judge_new_sites(build_views([("javbus", _qbd002_javbus())]), main_views, "dmm", (), _fd(114.3))
    assert "javbus" in out.excluded and out.excluded["javbus"].basis == NO_POSITIVE_CONFLICT_BASIS
    assert not out.excluded["javbus"].needs_review
    assert not out.held and not out.disputed


def test_second_phase_site_without_positive_match_and_no_conflict_is_held() -> None:
    main_views = build_views(list(_qbd002_main().items()))
    other = _m("QBD-002", title="GangナンパBus 2")
    out = judge_new_sites(build_views([("javbus", other)]), main_views, "dmm", (), _fd(114.3))
    assert "javbus" in out.held and out.held["javbus"].basis == NO_POSITIVE_DIMENSION
    assert not out.excluded and not out.disputed


def test_second_phase_site_close_to_file_is_not_held() -> None:
    main_views = build_views(list(_qbd002_main().items()))
    other = _m("QBD-002", title="GangナンパBus 2", runtime=115)
    out = judge_new_sites(build_views([("javbus", other)]), main_views, "dmm", (), _fd(114.3))
    assert not out.held


def test_second_phase_authoritative_reissue_page_is_reissue_not_dispute() -> None:
    data = _urfd001()
    main_views = build_views([(k, v) for k, v in data.items() if k != "prestige"])
    out = judge_new_sites(build_views([("prestige", data["prestige"])]), main_views, "dmm")
    assert "prestige" in out.reissue and out.reissue["prestige"].basis == REISSUE_BASIS
    assert "prestige" not in out.disputed


def test_second_phase_authoritative_other_film_still_disputed() -> None:
    data = _urfd001()
    main_views = build_views([(k, v) for k, v in data.items() if k != "prestige"])
    other = _m("URFD-001", release="2008-08-13", runtime=229, studio="乙社")
    out = judge_new_sites(build_views([("prestige", other)]), main_views, "dmm")
    assert "prestige" in out.disputed and not out.reissue


def _with_refs(data: dict[str, MediaMetadata]) -> dict[str, MediaMetadata]:
    return {
        site: meta.model_copy(update={"source_url": f"http://{site}/x", "external_id": f"id-{site}"})
        for site, meta in data.items()
    }


def _priority(sites: list[str]) -> defaultdict:
    return defaultdict(lambda: list(sites))


@pytest.mark.parametrize("conflicting", [False, True])
@pytest.mark.asyncio
async def test_engine_second_phase_unmatched_site_gives_no_links(conflicting: bool) -> None:
    """没有正面一致的第二段站: 只有标题的 held, 另有硬冲突 (片商、片长) 的排除; 两种都不给链接."""
    other = _qbd002_javbus() if conflicting else _m("QBD-002", title="GangナンパBus 2")
    data = _with_refs({**_qbd002_main(), "javbus": other})
    order = ["dmm", "waap", "r18dev", "javlibrary", "javdb", "javbus"]
    graph = build_graph(_priority(order), {})
    crawlers = {site: MockCrawler(meta) for site, meta in data.items()}
    state = await execute_graph(
        graph,
        crawlers,
        SearchQuery("QBD-002"),
        deferred_sites=frozenset({"javbus"}),
        witness=FileWitness(file_duration=_fd(114.3)),
    )
    marked = state.excluded if conflicting else state.held
    assert any(key.split(":")[0] == "javbus" for key in marked)
    assert "javbus" not in state.result.source_urls
    assert "javbus" not in state.result.external_ids


@pytest.mark.asyncio
async def test_engine_second_phase_prestige_reissue_keeps_links_and_marks_reissue() -> None:
    data = _with_refs(_urfd001())
    order = ["dmm", "r18dev", "javbus", "prestige"]
    graph = build_graph(_priority(order), {})
    crawlers = {site: MockCrawler(meta) for site, meta in data.items()}
    state = await execute_graph(
        graph,
        crawlers,
        SearchQuery("URFD-001"),
        deferred_sites=frozenset({"prestige"}),
        witness=FileWitness(file_duration=_fd(238.3)),
    )
    assert any(key.split(":")[0] == "prestige" for key in state.reissue)
    assert "prestige" not in state.disputed
    assert "prestige" in state.result.source_urls
    assert state.result.release == "2018-11-02"


@pytest.mark.asyncio
async def test_engine_ten026_result_independent_of_order() -> None:
    data = _with_refs(dict(_ten026()))
    out = []
    for order in (["dmm", "mgstage", "r18dev", "javbus"], ["mgstage", "r18dev", "javbus", "dmm"]):
        result = await aggregate(
            SearchQuery("TEN-026"),
            {site: MockCrawler(meta) for site, meta in data.items()},
            _priority(order),
            witness=FileWitness(file_duration=_fd(80.5)),
        )
        out.append((set(result.metadata.source_urls), set(result.metadata.external_ids)))
    assert out[0] == out[1]
    assert "mgstage" not in out[0][0] and "mgstage" not in out[0][1]


# --- 版次待定按原因 ---


def _snap(title: str, runtime: int, release: str = "2016-11-25") -> MediaMetadata:
    return MediaMetadata(number="X-1", title=title, runtime=runtime, release=release)  # type: ignore[call-arg]


def test_no_match_reason_when_file_fits_no_special_snapshot() -> None:
    snapshots = {
        "dmm": _snap("タイトル", 204),
        "r18dev": _snap("タイトル", 204),
        "javbus": _snap("タイトル", 204),
        "mgstage": _snap("タイトル【MGSだけのおまけ映像付き+30分】", 270),
    }
    decision = decide(snapshots, EditionFacts(seconds=236.5 * 60))
    assert decision.undecided and decision.undecided_reason == UNDECIDED_NO_MATCH


def test_file_matching_a_standard_snapshot_is_not_undecided() -> None:
    snapshots = {
        "dmm": _snap("タイトル", 114),
        "r18dev": _snap("タイトル", 114),
        "waap": _snap("タイトル【特典映像付き】", 240),
    }
    decision = decide(snapshots, EditionFacts(seconds=114.8 * 60))
    assert not decision.undecided and decision.target == decide(snapshots).target
    assert unmatched_minutes(snapshots, EditionFacts(seconds=114.8 * 60)) is None
    assert unmatched_minutes(snapshots, EditionFacts(seconds=165 * 60)) == 51


def test_longer_file_without_any_special_snapshot_is_special() -> None:
    """只有普通版快照 (各站片长写法不同: 204 / 200) 时, 文件比普通版长出一截就是特典版 (只是没收到那一版的快照), 不算「对不上任何商品」."""
    snapshots = {
        "dmm": _snap("タイトル", 204),
        "r18dev": _snap("タイトル", 204),
        "javbus": _snap("タイトル", 200),
        "javdb": _snap("タイトル", 204),
    }
    decision = decide(snapshots, EditionFacts(seconds=236.5 * 60))
    assert not decision.undecided


def test_remaster_reason_kept_for_remaster_case() -> None:
    snapshots = {
        "dmm": _snap("【AIリマスター版】タイトル", 120, "2024-10-30"),
        "javbus": _snap("タイトル", 120, "2008-01-01"),
    }
    decision = decide(snapshots, EditionFacts(seconds=120 * 60))
    assert decision.undecided and decision.undecided_reason == UNDECIDED_REMASTER


def test_family_member_siding_with_rival_lends_no_support() -> None:
    """dmm 与 mgstage 判为同一片、与同源的 r18dev 只是比不出: dmm 站在 mgstage 那边, 不借给 r18dev 支持票, 也不被当成 r18dev 这边的站
    挡掉对 mgstage 的支持 -> 两边各两组, 分不出 (不排除任何一边)."""
    n = "X-100"
    title = "作品のタイトルがここに入る"
    results = [
        ("dmm", _m(n, title=title, release="2019-01-01", runtime=120, actors=["女優アルファ"])),
        ("mgstage", _m(n, title=title, release="2019-01-01", runtime=120, actors=["女優アルファ"], publisher="BBB")),
        ("r18dev", _m(n, title=title, release="2020-03-01", runtime=120, actors=["女優アルファ"], publisher="AAA")),
        ("javbus", _m(n, title=title, release="2020-03-01", runtime=120, actors=["女優アルファ"], publisher="AAA")),
    ]
    views = build_views(results)
    by = {v.site: v for v in views}
    assert identity_mod._support_groups(views, by["r18dev"], by["mgstage"]) == 2
    assert identity_mod._support_groups(views, by["mgstage"], by["r18dev"]) == 2


def test_edition_review_reason_follows_cause() -> None:
    """版次待定的待审说明按原因写: 片长对不上任何版本时写片长 (不写「普通版还是重制版」); 有重制版时照旧."""
    from types import SimpleNamespace

    from amane.aggregate.edition_decision import EditionDecision
    from amane.aggregate.engine import _rule_reviews
    from amane.crawlers.editions import EditionKind

    def state(reason: str, kinds: dict[str, EditionKind]) -> Any:
        return SimpleNamespace(
            release_review=None,
            edition=EditionDecision(kinds=kinds, undecided=True, undecided_reason=reason),
            usable={"dmm": _snap("タイトル", 204), "mgstage": _snap("タイトル", 270)},
            result=SimpleNamespace(title="タイトル"),
            edition_facts=EditionFacts(seconds=236.5 * 60),
        )

    # 对不上任何版本: 进待审, 理由写片长
    (conflict,) = _rule_reviews(
        state(UNDECIDED_NO_MATCH, {"dmm": EditionKind.STANDARD, "mgstage": EditionKind.SPECIAL})
    )
    assert "文件与各来源片长冲突" in conflict["reason"] and "重制版" not in conflict["reason"]
    (remaster,) = _rule_reviews(
        state(UNDECIDED_REMASTER, {"dmm": EditionKind.STANDARD, "mgstage": EditionKind.REMASTER})
    )
    assert "重制版" in remaster["reason"]


def test_titles_match_by_containment_but_not_across_volume_digits() -> None:
    """URFD-011: dmm「日本全国裏風俗紀行VOL.11」对 prestige「全国裏風俗紀行 VOL.11」(多了「日本」): 同一个标题; VOL.1 不算包含于 VOL.11."""
    views = {
        v.site: v
        for v in build_views(
            [
                ("a", _m("X-1", title="日本全国裏風俗紀行VOL.11")),
                ("b", _m("X-1", title="全国裏風俗紀行 VOL.11")),
                ("c", _m("X-1", title="全国裏風俗紀行VOL.1")),
            ]
        )
    }
    assert titles_identical(views["a"], views["b"])
    assert not titles_identical(views["b"], views["c"])
    assert not titles_identical(views["a"], views["c"])


def test_reissue_page_with_contained_title_is_reissue() -> None:
    n = "URFD-011"
    results = {
        "dmm": _m(n, title="日本全国裏風俗紀行VOL.11", release="2020-01-24", runtime=264, studio="黒船"),
        "mgstage": _m(
            "326URFD-011", title="日本全国裏風俗紀行 VOL.11", release="2020-01-24", runtime=264, studio="黒船"
        ),
        "prestige": _m(n, title="全国裏風俗紀行 VOL.11", release="2021-11-03", runtime=264, studio="プレステージ"),
    }
    j = judge_sites(build_views(list(results.items())))
    assert "prestige" in j.reissue


# --- 聚合站的再贩页 (rc 第七轮) ---


def _urfd005() -> dict[str, MediaMetadata]:
    """URFD-005: prestige 是再贩页, javdb 是【期間限定販売】再贩页 (日期 2021、片商写黒船), 没有 mgstage 与它判同片."""
    n = "URFD-005"
    return {
        "dmm": _m(n, title="全国裏風俗紀行VOL.5", release="2019-07-05", runtime=249, studio="黒船", publisher="裏風俗"),
        "javbus": _m(n, title="全国裏風俗紀行VOL.5", release="2019-07-05", runtime=249, studio="プレステージ"),
        "javdb": _m(n, title="【期間限定販売】全国裏風俗紀行 VOL.5", release="2021-04-09", runtime=249, studio="黒船"),
        "prestige": _m(n, title="全国裏風俗紀行 VOL.5", release="2021-11-03", runtime=249, studio="プレステージ"),
        "r18dev": _m(n, release="2019-07-05", runtime=249, studio="プレステージ", publisher="裏風俗"),
    }


def test_aggregator_reissue_page_is_reissue_not_excluded() -> None:
    j = judge_sites(build_views(list(_urfd005().items())))
    assert "javdb" in j.reissue and "javdb" in j.main
    assert "javdb" not in j.excluded
    assert j.reissue["javdb"].basis == REISSUE_BASIS
    assert "prestige" in j.reissue


def test_aggregator_reissue_page_without_authoritative_rival_conflict_unchanged() -> None:
    """没有权威站冲突的情形 (只有 dmm / r18dev / javbus 加 javdb 再贩页): 同样认作再贩页, 不排除."""
    results = {k: v for k, v in _urfd005().items() if k != "prestige"}
    j = judge_sites(build_views(list(results.items())))
    assert "javdb" in j.reissue and "javdb" not in j.excluded


def test_aggregator_other_film_with_other_title_is_still_excluded() -> None:
    """标题对不上 (另一部片) 的聚合站照旧排除, 不当再贩页."""
    results = {k: v for k, v in _urfd005().items() if k != "prestige"}
    results["javdb"] = _m(
        "URFD-005", title="まったく別の作品タイトルです", release="2021-04-09", runtime=249, studio="黒船"
    )
    j = judge_sites(build_views(list(results.items())))
    assert "javdb" in j.excluded and "javdb" not in j.reissue


# --- (Q316) 兜底身份核对与聚合时同一套再贩页判据 ---


def _urfd005_main_refs(results: dict[str, MediaMetadata]) -> list:
    return build_views([(k, results[k]) for k in ("dmm", "r18dev", "javbus")])


def test_rescue_check_accepts_the_same_reissue_page_without_its_dates() -> None:
    results = _urfd005()
    verdict = judge_rescue("javdb", results["javdb"], _urfd005_main_refs(results))
    assert "javdb" in judge_sites(build_views([(k, results[k]) for k in ("dmm", "r18dev", "javbus", "javdb")])).reissue
    assert verdict.accepted and verdict.reissue and verdict.withhold_dates


def test_rescue_check_withholds_dates_of_reissue_page_with_earlier_date() -> None:
    results = _urfd005()
    results["javdb"] = results["javdb"].model_copy(update={"release": "2017-01-05"})
    verdict = judge_rescue("javdb", results["javdb"], _urfd005_main_refs(results))
    assert verdict.accepted and verdict.reissue and verdict.withhold_dates


@pytest.mark.parametrize(
    "change",
    [
        {"title": "まったく別の作品タイトルです"},  # 另一部片
        {"runtime": 120},  # 片长对不上
        {"number": "459URFD-005"},  # 番号前缀不同
    ],
)
def test_rescue_check_still_discards_real_conflicts(change: dict[str, object]) -> None:
    results = _urfd005()
    results["javdb"] = results["javdb"].model_copy(update=change)
    verdict = judge_rescue("javdb", results["javdb"], _urfd005_main_refs(results))
    assert not verdict.accepted and not verdict.reissue
    assert verdict.reason is RescueReason.CONFLICT


def test_rescue_check_without_authoritative_reference_is_unchanged() -> None:
    results = _urfd005()
    refs = build_views([(k, results[k]) for k in ("javbus",)])
    assert not judge_rescue("javdb", results["javdb"], refs).accepted


@pytest.mark.asyncio
async def test_engine_on_demand_reissue_page_keeps_link_but_not_its_date() -> None:
    data = _urfd005()
    del data["prestige"]
    order = ["dmm", "r18dev", "javbus", "javdb"]
    with asked_rescue_sites(["javdb"]):  # 点名: 按需站这次一定请求, 走第三段的兜底身份核对
        state = await execute_graph(
            build_graph(_priority(order), {}),
            {site: MockCrawler(meta) for site, meta in data.items()},
            SearchQuery("URFD-005"),
            rescue_sites=["javdb"],
            on_demand_sites=frozenset({"javdb"}),
        )
    assert "javdb" not in {key.split(":")[0] for key in state.excluded}
    assert any(key.split(":")[0] == "javdb" for key in state.reissue)
    assert state.result.release == "2019-07-05"


def test_second_phase_aggregator_reissue_page_is_reissue() -> None:
    results = _urfd005()
    main = build_views([(k, results[k]) for k in ("dmm", "r18dev", "javbus")])
    new = judge_new_sites(build_views([("javdb", results["javdb"])]), main)
    assert "javdb" in new.reissue and "javdb" not in new.excluded


# --- 配信日与片长同一版本 (rc 第七轮, ABP-539) ---


@pytest.mark.asyncio
async def test_bonus_disc_product_date_does_not_mix_with_standard_runtime() -> None:
    """文件对不上任何版本 (按普通版取): prestige 的「＋未公開映像DVD付き」商品 (附赠盘包装版) 的配信日不压过普通版的, 片长、配信日都来自普通版."""
    n = "ABP-539"
    data = _with_refs(
        {
            "prestige": _m(
                n,
                title="凰かなめの極上筆おろし 10＋未公開映像DVD付き",
                release="2016-11-02",
                release_digital="2016-11-02",
                runtime=200,
            ),
            "dmm": _m(
                n, title="凰かなめの極上筆おろし 10", release="2016-11-25", release_physical="2016-11-25", runtime=200
            ),
            "r18dev": _m(
                n,
                title="凰かなめの極上筆おろし 10",
                release="2016-11-25",
                release_digital="2016-11-25",
                release_physical="2016-11-25",
                runtime=204,
            ),
            "javbus": _m(n, title="凰かなめの極上筆おろし 10", release="2016-11-25", runtime=204),
            "mgstage": _m(
                n,
                title="凰かなめの極上筆おろし 10【MGSだけのおまけ映像付き+30分】",
                release="2016-11-25",
                release_digital="2016-11-17",
                release_physical="2016-11-25",
                runtime=270,
            ),
        }
    )
    order = ["prestige", "mgstage", "dmm", "r18dev", "javbus"]
    graph = build_graph(_priority(order), {})
    state = await execute_graph(
        graph,
        {site: MockCrawler(meta) for site, meta in data.items()},
        SearchQuery(n, file_duration=_fd(236.5)),
    )
    assert state.edition is not None and state.edition.undecided
    assert state.result.release_digital == "2016-11-25"
    assert state.result.runtime in (200, 204)


def _no_positive(key: str) -> SiteExclusion:
    return SiteExclusion(
        site=key,
        main_sites=["dmm"],
        conflicts_with=["dmm"],
        dimensions=[NO_POSITIVE_DIMENSION],
        comparisons={},
        differences=[],
        basis=NO_POSITIVE_CONFLICT_BASIS,
    )


def test_reopening_turns_no_positive_exclusions_back_into_held() -> None:
    """(fork) 锚被质疑时「没有正面一致 + 硬冲突」的排除退回 held, 不变成供值的存疑."""
    state = ExecutionState(number="QBD-002")
    state.excluded = {"javbus": _no_positive("javbus")}
    _reopen_exclusions(state)
    assert set(state.held) == {"javbus"} and not state.disputed and not state.excluded
    assert state.held["javbus"].basis == NO_POSITIVE_DIMENSION


@pytest.mark.parametrize("demoted", [False, True])
def test_second_phase_no_positive_exclusion_skips_demoted_sites(demoted: bool) -> None:
    main = _qbd002_main()
    node = FetchNode("javbus", None)
    state = ExecutionState(number="QBD-002")
    state.main_sites = tuple(main)
    state.first_site = "dmm"
    state.fetched = {**{FetchNode(site, None).cache_key: data for site, data in main.items()}}
    state.witness = FileWitness(file_duration=_fd(114.3))
    if demoted:
        state.demoted = {node.cache_key: _no_positive("javbus")}
    graph = FetchGraph(nodes=[*(FetchNode(site, None) for site in main), node], field_chains={})
    _, found, _ = _judge_phase(graph, state, build_views([("javbus", _qbd002_javbus())]), [node], {})
    assert ("javbus" in found) is not demoted


def test_excluded_cast_skips_sources_dropped_without_a_conflict() -> None:
    """(fork) 没核实被丢的兜底结果多半就是本片: 不拿它的名单当另一部片的人; 这次的排除与库里的旧标记同一口径."""
    unsure = RescueExclusion(
        site="avbase",
        main_sites=["dmm"],
        conflicts_with=[],
        dimensions=[],
        comparisons={},
        differences=[],
        reason=str(RescueReason.UNSURE),
    )
    state = ExecutionState(number="QBD-002")
    state.fetched = {
        "avbase": _m("QBD-002", actors=["山川三奈"]),
        "javbus": _m("QBD-002", actors=["海野二葉"]),
    }
    state.excluded = {"avbase": unsure, "javbus": _no_positive("javbus")}
    stored = {
        "number": "QBD-002",
        "actors": [{"name": "青空一花"}],
        "_identity": {"state": "excluded", "reason": str(RescueReason.NO_REFERENCE)},
    }
    out = _excluded_cast(state, {"javdb": stored}, {"avbase", "javbus", "javdb"})
    assert [names for names, _ in out] == [["海野二葉"]]
