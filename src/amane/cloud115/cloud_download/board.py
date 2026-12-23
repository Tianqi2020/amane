"""几部片一起等云下载时合用一份任务列表: 免得每部片每次都把列表翻一遍."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from .api import CloudDownloadApi, CloudTask

_FRESH_S = 45.0


class CloudTaskBoard:
    def __init__(self, *, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._turn = asyncio.Lock()
        self._seen: dict[str, CloudTask] = {}
        self._pages = 0
        """已经翻到第几页."""
        self._complete = False
        self._started = 0.0

    def forget(self) -> None:
        """刚交了新任务或删了任务: 下次重新列."""
        self._seen, self._pages, self._complete = {}, 0, False

    async def find(self, api: CloudDownloadApi, wanted: Collection[str]) -> dict[str, CloudTask]:
        """``info_hash`` → 任务. 全找到就不再往后翻; 不在结果里的, 列表里确实没有."""
        async with self._turn:
            if self._now() - self._started > _FRESH_S:
                self.forget()
            if not self._pages:
                self._started = self._now()
            while not self._complete and not self._seen.keys() >= set(wanted):
                page = await api.page(self._pages + 1)
                self._pages += 1
                self._seen |= {task.info_hash: task for task in page.tasks if task.info_hash not in self._seen}
                self._complete = self._pages >= page.pages
            return {key: self._seen[key] for key in wanted if key in self._seen}

    async def every(self, api: CloudDownloadApi) -> list[CloudTask]:
        await self.find(api, [""])  # 找不到的, 逼它翻完
        return list(self._seen.values())
