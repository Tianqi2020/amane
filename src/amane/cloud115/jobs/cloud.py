"""云下载: 把论坛找到的链接交给 115, 下好后清掉广告、核对番号, 再排队取回.

- 一组链接没下成 (115 报失败、一天没有进度、里面没有影片) 就换下一组; 都不行才停下.
- 等 115 下载时这件事停在 ``CLOUD_RUNNING``, 到点再看, 不占位置.
- 已经下到 115 上的文件从不因为换链接或取消而删; 只有认定是垃圾的进回收站, 可以撤销.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import structlog

from ... import failures, task_issues  # (fork)
from ...db.cloud115_models import (
    Cloud115Job,
    Cloud115JobKind,
    Cloud115JobProblem,
    Cloud115JobStatus,
    Cloud115OpReason,
)
from ..api import ROOT_ID, Cloud115Error, LoginLost, Rejected, Throttled, Unreachable
from ..apply import StepRefused
from ..classify import Cloud115Category, same_film
from ..cloud_download.api import VERIFY_CODE, AddOutcome, CloudTaskStatus, find_tasks
from ..cloud_download.links import content_key, film_link_sets
from ..scan import child_path, ensure_folder, list_all
from .copies import cloud_row
from .local import film_folder
from .records import CloudFile, CloudProgress, JobPlan, JobTrouble, JobWaits, plan_of
from .sending import job_applier

if TYPE_CHECKING:
    from collections.abc import Coroutine, Sequence

    from ...db.repos.cloud115 import FileRow
    from ...db.repository import Repository
    from ...forum.config import ForumConfig
    from ..api import Entry
    from ..cloud_download.api import AddedLink, CloudDownloadApi, CloudTask
    from ..cloud_download.board import CloudTaskBoard
    from ..cloud_download.links import LinkSet
    from ..connection import Connection
    from .records import JobContext

logger = structlog.get_logger()

_STALLED = timedelta(hours=24)
"""这么久没有进度就换一组链接."""
_APPEARS = timedelta(minutes=10)
"""刚交的任务可以这么久还不在列表里."""
_SETTLE_WAITS = (0.0, 3.0, 10.0, 30.0)
"""115 说下好了, 文件夹里还没有时, 再列之前等的秒数."""
_GB = 1024**3
KEPT = frozenset({Cloud115Category.VIDEO, Cloud115Category.ARCHIVE, Cloud115Category.SUBTITLE})
"""要取回的. 图片、文本留在 115 上."""


def _look_again(idle: timedelta) -> int:
    """多久没有进度 → 过几分钟再看."""
    if idle < timedelta(minutes=10):
        return 1
    return 3 if idle < timedelta(hours=1) else 10


async def _see_through[T](work: Coroutine[object, object, T] | asyncio.Task[T]) -> T:
    """(fork) 做完 ``work`` 才让取消生效: 途中被取消也不打断它, 做完再抛 ``CancelledError``."""
    task = work if isinstance(work, asyncio.Task) else asyncio.create_task(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("cloud115 work canceled midway failed", error=str(error))
        raise


def film_path(root: str, job: Cloud115Job) -> str:
    """云下载文件夹 ``root`` 里这部片的文件夹."""
    return f"{root}/{film_folder(Path(), job.number, job.variant)}"


async def cloud_folder(ctx: JobContext, path: str) -> str:
    """115 上这个路径的文件夹 id, 没有就建."""
    folder_id = ROOT_ID
    for name in PurePosixPath(path).parts[1:]:
        folder_id, _ = await ensure_folder(ctx.connection.api, folder_id, name, ctx.hot.cloud115.page_size)
    return folder_id


async def cloud_download(job: Cloud115Job, ctx: JobContext) -> None:
    await _CloudDownload(job, ctx).run()


class _NoFilm(Exception):
    """这一组链接没下成, 换下一组."""


class _CloudDownload:
    def __init__(self, job: Cloud115Job, ctx: JobContext) -> None:
        assert job.id is not None
        self._job = job
        self._job_id = job.id
        self._ctx = ctx
        self._repo = ctx.repo
        self._api = ctx.connection.api
        self._cloud = ctx.connection.cloud
        self._plan = plan_of(job)
        self._state = self._plan.cloud or CloudProgress()
        self._folder = self._state.folder or film_path(ctx.hot.cloud115.cloud_folder, job)
        """换过位置的话, 已经交了的仍在原处."""
        self._replied: list[AddedLink] | None = None
        """(fork) 这一次交链接 115 回的结果; 没回来为空."""

    async def run(self) -> None:
        if self._plan.cloud_files:  # 上次做完了, 没来得及记完成
            await self._queue_fetch()
            return
        if self._state.skip:
            await self._give_up("你要换一个帖子")
        while not self._plan.cloud_files:
            try:
                if not self._state.hashes:
                    await self._submit()
                await self._finish(await self._clean(*await self._collect(await self._wait())))
            except _NoFilm as exc:
                await self._give_up(str(exc))

    async def _save(self, **changes: object) -> None:
        self._state = self._state.model_copy(update=changes)
        self._plan = self._plan.model_copy(update={"cloud": self._state})
        await self._repo.cloud115_change_job(self._job_id, plan=self._plan.model_dump(mode="json"))

    # --- 交链接 ---

    async def _next(self) -> LinkSet:
        sets = await film_link_sets(self._repo, self._ctx.hot.forum, self._job.number)
        if not sets:
            raise JobTrouble(Cloud115JobProblem.NO_LINKS, "论坛还没找到磁力或 ed2k 链接")
        fresh = next((item for item in sets if item.key not in self._state.tried), None)
        if fresh is None:
            failures = "; ".join(self._state.failures[-5:])
            await self._save(tried=[], failures=[])  # 用户点重试时从头再试一遍
            raise JobTrouble(Cloud115JobProblem.LINKS_FAILED, f"{len(sets)} 组链接都没下成: {failures}")
        return fresh

    async def _submit(self) -> None:
        """交下一组. 115 说已有同一个任务的接着用, 但不算我们交的, 从不自动撤.

        我们只认 115 明说新收下的. 回「已有」的里面, 上次请求发出去了却没记下结果的、以前记着是我们交过的,
        记进 ``maybe``, 放弃时告诉用户自己确认.
        """
        links = await self._next()
        await self._check_limits(links)
        repeated = self._state.sent == links.key
        self._folder = film_path(self._ctx.hot.cloud115.cloud_folder, self._job)
        await self._save(
            current=links.key,
            resource_id=links.resource_id,
            title=links.title,
            source=links.source,
            folder=self._folder,
        )
        async with self._ctx.connection.remote:
            folder_id = await cloud_folder(self._ctx, self._folder)
        # (fork) 链接交出去以后要记下是哪个任务: 途中取消也等应答回来记完, 否则 115 上的任务没人撤
        self._replied = None
        sending = asyncio.create_task(self._send(links, folder_id, repeated))
        try:
            added, hashes = await _see_through(sending)
        except asyncio.CancelledError:
            try:
                await _see_through(self._canceled_while_sending(sending))
            except Exception:  # 不能顶替掉取消: 否则这一件算出错, 整个传输跟着停下
                logger.exception("cloud115 canceled submission not tidied", job=self._job_id)
            raise
        if any(link.outcome is AddOutcome.NO_QUOTA for link in added):
            await self._drop_tasks("这个月的云下载配额用完了")
            await self._save(current=None)
            raise JobTrouble(Cloud115JobProblem.NO_QUOTA, "这个月的云下载配额用完了")
        accepted = (AddOutcome.ADDED, AddOutcome.EXISTS)
        refused = next((link for link in added if link.outcome not in accepted), None)
        if refused is not None or None in hashes:
            raise _NoFilm((refused.message if refused is not None else "") or "115 不收这个链接")
        logger.info("cloud115 cloud download submitted", job=self._job_id, links=len(links.urls))

    async def _send(self, links: LinkSet, folder_id: str, repeated: bool) -> tuple[list[AddedLink], list[str | None]]:
        """交给 115 并记下任务."""
        before = self._state.sent
        await self._save(sent=links.key)  # 先记下再发: 程序中途没了也知道这一组可能到了 115
        try:
            added = self._replied = await self._cloud.add(links.urls, folder_id)
        # Rejected、LoginLost 是 115 明说没收下. Throttled 也当成没收下, 这是没实测的假设
        except Rejected, LoginLost, Throttled:
            await self._save(sent=before)
            raise
        self._ctx.board.forget()
        if any(link.code == VERIFY_CODE for link in added):
            await self._save(current=None, sent=before)
            raise Throttled("115 要先验证账号: 到 115 网页上手动加一次云下载, 按提示验证", code=VERIFY_CODE)
        hashes = [link.info_hash for link in added]
        if any(value is None for value in hashes):
            known = await self._by_content(links)
            hashes = [value or known.get(content_key(link.url)) for value, link in zip(hashes, added, strict=True)]
        earlier = await self._earlier() | set(self._state.ours)
        ours = [value for value, link in zip(hashes, added, strict=True) if link.outcome is AddOutcome.ADDED]
        # 编号相同不等于是同一个任务: 以前那个可能早删了, 这个是用户自己后来加的
        maybe = [
            value
            for value, link in zip(hashes, added, strict=True)
            if value and link.outcome is AddOutcome.EXISTS and (repeated or value in earlier)
        ]
        await self._save(
            sent=None,
            maybe=list(dict.fromkeys([*self._state.maybe, *maybe])),
            hashes=[value for value in hashes if value],
            ours=[value for value in ours if value],
            checked=True,
            percent=0.0,
            changed_at=datetime.now(UTC),
            uncanceled="",  # 上一次取消后又接着做的: 旧原因作废
        )
        return added, hashes

    async def _canceled_while_sending(self, sending: asyncio.Task[tuple[list[AddedLink], list[str | None]]]) -> None:
        """(fork) 交链接途中这件被取消: 只留这一次 115 明说新收下的任务给 ``drop_canceled`` 撤.

        不是取消 (暂停、盘点、程序退出) 的不动, 下次照记下的接着做.
        """
        row = await self._repo.cloud115_job(self._job_id)
        if row is None or row.status != Cloud115JobStatus.CANCELED:
            return
        if self._replied is None:
            error = None if sending.cancelled() else sending.exception()
            if error is not None and not isinstance(error, (Rejected, LoginLost, Throttled)):
                await self._uncanceled(f"交链接时没收到 115 的应答 ({error}), 115 上可能已经收下, 没撤")
            return
        new = [link.info_hash for link in self._replied if link.outcome is AddOutcome.ADDED and link.info_hash]
        # hashes 不动: 用户可能马上点「接着做」, 那时每一条链接都还要跟踪
        answered = all(link.info_hash for link in self._replied if link.outcome is AddOutcome.ADDED)
        await self._save(ours=new, checked=True, sent=None if answered else self._state.sent)

    async def _uncanceled(self, reason: str) -> None:
        """只记下: 告警由 ``drop_canceled`` 发, 换帖子和马上接着做的不算取消."""
        reason = failures.reason_of(reason)
        # 换帖子会清掉记下的原因, 日志里要留一份
        logger.warning(
            "cloud115 task left uncanceled, may remain on 115", job=self._job_id, number=self._job.number, reason=reason
        )
        await self._save(uncanceled=reason)

    async def _earlier(self) -> set[str]:
        """这部片以前云下载时我们交过的任务."""
        done = await self._repo.cloud115_done_jobs(self._job.match_key, Cloud115JobKind.CLOUD)
        return {value for job in done if (cloud := plan_of(job).cloud) is not None for value in cloud.ours}

    async def _by_content(self, links: LinkSet) -> dict[str, str]:
        """115 说已有同一个任务却没给编号时, 按链接在列表里找."""
        tasks = await self._ctx.board.every(self._cloud)
        wanted = {content_key(url) for url in links.urls}
        by_url = {key: task.info_hash for task in tasks if (key := content_key(task.url)) in wanted}
        return {task.info_hash: task.info_hash for task in tasks if task.info_hash in wanted} | by_url

    async def _check_limits(self, links: LinkSet) -> None:
        quota = await self._cloud.quota()
        if quota.left < len(links.urls):
            raise JobTrouble(
                Cloud115JobProblem.NO_QUOTA, f"这个月的云下载配额还剩 {quota.left} 个, 要用 {len(links.urls)} 个"
            )
        if links.size is None:
            return
        account = await self._api.account()
        if account.space_total is None or account.space_used is None:
            return
        left = account.space_total - account.space_used
        if left < links.size:
            raise JobTrouble(
                Cloud115JobProblem.NO_SPACE, f"115 还剩 {left / _GB:.0f} GB, 要用 {links.size / _GB:.0f} GB"
            )

    async def _drop_tasks(self, why: str) -> None:
        state = self._state
        ours, maybe = _owned(state)
        await _cancel(self._cloud, ours, self._ctx.board)
        notes = await _tell_left(
            self._repo, self._ctx.hot.forum, self._cloud, self._ctx.board, self._job, state, maybe, why
        )
        await self._save(hashes=[], ours=[], maybe=[], notes=list(dict.fromkeys([*state.notes, *notes])))

    async def _give_up(self, reason: str) -> None:
        """这一组不要了: 取消任务, 已经下到的文件留着."""
        state = self._state
        await self._drop_tasks(reason)
        await self._save(
            tried=[*state.tried, state.current] if state.current is not None else state.tried,
            failures=[*state.failures, f"{state.title or '帖子'}: {reason}"],
            current=None,
            percent=0.0,
            skip=False,
            accepted=False,
        )
        logger.info("cloud115 cloud download gave up on links", job=self._job_id, reason=reason)

    # --- 等下完 ---

    async def _wait(self) -> list[CloudTask]:
        """都下完了才返回; 没下完抛 ``JobWaits``, 没指望了抛 ``_NoFilm``."""
        state, now = self._state, datetime.now(UTC)
        found = await self._ctx.board.find(self._cloud, state.hashes)
        since = now - (state.changed_at or now)
        if len(found) < len(state.hashes):
            if since < _APPEARS:
                raise JobWaits(Cloud115JobProblem.CLOUD_RUNNING, "等 115 开始", minutes=1)
            raise _NoFilm("任务在 115 上被删掉了")
        tasks = [found[key] for key in state.hashes]
        if any(task.status is CloudTaskStatus.FAILED for task in tasks):
            raise _NoFilm("115 下载失败")
        if all(task.status is CloudTaskStatus.DONE for task in tasks):
            return tasks
        size = sum(task.size for task in tasks)
        weights = [task.size or 1 for task in tasks]
        percent = sum(task.percent * weight for task, weight in zip(tasks, weights, strict=True)) / sum(weights)
        if percent != state.percent:
            await self._save(percent=percent, changed_at=now)
            since = timedelta(0)
        elif since >= _STALLED:
            raise _NoFilm("24 小时没有进度")
        await self._repo.cloud115_change_job(self._job_id, size=size)
        raise JobWaits(Cloud115JobProblem.CLOUD_RUNNING, f"{percent:.0f}%", minutes=_look_again(since))

    # --- 下好以后 ---

    async def _collect(self, tasks: Sequence[CloudTask]) -> tuple[list[FileRow], set[str]]:
        """各任务下到的全部文件, 和其中不许删的那些的 id (认不准是我们交的任务下到的)."""
        rows: list[FileRow] = []
        ours, _ = _owned(self._state)
        keep: set[str] = set()
        for task in tasks:
            entry = await self._result(task)
            async with self._ctx.connection.remote:
                found = await self._files(entry, self._folder)
            rows += found
            if task.info_hash not in ours:
                keep.update(row.id for row in found)
        return rows, keep

    async def _result(self, task: CloudTask) -> Entry:
        """按编号找; 115 没给编号或对不上时, 按任务名在这部片的文件夹里找."""
        by_name: Entry | None = None
        for wait in _SETTLE_WAITS:
            await self._ctx.sleep(wait)
            try:
                async with self._ctx.connection.remote:
                    folder_id = task.folder_id or await cloud_folder(self._ctx, self._folder)
                    entries = await list_all(self._api, folder_id, self._ctx.hot.cloud115.page_size)
            except Rejected:  # 存到的文件夹已经删了
                break
            if (entry := next((entry for entry in entries if entry.id == task.entry_id), None)) is not None:
                return entry
            if (named := next((entry for entry in entries if entry.name == task.name), None)) is not None:
                by_name = named
                if task.entry_id in (None, folder_id):  # 单个文件的任务给的可能是所在文件夹
                    break
        if by_name is not None:
            return by_name
        raise _NoFilm("115 说下好了, 文件却不在")

    async def _files(self, entry: Entry, folder: str) -> list[FileRow]:
        path = child_path(folder, entry.name)
        if not entry.is_dir:
            return [cloud_row(self._ctx.classifier, _cloud_file(entry, path))]
        rows: list[FileRow] = []
        for child in await list_all(self._api, entry.id, self._ctx.hot.cloud115.page_size):
            rows += await self._files(child, path)
        return rows

    async def _clean(self, rows: Sequence[FileRow], keep: set[str]) -> list[FileRow]:
        """广告进回收站 (``keep`` 里的不动), 番号对不上时停下. 返回要取回的文件."""
        films = [row for row in rows if row.category in (Cloud115Category.VIDEO, Cloud115Category.ARCHIVE)]
        others = sorted({row.number for row in films if row.number and not self._own(row)})
        if others and not self._state.accepted:
            raise JobTrouble(Cloud115JobProblem.NUMBER_MISMATCH, f"下好的影片是 {', '.join(others[:5])}")
        junk = [row for row in rows if row.category == Cloud115Category.JUNK]
        if spared := [row for row in junk if row.id in keep]:
            note = _tell_junk_kept(self._job, spared, self._folder)
            await self._save(notes=list(dict.fromkeys([*self._state.notes, note])))
        await self._remove_junk([row for row in junk if row.id not in keep])
        kept = [row for row in rows if row.category in KEPT]
        if any(self._own(row) for row in films):  # 一个磁力里有几部时只要这一部的
            kept = [row for row in kept if not row.number or self._own(row)]
        if not any(row.category != Cloud115Category.SUBTITLE for row in kept):
            raise _NoFilm("下好的里面没有影片")
        return kept

    def _own(self, row: FileRow) -> bool:
        return row.number is not None and same_film(row.number, self._job.number)

    async def _remove_junk(self, junk: Sequence[FileRow]) -> None:
        if not junk:
            return
        ctx = self._ctx
        applier = job_applier(ctx, self._api, self._repo, self._job_id)
        try:
            async with ctx.connection.remote:
                await applier.retire(junk, Cloud115OpReason.JUNK)
        except LoginLost, Throttled, Unreachable:
            raise
        except (StepRefused, Cloud115Error) as exc:  # 清不掉不耽误取回
            task_issues.warn("清理 115 离线下载里的广告文件", f"任务 {self._job_id}", exc)
            logger.warning("cloud115 cloud download junk stays", job=self._job_id, error=str(exc))

    async def _finish(self, rows: Sequence[FileRow]) -> None:
        self._plan = self._plan.model_copy(update={"cloud_files": [_cloud_file(row, row.path) for row in rows]})
        await self._save(percent=100.0)
        await self._repo.cloud115_change_job(self._job_id, size=sum(row.size for row in rows))
        await self._queue_fetch()

    async def _queue_fetch(self) -> None:
        """没设取回的文件夹时就留在 115 上."""
        if self._ctx.hot.cloud115.fetch_folder:
            await self._repo.cloud115_add_job(fetch_job(self._job, self._plan))


async def _cancel(cloud: CloudDownloadApi, info_hashes: Sequence[str], board: CloudTaskBoard) -> Rejected | None:
    """撤离线任务 (按任务编号). 115 拒绝时返回原因."""
    if not info_hashes:
        return None
    refused = None
    try:
        await cloud.cancel(info_hashes)
    except Rejected as exc:  # 多半是用户已经在 115 上删了
        task_issues.warn("取消 115 离线任务被拒 (可能还在下)", f"{len(info_hashes)} 个离线任务", exc)
        logger.warning("cloud115 cloud download cancel refused", error=str(exc))
        refused = exc
    board.forget()
    return refused


def _tell_uncanceled(job: Cloud115Job, reason: str) -> None:
    """(fork) 取消了但 115 上的离线任务可能还在: 进告警栏."""
    logger.warning("cloud115 canceled job may leave a task", job=job.id, reason=reason)
    failures.item(
        "cloud115_cancel",
        job.id,
        "{n} 件取消了的云下载, 115 上可能还留着离线任务",
        f"{job.number}: {reason}",
        hint="到 115 网页的云下载里看, 不要的手动删",
    )


def _owned(state: CloudProgress) -> tuple[list[str], list[str]]:
    """(fork) 可以撤的任务, 和认不准是谁交的 (含按旧规则记成我们的)."""
    if state.checked:
        return state.ours, state.maybe
    return [], list(dict.fromkeys([*state.maybe, *state.ours]))


async def _tell_left(
    repo: Repository,
    forum: ForumConfig,
    cloud: CloudDownloadApi,
    board: CloudTaskBoard,
    job: Cloud115Job,
    state: CloudProgress,
    maybe: Sequence[str],
    why: str,
) -> list[str]:
    """(fork) 放弃时留在 115 上、要用户自己确认的: 进告警栏, 返回要记在这一件上的话."""
    notes: list[str] = []
    folder = state.folder or "云下载文件夹"
    if maybe:
        try:
            found = await board.find(cloud, maybe)
        except Cloud115Error as exc:  # 名字只是给用户认的, 取不到不耽误别的
            logger.debug("cloud115 task names unavailable", job=job.id, error=str(exc))
            found = {}
        names = [found[key].name for key in maybe if key in found]
        notes.append(_tell_maybe(job, maybe, names, folder, why))
    if state.sent and not state.hashes:
        sets = await film_link_sets(repo, forum, job.number)
        links = next((item for item in sets if item.key == state.sent), None)
        notes.append(_tell_lost(job, links, state.title, folder, why))
    return notes


def _tell_maybe(job: Cloud115Job, info_hashes: Sequence[str], names: Sequence[str], folder: str, why: str) -> str:
    """(fork) 认不准是谁交的任务: 不撤, 进告警栏让用户自己定. 返回给这一件记的话, 编号和名字写全."""
    note = (
        f"没撤 ({why}): 115 上的离线任务可能是上次交的, 也可能是你原来就有的. 请到 115 自己确认要不要删. "
        f"保存位置 {folder}; 编号 {', '.join(info_hashes)}"
    )
    if names:
        note += f"; 任务名 {', '.join(names)}"
    logger.warning("cloud115 task of unknown owner left on 115", job=job.id, number=job.number, reason=note)
    # 告警一条最多 200 字: 要紧的在前, 编号多只写个数
    count = f"{info_hashes[0]} 等 {len(info_hashes)} 个" if len(info_hashes) > 1 else info_hashes[0]
    line = f"{job.number}: 没撤, 请到 115 确认要不要删 ({why[:40]}). 任务 {count}, 在 {folder}"
    if names:
        line += f", {names[0][:40]}"
    failures.item(
        "cloud115_maybe",
        job.id,
        "{n} 件云下载, 115 上有认不准是谁交的离线任务",
        line,
        hint="请到 115 网页的云下载里自己确认要不要删",
    )
    return note


def _tell_junk_kept(job: Cloud115Job, rows: Sequence[FileRow], folder: str) -> str:
    """(fork) 任务可能是用户原有的, 它下到的广告不删: 进告警栏. 返回给这一件记的话."""
    head = f"没清广告, 因为任务可能是你原有的: {len(rows)} 个广告文件留在 {folder}"
    note = f"{head} ({', '.join(row.name for row in rows)})"
    logger.warning("cloud115 junk left in a task of unknown owner", job=job.id, number=job.number, reason=note)
    failures.item(
        "cloud115_junk",
        job.id,
        "{n} 件云下载没清广告",
        f"{job.number}: {head}",
        hint="任务可能是你原有的; 要清到 115 上手动删",
    )
    return note


def _tell_lost(job: Cloud115Job, links: LinkSet | None, title: str, folder: str, why: str) -> str:
    """(fork) 交链接的请求没收到应答就放弃了: 没有任务编号, 只能把帖子和链接告诉用户."""
    title = links.title if links is not None else title
    urls = links.urls if links is not None else ()
    note = (
        f"交链接的请求发出去了但没收到应答 ({why}), 115 上可能已经收下, 请到 115 云下载里确认. "
        f"帖子 {title}; 保存位置 {folder}"
    )
    if urls:
        note += f"; 链接 {' '.join(urls)}"
    logger.warning("cloud115 submission without reply given up", job=job.id, number=job.number, reason=note)
    line = f"{job.number}: 交链接没收到应答, 请到 115 确认. 帖子 {title[:40]}"
    if urls:
        line += f", 链接 {urls[0][:80]}"
    failures.item(
        "cloud115_lost",
        job.id,
        "{n} 件云下载, 链接交出去没收到应答就放弃了",
        line,
        hint="请到 115 网页的云下载里看有没有这个任务",
    )
    return note


async def drop_canceled(repo: Repository, forum: ForumConfig, connection: Connection, board: CloudTaskBoard) -> None:
    """用户取消了的, 把我们交给 115 的任务也取消. 已经下到的文件留着. 撤不掉的原因记在这一件上并告警."""
    for job in await repo.cloud115_unfinished_cancels():
        assert job.id is not None
        plan = plan_of(job)
        reasons: list[str] = []
        if plan.cloud is not None:
            ours, maybe = _owned(plan.cloud)
            if plan.cloud.uncanceled:
                reasons.append(plan.cloud.uncanceled)
            try:
                refused, left = await _cancel_ours(connection.cloud, ours, board)
            except Cloud115Error as exc:  # 原因先记下, 留着下一轮再撤
                reasons.append(f"115 上的离线任务还没撤掉, 之后再试: {failures.reason_of(exc)}")
                await repo.cloud115_change_job(job.id, detail="; ".join(reasons))
                raise
            if left:
                reasons.append(failures.reason_of(f"115 拒绝撤掉离线任务 ({refused}): {', '.join(left)}"))
            if reasons:
                _tell_uncanceled(job, "; ".join(reasons))
            notes = await _tell_left(repo, forum, connection.cloud, board, job, plan.cloud, maybe, "你取消了")
            reasons += notes
            plan.cloud = plan.cloud.model_copy(
                update={
                    "hashes": [],
                    "ours": [],
                    "maybe": [],
                    "uncanceled": "",
                    "notes": list(dict.fromkeys([*plan.cloud.notes, *notes])),
                }
            )
        detail = "; ".join(reasons) or None
        await repo.cloud115_change_job(job.id, plan=plan.model_dump(mode="json"), problem=None, detail=detail)


async def _cancel_ours(
    cloud: CloudDownloadApi, info_hashes: Sequence[str], board: CloudTaskBoard
) -> tuple[Rejected | None, list[str]]:
    """撤这些任务. 被拒时, 列表里还在的再撤一次 (可能是整批里有一个早没了才拒的). 返回拒绝原因与没撤掉的."""
    refused = await _cancel(cloud, info_hashes, board)
    left: list[str] = []
    wanted = list(info_hashes)
    for again in (True, False):
        if refused is None:
            return None, []
        found = await find_tasks(cloud, wanted)  # 列表里没有的是早就删了, 不算没撤掉
        left = [value for value in wanted if value in found]
        if not left:
            return None, []
        if again:
            refused = await _cancel(cloud, left, board)
            wanted = left
    return refused, left


def fetch_job(job: Cloud115Job, plan: JobPlan) -> Cloud115Job:
    """把云下载好的取回本机."""
    fetched = JobPlan(cloud=plan.cloud, cloud_files=plan.cloud_files, verified=False)
    return Cloud115Job(
        kind=Cloud115JobKind.FETCH,
        number=job.number,
        variant=job.variant,
        match_key=job.match_key,
        metadata_id=job.metadata_id,
        plan=fetched.model_dump(mode="json"),
    )


def _cloud_file(source: Entry | FileRow, path: str) -> CloudFile:
    return CloudFile(
        id=source.id,
        parent_id=source.parent_id,
        name=source.name,
        path=path,
        size=source.size,
        sha1=source.sha1,
        pick_code=source.pick_code,
    )
