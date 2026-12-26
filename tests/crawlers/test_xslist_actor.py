"""XsList 演员来源 (网页存档): 离线, 网络用假的 WebClient.

夹具是 2026-12-26 从 web.archive.org 取的演员页 (只留标题、别名、资料段与作品表): 999 村上里沙、116 今永さな、99755 大滝優香、
1055 天音響 (生日与三围都是 n/a、没有作品表)、111529 石田瑤子 (只缺生日).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from amane.aggregate.actor_dup import normalize_id
from amane.aggregate.actor_identity import DEFAULT_BIRTHDAY_TIERS, source_group, tier_rank
from amane.crawlers import archive
from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.base import known_site_ids, lookup_names
from amane.crawlers.actor.profile_order import PROFILE_ORDER
from amane.crawlers.actor.sites.xslist import XsListActorCrawler, page_names, parse_model
from amane.crawlers.http import HttpClient
from amane.enums import ActorGender, SiteName
from amane.plugins.models import SourceCapability

FIXTURES = Path(__file__).parent / "fixtures" / "xslist"
PAGE_URL = "https://xslist.org/en/model/{}.html"


def _page(model_id: str) -> str:
    return (FIXTURES / f"{model_id}.html").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)
    ids, names = known_site_ids.set(None), lookup_names.set(())
    yield
    lookup_names.reset(names)
    known_site_ids.reset(ids)


def _web(page: str, *, rows: str = "20230101000000 200 20000\n") -> AsyncMock:
    web = AsyncMock()

    async def get_bytes(url: str, **_: object) -> bytes:
        return (rows if url.startswith(archive.CDX_ENDPOINT) else page).encode()

    web.get_bytes.side_effect = get_bytes
    return web


async def _fetch(web: AsyncMock, name: str, model_id: str | None = "999"):
    known_site_ids.set({"xslist": model_id} if model_id else None)
    return await XsListActorCrawler(client=HttpClient(web=web)).fetch(name)


class TestProfile:
    def test_registered_last_female_only_and_fill_only(self) -> None:
        assert actor_registry.get(SiteName.XSLIST) is XsListActorCrawler and XsListActorCrawler.fill_only
        profile = XsListActorCrawler.profile()
        assert profile.capabilities == {SourceCapability.ACTOR_PROFILE} and profile.genders == {ActorGender.FEMALE}
        assert PROFILE_ORDER[-1] is SiteName.XSLIST

    def test_counts_as_javstash_but_stays_low_trust(self) -> None:
        assert source_group("xslist") == "javstash"
        assert tier_rank(DEFAULT_BIRTHDAY_TIERS, "xslist") > tier_rank(DEFAULT_BIRTHDAY_TIERS, "javstash")

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("999", "999"),
            ("https://xslist.org/en/model/999.html", "999"),
            ("https://xslist.org/zh/model/999.html?x=1", "999"),
            ("https://xslist.org/search?query=a", None),
            ("http:", None),
        ],
    )
    def test_page_number(self, raw: str, expected: str | None) -> None:
        assert normalize_id("xslist", raw) == expected


class TestParse:
    def test_full_profile(self) -> None:
        url = PAGE_URL.format("999")
        meta = parse_model(_page("999"), url)
        assert meta is not None and meta.name == "村上里沙" and meta.gender is ActorGender.FEMALE
        assert (meta.birthday, meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (
            "1983-05-23",
            168,
            86,
            58,
            86,
            "D",
        )
        assert meta.provider_ids == {"xslist": "999"} and meta.source_url == url
        assert (meta.aliases, meta.image_urls, meta.birthplace, meta.overview) == ([], [], None, None)
        assert meta.film_numbers[:2] == ["HFD-031", "FNS-001"] and len(meta.film_numbers) == 34
        assert meta.films_oldest == "2009-03-01" and not meta.films_complete

    def test_url_of_any_copy_gives_the_page_number(self) -> None:
        meta = parse_model(_page("999"), "https://mirror.example.invalid/zh/model/999.html")
        assert meta is not None and meta.provider_ids == {"xslist": "999"}

    def test_age_is_not_part_of_the_name(self) -> None:
        meta = parse_model(_page("116"), PAGE_URL.format("116"))
        assert meta is not None and meta.name == "今永さな"
        assert "松永さな" in page_names(_page("116"))

    @pytest.mark.parametrize(
        ("model_id", "expected"),
        [("1055", (None, None, None, None, None, "H")), ("111529", (None, None, 100, 78, 100, "H"))],
    )
    def test_unknown_values_are_dropped(self, model_id: str, expected: tuple) -> None:
        meta = parse_model(_page(model_id), PAGE_URL.format(model_id))
        assert meta is not None
        assert (meta.birthday, meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == expected

    def test_biography_and_heading_without_brackets(self) -> None:
        """没找到带简介、也没找到标题没有括号名的真实页面, 用真实夹具改出来."""
        page = _page("99755").replace("No biography is available yet for Yuka Otaki (大滝優香)", "Born in Tokyo.")
        page = page.replace("</span> (大滝優香) </h1>", "</span> </h1>")
        meta = parse_model(page, PAGE_URL.format("99755"))
        assert meta is not None and (meta.name, meta.overview) == ("Yuka Otaki", "Born in Tokyo.")

    def test_other_pages_are_none(self) -> None:
        assert parse_model("<html><h1>Not Found</h1></html>", PAGE_URL.format("1")) is None
        assert parse_model(_page("999"), "https://xslist.org/en/search") is None


class TestFetch:
    @pytest.mark.asyncio
    async def test_reads_only_the_web_archive(self) -> None:
        web = _web(_page("999"))
        meta = await _fetch(web, "村上里沙")
        assert meta is not None and meta.birthday == "1983-05-23"
        hosts = {urlsplit(call.args[0]).hostname for call in web.get_bytes.await_args_list}
        assert hosts == {"web.archive.org"} and web.get_bytes.await_count == 2
        assert [c[0] for c in web.method_calls if c[0] != "get_bytes"] == []

    @pytest.mark.asyncio
    async def test_no_page_number_sends_nothing(self) -> None:
        web = _web(_page("999"))
        assert await _fetch(web, "村上里沙", None) is None
        assert web.get_bytes.await_count == 0

    @pytest.mark.asyncio
    async def test_page_of_someone_else_is_not_used(self) -> None:
        assert await _fetch(_web(_page("999")), "虚构演员") is None

    @pytest.mark.asyncio
    async def test_other_lookup_names_and_listed_aliases_count(self) -> None:
        lookup_names.set(("真宮梨沙子",))
        meta = await _fetch(_web(_page("999")), "虚构演员")
        assert meta is not None and meta.name == "村上里沙"

    @pytest.mark.asyncio
    async def test_skips_a_snapshot_that_is_not_an_actor_page(self) -> None:
        pages = iter(["<html>blocked</html>", _page("999")])
        web = AsyncMock()

        async def get_bytes(url: str, **_: object) -> bytes:
            if url.startswith(archive.CDX_ENDPOINT):
                return b"20230101000000 200 20000\n20240101000000 200 20000\n"
            return next(pages).encode()

        web.get_bytes.side_effect = get_bytes
        assert await _fetch(web, "村上里沙") is not None
        assert web.get_bytes.await_count == 3
