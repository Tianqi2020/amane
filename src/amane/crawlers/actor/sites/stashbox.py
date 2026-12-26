"""stash-box 演员来源: JAVStash 与 StashDB.

``queryPerformers`` 的 ``name`` 加引号精确查一律 0 条, ``alias`` 过滤被忽略 (返回全部演员), 因此只用 ``names``
(名字与消歧义的模糊检索), 再在本地按名字 / 别名精确比对, 不回退首条. 精确命中多人时不猜, 返回 None.
站点规则、请求限速与白名单校验见 ``crawlers/stashbox``.
"""

import re
from typing import override
from urllib.parse import urlsplit

from ....enums import ActorGender, SiteName
from ....net.connectivity import ConnectivityOutcome
from ....plugins.models import SourceCapability
from ...base import CrawlerProfile
from ...parsing import fold_name, normalize_name
from ...stashbox.models import GENDERS, Performer
from ...stashbox.site import build_client, missing_credential, probe
from ..base import ActorCrawler
from ..models import ActorMetadata

PER_PAGE = 25
MAX_PAGES = 2
"""没命中且总数超过一页时再取第 2 页, 最多 2 页."""

_FULL_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 链接主机 (去掉 www.) → provider_ids 键. 只收 ``aggregate/actor_dup.py::normalize_id`` 认得出同一页面的站;
# DMM / FANZA 的演员列表链接以查询参数区分演员, 取最后一段会让所有演员同值, 不收.
_HOST_KEYS: dict[str, str] = {
    "minnano-av.com": "minnano",
    "wikidata.org": "wikidata",
    "imdb.com": "imdb",
    "twitter.com": "twitter",
    "x.com": "twitter",
    "instagram.com": "instagram",
    "iafd.com": "iafd",
    "freeones.com": "freeones",
    "indexxx.com": "indexxx",
    "xslist.org": "xslist",  # (fork) 网页存档来源按这个编号查人, 本站从不请求
}


def performer_names(performer: Performer) -> list[str]:
    """档案名与全部别名."""
    return [name for name in (performer.name, *performer.aliases) if normalize_name(name)]


def exact_matches(performers: list[Performer], name: str) -> list[Performer]:
    """档案名或别名与 ``name`` 精确相同 (NFKC 折叠、忽略大小写) 的条目; 已删除条目不参与."""
    wanted = fold_name(name)
    if not wanted:
        return []
    return [p for p in performers if not p.deleted and any(fold_name(n) == wanted for n in performer_names(p))]


def _positive(value: int | None) -> int | None:
    return value if value is not None and value > 0 else None


def _image_urls(performer: Performer) -> list[str]:
    ranked = sorted(performer.images, key=lambda image: image.width * image.height, reverse=True)
    return list(dict.fromkeys(image.url for image in ranked if image.url.strip()))


def _provider_ids(performer: Performer, own_key: str) -> dict[str, str]:
    ids: dict[str, str] = {own_key: performer.id} if performer.id else {}
    for link in performer.urls:
        host = (urlsplit(link.url).hostname or "").removeprefix("www.").casefold()
        key = _HOST_KEYS.get(host) or (_HOST_KEYS.get(host.split(".", 1)[-1]) if host.count(".") > 1 else None)
        if key is not None and key not in ids:
            ids[key] = link.url.strip()
    return ids


def to_metadata(performer: Performer, *, own_key: str, host: str) -> ActorMetadata | None:
    """档案 → 演员元数据; 无名字时为 None. 性别只映射女 / 男, 原始标签另存 ``source_gender``."""
    name = normalize_name(performer.name)
    if not name:
        return None
    aliases = list(dict.fromkeys(a for a in (normalize_name(x) for x in performer.aliases) if a and a != name))
    gender = GENDERS.get(performer.gender)
    return ActorMetadata(
        name=name,
        current_name=name,
        aliases=aliases,
        gender=gender if gender in {ActorGender.FEMALE, ActorGender.MALE} else None,
        source_gender=performer.gender or None,
        birthday=performer.birth_date if _FULL_DATE.match(performer.birth_date) else None,
        height=_positive(performer.height),
        bust=_positive(performer.band_size),
        waist=_positive(performer.waist_size),
        hip=_positive(performer.hip_size),
        cup=normalize_name(performer.cup_size) or None,
        tagline=normalize_name(performer.disambiguation) or None,
        image_urls=_image_urls(performer),
        provider_ids=_provider_ids(performer, own_key),
        source_url=f"https://{host}/performers/{performer.id}" if performer.id and host else None,
    )


class StashBoxActorCrawler(ActorCrawler):
    """JAVStash / StashDB 共用实现; 子类只给 ``profile``."""

    @override
    def not_configured_reason(self) -> str | None:
        missing = missing_credential(self.config)
        return None if missing is None else f"没有设置 {missing}"

    @override
    async def check_connectivity(self) -> ConnectivityOutcome:
        return await probe(self.client, self.config, self.base_url)

    @override
    async def _fetch(self, name: str) -> ActorMetadata | None:
        if self.config is None or missing_credential(self.config) is not None or not name.strip():
            return None
        api = build_client(self.client, self.config, endpoint=self.base_url, site=str(self.name))
        for page_number in range(1, MAX_PAGES + 1):
            page = await api.query_performers(
                {"names": name.strip(), "page": page_number, "per_page": PER_PAGE, "sort": "NAME", "direction": "ASC"}
            )
            if page is None:
                return None
            matched = exact_matches(page.performers, name)
            if len(matched) == 1:
                return to_metadata(matched[0], own_key=str(self.name), host=urlsplit(self.base_url).netloc)
            if matched:
                self.logger.info("several performers match the name exactly, skipped", name=name, count=len(matched))
                return None
            if page.count <= page_number * PER_PAGE:
                break
        return None

    @override
    async def _search(self, name: str) -> str | None:
        raise NotImplementedError("StashBoxActorCrawler overrides _fetch()")

    @override
    async def _scrape(self, url: str) -> ActorMetadata | None:
        raise NotImplementedError("StashBoxActorCrawler overrides _fetch()")


class JavStashActorCrawler(StashBoxActorCrawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.JAVSTASH,
            base_url="https://javstash.org/graphql",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
        )


_JAPANESE_SCRIPT = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uff66-\uff9f]")
"""假名与汉字 (含半角片假名)."""


class StashDbActorCrawler(StashBoxActorCrawler):
    """StashDB 只用于欧美演员: 名字含假名或汉字的不查 (站上的日本演员只有罗马字名, 2026-12-17 实测随机女演员只命中 13%)."""

    @override
    async def _fetch(self, name: str) -> ActorMetadata | None:
        if _JAPANESE_SCRIPT.search(name):
            return None
        return await super()._fetch(name)

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.STASHDB,
            base_url="https://stashdb.org/graphql",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE, ActorGender.MALE}),
        )
