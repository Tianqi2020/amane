"""(fork) 维基来源: 描述没写职业的条目与重复条目的取舍."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from amane.crawlers.actor.known_person import KnownPerson, known_person
from amane.crawlers.actor.sites.wikipedia import WikipediaActorCrawler
from amane.crawlers.actor.wiki_candidates import lead_says, same_birthday, search_languages
from amane.crawlers.http import HttpClient
from amane.net.errors import RequestError, SourceError

_NAME = "桜井あゆ"
_HAN = "桜井花"
_AV = "Q1079215"
_LEAD = "<p>桜井 あゆ（さくらい あゆ、1990年1月2日 - ）は、日本のAV女優。</p><h2>来歴</h2><p>2012年に出道。</p>"


def _claim(value: dict[str, str]) -> list[dict[str, Any]]:
    return [{"mainsnak": {"datavalue": {"value": value}}}]


@dataclass
class _Item:
    """一个 Wikidata 条目; ``desc`` 按检索语言给."""

    qid: str
    name: str = _NAME
    desc: dict[str, str] = field(default_factory=dict)
    aliases: tuple[str, ...] = ()
    job: str | None = None
    kind: str | None = "Q5"
    birthday: str | None = None
    page: str | None = None
    """日文词条的正文; 没有词条为空."""

    def hit(self, lang: str) -> dict[str, Any]:
        return {"id": self.qid, "label": self.name, "description": self.desc.get(lang, ""), "aliases": [*self.aliases]}

    def entity(self) -> dict[str, Any]:
        claims: dict[str, Any] = {}
        if self.job:
            claims["P106"] = _claim({"id": self.job})
        if self.kind:
            claims["P31"] = _claim({"id": self.kind})
        if self.birthday:
            claims["P569"] = _claim({"time": f"+{self.birthday}T00:00:00Z"})
        return {
            "labels": {"ja": {"value": self.name}},
            "aliases": {"ja": [{"value": a} for a in self.aliases]},
            "descriptions": {lang: {"value": v} for lang, v in self.desc.items()},
            "sitelinks": {"jawiki": {"title": self.qid}} if self.page is not None else {},
            "claims": claims,
        }


def _crawler(items: list[_Item], *, broken: frozenset[str] = frozenset()) -> tuple[WikipediaActorCrawler, list[str]]:
    """``broken``: 这些请求 (语言代码 / ``batch``) 失败. 返回爬虫与除检索外发出的请求 (条目号 / ``batch`` / ``page:<条目号>``)."""
    by_id = {item.qid: item for item in items}
    sent: list[str] = []

    async def get_json(url: str, **kwargs: object) -> object:
        query = parse_qs(urlsplit(url).query)
        action = query.get("action", [""])[0]
        if action == "wbsearchentities":
            lang = query["language"][0]
            if lang in broken:
                raise RequestError(url, "timeout")
            return {"search": [item.hit(lang) for item in items]}
        if action == "wbgetentities":
            sent.append("batch")
            if "batch" in broken:
                raise RequestError(url, "timeout")
            return {"entities": {qid: by_id[qid].entity() for qid in query["ids"][0].split("|")}}
        qid = url.rsplit("/", 1)[1].removesuffix(".json")
        sent.append(qid)
        return {"entities": {qid: by_id[qid].entity()}}

    async def get_text(url: str, **kwargs: object) -> str:
        qid = unquote(url.rsplit("/", 1)[1])
        sent.append(f"page:{qid}")
        return f'<html><body><div class="mw-parser-output">{by_id[qid].page}</div></body></html>'

    web = AsyncMock()
    web.get_json.side_effect = get_json
    web.get_text.side_effect = get_text
    return WikipediaActorCrawler(client=HttpClient(web=web, browser=None)), sent


_CASES: list[tuple[str, list[_Item], str | None, list[str]]] = [
    (
        "描述写明职业: 与原来一样只取这一个",
        [_Item("Q1", desc={"ja": "日本のAV女優"}, page=_LEAD), _Item("Q2", job=_AV, page=_LEAD)],
        "Q1",
        ["Q1", "page:Q1"],
    ),
    (
        "描述只写女優, 条目写明职业",
        [_Item("Q1", desc={"ja": "日本の女優"}, job=_AV, page=_LEAD)],
        "Q1",
        ["batch", "page:Q1"],
    ),
    (
        "只有英文描述写明职业",
        [_Item("Q1", desc={"en": "Japanese AV idol"}, page=_LEAD)],
        "Q1",
        ["batch", "page:Q1"],
    ),
    ("条目什么都没写, 导语第一句写明", [_Item("Q1", kind=None, page=_LEAD)], "Q1", ["batch", "page:Q1"]),
    (
        "名字是条目的别名",
        [_Item("Q1", name="別の名前", aliases=(_NAME,), job=_AV, page=_LEAD)],
        "Q1",
        ["batch", "page:Q1"],
    ),
    ("名字只是相近: 不核对", [_Item("Q1", name="桜井あゆみ", job=_AV, page=_LEAD)], None, []),
    (
        "同名的普通演员: 正文提到 AV 女優也不算",
        [_Item("Q1", page="<p>桜井あゆは、日本の女優。AV女優の桜井あゆとは別人。</p>")],
        None,
        ["batch", "page:Q1"],
    ),
    ("消歧义页、作品不取词条", [_Item("Q1", kind="Q4167410", page=_LEAD)], None, ["batch"]),
    ("没写职业又没有词条", [_Item("Q1")], None, ["batch"]),
    (
        "看导语最多两篇",
        [_Item(f"Q{i}", page="<p>日本の歌手。</p>") for i in (1, 2, 3)],
        None,
        ["batch", "page:Q1", "page:Q2"],
    ),
    (
        "重复条目: 先命中的没有词条, 换有词条的",
        [_Item("Q1", desc={"ja": "AV女優"}), _Item("Q2", desc={"ja": "AV女優"}, page=_LEAD)],
        "Q2",
        ["Q1", "Q2", "page:Q2"],
    ),
    (
        "重复条目: 有词条的那条没写职业",
        [_Item("Q1", desc={"ja": "AV女優"}, birthday="1990-01-02"), _Item("Q2", job=_AV, page=_LEAD)],
        "Q2",
        ["Q1", "batch", "page:Q2"],
    ),
    (
        "同名但生日不同: 不当重复条目",
        [
            _Item("Q1", desc={"ja": "AV女優"}, birthday="1990-01-02"),
            _Item("Q2", desc={"ja": "AV女優"}, birthday="1985-05-05", page=_LEAD),
            _Item("Q3", job=_AV, birthday="1985-05-05", page=_LEAD),
        ],
        "Q1",
        ["Q1", "Q2", "batch"],
    ),
    (
        "同批里先取有词条的",
        [_Item("Q1", job=_AV), _Item("Q2", job=_AV, page=_LEAD)],
        "Q2",
        ["batch", "page:Q2"],
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("items", "expected", "requests"), [c[1:] for c in _CASES], ids=[c[0] for c in _CASES])
async def test_which_entity_is_used(items: list[_Item], expected: str | None, requests: list[str]) -> None:
    crawler, sent = _crawler(items)
    meta = await crawler.fetch(_NAME)
    assert (meta.provider_ids["wikidata"] if meta else None) == expected
    assert sent == requests


_HERS = "1990-01-02"
_BIRTHDAY_CASES: list[tuple[str, KnownPerson, str, list[_Item], str | None, list[str]]] = [
    (
        "短别名: 生日相同的才是她, 接着看下一个",
        KnownPerson(_NAME, _HERS, frozenset({"なな"})),
        "なな",
        [
            _Item("Q1", name="なな", desc={"ja": "AV女優"}, birthday="1985-05-05", page=_LEAD),
            _Item("Q2", name="なな", job=_AV, birthday=_HERS, page=_LEAD),
        ],
        "Q2",
        ["Q1", "batch", "page:Q2"],
    ),
    (
        "罗马字别名: 条目没写生日, 以词条为准",
        KnownPerson(_NAME, _HERS, frozenset({"Ayu"})),
        "Ayu",
        [_Item("Q1", name="Ayu", desc={"ja": "AV女優"}, page=_LEAD)],
        None,
        ["Q1", "page:Q1"],
    ),
    (
        "通用别名, 库里没有可用的生日: 不请求",
        KnownPerson(_NAME, None, frozenset({"なな"})),
        "なな",
        [_Item("Q1", name="なな", desc={"ja": "AV女優"}, page=_LEAD)],
        None,
        [],
    ),
    (
        "展示名本身是短名: 差几天照用",
        KnownPerson("なな", _HERS, frozenset({"なな"})),
        "なな",
        [_Item("Q1", name="なな", desc={"ja": "AV女優"}, birthday="1990-01-03", page=_LEAD)],
        "Q1",
        ["Q1", "page:Q1"],
    ),
    (
        "展示名本身是短名: 差一年不是她",
        KnownPerson("なな", _HERS, frozenset({"なな"})),
        "なな",
        [_Item("Q1", name="なな", desc={"ja": "AV女優"}, birthday="1991-01-02", page=_LEAD)],
        None,
        ["Q1"],
    ),
    (
        "全名: 生日差几年照用, 交给身份核对",
        KnownPerson(_NAME, _HERS),
        _NAME,
        [_Item("Q1", desc={"ja": "AV女優"}, birthday="1993-01-02", page=_LEAD)],
        "Q1",
        ["Q1", "page:Q1"],
    ),
    (
        "全名相同, 只有生日差得多的: 照用, 交给身份核对",
        KnownPerson(_NAME, _HERS),
        _NAME,
        [_Item("Q1", desc={"ja": "AV女優"}, birthday="1970-01-02", page=_LEAD)],
        "Q1",
        ["Q1", "page:Q1"],
    ),
    (
        "描述没写职业的里面, 也先用生日差得少的",
        KnownPerson(_NAME, _HERS),
        _NAME,
        [
            _Item("Q1", job=_AV, birthday="1970-01-02", page=_LEAD),
            _Item("Q2", job=_AV, birthday="1991-01-02", page=_LEAD),
        ],
        "Q2",
        ["batch", "page:Q2"],
    ),
    (
        "全名相同的另一代人: 有更合适的候选时不用",
        KnownPerson(_NAME, _HERS),
        _NAME,
        [
            _Item("Q1", desc={"ja": "AV女優"}, birthday="1970-01-02", page=_LEAD),
            _Item("Q2", desc={"ja": "AV女優"}, birthday=_HERS, page=_LEAD),
        ],
        "Q2",
        ["Q1", "Q2", "page:Q2"],
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("person", "name", "items", "expected", "requests"),
    [c[1:] for c in _BIRTHDAY_CASES],
    ids=[c[0] for c in _BIRTHDAY_CASES],
)
async def test_birthday_rules_out_namesakes(
    person: KnownPerson, name: str, items: list[_Item], expected: str | None, requests: list[str]
) -> None:
    crawler, sent = _crawler(items)
    token = known_person.set(person)
    try:
        meta = await crawler.fetch(name)
    finally:
        known_person.reset(token)
    assert (meta.provider_ids["wikidata"] if meta else None) == expected
    assert sent == requests


@pytest.mark.parametrize(
    ("name", "expected"),
    [("桜井あゆ", ("ja",)), ("桜井花", ("ja", "zh")), ("Ayu", ("ja", "en")), ("桜井Ayu", ("ja", "zh"))],
)
def test_search_languages(name: str, expected: tuple[str, ...]) -> None:
    assert search_languages(name) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "broken", "expected"),
    [
        ([_Item("Q1", name=_HAN)], frozenset({"zh"}), None),
        ([_Item("Q1", name=_HAN, job=_AV)], frozenset({"zh"}), "Q1"),
        ([_Item("Q1", job=_AV)], frozenset({"batch"}), None),
        ([_Item("Q1", desc={"ja": "AV女優"}), _Item("Q2", job=_AV, page=_LEAD)], frozenset({"batch"}), "Q1"),
    ],
    ids=[
        "有语言没查成又没认出人: 报失败",
        "有语言没查成但认出了",
        "核对请求失败: 报失败",
        "已认出本人时核对失败不影响",
    ],
)
async def test_failed_requests_are_not_reported_as_absent(
    items: list[_Item], broken: frozenset[str], expected: str | None
) -> None:
    crawler, _ = _crawler(items, broken=broken)
    if expected is None:
        with pytest.raises(SourceError):
            await crawler.fetch(items[0].name)
        return
    meta = await crawler.fetch(items[0].name)
    assert meta is not None
    assert meta.provider_ids["wikidata"] == expected


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("1990-01-02", "1990-01-02", True),
        ("1990-01-02", None, True),
        ("1990-01-02", "1990-00-00", True),
        ("1990-01-02", "1991-00-00", False),
        ("1990-01-02", "1990-02-02", False),
    ],
)
def test_same_birthday(left: str | None, right: str | None, expected: bool) -> None:
    assert same_birthday(left, right) is expected


@pytest.mark.parametrize(
    ("overview", "expected"),
    [
        (None, False),
        ("", False),
        ("Aは日本の元セクシー女優。", True),
        ("Aは日本の歌手。\n\nAV女優とは別人。", False),
        ("A is a Japanese AV idol. She was born in Tokyo.", True),
    ],
)
def test_lead_says(overview: str | None, expected: bool) -> None:
    assert lead_says(overview, lambda text: "AV" in text) is expected
