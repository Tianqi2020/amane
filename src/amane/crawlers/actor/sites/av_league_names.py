"""(fork) AV-LEAGUE 的演员名单: 站内「総合」一览的全部名字与编号, 存在本机, 查名字不再逐个搜索.

站点按 IP 累计请求次数限制访问, 而一位演员的每个名字都要搜索一次 (曾用名多的有三十几个). 一览每页 60 位, 共八十几页,
取一遍就能在本机按名字找到编号.

- 取上一年的年间排行: 票数不再变化, 取的过程中先后不变; 没有票的演员也列在最后. 各年列出的演员相同 (12-24 实测), 只是排序不同;
- 由正在查询的演员分头取, 直到取完; 取到的页随时保存, 被限速或重启之后只取剩下的;
- 某一页认不出演员 (页面改版等) 时 ``RETRY_S`` 内不再尝试, 名单取齐前照旧按名字搜索.
"""

from __future__ import annotations

import asyncio
import time
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from itertools import accumulate
from pathlib import Path

import structlog
from pydantic import BaseModel, ValidationError

from ...parsing import fold_name
from ...queue_clock import queue_wait

logger = structlog.get_logger()

KEEP_DAYS = 60
"""名单用这么多天后重新取一遍."""
RETRY_S = 24 * 3600.0
SHOWN_WIDTH = 10
"""一览上的名字最多这么宽 (全角字算 2, 半角字算 1), 更长的被截短."""


class ListedPage(BaseModel):
    """一览的一页: 演员的名字与编号, 页面上的翻页链接里最大的页码."""

    cards: list[tuple[str, str]] = []
    last: int = 0


class NameRecord(BaseModel):
    """保存在本机的名单. ``last`` 是已知的最大页码 (翻页链接可能只列出附近几页), 为 0 表示第一页还没有取到."""

    started_at: datetime
    year: int
    last: int = 0
    pages: dict[int, list[tuple[str, str]]] = {}

    @property
    def complete(self) -> bool:
        return self.last > 0 and len(self.pages) >= self.last


def _shown(name: str) -> str:
    """``name`` 在一览上显示的部分."""
    widths = accumulate(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in name)
    return name[: sum(width <= SHOWN_WIDTH for width in widths)]


def _read(path: Path) -> NameRecord | None:
    """(同步) 没有或已损坏时返回 ``None``."""
    try:
        return NameRecord.model_validate_json(path.read_bytes())
    except FileNotFoundError:  # (fork, Q375) 还没有名单
        return None
    except (OSError, ValidationError) as exc:
        logger.warning("av_league name list unreadable, fetching again", problem=type(exc).__name__)
        return None


def _write(path: Path, text: str) -> None:
    """(同步) 先写临时文件再替换."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(text, encoding="utf-8")
    partial.replace(path)


class NameList:
    def __init__(self, path: Path | None, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        """``path`` 为空时只保存在内存里."""
        self._path = path
        self._now = now
        self._record: NameRecord | None = None
        self._ids: dict[str, set[str]] | None = None  # 重新取的期间仍是上一份
        self._loading = asyncio.Lock()
        self._loaded = False
        self._saving = asyncio.Lock()
        self._taken: set[int] = set()
        self._changed = asyncio.Event()
        self._retry_at = float("-inf")

    def ids(self, name: str) -> set[str]:
        """名单里叫 ``name`` 的演员编号. 长名字在一览上被截短, 按前几个字只对到一位时也给出, 是不是她由演员页上的全名核对."""
        listed = self._ids or {}
        if (found := listed.get(fold_name(name))) or (shown := _shown(name)) == name:
            return found or set()
        shortened = listed.get(fold_name(shown), set())
        return shortened if len(shortened) == 1 else set()

    async def ready(self, fetch: Callable[[int, int], Awaitable[ListedPage]], *, build: bool) -> bool:
        """名单是否可用. ``build``: 没有取完或已过期时参与取回, 直到取完.

        ``fetch(年份, 页码)`` 的异常照样抛出, 这一页留给别人取."""
        await self._load()
        while build and (page := await self._take()) is not None:
            record, page_no = page
            try:
                self._add(record, page_no, await fetch(record.year, page_no))
            finally:
                self._taken.discard(page_no)
                self._changed.set()
                self._changed = asyncio.Event()
            await self._save(record)
        return self._ids is not None

    async def _take(self) -> tuple[NameRecord, int] | None:
        """分到一页没有人在取的; 剩下的都有人在取时等结果. 不需要取时返回 ``None``."""
        while time.monotonic() >= self._retry_at:
            record = self._record
            if record is None or self._now() - record.started_at > timedelta(days=KEEP_DAYS):
                now = self._now()
                record = self._record = NameRecord(started_at=now, year=now.year - 1)
            if record.complete:
                return None
            for page_no in range(1, max(record.last, 1) + 1):
                if page_no not in record.pages and page_no not in self._taken:
                    self._taken.add(page_no)
                    return record, page_no
            with queue_wait():
                await self._changed.wait()
        return None

    def _add(self, record: NameRecord, page_no: int, page: ListedPage) -> None:
        # (fork, Q374) 任何一页认不出演员都不记下: 记成空页会让缺页的名单算作完整, 名单外的人都被当成站内没有
        if not page.cards or (page_no == 1 and not page.last):
            self._retry_at = time.monotonic() + RETRY_S
            logger.warning("av_league name list not recognized", year=record.year, page=page_no, retry_s=RETRY_S)
            return
        record.pages[page_no] = page.cards
        record.last = max(record.last, page.last)
        if record.complete:
            self._index(record)

    def _index(self, record: NameRecord) -> None:
        cards = [card for page in record.pages.values() for card in page]
        self._ids = {}
        for name, actress_id in cards:
            self._ids.setdefault(fold_name(name), set()).add(actress_id)
        actresses = len({actress_id for _, actress_id in cards})
        logger.info(
            "av_league name list ready", year=record.year, pages=record.last, cards=len(cards), actresses=actresses
        )

    async def _load(self) -> None:
        async with self._loading:
            if self._loaded:
                return
            if self._path is not None:
                self._record = await asyncio.to_thread(_read, self._path)
            if self._record is not None:  # (fork, Q374) 旧版本记下的空页重取
                self._record.pages = {number: cards for number, cards in self._record.pages.items() if cards}
            if self._record is not None and self._record.complete:
                self._index(self._record)
            self._loaded = True

    async def _save(self, record: NameRecord) -> None:
        """保存失败只影响重启之后, 不影响使用."""
        if self._path is None:
            return
        async with self._saving:
            try:
                await asyncio.to_thread(_write, self._path, record.model_dump_json())
            except OSError as exc:
                logger.warning("av_league name list not saved", problem=type(exc).__name__)
