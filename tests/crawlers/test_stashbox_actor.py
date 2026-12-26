"""stash-box 演员来源 (JAVStash / StashDB) 单元测试.

``fixtures/stashbox/*.json`` 是 2026-12-17 从站上取回的原始应答; 翻页与已删除条目没有真实样本, 按 schema 构造.
网络一律用假客户端, 不发真实请求.
"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from amane.aggregate.actor_dup import normalize_id
from amane.config import SiteConfig
from amane.crawlers.actor.models import ActorMetadata
from amane.crawlers.actor.sites.stashbox import (
    JavStashActorCrawler,
    StashDbActorCrawler,
    exact_matches,
    to_metadata,
)
from amane.crawlers.http import HttpClient
from amane.crawlers.stashbox.models import Performer
from amane.enums import ActorGender, SiteName
from amane.net.connectivity import ConnectivityStatus, SkipReason
from amane.plugins.models import SourceCapability
from amane.version import get_version

FIXTURES = Path(__file__).parent / "fixtures" / "stashbox"
_CONFIG = SiteConfig(api_token="test-key", api_user="test-user")


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _javstash(web: AsyncMock, config: SiteConfig | None = _CONFIG) -> JavStashActorCrawler:
    return JavStashActorCrawler(client=HttpClient(web=web), config=config)


def _stashdb(web: AsyncMock, config: SiteConfig | None = _CONFIG) -> StashDbActorCrawler:
    return StashDbActorCrawler(client=HttpClient(web=web), config=config)


def _perf(**kwargs: Any) -> dict[str, Any]:
    """按 schema 构造的档案 (非真实样本)."""
    return {"id": "p1", "name": "Alice", "gender": "FEMALE", "aliases": [], "deleted": False} | kwargs


def _page(count: int, *performers: dict[str, Any]) -> dict[str, Any]:
    return {"data": {"queryPerformers": {"count": count, "performers": list(performers)}}}


# --- 请求 ---


@pytest.mark.asyncio
async def test_request_uses_names_query_and_site_headers(mock_web_client: AsyncMock) -> None:
    """只用 ``names`` 检索 (精确查询与别名过滤在站上不可用), 按名字升序, 凭据与 User-Agent 随头发出."""
    mock_web_client.post_json.return_value = _load("javstash_performer_oda.json")

    await _javstash(mock_web_client).fetch("織田玲子")

    call = mock_web_client.post_json.await_args
    assert call.args[0] == "https://javstash.org/graphql"
    assert call.kwargs["headers"]["ApiKey"] == "test-key"
    assert call.kwargs["headers"]["User-Agent"] == f"amane/{get_version()} (user: test-user)"
    assert call.kwargs["json"]["variables"] == {
        "input": {"names": "織田玲子", "page": 1, "per_page": 25, "sort": "NAME", "direction": "ASC"}
    }
    assert "queryPerformers" in call.kwargs["json"]["query"]
    assert "search" not in call.kwargs["json"]["query"].replace("queryPerformers", "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "reason"),
    [
        (None, "没有设置 api_token"),
        (SiteConfig(), "没有设置 api_token"),
        (SiteConfig(api_token="k"), "没有设置 api_user"),
        (SiteConfig(api_token="k", api_user=" "), "没有设置 api_user"),
    ],
    ids=["无设置", "全空", "缺用户名", "用户名空白"],
)
async def test_missing_credentials_send_nothing(
    config: SiteConfig | None, reason: str, mock_web_client: AsyncMock
) -> None:
    for crawler in (_javstash(mock_web_client, config), _stashdb(mock_web_client, config)):
        assert await crawler.fetch("織田玲子") is None
        assert crawler.not_configured_reason() == reason
        outcome = await crawler.check_connectivity()
        assert (outcome.status, outcome.skip_reason) == (ConnectivityStatus.SKIPPED, SkipReason.MISSING_CREDENTIAL)

    assert mock_web_client.post_json.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", " ", "\u3000"])
async def test_blank_name_sends_nothing(name: str, mock_web_client: AsyncMock) -> None:
    assert await _javstash(mock_web_client).fetch(name) is None
    assert mock_web_client.post_json.await_count == 0


def test_configured_crawler_reports_available(mock_web_client: AsyncMock) -> None:
    assert _javstash(mock_web_client).not_configured_reason() is None


@pytest.mark.parametrize(
    ("crawler_cls", "site", "genders"),
    [
        (JavStashActorCrawler, SiteName.JAVSTASH, {ActorGender.FEMALE}),
        (StashDbActorCrawler, SiteName.STASHDB, {ActorGender.FEMALE, ActorGender.MALE}),
    ],
)
def test_profiles(crawler_cls: type, site: SiteName, genders: set[ActorGender]) -> None:
    profile = crawler_cls.profile()
    assert profile.name == site
    assert profile.capabilities == {SourceCapability.ACTOR_PROFILE}
    assert profile.genders == genders


# --- 精确匹配 ---


@pytest.mark.asyncio
async def test_exact_name_maps_profile(mock_web_client: AsyncMock) -> None:
    """織田玲子: 名字精确命中一人; 只收认得出的外站链接 (DMM / 総合 wiki / r18.dev 不收)."""
    mock_web_client.post_json.return_value = _load("javstash_performer_oda.json")

    meta = await _javstash(mock_web_client).fetch("織田玲子")

    assert meta == ActorMetadata(
        name="織田玲子",
        current_name="織田玲子",
        aliases=["Reiko Oda"],
        gender=ActorGender.FEMALE,
        source_gender="FEMALE",
        birthday="1970-04-06",
        height=165,
        bust=85,
        waist=60,
        hip=87,
        cup="C",
        image_urls=["https://javstash.org/images/b0d548b9-7532-47d3-9531-07df51750630"],
        provider_ids={
            "javstash": "89d9f0c5-d3c1-4953-a06f-9eecb6e52093",
            "twitter": "https://twitter.com/oda_reiko",
            "minnano": "https://www.minnano-av.com/actress145984.html",
        },
        source_url="https://javstash.org/performers/89d9f0c5-d3c1-4953-a06f-9eecb6e52093",
    )


@pytest.mark.asyncio
async def test_same_name_twice_is_not_guessed(mock_web_client: AsyncMock) -> None:
    """高瀬りな在站上有两个同名档案: 不猜, 记日志."""
    mock_web_client.post_json.return_value = _load("javstash_performer_takase_twice.json")

    with capture_logs() as logs:
        assert await _javstash(mock_web_client).fetch("高瀬りな") is None

    assert any(e["event"] == "several performers match the name exactly, skipped" for e in logs)
    assert mock_web_client.post_json.await_count == 1


@pytest.mark.asyncio
async def test_fuzzy_results_without_exact_match(mock_web_client: AsyncMock) -> None:
    """MIU 的模糊结果里没有名字或别名精确相同的档案: 不回退首条."""
    mock_web_client.post_json.return_value = _load("javstash_performer_miu_none.json")

    assert await _javstash(mock_web_client).fetch("MIU") is None
    assert mock_web_client.post_json.await_count == 1


@pytest.mark.asyncio
async def test_transgender_female_maps_to_female_and_keeps_raw_label(mock_web_client: AsyncMock) -> None:
    """七瀬真琴在站上标 TRANSGENDER_FEMALE: 性别按女, 原始标签另存供变性标记使用 (取自 25 条模糊结果的真实页)."""
    mock_web_client.post_json.return_value = _load("javstash_performer_makoto_page.json")

    meta = await _javstash(mock_web_client).fetch("七瀬真琴")

    assert meta is not None
    assert (meta.name, meta.gender, meta.source_gender) == ("七瀬真琴", ActorGender.FEMALE, "TRANSGENDER_FEMALE")
    assert mock_web_client.post_json.await_count == 1


@pytest.mark.asyncio
async def test_alias_match_hits(mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.return_value = _page(1, _perf(name="織田玲子", aliases=["Reiko Oda"]))

    meta = await _javstash(mock_web_client).fetch("reiko oda")

    assert meta is not None and meta.name == "織田玲子"


@pytest.mark.asyncio
async def test_second_page_only_when_first_has_no_match_and_more_exist(mock_web_client: AsyncMock) -> None:
    """没命中且总数超过一页时再取第 2 页 (构造的应答)."""
    first = _page(40, *[_perf(id=f"o{i}", name=f"Other {i}") for i in range(25)])
    second = _page(40, _perf(id="target", name="Target"))
    mock_web_client.post_json.side_effect = [first, second]

    meta = await _stashdb(mock_web_client).fetch("Target")

    assert meta is not None and meta.provider_ids["stashdb"] == "target"
    pages = [c.kwargs["json"]["variables"]["input"]["page"] for c in mock_web_client.post_json.await_args_list]
    assert pages == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "expected_calls"),
    [
        (_page(3, _perf(name="Other")), 1),
        (_page(25, *[_perf(id=f"o{i}", name=f"Other {i}") for i in range(25)]), 1),
        (_page(80, *[_perf(id=f"o{i}", name=f"Other {i}") for i in range(25)]), 2),
    ],
    ids=["总数未超一页", "恰好一页", "超过一页取第二页后停"],
)
async def test_page_limit(first: dict[str, Any], expected_calls: int, mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.side_effect = [first, _page(80, _perf(name="Nobody"))] + [_page(80)] * 3

    assert await _stashdb(mock_web_client).fetch("Target") is None
    assert mock_web_client.post_json.await_count == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"errors": [{"message": "boom"}], "data": None},
        {"data": None},
        {"data": {"queryPerformers": {"count": 1, "performers": [{"id": 7}]}}},
        "<html>gateway</html>",
    ],
    ids=["errors", "data 为空", "结构不符", "非 JSON 对象"],
)
async def test_graphql_errors_and_bad_payloads_are_misses(payload: object, mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.return_value = payload

    with capture_logs() as logs:
        assert await _stashdb(mock_web_client).fetch("Alice") is None

    assert [e for e in logs if e["log_level"] == "warning"]


# --- 映射 ---

EXACT_CASES: list[tuple[str, list[dict[str, Any]], str, list[str]]] = [
    ("名字", [_perf()], "Alice", ["p1"]),
    ("忽略大小写与全半角", [_perf()], "ＡＬＩＣＥ", ["p1"]),
    ("别名", [_perf(aliases=["Ally"])], "ally", ["p1"]),
    ("已删除不算", [_perf(deleted=True)], "Alice", []),
    ("已删除与未删除并存", [_perf(id="old", deleted=True), _perf(id="new")], "Alice", ["new"]),
    ("包含不等于精确", [_perf(name="Alice Smith")], "Alice", []),
    ("空名字", [_perf(name="")], "", []),
    ("两个同名", [_perf(id="a"), _perf(id="b")], "Alice", ["a", "b"]),
    ("一个名字一个别名", [_perf(id="a"), _perf(id="b", name="Other", aliases=["Alice"])], "Alice", ["a", "b"]),
]


@pytest.mark.parametrize(("label", "raw", "name", "expected"), EXACT_CASES, ids=[c[0] for c in EXACT_CASES])
def test_exact_matches(label: str, raw: list[dict[str, Any]], name: str, expected: list[str]) -> None:
    performers = [Performer.model_validate(p) for p in raw]
    assert [p.id for p in exact_matches(performers, name)] == expected


MAPPING_CASES: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
    ("男性", _perf(gender="MALE"), {"gender": ActorGender.MALE, "source_gender": "MALE"}),
    (
        "跨性别男性不判性别但留标签",
        _perf(gender="TRANSGENDER_MALE"),
        {"gender": None, "source_gender": "TRANSGENDER_MALE"},
    ),
    ("非二元", _perf(gender="NON_BINARY"), {"gender": None, "source_gender": "NON_BINARY"}),
    ("性别为空", _perf(gender=None), {"gender": None, "source_gender": None}),
    ("完整生日", _perf(birth_date="1990-05-17"), {"birthday": "1990-05-17"}),
    ("只有年月不要", _perf(birth_date="1990-05"), {"birthday": None}),
    ("只有年份不要", _perf(birth_date="1990"), {"birthday": None}),
    ("不存在的日期不要", _perf(birth_date="1990-02-30"), {"birthday": None}),
    ("生日为空", _perf(birth_date=None), {"birthday": None}),
    (
        "三围与身高",
        _perf(height=170, band_size=88, waist_size=58, hip_size=90, cup_size="E"),
        {"height": 170, "bust": 88, "waist": 58, "hip": 90, "cup": "E"},
    ),
    (
        "零值与缺失不写",
        _perf(height=0, band_size=0, waist_size=None, cup_size=""),
        {"height": None, "bust": None, "waist": None, "hip": None, "cup": None},
    ),
    ("只有年份的消歧义不是一句话介绍", _perf(disambiguation="(1990)"), {"tagline": None}),
    (
        "别名去重并去掉与名字相同的",
        _perf(aliases=["Alice", "Ally", "Ally", "ＡＬＬＹ2"]),
        {"aliases": ["Ally", "ALLY2"]},
    ),
    (
        "图片按面积降序并去重",
        _perf(
            images=[
                {"url": "https://x/small", "width": 10, "height": 10},
                {"url": "https://x/big", "width": 500, "height": 800},
                {"url": "https://x/big", "width": 500, "height": 800},
                {"url": "https://x/mid", "width": 100, "height": 100},
                {"url": "https://x/unknown"},
            ]
        ),
        {"image_urls": ["https://x/big", "https://x/mid", "https://x/small", "https://x/unknown"]},
    ),
    (
        "外站链接只收认得出的并取第一条",
        _perf(
            urls=[
                {"url": "https://www.wikidata.org/wiki/Q1", "site": {"name": "Wikidata"}},
                {"url": "https://www.wikidata.org/wiki/Q2", "site": {"name": "Wikidata"}},
                {"url": "https://x.com/alice", "site": {"name": "Twitter"}},
                {"url": "https://video.dmm.co.jp/av/list/?actress=1", "site": {"name": "DMM/FANZA"}},
                {"url": "not a url"},
            ]
        ),
        {
            "provider_ids": {
                "stashdb": "p1",
                "wikidata": "https://www.wikidata.org/wiki/Q1",
                "twitter": "https://x.com/alice",
            }
        },
    ),
    ("没有 ID 没有来源页", _perf(id=None), {"provider_ids": {}, "source_url": None}),
]


@pytest.mark.parametrize(("label", "raw", "expected"), MAPPING_CASES, ids=[c[0] for c in MAPPING_CASES])
def test_to_metadata(label: str, raw: dict[str, Any], expected: dict[str, Any]) -> None:
    meta = to_metadata(Performer.model_validate(raw), own_key="stashdb", host="stashdb.org")

    assert meta is not None
    assert meta.current_name == meta.name == "Alice"
    for field, value in expected.items():
        assert getattr(meta, field) == value, field


def test_xslist_link_becomes_its_page_number() -> None:
    meta = to_metadata(
        Performer.model_validate(_perf(urls=[{"url": "https://xslist.org/en/model/999.html"}])),
        own_key="stashdb",
        host="stashdb.org",
    )
    assert meta is not None and normalize_id("xslist", meta.provider_ids["xslist"]) == "999"


def test_to_metadata_without_name_is_none() -> None:
    assert to_metadata(Performer.model_validate(_perf(name="  ")), own_key="stashdb", host="stashdb.org") is None


def test_source_gender_not_serialized_when_empty() -> None:
    """其它来源的快照形态不变."""
    assert "source_gender" not in ActorMetadata(name="A").model_dump()
    assert ActorMetadata(name="A", source_gender="MALE").model_dump()["source_gender"] == "MALE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["織田玲子", "あいだゆあ", "ｱｲﾀﾞ", "Ai 七瀬"], ids=["汉字", "平假名", "半角片假名", "混写"]
)
async def test_stashdb_skips_japanese_names(name: str, mock_web_client: AsyncMock) -> None:
    """StashDB 只给欧美演员用: 日文名不发请求."""
    assert await _stashdb(mock_web_client).fetch(name) is None
    assert mock_web_client.post_json.await_count == 0


@pytest.mark.asyncio
async def test_stashdb_queries_latin_names(mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.return_value = _page(0)
    assert await _stashdb(mock_web_client).fetch("Riley Reid") is None
    assert mock_web_client.post_json.await_count == 1
