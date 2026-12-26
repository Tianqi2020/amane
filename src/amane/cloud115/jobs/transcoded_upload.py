"""转码成品上传: 换进片库以后, 一部片的新文件打包加密, 传到 115 上它的番号文件夹, 归在来源的转码版 (``versions.TRANSCODED_LABEL``) 下.

取的是输出文件夹里的那一份, 不从 NAS 上读. 原档和 115 上旧的转码版都不动.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ...config.manager import DiscardPackKind
from ...db.cloud115_models import Cloud115JobProblem
from ...library.pack_io import MEDIA_NAME
from ...library.pack_locate import recorded_name
from ...library.rar import RarError
from ...media.packs import PackJob, pack_files
from ...media.video_probe import media_report, probe_video_size
from ..budget import space_needed
from ..parts import is_fix
from ..repack.inspect import DurationRule
from ..versions import Versions
from .records import JobFile, JobTrouble, ensure_free, plan_of
from .sending import Outgoing, Sender
from .source import provenance

if TYPE_CHECKING:
    from collections.abc import Collection

    from ...db.cloud115_models import Cloud115Job
    from ...db.models import DiscardPack
    from ...db.repository import Repository
    from ...db.transcode_models import TranscodeJob
    from ...parsing import VideoSize
    from .records import JobContext
    from .source import Provenance

logger = structlog.get_logger()

_GB = 1024**3


async def upload_transcoded(job: Cloud115Job, ctx: JobContext) -> None:
    assert job.id is not None
    sender = Sender(job, ctx)
    rows = [row for row in await ctx.repo.transcodes_unsent(job.match_key) if row.variant == job.variant]
    files = plan_of(job).files
    total = sum(row.output_size or 0 for row in rows) + sum(item.size for item in files)
    await ctx.repo.cloud115_change_job(job.id, size=total)
    for row in rows:
        await ensure_free(ctx.repo, job.number, [row.output or ""])
        files.append(await _send(row, job, ctx, sender))
        plan = plan_of(job).model_copy(update={"files": files})
        await ctx.repo.cloud115_change_job(job.id, plan=plan.model_dump(mode="json"))


async def _send(row: TranscodeJob, job: Cloud115Job, ctx: JobContext, sender: Sender) -> JobFile:
    assert row.id is not None and row.output is not None
    output, size = Path(row.output), row.output_size or 0
    if await asyncio.to_thread(_size, output) != size:
        raise JobTrouble(Cloud115JobProblem.PACK_MISSING, f"转好的文件不在了或变过: {output}")
    picture = await probe_video_size(output)
    source = await _source(row, job, ctx, picture)
    names = sender.video_names(source, row.cd, picture, fix=is_fix(Path(row.source).name))
    need = space_needed(size, unpacked=True) - size  # 原文件在输出文件夹里, 临时文件夹只放包
    if need > ctx.space.limit:
        raise JobTrouble(
            Cloud115JobProblem.NO_SPACE,
            f"要占 {need / _GB:.0f} GB 临时空间, 最多能用 {ctx.space.limit / _GB:.0f} GB: 可以在设置里换临时文件夹或调大上限",
        )
    async with ctx.space.reserve(need):
        path = ctx.work / str(row.id) / names[0]
        pack = await _pack(output, path, job, ctx)
        assert pack.id is not None and pack.size is not None and pack.sha1 is not None
        film = await sender.film_folders(source)
        sent = await sender.send(
            Outgoing(path, pack.size, pack.sha1.upper(), row.cd),
            folders=(*film, source.folder),
            names=names,
            version=source.version,
        )
        now = datetime.now(UTC)
        await ctx.repo.record_discard_pack_upload(
            pack.id,
            written_at=pack.written_at,
            sha1=pack.sha1,
            size=pack.size,
            remote_id=sent.id,
            remote_path=sent.path,
            uploaded_at=now,
        )
        await ctx.repo.change_transcode_job(row.id, uploaded_at=now)
        await asyncio.to_thread(shutil.rmtree, path.parent, ignore_errors=True)
    logger.info("transcoded film uploaded", transcode=row.id)
    return JobFile(name=recorded_name(sent.path), size=pack.size, sha1=pack.sha1, cloud_path=sent.path)


async def _source(row: TranscodeJob, job: Cloud115Job, ctx: JobContext, picture: VideoSize | None) -> Provenance:
    async def sums() -> Collection[str]:
        return {row.output_sha1 or ""}

    video = ctx.hot.video_info
    return await provenance(
        ctx.repo,
        Versions.from_config(ctx.hot.cloud115),
        job.match_key,
        sums=sums,
        seconds=picture.duration if picture is not None else None,
        rule=DurationRule(video.duration_tolerance_percent, video.duration_tolerance_minutes),
    )


async def _pack(output: Path, path: Path, job: Cloud115Job, ctx: JobContext) -> DiscardPack:
    """打包. 上次已经打好的直接用."""
    written = await ctx.repo.cloud115_registered_pack(str(path))
    if written is not None and await asyncio.to_thread(_size, path) == written.size:
        return written
    discard = ctx.hot.discard
    if discard.key_id_for(discard.password_for(DiscardPackKind.ARCHIVE)) is None:
        raise JobTrouble(
            Cloud115JobProblem.NO_PASSWORD, "还没设置压缩包的密码: 先在「设置 › 账号与密钥 › 压缩包密码」里填好默认密码"
        )
    report = await asyncio.to_thread(media_report, output, output.name)
    media = [(MEDIA_NAME, f"{report}\n".encode())] if report is not None else []
    await asyncio.to_thread(shutil.rmtree, path.parent, ignore_errors=True)
    task = PackJob(
        DiscardPackKind.ARCHIVE, path, ((output.name, output), *media), job.number, job.variant, root=ctx.work.parent
    )
    try:
        async with ctx.disk:
            await pack_files(ctx.repo, discard, [task])
    except (RarError, OSError) as exc:
        raise JobTrouble(Cloud115JobProblem.BAD_ARCHIVE, f"{output.name}: {exc}") from exc
    written = await ctx.repo.cloud115_registered_pack(str(path))
    assert written is not None
    return written


async def drop_unsent_packs(repo: Repository, folder: Path) -> None:
    """``folder`` 里打好没传的包不再要了: 登记标成已退役, 不再占着钥匙. 文件由调用方删."""
    for path in await asyncio.to_thread(lambda: list(folder.rglob("*.rar"))):
        pack = await repo.cloud115_registered_pack(str(path))
        if pack is not None and pack.id is not None and pack.remote_id is None:
            await repo.retire_discard_packs([pack.id])


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None
