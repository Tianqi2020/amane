"""替换中的一件传到 115: 旧的影片与刮削内容 (v00), 换进片库并写好以后传新的 (v01), 再现列一次两份都核对.

影片打成视频包; 刮削内容打成与它同名的 ``.data`` 包, 放在同一个来源文件夹. 传完一个包记一个, 中断后记下的不重传.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Unpack

import structlog

from ...config.manager import DiscardPackKind
from ...db.cloud115_models import Cloud115JobKind, Cloud115JobProblem
from ...db.transcode_models import Archived, SavedFile, SentPack, Turn, TurnStage
from ...library.pack_io import MEDIA_NAME
from ...library.pack_locate import recorded_name
from ...library.rar import RarError
from ...media.packs import PackJob, pack_files
from ...media.video_probe import media_report, probe_video_size
from ...transcode.records import turn_of
from ...transcode.turn import files_digest, library_files, sha1_now
from ..parts import is_fix
from ..scan import list_all
from .copies import chosen_copies
from .records import JobFile, JobTrouble, local_fault, plan_of
from .sending import Outgoing

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from ...db.cloud115_models import Cloud115Job
    from ...db.models import DiscardPack
    from ...db.repos.transcode import TurnChanges
    from ...db.transcode_models import TranscodeJob
    from ...parsing import VideoSize
    from .records import JobContext
    from .sending import Sender
    from .source import Provenance

logger = structlog.get_logger()

_MAX_SAME_NAME = 20
type Record = Callable[[SentPack], Awaitable[None]]
_GOING = (TurnStage.SAVING, TurnStage.SAVED, TurnStage.SWAPPED, TurnStage.WRITTEN, TurnStage.CONFIRMED)


class TurnUpload:
    """一件转码在这次传输里要做的."""

    def __init__(
        self, row: TranscodeJob, job: Cloud115Job, ctx: JobContext, sender: Sender, source: Provenance
    ) -> None:
        """``source``: 新文件的来源与版本号; 旧的放同一来源, 版本号 0."""
        assert row.id is not None
        self._row = row
        self._id = row.id
        self._job = job
        self._ctx = ctx
        self._repo = ctx.repo
        self._sender = sender
        self._source = source
        self.sent: list[JobFile] = []

    async def run(self) -> None:
        turn = turn_of(await self._current())  # 排队以后可能变过
        stage = turn.stage
        owed = stage == TurnStage.SWAPPED and turn.owed
        if turn.back or not (stage in (TurnStage.SAVED, TurnStage.WRITTEN) or owed):
            return
        try:
            await self._send(turn, owed=owed)
        except JobTrouble:
            now = turn_of(await self._current())
            if now.back or now.stage != stage:  # 这一件换回去了或已经不在这一步: 不算问题, 不连累别的件
                return
            raise

    async def _send(self, turn: Turn, *, owed: bool) -> None:
        stage = turn.stage
        await self._send_old()
        if stage == TurnStage.SAVED:
            await self._repo.change_transcode_turn(
                self._id, frm=(TurnStage.SAVED,), only_back=False, stage=TurnStage.ARCHIVED
            )
            return
        if owed:
            await self._repo.change_transcode_turn(self._id, frm=(TurnStage.SWAPPED,), only_back=False, owed=False)
            return
        await self._send_new()
        if missing := await self._missing():
            reason = "在 115 上核对没通过, 本机的都留着: " + "; ".join(missing)
            await self._repo.change_transcode_turn(self._id, frm=(TurnStage.WRITTEN,), only_back=False, problem=reason)
        else:
            await self._repo.change_transcode_turn(
                self._id, frm=(TurnStage.WRITTEN,), only_back=False, stage=TurnStage.CONFIRMED
            )

    async def _current(self) -> TranscodeJob:
        row = await self._repo.transcode_job(self._id)
        assert row is not None
        return row

    async def _record(self, **changes: Unpack[TurnChanges]) -> None:
        """记下传完的包. 这一件已经不换了或在换回时不记."""
        await self._repo.change_transcode_turn(self._id, frm=_GOING, only_back=False, **changes)

    async def _send_old(self) -> None:
        turn = turn_of(await self._current())
        video = next((item for item in turn.files if item.video and not item.gone), None)
        if video is None:
            return
        others = [item for item in turn.files if not item.video]
        old, digest = turn.old, files_digest(turn.files)
        origin = replace(self._source, generation=0)
        if old is None or old.content != video.sha1 or not await self._on_cloud(old.video):
            # 只是影片包缺了时, 内容包的记录留着, 在就不重传
            same = old is not None and old.content == video.sha1
            extras, known = (old.extras, old.digest) if old is not None and same else (None, "")

            async def keep_old(sent: SentPack) -> None:
                await self._record(old=Archived(content=video.sha1, video=sent, extras=extras, digest=known))

            sent = await self._sent_before(video.sha1)
            if sent is None:
                sent = await self._send_video(Path(video.path), video.size, "old", origin, keep_old, video.sha1)
            else:
                await keep_old(sent)
            old = Archived(content=video.sha1, video=sent, extras=extras, digest=known)
        if others and (old.digest != digest or old.extras is None or not await self._on_cloud(old.extras)):
            tree = Path(turn.folder)
            members = [(Path(item.path).relative_to(tree).as_posix(), Path(item.path)) for item in others]
            for item in others:
                await _intact(item)
            kept = old

            async def keep_data(sent: SentPack) -> None:
                await self._record(old=kept.model_copy(update={"extras": sent, "digest": digest}))

            await self._send_content(old.video, members, tree, "old", origin, keep_data, digest)

    async def _sent_before(self, sha1: str) -> SentPack | None:
        """旧文件就是本程序以前转好又传过的那一个: 用当时传的视频包."""
        for other in await self._repo.transcodes_made(self._job.match_key):
            new = turn_of(other).new
            if other.id != self._id and new is not None and new.content == sha1 and await self._on_cloud(new.video):
                return new.video
        return None

    async def _send_new(self) -> None:
        row = await self._current()
        media = await self._repo.get_media_file(row.media_file_id) if row.media_file_id is not None else None
        library = await self._repo.get_library(media.library_id) if media is not None else None
        if media is None or library is None or row.output_sha1 is None or row.output_size is None:
            raise JobTrouble(Cloud115JobProblem.PACK_MISSING, "片库里已经没有这个文件")
        new, content = turn_of(row).new, row.output_sha1
        if new is None or new.content != content or not await self._on_cloud(new.video):
            path = Path(row.output) if row.output is not None else Path(media.path)
            same = new is not None and new.content == content
            extras, known = (new.extras, new.digest) if new is not None and same else (None, "")

            async def keep_new(sent: SentPack) -> None:
                await self._record(new=Archived(content=content, video=sent, extras=extras, digest=known))

            sent = await self._send_video(path, row.output_size, "new", self._source, keep_new, content)
            new = Archived(content=content, video=sent, extras=extras, digest=known)
        files: list[SavedFile] = []
        listed = await library_files(self._repo, media, library, None, companion_targets=self._ctx.companion_targets)
        for name, path, size, mtime_ns in listed:
            if path != Path(media.path):
                sha1 = await asyncio.to_thread(sha1_now, path)
                files.append(SavedFile(name=name, path=str(path), size=size, sha1=sha1, mtime_ns=mtime_ns))
        digest = files_digest(files)
        if files and (new.digest != digest or new.extras is None or not await self._on_cloud(new.extras)):
            tree = Path(media.path).parent
            for item in files:
                while not Path(item.path).is_relative_to(tree):
                    tree = tree.parent
            members = [(Path(item.path).relative_to(tree).as_posix(), Path(item.path)) for item in files]
            made = new

            async def keep_new_data(sent: SentPack) -> None:
                await self._record(new=made.model_copy(update={"extras": sent, "digest": digest}))

            await self._send_content(new.video, members, tree, "new", self._source, keep_new_data, digest)
        if turn_of(await self._current()).stage == TurnStage.WRITTEN:
            await self._repo.change_transcode_job(self._id, uploaded_at=datetime.now(UTC))

    async def _send_video(
        self, path: Path, size: int, label: str, source: Provenance, record: Record, tag: str
    ) -> SentPack:
        if await asyncio.to_thread(_size, path) != size:
            raise JobTrouble(Cloud115JobProblem.PACK_MISSING, f"要传的文件不在了或变过: {path}")
        picture: VideoSize | None = await probe_video_size(path)
        names = self._sender.video_names(source, self._row.cd, picture, fix=is_fix(Path(self._row.source).name))
        report = await asyncio.to_thread(media_report, path, path.name)
        media = [(MEDIA_NAME, f"{report}\n".encode())] if report is not None else []
        return await self._send_pack(
            DiscardPackKind.ARCHIVE, ((path.name, path), *media), None, size, label, names, source, record, tag
        )

    async def _send_content(
        self,
        video: SentPack,
        members: list[tuple[str, Path]],
        tree: Path,
        label: str,
        source: Provenance,
        record: Record,
        tag: str,
    ) -> SentPack | None:
        if not members:
            return None
        base = PurePosixPath(video.path).stem
        names = [f"{base}.data", *(f"{base}-{order}.data" for order in range(2, _MAX_SAME_NAME))]
        size = sum(path.stat().st_size for _, path in members)
        return await self._send_pack(
            DiscardPackKind.DATA, tuple(members), tree, size, label, names, source, record, tag
        )

    async def _send_pack(
        self,
        kind: DiscardPackKind,
        members: tuple[tuple[str, Path | bytes], ...],
        tree: Path | None,
        size: int,
        label: str,
        names: Sequence[str],
        source: Provenance,
        record: Record,
        tag: str,
    ) -> SentPack:
        ctx = self._ctx
        if size > ctx.space.limit:
            raise JobTrouble(Cloud115JobProblem.NO_SPACE, "临时空间不够: 可以在设置里换临时文件夹或调大上限")
        async with ctx.space.reserve(size):
            path = ctx.work / str(self._id) / f"{label}-{kind.value}-{tag[:8]}" / names[0]
            pack = await pack_once(path, kind, members, tree, self._job, ctx)
            assert pack.id is not None and pack.size is not None and pack.sha1 is not None
            film = await self._sender.film_folders(source)
            sent = await self._sender.send(
                Outgoing(path, pack.size, pack.sha1.upper(), self._row.cd),
                folders=(*film, source.folder),
                names=names,
                version=source.version,
            )
            await self._repo.record_discard_pack_upload(
                pack.id,
                written_at=pack.written_at,
                sha1=pack.sha1,
                size=pack.size,
                remote_id=sent.id,
                remote_path=sent.path,
                uploaded_at=datetime.now(UTC),
            )
            done = SentPack(id=sent.id, path=sent.path, size=pack.size, sha1=pack.sha1.upper())
            await record(done)  # 记下了才删本机的包, 删完才放开临时空间
            await asyncio.to_thread(shutil.rmtree, path.parent, ignore_errors=True)
        self.sent.append(JobFile(name=recorded_name(sent.path), size=pack.size, sha1=pack.sha1, cloud_path=sent.path))
        return done

    async def _on_cloud(self, pack: SentPack) -> bool:
        return await self._listed(pack.id, pack.size, pack.sha1)

    async def _listed(self, file_id: str, size: int, sha1: str | None) -> bool:
        """现列一次它所在的文件夹."""
        row = await self._repo.cloud115_file(file_id)
        return row is not None and await self._in_folder(row.parent_id, file_id, size, sha1)

    async def _in_folder(self, folder_id: str, file_id: str, size: int, sha1: str | None) -> bool:
        ctx = self._ctx
        async with ctx.connection.remote:
            entries = await list_all(ctx.connection.api, folder_id, ctx.hot.cloud115.page_size)
        return any(
            (entry.id, entry.size) == (file_id, size) and (sha1 is None or (entry.sha1 or "").upper() == sha1.upper())
            for entry in entries
        )

    async def _missing(self) -> list[str]:
        row = await self._current()
        turn = turn_of(row)
        missing: list[str] = []
        packs = (
            ("旧影片的包", turn.old.video if turn.old else None, True),
            ("旧刮削内容的包", turn.old.extras if turn.old else None, any(not f.video for f in turn.files)),
            ("新影片的包", turn.new.video if turn.new else None, True),
            ("新刮削内容的包", turn.new.extras if turn.new else None, False),
        )
        for label, pack, required in packs:
            if pack is None and required:
                missing.append(f"{label}没有记录")
            elif pack is not None and not await self._on_cloud(pack):
                missing.append(f"{label}在 115 上没找到或对不上")
        return [*missing, *await self._originals_missing(row)]

    async def _originals_missing(self, row: TranscodeJob) -> list[str]:
        """取回的原视频还在不在 115 上; 核对过的取回记录记进 ``turn.verified``."""
        fetched = await self._repo.cloud115_done_jobs(row.match_key, Cloud115JobKind.FETCH)
        records = [job for job in fetched if any(f.local_path == row.source for f in plan_of(job).files)]
        if not records and row.source_sha1:
            records = [job for job in fetched if any(f.sha1 == row.source_sha1 for f in plan_of(job).files)][:1]
        if not records:  # 只有为转码取回的文件夹里的原视频之后会删, 它必须核对得了
            apart = self._ctx.hot.transcode.source_folder
            unknown = bool(apart) and Path(row.source).is_relative_to(apart)
            return ["找不到取回记录, 核对不了 115 上的原视频"] if unknown else []
        for job in records:
            plan = plan_of(job)
            if plan.cloud_files:  # 云下载的: 不在索引里, 按取回时记下的现列
                for item in plan.cloud_files:
                    if not await self._in_folder(item.parent_id, item.id, item.size, item.sha1):
                        return ["115 上的原视频不在了"]
                continue
            if not plan.copies:
                return ["取回记录里没有 115 上的位置, 核对不了原视频"]
            copies = await chosen_copies(self._repo, self._ctx.hot.cloud115, row.match_key, plan.copies)
            if len(copies) < len(plan.copies):
                return ["115 上的原视频不在了"]
            for copy in copies:
                for file in copy.files:
                    if not await self._listed(file.id, file.size, file.sha1):
                        return ["115 上的原视频不在了"]
        verified = [job.id for job in records if job.id is not None]
        await self._record(verified=verified)
        return []


async def _intact(item: SavedFile) -> None:
    path = Path(item.path)
    if await asyncio.to_thread(_size, path) != item.size:
        raise JobTrouble(Cloud115JobProblem.PACK_MISSING, f"存下的旧文件不在了或变过: {path}")


async def pack_once(
    path: Path,
    kind: DiscardPackKind,
    members: tuple[tuple[str, Path | bytes], ...],
    tree: Path | None,
    job: Cloud115Job,
    ctx: JobContext,
) -> DiscardPack:
    """打包. 上次已经打好的直接用."""
    written = await ctx.repo.cloud115_registered_pack(str(path))
    if written is not None and await asyncio.to_thread(_size, path) == written.size:
        return written
    discard = ctx.hot.discard
    if discard.key_id_for(discard.password_for(kind)) is None:
        raise JobTrouble(
            Cloud115JobProblem.NO_PASSWORD, "还没设置压缩包的密码: 先在「设置 › 账号与密钥 › 压缩包密码」里填好默认密码"
        )
    await asyncio.to_thread(shutil.rmtree, path.parent, ignore_errors=True)
    task = PackJob(kind, path, members, job.number, job.variant, root=ctx.work.parent, tree=tree)
    try:
        async with ctx.disk:
            await pack_files(ctx.repo, discard, [task])
    except (RarError, OSError) as exc:
        if isinstance(exc, OSError) and local_fault(exc):
            raise
        raise JobTrouble(Cloud115JobProblem.BAD_ARCHIVE, f"{path.name}: {exc}") from exc
    written = await ctx.repo.cloud115_registered_pack(str(path))
    assert written is not None
    return written


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None
