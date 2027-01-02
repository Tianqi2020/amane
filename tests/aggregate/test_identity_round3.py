"""身份核对第三轮: 纳入要求至少一个正面维度 (BUG-004 / QBD-002); 再贩页是同片不同发行 (URFD); 文件不像任何商品时不断定特典版 (ABP-539);
AI 重制版页不进外部编号 / 评分 (NSPS-543)."""

from types import SimpleNamespace

import pytest

from amane.aggregate.edition_decision import EditionFacts, decide
from amane.aggregate.identity import NO_POSITIVE_DIMENSION, FileWitness, build_views, judge_sites
from amane.crawlers.models import MediaMetadata
from amane.handlers.rule_rerun import lost_refs
from amane.lineage.recompute import site_states
from tests.aggregate.moon_data import NUMBER, file_duration

TITLE = "作品アルファのタイトルがここに入ります"


def _film(**kw: object) -> MediaMetadata:
    base: dict[str, object] = {"number": NUMBER, "title": TITLE, "actors": ["女優アルファ"], "release": "2021-05-05"}
    return MediaMetadata.model_validate({**base, **kw})


def test_site_with_no_positive_dimension_is_held_not_admitted() -> None:
    """javbus 只有片长 (差 4 分钟, 在容差内): 不冲突但没有任何正面印证 -> held, 不进主群."""
    results = {
        "dmm": _film(runtime=130, studio="甲社"),
        "r18dev": _film(runtime=130, studio="甲社"),
        "javdb": _film(runtime=130),
        "javbus": MediaMetadata.model_validate({"number": NUMBER, "title": "", "runtime": 126}),
    }
    views = build_views(list(results.items()))
    j = judge_sites(views, witness=FileWitness(file_duration=file_duration(130.5)))
    assert "javbus" in j.held and j.held["javbus"].basis == NO_POSITIVE_DIMENSION
    assert "javbus" not in j.main and "javbus" not in j.excluded


def test_site_close_to_file_duration_is_not_held() -> None:
    """文件片长与站的片长只差 1 分钟: 文件本身就是正面印证."""
    results = {
        "dmm": _film(runtime=130, studio="甲社"),
        "r18dev": _film(runtime=130, studio="甲社"),
        "javbus": MediaMetadata.model_validate({"number": NUMBER, "title": "", "runtime": 129}),
    }
    j = judge_sites(build_views(list(results.items())), witness=FileWitness(file_duration=file_duration(129.5)))
    assert "javbus" not in j.held


def test_reissue_page_stays_in_main_group_as_reissue() -> None:
    """prestige 的再贩页只差日期和片商 (片长相同): 不排除, 留在主群并标成再贩页; 日期 / 片商一致的 dmm 与 mgstage 照旧是锚."""
    results = {
        "dmm": _film(runtime=100, studio="甲社", release="2019-01-01"),
        "mgstage": _film(runtime=100, studio="甲社", release="2019-01-01"),
        "prestige": _film(runtime=100, studio="乙社", release="2022-08-23", title="新装版 特別なタイトルの別表記"),
    }
    j = judge_sites(build_views(list(results.items())))
    assert "prestige" not in j.excluded
    assert "prestige" in j.main and "prestige" in j.reissue
    assert {"dmm", "mgstage"} <= set(j.main)


def test_different_film_with_other_runtime_is_still_excluded() -> None:
    """日期不同、片长也不同的权威站是另一部片: 照旧排除, 不当再贩页."""
    results = {
        "dmm": _film(runtime=100, studio="甲社", release="2019-01-01"),
        "mgstage": _film(runtime=100, studio="甲社", release="2019-01-01"),
        "prestige": _film(runtime=140, studio="乙社", release="2022-08-23"),
    }
    j = judge_sites(build_views(list(results.items())))
    assert "prestige" in j.excluded and not j.reissue


def _snap(title: str, runtime: int, release: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number="X-1", title=title, runtime=runtime, release=release, **kw)  # type: ignore[arg-type]


def test_file_matching_no_product_is_left_undecided() -> None:
    """ABP-539: 普通版 204 / 200 分、特典版 270 分, 文件 236 分: 不像任何一个商品, 不断定特典版 (版次待定, 按普通版取)."""
    snapshots = {
        "dmm": _snap("タイトル", 204, "2016-11-25"),
        "r18dev": _snap("タイトル", 204, "2016-11-25"),
        "javbus": _snap("タイトル", 204, "2016-11-25"),
        "mgstage": _snap("タイトル【MGSだけのおまけ映像付き+30分】", 270, "2016-11-25"),
    }
    decision = decide(snapshots, EditionFacts(seconds=236.5 * 60))
    assert decision.target.value == "standard"
    assert decision.undecided
    assert "mgstage" in decision.demoted


def test_file_matching_special_runtime_is_still_special() -> None:
    snapshots = {
        "dmm": _snap("タイトル", 204, "2016-11-25"),
        "r18dev": _snap("タイトル", 204, "2016-11-25"),
        "javbus": _snap("タイトル", 204, "2016-11-25"),
        "mgstage": _snap("タイトル【MGSだけのおまけ映像付き+30分】", 270, "2016-11-25"),
    }
    decision = decide(snapshots, EditionFacts(seconds=270 * 60))
    assert decision.target.value == "special"
    assert not decision.undecided


class _Crawler:
    def __init__(self, result: MediaMetadata) -> None:
        self._result = result

    async def fetch(self, query: object, options: object = None) -> MediaMetadata:
        return self._result


@pytest.mark.asyncio
async def test_ai_remaster_page_stays_out_of_ids_scores_and_links() -> None:
    """NSPS-543: javdb 是 AI 重制版页 (标题带【AIリマスター版】): 只作同片参考, 外部编号 / 评分 / 来源链接用原版的."""
    from amane.aggregate import aggregate, compile_priority
    from amane.crawlers.models import SearchQuery
    from amane.enums import SiteName

    def page(title: str, url: str, score: float, ident: str) -> MediaMetadata:
        return MediaMetadata.model_validate(
            {
                "number": "NSPS-543",
                "title": title,
                "actors": ["女優アルファ"],
                "runtime": 335,
                "release": "2017-02-13",
                "source_url": url,
                "score": score,
                "score_max": 5.0,
                "external_id": ident,
            }
        )

    crawlers = {
        str(SiteName.JAVLIBRARY): _Crawler(page("リアル映像 婦女暴行", "http://jl/x", 4.0, "jl1")),
        str(SiteName.JAVBUS): _Crawler(page("リアル映像 婦女暴行", "http://bus/x", 3.5, "bus1")),
        str(SiteName.JAVDB): _Crawler(page("【AIリマスター版】リアル映像 婦女暴行", "http://db/x", 4.8, "db1")),
    }
    result = await aggregate(
        SearchQuery("NSPS-543"), crawlers, compile_priority([SiteName.JAVLIBRARY, SiteName.JAVBUS, SiteName.JAVDB], {})
    )
    meta = result.metadata
    assert "javdb" not in meta.source_urls and "javdb" not in meta.external_ids
    assert {item.site for item in meta.scores} == {"javlibrary", "javbus"}
    # (fork, Q559) 去掉是有意的: 记下来, 重算的「链接变少」检查认得出, 不扣下
    assert result.remaster_dropped == ["javdb"]
    outcome = SimpleNamespace(
        excluded=[],
        held=[],
        disputed=[],
        demoted=[],
        rescue_accepted=[],
        rescue_report=[],
        remaster_dropped=result.remaster_dropped,
    )
    detail = {
        "source_urls": {
            "stored": {"javdb": "http://db/x", "javbus": "http://bus/x"},
            "candidate": {"javbus": "http://bus/x"},
        }
    }
    assert lost_refs(detail, ["source_urls"], site_states(outcome)) == []


def test_remaster_refs_recorded_early_are_dropped_at_the_end() -> None:
    """(fork, Q325) 兜底站装配前记下的重制版链接, 收尾时按同一口径去掉; 只有重制版一条时保留."""
    from amane.aggregate.engine import _drop_remaster_refs
    from amane.crawlers.editions import EditionKind

    edition = SimpleNamespace(target=None, kinds={"javdb": EditionKind.REMASTER})
    links = {"javdb": "http://db/x", "javbus": "http://bus/x"}
    result = SimpleNamespace(external_ids={"javdb": "db1"}, source_urls=dict(links))
    _drop_remaster_refs(SimpleNamespace(edition=edition, result=result))  # type: ignore[arg-type]
    assert result.source_urls == {"javbus": "http://bus/x"}
    assert result.external_ids == {"javdb": "db1"}


@pytest.mark.parametrize(
    ("title", "runtime", "dmm_tags", "dropped"),
    [
        ("ど田舎の夏 隣の美人奥さん", 116, ["単体作品", "巨乳"], True),
        ("ど田舎の夏 BEST", 116, ["単体作品"], False),
        ("ど田舎の夏 隣の美人奥さん", 283, ["単体作品"], False),
        ("ど田舎の夏 隣の美人奥さん", 116, ["ベスト・総集編"], False),
        ("ど田舎の夏 隣の美人奥さん", 116, [], False),
    ],
)
def test_compilation_tag_from_the_official_site_alone(
    title: str, runtime: int, dmm_tags: list[str], dropped: bool
) -> None:
    """(fork, Q603) SSNI-987: 只有官网标了总集编, DMM 的分类里没有."""
    from amane.aggregate.engine import _without_lone_compilation

    official = MediaMetadata(number="SSNI-987", title=title, runtime=runtime, tags=["ベスト・総集編", "巨乳"])
    dmm = MediaMetadata(number="SSNI-987", title=title, tags=dmm_tags)
    out = _without_lone_compilation(official, "official", {"official": official, "dmm": dmm})
    assert out.tags == (["巨乳"] if dropped else ["ベスト・総集編", "巨乳"])
