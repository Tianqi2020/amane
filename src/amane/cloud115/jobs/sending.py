"""把本机打好的一个包传到 115 上影片的文件夹: 弃置包与转码成品共用.

115 上已有内容相同的文件就不重传; 否则先到「打包暂存」, 核对过再归位. 目标位置有同名的别的文件时换下一个名字, 从不覆盖.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property, partial
from typing import TYPE_CHECKING

from ...db.cloud115_models import Cloud115JobProblem, Cloud115OpKind, Cloud115OpReason
from ...parsing import frame_rate_label
from ..api import Cloud115Error, LoginLost, Throttled, Unreachable
from ..apply import Applier, StepRefused
from ..guard import read_only
from ..placing import PackOnCloud, index_row, staged_row
from ..plan import MoveStep
from ..repack.originals import pack_name, resolution_label
from ..scan import child_path, list_all
from ..staging import Staging
from ..versions import generation_label
from .records import JobTrouble, batch_of

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from ...db.cloud115_models import Cloud115Job
    from ...db.repository import Repository
    from ...parsing import VideoSize
    from ..api import Cloud115Api, Entry
    from .records import JobContext
    from .source import Provenance

_MAX_SAME_NAME = 20


@dataclass(frozen=True, slots=True)
class Outgoing:
    path: Path
    size: int
    sha1: str
    cd: int | None = None


@dataclass(frozen=True, slots=True)
class Sent:
    id: str
    path: str
    """115 上的完整路径."""


def job_applier(ctx: JobContext, api: Cloud115Api, repo: Repository, job_id: int) -> Applier:
    """传输的一件事在 115 上改文件用的执行器: 改动记在这件事自己的批次里."""
    return Applier(
        api,
        repo,
        ctx.classifier,
        batch=batch_of(job_id),
        scan_id=ctx.scan_id,
        scope=ctx.scope,
        step_limit=None,
        page_size=ctx.hot.cloud115.page_size,
        read_only=partial(read_only, ctx.hot.cloud115),
    )


class Sender:
    """一件传输里用的, 各个包共用."""

    def __init__(self, job: Cloud115Job, ctx: JobContext) -> None:
        assert job.id is not None
        self._job = job
        self._job_id = job.id
        self._ctx = ctx
        self._repo = ctx.repo
        self._api = ctx.connection.api
        self._remote = ctx.connection.remote

    @cached_property
    def _staging(self) -> Staging:
        ctx = self._ctx
        return Staging(
            self._api, ctx.courier, ctx.scope, ctx.hot.cloud115.page_size, remote=self._remote, sleep=ctx.sleep
        )

    def video_names(
        self, source: Provenance, cd: int | None, picture: VideoSize | None, *, fix: bool = False
    ) -> list[str]:
        """视频包可以用的文件名, 前一个被别的文件占着就用下一个."""
        labels = (
            resolution_label(picture.width, picture.height) if picture is not None else None,
            frame_rate_label(picture.frame_rate) if picture is not None else None,
        )
        base = source.folder
        if source.generation is not None:
            base = generation_label(base, source.generation)
        versions = [base, *(f"{base}-{order}".strip("-") for order in range(2, _MAX_SAME_NAME))]
        job = self._job
        try:
            return [pack_name(job.number, cd, version, labels, variant=job.variant, fix=fix) for version in versions]
        except ValueError as exc:
            raise JobTrouble(Cloud115JobProblem.REJECTED, str(exc)) from None

    async def film_folders(self, source: Provenance) -> tuple[str, ...]:
        return await self._ctx.folders.film(self._job.number, self._job.match_key, verified=source.verified)

    async def send(
        self, pack: Outgoing, *, folders: tuple[str, ...], names: Sequence[str], version: str | None
    ) -> Sent:
        """``folders``: 从根目录逐级列出; ``version``: 来源, 记进索引."""
        ctx = self._ctx
        applier = job_applier(ctx, self._api, self._repo, self._job_id)
        try:
            if (kept := await self._same_content(pack.sha1, pack.size)) is not None:
                return kept
            async with self._remote:
                folder_id = await applier.folder(folders)
                entries = await list_all(self._api, folder_id, ctx.hot.cloud115.page_size)
            if (there := _already_there(entries, names, pack)) is not None:  # 上次移到位了, 没来得及记索引
                path = child_path("/" + "/".join(folders), there.name)
                on_cloud = PackOnCloud(
                    there.id, there.name, pack.size, pack.sha1, datetime.now(UTC), self._job.number, pack.cd
                )
                row = index_row(ctx.classifier, on_cloud, path, folder_id, ctx.scan_id)
                await self._repo.cloud115_index_file(row, version=version)
                return Sent(there.id, path)
            name = _free_name(names, entries)
            if name is None:
                where = "/".join(folders)
                raise JobTrouble(Cloud115JobProblem.TARGET_TAKEN, f"115 的 {where} 里已有别的同名文件")
            ops = await self._repo.cloud115_ops(batch_of(self._job_id))
            entry = await self._staging.put(
                pack.path,
                name,
                owner=f"j{self._job_id}",
                size=pack.size,
                sha1=pack.sha1,
                ours={op.file_id for op in ops if op.kind == Cloud115OpKind.RENAME},
            )
            on_cloud = PackOnCloud(entry.id, name, pack.size, pack.sha1, datetime.now(UTC), self._job.number, pack.cd)
            async with self._remote:
                staged = staged_row(on_cloud, await self._staging.folder_id(), ctx.scope.staging, entry.name)
                step = MoveStep(Cloud115OpReason.UPLOAD, staged, self._job.number, folders, name)
                parent_id = await applier.place(step, [])
        except StepRefused as exc:
            raise JobTrouble(Cloud115JobProblem.GONE, str(exc)) from None
        except LoginLost, Throttled, Unreachable:
            raise
        except Cloud115Error as exc:
            raise JobTrouble(Cloud115JobProblem.REJECTED, str(exc)) from None
        row = index_row(ctx.classifier, on_cloud, step.target_path, parent_id, ctx.scan_id)
        await self._repo.cloud115_index_file(row, version=version)
        return Sent(entry.id, step.target_path)

    async def _same_content(self, sha1: str, size: int) -> Sent | None:
        """115 上内容相同的一份. 按索引找, 再现列一次确认它还在."""
        for row in await self._repo.cloud115_same_content(sha1, size):
            async with self._remote:
                entries = await list_all(self._api, row.parent_id, self._ctx.hot.cloud115.page_size)
            if any((entry.id, entry.sha1, entry.size) == (row.id, sha1, size) for entry in entries):
                return Sent(row.id, row.path)
        return None


def _already_there(entries: Sequence[Entry], names: Sequence[str], pack: Outgoing) -> Entry | None:
    """目标文件夹里叫这个包的名字、内容也一样的那一份."""
    same = (pack.size, pack.sha1)
    return next((e for e in entries if not e.is_dir and e.name in names and (e.size, e.sha1) == same), None)


def _free_name(names: Sequence[str], entries: Sequence[Entry]) -> str | None:
    taken = {entry.name.casefold() for entry in entries}
    return next((name for name in names if name.casefold() not in taken), None)
