"""云下载自检: 用一条公开的小磁力在当前账号上走一遍交任务、看进度、重复提交与取消, 核对每一步的结果.

只在 ``归档文件夹/打包暂存/云下载自检`` 里读写, 结束后把这个文件夹删到 115 回收站. 会用掉两个云下载配额.
账号里别的云下载任务只数个数, 不输出名称. 遇到风控或登录失效立刻停下, 不再向 115 发任何请求 (包括清理).
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import Counter
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

from ..api import ROOT_ID, Cloud115Error, LoginLost, Throttled, Unreachable
from ..scan import ensure_folder, list_all
from ..scope import STAGING
from ..transfer.check import CheckReport, CheckStep
from .api import AddOutcome, CloudTaskStatus, find_tasks, parse_added

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping

    from ..api import Cloud115Api, Entry
    from .api import CloudTask, WebCloudDownload

FOLDER = "云下载自检"
SAMPLE = "magnet:?xt=urn:btih:08ada5a7a6183aae1e09d831df6748d566095a10&dn=Sintel"
"""Blender 基金会的开源短片 (CC BY), 约 129 MB, 一个种子里有视频、字幕和图片."""
_POLL_SECONDS = 15.0
_LISTED_AFTER = (0.0, 3.0, 8.0, 15.0)
"""115 登记任务与文件后偶尔要过几秒才列得出来."""


class _Halt(Exception):
    """后面的步骤不能再做."""

    def __init__(self, *, silent: bool) -> None:
        self.silent = silent
        """不能再向 115 发请求."""
        super().__init__()


def _fields(body: Mapping[str, object]) -> str:
    return "、".join(sorted(body)) or "没有"


class CloudDownloadCheck:
    def __init__(
        self,
        api: Cloud115Api,
        cloud: WebCloudDownload,
        *,
        root: str,
        magnet: str = SAMPLE,
        wait: float = 600.0,
        settle: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now: Callable[[], float] = time.monotonic,
        on_step: Callable[[CheckStep], None] | None = None,
    ) -> None:
        """``wait``: 最多等多少秒下完."""
        self._api = api
        self._cloud = cloud
        self._root = root
        self._magnet = magnet
        self._wait = wait
        self._settle = settle
        self._now = now
        self._on_step = on_step
        self.report = CheckReport()

    @asynccontextmanager
    async def _step(self, name: str) -> AsyncGenerator[list[str]]:
        """一步的结果记进报告. 核对不通过只记这一步失败; 风控、登录失效与断网时后面的步骤都不再做."""
        detail: list[str] = []
        ok, halt = False, None
        try:
            yield detail
            ok = True
        except (LoginLost, Throttled, Unreachable) as exc:
            detail.append(str(exc))
            halt = _Halt(silent=not isinstance(exc, Unreachable))
        except (Cloud115Error, AssertionError) as exc:
            detail.append(str(exc))
        step = CheckStep(name, ok, "; ".join(detail))
        self.report.steps.append(step)
        if self._on_step is not None:
            self._on_step(step)
        if halt is not None:
            raise halt

    async def run(self) -> CheckReport:
        root, _ = await ensure_folder(self._api, ROOT_ID, self._root, 1000)
        staging, _ = await ensure_folder(self._api, root, STAGING, 1000)
        folder, created = await ensure_folder(self._api, staging, FOLDER, 1000)
        try:
            async with self._step("准备"):
                assert created or not await list_all(self._api, folder, 1000), f"115 上的「{FOLDER}」里有东西, 请先移走"
            if self.report.ok:
                await self._steps(folder)
        except _Halt as halt:
            if halt.silent:
                return self.report
        if self.report.steps[0].ok:
            with suppress(_Halt):
                async with self._step("清理"):
                    await self._api.delete(folder)
        return self.report

    async def _steps(self, folder: str) -> None:
        async with self._step("云下载配额") as detail:
            detail.append("应答的字段: " + _fields(await self._cloud.raw_quota()))
            quota = await self._cloud.quota()
            detail.append(f"共 {quota.total} 个, 用了 {quota.used} 个")
        async with self._step("任务列表") as detail:
            body = await self._cloud.raw_page(1)
            detail.append("应答的字段: " + _fields(body))
            rows = body.get("tasks")
            first = next((row for row in rows if isinstance(row, dict)), {}) if isinstance(rows, list) else {}
            detail.append("一个任务的字段: " + _fields(first))
            page = await self._cloud.page(1)
            counts = Counter(task.status.value for task in page.tasks)
            detail.append(f"{page.pages} 页, 第一页 {len(page.tasks)} 个: {dict(counts)}")
        await self._cancel_unfinished(folder)
        info_hash: str | None = None
        async with self._step("交一条磁力") as detail:
            body = await self._cloud.raw_add([self._magnet], folder)
            detail.append("应答的字段: " + _fields(body))
            added = parse_added(body, [self._magnet])[0]
            detail.append(f"结果 {added.outcome} {added.code or ''} {added.message}".rstrip())
            assert added.outcome is not AddOutcome.EXISTS, "列表里本来就有这一条, 不去动它: 用 --magnet 换一条再试"
            assert added.outcome is AddOutcome.ADDED and added.info_hash is not None, "115 没有接收"
            info_hash = added.info_hash
        if info_hash is None:
            return
        async with self._step("再交一次同一条") as detail:
            again = (await self._cloud.add([self._magnet], folder))[0]
            detail.append(f"结果 {again.outcome} {again.code or ''} {again.message}".rstrip())
            detail.append("给了任务编号" if again.info_hash == info_hash else "没给任务编号")
            assert again.outcome is AddOutcome.EXISTS, "115 没有认出是同一个任务"
        files: list[Entry] = []
        async with self._step("等它下完") as detail:
            task = await self._finished(info_hash, detail)
            assert task.status is CloudTaskStatus.DONE, f"没有下完: {task.status}, {task.percent:.0f}%"
            assert task.folder_id in (None, folder), "存到了别的文件夹"
            files = await self._listed(folder)
            detail.append("文件夹里有: " + "、".join(f"{e.name}{'/' if e.is_dir else ''} ({e.size})" for e in files))
            assert files, "文件夹里没有东西"
            detail.append("任务给的文件编号对得上" if task.entry_id in {e.id for e in files} else "文件编号对不上")
        async with self._step("取消这个任务, 文件还在"):
            await self._cloud.cancel([info_hash])  # 没下完的也取消, 不留在用户的列表里
            assert await self._gone(info_hash), "取消后任务还在列表里"
            assert {e.id for e in await list_all(self._api, folder, 1000)} == {e.id for e in files}, "文件跟着变了"

    async def _cancel_unfinished(self, folder: str) -> None:
        """没人做种的磁力: 看 115 怎么报告, 再取消."""
        async with self._step("没人做种的磁力") as detail:
            dead = f"magnet:?xt=urn:btih:{secrets.token_hex(20)}"
            added = (await self._cloud.add([dead], folder))[0]
            detail.append(f"结果 {added.outcome} {added.code or ''} {added.message}".rstrip())
            if added.info_hash is None:
                return
            task = await self._find(added.info_hash)
            detail.append(f"状态 {task.status}, {task.percent:.0f}%" if task is not None else "列表里没有")
            await self._cloud.cancel([added.info_hash])
            assert await self._gone(added.info_hash), "取消后任务还在列表里"

    async def _find(self, info_hash: str) -> CloudTask | None:
        for wait in _LISTED_AFTER:
            await self._settle(wait)
            if (task := (await find_tasks(self._cloud, [info_hash])).get(info_hash)) is not None:
                return task
        return None

    async def _gone(self, info_hash: str) -> bool:
        for wait in _LISTED_AFTER:
            await self._settle(wait)
            if info_hash not in await find_tasks(self._cloud, [info_hash]):
                return True
        return False

    async def _listed(self, folder: str) -> list[Entry]:
        for wait in _LISTED_AFTER:
            await self._settle(wait)
            if entries := await list_all(self._api, folder, 1000):
                return entries
        return []

    async def _finished(self, info_hash: str, detail: list[str]) -> CloudTask:
        started = self._now()
        while True:
            task = await self._find(info_hash)
            assert task is not None, "任务列表里找不到它"
            spent = self._now() - started
            if task.status in (CloudTaskStatus.DONE, CloudTaskStatus.FAILED) or spent >= self._wait:
                detail.append(f"用了 {spent:.0f} 秒, {task.size} 字节")
                return task
            await self._settle(_POLL_SECONDS)
