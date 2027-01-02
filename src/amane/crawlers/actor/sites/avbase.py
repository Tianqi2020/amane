"""``/talents/{名}`` 聚合同一人物的多个名義, ``actors[]`` 即别名; 三围 / 生日来自 ``meta.basic_info``.

站点没有演员检索入口, ``/talents?q=`` 返回 404, 因此直接按名字构造 URL, 由站点把别名解析到人物页.
不存在的名義以 404 表达, 属于未命中而非来源失败. ``overview`` 不取: ``profile`` 出现率仅 5% 且含 HTML.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from amane.enums import ActorGender, SiteName
from amane.net.errors import FailureReason, RequestError, SourceError
from amane.plugins.models import SourceCapability
from amane.utils.dates import normalize_calendar_date
from amane.utils.film_page_date import film_entries  # (fork)

from ...base import CrawlerProfile
from ...http import capture_detail  # (fork)
from ...parsing import next_data_props
from ..avbase_credits import LatestCredit, WorkRecord, latest_original_credit, work_records  # (fork)
from ..base import ActorCrawler
from ..film_numbers import expand_listed_numbers  # (fork)
from ..models import ActorMetadata

_MALE_NOTE = "男優"
# 备注是来源对这个人的分类标签, 不全是性别: 「男の娘」「ニューハーフ」没有对应的 ActorGender 值, 性别保持未知 (None),
# 原文记进 ``ActorMetadata.note``; 性别未知的演员照常查女优站, 不因此被当成男优或被跳过.
_MAX_FILMS = 1000
_MONTHS = {
    m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)
}
# ``works[].min_date`` 是 JS 的 Date 字符串 (``Fri Mar 05 2027 09:00:00 GMT+0900 (...)``).
_JS_DATE_RE = re.compile(r"^\w{3} (?P<month>\w{3}) (?P<day>\d{1,2}) (?P<year>\d{4})")


class AvbaseActorCrawler(ActorCrawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.AVBASE,
            base_url="https://www.avbase.net",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            # 男优也有 talent 页; 只声明 FEMALE 会在按性别裁站时跳过男优档案.
            genders=frozenset({ActorGender.FEMALE, ActorGender.MALE}),
        )

    async def _search(self, name: str) -> str | None:
        target = name.strip()
        if not target:
            return None
        return f"{self.base_url}/talents/{quote(target, safe='')}"

    async def _scrape(self, url: str) -> ActorMetadata | None:
        try:
            with capture_detail():  # (fork) 原文存进第一层: 署名规则改了按原文重算 (``credit_from_page``)
                text = await self.client.get_html(url, cookies=self.cookies)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        props = next_data_props(text)
        if props is None:  # (fork) 认不出的 200 页 (维护页 / 改版页) 不当「站内没有」
            raise SourceError(FailureReason.EMPTY_RESPONSE, url=url, detail="unrecognized_page")
        talent = props.get("talent")
        if not isinstance(talent, dict):
            return None
        return build_metadata(talent, url=url, works=props.get("works"), total=props.get("total"))


def credit_from_page(text: str) -> LatestCredit | None:
    """(fork) 留存的演员页原文按现行规则看出的最新署名; 不是演员页或没有作品表时 ``None``."""
    props = next_data_props(text)
    talent = props.get("talent") if props else None
    return latest_original_credit(props.get("works"), talent.get("id")) if props and isinstance(talent, dict) else None


_ACTRESS_ID = re.compile(r"(?:%3D|=)actress(?:%2F|/)id(?:%3D|=)(\d+)")


def _name_ids(talent: dict[str, Any]) -> dict[str, str]:
    """(fork) 名字 -> DMM 女优编号 (名字表各条链接里的 ``actress/id=``)."""
    found: dict[str, str] = {}
    for entry in [talent.get("primary"), *_actors(talent)]:
        if not isinstance(entry, dict) or not (name := _text(entry.get("name"))):
            continue
        if (match := _ACTRESS_ID.search(_text(entry.get("url")) or "")) is not None:
            found.setdefault(name, match[1])
    return found


def name_ids_from_page(text: str) -> dict[str, str]:
    """(fork) 留存的演员页原文里各名字的 DMM 女优编号."""
    props = next_data_props(text)
    talent = props.get("talent") if props else None
    return _name_ids(talent) if isinstance(talent, dict) else {}


def records_from_page(text: str) -> list[WorkRecord]:
    """(fork) 留存的演员页原文里的作品 (认再版用)."""
    props = next_data_props(text)
    return work_records(props.get("works")) if props else []


def build_metadata(
    talent: dict[str, Any], *, url: str, works: object = None, total: object = None
) -> ActorMetadata | None:
    primary = talent.get("primary")
    if not isinstance(primary, dict):
        return None
    name = _text(primary.get("name"))
    if not name:
        return None
    info = _basic_info(talent)
    note = _text(primary.get("note"))
    numbers, oldest, truncated = _film_numbers(works)
    credit = latest_original_credit(works, talent.get("id"))  # (fork) 最新艺名按原创作品的署名
    return ActorMetadata(
        name=name,
        aliases=[n for actor in _actors(talent) if (n := _text(actor.get("name"))) and n != name],
        gender=ActorGender.MALE if note == _MALE_NOTE else None,
        note=note or None,
        birthday=normalize_calendar_date(_text(info.get("birthday"))),
        birthplace=_text(info.get("prefectures")) or None,
        height=_int(info.get("height")),
        bust=_int(info.get("bust")),
        waist=_int(info.get("waist")),
        hip=_int(info.get("hip")),
        cup=_text(info.get("cup")) or None,
        image_urls=[image] if (image := _text(primary.get("image_url"))) else [],
        provider_ids={"avbase": str(talent["id"])} if talent.get("id") is not None else {},
        source_url=url,
        film_numbers=numbers,
        film_entries=_film_entries(works, numbers),  # (fork)
        # 页面只给一页作品; 总数缺失时也按没列全处理.
        films_complete=not truncated and isinstance(total, int) and len(numbers) >= total,
        films_oldest=oldest,
        current_name=credit.name if credit is not None else None,
        current_name_basis=credit.basis if credit is not None else None,
        credited_names=dict(credit.credited) if credit is not None else {},
        original_credits=dict(credit.originals) if credit is not None else {},
        solo_credits=dict(credit.solo) if credit is not None else {},
        name_ids=_name_ids(talent),
    )


def _film_numbers(works: object) -> tuple[list[str], str | None, bool]:
    """作品番号 (大写, 去重保序, 最多 ``_MAX_FILMS`` 个)、留下的作品里最早的日期、是否被截断."""
    if not isinstance(works, list):
        return [], None, False
    dated: dict[str, str | None] = {}
    for work in works:
        if not isinstance(work, dict):
            continue
        number = _text(work.get("work_id")).upper()
        if not number:
            continue
        date = _work_date(work)
        if dated.get(number) is None:
            dated[number] = date
    kept = list(dated)[:_MAX_FILMS]
    dates = [d for n in kept if (d := dated[n])]
    return kept, (min(dates) if dates else None), len(dated) > len(kept)


def _work_date(work: dict[str, Any]) -> str | None:
    match = _JS_DATE_RE.match(_text(work.get("min_date")))
    if not match or match["month"] not in _MONTHS:
        return None
    return f"{match['year']}-{_MONTHS[match['month']]:02d}-{int(match['day']):02d}"


def _film_entries(works: object, kept: list[str]) -> dict[str, str]:
    """(fork) 留下的作品: 番号 -> 「日期 片名开头」."""
    if not isinstance(works, list):
        return {}
    wanted = set(kept)
    return film_entries(
        (listed, _work_date(work), _text(work.get("title")))
        for work in works
        if isinstance(work, dict) and (number := _text(work.get("work_id")).upper()) in wanted
        for listed in expand_listed_numbers([number])
    )


def _basic_info(talent: dict[str, Any]) -> dict[str, Any]:
    meta = talent.get("meta")
    info = meta.get("basic_info") if isinstance(meta, dict) else None
    return info if isinstance(info, dict) else {}


def _actors(talent: dict[str, Any]) -> list[dict[str, Any]]:
    actors = talent.get("actors")
    return [a for a in actors if isinstance(a, dict)] if isinstance(actors, list) else []


def _int(value: object) -> int | None:
    text = _text(value)
    return int(text) if text.isdigit() else None


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
