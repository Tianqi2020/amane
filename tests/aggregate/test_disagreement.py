"""测试字段级比对记录: 取值站之外有多数站彼此一致却与取值不同时只记录, 不改值."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from tests.aggregate.test_engine import MockCrawler

N = "STARS-710"
TITLE = "途中入社した会社の出張で中年オジサン上司と温泉旅館で相部屋に…遠距離恋愛中の彼氏がいるのに寝取られSEXにハマってしまい"


def _site(**kw: object) -> MediaMetadata:
    base: dict[str, object] = {
        "number": N,
        "title": TITLE,
        "release": "2022-12-08",
        "runtime": 135,
        "actors": ["浜辺栞帆"],
        "studio": "SODクリエイト",
        "publisher": "SOD star",
        "directors": ["犬神涼"],
    }
    base.update(kw)
    return MediaMetadata.model_validate(base)


def stars710() -> dict[str, MediaMetadata]:
    """dmm 138 分, 其余五站 135 分 (开发版库里 STARS-710 的各站时长)."""
    return {
        "dmm": _site(runtime=138, release_digital="2022-11-29", release_physical="2022-12-08", publisher="SODSTAR"),
        "r18dev": _site(),
        "mgstage": _site(publisher="SODSTAR"),
        "javlibrary": _site(studio="SOD Create"),
        "javbus": _site(publisher="SODstar"),
        "official": _site(studio="SOD"),
    }


async def _run(data: dict[str, MediaMetadata], order: list[str]):
    crawlers = {site: MockCrawler(meta) for site, meta in data.items()}
    return await aggregate(SearchQuery(N), crawlers, defaultdict(lambda: list(order)))


@pytest.mark.asyncio
async def test_runtime_majority_recorded_value_unchanged() -> None:
    result = await _run(stars710(), ["dmm", "r18dev", "mgstage", "javlibrary", "javbus", "official"])
    assert result.metadata.runtime == 138
    assert result.field_sources["runtime"] == "dmm"
    assert [d["field"] for d in result.field_disagreements] == ["runtime"]
    item = result.field_disagreements[0]
    assert item["chosen_site"] == "dmm"
    assert item["chosen"] == 138
    assert item["majority"] == {
        "value": 135,
        "sites": ["mgstage", "javlibrary", "javbus", "official"],
    }  # r18dev 与 dmm 数据同源, 不算独立来源
    assert item["values"]["dmm"] == 138
    assert item["values"]["javbus"] == 135


@pytest.mark.asyncio
async def test_same_group_sites_do_not_count_as_a_majority() -> None:
    """多数按独立站点组计票: 与取值站同组的站 (dmm 与 r18dev 同源) 不参与, 剩一个独立站不够 MIN_MAJORITY_SITES."""
    data = stars710()
    data["r18dev"] = _site(runtime=135)
    data["mgstage"] = _site(runtime=135)
    result = await _run(
        {k: v for k, v in data.items() if k in ("dmm", "r18dev", "mgstage")}, ["dmm", "r18dev", "mgstage"]
    )
    assert result.field_disagreements == []


@pytest.mark.asyncio
async def test_single_dissenting_site_not_recorded() -> None:
    data = stars710()
    data["mgstage"] = _site(runtime=120)
    result = await _run({k: v for k, v in data.items() if k in ("dmm", "mgstage")}, ["dmm", "mgstage"])
    assert result.field_disagreements == []


@pytest.mark.asyncio
async def test_two_sites_agreeing_with_each_other_but_not_chosen() -> None:
    data = {
        "dmm": _site(studio="SODクリエイト"),
        "javbus": _site(studio="SOD Create"),
        "javlibrary": _site(studio="SOD Create"),
    }
    result = await _run(data, ["dmm", "javbus", "javlibrary"])
    assert result.metadata.studio == "SODクリエイト"
    item = next(d for d in result.field_disagreements if d["field"] == "studio")
    assert item["majority"]["sites"] == ["javbus", "javlibrary"]


@pytest.mark.asyncio
async def test_release_within_60_days_agrees_and_actor_alias_agrees() -> None:
    data = {
        "dmm": _site(release="2022-12-08", actors=["ミュウ"]),
        "r18dev": _site(release="2022-12-29", actors=["ミュウ（夏目ミュウ）"]),
        "mgstage": _site(release="2022-11-29", actors=["ミュウ"]),
    }
    result = await _run(data, ["dmm", "r18dev", "mgstage"])
    assert result.field_disagreements == []


@pytest.mark.asyncio
async def test_excluded_site_does_not_vote() -> None:
    """被身份核对排除的站不参与多数."""
    other = _site(
        title="MIDV-023 Angel Kiss ビアンたちの愛情物語8",
        release="2010-02-18",
        runtime=89,
        actors=["ミュウ"],
        studio="グラフィティジャパン",
    )
    data = {"dmm": _site(), "r18dev": _site(), "mgstage": _site(), "javbus": other, "javlibrary": other}
    result = await _run(data, ["dmm", "r18dev", "mgstage", "javbus", "javlibrary"])
    assert {i["site"] for i in result.excluded_sources} == {"javbus", "javlibrary"}
    assert result.field_disagreements == []


def _mgs_edition(mgs_runtime: int, mgs_title: str) -> dict[str, MediaMetadata]:
    """MGS 版比别家长 (加了おまけ映像), 其余四站是普通版 135 分."""
    return {
        "mgstage": _site(runtime=mgs_runtime, title=mgs_title),
        "dmm": _site(),
        "r18dev": _site(),
        "javlibrary": _site(studio="SOD Create"),
        "official": _site(studio="SOD"),
    }


@pytest.mark.parametrize(
    ("mgs_runtime", "mgs_title", "file_minutes", "source", "runtime_disagrees"),
    [
        # 文件就是 MGS 版: 取值与文件贴合, 普通版的 135 不算多数
        (150, TITLE + "【MGSだけのおまけ映像付き+15分】", 150.2, "mgstage", False),
        # MGS 版没有加长标记, 靠文件片长认出: 同样不记
        (150, TITLE, 150.0, "mgstage", False),
        # 文件时长未知, MGS 标题带加长标记: 按普通版取, 与普通版一致
        (150, TITLE + "【MGSだけのおまけ映像付き+15分】", None, "dmm", False),
        # 文件时长未知、标题也没有版次标记, 只差 5 分: 判不出版次, 照旧记录
        (140, TITLE, None, "mgstage", True),
    ],
)
@pytest.mark.asyncio
async def test_runtime_is_compared_within_the_same_edition(
    mgs_runtime: int, mgs_title: str, file_minutes: float | None, source: str, runtime_disagrees: bool
) -> None:
    crawlers = {site: MockCrawler(meta) for site, meta in _mgs_edition(mgs_runtime, mgs_title).items()}
    order = ["mgstage", "dmm", "r18dev", "javlibrary", "official"]
    query = SearchQuery(N, file_duration=FileDuration(file_minutes * 60, 10, 5) if file_minutes is not None else None)
    result = await aggregate(query, crawlers, defaultdict(lambda: list(order)))
    assert result.field_sources["runtime"] == source
    assert ("runtime" in [d["field"] for d in result.field_disagreements]) is runtime_disagrees
