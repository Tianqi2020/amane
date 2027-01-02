"""Wikidata 按编号查人 (``wikidata``): 补各站编号对照与多语言别名. 与 ``wikipedia`` (按名字搜、取维基正文) 是两个来源, 共用解析小工具.

只按**已知编号**找实体, 不按名字猜 (名字检索会把同名的人当成本人): 先用库里这位演员已有的 Wikidata Q 号直取; 没有 Q 号时用
FANZA 女优编号 (属性 ``P9781``) 反查 (``haswbstatement:P9781=<编号>``, 实体恰好一个才算, 0 个或多个都当没有). 编号经 ContextVar
``known_site_ids`` 由演员刮削传入 (``crawlers/actor/base.py``); 没有任何可用编号时不发请求, 返回 ``None`` (未命中不算来源失败).

实测 (2026-12-18, 葵つかさ FANZA 编号 1006229 → ``Q11621180``): 能取到 ja/zh/en 标签与别名、生日 (P569)、性别 (P21), 以及 IMDb (P345)、
TMDB (P4985)、X (P2002)、Instagram (P2003)、FANZA (P9781)、IAFD (P3869 / P12776)、XCITY (P14167) 等编号.
**Wikidata 上没有** minnano、javdb、stashdb、javlibrary 的编号属性 (属性列表与 SPARQL 按网址模板检索均无), 所以不产出这些键.

输出的 ``provider_ids`` 键: ``wikidata`` / ``fanza`` / ``imdb`` / ``tmdb`` / ``twitter`` / ``instagram`` 与 ``aggregate/actor_dup.py::SITE_KEYS``
的 ``wikipedia`` 组一致 (查重时按 ``wikipedia`` 组计一票, 同源: 来源组见 ``aggregate/actor_identity.py::INDEPENDENCE_GROUPS``); ``iafd`` /
``xcity`` 只当参考, 不进 ``SITE_KEYS``.

低可信: 声明 ``fill_only`` (库里字段已有值时不覆盖、不参与覆盖), 排在资料来源顺序最后 (``profile_order.py``). 生日只取精确到日的 (P569 精度 11).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from amane.enums import ActorGender, SiteName
from amane.net.connectivity import ConnectivityOutcome
from amane.net.errors import FailureReason, RequestError
from amane.plugins.models import SourceCapability

from ...base import CrawlerProfile
from ...host_gate import paced, site_interval
from ..base import ActorCrawler, known_site_ids
from ..models import ActorMetadata
from .wikipedia import (
    _P21_GENDER,
    WIKIDATA_HOST,
    WIKIDATA_MIN_INTERVAL,
    _label_aliases,
    _prefer_label,
    _provider_ids,
    checked_api_answer,
    name_labels,
)

HOST = WIKIDATA_HOST
MIN_INTERVAL = WIKIDATA_MIN_INTERVAL
"""同一主机相邻请求的最小间隔 (秒)."""

FANZA_PROPERTY = "P9781"
_DAY_PRECISION = 11
"""Wikidata 时间值精度: 11 = 日."""

_NAME_LANGUAGES = ("ja", "zh", "zh-hans", "zh-hant", "zh-cn", "zh-tw", "zh-hk", "en")
"""取名字与别名的语言 (其余语言多为音译, 不进别名)."""

# 参考键 (不进 ``SITE_KEYS``): 属性号 -> provider_ids 键
_REFERENCE_PROPERTIES = {"P3869": "iafd", "P12776": "iafd_uuid", "P14167": "xcity"}


def _claims(entity: dict[str, Any], pid: str) -> list[dict[str, Any]]:
    claims = entity.get("claims")
    entries = claims.get(pid) if isinstance(claims, dict) else None
    return (
        [e for e in entries if isinstance(e, dict) and e.get("rank") != "deprecated"]
        if isinstance(entries, list)
        else []
    )


def _claim_value(entity: dict[str, Any], pid: str) -> Any:
    """第一条非弃用声明的值 (优先 ``preferred`` 级)."""
    entries = sorted(_claims(entity, pid), key=lambda e: e.get("rank") != "preferred")
    for entry in entries:
        snak = entry.get("mainsnak")
        value = snak.get("datavalue", {}).get("value") if isinstance(snak, dict) else None
        if value not in (None, ""):
            return value
    return None


def _birthday(entity: dict[str, Any]) -> str | None:
    """P569 精确到日的生日 (``YYYY-MM-DD``); 只到年 / 月的不要."""
    value = _claim_value(entity, "P569")
    if not isinstance(value, dict) or value.get("precision", 0) < _DAY_PRECISION:
        return None
    time = value.get("time")
    if not isinstance(time, str) or len(time) < 11 or time[0] not in "+-":
        return None
    day = time[1:11]
    return day if time[0] == "+" and day[5:7] != "00" and day[8:10] != "00" else None


def _gender(entity: dict[str, Any]) -> ActorGender | None:
    value = _claim_value(entity, "P21")
    return _P21_GENDER.get(value.get("id", "")) if isinstance(value, dict) else None


def _names(entity: dict[str, Any]) -> tuple[str | None, list[str]]:
    """主名 (ja > zh > en 的标签) 与别名 (其它语言标签 + ja / zh / en 的别名, 去重保序)."""
    labels = entity.get("labels")
    labels = labels if isinstance(labels, dict) else {}
    name = _prefer_label(labels)
    out = [a for a in _label_aliases(labels) if a != name]
    aliases = entity.get("aliases")
    for lang in _NAME_LANGUAGES:
        items = aliases.get(lang) if isinstance(aliases, dict) else None
        for item in items if isinstance(items, list) else []:
            value = str(item.get("value") or "").strip() if isinstance(item, dict) else ""
            if value and value != name and value not in out:
                out.append(value)
    return name, out


def entity_provider_ids(qid: str, entity: dict[str, Any]) -> dict[str, str]:
    ids = _provider_ids(qid, entity)
    for pid, key in _REFERENCE_PROPERTIES.items():
        value = _claim_value(entity, pid)
        if isinstance(value, str) and value and key not in ids:
            ids[key] = value
    return ids


def to_metadata(qid: str, entity: dict[str, Any]) -> ActorMetadata | None:
    """实体 → 档案; 没有任何名字时 ``None``."""
    name, aliases = _names(entity)
    if not name:
        return None
    labels = entity.get("labels")
    return ActorMetadata(
        name=name,
        aliases=aliases,
        name_labels=name_labels(labels) if isinstance(labels, dict) else {},  # (fork)
        gender=_gender(entity),
        birthday=_birthday(entity),
        provider_ids=entity_provider_ids(qid, entity),
        source_url=f"https://www.wikidata.org/wiki/{qid}",
        fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def fanza_of(entity: dict[str, Any]) -> str | None:
    value = _claim_value(entity, FANZA_PROPERTY)
    return str(value) if isinstance(value, str) and value else None


class WikidataActorCrawler(ActorCrawler):
    fill_only = True  # (fork) 低可信: 只填空, 不覆盖别的来源

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.WIKIDATA,
            base_url="https://www.wikidata.org",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE, ActorGender.MALE}),
            headers={"User-Agent": "amane-actor-client/1.0 (+metadata sync)"},
        )

    async def check_connectivity(self) -> ConnectivityOutcome:
        return await self.client.check(
            f"{self.base_url}/w/api.php?action=query&meta=siteinfo&format=json",
            cookies=self.cookies,
            headers=self.headers,
        )

    def request_key(self, name: str) -> str:
        """请求只由编号决定, 与查找名无关: 同一位演员的几个查找名只试一次."""
        return "wikidata-by-id"

    async def _get_json(self, url: str) -> Any:
        """取 JSON; 404 是「没有」(``None``), 其它失败冒泡."""
        try:
            data = await paced(
                self.client,
                HOST,
                site_interval(self.client, HOST, self.config, SiteName.WIKIDATA, MIN_INTERVAL),
                lambda: self.client.get_json(url, cookies=self.cookies, headers=self.headers),
            )
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        return checked_api_answer(data, url)

    async def _fetch(self, name: str) -> ActorMetadata | None:
        ids = known_site_ids.get() or {}
        fanza = (ids.get("fanza") or "").strip()
        qid = (ids.get("wikidata") or "").strip().upper()
        if not qid.startswith("Q") and fanza:
            qid = await self._qid_by_fanza(fanza)
        if not qid.startswith("Q") or not qid[1:].isdigit():
            return None
        entity = await self._entity(qid)
        if entity is None:
            return None
        qid = str(entity.get("id") or qid)  # (fork) Q 号被合并时用目标号
        on_page = fanza_of(entity)
        if fanza and on_page and on_page != fanza:
            self.logger.info("wikidata entity has another fanza id, skipped", qid=qid, known=fanza, found=on_page)
            return None
        return to_metadata(qid, entity)

    async def _qid_by_fanza(self, fanza: str) -> str:
        """FANZA 女优编号反查: 恰好一个实体才返回其 Q 号, 否则空串."""
        query = quote(f"haswbstatement:{FANZA_PROPERTY}={fanza}")
        data = await self._get_json(f"{self.base_url}/w/api.php?action=query&list=search&srsearch={query}&format=json")
        hits = data.get("query", {}).get("search") if isinstance(data, dict) else None
        titles = [h.get("title") for h in hits if isinstance(h, dict)] if isinstance(hits, list) else []
        return str(titles[0]) if len(titles) == 1 and isinstance(titles[0], str) else ""

    async def _entity(self, qid: str) -> dict[str, Any] | None:
        data = await self._get_json(f"{self.base_url}/wiki/Special:EntityData/{qid}.json")
        entities = data.get("entities") if isinstance(data, dict) else None
        if not isinstance(entities, dict):
            return None
        entity = entities.get(qid)
        if entity is None and len(entities) == 1:
            # (fork) Q 号被合并 (重定向) 后应答以目标号为键
            ((target, entity),) = entities.items()
            if not isinstance(entity, dict) or entity.get("id") != target:
                return None
        return entity if isinstance(entity, dict) else None

    async def _search(self, name: str) -> str | None:
        raise NotImplementedError("WikidataActorCrawler overrides _fetch()")

    async def _scrape(self, url: str) -> ActorMetadata | None:
        raise NotImplementedError("WikidataActorCrawler overrides _fetch()")
