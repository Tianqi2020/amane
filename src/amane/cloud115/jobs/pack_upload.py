"""弃置包上传: 一部弃置片的视频包、``.data``、``.internal`` 传到 115 上它的番号文件夹.

- 弃置、撤销还在进行时先等着; 撤销了的不传.
- 早先打的视频包没有媒体信息, 没设密码时打的包没加密: 先解开补上、重新打一份, 弃置记录改指新的, 旧的移到 ``REPLACED_FOLDER``.
- 115 上已有内容相同的文件就不重传, 直接记上; 否则先到「打包暂存」, 核对过再归位. 目标位置有同名的别的文件时不覆盖.
- 全部传完后本机的包移到 ``UPLOADED_FOLDER``, 不删; 撤销弃置按文件名找得到它们 (``library.pack_locate``).
"""

from __future__ import annotations

import asyncio
import re
import shutil
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ...config.manager import DiscardPackKind
from ...db.cloud115_models import Cloud115JobProblem, Cloud115OpReason
from ...db.discard import DiscardRecord
from ...db.models import TaskStatus
from ...enums import TaskType
from ...library.pack_io import MEDIA_NAME, SUMS_NAME
from ...library.pack_locate import PackNotFound, locate_pack, recorded_name
from ...library.rar import RarError
from ...media.packs import PackJob, pack_files, pack_sums, unpack
from ...media.video_probe import media_report, probe_video_size
from ...parsing import frame_rate_label
from ..api import Cloud115Error, LoginLost, Throttled, Unreachable
from ..apply import Applier, StepRefused
from ..placing import PackOnCloud, index_row, staged_row
from ..plan import MoveStep
from ..repack.inspect import DurationRule
from ..repack.originals import pack_name, resolution_label
from ..scan import list_all
from ..staging import Staging
from ..versions import Versions
from .records import JobDropped, JobFile, JobTrouble, JobWaits, batch_of, ensure_free, plan_of
from .source import Provenance, provenance

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from ...db.cloud115_models import Cloud115Job
    from ...db.discard import DiscardedArchive
    from ...db.models import DiscardPack
    from ...db.repository import Repository
    from ..api import Entry
    from .records import JobContext

logger = structlog.get_logger()

UPLOADED_FOLDER = "已上传"
REPLACED_FOLDER = "旧包"
REDONE_FOLDER = "补过媒体信息"
"""等待上传文件夹里的三个子文件夹."""
_DISCARD_TASKS = (TaskType.DISCARD, TaskType.DISCARD_RESTORE, TaskType.DISCARD_DATA_PACK)
_BUSY_AGAIN_MIN = 2
_MAX_SAME_NAME = 20
_DISC = re.compile(r"-CD(\d+)$")


@dataclass(frozen=True, slots=True)
class _Parcel:
    """要传的一个包."""

    pack: DiscardPack
    path: Path
    archive: DiscardedArchive
    """弃置记录里它所属的那一项."""

    @property
    def is_video(self) -> bool:
        return self.pack.kind == DiscardPackKind.VIDEO

    @property
    def cd(self) -> int | None:
        found = _DISC.search(Path(recorded_name(self.archive.archive_path)).stem)
        return int(found[1]) if found else None


async def ensure_discarded(repo: Repository, job: Cloud115Job) -> DiscardRecord:
    """影片还是弃置状态, 返回弃置记录; 不是了抛 ``JobDropped``."""
    film = await repo.get_metadata(job.metadata_id) if job.metadata_id is not None else None
    if film is None or film.discarded_at is None:
        raise JobDropped(Cloud115JobProblem.NOT_DISCARDED, "已经不是弃置状态")
    return DiscardRecord.model_validate(film.discard or {})


async def ensure_idle(repo: Repository, job: Cloud115Job) -> None:
    """没有别的任务在动这部片的包; 有就先等着."""
    tasks = await repo.find_tasks(statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=_DISCARD_TASKS)
    if any(task.payload.get("metadata_id") in (None, job.metadata_id) for task in tasks):
        raise JobWaits(Cloud115JobProblem.BUSY, "弃置或撤销还在进行", minutes=_BUSY_AGAIN_MIN)


async def upload_packs(job: Cloud115Job, ctx: JobContext) -> None:
    await _Upload(job, ctx).run()


class _Upload:
    def __init__(self, job: Cloud115Job, ctx: JobContext) -> None:
        assert job.id is not None
        self._job = job
        self._job_id = job.id
        self._ctx = ctx
        self._repo = ctx.repo
        self._api = ctx.connection.api
        self._remote = ctx.connection.remote
        self._files = plan_of(job).files

    @cached_property
    def _staging(self) -> Staging:
        ctx = self._ctx
        return Staging(
            self._api, ctx.courier, ctx.scope, ctx.hot.cloud115.page_size, remote=self._remote, sleep=ctx.sleep
        )

    @cached_property
    def _versions(self) -> Versions:
        return Versions.from_config(self._ctx.hot.cloud115)

    @property
    def _root(self) -> Path:
        return Path(self._ctx.hot.discard.archive_root)

    async def run(self) -> None:
        await self._ready()
        parcels = await self._parcels()
        for index, parcel in enumerate(parcels):
            if parcel.pack.key_id is None or (parcel.is_video and not _has_media_info(parcel)):
                parcels[index] = await self._pack_again(parcel)
        await self._check_keys(parcels)
        total = sum(parcel.pack.size or 0 for parcel in parcels) + sum(item.size for item in self._files)
        await self._repo.cloud115_change_job(self._job_id, size=total)
        for parcel in parcels:
            await self._ready()
            await self._send(parcel)
        await self._ready()
        await self._put_away()

    async def _ready(self) -> None:
        """每一步之前都看一遍: 影片还是弃置状态、没有暂停处理、没有别的任务在动它的包."""
        await ensure_free(self._repo, self._job.number)
        await ensure_discarded(self._repo, self._job)
        await ensure_idle(self._repo, self._job)

    async def _parcels(self) -> list[_Parcel]:
        """还没传的包, 小的在前. 本机找不到的算有问题."""
        archives = (await ensure_discarded(self._repo, self._job)).archives
        found: list[_Parcel] = []
        for pack in await self._repo.discard_packs_of(self._job.number, self._job.variant):
            if pack.remote_id is not None:
                continue
            archive = next((item for item in archives if pack.path in _paths(item)), None)
            if archive is None:  # 以前弃置过又撤销时留下的, 不属于这一次
                continue
            try:
                path = await asyncio.to_thread(
                    locate_pack, pack.path, str(self._root), size=pack.size, accept=lambda _path: True
                )
            except PackNotFound as exc:
                raise JobTrouble(Cloud115JobProblem.PACK_MISSING, str(exc)) from None
            found.append(_Parcel(pack, path, archive))
        return sorted(found, key=lambda parcel: (parcel.is_video, parcel.pack.path))

    async def _check_keys(self, parcels: Sequence[_Parcel]) -> None:
        """钥匙丢了, 传上去的包就再也打不开."""
        if parcels and not {parcel.pack.key_id for parcel in parcels} <= await self._repo.exported_keys():
            raise JobTrouble(
                Cloud115JobProblem.KEY_NOT_EXPORTED,
                "包用的钥匙还没导出过: 先在「设置 → 弃置与回收站」里导出一份钥匙表收好",
            )

    # --- 重新打包 ---

    async def _pack_again(self, parcel: _Parcel) -> _Parcel:
        """解开、核对、补上媒体信息, 用现在的钥匙打一份新的. 上次已经打好的直接用."""
        kind = DiscardPackKind(parcel.pack.kind)
        discard = self._ctx.hot.discard
        if discard.key_id_for(discard.password_for(kind)) is None:
            raise JobTrouble(
                Cloud115JobProblem.KEY_NOT_EXPORTED, "还没设置压缩包的密码: 先在「设置 → 弃置与回收站」里填好默认密码"
            )
        target = aside(parcel.path, self._root, REDONE_FOLDER)
        files = self._ctx.work / "files"
        await asyncio.to_thread(_empty, files)
        try:
            await unpack(
                discard,
                parcel.path,
                files,
                key_id=parcel.pack.key_id,
                password_id=parcel.pack.password_id,
                require_sums=parcel.pack.sha1 is not None,
            )
            names = await asyncio.to_thread(_listed, files)
            await ensure_free(self._repo, self._job.number, names)
            archive = parcel.archive
            members: list[tuple[str, Path | bytes]] = [(name, files / name) for name in names]
            if parcel.is_video:
                if not {(Path(item.path).name, item.size) for item in archive.members} <= await asyncio.to_thread(
                    _sizes, files, names
                ):
                    raise JobTrouble(Cloud115JobProblem.PACK_CHANGED, f"{parcel.path.name} 里的文件和弃置记录不一样")
                video = files / Path(archive.video.path).name
                archive = archive.model_copy(update={"picture": await probe_video_size(video)})
                if (report := await asyncio.to_thread(media_report, video, video.name)) is not None:
                    members.append((MEDIA_NAME, f"{report}\n".encode()))
            written = await self._repo.cloud115_registered_pack(str(target))
            if written is None or not await asyncio.to_thread(target.is_file):
                job = PackJob(
                    kind, target, tuple(members), self._job.number, self._job.variant, root=self._root, tree=files
                )
                await pack_files(self._repo, discard, [job])
                written = await self._repo.cloud115_registered_pack(str(target))
        except (RarError, OSError) as exc:
            raise JobTrouble(Cloud115JobProblem.BAD_ARCHIVE, f"{parcel.path.name}: {exc}") from exc
        finally:
            await asyncio.to_thread(_remove_tree, files)
        assert written is not None and self._job.metadata_id is not None
        archive = _pointed(archive, kind, target, written)
        if not await self._repo.switch_discard_pack(self._job.metadata_id, parcel.pack.path, archive):
            raise JobDropped(Cloud115JobProblem.NOT_DISCARDED, "已经不是弃置状态")
        await asyncio.to_thread(_move_aside, parcel.path, self._root, REPLACED_FOLDER)
        logger.info("discard pack redone", number=self._job.number, kind=kind.value)
        return _Parcel(written, target, archive)

    # --- 上传 ---

    async def _provenance(self, parcel: _Parcel) -> Provenance:
        ctx = self._ctx

        async def sums() -> Collection[str]:
            found = await pack_sums(
                ctx.hot.discard, parcel.path, key_id=parcel.pack.key_id, password_id=parcel.pack.password_id
            )
            return {item.sha1 for item in found.values()}

        video = ctx.hot.video_info
        picture = parcel.archive.picture
        try:
            return await provenance(
                self._repo,
                self._versions,
                self._job.match_key,
                sums=sums,
                seconds=picture.duration if picture is not None else None,
                rule=DurationRule(video.duration_tolerance_percent, video.duration_tolerance_minutes),
            )
        except RarError as exc:
            raise JobTrouble(Cloud115JobProblem.BAD_ARCHIVE, f"{parcel.path.name}: {exc}") from exc

    async def _names(self, parcel: _Parcel, source: Provenance) -> list[str]:
        """可以用的文件名, 前一个被别的文件占着就用下一个."""
        if not parcel.is_video:
            return [recorded_name(parcel.pack.path)]
        picture = parcel.archive.picture
        labels = (
            resolution_label(picture.width, picture.height) if picture is not None else None,
            frame_rate_label(picture.frame_rate) if picture is not None else None,
        )
        folders = [source.folder, *(f"{source.folder}-{order}".strip("-") for order in range(2, _MAX_SAME_NAME))]
        job = self._job
        try:
            return [pack_name(job.number, parcel.cd, folder, labels, variant=job.variant) for folder in folders]
        except ValueError as exc:
            raise JobTrouble(Cloud115JobProblem.REJECTED, str(exc)) from None

    async def _send(self, parcel: _Parcel) -> None:
        pack, ctx = parcel.pack, self._ctx
        if pack.size is None or pack.sha1 is None or parcel.path.stat().st_size != pack.size:
            raise JobTrouble(Cloud115JobProblem.PACK_CHANGED, f"{parcel.path.name} 和登记的大小不一样")
        source = await self._provenance(parcel)
        film = await ctx.folders.film(self._job.number, self._job.match_key, verified=source.verified)
        folders = (*film, source.folder) if parcel.is_video and source.folder else film
        applier = Applier(
            self._api,
            self._repo,
            ctx.classifier,
            batch=batch_of(self._job_id),
            scan_id=ctx.scan_id,
            scope=ctx.scope,
            step_limit=None,
            page_size=ctx.hot.cloud115.page_size,
        )
        try:
            if (kept := await self._same_content(pack.sha1, pack.size)) is not None:
                await self._note(parcel, *kept)
                return
            async with self._remote:
                folder_id = await applier.folder(folders)
                entries = await list_all(self._api, folder_id, ctx.hot.cloud115.page_size)
            name = _free_name(await self._names(parcel, source), entries)
            if name is None:
                where = "/".join(folders)
                raise JobTrouble(Cloud115JobProblem.TARGET_TAKEN, f"115 的 {where} 里已有别的同名文件")
            entry = await self._staging.put(parcel.path, name, size=pack.size, sha1=pack.sha1)
            on_cloud = PackOnCloud(entry.id, name, pack.size, pack.sha1, datetime.now(UTC), self._job.number, parcel.cd)
            async with self._remote:
                await ensure_free(self._repo, self._job.number)
                staged = staged_row(on_cloud, await self._staging.folder_id(), ctx.scope.staging)
                step = MoveStep(Cloud115OpReason.UPLOAD, staged, self._job.number, folders, name)
                parent_id = await applier.place(step, [])
        except StepRefused as exc:
            raise JobTrouble(Cloud115JobProblem.GONE, str(exc)) from None
        except LoginLost, Throttled, Unreachable:
            raise
        except Cloud115Error as exc:
            raise JobTrouble(Cloud115JobProblem.REJECTED, str(exc)) from None
        row = index_row(ctx.classifier, on_cloud, step.target_path, parent_id, ctx.scan_id)
        await self._repo.cloud115_index_file(row, version=source.version if parcel.is_video else None)
        await self._note(parcel, entry.id, step.target_path)

    async def _same_content(self, sha1: str, size: int) -> tuple[str, str] | None:
        """115 上内容相同的一份: (文件 id, 路径). 按索引找, 再现列一次确认它还在."""
        for row in await self._repo.cloud115_same_content(sha1, size):
            async with self._remote:
                entries = await list_all(self._api, row.parent_id, self._ctx.hot.cloud115.page_size)
            if any((entry.id, entry.sha1, entry.size) == (row.id, sha1, size) for entry in entries):
                return row.id, row.path
        return None

    async def _note(self, parcel: _Parcel, remote_id: str, remote_path: str) -> None:
        pack = parcel.pack
        assert pack.id is not None and pack.size is not None and pack.sha1 is not None
        if not await self._repo.record_discard_pack_upload(
            pack.id,
            written_at=pack.written_at,
            sha1=pack.sha1,
            size=pack.size,
            remote_id=remote_id,
            remote_path=remote_path,
            uploaded_at=datetime.now(UTC),
        ):
            raise JobTrouble(Cloud115JobProblem.PACK_CHANGED, f"上传期间 {parcel.path.name} 重新写过")
        self._files.append(
            JobFile(
                name=recorded_name(remote_path),
                size=pack.size,
                sha1=pack.sha1,
                cloud_path=remote_path,
                local_path=str(parcel.path),
            )
        )
        await self._save_files()

    async def _save_files(self) -> None:
        plan = plan_of(self._job).model_copy(update={"files": self._files})
        await self._repo.cloud115_change_job(self._job_id, plan=plan.model_dump(mode="json"))

    async def _put_away(self) -> None:
        """传完的包移到「已上传」. 移不动的 (正被打开、同名的已在) 留在原处."""

        def move() -> list[JobFile]:
            moved = []
            for item in self._files:
                path = Path(item.local_path) if item.local_path else None
                placed = _move_aside(path, self._root, UPLOADED_FOLDER) if path is not None else None
                moved.append(item.model_copy(update={"local_path": str(placed or path)}) if path else item)
            return moved

        self._files = await asyncio.to_thread(move)
        await self._save_files()


def _paths(archive: DiscardedArchive) -> tuple[str | None, ...]:
    return archive.archive_path, archive.data_path, archive.internal_path


def _has_media_info(parcel: _Parcel) -> bool:
    """重新打过一次还读不出画面信息的 (视频本身读不出), 不再重打."""
    return parcel.archive.picture is not None or REDONE_FOLDER in Path(parcel.pack.path).parts


def _pointed(archive: DiscardedArchive, kind: DiscardPackKind, path: Path, pack: DiscardPack) -> DiscardedArchive:
    prefix = {DiscardPackKind.DATA: "data_", DiscardPackKind.INTERNAL: "internal_"}.get(kind, "")
    where = "archive_path" if kind is DiscardPackKind.VIDEO else f"{prefix}path"
    return archive.model_copy(
        update={where: str(path), f"{prefix}key_id": pack.key_id, f"{prefix}password_id": pack.password_id}
    )


def _free_name(names: Sequence[str], entries: Sequence[Entry]) -> str | None:
    taken = {entry.name.casefold() for entry in entries}
    return next((name for name in names if name.casefold() not in taken), None)


def _empty(folder: Path) -> None:
    _remove_tree(folder)
    folder.mkdir(parents=True)


def _remove_tree(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def _listed(folder: Path) -> list[str]:
    paths = (path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())
    return sorted(name for name in paths if name not in (SUMS_NAME, MEDIA_NAME))


def _sizes(folder: Path, names: Sequence[str]) -> set[tuple[str, int]]:
    return {(name, (folder / name).stat().st_size) for name in names}


def aside(path: Path, root: Path, folder: str) -> Path:
    """``path`` 在等待上传文件夹的 ``folder`` 子文件夹里的位置, 下面的层级照旧."""
    inside = path.relative_to(root) if path.is_relative_to(root) else Path(path.name)
    if inside.parts[0] in (UPLOADED_FOLDER, REPLACED_FOLDER, REDONE_FOLDER):
        inside = Path(*inside.parts[1:])
    return root / folder / inside


def _move_aside(path: Path, root: Path, folder: str) -> Path | None:
    """等待上传文件夹里的 ``path`` 移到 ``aside``, 腾空的文件夹删掉, 返回新位置. 没移返回 ``None``, 从不覆盖."""
    if not path.is_relative_to(root) or not path.is_file():
        return None
    target = aside(path, root, folder)
    if target == path:
        return path
    try:
        if target.exists():
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        path.rename(target)
    except OSError as exc:
        logger.warning("discard pack not moved aside", error=str(exc))
        return None
    with suppress(OSError):  # 删到第一个不空的为止
        for parent in path.parents:
            if parent == root:
                break
            parent.rmdir()
    return target
