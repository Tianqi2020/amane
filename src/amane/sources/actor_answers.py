"""(fork) 演员版的「查无」记忆: 读第一层来源库里某站对某位演员最近一次的答复, 期限内的「没有」这次不再请求.

与影片版 (``sources.answered``) 分开: 同一个站键影片和演员用的是两个爬虫, 作废时刻不能共用.

- ``still_missing``: 期限 ``miss_ttl``; 按这次拿去问的名字 / 编号 / 详情页网址 / 生日 (``asked_keys``) 判断, 比上次问过的多出任何一项就再问.
  问过什么记在 ``fetch_attempts.note`` (``encode_asked``), 没记的旧「没有」只有名字时算数, 有编号或网址时照问.
- 改了某站的演员解析 / 检索代码, 在 ``ACTOR_ANSWERS_INVALID_BEFORE`` 登记, 此前的「没有」一律作废.
- ``answers_of_task``: 同一个任务号 (重启后接着跑的任务) 已经写进第一层的快照与「没有」, 供重跑沿用.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..build_info import code_version
from ..net.errors import FailureReason
from .store import decode_payload

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from .store import SourcesStore

logger = structlog.get_logger(__name__)

ACTOR_ANSWERS_INVALID_BEFORE: dict[str, str] = {
    "theporndb": "2026-12-16T00:00:00Z",  # 此前没设密钥, 没真发请求
    "wikipedia": "2026-12-23T12:00:00Z",  # 此前查人不准
    "javdatabase": "2026-12-26T14:15:00Z",  # 此前没有罗马字名也记成没有
}
"""站键 → UTC 时刻 (ISO 8601): 早于它的演员「没有」作废. 改了某站的演员解析 / 检索代码, 在这里加一条."""

DEFAULT_MISS_DAYS = 30
_ID_SITES: dict[str, tuple[str, ...]] = {"dmm": ("fanza",), "wikidata": ("wikidata", "fanza"), "tmdb": ("tmdb",)}
"""按编号查人的站 → 它读的编号键 (``handlers/actor_scrape.py::known_ids_for``)."""
_BORN_SITES = frozenset({"wikipedia", "tmdb", "av_league"})
"""按库里生日决定问不问、认不认的站 (``crawlers/actor/known_person.py``)."""
_LOCAL_SITES = frozenset({"gfriends"})
"""查本机索引的站: 沿用省不了请求, 索引更新后还会晚拿到, 不记「没有」(同影片版 ``answered._LOCAL_SITES``)."""
_DEFINITE_REASONS = (None, FailureReason.NOT_FOUND.value)


@dataclass(frozen=True, slots=True)
class ActorAnswer:
    """某站对某位演员最近一次的结果."""

    outcome: str
    """``miss`` / ``hit`` (有比尝试更晚的快照) / 其它尝试结果."""
    at: datetime
    asked: frozenset[str] | None = None
    """那次拿去问的名字 / 编号 / 网址; ``None`` = 旧记录没记."""


@dataclass(frozen=True, slots=True)
class TaskAnswers:
    """同一个任务已经写进第一层的结果."""

    snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    """站键 → 快照原文."""
    misses: frozenset[str] = frozenset()


def miss_ttl(cache_max_age_days: int) -> timedelta:
    """演员「没有」的期限 (也是启动补排的间隔); 快照永不过期 (0) 时仍按默认值."""
    return timedelta(days=cache_max_age_days if cache_max_age_days > 0 else DEFAULT_MISS_DAYS)


def asked_keys(
    site: str, names: Sequence[str], ids: Mapping[str, str], known_url: str | None, born: str | None = None
) -> frozenset[str]:
    """``born``: 爬虫拿来判断的那个生日 (``KnownPerson.birthday``)."""
    keys = {f"name:{name}" for name in names}
    keys.update(f"id:{key}:{ids[key]}" for key in _ID_SITES.get(site, ()) if key in ids)
    if known_url:
        keys.add(f"url:{known_url}")
    if born and site in _BORN_SITES:
        keys.add(f"born:{born}")
    return frozenset(keys)


def encode_asked(keys: Collection[str]) -> str:
    return json.dumps({"asked": sorted(keys)}, ensure_ascii=False)


def decode_asked(note: str | None) -> frozenset[str] | None:
    try:
        data = json.loads(note or "")
    except ValueError:
        return None
    asked = data.get("asked") if isinstance(data, dict) else None
    if not isinstance(asked, list) or not all(isinstance(key, str) for key in asked):
        return None
    return frozenset(asked)


def _moment(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _invalidated(site: str, at: datetime) -> bool:
    floor = ACTOR_ANSWERS_INVALID_BEFORE.get(site)
    return floor is not None and at < _moment(floor)


def still_missing(
    answer: ActorAnswer | None, keys: frozenset[str], *, now: datetime, ttl: timedelta, site: str
) -> bool:
    """上次答复的「没有」这次能不能直接沿用."""
    if site in _LOCAL_SITES or answer is None or answer.outcome != "miss":
        return False
    if _invalidated(site, answer.at) or now - answer.at >= ttl:
        return False
    if answer.asked is None:
        return not any(key.startswith(("id:", "url:")) for key in keys)
    return keys <= answer.asked


async def load_actor_answers(
    store: SourcesStore | None, actor_ids: Collection[int] | None = None
) -> dict[int, dict[str, ActorAnswer]]:
    """演员 → 站键 → 最近一次结果; ``actor_ids`` 为 ``None`` 时读全部. 来源库没启用、还没建或读失败返回空 (照常请求).

    取到资料不记尝试, 只有快照: 比最近一次尝试更晚 (或同时) 的快照算 ``hit``."""
    out: dict[int, dict[str, ActorAnswer]] = {}
    if store is None or not Path(store.path).exists():
        return out
    chunks: list[tuple[str, ...] | None] = (
        [None] if actor_ids is None else list(batched({str(i) for i in actor_ids}, 500, strict=False))
    )
    try:
        conn = await store.connection()
        for chunk in chunks:
            args: tuple[str, ...] = chunk or ()
            where = "subject_kind = 'actor' AND actor_id IS NOT NULL"
            if chunk is not None:
                where += f" AND subject_key IN ({','.join('?' * len(chunk))})"
            sql = (
                "SELECT actor_id, site_key, outcome, reason, fetched_at, note FROM fetch_attempts WHERE id IN "
                f"(SELECT MAX(id) FROM fetch_attempts WHERE {where} GROUP BY actor_id, site_key)"
            )
            async with conn.execute(sql, args) as cur:
                for actor_id, site, outcome, reason, at, note in await cur.fetchall():
                    if outcome == "miss" and reason not in _DEFINITE_REASONS:
                        outcome = "error"
                    out.setdefault(int(actor_id), {})[str(site)] = ActorAnswer(
                        str(outcome), _moment(at), decode_asked(note)
                    )
            snapshot_sql = (
                f"SELECT actor_id, site_key, MAX(fetched_at) FROM snapshots WHERE {where} GROUP BY 1, 2",
                "SELECT actor_id, site_key, MAX(seen_at) FROM snapshot_seen "
                f"JOIN (SELECT id AS sid, actor_id, site_key FROM snapshots WHERE {where}) ON sid = snapshot_id "
                "GROUP BY 1, 2",
            )
            for sql in snapshot_sql:
                async with conn.execute(sql, args) as cur:
                    for actor_id, site, at in await cur.fetchall():
                        sites = out.get(int(actor_id), {})
                        found = sites.get(str(site))
                        if found is not None and _moment(at) >= found.at:
                            sites[str(site)] = ActorAnswer("hit", _moment(at))
    except Exception:
        logger.warning("actor answers lookup failed", exc_info=True)
        return {}
    return out


async def answers_of_task(
    store: SourcesStore,
    actor_id: int,
    task_id: int,
    since: datetime,
    *,
    fresh_sites: Collection[str] = (),
) -> TaskAnswers:
    """这个任务为这位演员已经写进第一层的结果. ``since`` 是沿用起点 (任务创建时间, 或并入重问请求的时刻; 不带时区按 UTC):
    任务号重置过, 早于它的是同号旧任务的. ``fresh_sites``: 点名重取的站, 只沿用当前代码版本写的. 读失败返回空."""
    moment = since if since.tzinfo else since.replace(tzinfo=UTC)
    floor = moment.astimezone(UTC).isoformat(timespec="seconds")
    args = (str(actor_id), task_id, floor)
    current = code_version()

    def _old_code(site: str, version: str) -> bool:
        return site in fresh_sites and version != current

    snapshots: dict[str, dict[str, Any]] = {}
    latest: dict[str, str] = {}
    try:
        conn = await store.connection()
        for sql in (
            "SELECT site_key, payload, fetched_at, code_version FROM snapshots "
            "WHERE subject_kind = 'actor' AND subject_key = ? AND task_id = ? AND fetched_at >= ?",
            "SELECT s.site_key, s.payload, seen.seen_at, seen.code_version FROM snapshot_seen AS seen "
            "JOIN snapshots AS s ON s.id = seen.snapshot_id "
            "WHERE s.subject_kind = 'actor' AND s.subject_key = ? AND seen.task_id = ? AND seen.seen_at >= ?",
        ):
            async with conn.execute(sql, args) as cur:
                for site, blob, at, version in await cur.fetchall():
                    if not _old_code(str(site), str(version)) and str(at) >= latest.get(str(site), ""):
                        latest[str(site)] = str(at)
                        snapshots[str(site)] = decode_payload(blob)
        async with conn.execute(
            "SELECT site_key, outcome, fetched_at, code_version FROM fetch_attempts "
            "WHERE id IN (SELECT MAX(id) FROM fetch_attempts "
            "WHERE subject_kind = 'actor' AND subject_key = ? AND task_id = ? AND fetched_at >= ? GROUP BY site_key)",
            args,
        ) as cur:
            misses = frozenset(
                str(site)
                for site, outcome, at, version in await cur.fetchall()
                if outcome == "miss"
                and not _old_code(str(site), str(version))
                and not _invalidated(str(site), _moment(str(at)))
            )
    except Exception:
        logger.warning("actor task answers lookup failed", actor_id=actor_id, exc_info=True)
        return TaskAnswers()
    return TaskAnswers(snapshots, misses)
