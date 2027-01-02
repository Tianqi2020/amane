"""(fork) TMDB 官方接口的演员来源 (``tmdb``): 主要补简介. 只访问 ``api.themoviedb.org``, 没有做网站页面的抓取.

凭据是 TMDB 账号设置里的「API 读访问令牌」(很长, 含两个点), 填在站点配置的 ``api_token``, 经 ``Authorization`` 头发送. 同一页上较短的
「API 密钥」只能写进网址, 会随网址进入日志, 不支持.

查人: 库里已有 TMDB 编号 (维基数据条目给的) 时直接按编号取; 没有时按名字搜, 只看标记为成人演员的结果 (TMDB 以影视演员为主, 同名的人多),
名字或别名与查找名相同的恰好一位才采用, 同名的别人以库里的生日排除 (``actor/known_person.py``).

简介按站点设置的 ``languages`` 依序取第一个有正文的语言. 另取性别与生日, 由志愿者编辑、部分抄自维基, 可信度低: 声明 ``fill_only``, 别的站
有生日时它的生日也不参与计票 (``aggregate/actor_identity.py::PASSIVE_SITES``). 别名、头像与社交帐号不取: 别的来源更全, 别名里还会混入别人的名字.

接口条款: 非商业使用免费, 须在界面注明来源 (``web/src/components/layout/tmdb-credit.tsx``).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from pydantic import BaseModel, Field

from ....enums import ActorGender, SiteName
from ....net.connectivity import ConnectivityOutcome, SkipReason
from ....net.errors import FailureReason, RequestError, SourceError
from ....parsing.actor_name import normalize_actor_name
from ....plugins.models import SourceCapability
from ....utils.language import has_han, has_kana
from ...base import CrawlerProfile
from ...parsing import is_same_name
from ..base import ActorCrawler, known_site_ids
from ..known_person import current_person
from ..models import ActorMetadata
from .wikipedia import WIKI_LANGUAGES

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

MAX_CANDIDATES = 3
"""搜索结果没列别名, 要逐个取详情才能核对名字: 最多取几位."""

_GENDER = {1: ActorGender.FEMALE, 2: ActorGender.MALE}
_FULL_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TOKEN = re.compile(r"[\w-]+\.[\w-]+\.[\w-]+", re.ASCII)
_CHINESE_REGIONS = ("CN", "SG")
"""同是中文时简体地区在前."""

_SENTENCE = re.compile(r"[^。！？.!?\n]*(?:[。！？.!?]+[)）」』\"”]*[^\S\n]*|\n|$)")
_SENTENCE_END = re.compile(r"[。！？.!?]")
_WIKI_LEAD = re.compile(r"^\s*From Wikipedia, the free encyclopedia\.?\s*", re.IGNORECASE)
_WIKI_CREDIT = re.compile(r"\s*Description above (?:is )?from the Wikipedia\b.*", re.IGNORECASE | re.DOTALL)
_REAL_NAME = re.compile(r"本名|真名[はが是为為叫:：]|\b(?:real|birth|legal) name\b", re.IGNORECASE)
_MIN_PHRASE = 40
"""没有句号的文字至少这么长才算简介, 更短的只是「日本 AV 女優」这样的短语."""


class _TranslationText(BaseModel):
    name: str | None = None
    biography: str | None = None


class _Translation(BaseModel):
    iso_639_1: str = ""
    iso_3166_1: str = ""
    data: _TranslationText = Field(default_factory=_TranslationText)


class _Translations(BaseModel):
    translations: list[_Translation] = Field(default_factory=list)


class TmdbPerson(BaseModel):
    """``/person/{id}?append_to_response=translations`` 里用到的字段."""

    id: int
    name: str | None = None
    also_known_as: list[str] | None = None
    adult: bool = False
    gender: int | None = None
    birthday: str | None = None
    translations: _Translations = Field(default_factory=_Translations)

    @property
    def full_birthday(self) -> str | None:
        return self.birthday if self.birthday and _FULL_DATE.fullmatch(self.birthday) else None

    def names(self) -> list[str]:
        """主名、别名与各语言的名字, 去重保序."""
        translated = (t.data.name for t in self.translations.translations)
        cleaned = (normalize_actor_name(n) for n in (self.name, *(self.also_known_as or ()), *translated) if n)
        return list(dict.fromkeys(n for n in cleaned if n))


class _Hit(BaseModel):
    id: int
    name: str | None = None
    original_name: str | None = None
    adult: bool = False


class _HitPage(BaseModel):
    results: list[_Hit] = Field(default_factory=list)


def clean_biography(text: str | None) -> str | None:
    """删除抄自维基的开头与署名段、写本名的句子 (不公开的个人信息); 剩下的不成句时为 ``None``."""
    body = _WIKI_CREDIT.sub("", _WIKI_LEAD.sub("", (text or "").replace("\r\n", "\n")))
    body = "".join(s for s in _SENTENCE.findall(body) if not _REAL_NAME.search(s)).strip()
    return body if body and (_SENTENCE_END.search(body) or len(body) >= _MIN_PHRASE) else None


def pick_biography(translations: Iterable[_Translation], languages: Sequence[str]) -> str | None:
    """按语言优先级取第一个有正文的简介."""
    ordered = sorted(translations, key=lambda t: t.iso_3166_1 not in _CHINESE_REGIONS)
    for language in languages:
        for item in ordered:
            if item.iso_639_1 == language and (text := clean_biography(item.data.biography)):
                return text
    return None


def _is_east_asian(name: str) -> bool:
    return has_kana(name) or has_han(name)


def _main_name(person: TmdbPerson, wanted: str, *, by_id: bool) -> str | None:
    """页面主名. TMDB 多以罗马字为主名、日文名写在别名栏: 主名没有日文写法时, 与查找名相同的那个日文名就是主名.

    日文主名与查找名不同时照实返回, 由身份核对处置; 按编号取的 (``by_id``) 已确定是本人, 名字只是选写法."""
    names = person.names()
    japanese = next(
        (t.data.name for t in person.translations.translations if t.iso_639_1 == "ja" and t.data.name), None
    )
    main = next((n for n in (japanese, person.name) if n and _is_east_asian(n)), None)
    if (by_id or main is None) and any(is_same_name(n, normalize_actor_name(wanted)) for n in names):
        return wanted
    return main or next((n for n in names if _is_east_asian(n)), None) or person.name


def to_metadata(
    person: TmdbPerson, wanted: str, *, languages: Sequence[str] = WIKI_LANGUAGES, by_id: bool = False
) -> ActorMetadata | None:
    """档案 → 演员元数据; 没有名字时为 ``None``."""
    name = _main_name(person, wanted, by_id=by_id)
    if not name:
        return None
    matched = wanted if not is_same_name(name, wanted) and _same(wanted, person.names()) else None
    return ActorMetadata(
        name=name,
        aliases=[matched] if matched else [],  # 只带查到她的那个名字, 供身份核对
        gender=_GENDER.get(person.gender or 0),
        birthday=person.full_birthday,
        overview=pick_biography(person.translations.translations, languages),
        provider_ids={"tmdb": str(person.id)},
        source_url=f"https://www.themoviedb.org/person/{person.id}",
    )


class TmdbActorCrawler(ActorCrawler):
    fill_only = True

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.TMDB,
            base_url="https://api.themoviedb.org/3",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE, ActorGender.MALE}),
        )

    def _token(self) -> str:
        return (self.config.api_token or "").strip() if self.config is not None else ""

    def not_configured_reason(self) -> str | None:
        token = self._token()
        if not token:
            return "没有设置 API token"
        if not _TOKEN.fullmatch(token):
            return "API token 要填 TMDB 的「API 读访问令牌」(API Read Access Token), 不是较短的「API 密钥」"
        return None

    async def check_connectivity(self) -> ConnectivityOutcome:
        """``/authentication`` 同时验证令牌与连通性."""
        if self.not_configured_reason() is not None:
            return ConnectivityOutcome.skipped(SkipReason.MISSING_CREDENTIAL, "api_token")
        return await self.client.check(f"{self.base_url}/authentication", headers=self._auth())

    def _auth(self) -> dict[str, str]:
        return {**self.headers, "Authorization": f"Bearer {self._token()}", "Accept": "application/json"}

    async def _get(self, path: str, params: Mapping[str, str]) -> Any:
        """404 是「没有」(``None``), 其它失败冒泡."""
        try:
            data = await self.client.get_json(f"{self.base_url}{path}?{urlencode(params)}", headers=self._auth())
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        # (fork) 应答里没有请求的东西 (出错对象等) 不是「站内没有」
        if not isinstance(data, dict) or not ("id" in data or "results" in data):
            raise SourceError(FailureReason.API_ERROR, detail="unrecognized answer")
        return data

    async def _person(self, person_id: str) -> TmdbPerson | None:
        data = await self._get(f"/person/{person_id}", {"language": "ja-JP", "append_to_response": "translations"})
        return TmdbPerson.model_validate(data) if isinstance(data, dict) else None

    async def _fetch(self, name: str) -> ActorMetadata | None:
        if self.not_configured_reason() is not None or not name.strip():
            return None
        languages = WIKI_LANGUAGES if self.config is None else tuple(self.config.languages)
        known = (known_site_ids.get() or {}).get("tmdb", "")
        if known.isdigit() and (person := await self._person(known)) is not None:
            return to_metadata(person, name, languages=languages, by_id=True)
        if not current_person().worth_asking(name.strip()):
            return None
        person = await self._by_name(name.strip())
        return to_metadata(person, name, languages=languages) if person is not None else None

    async def _by_name(self, name: str) -> TmdbPerson | None:
        data = await self._get("/search/person", {"query": name, "include_adult": "true", "language": "ja-JP"})
        hits = _HitPage.model_validate(data).results if isinstance(data, dict) else []
        adults = [hit for hit in hits if hit.adult]
        if not adults:
            if any(_same(name, (hit.name, hit.original_name)) for hit in hits):
                self.logger.info("tmdb has a person of this name who is not an adult performer, skipped", name=name)
            return None
        adults.sort(key=lambda hit: not _same(name, (hit.name, hit.original_name)))
        people = [await self._person(str(hit.id)) for hit in adults[:MAX_CANDIDATES]]
        her = current_person()
        matched = [p for p in people if p is not None and _same(name, p.names()) and her.may_be(name, p.full_birthday)]
        matched = [p for p in matched if not her.is_far(p.full_birthday)] or matched
        if len(matched) > 1:
            self.logger.info("several tmdb people match the name exactly, skipped", name=name, count=len(matched))
        return matched[0] if len(matched) == 1 else None

    async def _search(self, name: str) -> str | None:
        raise NotImplementedError("TmdbActorCrawler overrides _fetch()")

    async def _scrape(self, url: str) -> ActorMetadata | None:
        raise NotImplementedError("TmdbActorCrawler overrides _fetch()")


def _same(wanted: str, names: Iterable[str | None]) -> bool:
    key = normalize_actor_name(wanted)
    return any(is_same_name(normalize_actor_name(n), key) for n in names if n)
