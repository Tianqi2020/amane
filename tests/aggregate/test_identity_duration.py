"""文件时长先行 (``duration_screen`` / ``judge_sites`` 的 A 档): 没有旧 NFO 也做, 差很远且判为不同片才排除, 同作品不同商品降级."""

import pytest

from amane.aggregate.identity import (
    DurationRelation,
    FileWitness,
    WitnessDecision,
    build_views,
    duration_relation,
    judge_sites,
)
from amane.crawlers.models import MediaMetadata
from tests.aggregate.moon_data import NUMBER, file_duration, lunatics, yonaka


def _views(results: dict[str, MediaMetadata]):
    return build_views([(key.split(":")[0], meta) for key, meta in results.items()])


def _witness(minutes: float | None) -> FileWitness:
    """没有旧 NFO 视图, 只有文件时长."""
    return FileWitness(view=None, file_duration=file_duration(minutes) if minutes else None)


def _film(title: str, actors: list[str], runtime: int | None, release: str = "2020-01-01") -> MediaMetadata:
    return MediaMetadata.model_validate(
        {"number": NUMBER, "title": title, "actors": actors, "runtime": runtime, "release": release}
    )


def test_duration_relation_has_four_levels() -> None:
    fd = file_duration(134)
    assert duration_relation(fd, 134) is DurationRelation.MATCH
    assert duration_relation(fd, 110) is DurationRelation.NEAR  # 差一点
    assert duration_relation(fd, 49) is DurationRelation.FAR
    assert duration_relation(fd, None) is DurationRelation.NONE
    assert duration_relation(None, 134) is DurationRelation.NONE


def test_without_old_nfo_matching_sites_exclude_a_far_site_that_is_another_film() -> None:
    results = {
        "dmm": lunatics(),
        "r18dev:jp": lunatics(),
        "javlibrary": yonaka(),
        "javbus": yonaka(),
        "javdb": yonaka(),
    }
    judgement = judge_sites(_views(results), witness=_witness(147))
    assert set(judgement.excluded) == {"dmm", "r18dev"}
    assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.DURATION
    assert judgement.excluded["dmm"].basis == "file_duration" and not judgement.excluded["dmm"].needs_review
    assert judgement.duration["dmm"] is DurationRelation.FAR and judgement.duration["javbus"] is DurationRelation.MATCH
    assert judgement.settled and judgement.held == {}


def test_no_matching_site_leaves_everything_to_the_duration_review() -> None:
    """只剩两个站且都与文件差很远 (文件本身可能是截断 / 特典版): 不排除、不降级."""
    results = {"dmm": lunatics(), "r18dev:jp": lunatics()}
    judgement = judge_sites(_views(results), witness=_witness(147))
    assert judgement.excluded == {} and judgement.demoted == {}


def test_same_work_different_product_is_demoted_not_excluded() -> None:
    """SGKI-010 一类: dmm 选中了分割版 (49 分), 标题 / 演员 / 日期与别的站一致: 降级, 不排除."""
    base = _film("制服女子たちの放課後", ["甲", "乙"], 115)
    results = {
        "dmm": base.model_copy(update={"runtime": 49}),
        "r18dev:jp": base,
        "javbus": base.model_copy(update={"runtime": 117}),
    }
    judgement = judge_sites(_views(results), witness=_witness(117))
    assert judgement.excluded == {}
    assert set(judgement.demoted) == {"dmm"} and judgement.demoted["dmm"].basis == "file_duration"
    assert judgement.duration["dmm"] is DurationRelation.FAR


def test_near_site_is_neither_excluded_nor_demoted() -> None:
    """STARS-414 / SDDE-733 一类: 差一点不动 (只是片长字段不取它)."""
    base = _film("特典付きの作品タイトル", ["甲"], 134)
    results = {"dmm": base.model_copy(update={"runtime": 110}), "javbus": base}
    judgement = judge_sites(_views(results), witness=_witness(134))
    assert judgement.excluded == {} and judgement.demoted == {}
    assert judgement.duration["dmm"] is DurationRelation.NEAR


def test_unknown_file_duration_changes_nothing() -> None:
    """多段缺段 / 没读到时长 / FC2 没有片长: 与没有证据时完全一致."""
    results = {
        "dmm": lunatics(),
        "r18dev:jp": lunatics(),
        "javlibrary": yonaka(),
        "javbus": yonaka(),
        "javdb": yonaka(),
    }
    with_nothing = judge_sites(_views(results))
    with_unknown = judge_sites(_views(results), witness=_witness(None))
    assert (with_unknown.excluded, with_unknown.disputed, with_unknown.demoted) == (
        with_nothing.excluded,
        with_nothing.disputed,
        with_nothing.demoted,
    )
    assert with_unknown.duration == {}


def test_confirmed_anchor_beats_the_clustering_insurance_only_when_the_cluster_does_not_match_too() -> None:
    """A4: 锚 (dmm 组) 时长吻合、扎堆的三个聚合站不吻合 => 照排; 扎堆站也吻合时时长分不出谁对, 单锚保险照旧 (只记存疑)."""
    other = _film("全く別の作品のタイトルがここに入ります", ["別の女優"], 90, "2019-01-01")
    anchor = _film("本物の作品のタイトルがここに入ります", ["本物の女優"], 120, "2021-05-05")
    far = {"dmm": anchor, "r18dev:jp": anchor, "javlibrary": other, "javbus": other, "javdb": other}
    assert set(judge_sites(_views(far), witness=_witness(120)).excluded) == {"javlibrary", "javbus", "javdb"}
    same_len = {**far, **{k: other.model_copy(update={"runtime": 120}) for k in ("javlibrary", "javbus", "javdb")}}
    judgement = judge_sites(_views(same_len), witness=_witness(120))
    assert judgement.excluded == {} and set(judgement.disputed) == {"javlibrary", "javbus", "javdb"}


def test_matching_duration_does_not_overrule_a_different_title_and_actors() -> None:
    """A7: 时长吻合只解除怀疑, 不跳过站间核对: 标题 / 演员 / 日期判为不同片的站照旧被排除或存疑, 不会因为时长吻合被放过."""
    a = _film("作品Aのタイトルがここに入ります", ["女優A"], 120, "2021-05-05")
    b = _film("作品Bのタイトルがここに入ります", ["女優B"], 120, "2019-01-01")
    judgement = judge_sites(_views({"dmm": a, "r18dev:jp": a, "javbus": b}), witness=_witness(120))
    assert "javbus" in judgement.excluded or "javbus" in judgement.disputed


_REAL = _film("本物の作品のタイトルがここに入ります", ["本物の女優"], 130, "2018-03-30").model_copy(
    update={"studio": "片商甲"}
)
_OLD = _film("昔の睡眠物シリーズ第二巻", ["別の女優"], 120, "2004-05-20").model_copy(update={"studio": "片商乙"})
_REISSUE = _REAL.model_copy(update={"release": "2021-11-03", "studio": "片商丙", "actors": [], "title": None})


@pytest.mark.parametrize(
    ("results", "minutes", "excluded", "held", "basis"),
    [
        pytest.param(
            {"dmm": _REAL, "official": _REAL, "mgstage": _REAL, "r18dev:jp": _OLD},
            132.8,
            {"r18dev"},
            set(),
            "duration_closer",
            id="两群片长都在容差里-明显更接近文件的一群为准",
        ),
        pytest.param(
            {"dmm": _REAL, "official": _REAL, "r18dev:jp": _OLD.model_copy(update={"runtime": 115})},
            134.0,
            {"r18dev"},
            set(),
            "confirmed_anchor",
            id="吻合的权威站分属不同站点组也算已确认锚",
        ),
        pytest.param(
            {"dmm": _REAL, "mgstage": _REAL, "official": _REISSUE},
            130.0,
            {"official"},
            set(),
            "group_majority",
            id="时长分不出-独立站点组多数为准-少数排除",
        ),
        pytest.param(
            {"dmm": _REAL, "mgstage": _REAL, "official": _REISSUE},
            None,
            {"official"},
            set(),
            "group_majority",
            id="文件时长未知也按多数",
        ),
        pytest.param(
            {"dmm": _REAL, "r18dev:jp": _REAL, "official": _REISSUE},
            130.0,
            set(),
            set(),
            "",
            id="同源镜像只算一组-一对一定不下",
        ),
        pytest.param(
            {"dmm": _REAL, "official": _OLD.model_copy(update={"runtime": 130})},
            130.0,
            set(),
            set(),
            "",
            id="两站各执一词且片长相同-整批存疑",
        ),
    ],
)
def test_authority_dispute_is_settled_by_duration_then_by_independent_groups(
    results: dict[str, MediaMetadata], minutes: float | None, excluded: set[str], held: set[str], basis: str
) -> None:
    """权威站之间判为不同片: 先按文件时长 (吻合的锚 / 片长明显更接近), 再按独立站点组多数 (至少两组且严格多, 输家确定排除,
    口径见 ``identity._resolve_authority_conflict``); 都定不下时整批存疑, 不排除."""
    judgement = judge_sites(_views(results), witness=_witness(minutes))
    assert set(judgement.excluded) == excluded
    assert set(judgement.held) == held
    for site in (*excluded, *held):
        ex = judgement.excluded.get(site) or judgement.held[site]
        assert ex.basis == basis and ex.needs_review is (site in held)
    if held:
        assert set(judgement.disputed) >= held and not judgement.settled
        assert not set(judgement.main) & held
    if not excluded and not held:
        assert judgement.disputed and not judgement.settled and judgement.main == ()
