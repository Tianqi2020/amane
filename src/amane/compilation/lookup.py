"""到 avbase 补查片库里还不知道收录关系的影片.

搜索页一次给出约 30 部作品, 每部都带收录关系, 所以同一品番缺得多时按品番翻页, 缺得少时才逐部查.
请求走 avbase 刮削来源自己的通道 (代理与限速相同), 同一主机串行; 被限速、拦截或出错立即停, 已取到的保留, 下次接着查.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote

from ..crawlers.host_gate import paced
from ..net.errors import FailureReason, SourceError
from .avbase import AvbaseWork, parse_works, pick_work
from .models import LibraryFilm
from .numbers import number_key, split_label
from .relations import classify_children

if TYPE_CHECKING:
    from ..crawlers.http import HttpClient
    from .store import CompilationStore

__all__ = [
    "LookupReport",
    "Query",
    "plan_cover_lookups",
    "plan_lookups",
    "plan_title_lookups",
    "run_lookups",
    "unchecked_members",
]

HOST = "www.avbase.net"
INTERVAL = 6.0
"""相邻两次请求的最小间隔 (秒)."""
GROUP_MIN = 3
"""同一品番至少缺这么多部才翻品番页."""
MAX_PAGES = 60
PAGE_SIZE = 30
RETRY_AFTER = timedelta(days=90)
"""站内没有的番号隔这么久再查一次: 收录名单由网友补, 旧片也会新增条目."""


@dataclass(frozen=True, slots=True)
class Query:
    term: str
    wanted: frozenset[str]
    """要找的番号 (比对键); 都见到就不再翻页."""
    paged: bool = False
    mark: str = ""
    """查过后记在 ``lookups`` 里的词, 空就用 ``term``."""


@dataclass(slots=True)
class LookupReport:
    requests: int = 0
    works: int = 0
    pending: int = 0
    """还没查的检索词数."""
    stopped: str | None = None


def unchecked_members(
    films: Iterable[LibraryFilm], works: Iterable[AvbaseWork], skip: Collection[str]
) -> dict[str, str]:
    """片库影片的收录名单里, 还没到站点查过的番号 (比对键 -> 番号). 要知道它们的发售日, 才分得清谁收录谁.

    名单里已经写着发售日的 (详情页) 不用查. ``skip``: 查过的与暂停处理的番号. 片库里有的也要查: 片库的日期与站点的常差几天, 不能拿来比先后.
    """
    library = {number_key(film.number): film.number for film in films}
    known: dict[str, list[AvbaseWork]] = {}
    for work in works:
        known.setdefault(work.key, []).append(work)
    return {
        ref.key: number
        for key in library.keys() & known.keys()
        for work in known[key]
        for group in classify_children(library[key], work.children).groups
        for ref in group
        if ref.release is None
        and (number := library.get(ref.key, ref.number)) not in skip
        and pick_work(ref, known.get(ref.key, ())) is None
    }


def _by_label(missing: Iterable[tuple[str, str]], recent: Collection[str], pages: Callable[[str], int]) -> list[Query]:
    """同一品番缺得多时翻品番页, 否则逐部查; 整个品番要翻的页数比缺的部数还多时, 逐部查的请求更少."""
    labels: dict[str, dict[str, str]] = {}
    for key, number in missing:
        labels.setdefault(split_label(number), {})[key] = number
    queries: list[Query] = []
    for label, numbers in sorted(labels.items(), key=lambda item: (-len(item[1]), item[0])):
        if len(numbers) >= GROUP_MIN and label not in recent and len(numbers) >= pages(label):
            queries.append(Query(label, frozenset(numbers), paged=True))
        else:
            queries += [Query(number, frozenset({key})) for key, number in numbers.items()]
    return queries


def _page_counts(numbers: Iterable[str]) -> Callable[[str], int]:
    """各品番大约有几页, 按见过的最大编号估."""
    top: dict[str, int] = {}
    for number in numbers:
        if digits := re.findall(r"\d+", number):
            label = split_label(number)
            top[label] = max(top.get(label, 0), int(digits[-1]))
    return lambda label: top.get(label, 0) // PAGE_SIZE + 1


def plan_lookups(
    films: Iterable[LibraryFilm],
    works: Sequence[AvbaseWork],
    looked_up: Mapping[str, str],
    *,
    now: datetime,
    held: Collection[str] = (),
) -> list[Query]:
    """要查的检索词: 先是已知名单里的片 (查到发售日才能下结论), 再是片库影片, 最后是收录它们的合集.

    查过没有的番号在 ``RETRY_AFTER`` 之内不再查; ``held`` 是暂停处理的番号, 它们自己与只为它们才要查的都不查.
    """
    films = [film for film in films if film.number not in held]
    cutoff = now - RETRY_AFTER
    recent = {term for term, stamp in looked_up.items() if datetime.fromisoformat(stamp) > cutoff} | set(held)
    known = {work.key for work in works}
    members = unchecked_members(films, works, recent)
    pages = _page_counts([*(film.number for film in films), *(work.number for work in works), *members.values()])
    labels = {split_label(number) for number in members.values()}
    first, rest = list(members.items()), []
    for film in films:
        key = number_key(film.number)
        if key and key not in known and key not in members and film.number not in recent:
            (first if split_label(film.number) in labels else rest).append((key, film.number))
    queries = _by_label(first, recent, pages) + _by_label(rest, recent, pages)
    library = {number_key(film.number) for film in films}
    owners = {
        parent.key: parent.number
        for work in works
        if work.key in library
        for parent in work.parents
        if parent.key not in known and parent.number not in recent
    }
    planned = {query.term for query in queries}
    queries += [Query(number, frozenset({key})) for key, number in sorted(owners.items()) if number not in planned]
    return queries


_COVER_MARK = "covers:"
"""为 DUGA 封面查过的词另记一份: 同一个品番为收录关系翻过页, 当时可能还没有记封面."""


def plan_cover_lookups(
    wanted: Iterable[str],
    works: Sequence[AvbaseWork],
    looked_up: Mapping[str, str],
    *,
    now: datetime,
    held: Collection[str] = (),
) -> list[Query]:
    """``wanted`` (封面偏小的番号) 里, 站点有这部作品而存着的那份没记封面的, 再查一次. 站点上还没见过的由 ``plan_lookups`` 查."""
    cutoff = now - RETRY_AFTER
    recent = {
        term.removeprefix(_COVER_MARK)
        for term, stamp in looked_up.items()
        if term.startswith(_COVER_MARK) and datetime.fromisoformat(stamp) > cutoff
    } | set(held)
    unrecorded = {work.key for work in works} - {work.key for work in works if work.covers is not None}
    missing = [(key, number) for number in wanted if number not in recent and (key := number_key(number)) in unrecorded]
    pages = _page_counts([*(number for _, number in missing), *(work.number for work in works)])
    return [replace(query, mark=f"{_COVER_MARK}{query.term}") for query in _by_label(missing, recent, pages)]


_TITLE_MARK = "titles:"
"""(fork) 为系列清单缺的日文标题查过的词."""


def plan_title_lookups(
    wanted: Iterable[str],
    works: Sequence[AvbaseWork],
    looked_up: Mapping[str, str],
    *,
    now: datetime,
    held: Collection[str] = (),
) -> list[Query]:
    """(fork) ``wanted`` (系列清单里缺日文标题的番号) 里缓存没有的. 别处按同一番号查过而缓存没有的, 站点上就是没有, 也不再查."""
    cutoff = now - RETRY_AFTER
    recent = {
        term.removeprefix(_TITLE_MARK) for term, stamp in looked_up.items() if datetime.fromisoformat(stamp) > cutoff
    } | set(held)
    known = {work.key for work in works}
    missing = {
        key: number for number in wanted if number not in recent and (key := number_key(number)) and key not in known
    }
    pages = _page_counts([*missing.values(), *(work.number for work in works)])
    queries = _by_label(missing.items(), recent, pages)
    return [replace(query, mark=f"{_TITLE_MARK}{query.term}") for query in queries]


JAVBUS_MARK = "javbus:"
"""(fork) 为系列清单缺的日文标题问过 javbus 的番号."""
JAVBUS_RETRY_MARK = "javbus-retry:"
"""(fork) javbus 暂时失败 (残缺页、单个番号服务器错误或超时) 的番号: 隔 ``JAVBUS_RETRY_AFTER`` 再问."""
JAVBUS_RETRY_AFTER = timedelta(days=1)


def plan_javbus_lookups(
    wanted: Iterable[str], works: Sequence[AvbaseWork], looked_up: Mapping[str, str], *, now: datetime
) -> list[str]:
    """(fork) ``wanted`` (补过一遍仍缺日文标题的番号) 里 avbase 已问过、javbus 近期没问过的.

    avbase 问过 = 缓存里有这个番号 (只是用不上), 或按番号查过. 按品番翻页没翻到的下次会逐部查, 那时才算.
    """
    cutoff = now - RETRY_AFTER
    recent = {term for term, stamp in looked_up.items() if datetime.fromisoformat(stamp) > cutoff}
    short = now - JAVBUS_RETRY_AFTER
    failed = {term for term, stamp in looked_up.items() if datetime.fromisoformat(stamp) > short}
    known = {work.key for work in works}
    asked = {
        key: number
        for number in wanted
        if (key := number_key(number))
        and f"{JAVBUS_MARK}{number}" not in recent
        and f"{JAVBUS_RETRY_MARK}{number}" not in failed
        and (key in known or number in recent or f"{_TITLE_MARK}{number}" in recent)
    }
    return list(asked.values())


async def run_lookups(
    client: HttpClient,
    store: CompilationStore,
    queries: Sequence[Query],
    *,
    limit: int,
    on_request: Callable[[int], Awaitable[None]] | None = None,
) -> LookupReport:
    """发满 ``limit`` 个请求后不再开始下一个检索词; 已开始翻页的品番翻完, 否则下次又从第一页翻起.

    翻的页数到了要找的部数还没找齐就停, 剩下的由下一次计划逐部查, 不会更多.
    """
    report = LookupReport(pending=len(queries))
    for query in queries:
        if report.requests >= limit:
            return report
        wanted = set(query.wanted)
        for page in range(1, (min(MAX_PAGES, len(wanted)) if query.paged else 1) + 1):
            url = f"https://{HOST}/works?q={quote(query.term)}" + (f"&page={page}" if page > 1 else "")
            report.requests += 1
            try:
                html = await paced(client, HOST, INTERVAL, lambda url=url: client.get_html(url))
            except SourceError as exc:
                if exc.reason is FailureReason.NOT_FOUND:
                    break
                report.stopped = f"{exc.reason}: {query.term}"
                return report
            found = parse_works(html)
            if found is None:
                report.stopped = f"页面没有作品数据: {query.term}"
                return report
            await store.put_works(found)
            report.works += len(found)
            if on_request is not None:
                await on_request(report.requests)
            wanted -= {work.key for work in found}
            if not found or not wanted:
                break
        await store.mark_looked_up([query.mark or query.term])
        report.pending -= 1
    return report
