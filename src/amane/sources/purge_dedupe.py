"""重复页面记录的清单与核对 (只读 SQL 和数据模型). 打包、校验、删行、还原、到期走 ``sources/purge.py`` 的同一套流程
(``SourcesPurger.preview_page_duplicates`` / ``dedupe_pages``), 这里不删任何东西.

来历: r18dev 重查以前每查一次就追加一行 ``page_fetches``, 即使内容没变 (现在只记 ``snapshot_seen``, 见
``store.REPEATABLE_PAGE_ORIGINS``). 一行算重复: ``origin_kind = 'db'``、``snapshot_id`` 非空, 且有 id 更小的另一行与它在
``_SAME_COLUMNS`` 上全部相同 (``IS`` 比较, NULL 与 NULL 相同); 每组留 id 最小的一行. 抓取时间不参与比较: 每次重查的时间
在它自己的 ``snapshot_seen`` 行里, 那一行不删.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from .store import PAGE_FETCHES, SNAPSHOTS

if TYPE_CHECKING:
    from collections.abc import Sequence

    import aiosqlite

_SAMPLE_LIMIT = 10
_SAME_COLUMNS = (
    "snapshot_id",
    "method",
    "url",
    "final_url",
    "http_status",
    "content_type",
    "page_sha256",
    "size",
    "origin_kind",
    "origin_time",
    "origin_version",
    "origin_detail",
)
_SAME = " AND ".join(f"o.{c} IS p.{c}" for c in _SAME_COLUMNS)
_DUPLICATE = (
    "p.origin_kind = 'db' AND p.snapshot_id IS NOT NULL AND "
    f"EXISTS (SELECT 1 FROM {PAGE_FETCHES} o WHERE o.id < p.id AND {_SAME})"
)


class PageDuplicateSample(BaseModel):
    id: int
    site_key: str | None = None
    subject_key: str | None = None
    url: str | None = None


class PageDedupeExpectation(BaseModel):
    """确认执行时带回预览得到的数字; 后端在写入锁里重算, 对不上就拒绝."""

    page_fetches: int = Field(ge=0, description="预览返回的 ``page_fetches``")
    ids_digest: str = Field(description="预览返回的 ``ids_digest``: 待删页面记录 id 集合的 sha256")


class PageDedupeReport(BaseModel):
    """预览与执行共用的结果. 预览 (``dry_run``) 时 ``purge_id`` / ``archive_path`` 为空, 没改任何数据."""

    dry_run: bool
    blocked: str | None = Field(default=None, description="不能真清的原因 (``test_mode``); 预览仍给出会清多少")
    page_fetches: int = Field(default=0, description="重复的页面记录行数 (会删 / 已删)")
    snapshots: int = Field(default=0, description="这些行涉及的快照份数 (快照本身不删)")
    ids_digest: str
    samples: list[PageDuplicateSample] = Field(default_factory=list)
    purge_id: int | None = None
    archive_path: str | None = None
    archive_bytes: int | None = None


def ids_digest(ids: Sequence[int]) -> str:
    return hashlib.sha256(json.dumps(sorted(ids), separators=(",", ":")).encode("ascii")).hexdigest()


async def find_duplicates(conn: aiosqlite.Connection) -> tuple[list[int], int]:
    """``(重复行 id (升序), 涉及的快照份数)``."""
    async with conn.execute(
        f"SELECT p.id, p.snapshot_id FROM {PAGE_FETCHES} p WHERE {_DUPLICATE} ORDER BY p.id"
    ) as cur:
        rows = list(await cur.fetchall())
    return [int(r[0]) for r in rows], len({r[1] for r in rows})


async def sample_rows(conn: aiosqlite.Connection, ids: Sequence[int]) -> list[PageDuplicateSample]:
    wanted = json.dumps(list(ids[:_SAMPLE_LIMIT]))
    async with conn.execute(
        f"SELECT p.id, s.site_key, s.subject_key, p.url FROM {PAGE_FETCHES} p "
        f"LEFT JOIN {SNAPSHOTS} s ON s.id = p.snapshot_id WHERE p.id IN (SELECT value FROM json_each(?)) ORDER BY p.id",
        [wanted],
    ) as cur:
        return [PageDuplicateSample(id=r[0], site_key=r[1], subject_key=r[2], url=r[3]) for r in await cur.fetchall()]


async def blocker(conn: aiosqlite.Connection, ids: Sequence[int]) -> str | None:
    """删行前的核对: 现在的重复集合还是 ``ids``, 且每一行都可以安全删掉. 有任何一条不满足就返回原因 (整次中止)."""
    current, _ = await find_duplicates(conn)
    if current != sorted(ids):
        return "重复页面记录的集合变了"
    params = {"ids": json.dumps(current)}
    doomed = "(SELECT value FROM json_each(:ids))"
    checks = (
        (
            "有要删的行带着 superseded_by, 或被别的行的 superseded_by 指向",
            f"SELECT COUNT(*) FROM {PAGE_FETCHES} WHERE (id IN {doomed} AND superseded_by IS NOT NULL) "
            f"OR superseded_by IN {doomed}",
        ),
        (
            "有要删的行的原文没有保留行引用",
            f"SELECT COUNT(*) FROM {PAGE_FETCHES} WHERE id IN {doomed} AND page_sha256 IS NOT NULL "
            f"AND page_sha256 NOT IN (SELECT page_sha256 FROM {PAGE_FETCHES} "
            f"WHERE page_sha256 IS NOT NULL AND id NOT IN {doomed})",
        ),
        (
            "有要删的行带着 attempt_id 或 body_stored 不是 0",
            f"SELECT COUNT(*) FROM {PAGE_FETCHES} WHERE id IN {doomed} "
            "AND (attempt_id IS NOT NULL OR body_stored IS NOT 0)",
        ),
    )
    for reason, sql in checks:
        async with conn.execute(sql, params) as cur:
            row = await cur.fetchone()
        if row and row[0]:
            return f"{reason} ({row[0]} 行)"
    return None
