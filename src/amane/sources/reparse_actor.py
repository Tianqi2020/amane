"""(fork) 演员资料页用存着的原文重新解析: 解析代码改了以后让存量演员快照跟上, 不上网 (影片那套见 ``reparse.py``).

由演员规则登记触发 (``RuleChange.reparse`` 写「哪几个站的解析改了」): 离线重算每位演员之前, 对这几个站的快照跑一遍现行解析,
结果写回 ``Actor.raw`` 与第一层 (取代旧行). 保留旧快照的情况: 解析出错 / 没有结果; 有值的项变空、作品变少 (记下来不自动采用).
没存原文的默认不联网 (用户: 缓存有效就不重刮), 只记下来, 等快照满期走到期刷新时
存下原文、按现行规则解析; 规则条目开了 ``RuleChange.refetch`` 的站 (旧代码解析错了又没有原文) 才排一次联网补抓. 用户定过的值在聚合时另行优先, 这里只动站点快照. 每位每站查过的结果记在第二层
``actor_reparse_checks``, 同一代码版本下不重复做 (中断后接着做).

接入一个新站点: 缺省用现行爬虫的 ``fetch(名字)`` 回放存着的网页; 查法不是按名字的站在 ``ENTRIES`` 里给自己的入口.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from parsel import Selector

from ..build_info import code_version
from ..crawlers.actor import ActorCrawler, ActorMetadata, actor_registry
from ..crawlers.actor.base import known_site_ids
from ..crawlers.actor.sites.avwiki_perfect import parse_works
from ..crawlers.cast_names import clean_cast_names, split_role_labels
from ..crawlers.http import HttpClient
from ..crawlers.parsing import is_same_name
from ..db.models import TaskType
from ..lineage import append_only as ao
from ..lineage import runtime as lineage_runtime
from ..parsing.actor_name import split_actor_aliases
from ..utils.name_key import match_key
from . import runtime as sources_runtime
from .reparse import ReplayWebClient, StoredPage, _stored_pages, _write
from .store import PAGE_FETCHES, SNAPSHOTS

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from .store import SourcesStore

logger = structlog.get_logger()

CHECKS = "actor_reparse_checks"
CHECK_COLUMNS = (
    "actor_id INTEGER NOT NULL, site_key TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, changed_fields TEXT"
)

CHECK_INDEXES = (f"CREATE INDEX IF NOT EXISTS ix_{CHECKS}_actor ON {CHECKS}(actor_id, site_key)",)
URL_INDEX_NAME = f"ix_{PAGE_FETCHES}_url"
URL_INDEX = f"CREATE INDEX IF NOT EXISTS {URL_INDEX_NAME} ON {PAGE_FETCHES}(url) WHERE page_sha256 IS NOT NULL"
"""没带网页的快照按网址找原文: 没有索引时每位演员扫一遍全表."""

Entry = Callable[[ActorCrawler, str, Mapping[str, Any]], Awaitable[ActorMetadata | None]]


async def _fetch_by_name(crawler: ActorCrawler, name: str, old: Mapping[str, Any]) -> ActorMetadata | None:
    return await crawler.fetch(name)


async def _fetch_by_fanza_id(crawler: ActorCrawler, name: str, old: Mapping[str, Any]) -> ActorMetadata | None:
    """(fork, Q529) DMM 女优档案按编号查: 编号取快照里的那一个."""
    token = known_site_ids.set(dict(old.get("provider_ids") or {}))
    try:
        return await crawler.fetch(name)
    finally:
        known_site_ids.reset(token)


ENTRIES: dict[str, Entry] = {"dmm": _fetch_by_fanza_id}
"""站点 -> 自己的重新解析入口; 没列的站用 ``fetch(快照里的名字)``."""

OLD_FILM_LIST_CAP = 200
"""演员页作品表旧的条数上限: 到了这么多又没列全的是被它截断的."""

_DOT = re.compile("[・･]")

_KEPT_FROM_OLD = ("fetched_at", "current_name", "current_name_basis")
"""抓取时间沿用原来那次; 改名线索只有当时的联网过程知道."""


@dataclass(frozen=True)
class Outcome:
    """``same`` 一样 / ``updated`` 有变化 / ``held`` 变空或作品变少, 保留旧值 / ``failed`` 解析不出, 保留旧值 /
    ``no_page`` 没存原文."""

    status: str
    reason: str = ""
    changed: tuple[str, ...] = ()
    payload: Mapping[str, Any] | None = None


def _has_work_rows(site: str, pages: Sequence[StoredPage]) -> bool:
    """(fork) 存着的页面上还有作品行."""
    return site == "avwiki_perfect" and any(
        parse_works(Selector(text=page.body.decode("utf-8", "replace"))) for page in pages
    )


def _own_rows_only(
    site: str, old: Mapping[str, Any], new: Mapping[str, Any], *, page_has_rows: bool = False
) -> frozenset[str]:
    """(fork) avwiki_perfect 改为只认写着页面主人的行后, 作品表本来就会变少: 旧快照没解析过共演者的, 这几项变少不算丢.
    页面有作品行、却一行都没认成主人的 (多半是主人名字对不上) 不豁免."""
    if page_has_rows and not new.get("film_numbers"):
        return frozenset()
    if site == "avwiki_perfect" and not old.get("film_costars_read") and new.get("film_costars_read"):
        return frozenset({"film_numbers", "films_oldest", "films_complete"})
    return frozenset()


def _lost(old: Mapping[str, Any], new: Mapping[str, Any], expected: frozenset[str] = frozenset()) -> str:
    emptied = [
        k
        for k, v in old.items()
        if k not in expected and v not in (None, "", [], {}) and new.get(k) in (None, "", [], {})
    ]
    if emptied:
        return "字段变空: " + "、".join(sorted(emptied))
    for field in ("film_numbers", "film_titles"):
        if field not in expected and (gone := set(old.get(field) or ()) - set(new.get(field) or ())):
            return f"作品变少: {field} 少了 {len(gone)} 个 ({'、'.join(sorted(gone)[:5])})"
    return _costars_lost(old, new)


def _spellings(name: str) -> list[str]:
    """(fork) 一个写法拆成可比对的各个名字: 本身、括号里的别名、「・」连写的各段 (只在比对时拆)."""
    head, aliases = split_actor_aliases(name)
    out = [name, head, *aliases]
    return [p for p in (*out, *(part for n in out for part in _DOT.split(n))) if p]


def _people(names: Sequence[str], owners: Sequence[str]) -> dict[str, str]:
    """(fork) 共演名单按现行清洗规则归一: 比对键 -> 写法 (拆标签、去非人名造成的减少不算); 页面主人不算."""
    parts = [part for name in names for part in split_role_labels(name).split("／") if part.strip()]
    cleaned = [clean for part in parts for clean in clean_cast_names(part, known=parts)]
    mine = [spelling for owner in owners for spelling in _spellings(owner)]
    others = [name for name in cleaned if not any(is_same_name(a, b) for a in _spellings(name) for b in mine)]
    return {match_key(part): part for name in others for part in _DOT.split(name) if part.strip()}


def _costars_lost(old: Mapping[str, Any], new: Mapping[str, Any]) -> str:
    """(fork) 两边都还列着的作品里, 共演者少了人."""
    before, after = old.get("film_costars") or {}, new.get("film_costars") or {}
    listed = set(new.get("film_numbers") or ())
    owners = [
        str(name)
        for snap in (old, new)
        for name in (snap.get("name"), snap.get("current_name"), *(snap.get("aliases") or ()))
        if name
    ]
    for number, names in before.items():
        if number not in listed:
            continue
        kept = _people(after.get(number) or (), owners)
        if gone := [name for key, name in _people(names, owners).items() if key not in kept]:
            return f"共演者变少: {number} 少了 {'、'.join(gone[:5])}"
    return ""


def _cut_short(old: Mapping[str, Any]) -> bool:
    """作品表是被旧上限截断的."""
    return not old.get("films_complete") and len(old.get("film_numbers") or ()) >= OLD_FILM_LIST_CAP


async def reparse_payload(site: str, old: Mapping[str, Any], pages: Sequence[StoredPage]) -> Outcome:
    """一份演员站点快照 (``Actor.raw[站]``) 用存着的网页重新解析; 不写任何库."""
    if not pages:
        return Outcome("no_page")
    stored = ActorMetadata.model_validate(old)
    crawler_cls = actor_registry.get(site)
    if crawler_cls is None or not stored.name:
        return Outcome("failed", "这个来源不支持重新解析")
    name = stored.name

    async def replay() -> tuple[ActorMetadata | None, list[str]]:
        web = ReplayWebClient(pages)
        try:
            crawler = crawler_cls(HttpClient(web=web, source=site))
            return await ENTRIES.get(site, _fetch_by_name)(crawler, name, old), web.missing
        except Exception:
            if web.missing:
                return None, web.missing
            raise
        finally:
            await web.close()

    try:
        # 解析是纯 CPU, 大演员页要近一秒: 放到线程里跑, 不占事件循环 (回放不联网, 用自己的循环)
        result, missing = await asyncio.to_thread(asyncio.run, replay())
    except Exception as exc:
        return Outcome("failed", f"解析出错: {type(exc).__name__}: {exc}"[:300])
    if missing:
        return Outcome("failed", f"缺页: {missing[0]}")
    if result is None:
        return Outcome("failed", "解析不出结果")
    # (fork) 比对也是纯 CPU (大演员的共演者比对要几秒): 同样放到线程里
    return await asyncio.to_thread(_compare, site, stored, old, result, pages)


def _compare(
    site: str, stored: ActorMetadata, old: Mapping[str, Any], result: ActorMetadata, pages: Sequence[StoredPage]
) -> Outcome:
    """(fork) 重新解析的结果与旧快照比: 一样 / 有变化 / 变少了保留旧值."""
    before = stored.model_dump(mode="json")
    after = result.model_dump(mode="json")
    for key in _KEPT_FROM_OLD:
        if key in before:
            after[key] = before[key]
    rows = not after.get("film_numbers") and _has_work_rows(site, pages)  # (fork)
    if reason := _lost(before, after, _own_rows_only(site, before, after, page_has_rows=rows)):
        return Outcome("held", reason)
    changed = tuple(sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k)))
    if not changed:
        return Outcome("same")
    return Outcome("updated", changed=changed, payload={**old, **after})


async def _pages(
    sources: SourcesStore, actor_id: int, site: str, url: str
) -> tuple[dict[str, Any] | None, list[StoredPage]]:
    """这份快照的存档网页: 第一层当前行带的; 没带的按网址找 (别的来源取过同一页也算). 返回 ``(第一层当前行, 网页)``."""
    conn = await sources.connection()
    async with conn.execute(
        f"SELECT id, subject_kind, subject_key, site_key, detail_url FROM {SNAPSHOTS} "
        "WHERE subject_kind = 'actor' AND subject_key = ? AND site_key = ? AND +superseded_by IS NULL "
        "ORDER BY id DESC LIMIT 1",
        [str(actor_id), site],
    ) as cursor:
        names = [column[0] for column in cursor.description]
        found = await cursor.fetchone()
    row = dict(zip(names, found, strict=True)) if found else None
    pages = await _stored_pages(sources, row["id"]) if row else []
    if not pages and url and sources.pages is not None:
        async with conn.execute(
            f"SELECT method, final_url, http_status, content_type, page_sha256 FROM {PAGE_FETCHES} "
            "WHERE url = ? AND page_sha256 IS NOT NULL ORDER BY fetched_at DESC, id DESC",
            [url],
        ) as cursor:
            for method, final_url, status, content_type, sha in await cursor.fetchall():
                if (body := await sources.pages.get(sha)) is not None:
                    pages = [StoredPage((method or "GET").upper(), url, final_url, status, content_type, body)]
                    break
    return row, pages


async def reparse_actor(
    repo: Repository,
    sources: SourcesStore,
    lineage: LineageStore,
    actor_id: int,
    sites: Sequence[str],
    refetch: Sequence[str] = (),
    absent: Sequence[str] = (),
) -> list[str]:
    """这位演员在 ``sites`` 上的快照重新解析并写回. 返回 ``refetch`` 里开了联网补抓的站中要补抓的 (同一代码版本下只返回一次):
    没存原文的; 作品表被旧上限截断、按存页又对不齐而保留旧快照的 (存页比快照早, 缺了这期间新添的作品).
    (fork, Q529) ``absent`` 里的站她还没有快照的也返回 (同样只返回一次), 由调用方排联网刮削取一次."""
    actor = await repo.get_actor(actor_id)
    if actor is None:
        return []
    checks = await lineage.connection()
    await ao.ensure_table(checks, CHECKS, CHECK_COLUMNS, indexes=CHECK_INDEXES)
    conn = await sources.connection()
    # (fork) Q413: 索引建过就不再为每位演员占写锁、提交一次
    async with conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (URL_INDEX_NAME,)) as cur:
        indexed = await cur.fetchone() is not None
    if not indexed:
        async with sources.write_lock:
            await conn.execute(URL_INDEX)
            await conn.commit()
    missing: list[str] = []
    for site in sites:
        old = (actor.raw or {}).get(site)
        if not isinstance(old, Mapping):
            continue
        done = await ao.current_rows(checks, CHECKS, {"actor_id": actor_id, "site_key": site})
        if any(row["code_version"] == code_version() for row in done):
            continue
        row, pages = await _pages(sources, actor_id, site, str(old.get("source_url") or ""))
        outcome = await reparse_payload(site, old, pages)
        if outcome.payload is not None:
            if not await repo.replace_actor_snapshot(actor_id, site, old, outcome.payload):
                continue  # 这期间刚重抓过: 新快照本来就是现行解析
            if row is not None:
                await _write(sources, row, outcome.payload, task_id=None)
        reason = outcome.reason
        if outcome.status == "no_page":
            reason = "没存原文, 已排补抓" if site in refetch else "没存原文, 等缓存到期"
            if site in refetch:
                missing.append(site)
        elif outcome.status == "held" and site in refetch and _cut_short(old):
            reason = f"{reason}; 作品表是截断的, 已排补抓"
            missing.append(site)
        if outcome.status in ("held", "failed"):
            logger.warning("actor reparse kept the old snapshot", actor_id=actor_id, site=site, reason=outcome.reason)
        await ao.append_row(
            checks,
            CHECKS,
            {
                "actor_id": actor_id,
                "site_key": site,
                "status": outcome.status,
                "reason": reason or None,
                "changed_fields": list(outcome.changed),
            },
            key={"actor_id": actor_id, "site_key": site},
            source="reparse",
        )
    for site in absent:  # (fork, Q529) 还没有快照的站: 没有可重新解析的, 记一行 (同一代码版本只排一次) 交调用方联网取
        if isinstance((actor.raw or {}).get(site), Mapping) or site in missing:
            continue
        done = await ao.current_rows(checks, CHECKS, {"actor_id": actor_id, "site_key": site})
        if any(row["code_version"] == code_version() for row in done):
            continue
        missing.append(site)
        await ao.append_row(
            checks,
            CHECKS,
            {
                "actor_id": actor_id,
                "site_key": site,
                "status": "no_page",
                "reason": "没有这个站的快照, 已排联网取一次",
                "changed_fields": [],
            },
            key={"actor_id": actor_id, "site_key": site},
            source="reparse",
        )
    return missing


async def reparse_before_recompute(
    repo: Repository,
    actor_id: int,
    sites: Sequence[str],
    refetch: Sequence[str],
    priority: int,
    absent: Sequence[str] = (),
) -> None:
    """演员离线重算的第一步: 重新解析这几个站; ``refetch`` 里的站没存原文时、``absent`` 里的站还没有快照时 (Q529) 另排一次只抓它们的联网刮削."""
    sources, lineage = sources_runtime.get_store(), lineage_runtime.get_store()
    if sources is None or lineage is None:
        return
    missing = await reparse_actor(repo, sources, lineage, actor_id, sites, refetch, absent)
    if missing:
        payload: dict[str, object] = {
            "actor_id": actor_id,
            "only_sites": missing,
            "refresh_sites": missing,
            "no_organize": True,
        }
        await repo.create_task(TaskType.ACTOR_SCRAPE, payload, priority=priority)
