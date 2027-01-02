"""(fork) 启动时按意图记录 (``library/op_intents.py``) 收尾或退回上次被强杀的手动写盘操作.

原则: 不丢文件. 库里已经写成的就把盘上的收尾做完; 没写成的退回原状; 拿不准 (盘读不到、压缩包不在) 时什么都不动, 记录留着,
下次启动再看, 同时告警. 从盘上去掉的东西只有两类: 本次操作自己写出的临时包 / 临时目录 / 正式包 (且原文件都在), 以及撤销弃置
放回了一半的副本 (压缩包还在时, 经回收目录).
"""

import asyncio
import os
import re
import shutil
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..library import fsops, op_intents
from ..library.discard import RESTORE_DIRNAME_PREFIX, STAGE_MARK
from ..library.presence import RootState, confirm_missing, probe_root
from ..library.recycle import TrashBatchKind
from ..library.trash import TrashBatch, move_to_trash
from ..utils.settle import write_in_thread
from .delete import delete_index_rows
from .duration_review import recheck_after_removal

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()


@dataclass
class RecoveryReport:
    finished: list[str] = field(default_factory=list)
    """接着做完的."""
    reverted: list[str] = field(default_factory=list)
    """退回原状的."""
    kept: list[str] = field(default_factory=list)
    """拿不准、什么都没动的 (记录保留)."""


def _exists(path: str | Path) -> bool:
    return os.path.lexists(path)


def _size_is(path: str, size: int) -> bool:
    try:
        return Path(path).stat().st_size == size
    except OSError:
        return False


def _remove_partials(pack: str) -> None:
    """打包中途留下的 ``.<名>.<8 位随机串>.partial.rar``."""
    path = Path(pack)
    pattern = re.compile(rf"\.{re.escape(path.stem)}\.[0-9a-f]{{8}}\.partial{re.escape(path.suffix)}")
    if not path.parent.is_dir():
        return
    for child in path.parent.iterdir():
        if pattern.fullmatch(child.name):
            child.unlink(missing_ok=True)


def _move_back(source: Path, dest: Path, library_root: Path | None) -> None:
    fsops.mkdir(source.parent, library_root=library_root)
    fsops.move(dest, source, library_root=library_root, mover=fsops.raw_move)


def _all_files(paths: Sequence[str]) -> bool:
    return all(Path(p).is_file() for p in paths)


def _finish_discard(
    members: list[dict[str, Any]], staged: dict[str, str], videos: list[str], partials: list[str]
) -> bool:
    """库里已记弃置: 删掉暂存的原文件与半成品包. 还有暂存件而压缩包不全时什么都不动, 返回 ``False``."""
    left = [m for m in members if _exists(staged[m["path"]])]
    if left and not _all_files(videos):
        return False
    for member in left:
        fsops.remove(
            Path(staged[member["path"]]),
            library_root=Path(member["library_root"]),
            name_as=Path(member["path"]),
        )
    for pack in partials:
        _remove_partials(pack)
    return True


def _revert_discard(
    members: list[dict[str, Any]], staged: dict[str, str], partials: list[str], packs: list[str]
) -> bool:
    """库里没记弃置: 原文件改回原名, 删掉本次写的包. 原文件没能全部回来时返回 ``False``."""
    for member in members:
        temp, original = staged[member["path"]], member["path"]
        if _exists(temp) and not _exists(original):
            _move_back(Path(original), Path(temp), Path(member["library_root"]))
    if not all(_size_is(m["path"], m["size"]) and not _exists(staged[m["path"]]) for m in members):
        return False
    for pack in partials:
        _remove_partials(pack)
    for pack in packs:
        if Path(pack).is_file():
            fsops.remove(Path(pack), own_new_file=True)  # 被打断的那次自己写的包
    return True


def _remove_half_copies(members: list[dict[str, Any]]) -> None:
    for member in members:
        fsops.part_path(Path(member["path"])).unlink(missing_ok=True)


def _placed(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in members if _exists(m["path"])]


def _return_moved(moves: list[list[str]], library_root: Path) -> tuple[bool, bool]:
    """挪进回收目录的放回原位. 返回 (有没能放回的, 有放回了的)."""
    stuck = moved = False
    for source, dest in reversed(moves):
        if not _exists(dest):
            continue
        if _exists(source):
            stuck = True
            continue
        _move_back(Path(source), Path(dest), library_root)
        moved = True
    return stuck, moved


async def _unreadable(roots: Sequence[str], others: Sequence[str | Path] = ()) -> str | None:
    """盘不在线时什么都不能判: 返回第一个读不到的目录. ``roots`` 是片库根, 能列出但是空的也算 (挂载点没挂上的样子,
    与 ``handlers/missing_files.py`` 同样当可疑); ``others`` 是包所在的目录, 只看列不列得出."""
    for root in dict.fromkeys(roots):
        if await asyncio.to_thread(probe_root, root) is not RootState.READABLE:
            return root
    for other in dict.fromkeys(map(str, others)):
        if await asyncio.to_thread(probe_root, other) is RootState.UNREACHABLE:
            return other
    return None


def _keep(record: dict[str, Any], report: RecoveryReport, line: str, *, offline: bool = False) -> bool:
    """拿不准: 记录保留并标上原因. 界面上可以点「已处理」消掉; 盘读不到的 (``offline``) 只能「再试一次」."""
    report.kept.append(line)
    op_intents.mark_kept(record.get("token"), line, offline=offline)
    return False


async def _discard(repo: Repository, record: dict[str, Any], report: RecoveryReport) -> bool:
    label = f"弃置 {record['number']}"
    dirs = [record["archive_root"]] if record.get("archive_root") else []
    if root := await _unreadable([m["library_root"] for m in record["members"]], dirs):
        return _keep(record, report, f"{label}: 读不到 ({root}), 接上后再试", offline=True)
    members: list[dict[str, Any]] = record["members"]
    packs: list[str] = record["packs"]
    staged = {m["path"]: f"{m['path']}{STAGE_MARK}{record['token']}" for m in members}
    film = await repo.get_metadata(record["metadata_id"])
    archives = [a.get("archive_path") for a in (film.discard or {}).get("archives", [])] if film else []
    # (fork) 按视频包认: 沿用旧包时 ``packs`` 里只有新写的 .data
    committed = film is not None and film.discarded_at is not None and any(p in archives for p in record["videos"])
    if committed:
        if not await write_in_thread(_finish_discard)(members, staged, record["videos"], record["partials"]):
            return _keep(record, report, f"{label}: 库里已记弃置, 但压缩包不全, 暂存的原文件保留")
        report.finished.append(label)
        return True
    if not await write_in_thread(_revert_discard)(members, staged, record["partials"], packs):
        return _keep(record, report, f"{label}: 原文件没能全部回到原名, 压缩包与暂存文件保留")
    await repo.release_discard_packs(packs)
    report.reverted.append(label)
    return True


async def _restore(repo: Repository, record: dict[str, Any], report: RecoveryReport) -> bool:
    label = f"撤销弃置 {record['number']}"
    dirs = [
        *([record["archive_root"]] if record.get("archive_root") else []),
        *(Path(p).parent for p in record["packs"]),
    ]
    if root := await _unreadable([m["library_root"] for m in record["members"]], dirs):
        return _keep(record, report, f"{label}: 读不到 ({root}), 接上后再试", offline=True)
    # 跨盘放回复制到一半时断电, 留下的是目标旁的临时名 (见 fsops.staged_copy), 不清掉以后每次撤销都失败.
    await write_in_thread(_remove_half_copies)(record["members"])
    film = await repo.get_metadata(record["metadata_id"])
    committed = film is None or film.discarded_at is None
    archives_present = await asyncio.to_thread(_all_files, record["packs"])
    if not committed:
        placed = await asyncio.to_thread(_placed, record["members"])
        if placed and not archives_present:
            return _keep(record, report, f"{label}: 放回了一部分, 但压缩包不在, 已放回的文件保留")
        odd: list[str] = []
        removed = []
        batch = TrashBatch.start(TrashBatchKind.DELETE)
        for member in placed:
            path, root_dir = Path(member["path"]), Path(member["library_root"])
            row = await repo.get_media_file_by_path(member["path"])
            if await asyncio.to_thread(_size_is, member["path"], member["size"]):
                if row is not None and row.id is not None:
                    removed.append(await repo.delete_media_file(row.id, record=False))
                await write_in_thread(fsops.remove)(path, library_root=root_dir)
            elif row is None and (await asyncio.to_thread(path.stat)).st_size < member["size"]:
                # 动手前原位是空的, 库里也没登记, 又比原件小: 复制到一半的副本, 收进回收目录.
                await write_in_thread(move_to_trash)(path, batch, root_dir)
            else:  # 大小对不上: 行和文件都不动
                odd.append(member["path"])
        await recheck_after_removal(repo, None, removed)  # 此处没有设置: 与删除的收尾一致, 由启动后的重判补上
        if odd:
            return _keep(record, report, f"{label}: 原位置的文件大小和弃置记录不符, 没有动: {', '.join(odd)}")
    if archives_present:  # 临时目录里是解出来的副本, 包在才清
        for index, pack in enumerate(record["packs"]):
            temp = Path(pack).parent / f"{RESTORE_DIRNAME_PREFIX}{record['token']}-{index}"
            await asyncio.to_thread(shutil.rmtree, temp, ignore_errors=True)
    (report.finished if committed else report.reverted).append(label)
    return True


async def _delete(repo: Repository, record: dict[str, Any], report: RecoveryReport) -> bool:
    """删除是用户确认过的: 确实已经不在的, 把库里的行补删掉; 还在的和读不出的不动."""
    root = record["root"]
    label = f"删除 ({Path(root).name})"
    if await _unreadable([root]):
        return _keep(record, report, f"{label}: 片库读不到 ({root}), 接上后再试", offline=True)
    targets: list[str] = record["targets"]
    found = await confirm_missing({path: path for path in targets}, root)
    # (fork, Q370) 空库根也可能是挂载点没挂上: 一行不删, 记录留着
    if found.root is RootState.EMPTY and found.absent:
        return _keep(record, report, f"{label}: 片库文件夹是空的 ({root}), 盘可能没挂上, 库记录保留", offline=True)
    gone = [Path(p) for p in found.absent]
    await delete_index_rows(repo, None, record["library_id"], gone)
    if found.unknown:
        line = f"{label}: {len(found.unknown)}/{len(targets)} 项读不出是否已删, 库记录保留"
        return _keep(record, report, line, offline=True)
    report.finished.append(f"{label}: {len(gone)}/{len(targets)} 项已删")
    return True


async def _recycle(repo: Repository, record: dict[str, Any], report: RecoveryReport) -> bool:
    """查重回收: 库里那一行还在 (指着原路径) 就把挪走的放回去; 行已删掉就是做完了."""
    label = f"查重回收 {Path(record['path']).name}"
    if root := await _unreadable([record["library_root"]]):
        return _keep(record, report, f"{label}: 片库读不到 ({root}), 接上后再试", offline=True)
    media = await repo.get_media_file(record["media_id"])
    if media is None or media.path != record["path"]:
        return True
    stuck, moved = await write_in_thread(_return_moved)(record.get("moves", []), Path(record["library_root"]))
    if stuck:
        return _keep(record, report, f"{label}: 原位置又有了同名文件, 回收目录里的保留")
    if moved:
        report.reverted.append(label)
    return True


_HANDLERS = {"discard": _discard, "restore": _restore, "delete": _delete, "recycle": _recycle}


async def retry_offline_ops(repo: Repository, listed: Collection[str] | None = None) -> RecoveryReport:
    """「再试一次」: 只处理上次因为盘读不到而留下的记录 (别的记录可能属于正在跑的操作, 不碰). 调用方先持有库锁.
    返回的 ``kept`` 是现在仍保留的全部说明."""
    records = [r for r in op_intents.pending() if r.get("offline") and (listed is None or r["token"] in listed)]
    report = await recover_interrupted_ops(repo, records)
    report.kept = [r["kept"] for r in op_intents.pending() if r.get("kept")]
    return report


def offline_count() -> int:
    return sum(bool(r.get("offline")) for r in op_intents.pending())


async def recover_interrupted_ops(repo: Repository, records: Sequence[dict[str, Any]] | None = None) -> RecoveryReport:
    """逐条处理; 一条出错不影响别的, 也不挡启动."""
    report = RecoveryReport()
    for record in op_intents.pending() if records is None else records:
        try:
            if await _HANDLERS[record["op"]](repo, record, report):
                op_intents.done(record["token"])
        except Exception:
            logger.exception("interrupted operation recovery failed", op=record.get("op"), token=record.get("token"))
            _keep(record, report, f"{record.get('op')}: 处理出错, 见日志")
    if report.finished or report.reverted or report.kept:
        logger.warning(
            "interrupted manual operations",
            finished=report.finished,
            reverted=report.reverted,
            kept=report.kept,
        )
    return report
