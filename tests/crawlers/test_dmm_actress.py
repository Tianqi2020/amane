"""DMM 女优档案 (按女优编号取身高三围): 离线, 网络用假的 WebClient.

应答形状取自 2026-12-20 对 ``api.video.dmm.co.jp/graphql`` 的真实请求 (日本出口, 不带账号): ``actress(id)`` 的 ``name`` / ``nameRuby`` / ``height`` /
``bust`` (``87(G)``) / ``waist`` / ``hip`` / ``imageUrl``; 查 ``birthday`` / ``cup`` 会报 ``GRAPHQL_VALIDATION_FAILED``; 不存在的编号返回 ``actress: null``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.base import known_site_ids
from amane.crawlers.actor.profile_order import PROFILE_ORDER
from amane.crawlers.actor.sites.dmm_actress import DmmActorCrawler, parse_actress
from amane.crawlers.http import HttpClient
from amane.enums import ActorGender, SiteName
from amane.net.errors import FailureReason, SourceError
from amane.plugins.models import SourceCapability

ACTRESS = {
    "id": "1034355",
    "name": "高橋しょう子",
    "nameRuby": "たかはししょうこ",
    "height": "161",
    "bust": "87(G)",
    "waist": "59",
    "hip": "86",
    "imageUrl": "https://example.invalid/pics_dig/mono/actjpgs/takahasi_syouko.jpg",
}


@pytest.fixture(autouse=True)
def _reset_ids():
    token = known_site_ids.set(None)
    yield
    known_site_ids.reset(token)


def _web(answer: object) -> tuple[AsyncMock, list[dict]]:
    sent: list[dict] = []

    async def post_json(url: str, *, json: dict, **_: object) -> object:
        sent.append(json)
        return answer

    web = AsyncMock()
    web.post_json.side_effect = post_json
    return web, sent


class TestProfile:
    def test_registered_as_profile_site_and_first_in_default_order(self) -> None:
        assert actor_registry.get(SiteName.DMM) is DmmActorCrawler
        profile = DmmActorCrawler.profile()
        assert profile.capabilities == {SourceCapability.ACTOR_PROFILE} and profile.genders == {ActorGender.FEMALE}
        assert PROFILE_ORDER[0] is SiteName.DMM


class TestParse:
    def test_full_profile(self) -> None:
        meta = parse_actress({"actress": ACTRESS}, "1034355")
        assert meta is not None and meta.name == "高橋しょう子" and meta.gender is ActorGender.FEMALE
        assert (meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (161, 87, 59, 86, "G")
        assert meta.birthday is None and meta.birthplace is None  # DMM 女优档案没有生日与出身地
        assert meta.provider_ids == {"fanza": "1034355"} and meta.image_urls == [ACTRESS["imageUrl"]]

    def test_missing_or_empty_values_are_dropped(self) -> None:
        meta = parse_actress(
            {"actress": {**ACTRESS, "height": "", "bust": "0", "waist": None, "hip": "abc", "imageUrl": ""}}, "1"
        )
        assert meta is not None
        assert (meta.height, meta.bust, meta.waist, meta.hip, meta.cup, meta.image_urls) == (
            None,
            None,
            None,
            None,
            None,
            [],
        )
        placeholder = parse_actress({"actress": {**ACTRESS, "imageUrl": "https://x.invalid/noimage.jpg"}}, "1")
        assert placeholder is not None and placeholder.image_urls == []

    def test_q529_reading_is_kept_as_an_alias(self) -> None:
        meta = parse_actress({"actress": ACTRESS}, "1034355")
        assert meta is not None and meta.aliases == ["たかはししょうこ"]
        renamed = parse_actress(
            {"actress": {**ACTRESS, "name": "花野みはる（星野杏）", "nameRuby": "はなのみはる（ほしのあん）"}}, "1"
        )
        assert renamed is not None and renamed.aliases == ["星野杏", "はなのみはる", "ほしのあん"]

    def test_old_name_in_brackets_becomes_an_alias(self) -> None:
        meta = parse_actress({"actress": {**ACTRESS, "name": "花野みはる（星野杏）", "nameRuby": ""}}, "1")
        assert meta is not None and (meta.name, meta.aliases) == ("花野みはる", ["星野杏"])

    def test_unknown_actress_is_none(self) -> None:
        assert parse_actress({"actress": None}, "9") is None
        assert parse_actress({"actress": {"id": "9", "name": ""}}, "9") is None


class TestFetch:
    @pytest.mark.asyncio
    async def test_queries_by_known_fanza_id(self) -> None:
        web, sent = _web({"data": {"actress": ACTRESS}})
        known_site_ids.set({"fanza": "1034355"})
        meta = await DmmActorCrawler(HttpClient(web=web)).fetch("高橋しょう子")
        assert meta is not None and meta.height == 161
        assert sent[0]["variables"] == {"id": "1034355"} and "actress(id: $id)" in sent[0]["query"]
        assert "birthday" not in sent[0]["query"]

    @pytest.mark.asyncio
    async def test_no_known_id_sends_nothing(self) -> None:
        web, sent = _web({"data": {"actress": ACTRESS}})
        assert await DmmActorCrawler(HttpClient(web=web)).fetch("高橋しょう子") is None
        known_site_ids.set({"wikidata": "Q1"})
        assert await DmmActorCrawler(HttpClient(web=web)).fetch("高橋しょう子") is None
        known_site_ids.set({"fanza": "not-a-number"})
        assert await DmmActorCrawler(HttpClient(web=web)).fetch("高橋しょう子") is None
        assert sent == []

    @pytest.mark.asyncio
    async def test_actress_null_is_a_miss_and_graphql_errors_are_failures(self) -> None:
        known_site_ids.set({"fanza": "1"})
        web, _ = _web({"data": {"actress": None}})
        assert await DmmActorCrawler(HttpClient(web=web)).fetch("甲") is None
        web, _ = _web({"errors": [{"message": "boom"}], "data": None})
        with pytest.raises(SourceError) as failed:
            await DmmActorCrawler(HttpClient(web=web)).fetch("甲")
        assert failed.value.reason is FailureReason.API_ERROR

    def test_one_request_per_actor_regardless_of_lookup_names(self) -> None:
        crawler = DmmActorCrawler(HttpClient(web=AsyncMock()))
        assert crawler.request_key("甲") == crawler.request_key("乙")
