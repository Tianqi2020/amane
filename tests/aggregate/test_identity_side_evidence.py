"""(fork) 身份比对里片商与旧 NFO 只作旁证 (A1).

以前演员 + 片商两项冲突就判「不同片」, 哪怕日期 / 片长 / 标题都一致: 演员冲突多半是旧 NFO 用了旧艺名或站点漏人,
片商冲突多半是写成了上级集团名, 结果 DMM / javbus / javlibrary / javdb 被 held 或排除 (开发库 12-17 分诊: 79 部 348 条).
取值取自开发库 CLUB-590 / IML-003 / BAZX-221 的快照与旧 NFO.
"""

import pytest

from amane.aggregate.identity import (
    Dimension,
    FileWitness,
    Relation,
    SiteView,
    WitnessDecision,
    build_views,
    compare_views,
    judge_sites,
    witness_view,
)
from amane.crawlers.models import MediaMetadata

CLUB_TITLE = (
    "ボクの事を昔イジメていたヤンキー娘が美人妻になって健全なマッサージ店で性的サービスをしている情報を入手、"
    "それをネタに復讐ついでに中出しまでした件。25"
)


def _m(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number=number, **kw)  # type: ignore[arg-type]


def test_iml003_actor_and_maker_conflict_with_date_runtime_title_agreeing_is_not_different() -> None:
    """IML-003: 旧 NFO 片商 PRESTIGE、演员「有栖七菜」; dmm 片商 Magic、演员「有賀ゆあ」; 日期 / 片长 / 标题一致."""
    nfo, dmm = build_views(
        [
            (
                "nfo",
                _m(
                    "IML-003",
                    title="若妻の初めての浮気 今日、息子の妻を寝取ります。",
                    release="2016-05-10",
                    runtime=105,
                    studio="PRESTIGE",
                    actors=["有栖七菜"],
                ),
            ),
            (
                "dmm",
                _m(
                    "IML-003",
                    title="若妻の初めての浮気 今日、息子の妻を寝取ります。",
                    release="2016-05-06",
                    runtime=105,
                    studio="Magic",
                    actors=["有賀ゆあ"],
                ),
            ),
        ]
    )
    pair = compare_views(nfo, dmm)
    assert pair.maker_conflict and Dimension.MAKER not in pair.conflict
    assert pair.conflict == (Dimension.ACTORS,)
    assert pair.relation is Relation.UNSURE


def test_capped_pair_is_at_most_unsure() -> None:
    """演员 + 片长两项冲突, 但日期与标题一致: 最多「比不出」(``capped``)."""
    a, b = build_views(
        [
            ("dmm", _m("X-1", title=CLUB_TITLE, release="2019-12-01", runtime=159, actors=["雪乃凛央"])),
            ("javdb", _m("X-1", title=CLUB_TITLE, release="2019-12-01", runtime=100, actors=["桐香ゆうり"])),
        ]
    )
    pair = compare_views(a, b)
    assert set(pair.conflict) == {Dimension.ACTORS, Dimension.RUNTIME}
    assert pair.capped and pair.relation is Relation.UNSURE


def test_same_number_other_film_is_still_different() -> None:
    """同号撞车 (BUG-023): 片长 120 对 131 在比对容差内, 标题不可比; 日期差十年且片商不同: 片商给日期冲突作旁证, 照旧判不同片."""
    a, b = build_views(
        [
            ("dmm", _m("BUG-023", title="SHEMALES FUCK×4", release="2008-08-13", runtime=120, studio="奉行")),
            ("javdb", _m("BUG-023", title="金粉令嬢 ひなた澪", release="2018-12-21", runtime=131, studio="バミューダ")),
        ]
    )
    assert compare_views(a, b).relation is Relation.DIFFERENT


def _club590(**javdb: object) -> dict[str, MediaMetadata]:
    base = {
        "title": CLUB_TITLE,
        "release": "2019-12-01",
        "runtime": 159,
        "studio": "変態紳士倶楽部",
        "publisher": "変態紳士倶楽部",
    }
    return {
        "dmm": _m("CLUB-590", **base),
        "r18dev": _m("CLUB-590", **base),
        "javbus": _m("CLUB-590", **{**base, "release": "2019-11-23"}),
        "javdb": _m(
            "CLUB-590",
            title="抓包霸凌妻賣過身 拿這當把柄復仇肏翻她 25",
            release="2019-12-01",
            runtime=160,
            studio="変態紳士倶楽部",
            publisher="変態紳士倶楽部",
            actors=["桐香ゆうり", "阿部乃みく", "浅田結梨"],
            **javdb,
        ),
    }


def test_club590_old_nfo_actor_does_not_get_javdb_excluded() -> None:
    """CLUB-590: 旧 NFO 只有「雪乃凛央」; javdb 是中文标题、三位演员, 日期与片长一致. 以前旧 NFO 与 javdb 演员 + 片商冲突判不同片,
    旧 NFO 加 dmm / javbus 多数把 javdb 排除, 演员候选只剩旧 NFO 的名字."""
    # 旧 NFO 的发行商是简体中文写法「変态绅士倶楽部」: 与网上的「変態紳士倶楽部」比成片商冲突.
    nfo = _m(
        "CLUB-590",
        title=CLUB_TITLE,
        release="2019-12-01",
        runtime=159,
        studio="変態紳士倶楽部",
        publisher="変态绅士倶楽部",
        actors=["雪乃凛央"],
    )
    views = build_views(list(_club590().items()))
    judgement = judge_sites(views, witness=FileWitness(view=witness_view(nfo), nfo=nfo))
    assert "javdb" not in judgement.excluded and "javdb" not in judgement.held
    assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.NONE


def test_old_nfo_alone_cannot_hold_an_authority_over_actors_and_title() -> None:
    """旧 NFO 与 dmm 只在演员 / 标题上不同 (旧 NFO 没写日期与片长): 只有旧 NFO 时 (``HELD``) 以前 dmm 被 held 不供值;
    现在旧 NFO 只作旁证, dmm 照常供值, 分歧记存疑."""
    nfo = _m("ABC-123", title="人妻の秘密の午後をのぞいてしまった", actors=["旧芸名"])
    dmm = _m(
        "ABC-123", title="女子校生の放課後レッスンはじめます", release="2020-01-01", runtime=120, actors=["新芸名"]
    )
    views = build_views([("dmm", dmm), ("r18dev", dmm)])
    judgement = judge_sites(views, witness=FileWitness(view=witness_view(nfo), nfo=nfo))
    assert judgement.held == {} and judgement.excluded == {}
    assert {"dmm", "r18dev"} <= set(judgement.disputed)
    assert judgement.disputed["dmm"].needs_review


def test_old_nfo_with_hard_conflicts_still_holds_an_authority() -> None:
    """旧 NFO 与 dmm 在日期 / 片长上也对不上 (同号另一部片的典型, MOON-003 一类): 照旧 held 权威站, 等人工审."""
    nfo = _m("ABC-123", title="人妻の秘密の午後をのぞいてしまった", release="2010-01-01", runtime=60, actors=["旧芸名"])
    dmm = _m(
        "ABC-123", title="女子校生の放課後レッスンはじめます", release="2020-01-01", runtime=120, actors=["新芸名"]
    )
    judgement = judge_sites(
        build_views([("dmm", dmm), ("r18dev", dmm)]), witness=FileWitness(view=witness_view(nfo), nfo=nfo)
    )
    assert set(judgement.held) == {"dmm", "r18dev"}


def _abp532() -> list[SiteView]:
    """ABP-532: 旧 NFO 用旧艺名「松永さな」、148 分 (MGS 加长版); r18dev 是现艺名「今永さな」、132 分、英文标题 (不可比)."""
    return build_views(
        [
            (
                "nfo",
                _m(
                    "ABP-532",
                    title="【MGSだけのおまけ映像付き+15分】今永さなを、飼いならす。 1",
                    release="2016-10-20",
                    runtime=148,
                    actors=["松永さな"],
                ),
            ),
            (
                "r18dev",
                _m("ABP-532", title="Taming Sana Imanaga 1", release="2016-10-28", runtime=132, actors=["今永さな"]),
            ),
        ]
    )


def test_actor_entity_from_the_actor_library_recognises_a_renamed_actor() -> None:
    """演员比对按演员库实体认人: 旧艺名与现艺名是同一实体时不算演员冲突."""
    from amane.aggregate.actor_merge import ActorEntity
    from amane.aggregate.identity import actor_entity_scope

    nfo, r18 = _abp532()
    assert Dimension.ACTORS in compare_views(nfo, r18).conflict
    entity = ActorEntity(ids=frozenset({4242}))
    with actor_entity_scope({"松永さな": entity, "今永さな": entity}):
        pair = compare_views(nfo, r18)
    assert Dimension.ACTORS in pair.agree and pair.relation is Relation.UNSURE
    # 同名异人 (歧义) 的实体不拿来认人.
    ambiguous = ActorEntity(ids=frozenset({4242}), ambiguous=True)
    with actor_entity_scope({"松永さな": ambiguous, "今永さな": ambiguous}):
        assert Dimension.ACTORS in compare_views(nfo, r18).conflict


@pytest.mark.asyncio
async def test_engine_looks_up_actor_entities_before_the_identity_check() -> None:
    """引擎在站级身份核对前查演员库: r18dev 不因旧 NFO 的旧艺名被判为对立站."""
    from collections import defaultdict

    from amane.aggregate import build_graph, execute_graph
    from amane.aggregate.actor_merge import ActorEntity
    from amane.crawlers.models import SearchQuery

    nfo_meta = _m(
        "ABP-532",
        title="【MGSだけのおまけ映像付き+15分】今永さなを、飼いならす。 1",
        release="2016-10-20",
        runtime=148,
        actors=["松永さな"],
    )
    r18 = _m("ABP-532", title="Taming Sana Imanaga 1", release="2016-10-28", runtime=132, actors=["今永さな"])
    mgs = _m(
        "ABP-532",
        title="今永さなを、飼いならす。 1【MGSだけのおまけ映像付き+15分】",
        release="2016-10-28",
        runtime=145,
        actors=["今永さな"],
    )
    asked: list[set[str]] = []

    async def load(names):
        asked.append(set(names))
        entity = ActorEntity(ids=frozenset({4242}))
        return {name: entity for name in names if name in ("松永さな", "今永さな")}

    class _Fixed:
        def __init__(self, meta: MediaMetadata) -> None:
            self.meta = meta

        async def fetch(self, query, options=None):
            return self.meta

    graph = build_graph(defaultdict(lambda: ["r18dev", "mgstage"]), {})
    state = await execute_graph(
        graph,
        {"r18dev": _Fixed(r18), "mgstage": _Fixed(mgs)},
        SearchQuery("ABP-532"),
        load_actor_identity=load,
        witness=FileWitness(view=witness_view(nfo_meta), nfo=nfo_meta),
    )
    assert not state.held and not state.excluded
    assert "r18dev" not in state.disputed  # 不查演员库时它与旧 NFO 判为不同片, 记成存疑
    assert state.witness_report is not None and state.witness_report.opposing == []
    assert asked and {"松永さな", "今永さな"} <= asked[0]


def test_old_nfo_does_not_hold_r18dev_when_dmm_of_the_same_group_is_not_opposed() -> None:
    """ABP-532 (不查演员库时): r18dev 英文标题比不出, 又有旧艺名与 MGS 加长版片长两项冲突, 被判与旧 NFO 对立; 同组的 dmm 与旧 NFO
    却只是比不出 (日期、标题一致). 只凭旧 NFO 不 held r18dev, 记存疑."""
    nfo = _m(
        "ABP-532",
        title="【MGSだけのおまけ映像付き+15分】今永さなを、飼いならす。 1",
        release="2016-10-20",
        runtime=148,
        studio="PRESTIGE",
        actors=["松永さな"],
    )
    views = build_views(
        [
            (
                "dmm",
                _m(
                    "ABP-532",
                    title="今永さなを、飼いならす。 1",
                    release="2016-10-28",
                    runtime=130,
                    actors=["今永さな"],
                ),
            ),
            (
                "r18dev",
                _m("ABP-532", title="Taming Sana Imanaga 1", release="2016-10-28", runtime=132, actors=["今永さな"]),
            ),
        ]
    )
    judgement = judge_sites(views, witness=FileWitness(view=witness_view(nfo), nfo=nfo))
    assert judgement.held == {} and judgement.excluded == {}
    assert "r18dev" in judgement.disputed


def test_ten046_date_gap_neutral_with_different_maker_and_title_is_different() -> None:
    """TEN-046: mgstage 是另一部片 (DIEGO, 日期差 164 天落在中性区、没有片长), 标题不同、片商不同: 日期 / 片长没有一项一致,
    片商冲突照计, 判不同片 (A1 一度把片商整个去掉, 只剩标题一项冲突, 变成比不出)."""
    a, b = build_views(
        [
            ("dmm", _m("TEN-046", title="人妻たちの秘密の昼下がり", release="2022-05-14", studio="ティーンズ")),
            ("mgstage", _m("TEN-046", title="温泉旅行で出会った女子大生", release="2022-10-25", studio="ディエゴ")),
        ]
    )
    pair = compare_views(a, b)
    assert Dimension.DATE not in pair.conflict and Dimension.DATE not in pair.agree
    assert Dimension.MAKER in pair.conflict
    assert pair.relation is Relation.DIFFERENT


def test_bug016_undated_compilation_with_different_maker_is_different() -> None:
    """BUG-016: javbus 是另一部总集编 (没有日期与片长), 标题不同、片商不同: 没有日期 / 片长一致, 片商冲突照计."""
    a, b = build_views(
        [
            ("dmm", _m("BUG-016", title="女子校生の放課後レッスンはじめます", release="2008-03-01", studio="奉行")),
            ("javbus", _m("BUG-016", title="BRAVO 総集編 ベスト238分", studio="ブラボー")),
        ]
    )
    pair = compare_views(a, b)
    assert Dimension.MAKER in pair.conflict
    assert pair.relation is Relation.DIFFERENT


def test_oks044_old_nfo_with_online_sites_agreeing_still_acts_on_a_different_dmm() -> None:
    """OKS-044: dmm 是另一部片 (没有日期), r18dev / javbus / javdb / javlibrary 与旧 NFO 是同一部. 支持旧 NFO 的网上站自己就判 dmm 是
    不同片, 不能算「只凭旧 NFO」而放过 dmm (否则演员 / 简介 / 系列 / 标签取了另一部片的)."""
    mine = {
        "title": "親父の個撮 宮沢ちはる",
        "release": "2019-08-01",
        "runtime": 93,
        "actors": ["宮沢ちはる"],
        "studio": "親父の個撮",
    }
    nfo = _m("OKS-044", **mine)
    other = _m("OKS-044", title="新しく来た 母さん 飯倉美奈子", actors=["飯倉美奈子"], studio="新母")
    views = build_views(
        [
            ("dmm", other),
            ("r18dev", _m("OKS-044", **mine)),
            ("javbus", _m("OKS-044", **mine)),
            ("javdb", _m("OKS-044", **mine)),
            ("javlibrary", _m("OKS-044", **mine)),
        ]
    )
    judgement = judge_sites(views, witness=FileWitness(view=witness_view(nfo), nfo=nfo))
    assert "dmm" in judgement.excluded or "dmm" in judgement.held
    assert "dmm" not in judgement.main


def test_bug016_only_runtime_and_maker_conflict_is_different() -> None:
    """BUG-016 (G): 只有「片长 + 片商」两项冲突 (没有日期 / 标题可比): 日期 / 片长没有一项一致, 片商冲突照计, 判不同片."""
    a, b = build_views(
        [
            ("dmm", _m("BUG-016", runtime=120, studio="奉行")),
            ("javbus", _m("BUG-016", runtime=238, studio="ブラボー")),
        ]
    )
    pair = compare_views(a, b)
    assert set(pair.conflict) == {Dimension.RUNTIME, Dimension.MAKER}
    assert pair.relation is Relation.DIFFERENT
