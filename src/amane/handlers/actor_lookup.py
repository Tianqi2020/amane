"""(fork, Q560) 演员库里没有的名字: 按名字查资料页是不是真人女演员 (清单 R-02). 只读: 不建演员实体、不写库.

请求走现有演员爬虫, 限速与熔断照旧."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..crawlers.actor import ActorMetadata
from ..crawlers.actor.base import ActorFetcher
from ..enums import ActorGender
from ..net.errors import SourceError
from ..utils.name_key import match_key

FEMALE_ACTRESS = "female_actress"
MALE = "male"
NOT_FOUND = "not_found"
FAILED = "lookup_failed"


@dataclass(frozen=True, slots=True)
class PageHit:
    site: str
    name: str
    gender: str
    birthday: str | None
    films: int
    url: str | None


@dataclass(frozen=True, slots=True)
class NameLookup:
    name: str
    verdict: str
    hits: tuple[PageHit, ...]
    errors: tuple[str, ...]


def _lists_name(page: ActorMetadata, name: str) -> bool:
    known = (page.name, page.current_name, *page.aliases)
    return match_key(name) in {match_key(n) for n in known if n}


async def lookup_names(crawlers: Mapping[str, ActorFetcher], names: Sequence[str]) -> list[NameLookup]:
    """``female_actress``: 有站点的页 (页上的名字对得上) 带着资料或作品且不是男性; 任何一页标男性记 ``male``;
    没有对得上的页记 ``not_found``, 其中有站点出错的记 ``lookup_failed`` (不能当查无此人)."""
    out: list[NameLookup] = []
    for name in names:
        hits: list[PageHit] = []
        errors: list[str] = []
        real = male = False
        for site, crawler in crawlers.items():
            try:
                page = await crawler.fetch(name)
            except SourceError as error:
                errors.append(f"{site}: {error.reason.value}")
                continue
            except Exception as error:  # 一站的意外错误不丢掉别的名字; 只记类型名
                errors.append(f"{site}: {type(error).__name__}")
                continue
            if page is None or not _lists_name(page, name):
                continue
            gender = page.gender.value if page.gender else ""
            films = len(page.film_numbers)
            hits.append(PageHit(site, page.name or "", gender, page.birthday, films, page.source_url))
            male = male or page.gender is ActorGender.MALE
            real = real or bool(page.birthday or page.height or page.image_urls or films)
        if male:
            verdict = MALE
        elif real:
            verdict = FEMALE_ACTRESS
        else:
            verdict = FAILED if errors else NOT_FOUND
        out.append(NameLookup(name, verdict, tuple(hits), tuple(errors)))
    return out
