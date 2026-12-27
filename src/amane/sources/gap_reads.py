"""(fork) 「暂时找不到」用的来源库只读查询 (业务见 ``amane.handlers.source_gaps``): 图片 / 预告各网址的下载记录, 一部片的逐站请求记录.

来源库没启用或读失败返回空 (等于没有记录), 不挡调用方.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog

from .. import failures

if TYPE_CHECKING:
    from collections.abc import Collection

    from .store import SourcesStore

logger = structlog.get_logger(__name__)

_OK_OUTCOMES = ("ok", "redownloaded", "content_unchanged", "restored")
SAME_EXIT_WINDOW = timedelta(hours=1)


def _detail(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw) if raw else {}
    except TypeError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def current_fetches(store: SourcesStore | None, urls: Collection[str]) -> dict[str, list[dict[str, Any]]]:
    """每个网址当前的下载记录 (每种请求方式各一行, ``detail`` 已解析)."""
    out: dict[str, list[dict[str, Any]]] = {}
    if store is None or not urls:
        return out
    try:
        conn = await store.connection()
        for chunk in batched(sorted(set(urls)), 500, strict=False):
            marks = ",".join("?" * len(chunk))
            sql = (
                "SELECT url, method, site_key, outcome, http_status, fetched_at, task_id, detail FROM resource_fetches "
                f"WHERE superseded_by IS NULL AND url IN ({marks})"
            )
            async with conn.execute(sql, chunk) as cur:
                for url, method, site, outcome, status, at, task_id, detail in await cur.fetchall():
                    out.setdefault(url, []).append(
                        {
                            "url": url,
                            "method": method or "GET",
                            "site_key": site,
                            "outcome": outcome,
                            "http_status": status,
                            "fetched_at": at,
                            "task_id": task_id,
                            "detail": _detail(detail),
                        }
                    )
    except Exception as exc:
        failures.note("sources_read", "来源库一直读不出", exc)
        logger.warning("resource fetch lookup failed", exc_info=True)
        return {}
    return out


async def same_exit_succeeded(store: SourcesStore | None, url: str, exit_name: str, at: datetime) -> bool:
    """同一出口、同一主机, 前后 ``SAME_EXIT_WINDOW`` 内有别的地址下载成功 (用来排除是出口的问题)."""
    parts = urlsplit(url)
    if store is None or not parts.netloc:
        return False
    prefix = f"{parts.scheme}://{parts.netloc}/".replace("!", "!!").replace("%", "!%").replace("_", "!_")
    marks = ",".join("?" * len(_OK_OUTCOMES))
    sql = (
        "SELECT 1 FROM resource_fetches WHERE url LIKE ? ESCAPE '!' AND url <> ? AND method = 'GET' "
        f"AND outcome IN ({marks}) AND fetched_at BETWEEN ? AND ? AND json_extract(detail, '$.exit') = ? LIMIT 1"
    )
    low = (at - SAME_EXIT_WINDOW).isoformat(timespec="seconds")
    high = (at + SAME_EXIT_WINDOW).isoformat(timespec="seconds")
    try:
        conn = await store.connection()
        async with conn.execute(sql, (f"{prefix}%", url, *_OK_OUTCOMES, low, high, exit_name)) as cur:
            return await cur.fetchone() is not None
    except Exception as exc:
        failures.note("sources_read", "来源库一直读不出", exc)
        logger.warning("same exit lookup failed", exc_info=True)
        return False


async def film_requests(store: SourcesStore | None, number: str) -> dict[str, list[dict[str, Any]]]:
    """一部片逐站的请求记录: 站键 → 按时间排的记录 (``kind`` = ``snapshot`` / ``attempt``), 带请求方式与出口."""
    out: dict[str, list[dict[str, Any]]] = {}
    if store is None:
        return out
    try:
        conn = await store.connection()
        rows: list[dict[str, Any]] = []
        snapshot_sql = (
            "SELECT s.id, s.site_key, s.fetched_at, s.http_status, s.task_id, "
            "(SELECT MAX(seen_at) FROM snapshot_seen WHERE snapshot_id = s.id) FROM snapshots s "
            "WHERE s.subject_kind = 'movie' AND s.subject_key = ?"
        )
        async with conn.execute(snapshot_sql, (number,)) as cur:
            for row_id, site, at, status, task_id, seen in await cur.fetchall():
                rows.append(
                    {
                        "kind": "snapshot",
                        "id": row_id,
                        "site_key": site,
                        "at": max(at, seen or at),
                        "outcome": None,
                        "reason": None,
                        "http_status": status,
                        "task_id": task_id,
                        "exit": None,
                    }
                )
        attempt_sql = (
            "SELECT id, site_key, fetched_at, outcome, reason, http_status, task_id, exit FROM fetch_attempts "
            "WHERE subject_kind = 'movie' AND subject_key = ?"
        )
        async with conn.execute(attempt_sql, (number,)) as cur:
            for row_id, site, at, outcome, reason, status, task_id, exit_name in await cur.fetchall():
                rows.append(
                    {
                        "kind": "attempt",
                        "id": row_id,
                        "site_key": site,
                        "at": at,
                        "outcome": outcome,
                        "reason": reason,
                        "http_status": status,
                        "task_id": task_id,
                        "exit": exit_name,
                    }
                )
        for row in rows:
            column = "snapshot_id" if row["kind"] == "snapshot" else "attempt_id"
            page_sql = f"SELECT method, rendered, origin_kind, exit FROM page_fetches WHERE {column} = ? ORDER BY id DESC LIMIT 1"
            async with conn.execute(page_sql, (row["id"],)) as cur:
                page = await cur.fetchone()
            method, rendered, origin, exit_name = page if page is not None else (None, 0, None, None)
            row["method"], row["rendered"], row["origin_kind"] = method, bool(rendered), origin
            row["exit"] = row["exit"] or exit_name
            out.setdefault(row["site_key"], []).append(row)
    except Exception as exc:
        failures.note("sources_read", "来源库一直读不出", exc)
        logger.warning("film request lookup failed", exc_info=True)
        return {}
    for entries in out.values():
        entries.sort(key=lambda r: r["at"])
    return out
