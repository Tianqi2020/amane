"""(fork) Q373 / Q374: r18 导入的清理与换名, 以及限速与取数的回归. 网络与 PostgreSQL 都是假的."""

from __future__ import annotations

import asyncio
import itertools
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import HotSettings, R18Config, SiteConfig
from amane.crawlers import archive, host_gate
from amane.crawlers.actor.base import known_site_ids
from amane.crawlers.actor.sites.av_league import HOST as AV_HOST
from amane.crawlers.actor.sites.av_league import AvLeagueActorCrawler
from amane.crawlers.actor.sites.av_league_names import ListedPage, NameList
from amane.crawlers.actor.sites.theporndb import ThePornDBActorCrawler
from amane.crawlers.actor.sites.wikidata import WikidataActorCrawler
from amane.crawlers.actor.sites.wikipedia import WikipediaActorCrawler
from amane.crawlers.base import Crawler, CrawlerProfile
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FetchOptions, FileDuration, MediaMetadata, SearchQuery
from amane.crawlers.r18dev import importer as importer_module
from amane.crawlers.r18dev.importer import R18Importer
from amane.crawlers.sites.javbus import JavBusCrawler
from amane.crawlers.sites.waap import WaapCrawler
from amane.enums import SiteName
from amane.net.errors import SourceError
from amane.net.http import HostPace, RateLimiters, WebClient
from amane.net.proxy_pool import ExitHealth, ExitRouter, _PlanBuilder
from tests.helpers import stub_web_session
from tests.net.test_http import _StubResponse

_CHALLENGE = b"<html><head><title>One moment, please...</title></head><body></body></html>"
_REAL = b'<html><div id="contents"></div></html>'
_JP1, _JP2 = "http://jp1.exit.test:1", "http://jp2.exit.test:2"
_DSN = "postgresql+asyncpg://admin:FAKE-DSN-PW@localhost/postgres"


# --- AV-LEAGUE 名单 ---


@pytest.mark.asyncio
async def test_an_empty_later_page_does_not_make_the_name_list_complete(tmp_path: Path) -> None:
    path = tmp_path / "names.json"
    asked: list[int] = []

    async def fetch(_: int, page: int) -> ListedPage:
        asked.append(page)
        return ListedPage(cards=[] if page == 2 else [(f"名前{page}", str(page))], last=3 if page != 2 else 0)

    names = NameList(path)
    assert not await names.ready(fetch, build=True)
    assert not await NameList(path).ready(fetch, build=False)


@pytest.mark.asyncio
async def test_a_stored_list_with_an_empty_page_fetches_that_page_again(tmp_path: Path) -> None:
    path = tmp_path / "names.json"
    path.write_text(
        '{"started_at":"2999-01-01T00:00:00Z","year":2998,"last":2,"pages":{"1":[["名前1","1"]],"2":[]}}',
        encoding="utf-8",
    )
    asked: list[int] = []

    async def fetch(_: int, page: int) -> ListedPage:
        asked.append(page)
        return ListedPage(cards=[("名前2", "2")], last=2)

    names = NameList(path)
    assert not await names.ready(fetch, build=False)
    assert await names.ready(fetch, build=True)
    assert asked == [2] and names.ids("名前2") == {"2"}


# --- AV-LEAGUE 质询页 ---


class _Page(_StubResponse):
    """``get_text`` 要读 ``.text``."""

    encoding = "utf-8"

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding)


class _Exits:
    """按出口给应答: ``challenged`` 里的出口回质询页."""

    def __init__(self) -> None:
        self.sent: list[str | None] = []
        self.challenged: set[str | None] | None = None

    async def request(self, _method: str, _url: str, **kwargs: Any) -> _StubResponse:
        proxy = kwargs.get("proxy")
        self.sent.append(proxy)
        if self.challenged is None:
            self.challenged = {proxy}
        return _Page(content=_CHALLENGE if proxy in self.challenged else _REAL)


@pytest.mark.asyncio
async def test_a_challenge_page_rests_only_that_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    hot = HotSettings.model_validate(
        {
            "network": {
                "proxy_exits": {"jp1": {"url": _JP1, "region": "jp"}, "jp2": {"url": _JP2, "region": "jp"}},
                "default_exits": ["jp1", "jp2"],
            },
            "scraping": {"site_config": {"av_league": {"rate_limit": 100, "jitter_seconds": 0}}},
        }
    )
    limiters = RateLimiters(1000)
    router = ExitRouter.from_config(hot, {"av_league": [f"https://{AV_HOST}"]}, {}, ExitHealth(), limiters)
    assert router is not None
    web = WebClient(limiters=limiters, exit_router=router, max_retries=0)
    site = _Exits()
    stub_web_session(monkeypatch, web, site)
    client = HttpClient(web)
    crawler = AvLeagueActorCrawler(client)
    url = f"https://{AV_HOST}/actress/1.html"

    with pytest.raises(SourceError):
        await crawler._get(url)
    gate = host_gate.gate_for(client, AV_HOST)
    assert gate.cooldown_remaining() == 0
    assert await crawler._get(url) is not None
    assert site.sent[0] != site.sent[1]

    site.challenged = {_JP1, _JP2}  # 另一个出口也被质询: 没有 IP 可用, 整门冷却
    with pytest.raises(SourceError):
        await crawler._get(url)
    assert gate.cooldown_remaining() > 0


# --- 主机门的间隔 ---


@pytest.mark.asyncio
async def test_seesaawiki_interval_constant_is_the_one_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    used: list[float] = []

    async def run(_self: object, interval: float, call: Any, **_: object) -> Any:
        used.append(interval)
        return await call()

    monkeypatch.setattr(archive.ArchiveGate, "run", run)
    client = HttpClient(WebClient(limiters=RateLimiters(1000), max_retries=0))
    await host_gate.paced(client, host_gate.SEESAAWIKI_HOST, host_gate.SEESAAWIKI_INTERVAL, AsyncMock())
    assert used == [host_gate.SEESAAWIKI_INTERVAL]


@pytest.mark.asyncio
async def test_wikipedia_and_wikidata_share_the_host_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.1)
    sent: list[float] = []
    urls: list[str] = []

    async def get_json(url: str, **_: object) -> dict[str, Any]:
        if "//www.wikidata.org/" in url:
            sent.append(time.monotonic())
            urls.append(url)
        return {"search": [], "query": {"search": []}}

    web = AsyncMock()
    web.get_json.side_effect = get_json
    client = HttpClient(web=web)

    async def by_id() -> None:
        known_site_ids.set({"fanza": "1"})
        await WikidataActorCrawler(client).fetch("葵つかさ")

    await asyncio.gather(by_id(), WikipediaActorCrawler(client, SiteConfig()).fetch("葵つかさ"))
    by_id_requests = [u for u in urls if "haswbstatement" in u]
    assert by_id_requests and len(urls) > len(by_id_requests), urls  # 两个来源各发过
    assert min(b - a for a, b in itertools.pairwise(sent)) >= 0.09, sent


@pytest.mark.asyncio
async def test_waap_requests_go_through_the_host_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q391: 间隔按站点设置, 与同主机其它请求共用门."""
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    used: list[float] = []

    async def run(_self: object, interval: float, call: Any, **_: object) -> Any:
        used.append(interval)
        return await call()

    monkeypatch.setattr(archive.ArchiveGate, "run", run)
    web = AsyncMock()
    web.get_text.return_value = (Path(__file__).parent / "fixtures" / "waap" / "search_ecb173.html").read_text(
        encoding="utf-8"
    )
    crawler = WaapCrawler(HttpClient(web=web), SiteConfig(rate_limit=0.25))
    assert await crawler.fetch(SearchQuery(number="ECB-999")) is None
    assert used == [4.0]


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_sites_sharing_a_host_take_the_slowest_setting_in_both_places(order: tuple[int, int]) -> None:
    """Q412 (G03c-03): 整站限速器与出口池用同一条规则, 与遍历顺序无关."""
    configs = [
        ("fast", SiteConfig(rate_limit=2, max_concurrency=4)),
        ("slow", SiteConfig(rate_limit=0.2, jitter_seconds=3, max_concurrency=1)),
    ]
    ordered = [configs[i] for i in order]
    pace = HostPace()
    builder = _PlanBuilder()
    for name, cfg in ordered:
        pace = pace.merged(cfg.rate_limit, cfg.jitter_seconds, cfg.max_concurrency)
        builder.merge(name, [], "exit", False, cfg.rate_limit, cfg.jitter_seconds, cfg.max_concurrency)
    plan = builder.build(5)
    assert pace == HostPace(0.2, 3, 1)
    assert (plan.rate, plan.jitter, plan.host_concurrency) == (0.2, 3, 1)

    limiters = RateLimiters.from_config({}, dict(ordered), {name: ["https://shared.test"] for name, _ in ordered})
    assert limiters.get("shared.test").base_interval == pytest.approx(5.0)


def test_a_site_without_a_rate_does_not_override_one_that_has_it() -> None:
    assert HostPace().merged(None, 0, 0).merged(0.5, 0, None).merged(None, 0, 3) == HostPace(0.5, 0, 3)
    assert _PlanBuilder().build(5).rate == 5


# --- 同号多条目 ---


@pytest.mark.asyncio
async def test_the_matching_entry_after_the_fourth_is_compared() -> None:
    urls = [f"https://x.test/{n}" for n in range(1, 8)]
    scraped: list[str] = []

    async def scrape(url: str, _options: object = None) -> MediaMetadata:
        scraped.append(url)
        fifth = url == urls[4]
        return MediaMetadata(number="ABC-001", runtime=200 if fifth else 90, studio="甲" if fifth else "乙", title=url)

    crawler = JavBusCrawler(HttpClient(web=AsyncMock()))
    crawler._scrape_hit = scrape  # type: ignore[method-assign]
    query = SearchQuery(number="ABC-001", file_duration=FileDuration(200 * 60, 5, 3))
    result = await crawler._fetch_by_evidence(urls, query, None)
    assert result is not None and result.title == urls[4]
    assert scraped == urls[:5]


# --- GraphQL errors ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [{"errors": [{"message": "boom"}], "data": None}, {"data": None}, []],
    ids=["errors", "data 为空", "不是对象"],
)
async def test_theporndb_actor_errors_are_failures(payload: object) -> None:
    web = AsyncMock()
    web.post_json.return_value = payload
    crawler = ThePornDBActorCrawler(HttpClient(web=web), SiteConfig(api_token="FAKE-TOKEN"))
    with pytest.raises(SourceError):
        await crawler.fetch("name")


# --- r18 导入 ---


class _Admin:
    """假的管理连接: 记执行过的语句, ``privileged`` 是角色查询的结果 (``None`` = 角色不存在)."""

    def __init__(self, privileged: bool | None = False) -> None:
        self.privileged = privileged
        self.statements: list[str] = []
        self.databases = {"r18dev"}
        self.fail_rename_to: str | None = None

    def connect(self) -> _Admin:
        return self

    async def __aenter__(self) -> _Admin:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, statement: object, _params: object = None) -> MagicMock:
        self.statements.append(str(statement))
        result = MagicMock()
        # (fork) 导入互斥锁总能拿到; 其余查询回角色权限
        result.scalar.return_value = True if "pg_try_advisory_lock" in str(statement) else self.privileged
        return result

    async def exec_driver_sql(self, statement: str) -> None:
        self.statements.append(statement)

    async def dispose(self) -> None:
        return None


def _importer(monkeypatch: pytest.MonkeyPatch, admin: _Admin, *, psql: BaseException | None = None) -> R18Importer:
    async def exists(_conn: object, name: str) -> bool:
        return name in admin.databases

    async def create(_conn: object, name: str) -> None:
        admin.databases.add(name)

    async def drop(_conn: object, name: str) -> None:
        admin.databases.discard(name)

    async def rename(_conn: object, old: str, new: str) -> None:
        if old == admin.fail_rename_to:
            raise RuntimeError("rename failed")
        assert new not in admin.databases
        admin.databases.remove(old)
        admin.databases.add(new)

    async def quote(_conn: object, value: str) -> str:
        return f'"{value}"'

    for name, fake in (
        ("_db_exists", exists),
        ("_create_db", create),
        ("_drop_db", drop),
        ("_rename_db", rename),
        ("_quote_ident", quote),
        ("_quote_literal", quote),
    ):
        monkeypatch.setattr(importer_module, name, fake)
    monkeypatch.setattr(importer_module, "create_async_engine", lambda *_a, **_k: admin)
    monkeypatch.setattr(importer_module, "_gunzip", lambda _src, dst: dst.write_text("select 1;"))

    async def download(_url: str, target: Path, **_: object) -> bool:
        target.write_bytes(b"x")
        return True

    web = MagicMock()
    web.download = download
    config = R18Config(
        dsn=_DSN,
        download_url="https://dump.test/r18.sql.gz",
        read_password="FAKE-NEW-PW",
        keep_previous=False,  # (fork) 这里核对的是不留上一版时的清理; 留上一版见 test_r18dev_weekly.py
    )
    importer = R18Importer(config, web)
    monkeypatch.setattr(importer, "fetch_remote_meta", AsyncMock(return_value=None))
    monkeypatch.setattr(importer, "_temp_db_name", AsyncMock(return_value="r18dev_import_42"))
    monkeypatch.setattr(importer, "_psql_import", AsyncMock(side_effect=psql))
    monkeypatch.setattr(importer, "_validate", AsyncMock(return_value=(True, "")))
    monkeypatch.setattr(importer, "_ensure_indexes", AsyncMock(return_value=[]))
    return importer


@pytest.mark.asyncio
async def test_a_failed_import_drops_the_temp_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q373."""
    admin = _Admin()
    ok, _, _ = await _importer(monkeypatch, admin, psql=RuntimeError("psql")).run()
    assert not ok and admin.databases == {"r18dev"}


@pytest.mark.asyncio
async def test_a_cancelled_import_drops_the_temp_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q373."""
    admin = _Admin()
    with pytest.raises(asyncio.CancelledError):
        await _importer(monkeypatch, admin, psql=asyncio.CancelledError()).run()
    assert admin.databases == {"r18dev"}


@pytest.mark.asyncio
async def test_an_unexpected_error_before_the_meta_is_known_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q373."""
    importer = _importer(monkeypatch, _Admin())
    monkeypatch.setattr(importer, "fetch_remote_meta", AsyncMock(side_effect=ValueError("bad length")))
    ok, message, meta = await importer.run()
    assert not ok and "bad length" in message and meta is None


@pytest.mark.asyncio
async def test_a_failed_rename_keeps_the_live_database(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin()
    admin.fail_rename_to = "r18dev_import_42"
    ok, _, _ = await _importer(monkeypatch, admin).run()
    assert not ok and admin.databases == {"r18dev"}


@pytest.mark.asyncio
async def test_a_successful_import_leaves_only_the_live_database(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _Admin()
    ok, _, _ = await _importer(monkeypatch, admin).run()
    assert ok and admin.databases == {"r18dev"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("privileged", "altered"), [(False, True), (True, False)], ids=["只读角色", "有权限的角色"])
async def test_the_password_of_an_existing_readonly_role_is_updated(
    monkeypatch: pytest.MonkeyPatch, privileged: bool, altered: bool
) -> None:
    admin = _Admin(privileged)
    await _importer(monkeypatch, admin)._ensure_readonly_role(admin)
    assert any('PASSWORD "FAKE-NEW-PW"' in s and s.startswith("ALTER ROLE") for s in admin.statements) is altered


# --- 只差补零的同号条目 ---


class _Padded(Crawler):
    """详情页自报 ``DVAJ-0033``, 入参是 ``DVAJ-033``."""

    picks_by_file_evidence = True

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(name=SiteName.JAVBUS, base_url="https://padded.test", reuse_known_url=True)

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        raise AssertionError("记下的地址番号只差补零, 不该再检索")

    async def _search_all(self, query: SearchQuery, options: FetchOptions | None = None) -> list[str] | None:
        return ["https://padded.test/a", "https://padded.test/b"]

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return MediaMetadata(number="DVAJ-0033", title=url, source_url=url)


@pytest.mark.asyncio
async def test_a_known_url_with_a_zero_padded_number_is_reused() -> None:
    """Q390 同一套番号比较."""
    options = FetchOptions(known_url="https://padded.test/a")
    result = await _Padded(HttpClient(AsyncMock())).fetch(SearchQuery(number="DVAJ-033"), options)
    assert result is not None and result.title == "https://padded.test/a"


@pytest.mark.asyncio
async def test_same_number_entries_that_differ_in_zero_padding_are_compared() -> None:
    query = SearchQuery(
        number="DVAJ-033", file_duration=FileDuration(seconds=7200, tolerance_percent=3, tolerance_minutes=3)
    )
    result = await _Padded(HttpClient(AsyncMock())).fetch(query)
    assert result is not None and result.number == "DVAJ-0033"


@pytest.mark.asyncio
@pytest.mark.parametrize("login_works", [True, False])
async def test_topping_up_grants_sends_the_password_only_when_the_login_fails(
    monkeypatch: pytest.MonkeyPatch, login_works: bool
) -> None:
    """(fork) 只读账号用设置里的密码连得上就不 ``ALTER ROLE ... PASSWORD``; 超时与授权照常补."""
    admin = _Admin()
    importer = _importer(monkeypatch, admin)
    monkeypatch.setattr(importer, "_readonly_login_works", AsyncMock(return_value=login_works))

    await importer.ensure_readonly()

    assert any("PASSWORD" in s for s in admin.statements) is not login_works
    assert any("statement_timeout" in s for s in admin.statements)
    assert any(s.startswith("GRANT SELECT") for s in admin.statements)


@pytest.mark.asyncio
async def test_the_readonly_login_is_tried_with_the_configured_password(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def engine(url: str, **_: object) -> _Admin:
        asked.append(url)
        if "bad" in url:
            raise OSError("refused")
        return _Admin()

    monkeypatch.setattr(importer_module, "create_async_engine", engine)
    for password, works in (("FAKE-good", True), ("FAKE-bad", False)):
        config = R18Config(dsn=_DSN, read_password=password)
        assert await R18Importer(config, MagicMock())._readonly_login_works() is works
    assert "r18dev_readonly:FAKE-good@" in asked[0]


@pytest.mark.asyncio
async def test_waap_default_settings_send_at_the_agreed_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q391: 默认设置下 WAAP 两次请求隔 0.5 秒 (每秒 2 次, 用户 12-31 定保持), 由主机门排队."""
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    used: list[float] = []

    async def run(_self: object, interval: float, call: Any, **_: object) -> Any:
        used.append(interval)
        return await call()

    monkeypatch.setattr(archive.ArchiveGate, "run", run)
    web = AsyncMock()
    web.get_text.return_value = (Path(__file__).parent / "fixtures" / "waap" / "search_ecb173.html").read_text(
        encoding="utf-8"
    )
    crawler = WaapCrawler(HttpClient(web=web), HotSettings().scraping.site_config["waap"])
    assert await crawler.fetch(SearchQuery(number="ECB-999")) is None
    assert used == [0.5]
