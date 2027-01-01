"""重新打包一份原档: 下载 → 解压 → 检查 → 打包加密 → 上传到暂存文件夹 → 换掉旧文件.

每做完一步记进 ``cloud115_originals.step``, 中断后接着往下做; 本机的中间文件不在了就从头来.
旧文件在新包核对无误、钥匙导出过 (或用户确认不导出也删) 之后才删, 而且只进 115 回收站. 钥匙没导出又没确认的,
旧文件先留着、列进待确认清单, 这一份停在 ``PLACED``. 这一份的问题抛 ``OriginalTrouble`` 并记下, 旧文件不动;
登录失效、风控、连不上 (``Cloud115Error``) 不是这一份的问题, 原样抛给调用方.
"""

from __future__ import annotations

import asyncio
import errno
import shutil
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Protocol

import structlog

from ...config.manager import DiscardPackKind
from ...db.cloud115_models import (
    Cloud115OpKind,
    Cloud115OpReason,
    Cloud115OpStatus,
    Cloud115OriginalProblem,
    Cloud115OriginalStatus,
    Cloud115OriginalStep,
)
from ...db.repos.cloud115 import ROOT_ID, FileRow, child_path
from ...library.pack_io import MEDIA_NAME
from ...library.rar import RarError
from ...live_setting import live
from ...media.packs import PackJob, in_thread, pack_files
from ...parsing import frame_rate_label
from ..api import Rejected
from ..apply import Applier, StepRefused
from ..budget import space_needed
from ..parts import is_fix
from ..placing import PackOnCloud, index_row, staged_row
from ..plan import MoveStep
from ..rar_headers import RarHeaderError, read_rar
from ..restore import originals_only_in_archive
from ..scan import list_all
from ..staging import Staging
from .fetching import blamed, download_parts, has_size, open_parts
from .inspect import (
    MANIFEST_NAME,
    MD5_NAME,
    Findings,
    OriginalTrouble,
    check_duration,
    check_numbers,
    check_videos,
    check_written_names,
    findings,
    list_files,
    manifest,
    md5_listing,
    media_listing,
    read_file,
)
from .originals import Cloud115Packing, pack_name, resolution_label
from .records import contents_of, sources_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Generator, Sequence

    from ...config import DiscardConfig
    from ...db.cloud115_models import Cloud115Original
    from ...db.repository import Repository
    from ..api import Cloud115Api
    from ..budget import Share, SpaceBudget
    from ..classify import Classifier
    from ..rar_headers import HeaderReader
    from ..scope import Scope
    from ..transfer.courier import Courier
    from .inspect import DurationRule, Nominal
    from .records import PackedFile, SourceFile

logger = structlog.get_logger()

MAX_PACK_BYTES = 115 * 1024**3
"""115 收的单个文件的上限."""

ACCEPTABLE = (
    Cloud115OriginalProblem.NO_VIDEO,
    Cloud115OriginalProblem.DURATION_MISMATCH,
    Cloud115OriginalProblem.SAME_NAME,
    Cloud115OriginalProblem.ALREADY_PACKED,
)
"""用户看过以后可以照样做下去的问题. 其余的不解决就做不成."""


def batch_of(original_id: int) -> int:
    """这一份换包的操作记录的批次号: 负数, 和整理任务的批次 (任务 id) 分开; 一份一批, 可以单独撤销."""
    return -original_id


@dataclass(frozen=True, slots=True)
class RepackSetup:
    """一次运行里不变的设置."""

    scope: Scope
    classifier: Classifier
    video_extensions: Collection[str]
    duration: DurationRule
    page_size: int
    scan_id: int
    work: Path
    """本机临时文件夹."""
    copying: bool = False
    """复制归档方式: 换包时归档外的旧文件留着."""


class Intake(Protocol):
    """解开的原档打包以后不删, 留作别用 (``amane.transcode.intake``)."""

    async def full(self, work: Path, spare: int) -> bool: ...

    async def take(self, row: Cloud115Original, files: Path, work: Path) -> bool: ...


@contextmanager
def _tolerating(row: Cloud115Original) -> Generator[None]:
    """用户看过这个问题、让照样做的, 不再拦."""
    try:
        yield
    except OriginalTrouble as exc:
        if exc.problem.value not in row.accepted:
            raise
        logger.info("cloud115 original problem accepted", original=row.id, problem=exc.problem.value)


class Repacker:
    def __init__(
        self,
        repo: Repository,
        api: Cloud115Api,
        courier: Courier,
        setup: RepackSetup,
        *,
        budget: SpaceBudget,
        discard: Callable[[], DiscardConfig],
        film_folders: Callable[[Cloud115Original], Awaitable[tuple[str, ...]]],
        runtimes: Callable[[str], Awaitable[Nominal]],
        intake: Intake | None = None,
        remote: asyncio.Lock | None = None,
        read_headers: HeaderReader = read_rar,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """``film_folders``: 这一份的新包放进哪个文件夹, 从根目录逐级列出 (含版本文件夹). ``runtimes``: 番号的标称片长."""
        self._repo = repo
        self._api = api
        self._courier = courier
        self._setup = setup
        self._budget = budget
        self._discard = discard
        self._film_folders = film_folders
        self._runtimes = runtimes
        self._intake = intake
        self._read_headers = read_headers
        self._sleep = sleep
        self._disk = asyncio.Semaphore(live("cloud115.repack_parallel", 1))
        """解压、算校验值、打包默认一次只做一份: 同一块硬盘上并着做更慢."""
        self._remote = remote or asyncio.Lock()
        """列目录、建文件夹、移动、删除一次一份: 两份同时建同名文件夹会撞."""
        self._staging = Staging(api, courier, setup.scope, setup.page_size, remote=self._remote, sleep=sleep)

    async def process(self, original_id: int) -> Cloud115Original:
        """做完一份, 返回做完后的那一行 (换好了, 或记下了问题)."""
        row = await self._row(original_id)
        try:
            if row.step == Cloud115OriginalStep.UPLOADED and not await self._still_staged(row):
                placed = await self._placed_path(row)  # (fork) 移到位了、还没记下就被打断
                if placed is not None:
                    row = await self._repo.cloud115_change_original(
                        original_id, step=Cloud115OriginalStep.PLACED, path=placed
                    )
                else:
                    row = await self._repo.cloud115_change_original(
                        original_id, step=Cloud115OriginalStep.NEW, remote_id=None
                    )
            if row.step not in (Cloud115OriginalStep.UPLOADED, Cloud115OriginalStep.PLACED):
                row = await self._to_staging(row)
            row = await self._swap(row)
        except OriginalTrouble as trouble:
            row = await self._repo.cloud115_change_original(
                original_id,
                status=Cloud115OriginalStatus.PROBLEM,
                problem=trouble.problem,
                detail=trouble.detail or None,
            )
            logger.warning("cloud115 original has a problem", original=original_id, problem=trouble.problem.value)
        await self._clear(original_id)
        return row

    async def _row(self, original_id: int) -> Cloud115Original:
        row = await self._repo.cloud115_original(original_id)
        if row is None:
            raise LookupError(f"原版核实表里没有 {original_id}")
        return row

    # --- 本机 ---

    def _folder(self, original_id: int) -> Path:
        return self._setup.work / str(original_id)

    async def _clear(self, original_id: int) -> None:
        """删掉这一份在本机的中间文件. 打好没传的包也删, 它的登记标成已删除, 不再占着钥匙."""
        folder = self._folder(original_id)
        for path in await asyncio.to_thread(lambda: list((folder / "new").glob("*.rar"))):
            pack = await self._repo.cloud115_registered_pack(str(path))
            if pack is not None and pack.id is not None and pack.remote_id is None:
                await self._repo.retire_discard_packs([pack.id])
        await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)

    async def _to_staging(self, row: Cloud115Original) -> Cloud115Original:
        assert row.id is not None
        original_id = row.id
        if row.number is None:
            raise OriginalTrouble(Cloud115OriginalProblem.NO_NUMBER, "认不出番号")
        packing = Cloud115Packing(row.packing)
        if packing is Cloud115Packing.UNSUPPORTED:
            raise OriginalTrouble(Cloud115OriginalProblem.UNSUPPORTED, "解不开的压缩格式")
        with _tolerating(row):
            await self._check_not_packed(row, packing)
        pack = self._folder(row.id) / "new" / row.pack_name if row.pack_name else None
        ready = pack is not None and row.step == Cloud115OriginalStep.PACKED and await has_size(pack, row.pack_size)
        if row.status != Cloud115OriginalStatus.WORKING:
            row = await self._repo.cloud115_change_original(row.id, status=Cloud115OriginalStatus.WORKING)
        if ready:
            need = row.pack_size or 0
        else:
            size = max(row.size, await self._look_inside(row, packing))
            if size > MAX_PACK_BYTES:
                raise OriginalTrouble(Cloud115OriginalProblem.TOO_BIG, f"共 {_gb(size)}, 115 单个文件最多 115 GB")
            need = space_needed(size, unpacked=packing is Cloud115Packing.BARE)
        if need > self._budget.limit:
            raise OriginalTrouble(
                Cloud115OriginalProblem.TOO_BIG, f"要占 {_gb(need)} 临时空间, 最多能用 {_gb(self._budget.limit)}"
            )
        async with self._budget.reserve(need) as share:
            if ready:
                await self._leave(row)
            else:
                row = await self._pack(row, packing, share)
            assert row.pack_name is not None and row.id is not None
            row = await self._upload(row, self._folder(row.id) / "new" / row.pack_name)
            await self._clear(original_id)
            return row

    async def _check_not_packed(self, row: Cloud115Original, packing: Cloud115Packing) -> None:
        """没打包的视频, 同一个文件已经在新包里的不再下载打包. 删掉它由用户在整理清单里决定."""
        if packing is not Cloud115Packing.BARE:
            return
        pack_id = (await self._repo.cloud115_packed_copies([row.source_id])).get(row.source_id)
        pack = await self._repo.cloud115_file(pack_id) if pack_id is not None else None
        if pack is not None:
            raise OriginalTrouble(Cloud115OriginalProblem.ALREADY_PACKED, f"在 {pack.path} 里")

    async def _look_inside(self, row: Cloud115Original, packing: Cloud115Packing) -> int:
        """下载之前先读旧压缩包的头: 缺卷、光盘目录、番号不符这些不用下完就知道. 返回解开后的大小 (不全时偏小)."""
        if packing is not Cloud115Packing.RAR:
            return row.size
        sources = sources_of(row)
        total = 0
        names: list[str] = []
        for source in dict.fromkeys((sources[0], sources[-1])):

            async def read(start: int, length: int, source: SourceFile = source) -> bytes:
                return await self._courier.read(source, start, length)

            try:
                with blamed(Cloud115OriginalProblem.BAD_DOWNLOAD):
                    listing = await self._read_headers(read, source.size)
            except RarHeaderError as exc:
                raise OriginalTrouble(Cloud115OriginalProblem.BAD_ARCHIVE, f"{source.name}: {exc}") from None
            if source is sources[0] and listing.is_volume and not listing.first_volume:
                raise OriginalTrouble(Cloud115OriginalProblem.MISSING_VOLUME, "缺第一卷")
            if source is sources[-1] and listing.more_volumes:
                raise OriginalTrouble(Cloud115OriginalProblem.MISSING_VOLUME, f"缺第 {len(sources) + 1} 卷")
            names += [item.name for item in listing.items if not item.is_dir]
            total += sum(item.size for item in listing.items if not item.is_dir and not item.from_previous)
        self._check_numbers(row, names)
        return total

    def _check_numbers(self, row: Cloud115Original, names: Sequence[str]) -> None:
        # 用户亲手填过番号的听用户的: 填了还拦, 就永远过不去.
        if row.number is not None and not row.number_picked:
            check_numbers(names, row.number, self._setup.video_extensions)

    async def _pack(self, row: Cloud115Original, packing: Cloud115Packing, share: Share) -> Cloud115Original:
        assert row.id is not None and row.number is not None
        folder = self._folder(row.id)
        files = folder / "files"
        if not await asyncio.to_thread(files.is_dir):  # 整个解完才改成这个名字
            await self._fetch(row, packing, folder)
        async with self._disk:
            await asyncio.to_thread(shutil.rmtree, folder / "old", ignore_errors=True)
            row = await self._repo.cloud115_change_original(row.id, step=Cloud115OriginalStep.UNPACKED)
            stop = threading.Event()
            paths = await in_thread(stop, list_files, files)
            unpacked = await asyncio.to_thread(lambda: sum(path.stat().st_size for path in paths))
            share.shrink(space_needed(unpacked, unpacked=True))
            extensions = self._setup.video_extensions
            contents = [await in_thread(stop, read_file, path, files, extensions, stop) for path in paths]
            found = findings(contents, extensions)
            self._check_numbers(row, [item.path for item in contents])
            with _tolerating(row):
                check_videos(found)
            compared = await self._check_duration(row, found)
            row = await self._note_findings(row, found, compared=compared)
            row = await self._write_pack(row, files, paths, contents)
        await self._leave(row)
        share.shrink(row.pack_size or 0)
        return row

    async def _leave(self, row: Cloud115Original) -> None:
        """包打好了, 解开的留给转码或删掉."""
        assert row.id is not None
        files = self._folder(row.id) / "files"
        if not await asyncio.to_thread(files.is_dir):
            return
        if self._intake is None or not await self._intake.take(row, files, self._setup.work):
            await asyncio.to_thread(shutil.rmtree, files, ignore_errors=True)

    async def _fetch(self, row: Cloud115Original, packing: Cloud115Packing, folder: Path) -> None:
        """旧文件下载到 ``old``, 解开放进 ``files``; 没打包的直接放进 ``files``."""
        assert row.id is not None
        part = folder / "files.part"
        await asyncio.to_thread(shutil.rmtree, part, ignore_errors=True)
        old = folder / "old"
        targets = await download_parts(self._courier, sources_of(row), packing, old, sleep=self._sleep)
        await self._repo.cloud115_change_original(row.id, step=Cloud115OriginalStep.DOWNLOADED)
        if packing is Cloud115Packing.BARE:
            await asyncio.to_thread(check_written_names, old)
            await asyncio.to_thread(old.replace, folder / "files")
            return
        async with self._disk:
            await asyncio.to_thread(part.mkdir)
            await open_parts(packing, targets[0], part, config=self._discard(), read_headers=self._read_headers)
            await asyncio.to_thread(check_written_names, part)
            await asyncio.to_thread(part.replace, folder / "files")

    async def _check_duration(self, row: Cloud115Original, found: Findings) -> bool:
        assert row.number is not None
        if row.cd is not None and row.cd < 0:  # 特典本来就比正片短
            return False
        nominal = await self._runtimes(row.number)
        siblings = await self._repo.cloud115_original_siblings(row) if row.cd else []
        siblings = [item for item in siblings if (item.cd or 0) > 0]
        compared = False
        with _tolerating(row):
            compared = check_duration(found, nominal, [item.duration_s for item in siblings], self._setup.duration)
        if compared:  # 各集是加在一起比的
            for item in siblings:
                if item.id is not None and not item.duration_checked:
                    await self._repo.cloud115_change_original(item.id, duration_checked=True)
        return compared

    async def _note_findings(self, row: Cloud115Original, found: Findings, *, compared: bool) -> Cloud115Original:
        assert row.id is not None
        main, seconds = found.main, found.total_seconds
        return await self._repo.cloud115_change_original(
            row.id,
            contents=[item.model_dump(mode="json") for item in found.contents],
            duration_s=round(seconds) if seconds is not None else None,
            duration_checked=compared,
            width=main.width if main is not None else None,
            height=main.height if main is not None else None,
            frame_rate=main.frame_rate if main is not None else None,
            codec=main.codec if main is not None else None,
        )

    async def _write_pack(
        self, row: Cloud115Original, files: Path, paths: Sequence[Path], contents: Sequence[PackedFile]
    ) -> Cloud115Original:
        assert row.id is not None and row.number is not None
        new = files.parent / "new"
        name = await self._claim_name(row, contents)
        media = await asyncio.to_thread(media_listing, paths, contents, self._setup.video_extensions)
        members = [
            *((item.path, path) for item, path in zip(contents, paths, strict=True)),
            (MANIFEST_NAME, manifest(row.number, row.version_folder, sources_of(row), contents)),
            (MD5_NAME, md5_listing(contents)),
            (MEDIA_NAME, media),
        ]
        await asyncio.to_thread(shutil.rmtree, new, ignore_errors=True)
        job = PackJob(
            DiscardPackKind.ARCHIVE, new / name, tuple(members), row.number, root=self._setup.work, tree=files
        )
        try:
            [packed] = await pack_files(self._repo, self._discard(), [job])
        except (RarError, OSError) as exc:
            if isinstance(exc, PermissionError) or (
                isinstance(exc, OSError) and exc.errno == errno.ENOSPC
            ):  # (fork) 磁盘满、文件被占用: 不记在这一份头上
                raise
            raise OriginalTrouble(Cloud115OriginalProblem.PACK_FAILED, str(exc)) from exc
        if packed.key_id is None or packed.file.size is None or packed.file.sha1 is None:
            raise OriginalTrouble(Cloud115OriginalProblem.PACK_FAILED, "新包没有加密, 或算不出校验值")
        if packed.file.size > MAX_PACK_BYTES:
            raise OriginalTrouble(Cloud115OriginalProblem.TOO_BIG, f"新包 {_gb(packed.file.size)}, 115 最多收 115 GB")
        return await self._repo.cloud115_change_original(
            row.id,
            step=Cloud115OriginalStep.PACKED,
            pack_size=packed.file.size,
            pack_sha1=packed.file.sha1.upper(),
            key_id=packed.key_id,
        )

    async def _claim_name(self, row: Cloud115Original, contents: Sequence[PackedFile]) -> str:
        """给新包定名并占住. 撞上另一份时算问题, 用户说两份都留的在后面加序号."""
        assert row.id is not None and row.number is not None
        size = resolution_label(row.width, row.height) if row.width and row.height else None
        picture = (size, frame_rate_label(row.frame_rate))
        both = Cloud115OriginalProblem.SAME_NAME.value in row.accepted
        for order in range(1, 100):
            folder = row.version_folder if order == 1 else f"{row.version_folder}-{order}"
            try:
                name = pack_name(row.number, row.cd, folder, picture, fix=is_fix(str(row.sources[0]["name"])))
            except ValueError as exc:
                raise OriginalTrouble(Cloud115OriginalProblem.PACK_FAILED, str(exc)) from None
            taken = await self._repo.cloud115_claim_pack_name(row.id, name)
            if taken is None:
                return name
            if not both:
                same = {item.sha1 for item in contents_of(taken)} == {item.sha1 for item in contents}
                what = "内容完全相同" if same else "内容不同"
                raise OriginalTrouble(Cloud115OriginalProblem.SAME_NAME, f"和 {taken.path} 同名, {what}")
        raise OriginalTrouble(Cloud115OriginalProblem.SAME_NAME, "同名的太多")

    # --- 115 ---

    async def _still_staged(self, row: Cloud115Original) -> bool:
        """上次传好的新包还在不在: 暂存文件夹里的可能被用户清掉过."""
        entry = await self._staging.entry(row.remote_id or "")
        return entry is not None and (entry.id, entry.size, entry.sha1) == (row.remote_id, row.pack_size, row.pack_sha1)

    async def _placed_path(self, row: Cloud115Original) -> str | None:
        """(fork) 不在暂存里的新包是不是已经移到位了: 是的话返回它现在的路径. 只读.

        看两处: 这一份的移动记录 (``cloud115_ops``) 写的目标文件夹, 与现在算出来的影片文件夹 (影片资料变了两者会不同).
        按文件 id、名字、大小与 SHA-1 都对上才算.
        """
        assert row.id is not None and row.pack_name is not None
        async with self._remote:
            places: dict[str, str] = {
                op.parent_after: op.path_after
                for op in await self._repo.cloud115_ops(batch_of(row.id))
                if op.kind == Cloud115OpKind.MOVE
                and op.file_id == row.remote_id
                and op.status != Cloud115OpStatus.UNDONE
                and op.parent_after is not None
                and op.path_after is not None
            }
            folder_id, path = ROOT_ID, "/"
            for name in await self._film_folders(row):
                entries = await list_all(self._api, folder_id, self._setup.page_size)
                found = next((e for e in entries if e.is_dir and e.name == name), None)
                if found is None:
                    break
                folder_id, path = found.id, child_path(path, name)
            else:
                places.setdefault(folder_id, child_path(path, row.pack_name))
            wanted = (row.remote_id, row.pack_name, row.pack_size, row.pack_sha1)
            for dir_id, placed in places.items():
                try:
                    entries = await list_all(self._api, dir_id, self._setup.page_size)
                except Rejected:  # 那个文件夹已经不在了
                    continue
                if any((e.id, e.name, e.size, e.sha1) == wanted for e in entries):
                    return placed
        return None

    async def _upload(self, row: Cloud115Original, pack: Path) -> Cloud115Original:
        """传到暂存文件夹并核对大小与 SHA-1. 上次已经传完的不再传."""
        assert row.id is not None and row.pack_sha1 is not None and row.pack_size is not None
        ops = await self._repo.cloud115_ops(batch_of(row.id))
        renamed = {op.file_id for op in ops if op.kind == Cloud115OpKind.RENAME}
        with blamed(Cloud115OriginalProblem.BAD_UPLOAD):
            entry = await self._staging.put(
                pack, pack.name, owner=f"r{row.id}", size=row.pack_size, sha1=row.pack_sha1, ours=renamed
            )
        now = datetime.now(UTC)
        await self._note_upload(pack, entry.id, f"{self._setup.scope.staging}/{entry.name}", row, now)
        return await self._repo.cloud115_change_original(
            row.id, step=Cloud115OriginalStep.UPLOADED, remote_id=entry.id, uploaded_at=now
        )

    async def _note_upload(
        self, pack: Path, remote_id: str, remote_path: str, row: Cloud115Original, at: datetime
    ) -> None:
        """在包的登记里填上它在 115 上的位置."""
        registered = await self._repo.cloud115_registered_pack(str(pack))
        if registered is None or registered.id is None or row.pack_sha1 is None or row.pack_size is None:
            logger.warning("cloud115 pack is not registered", original=row.id)
            return
        await self._repo.record_discard_pack_upload(
            registered.id,
            written_at=registered.written_at,
            sha1=row.pack_sha1,
            size=row.pack_size,
            remote_id=remote_id,
            remote_path=remote_path,
            uploaded_at=at,
        )

    async def _swap(self, row: Cloud115Original) -> Cloud115Original:
        """新包移到影片的文件夹, 再把旧文件删到回收站."""
        assert row.id is not None and row.number is not None and row.pack_name is not None
        original_id, name = row.id, row.pack_name
        assert row.remote_id is not None
        if row.step == Cloud115OriginalStep.PLACED and await self._repo.cloud115_swap_undone(
            original_id, row.remote_id
        ):
            raise OriginalTrouble(Cloud115OriginalProblem.CHANGED, "换包撤销过, 旧文件不删")
        async with self._remote:
            old = await self._old_files(row)
            stays: set[str] = set()
            if self._setup.copying:  # 归档外的留着; 原件只在归档里的那一份也留着
                only_copy = await originals_only_in_archive(self._repo, self._setup.scope)
                stays = {item.id for item in old if not self._setup.scope.archived(item.path) or item.id in only_copy}
            old = [item for item in old if item.id not in stays]
            applier = Applier(
                self._api,
                self._repo,
                self._setup.classifier,
                batch=batch_of(original_id),
                scan_id=self._setup.scan_id,
                scope=self._setup.scope,
                step_limit=None,
                page_size=self._setup.page_size,
                read_only=lambda path: self._setup.copying and not self._setup.scope.archived(path),
            )
            try:
                with blamed(Cloud115OriginalProblem.CHANGED):
                    if row.step == Cloud115OriginalStep.UPLOADED:
                        folders = await self._film_folders(row)
                        staged = await self._staging.listed(row.remote_id or "")
                        fresh = staged_row(
                            self._on_cloud(row),
                            await self._staging.folder_id(),
                            self._setup.scope.staging,
                            staged.name if staged is not None else None,
                        )
                        step = MoveStep(Cloud115OpReason.REPACK, fresh, row.number, folders, row.pack_name)
                        parent_id = await applier.place(step, old)
                        row = await self._repo.cloud115_change_original(
                            row.id, step=Cloud115OriginalStep.PLACED, path=step.target_path
                        )
                    else:  # 等钥匙的可能放了很久, 其间整理挪过它: 以索引为准
                        placed = await self._repo.cloud115_file(row.remote_id or "")
                        if placed is not None and placed.path != row.path:
                            row = await self._repo.cloud115_change_original(original_id, path=placed.path)
                        parent_id = await applier.folder(PurePosixPath(row.path).parts[1:-1])
                    deleted = await applier.retire(old, Cloud115OpReason.REPACK, pack=self._placed_row(row, parent_id))
            except StepRefused as exc:
                raise OriginalTrouble(Cloud115OriginalProblem.CHANGED, str(exc)) from None
        assert row.remote_id is not None
        pack = self._folder(original_id) / "new" / name
        await self._note_upload(pack, row.remote_id, row.path, row, row.uploaded_at or datetime.now(UTC))
        if not deleted:
            stays |= {item.id for item in old}
            logger.info("cloud115 old files kept until the key is exported", original=original_id)
        return await self._repo.cloud115_swap_original(
            original_id,
            index_row(self._setup.classifier, self._on_cloud(row), row.path, parent_id, self._setup.scan_id),
            status=Cloud115OriginalStatus.VERIFIED if self._playable(row) else Cloud115OriginalStatus.PACKED,
            stays=stays,
            step=Cloud115OriginalStep.SWAPPED if deleted else Cloud115OriginalStep.PLACED,
            detail=None if deleted else "解密钥匙还没导出, 旧文件留着没删",
        )

    def _placed_row(self, row: Cloud115Original, parent_id: str) -> FileRow:
        """已经移到位的新包: 删旧文件前要现查它还在、没变."""
        staged = staged_row(self._on_cloud(row), parent_id, "")
        return replace(staged, name=PurePosixPath(row.path).name, path=row.path)

    def _playable(self, row: Cloud115Original) -> bool:
        """用户让跳过「没有视频、打不开」的, 换好了也不算核实."""
        try:
            check_videos(findings(contents_of(row), self._setup.video_extensions))
        except OriginalTrouble:
            return False
        return True

    async def _old_files(self, row: Cloud115Original) -> list[FileRow]:
        """旧文件现在的位置: 挑出来以后可能归档过."""
        found = []
        for source in sources_of(row):
            current = await self._repo.cloud115_file(source.id)
            if current is not None:
                if (current.size, current.sha1) != (source.size, source.sha1):
                    raise OriginalTrouble(Cloud115OriginalProblem.CHANGED, f"{source.name} 的大小或内容变了")
                found.append(current)
            elif row.step != Cloud115OriginalStep.PLACED:  # 换到一半时, 不在的是已经删掉的
                raise OriginalTrouble(Cloud115OriginalProblem.CHANGED, f"{source.name} 已经不在 115 上")
        return found

    def _on_cloud(self, row: Cloud115Original) -> PackOnCloud:
        assert row.remote_id is not None and row.pack_name is not None and row.number is not None
        return PackOnCloud(
            row.remote_id, row.pack_name, row.pack_size or 0, row.pack_sha1, row.uploaded_at, row.number, row.cd
        )


def _gb(size: int) -> str:
    return f"{size / 1024**3:.1f} GB"
