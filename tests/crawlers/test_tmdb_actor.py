"""tmdb 演员来源: 离线, 网络用假的 WebClient.

应答形状取自官方接口说明 (``/search/person``、``/person/{id}`` 与 ``/person/{id}/translations`` 的 schema), 人名与简介均为虚构.
"""

from __future__ import annotations

from collections.abc import Mapping
from unittest.mock import AsyncMock

import pytest

from amane.config import SiteConfig
from amane.crawlers.actor.base import known_site_ids
from amane.crawlers.actor.known_person import KnownPerson, known_person
from amane.crawlers.actor.sites.tmdb import TmdbActorCrawler, TmdbPerson, clean_biography, to_metadata
from amane.crawlers.http import HttpClient
from amane.enums import ActorGender
from amane.handlers.actor_scrape import known_ids_for
from amane.net.connectivity import ConnectivityStatus, SkipReason
from amane.net.errors import FailureKind, RequestError, RequestFailure

BASE = "https://api.themoviedb.org/3"
TOKEN = "head.body.sign"
JA_BIO = "2020年にデビューした女優。趣味は料理。"
ZH_BIO = "2020年出道的演员, 爱好是做菜。"
EN_BIO = "She debuted in 2020 and enjoys cooking."


def _detail(person_id: int) -> str:
    return f"{BASE}/person/{person_id}?language=ja-JP&append_to_response=translations"


def _search(encoded: str) -> str:
    return f"{BASE}/search/person?query={encoded}&include_adult=true&language=ja-JP"


HANAKO = "%E8%A9%A6%E9%A8%93%E8%8A%B1%E5%AD%90"
"""「試験花子」."""


def _text(lang: str, region: str, bio: str = "", name: str = "") -> dict[str, object]:
    return {"iso_639_1": lang, "iso_3166_1": region, "name": "", "data": {"biography": bio, "name": name}}


def _person(person_id: int = 7, **changes: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": person_id,
        "name": "Hanako Shiken",
        "also_known_as": ["試験花子", "试验花子", "시험하나코"],
        "adult": True,
        "gender": 1,
        "birthday": "1998-04-05",
        "biography": JA_BIO,
        "translations": {"translations": [_text("en", "US", EN_BIO), _text("ja", "JP", JA_BIO)]},
    }
    return {**base, **changes}


def _hit(person_id: int, name: str = "Hanako Shiken", *, adult: bool = True) -> dict[str, object]:
    return {"id": person_id, "name": name, "original_name": name, "adult": adult, "known_for": []}


def _status(url: str, status: int) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message=str(status), status=status))


def _crawler(pages: Mapping[str, object], *, token: str | None = TOKEN, **site: object):
    requested: list[str] = []

    async def get_json(url: str, *, headers: Mapping[str, str], **_: object) -> object:
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        requested.append(url)
        answer = pages[url]
        if isinstance(answer, RequestError):
            raise answer
        return answer

    web = AsyncMock()
    web.get_json.side_effect = get_json
    config = SiteConfig.model_validate({"api_token": token, **site})
    return TmdbActorCrawler(HttpClient(web=web), config), requested


@pytest.fixture(autouse=True)
def _reset_known():
    ids, person = known_site_ids.set(None), known_person.set(None)
    yield
    known_site_ids.reset(ids)
    known_person.reset(person)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (JA_BIO, JA_BIO),
        ("From Wikipedia, the free encyclopedia.\n\n" + EN_BIO, EN_BIO),
        (
            f"{EN_BIO}\n\nDescription above from the Wikipedia article Hanako, licensed under CC-BY-SA, full list.",
            EN_BIO,
        ),
        (f"本名は試験太郎。{JA_BIO}", JA_BIO),
        (f"Her real name is Example Person. {EN_BIO}", EN_BIO),
        ("真名瀬花子は2020年にデビューした。", "真名瀬花子は2020年にデビューした。"),
        ("日本のAV女優", None),  # 不成句的短语
        ("Her birth name is Example.", None),
        ("  \n", None),
        (None, None),
    ],
)
def test_clean_biography(raw: str | None, expected: str | None) -> None:
    assert clean_biography(raw) == expected


class TestToMetadata:
    def test_native_spelling_becomes_the_page_name(self) -> None:
        meta = to_metadata(TmdbPerson.model_validate(_person()), "試験花子")
        assert meta is not None
        assert meta.name == "試験花子" and meta.aliases == []
        assert meta.gender is ActorGender.FEMALE and meta.birthday == "1998-04-05"
        assert meta.provider_ids == {"tmdb": "7"} and meta.source_url == "https://www.themoviedb.org/person/7"

    def test_other_japanese_page_name_is_kept_for_the_identity_check(self) -> None:
        """日文主名是别人、查找名只在别名里: 主名照实给出; 按编号取的已确定是本人, 取查找名的写法."""
        person = TmdbPerson.model_validate(_person(name="別名良子"))
        by_name, by_id = to_metadata(person, "試験花子"), to_metadata(person, "試験花子", by_id=True)
        assert by_name is not None and (by_name.name, by_name.aliases) == ("別名良子", ["試験花子"])
        assert by_id is not None and (by_id.name, by_id.aliases) == ("試験花子", [])

    @pytest.mark.parametrize(
        ("languages", "texts", "expected"),
        [
            (("zh", "ja", "en"), [_text("en", "US", EN_BIO), _text("ja", "JP", JA_BIO)], JA_BIO),
            (("en", "ja"), [_text("en", "US", EN_BIO), _text("ja", "JP", JA_BIO)], EN_BIO),
            (("zh",), [_text("zh", "TW", "二〇二〇年出道的演員。"), _text("zh", "CN", ZH_BIO)], ZH_BIO),
            (("zh", "ja"), [_text("zh", "CN", "日本女演员"), _text("ja", "JP", JA_BIO)], JA_BIO),  # 短语不算
            (("zh", "ja", "en"), [_text("ko", "KR", "2020년에 데뷔한 배우이다.")], None),
        ],
    )
    def test_biography_language_order(
        self, languages: tuple[str, ...], texts: list[dict[str, object]], expected: str | None
    ) -> None:
        person = TmdbPerson.model_validate(_person(translations={"translations": texts}))
        meta = to_metadata(person, "試験花子", languages=languages)
        assert meta is not None and meta.overview == expected

    def test_empty_fields(self) -> None:
        person = TmdbPerson.model_validate({"id": 1, "name": None, "also_known_as": None, "birthday": None})
        assert to_metadata(person, "試験花子") is None
        partial = to_metadata(TmdbPerson.model_validate(_person(birthday="1998", gender=0)), "試験花子")
        assert partial is not None and partial.birthday is None and partial.gender is None


@pytest.mark.asyncio
class TestFetch:
    async def test_known_id_skips_the_search(self) -> None:
        known_site_ids.set({"tmdb": "7"})
        crawler, requested = _crawler({_detail(7): _person()}, languages=["en"])
        meta = await crawler.fetch("試験花子")
        assert meta is not None and meta.overview == EN_BIO
        assert requested == [_detail(7)]

    async def test_deleted_known_id_falls_back_to_the_name(self) -> None:
        known_site_ids.set({"tmdb": "7"})
        pages = {_detail(7): _status(_detail(7), 404), _search(HANAKO): {"results": [_hit(8)]}, _detail(8): _person(8)}
        crawler, requested = _crawler(pages)
        meta = await crawler.fetch("試験花子")
        assert meta is not None and meta.provider_ids == {"tmdb": "8"}
        assert requested == list(pages)

    @pytest.mark.parametrize(
        ("hits", "people", "found"),
        [
            ([_hit(7)], {7: _person()}, "7"),
            ([_hit(9, "試験花子", adult=False)], {}, None),  # 同名但不是成人演员
            ([_hit(7)], {7: _person(also_known_as=["別人"])}, None),  # 搜得到, 名字不同
            ([_hit(7), _hit(8)], {7: _person(), 8: _person(8)}, None),  # 同名两位, 不猜
            ([_hit(7), _hit(8)], {7: _person(), 8: _person(8, also_known_as=[])}, "7"),
            ([], {}, None),
        ],
    )
    async def test_by_name(
        self, hits: list[dict[str, object]], people: dict[int, dict[str, object]], found: str | None
    ) -> None:
        pages = {_search(HANAKO): {"results": hits}, **{_detail(i): p for i, p in people.items()}}
        crawler, requested = _crawler(pages)
        meta = await crawler.fetch("試験花子")
        assert (meta.provider_ids["tmdb"] if meta else None) == found
        assert requested == list(pages)

    async def test_closer_birthday_settles_two_people_of_one_name(self) -> None:
        known_person.set(KnownPerson("試験花子", "1998-04-05"))
        others = _person(8, birthday="1990-04-05")
        pages = {_search(HANAKO): {"results": [_hit(8), _hit(7)]}, _detail(8): others, _detail(7): _person()}
        crawler, _ = _crawler(pages)
        meta = await crawler.fetch("試験花子")
        assert meta is not None and meta.provider_ids == {"tmdb": "7"}

    @pytest.mark.parametrize(("birthday", "found"), [("1998-04-05", "7"), ("1998-04-06", None), (None, None)])
    async def test_generic_alias_needs_the_same_birthday(self, birthday: str | None, found: str | None) -> None:
        known_person.set(KnownPerson("試験花子", "1998-04-05", frozenset({"Hanako"})))
        person = _person(name="Hanako", also_known_as=[], birthday=birthday)
        crawler, _ = _crawler({_search("Hanako"): {"results": [_hit(7, "Hanako")]}, _detail(7): person})
        meta = await crawler.fetch("Hanako")
        assert (meta.provider_ids["tmdb"] if meta else None) == found

    async def test_generic_alias_without_a_known_birthday_sends_nothing(self) -> None:
        known_person.set(KnownPerson("試験花子", None, frozenset({"Hanako"})))
        crawler, requested = _crawler({})
        assert await crawler.fetch("Hanako") is None and requested == []

    async def test_candidates_are_capped_with_exact_names_first(self) -> None:
        hits = [_hit(i, f"Other {i}") for i in range(1, 5)] + [_hit(7, "試験花子")]
        people = {_detail(i): _person(i, also_known_as=[]) for i in (1, 2)}
        crawler, requested = _crawler({_search(HANAKO): {"results": hits}, _detail(7): _person(), **people})
        meta = await crawler.fetch("試験花子")
        assert meta is not None and requested == [_search(HANAKO), _detail(7), _detail(1), _detail(2)]

    @pytest.mark.parametrize("status", [401, 429, 503])
    async def test_failures_are_not_misses(self, status: int) -> None:
        crawler, _ = _crawler({_search(HANAKO): _status(_search(HANAKO), status)})
        with pytest.raises(RequestError):
            await crawler.fetch("試験花子")

    @pytest.mark.parametrize(
        ("token", "reason"),
        [
            (None, "没有设置"),
            ("  ", "没有设置"),
            ("0123456789abcdef0123456789abcdef", "读访问令牌"),
            ("head.bo\ndy.sign", "读访问令牌"),
        ],
    )
    async def test_unusable_token_sends_nothing(self, token: str | None, reason: str) -> None:
        crawler, requested = _crawler({}, token=token)
        assert reason in (crawler.not_configured_reason() or "")
        assert await crawler.fetch("試験花子") is None and requested == []
        outcome = await crawler.check_connectivity()
        assert (outcome.status, outcome.skip_reason) == (ConnectivityStatus.SKIPPED, SkipReason.MISSING_CREDENTIAL)


@pytest.mark.asyncio
async def test_token_is_trimmed() -> None:
    crawler, _ = _crawler({_search(HANAKO): {"results": []}}, token=f"  {TOKEN}\n")
    assert await crawler.fetch("試験花子") is None  # 请求头的核对在 ``_crawler`` 里


def test_known_ids_carry_the_tmdb_number() -> None:
    assert known_ids_for({"tmdb": "https://www.themoviedb.org/person/7-hanako"}, {}) == {"tmdb": "7"}
    assert known_ids_for({"tmdb": ""}, {}) == {}
