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
    build_views,
    compare_views,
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
    """引擎在站级身份核对前查演员库: r18dev 不因手改值里的旧艺名被判为对立站."""
    from collections import defaultdict

    from amane.aggregate import build_graph, execute_graph
    from amane.aggregate.actor_merge import ActorEntity
    from amane.crawlers.models import SearchQuery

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
        witness=FileWitness(view=witness_view(_m("ABP-532", actors=["松永さな"]))),  # 用户只手改了演员 (不是旧 NFO)
    )
    assert not state.held and not state.excluded
    assert "r18dev" not in state.disputed  # 不查演员库时它与手改的值判为不同片, 记成存疑
    assert state.witness_report is not None and state.witness_report.opposing == []
    assert asked and {"松永さな", "今永さな"} <= asked[0]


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
