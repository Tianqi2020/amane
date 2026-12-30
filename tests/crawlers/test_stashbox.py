"""stash-box 影片来源 (JAVStash / StashDB) 与共用客户端的单元测试.

``fixtures/stashbox/*.json`` 是 2026-12-17 从站上取回的原始应答 (只含站上数据, 不含凭据);
欧美日期号没有真实样本, 相关用例的应答按 schema 构造, 用例名写明.
网络一律用假客户端, 不发真实请求.
"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from amane.config import SiteConfig
from amane.config.manager import _DEFAULT_CONTENT_ROUTES, _SITE_CONFIG_DEFAULTS
from amane.config.proxy_exits import SITES_WITHOUT_EXIT_SCOPE
from amane.connections.log import connection_log
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FileDuration, FilmActor, SearchQuery
from amane.crawlers.sites.stashbox import (
    JavStashCrawler,
    StashDbCrawler,
    actor_of,
    code_candidates,
    runtime_minutes,
)
from amane.crawlers.stashbox import StashBoxClient, StashBoxQueryRejected, user_agent, validate_query
from amane.crawlers.stashbox.client import PERFORMERS_QUERY, SCENES_QUERY
from amane.crawlers.stashbox.models import Appearance
from amane.enums import ActorGender, SiteName
from amane.net.connectivity import ConnectivityOutcome, ConnectivityStatus, SkipReason
from amane.net.errors import FailureReason, SourceError
from amane.net.proxy_pool import _ACCOUNT_SITES, _takes_default_exits
from amane.parsing import ContentType
from amane.version import get_version

FIXTURES = Path(__file__).parent / "fixtures" / "stashbox"
_KEY = "test-key"
_USER = "test-user"
_CONFIG = SiteConfig(api_token=_KEY, api_user=_USER)


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _javstash(web: AsyncMock, config: SiteConfig | None = _CONFIG) -> JavStashCrawler:
    return JavStashCrawler(client=HttpClient(web=web), config=config)


def _stashdb(web: AsyncMock, config: SiteConfig | None = _CONFIG) -> StashDbCrawler:
    return StashDbCrawler(client=HttpClient(web=web), config=config)


def _page(*scenes: dict[str, Any]) -> dict[str, Any]:
    return {"data": {"queryScenes": {"count": len(scenes), "scenes": list(scenes)}}}


def _scene(
    scene_id: str,
    *,
    title: str = "",
    code: str | None = None,
    studio: str = "",
    parent: str | None = None,
    date: str = "2023-10-17",
    duration: int | None = None,
    fingerprints: list[dict[str, Any]] | None = None,
    deleted: bool = False,
) -> dict[str, Any]:
    """按 schema 构造的场景 (非真实样本)."""
    return {
        "id": scene_id,
        "title": title,
        "code": code,
        "release_date": date,
        "duration": duration,
        "deleted": deleted,
        "studio": {"id": f"studio-{studio}", "name": studio, "parent": {"name": parent} if parent else None},
        "tags": [],
        "performers": [],
        "fingerprints": fingerprints or [],
    }


# --- 请求前校验 ---

_ALLOWED = [
    SCENES_QUERY,
    PERFORMERS_QUERY,
    '{ queryScenes(input: {code: {value: "A-1", modifier: EQUALS}}) { count } }',
    'query { alias: queryPerformers(input: {names: "mutation searchScenes"}) { count } }',
    '# searchScenes 只在注释里\nquery Q { queryScenes(input: {title: "mutation"}) { count } }',
    "query Q($input: SceneQueryInput!) @cached(ttl: 1) { queryScenes(input: $input) { count } }",
]

_REJECTED = [
    ("searchScenes", 'query { searchScenes(term: "a") { id } }'),
    ("searchPerformers", 'query { searchPerformers(term: "a") { id } }'),
    ("searchScene 别名", 'query { x: searchScene(term: "a") { id } }'),
    ("searchPerformer", 'query { searchPerformer(term: "a") { id } }'),
    ("mutation", "mutation { sceneCreate(input: {}) { id } }"),
    ("mutation 别名伪装", "mutation M { queryScenes(input: {}) { count } }"),
    ("subscription", "subscription { queryScenes(input: {}) { count } }"),
    ("__schema", "query { __schema { types { name } } }"),
    ("__type", 'query { __type(name: "Scene") { name } }'),
    ("别名指向 search", 'query { queryScenes: searchScenes(term: "a") { count } }'),
    ("根字段不在白名单", 'query { findScene(id: "1") { id } }'),
    ("白名单与非白名单混合", 'query { queryScenes(input: {}) { count } findPerformer(id: "1") { id } }'),
    ("第二个操作", 'query A { queryScenes(input: {}) { count } } query B { findScene(id: "1") { id } }'),
    ("片段展开", "query { queryScenes(input: {}) { ...F } } fragment F on QueryScenesResultType { count }"),
    ("没有根选择集", "query Q"),
    ("花括号不成对", "query { queryScenes(input: {}) { count }"),
    ("圆括号不成对", "query { queryScenes(input: { count }"),
    ("空查询", ""),
    ("空选择集", "query { }"),
    ("无法识别的字符", "query { queryScenes ` }"),
]


@pytest.mark.parametrize("query", _ALLOWED)
def test_validate_query_allows_whitelisted_roots(query: str) -> None:
    validate_query(query)


@pytest.mark.parametrize(("label", "query"), _REJECTED, ids=[label for label, _ in _REJECTED])
def test_validate_query_rejects(label: str, query: str) -> None:
    with pytest.raises(StashBoxQueryRejected):
        validate_query(query)


@pytest.mark.asyncio
@pytest.mark.parametrize(("label", "query"), _REJECTED, ids=[label for label, _ in _REJECTED])
async def test_client_rejects_before_sending(label: str, query: str, mock_web_client: AsyncMock) -> None:
    """被拒的查询不得产生任何请求."""
    api = StashBoxClient(
        HttpClient(web=mock_web_client), endpoint="https://javstash.org/graphql", api_key=_KEY, user=_USER, site="x"
    )

    with pytest.raises(StashBoxQueryRejected):
        await api.execute(query, {})

    assert mock_web_client.post_json.await_count == 0


# --- 请求形态 ---


@pytest.mark.asyncio
async def test_request_headers_carry_credentials(mock_web_client: AsyncMock) -> None:
    """User-Agent 为 ``amane/<版本> (user: <用户名>)``, 凭据放在 ApiKey 头."""
    mock_web_client.post_json.return_value = _page()

    await _javstash(mock_web_client).fetch(SearchQuery(number="ABP-123"))

    call = mock_web_client.post_json.await_args
    assert call.args[0] == "https://javstash.org/graphql"
    assert call.kwargs["headers"]["ApiKey"] == _KEY
    assert call.kwargs["headers"]["User-Agent"] == f"amane/{get_version()} (user: {_USER})"
    assert call.kwargs["json"]["variables"] == {
        "input": {"code": {"value": "ABP-123", "modifier": "EQUALS"}, "page": 1, "per_page": 25}
    }
    validate_query(call.kwargs["json"]["query"])


def test_user_agent_spelling() -> None:
    assert user_agent("someone") == f"amane/{get_version()} (user: someone)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        None,
        SiteConfig(),
        SiteConfig(api_token=_KEY),
        SiteConfig(api_user=_USER),
        SiteConfig(api_token="  ", api_user=_USER),
        SiteConfig(api_token=_KEY, api_user=""),
    ],
    ids=["无设置", "全空", "缺用户名", "缺 key", "key 全空白", "用户名为空串"],
)
async def test_missing_credentials_send_nothing(config: SiteConfig | None, mock_web_client: AsyncMock) -> None:
    for crawler in (_javstash(mock_web_client, config), _stashdb(mock_web_client, config)):
        assert await crawler.fetch(SearchQuery(number="ABP-123", file_hash="0123456789abcdef")) is None
        outcome = await crawler.check_connectivity()
        assert outcome.status is ConnectivityStatus.SKIPPED
        assert outcome.skip_reason is SkipReason.MISSING_CREDENTIAL

    assert mock_web_client.post_json.await_count == 0


@pytest.mark.asyncio
async def test_connectivity_probes_site_root_with_user_agent(
    mock_web_client: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpClient(web=mock_web_client)
    check = AsyncMock(return_value=ConnectivityOutcome.ok("https://stashdb.org/", 200))
    monkeypatch.setattr(client, "check", check)

    await StashDbCrawler(client=client, config=_CONFIG).check_connectivity()

    assert check.await_args is not None
    assert check.await_args.args == ("https://stashdb.org/",)
    assert check.await_args.kwargs["headers"] == {"User-Agent": f"amane/{get_version()} (user: {_USER})"}
    assert mock_web_client.post_json.await_count == 0


# --- 站点默认与路由 ---


@pytest.mark.parametrize("site", [SiteName.JAVSTASH, SiteName.STASHDB])
def test_site_defaults_stay_under_sixty_per_minute(site: SiteName) -> None:
    defaults = _SITE_CONFIG_DEFAULTS[site]
    assert defaults["max_concurrency"] == 1
    assert defaults["rate_limit"] * 60 <= 60
    assert defaults["rate_limit"] == pytest.approx(40 / 60)


@pytest.mark.parametrize(
    ("content_type", "site", "expected"),
    [
        (ContentType.CENSORED, SiteName.JAVSTASH, True),
        (ContentType.AMATEUR, SiteName.JAVSTASH, True),
        (ContentType.UNCENSORED, SiteName.JAVSTASH, True),
        (ContentType.WESTERN, SiteName.STASHDB, True),
        (ContentType.WESTERN, SiteName.JAVSTASH, False),
        (ContentType.CENSORED, SiteName.STASHDB, False),
        (ContentType.FC2, SiteName.JAVSTASH, False),
    ],
)
def test_default_routes(content_type: ContentType, site: SiteName, expected: bool) -> None:
    routes = _DEFAULT_CONTENT_ROUTES[content_type]
    assert (site in routes) is expected
    if expected:
        assert routes[-1] == site


# --- 映射 ---


@pytest.mark.asyncio
async def test_map_scene_without_performers(mock_web_client: AsyncMock) -> None:
    """AKA-032: 无出演者; ``※`` 开头的编辑标记不是标签; 不产出简介与图片."""
    mock_web_client.post_json.return_value = _load("javstash_scene_aka032.json")

    meta = await _javstash(mock_web_client).fetch(SearchQuery(number="AKA-032"))

    assert meta is not None
    assert (meta.number, meta.title, meta.studio, meta.release, meta.runtime) == (
        "AKA-032",
        "シロウト制服美人 05",
        "赤まむし",
        "2017-03-17",
        None,
    )
    assert meta.directors == ["みちるサン"]
    assert meta.tags == ["3P・4P", "潮吹き", "ごっくん", "ぶっかけ", "OL", "制服", "サンプル動画", "素人"]
    assert meta.actors == []
    assert meta.external_id == "1eb9cb63-607b-4263-921b-a324e57b7683"
    assert meta.source_url == "https://javstash.org/scenes/1eb9cb63-607b-4263-921b-a324e57b7683"
    assert (meta.plot, meta.poster_urls, meta.thumb_urls, meta.extrafanart, meta.trailer_urls) == (None, [], [], [], [])


@pytest.mark.asyncio
async def test_map_scene_with_alias_credit(mock_web_client: AsyncMock) -> None:
    """SNIS-489: 署名 (as) 与档案名不同, 署名作 name, 档案名作 current_name; 片长 9000 秒 = 150 分钟."""
    mock_web_client.post_json.return_value = _load("javstash_scene_snis489.json")

    meta = await _javstash(mock_web_client).fetch(SearchQuery(number="SNIS-489"))

    assert meta is not None
    assert meta.runtime == 150
    assert meta.studio == "S1 No.1 Style"
    assert meta.actors == [
        FilmActor(
            name="雅さやか",
            gender=ActorGender.FEMALE,
            current_name="香椎りあ",
            source_person_id="cac000f0-b969-45a7-97d8-8fe4fc0117e3",
        )
    ]


@pytest.mark.asyncio
async def test_map_stashdb_scene_without_alias_credit(mock_web_client: AsyncMock) -> None:
    """StashDB 的 JAV 条目 (REAL-870): 署名为空时取档案名, 不写当前艺名; 源站址按本站主机拼."""
    mock_web_client.post_json.return_value = _load("stashdb_scene_real870.json")

    meta = await _stashdb(mock_web_client).fetch(SearchQuery(number="REAL-870"))

    assert meta is not None
    assert [(a.name, a.gender, a.current_name) for a in meta.actors] == [
        ("Noa Nanami", ActorGender.FEMALE, None),
        ("Nana Maeno", ActorGender.FEMALE, None),
        ("Mio Ichijo", ActorGender.FEMALE, None),
    ]
    assert meta.studio == "REAL"
    assert meta.release == "2024-10-08"
    assert meta.directors == ["Rakuda"]
    assert meta.source_url == "https://stashdb.org/scenes/71082d3e-8bdb-4d29-87ac-d15edc7a22fd"


def _appearance(**kwargs: Any) -> Appearance:
    performer = {"id": "p1", "name": "Alice", "gender": "FEMALE"} | kwargs.pop("performer", {})
    return Appearance.model_validate({"as": None, "performer": performer} | kwargs)


ACTOR_CASES: list[tuple[str, Appearance, FilmActor | None]] = [
    ("女", _appearance(), FilmActor(name="Alice", gender=ActorGender.FEMALE, source_person_id="p1")),
    (
        "男",
        _appearance(performer={"gender": "MALE"}),
        FilmActor(name="Alice", gender=ActorGender.MALE, source_person_id="p1"),
    ),
    (
        "跨性别女性按女",
        _appearance(performer={"gender": "TRANSGENDER_FEMALE"}),
        FilmActor(name="Alice", gender=ActorGender.FEMALE, source_person_id="p1"),
    ),
    (
        "跨性别男性不判",
        _appearance(performer={"gender": "TRANSGENDER_MALE"}),
        FilmActor(name="Alice", gender=ActorGender.UNKNOWN, source_person_id="p1"),
    ),
    (
        "非二元不判",
        _appearance(performer={"gender": "NON_BINARY"}),
        FilmActor(name="Alice", gender=ActorGender.UNKNOWN, source_person_id="p1"),
    ),
    (
        "双性不判",
        _appearance(performer={"gender": "INTERSEX"}),
        FilmActor(name="Alice", gender=ActorGender.UNKNOWN, source_person_id="p1"),
    ),
    (
        "性别为空",
        _appearance(performer={"gender": None}),
        FilmActor(name="Alice", gender=ActorGender.UNKNOWN, source_person_id="p1"),
    ),
    (
        "署名与档案名只差全半角大小写不算不同",
        _appearance(**{"as": "ＡＬＩＣＥ"}),
        FilmActor(name="ＡＬＩＣＥ", gender=ActorGender.FEMALE, source_person_id="p1"),
    ),
    (
        "署名不同",
        _appearance(**{"as": "Ally"}),
        FilmActor(name="Ally", gender=ActorGender.FEMALE, current_name="Alice", source_person_id="p1"),
    ),
    (
        "已合并档案取合并目标且不写当前艺名",
        _appearance(**{"as": "Ally"}, performer={"deleted": True, "merged_into_id": "p9"}),
        FilmActor(name="Ally", gender=ActorGender.FEMALE, source_person_id="p9"),
    ),
    ("无名字丢弃", _appearance(performer={"name": " "}), None),
    ("档案 ID 缺失", _appearance(performer={"id": None}), FilmActor(name="Alice", gender=ActorGender.FEMALE)),
]


@pytest.mark.parametrize(("label", "appearance", "expected"), ACTOR_CASES, ids=[c[0] for c in ACTOR_CASES])
def test_actor_of(label: str, appearance: Appearance, expected: FilmActor | None) -> None:
    assert actor_of(appearance) == expected


def test_film_actor_optional_fields_not_serialized_when_empty() -> None:
    """其它来源的快照形态不变: 两个可选字段为空时不出现在序列化结果里."""
    assert FilmActor(name="A").model_dump() == {"name": "A", "gender": ActorGender.UNKNOWN}
    full = FilmActor(name="A", current_name="B", source_person_id="x").model_dump()
    assert (full["current_name"], full["source_person_id"]) == ("B", "x")


RUNTIME_CASES: list[tuple[int | None, int | None]] = [
    (None, None),
    (0, None),
    (-5, None),
    (20, None),
    (90, 2),
    (9000, 150),
    (7173, 120),
    (7199, 120),
]


@pytest.mark.parametrize(("seconds", "expected"), RUNTIME_CASES)
def test_runtime_minutes(seconds: int | None, expected: int | None) -> None:
    assert runtime_minutes(seconds) == expected


CODE_CASES: list[tuple[str, list[str]]] = [
    ("ABP-123", ["ABP-123"]),
    ("abp-123", ["ABP-123"]),
    ("ABP123", ["ABP-123", "ABP123"]),
    ("300MIUM-001", ["300MIUM-001"]),
    ("300MIUM001", ["300MIUM-001", "300MIUM001"]),
    ("  ", []),
    ("12345", ["12345"]),
]


@pytest.mark.parametrize(("number", "expected"), CODE_CASES)
def test_code_candidates(number: str, expected: list[str]) -> None:
    assert code_candidates(number) == expected


@pytest.mark.asyncio
async def test_dashless_number_retries_with_dashed_form_first(mock_web_client: AsyncMock) -> None:
    """番号无短横线: 先查 JAVStash 的带横线写法, 命中即停; 命中的 code 与入参按同号比较."""
    mock_web_client.post_json.return_value = _load("javstash_scene_aka032.json")

    meta = await _javstash(mock_web_client).fetch(SearchQuery(number="AKA032"))

    assert meta is not None and meta.number == "AKA032"
    values = [
        c.kwargs["json"]["variables"]["input"]["code"]["value"] for c in mock_web_client.post_json.await_args_list
    ]
    assert values == ["AKA-032"]


@pytest.mark.asyncio
async def test_dashless_number_falls_back_to_original_spelling(mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.side_effect = [_page(), _load("javstash_scene_aka032.json")]

    meta = await _javstash(mock_web_client).fetch(SearchQuery(number="AKA032"))

    assert meta is not None
    values = [
        c.kwargs["json"]["variables"]["input"]["code"]["value"] for c in mock_web_client.post_json.await_args_list
    ]
    assert values == ["AKA-032", "AKA032"]


# --- 命中过滤 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenes", "expected_id"),
    [
        ([_scene("deleted", code="ABP-123", deleted=True)], None),
        ([_scene("other", code="ABP-124")], None),
        ([_scene("nocode", code=None)], None),
        ([_scene("deleted", code="ABP-123", deleted=True), _scene("live", code="ABP-123")], "live"),
        ([_scene("other", code="ABP-124"), _scene("live", code="abp123")], "live"),
    ],
    ids=["已删除", "番号不同", "无 code", "删除的被滤掉", "番号折叠后相同"],
)
async def test_filters_deleted_and_mismatched_code(
    scenes: list[dict[str, Any]], expected_id: str | None, mock_web_client: AsyncMock
) -> None:
    mock_web_client.post_json.return_value = _page(*scenes)

    meta = await _javstash(mock_web_client).fetch(SearchQuery(number="ABP-123"))

    assert (meta.external_id if meta else None) == expected_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"data": None},
        {"data": {"queryScenes": {"count": 1, "scenes": [{"id": ["not", "a", "string"]}]}}},
        "<html>gateway</html>",
        [],
    ],
    ids=["data 为空", "结构不符", "非 JSON 对象", "列表"],
)
async def test_bad_payloads_are_misses(payload: object, mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.return_value = payload

    with capture_logs() as logs:
        assert await _javstash(mock_web_client).fetch(SearchQuery(number="X-1")) is None

    assert [e for e in logs if e["log_level"] == "warning"], "未命中的原因必须记 warning"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"errors": [{"message": "boom"}], "data": None},
        {"errors": [{"message": "boom"}], "data": {"queryScenes": {"count": 1, "scenes": [_scene("a", code="X-1")]}}},
    ],
    ids=["errors 无 data", "errors 带 data 也不用"],
)
async def test_graphql_errors_are_source_failures(payload: object, mock_web_client: AsyncMock) -> None:
    """(fork) errors 可能是鉴权失败或限流: 是来源失败, 不是「站里没有」, 也不算密钥被接受."""
    mock_web_client.post_json.return_value = payload
    connection_log().reset()  # 进程级记录, 别的用例可能记过 javstash

    with pytest.raises(SourceError) as excinfo:
        await _javstash(mock_web_client).fetch(SearchQuery(number="X-1"))

    assert excinfo.value.reason is FailureReason.API_ERROR
    assert connection_log().latest("javstash") is None


# --- 同号多部 ---

_SKSK = _load("javstash_scene_sksk001.json")
_SKSK_FINGERPRINT_ONLY = "4350abb8-3509-4f78-8fec-9a5d45b50572"  # 场景时长为空, 指纹时长 7600 秒
_SKSK_SCENE_DURATION = "01a1e0d0-0572-7391-b3e9-3df3512508f3"  # 场景时长 6240 秒, 无指纹


def _duration(seconds: float, percent: float = 3.0, minutes: float = 2.0) -> FileDuration:
    return FileDuration(seconds=seconds, tolerance_percent=percent, tolerance_minutes=minutes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_duration", "expected_id"),
    [
        (_duration(6240), _SKSK_SCENE_DURATION),
        (_duration(6300), _SKSK_SCENE_DURATION),
        (_duration(7600), _SKSK_FINGERPRINT_ONLY),
        (_duration(7500), _SKSK_FINGERPRINT_ONLY),
        (_duration(7000), None),
        (_duration(100), None),
        (_duration(0), None),
        (None, None),
    ],
    ids=["场景时长", "容差内", "指纹时长", "指纹容差内", "两部都对不上", "太短", "零时长", "没有文件时长"],
)
async def test_same_number_picks_by_file_duration(
    file_duration: FileDuration | None, expected_id: str | None, mock_web_client: AsyncMock
) -> None:
    """SKSK-001 在站上有两部: 只在文件时长唯一对上其中一部时才选, 不猜."""
    mock_web_client.post_json.return_value = _SKSK

    meta = await _javstash(mock_web_client).fetch(SearchQuery(number="SKSK-001", file_duration=file_duration))

    assert (meta.external_id if meta else None) == expected_id


@pytest.mark.asyncio
async def test_same_number_both_matching_is_not_unique(mock_web_client: AsyncMock) -> None:
    """两部的时长都落在容差内时同样不选."""
    mock_web_client.post_json.return_value = _page(
        _scene("a", code="X-1", duration=6000), _scene("b", code="X-1", duration=6060)
    )

    assert await _javstash(mock_web_client).fetch(SearchQuery(number="X-1", file_duration=_duration(6030))) is None


# --- StashDB: 指纹与欧美日期号 ---

_HASH = "35494881651d6f0a"


@pytest.mark.asyncio
async def test_stashdb_fingerprint_hit_skips_code_query(mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.return_value = _page(_scene("by-hash", code="Z-9", title="t"))

    meta = await _stashdb(mock_web_client).fetch(SearchQuery(number="ABP-123", file_hash=_HASH))

    assert meta is not None and meta.external_id == "by-hash" and meta.number == "ABP-123"
    assert mock_web_client.post_json.await_count == 1
    assert mock_web_client.post_json.await_args.kwargs["json"]["variables"]["input"] == {
        "fingerprints": {"value": [_HASH], "modifier": "INCLUDES"},
        "page": 1,
        "per_page": 25,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first",
    [_page(), _page(_scene("a"), _scene("b")), _page(_scene("gone", deleted=True))],
    ids=["指纹无命中", "指纹命中多部不猜", "指纹命中已删除"],
)
async def test_stashdb_fingerprint_miss_falls_back_to_code(first: dict[str, Any], mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.side_effect = [first, _page(_scene("by-code", code="ABP-123"))]

    meta = await _stashdb(mock_web_client).fetch(SearchQuery(number="ABP-123", file_hash=_HASH))

    assert meta is not None and meta.external_id == "by-code"
    bodies = [c.kwargs["json"]["variables"]["input"] for c in mock_web_client.post_json.await_args_list]
    assert "fingerprints" in bodies[0] and "code" in bodies[1]


@pytest.mark.asyncio
async def test_javstash_ignores_file_hash(mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.return_value = _page(_scene("by-code", code="ABP-123"))

    await _javstash(mock_web_client).fetch(SearchQuery(number="ABP-123", file_hash=_HASH))

    assert [list(c.kwargs["json"]["variables"]["input"]) for c in mock_web_client.post_json.await_args_list] == [
        ["code", "page", "per_page"]
    ]


_WESTERN_QUERY = SearchQuery(
    number="Blacked.26.03.29",
    file_path="/欧美/Blacked/Blacked.26.03.29 Natural Stunner Borrows BFFs Secret Boy-Toy.mp4",
    content_type=ContentType.WESTERN,
)
_BLACKED = _scene("blacked", title="Natural Stunner Borrows BFF's Secret Boy-Toy", studio="Blacked", date="2026-03-29")
_BLACKED_PARENT = _scene("child", title="Another Title", studio="Blacked Raw", parent="Blacked", date="2026-03-29")
_OTHER_STUDIO = _scene("other", title="Natural Stunner", studio="Tushy", date="2026-03-29")
_SAME_STUDIO_OTHER_TITLE = _scene("twin", title="Completely Different Name", studio="Blacked", date="2026-03-29")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenes", "query", "expected_id"),
    [
        ([_BLACKED, _OTHER_STUDIO], _WESTERN_QUERY, "blacked"),
        ([_OTHER_STUDIO], _WESTERN_QUERY, None),
        ([], _WESTERN_QUERY, None),
        ([_BLACKED_PARENT, _OTHER_STUDIO], _WESTERN_QUERY, "child"),
        ([_BLACKED, _SAME_STUDIO_OTHER_TITLE], _WESTERN_QUERY, "blacked"),
        ([_BLACKED, _SAME_STUDIO_OTHER_TITLE], SearchQuery(number="Blacked.26.03.29"), None),
        ([_SAME_STUDIO_OTHER_TITLE, _BLACKED_PARENT], _WESTERN_QUERY, None),
        ([_scene("gone", studio="Blacked", deleted=True)], _WESTERN_QUERY, None),
    ],
    ids=[
        "片商唯一",
        "片商不符",
        "无结果",
        "上级片商",
        "同厂同日按标题",
        "同厂同日无文件名",
        "同厂同日标题对不上",
        "已删除",
    ],
)
async def test_stashdb_western_date_number(
    scenes: list[dict[str, Any]], query: SearchQuery, expected_id: str | None, mock_web_client: AsyncMock
) -> None:
    """欧美日期号: 按日期检索后核对片商, 只认唯一命中 (非真实样本, 应答按 schema 构造)."""
    mock_web_client.post_json.return_value = _page(*scenes)

    meta = await _stashdb(mock_web_client).fetch(query)

    assert (meta.external_id if meta else None) == expected_id
    assert mock_web_client.post_json.await_count == 1
    assert mock_web_client.post_json.await_args.kwargs["json"]["variables"]["input"] == {
        "date": {"value": "2026-03-29", "modifier": "EQUALS"},
        "page": 1,
        "per_page": 100,
    }


@pytest.mark.asyncio
async def test_western_four_digit_year_number_uses_same_date(mock_web_client: AsyncMock) -> None:
    mock_web_client.post_json.return_value = _page(_BLACKED)

    meta = await _stashdb(mock_web_client).fetch(SearchQuery(number="Blacked.2026.03.29"))

    assert meta is not None and meta.external_id == "blacked"


def test_stashbox_sites_are_single_exit_account_sites() -> None:
    """stash-box 按 API key 限每分钟 60 次: 不许按出口各限一份, 也不进无账号站的默认出口."""
    assert {SiteName.JAVSTASH, SiteName.STASHDB} <= set(SITES_WITHOUT_EXIT_SCOPE)
    assert frozenset(str(site) for site in SITES_WITHOUT_EXIT_SCOPE) == _ACCOUNT_SITES
    assert not _takes_default_exits("javstash", SiteConfig(use_proxy=True))
