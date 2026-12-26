"""(fork) 「哪个站对哪部片 / 哪位演员答复过」: 读第一层来源库 (``sources.db``), 缺项补查与「查无」记忆共用这一份.

答复过 = 取到过快照, 或明确答复没有 (``fetch_attempts`` 的 ``miss`` / ``empty`` / ``clue_mismatch``, 以及取回了页面但没有可用数据).
请求出错、被拦、被限速的不算.

「查无」记忆 (``known_miss_keys`` + ``known_misses_scope``): 同一站同一番号上次答复「没有」且还在有效期内, 刮削直接沿用这个答复, 不发请求
(``aggregate.engine._fetch_node``). 有效期按影片新旧: 发行 ``NEW_RELEASE_DAYS`` 天内 (或发行日不详) ``NEW_MISS_TTL``, 其它 ``OLD_MISS_TTL``.
改了番号规则或某站的解析代码, 在 ``ANSWERS_INVALID_BEFORE`` 登记, 此前的「没有」一律作废 (重新去问); 用户手动重刮不沿用.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING

import structlog

from ..net.errors import FailureReason

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Mapping

    from ..aggregate.models import FetchAttempt
    from .store import SourcesStore

logger = structlog.get_logger(__name__)

REMEMBERED_MISS = "remembered_miss"
"""``SourceError.detail``: 沿用上次的「没有」, 这次没发请求."""

ANY_SITE = "*"
ANSWERS_INVALID_BEFORE: dict[str, datetime] = {
    "hmv": datetime(2026, 12, 21, tzinfo=UTC),  # 下架页认成没有、年龄空壳页按故障
    "jptt": datetime(2026, 12, 21, tzinfo=UTC),  # 加了检索
    "dmm": datetime(2026, 12, 20, tzinfo=UTC),  # 搜不到时按镜像的通販页兜底
    "sougouwiki_film": datetime(2026, 12, 25, 20, 30, tzinfo=UTC),  # 演员页没有时接着查厂牌页与系列页
    "sod_select": datetime(2026, 12, 28, tzinfo=UTC),  # 先按片名搜
}
"""站名 (或 ``*`` = 番号规则这类影响所有站的改动) → 改动生效时间 (UTC): 早于它的「没有」作废.
改了某站的解析 / 检索代码, 或番号规则, 在这里加一条."""

NEW_RELEASE_DAYS = 90
NEW_MISS_TTL = timedelta(days=3)
OLD_MISS_TTL = timedelta(days=60)

_LOCAL_SITES = frozenset({"local_nfo", "r18dev"})
"""读本机文件 / 本机镜像库的站: 查一次不发网络请求, 内容又随时会变, 不记「没有」."""
_DEFINITE_REASONS = (None, FailureReason.NOT_FOUND.value)
_NO_ANSWER_OUTCOMES = ("miss", "empty", "clue_mismatch")


@dataclass
class SiteAnswer:
    """一个站键 (``site`` 或 ``site:lang``) 对一个番号的历次结果 (各取最近一次)."""

    snapshot_at: datetime | None = None
    miss_at: datetime | None = None
    """明确答复「没有这部片」."""
    no_at: datetime | None = None
    """答复过但没有可用快照 (含上面的 ``miss_at``, 与线索对不上、页面里没有可用数据)."""
    error_at: datetime | None = None
    error_reason: str | None = None

    def answered(self, site: str) -> bool:
        if self.snapshot_at is not None:
            return True
        return self.no_at is not None and self.no_at >= invalid_before(site)


Answers = dict[str, dict[str, SiteAnswer]]
"""番号 (大写) → 站键 → 结果."""


def invalid_before(site: str) -> datetime:
    floor = datetime.min.replace(tzinfo=UTC)
    return max(ANSWERS_INVALID_BEFORE.get(ANY_SITE, floor), ANSWERS_INVALID_BEFORE.get(site, floor))


def _later(current: datetime | None, value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment if current is None or moment > current else current


async def load_movie_answers(store: SourcesStore | None, numbers: Collection[str] | None = None) -> Answers:
    """``numbers`` (库里的番号原样) 为 ``None`` 时读全库. 来源库没启用或读失败返回空 (等于都没答复过)."""
    out: Answers = {}
    if store is None:
        return out

    def entry(number: str, site_key: str) -> SiteAnswer:
        return out.setdefault(number.upper(), {}).setdefault(site_key, SiteAnswer())

    chunks: list[tuple[str, ...] | None] = [None] if numbers is None else list(batched(set(numbers), 500, strict=False))
    try:
        conn = await store.connection()
        for chunk in chunks:
            args: tuple[str, ...] = chunk or ()
            where = "subject_kind = 'movie'"
            if chunk is not None:
                where += f" AND subject_key IN ({','.join('?' * len(chunk))})"
            snapshot_sql = (
                f"SELECT subject_key, site_key, MAX(fetched_at) FROM snapshots WHERE {where} GROUP BY 1, 2",
                "SELECT subject_key, site_key, MAX(seen_at) FROM snapshot_seen "
                f"JOIN (SELECT id AS sid, subject_key, site_key FROM snapshots WHERE {where}) ON sid = snapshot_id "
                "GROUP BY 1, 2",
            )
            for sql in snapshot_sql:
                async with conn.execute(sql, args) as cur:
                    for number, site_key, at in await cur.fetchall():
                        found = entry(number, site_key)
                        found.snapshot_at = _later(found.snapshot_at, at)
            sql = (
                "SELECT subject_key, site_key, outcome, reason, MAX(fetched_at) FROM fetch_attempts "
                f"WHERE {where} GROUP BY 1, 2, 3, 4"
            )
            async with conn.execute(sql, args) as cur:
                for number, site_key, outcome, reason, at in await cur.fetchall():
                    found = entry(number, site_key)
                    if outcome in _NO_ANSWER_OUTCOMES or reason == FailureReason.NO_USABLE_METADATA.value:
                        found.no_at = _later(found.no_at, at)
                        if outcome in ("miss", "empty") and reason in _DEFINITE_REASONS:
                            found.miss_at = _later(found.miss_at, at)
                    elif found.error_at is None or _later(found.error_at, at) != found.error_at:
                        found.error_at, found.error_reason = _later(found.error_at, at), reason or outcome
    except Exception:
        logger.warning("site answers lookup failed", exc_info=True)
        return {}
    return out


def miss_ttl(release: str | None, now: datetime) -> timedelta:
    try:
        released = date.fromisoformat((release or "")[:10])
    except ValueError:
        return NEW_MISS_TTL
    return NEW_MISS_TTL if (now.date() - released).days <= NEW_RELEASE_DAYS else OLD_MISS_TTL


def known_miss_keys(answers: Mapping[str, SiteAnswer], release: str | None, now: datetime) -> frozenset[str]:
    """这次刮削里可以直接沿用「没有」的站键."""
    ttl = miss_ttl(release, now)
    out: set[str] = set()
    for site_key, found in answers.items():
        site = site_key.split(":", 1)[0]
        if site in _LOCAL_SITES or found.miss_at is None or found.miss_at < invalid_before(site):
            continue
        if found.snapshot_at is not None and found.snapshot_at >= found.miss_at:
            continue
        if now - found.miss_at < ttl:
            out.add(site_key)
    return frozenset(out)


def misses_in(attempts: Collection[FetchAttempt]) -> set[str]:
    """这批尝试里明确答复「没有」的站键 (同一次刮削里的兜底回合不再问)."""
    return {a.key for a in attempts if a.outcome == "miss" and a.reason in _DEFINITE_REASONS}


_KNOWN_MISSES: ContextVar[frozenset[str]] = ContextVar("known_misses", default=frozenset())


@contextmanager
def known_misses_scope(keys: Collection[str]) -> Generator[None]:
    token = _KNOWN_MISSES.set(frozenset(keys))
    try:
        yield
    finally:
        _KNOWN_MISSES.reset(token)


def known_misses() -> frozenset[str]:
    return _KNOWN_MISSES.get()
