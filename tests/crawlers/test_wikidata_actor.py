"""wikidata 演员来源 (按编号查人): 离线, 网络用假的 WebClient.

真实应答 (``fixtures/wikidata/*.json.gz``, 原样 gzip): 2026-12-18 直连 (不走代理) 用 curl 取, 通用客户端 UA、不带任何账号:
``action=query&list=search&srsearch=haswbstatement:P9781=1006229`` (命中 1 个: Q11621180 = 葵つかさ)、编号 0000001 (0 个)、
``Special:EntityData/Q11621180.json``. 不存在的 Q 号 (``Q999999999``) 真实应答是 404.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.base import known_site_ids
from amane.crawlers.actor.profile_order import PROFILE_ORDER
from amane.crawlers.actor.sites.wikidata import WikidataActorCrawler, to_metadata
from amane.crawlers.http import HttpClient
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import known_ids_for
from amane.net.errors import FailureKind, RequestError, RequestFailure
from amane.plugins.models import SourceCapability

FIXTURES = Path(__file__).parent / "fixtures" / "wikidata"
BASE = "https://www.wikidata.org"
QID = "Q11621180"
SEARCH = f"{BASE}/w/api.php?action=query&list=search&srsearch=haswbstatement%3AP9781%3D1006229&format=json"
ENTITY = f"{BASE}/wiki/Special:EntityData/{QID}.json"


def _json(name: str) -> dict:
    return json.loads(gzip.decompress((FIXTURES / f"{name}.json.gz").read_bytes()))


def _error(url: str, status: int) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message=str(status), status=status))


def _web(pages: Mapping[str, object]) -> tuple[AsyncMock, list[str]]:
    requested: list[str] = []

    async def get_json(url: str, **_: object) -> object:
        requested.append(url)
        answer = pages[url]
        if isinstance(answer, RequestError):
            raise answer
        return answer

    web = AsyncMock()
    web.get_json.side_effect = get_json
    return web, requested


@pytest.fixture(autouse=True)
def _reset_ids():
    token = known_site_ids.set(None)
    yield
    known_site_ids.reset(token)


class TestProfile:
    def test_registered_last_and_low_trust(self) -> None:
        assert [cls.profile().name for cls in actor_registry.classes()][-1] == SiteName.WIKIDATA
        assert PROFILE_ORDER[-2:] == [SiteName.WIKIDATA, SiteName.XSLIST]
        profile = WikidataActorCrawler.profile()
        assert profile.capabilities == {SourceCapability.ACTOR_PROFILE}
        assert profile.genders == {ActorGender.FEMALE, ActorGender.MALE}
        assert WikidataActorCrawler.fill_only is True


class TestToMetadata:
    def test_real_entity(self) -> None:
        meta = to_metadata(QID, _json("entity_q11621180")["entities"][QID])
        assert meta is not None
        assert meta.name == "葵つかさ" and meta.gender is ActorGender.FEMALE
        assert meta.birthday == "1990-08-14"
        assert {"葵司", "Tsukasa Aoi", "Aoi Tsukasa"} <= set(meta.aliases) and "葵つかさ" not in meta.aliases
        ids = meta.provider_ids
        assert ids["wikidata"] == QID and ids["fanza"] == "1006229" and ids["imdb"] == "nm5768227"
        assert ids["tmdb"] == "1307405" and ids["twitter"] == "aoi_tsukasa7" and ids["instagram"] == "_aoi.tsukasa_"
        assert ids["iafd"] == "tsukasaaoi" and ids["xcity"] == "3165"
        assert "minnano" not in ids and "stashdb" not in ids  # Wikidata 没有这两个站的编号属性
        assert meta.source_url == f"{BASE}/wiki/{QID}"

    def test_birthday_needs_day_precision(self) -> None:
        entity = _json("entity_q11621180")["entities"][QID]
        for entry in entity["claims"]["P569"]:
            entry["mainsnak"]["datavalue"]["value"]["precision"] = 9
        meta = to_metadata(QID, entity)
        assert meta is not None and meta.birthday is None

    def test_no_name_is_none(self) -> None:
        assert to_metadata("Q1", {"labels": {}, "claims": {}}) is None


class TestFetch:
    @pytest.mark.asyncio
    async def test_fanza_reverse_lookup(self) -> None:
        known_site_ids.set({"fanza": "1006229"})
        web, requested = _web({SEARCH: _json("search_fanza_1006229"), ENTITY: _json("entity_q11621180")})
        meta = await WikidataActorCrawler(HttpClient(web=web)).fetch("葵つかさ")
        assert meta is not None and meta.name == "葵つかさ" and meta.provider_ids["wikidata"] == QID
        assert requested == [SEARCH, ENTITY]

    @pytest.mark.asyncio
    async def test_known_qid_skips_the_search(self) -> None:
        known_site_ids.set({"wikidata": "q11621180", "fanza": "1006229"})
        web, requested = _web({ENTITY: _json("entity_q11621180")})
        meta = await WikidataActorCrawler(HttpClient(web=web)).fetch("x")
        assert meta is not None and requested == [ENTITY]

    @pytest.mark.asyncio
    async def test_other_fanza_id_on_entity_is_a_miss(self) -> None:
        known_site_ids.set({"wikidata": QID, "fanza": "999"})
        web, _ = _web({ENTITY: _json("entity_q11621180")})
        assert await WikidataActorCrawler(HttpClient(web=web)).fetch("x") is None

    @pytest.mark.asyncio
    async def test_no_hit_is_none_not_an_error(self) -> None:
        known_site_ids.set({"fanza": "0000001"})
        url = SEARCH.replace("1006229", "0000001")
        web, requested = _web({url: _json("search_fanza_none")})
        assert await WikidataActorCrawler(HttpClient(web=web)).fetch("x") is None
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_several_hits_are_ambiguous(self) -> None:
        known_site_ids.set({"fanza": "1006229"})
        two = {"query": {"search": [{"title": "Q1"}, {"title": "Q2"}]}}
        web, requested = _web({SEARCH: two})
        assert await WikidataActorCrawler(HttpClient(web=web)).fetch("x") is None
        assert requested == [SEARCH]

    @pytest.mark.asyncio
    async def test_missing_entity_404_is_none(self) -> None:
        known_site_ids.set({"wikidata": "Q999999999"})
        url = f"{BASE}/wiki/Special:EntityData/Q999999999.json"
        web, _ = _web({url: _error(url, 404)})
        assert await WikidataActorCrawler(HttpClient(web=web)).fetch("x") is None

    @pytest.mark.asyncio
    async def test_server_error_propagates(self) -> None:
        known_site_ids.set({"wikidata": QID})
        web, _ = _web({ENTITY: _error(ENTITY, 503)})
        with pytest.raises(RequestError):
            await WikidataActorCrawler(HttpClient(web=web)).fetch("x")

    @pytest.mark.asyncio
    async def test_no_known_ids_sends_nothing(self) -> None:
        web, requested = _web({})
        assert await WikidataActorCrawler(HttpClient(web=web)).fetch("葵つかさ") is None
        assert requested == []

    def test_request_key_ignores_the_name(self) -> None:
        crawler = WikidataActorCrawler(HttpClient(web=AsyncMock()))
        assert crawler.request_key("葵つかさ") == crawler.request_key("Tsukasa Aoi")


class TestKnownIds:
    def test_provider_ids_first_then_dmm(self) -> None:
        assert known_ids_for({"wikidata": "https://www.wikidata.org/wiki/Q42", "fanza": "77"}, {"dmm": {"5"}}) == {
            "wikidata": "Q42",
            "fanza": "77",
        }
        assert known_ids_for({}, {"dmm": {"1006229"}}) == {"fanza": "1006229"}

    def test_mixed_or_r18dev_ids_are_not_used(self) -> None:
        assert known_ids_for({}, {"dmm": {"1", "2"}}) == {}
        assert known_ids_for(None, {"r18dev": {"1006229"}}) == {}
