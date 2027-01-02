"""DMM / FANZA 女优档案 (``dmm``): 按女优编号取身高与三围 (官方档来源, 没有生日).

``https://api.video.dmm.co.jp/graphql`` 的 ``actress(id)`` 免登录 (2026-12-20 实测, 日本出口): ``name`` / ``nameRuby`` / ``height`` /
``bust`` (写成 ``87(G)``, 含罩杯) / ``waist`` / ``hip`` / ``imageUrl``; **没有生日和出身地** (查这两个字段会报校验错误); 不存在的编号返回 ``actress: null``.

只按**已知编号**查, 不按名字猜: 编号来自库里影片的署名 (DMM 给出的女优编号, ``actor_site_ids``; 演员页 / 维基里记的 FANZA 编号也认), 由演员刮削经
``known_site_ids`` 的 ``fanza`` 键传入 (``handlers/actor_scrape.known_ids_for``); 没有编号时不发请求、返回 ``None`` (未命中不算来源失败).
编号即身份: 结果带 ``provider_ids['fanza']``, 身份核对据此认「DMM 女优编号与库里影片署名里的编号一致」(官方编号, 作品级硬证据).

生日档次表里 ``dmm`` 在片商官方 / 本人 / 事务所之后、聚合站之前 (``actor_scraping.birthday_source_tiers``); 它也参与身高与三围的分档表决.
头像地址只记进快照, 不声明头像能力 (头像来源仍是 ``image_sites``).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from amane.enums import ActorGender, SiteName
from amane.net.connectivity import ConnectivityOutcome
from amane.net.errors import FailureReason, SourceError
from amane.plugins.models import SourceCapability

from ....parsing.actor_name import split_actor_aliases
from ...base import CrawlerProfile
from ...host_gate import paced, site_interval
from ..base import ActorCrawler, known_site_ids
from ..models import ActorMetadata

GRAPHQL_URL = "https://api.video.dmm.co.jp/graphql"
HOST = "api.video.dmm.co.jp"
MIN_INTERVAL = 1.0
"""同一主机相邻请求的最小间隔 (秒); 一位演员 1 次请求."""

ACTRESS_QUERY = """query FetchActress($id: ID!) {
  actress(id: $id) {
    id
    name
    nameRuby
    height
    bust
    waist
    hip
    imageUrl
  }
}"""

_NUMBER = re.compile(r"\d{2,3}")
_BUST = re.compile(r"(\d{2,3})\s*(?:[(（]\s*([A-Za-z]{1,2})\s*[)）])?")
_NO_IMAGE = ("noimage", "nowprinting", "now_printing")


def actress_payload(actress_id: str) -> dict[str, Any]:
    return {"operationName": "FetchActress", "variables": {"id": actress_id}, "query": ACTRESS_QUERY}


def _cm(value: object) -> int | None:
    """``"161"`` -> 161; 空 / ``"0"`` / 不是两三位数字 -> ``None``."""
    found = _NUMBER.fullmatch(str(value or "").strip())
    return int(found.group()) if found else None


def parse_actress(data: object, actress_id: str) -> ActorMetadata | None:
    """GraphQL 应答的 ``data.actress`` -> 档案; 没有这位女优 (``null``) 或没有名字返回 ``None``."""
    actress = data.get("actress") if isinstance(data, dict) else None
    if not isinstance(actress, dict):
        return None
    name, aliases = split_actor_aliases(str(actress.get("name") or ""))  # 改过名的写成 ``新名（旧名）``
    if not name:
        return None
    # (fork, Q529, 清单 B-29) 官方读音 (``nameRuby``, 改过名的同样写成 ``新读音（旧读音）``) 当别名收下
    ruby, former = split_actor_aliases(str(actress.get("nameRuby") or ""))
    aliases = [*aliases, *(r for r in dict.fromkeys([ruby, *former]) if r and r != name and r not in aliases)]
    bust_text = str(actress.get("bust") or "").strip()
    bust = _BUST.fullmatch(bust_text)
    image = str(actress.get("imageUrl") or "").strip()
    return ActorMetadata(
        name=name,
        aliases=aliases,
        gender=ActorGender.FEMALE,
        height=_cm(actress.get("height")),
        bust=int(bust.group(1)) if bust else None,
        cup=bust.group(2).upper() if bust and bust.group(2) else None,
        waist=_cm(actress.get("waist")),
        hip=_cm(actress.get("hip")),
        image_urls=[image] if image.startswith("http") and not any(mark in image.lower() for mark in _NO_IMAGE) else [],
        provider_ids={"fanza": actress_id},
        source_url=f"https://video.dmm.co.jp/av/list/?actress={actress_id}",
        fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


class DmmActorCrawler(ActorCrawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.DMM,
            base_url="https://video.dmm.co.jp",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
            headers={"origin": "https://video.dmm.co.jp"},
        )

    async def check_connectivity(self) -> ConnectivityOutcome:
        return await self.client.check(self.base_url, cookies=self.cookies, headers=self.headers)

    def request_key(self, name: str) -> str:
        """请求只由编号决定, 与查找名无关: 同一位演员的几个查找名只试一次."""
        return "dmm-by-id"

    async def _fetch(self, name: str) -> ActorMetadata | None:
        actress_id = ((known_site_ids.get() or {}).get("fanza") or "").strip()
        if not actress_id.isdigit():
            return None
        response = await paced(
            self.client,
            HOST,
            site_interval(self.client, HOST, self.config, SiteName.DMM, MIN_INTERVAL),
            lambda: self.client.post_json(
                GRAPHQL_URL, json=actress_payload(actress_id), headers=self.headers, cookies=self.cookies
            ),
        )
        if isinstance(response, dict) and response.get("errors"):
            raise SourceError(FailureReason.API_ERROR, detail=str(response["errors"])[:200], url=GRAPHQL_URL)
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):  # (fork) 没有 data 的应答不是「站内没有」
            raise SourceError(FailureReason.API_ERROR, detail="no data in graphql answer", url=GRAPHQL_URL)
        return parse_actress(data, actress_id)

    async def _search(self, name: str) -> str | None:
        raise NotImplementedError("DmmActorCrawler overrides _fetch()")

    async def _scrape(self, url: str) -> ActorMetadata | None:
        raise NotImplementedError("DmmActorCrawler overrides _fetch()")
