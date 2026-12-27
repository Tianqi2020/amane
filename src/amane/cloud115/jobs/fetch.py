"""取回: 把用户挑的那一份从 115 下载到本机, 解开, 放进设置里的文件夹 (``cloud115.fetch_folder``).

- 先下到临时文件夹, 全部解开、核对过才一次放过去, 片库不会看到半截文件.
- 我们自己打的包用登记的钥匙开, 按包里的 ``SHA1SUMS`` 核对; 别人打的压缩包逐个试设置里用过的密码.
- 115 上的那一份不动. 取回的文件的 SHA-1 与来源记进 ``plan``, 以后弃置上传时靠它认出来源 (``source.py``).
"""

from __future__ import annotations

import asyncio
import shutil
import threading
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from ...db.cloud115_models import Cloud115JobProblem, Cloud115OriginalProblem, Cloud115OriginalStatus
from ...library.rar import RarError
from ...media.packs import in_thread, unpack
from ...transcode.folders import BadFolder, outside_libraries
from ..budget import space_needed
from ..cloud_download.links import post_passwords
from ..repack.fetching import download_parts, open_parts
from ..repack.inspect import OriginalTrouble, check_numbers
from ..repack.originals import Cloud115Packing
from ..rules import ensure_current_rules
from ..versions import Versions
from .copies import chosen_copies, cloud_copies
from .local import Placed, all_there, check_room, film_files, film_folder, place, targets_of
from .records import JobFile, JobTrouble, JobWaits, ensure_free, plan_of

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ...db.cloud115_models import Cloud115Job
    from ..classify import Classifier
    from .copies import CloudCopy
    from .records import CloudFile, JobContext, JobPlan

_GB = 1024**3
_REPACKING_AGAIN_MIN = 10
_PROBLEMS = {
    Cloud115OriginalProblem.BAD_DOWNLOAD: Cloud115JobProblem.GONE,
    Cloud115OriginalProblem.WRONG_PASSWORD: Cloud115JobProblem.WRONG_PASSWORD,
    Cloud115OriginalProblem.NUMBER_MISMATCH: Cloud115JobProblem.NUMBER_MISMATCH,
}
"""没列出的都是压缩包本身的问题."""


def job_trouble(trouble: OriginalTrouble) -> JobTrouble:
    return JobTrouble(_PROBLEMS.get(trouble.problem, Cloud115JobProblem.BAD_ARCHIVE), trouble.detail)


async def fetch_copies(job: Cloud115Job, ctx: JobContext) -> None:
    try:
        await _fetch(job, ctx)
    except OriginalTrouble as trouble:
        raise job_trouble(trouble) from None


async def fetch_root(ctx: JobContext) -> Path:
    """设置里放取回影片的文件夹."""
    chosen = ctx.hot.cloud115.fetch_folder
    if not chosen:
        raise JobTrouble(
            Cloud115JobProblem.NO_FOLDER,
            "还没设置取回的影片放在哪: 先在「设置 › 115 网盘 › 取回与云下载」里选一个文件夹",
        )
    root = Path(chosen)
    if not root.is_absolute() or not await asyncio.to_thread(root.is_dir):
        raise JobTrouble(Cloud115JobProblem.NO_FOLDER, f"放取回影片的文件夹不存在: {chosen}")
    return root


async def source_root(ctx: JobContext) -> Path:
    """设置里放为转码取回的原视频的文件夹, 必须在媒体库外面."""
    try:
        return await outside_libraries(ctx.repo, ctx.hot.transcode.source_folder, "放为转码取回的原视频")
    except BadFolder as exc:
        raise JobTrouble(Cloud115JobProblem.NO_FOLDER, str(exc)) from None


async def _fetch(job: Cloud115Job, ctx: JobContext) -> None:
    assert job.id is not None
    await ensure_free(ctx.repo, job.number)
    apart = plan_of(job).transcode and bool(ctx.hot.transcode.source_folder)
    root = await source_root(ctx) if apart else await fetch_root(ctx)
    if placed := plan_of(job).files:
        if await asyncio.to_thread(all_there, placed):  # 上次放完了, 没来得及记完成
            return
        # (fork) 来源都还在就只补放剩下的, 不重新下
        if rest := await asyncio.to_thread(_left, plan_of(job), root, ctx.work, ctx.classifier):
            await _place(ctx, *rest)
            return
        await asyncio.to_thread(shutil.rmtree, ctx.work, ignore_errors=True)  # 只放了一部分: 剩下的不全, 重新下
    copies = await _choose(job, ctx)
    size = sum(copy.size for copy in copies)
    await ctx.repo.cloud115_change_job(job.id, size=size)
    need = space_needed(size, unpacked=all(copy.packing is Cloud115Packing.BARE for copy in copies))
    if need > ctx.space.limit:
        raise JobTrouble(
            Cloud115JobProblem.NO_SPACE,
            f"要占 {need / _GB:.0f} GB 临时空间, 最多能用 {ctx.space.limit / _GB:.0f} GB: 可以在设置里换临时文件夹或调大上限",
        )
    await asyncio.to_thread(check_room, root, ctx.work, size)
    async with ctx.space.reserve(need, first=True):
        files: list[Placed] = []
        generations: list[int] = []
        """与 ``files`` 同序: 各自那一份包名里的版本号."""
        for index, copy in enumerate(copies, start=1):
            found = await _get(job, ctx, copy, ctx.work / str(index))
            files += found
            generations += [copy.generation] * len(found)
        origin = copies[0].origin
        versions = Versions.from_config(ctx.hot.cloud115)
        place_name = versions.source_folder(origin, job.number) if origin else ""
        targets = targets_of(files, film_folder(root, job.number, job.variant, place_name if apart else ""))
        await _note(job, ctx, copies, files, targets, generations, place_name)  # 放完再记的话, 中间断了就不知道放过哪些
        await ensure_free(ctx.repo, job.number)
        await _place(ctx, files, targets)


async def _place(ctx: JobContext, files: Sequence[Placed], targets: Sequence[Path]) -> None:
    cancel = threading.Event()
    async with ctx.disk:
        await in_thread(cancel, place, files, targets, cancel=cancel)


def _left(plan: JobPlan, root: Path, work: Path, classifier: Classifier) -> tuple[list[Placed], list[Path]] | None:
    """(fork) (同步) 上次放到一半: 每个文件不是已经在目标位置, 就是来源还在临时文件夹里时, 返回要放的; 否则空.

    目标位置上的内容由 ``place`` 核对, 不一样的不覆盖.
    """
    if len(plan.staged) != len(plan.files):
        return None
    files: list[Placed] = []
    targets: list[Path] = []
    for item, staged in zip(plan.files, plan.staged, strict=True):
        source, target = Path(staged), Path(item.local_path or "")
        if not (target.is_relative_to(root) and source.is_relative_to(work)):
            return None
        if not target.exists() and not (source.is_file() and source.stat().st_size == item.size):
            return None
        category = classifier.classify(target.name, item.size, is_dir=False)
        files.append(Placed(source, PurePosixPath(target.name), category, item.size, item.sha1 or ""))
        targets.append(target)
    return files, targets


async def _note(
    job: Cloud115Job,
    ctx: JobContext,
    copies: Sequence[CloudCopy],
    files: Sequence[Placed],
    targets: Sequence[Path],
    generations: Sequence[int],
    folder: str,
) -> None:
    assert job.id is not None
    first = copies[0]
    plan = plan_of(job).model_copy(
        update={
            "files": [
                JobFile(name=target.name, size=item.size, sha1=item.sha1, local_path=str(target), generation=generation)
                for item, target, generation in zip(files, targets, generations, strict=True)
            ],
            "staged": [str(item.source) for item in files],  # (fork)
            "folder": folder,
            "version": first.version.name if first.version is not None else None,
            "transcoded": first.transcoded,
            "generation": first.generation,
            "verified": all(copy.verified for copy in copies),
        }
    )
    await ctx.repo.cloud115_change_job(job.id, plan=plan.model_dump(mode="json"))


async def _choose(job: Cloud115Job, ctx: JobContext) -> list[CloudCopy]:
    if cloud_files := plan_of(job).cloud_files:
        return _complete(cloud_copies(ctx.classifier, _apart(cloud_files)))
    wanted = plan_of(job).copies
    await ensure_current_rules(ctx.repo, ctx.hot.cloud115)
    copies = await chosen_copies(ctx.repo, ctx.hot.cloud115, job.match_key, wanted)
    if len(copies) < len(wanted) or not copies:
        raise JobTrouble(Cloud115JobProblem.GONE, "115 的索引里找不到这一份了: 重新盘点后再挑")
    for copy in _complete(copies):
        if copy.original is not None and copy.original.status == Cloud115OriginalStatus.WORKING:
            raise JobWaits(Cloud115JobProblem.BUSY, "后台正在重新打包这一份", minutes=_REPACKING_AGAIN_MIN)
    return copies


def _apart(files: Sequence[CloudFile]) -> list[CloudFile]:
    """要下载到同一个文件夹: 内容相同的重名文件只要一份, 内容不同的重名分不清要哪个."""
    names: dict[str, CloudFile] = {}
    for item in files:
        same = names.setdefault(item.name.casefold(), item)
        if same is not item and (same.sha1, same.size) != (item.sha1, item.size):
            raise JobTrouble(Cloud115JobProblem.TARGET_TAKEN, f"云下载的文件夹里有几个不同的「{item.name}」")
    return list(names.values())


def _complete(copies: list[CloudCopy]) -> list[CloudCopy]:
    for copy in copies:
        if copy.missing:
            raise JobTrouble(
                Cloud115JobProblem.BAD_ARCHIVE, f"分卷不全: 第 {'、'.join(map(str, copy.missing))} 卷缺失或重复"
            )
    return copies


async def _get(job: Cloud115Job, ctx: JobContext, copy: CloudCopy, folder: Path) -> list[Placed]:
    """下载、解开一份, 返回要放的文件. 上次已经解开的直接用."""
    files = folder / "files"
    if not await asyncio.to_thread(files.is_dir):
        await _unpack(job, ctx, copy, folder, files)
    cancel = threading.Event()
    async with ctx.disk:
        found = await in_thread(cancel, film_files, files, job.number, copy.cd, ctx.classifier, cancel=cancel)
    names = [str(path.relative_to(files)) for path in (item.source for item in found)]
    await ensure_free(ctx.repo, job.number, names)
    cloud = plan_of(job).cloud
    if not (copy.files[0].manual_number or (cloud is not None and cloud.accepted)):  # 用户定过番号的听用户的
        check_numbers(names, job.number, ctx.classifier.video_extensions)
    return found


async def _unpack(job: Cloud115Job, ctx: JobContext, copy: CloudCopy, folder: Path, files: Path) -> None:
    old, part = folder / "old", folder / "files.part"
    downloaded = await download_parts(ctx.courier, copy.files, copy.packing, old, sleep=ctx.sleep)
    if copy.packing is Cloud115Packing.BARE:
        await asyncio.to_thread(old.replace, files)
        return
    await asyncio.to_thread(shutil.rmtree, part, ignore_errors=True)
    async with ctx.disk:
        await asyncio.to_thread(part.mkdir)
        if copy.key is None:
            cloud = plan_of(job).cloud
            await open_parts(
                copy.packing,
                downloaded[0],
                part,
                config=ctx.hot.discard,
                read_headers=ctx.read_headers,
                passwords=await post_passwords(ctx.repo, job.number, cloud.resource_id)
                if cloud is not None and cloud.resource_id is not None
                else (),
            )
        else:
            try:
                await unpack(
                    ctx.hot.discard,
                    downloaded[0],
                    part,
                    key_id=copy.key.key_id,
                    password_id=copy.key.password_id,
                    require_sums=True,
                )
            except RarError as exc:
                raise JobTrouble(Cloud115JobProblem.BAD_ARCHIVE, f"{copy.files[0].name}: {exc}") from exc
        await asyncio.to_thread(part.replace, files)
    await asyncio.to_thread(shutil.rmtree, old, ignore_errors=True)
