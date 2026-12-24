"""(fork) 启动时按意图记录 (``library/op_intents.py``) 收尾或退回上次被强杀的手动写盘操作.

原则: 不丢文件. 库里已经写成的就把盘上的收尾做完; 没写成的退回原状; 拿不准 (盘读不到、压缩包不在) 时什么都不动, 记录留着,
下次启动再看, 同时告警. 从盘上去掉的东西只有两类: 本次操作自己写出的临时包 / 临时目录 / 正式包 (且原文件都在), 以及撤销弃置
放回了一半的副本 (压缩包还在时, 经回收目录).
"""

import asyncio
import os
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..app.alerts import CODE_MANUAL_OPS_RECOVERED
from ..library import fsops, op_intents
from ..library.discard import RESTORE_DIRNAME_PREFIX, STAGE_MARK
from .delete import DeleteHandler
from .duration_review import recheck_after_removal

if TYPE_CHECKING:
    from ..app.alerts import AlertBoard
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


async def _discard(repo: Repository, record: dict[str, Any], report: RecoveryReport) -> bool:
    label = f"弃置 {record['number']}"
    members: list[dict[str, Any]] = record["members"]
    packs: list[str] = record["packs"]
    staged = {m["path"]: f"{m['path']}{STAGE_MARK}{record['token']}" for m in members}
    film = await repo.get_metadata(record["metadata_id"])
    archives = [a.get("archive_path") for a in (film.discard or {}).get("archives", [])] if film else []
    committed = film is not None and film.discarded_at is not None and any(p in archives for p in packs)
    if committed:
        left = [m for m in members if _exists(staged[m["path"]])]
        if left and not all(Path(p).is_file() for p in packs):
            report.kept.append(f"{label}: 库里已记弃置, 但压缩包不全, 暂存的原文件保留")
            return False
        for member in left:
            fsops.remove(Path(staged[member["path"]]), library_root=Path(member["library_root"]))
        for pack in record["partials"]:
            _remove_partials(pack)
        report.finished.append(label)
        return True
    for member in members:
        temp, original = staged[member["path"]], member["path"]
        if _exists(temp) and not _exists(original):
            _move_back(Path(original), Path(temp), Path(member["library_root"]))
    if not all(_size_is(m["path"], m["size"]) and not _exists(staged[m["path"]]) for m in members):
        report.kept.append(f"{label}: 原文件没能全部回到原名, 压缩包与暂存文件保留")
        return False
    for pack in record["partials"]:
        _remove_partials(pack)
    for pack in packs:
        if Path(pack).is_file():
            fsops.remove(Path(pack))
    await repo.release_discard_packs(packs)
    report.reverted.append(label)
    return True


async def _restore(repo: Repository, record: dict[str, Any], report: RecoveryReport) -> bool:
    label = f"撤销弃置 {record['number']}"
    film = await repo.get_metadata(record["metadata_id"])
    committed = film is None or film.discarded_at is None
    archives_present = all(Path(p).is_file() for p in record["packs"])
    if not committed:
        placed = [m for m in record["members"] if _exists(m["path"])]
        if placed and not archives_present:
            report.kept.append(f"{label}: 放回了一部分, 但压缩包不在, 已放回的文件保留")
            return False
        removed = []
        for member in placed:
            if (row := await repo.get_media_file_by_path(member["path"])) is not None and row.id is not None:
                removed.append(await repo.delete_media_file(row.id))
            if _size_is(member["path"], member["size"]):
                fsops.remove(Path(member["path"]), library_root=Path(member["library_root"]))
        await recheck_after_removal(repo, None, removed)  # 此处没有设置: 与删除的收尾一致, 由启动后的重判补上
    if archives_present:  # 临时目录里是解出来的副本, 包在才清
        for index, pack in enumerate(record["packs"]):
            temp = Path(pack).parent / f"{RESTORE_DIRNAME_PREFIX}{record['token']}-{index}"
            await asyncio.to_thread(shutil.rmtree, temp, ignore_errors=True)
    (report.finished if committed else report.reverted).append(label)
    return True


async def _delete(repo: Repository, record: dict[str, Any], report: RecoveryReport) -> bool:
    """删除是用户确认过的: 已经挪进回收目录的, 把库里的行补删掉; 还没挪的原样留着."""
    root = Path(record["root"])
    label = f"删除 ({root.name})"
    if not await asyncio.to_thread(root.is_dir):
        report.kept.append(f"{label}: 片库文件夹读不到")
        return False
    gone = [Path(p) for p in record["targets"] if not _exists(p)]
    await DeleteHandler(repo, None)._delete_index_rows(record["library_id"], gone)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    report.finished.append(f"{label}: {len(gone)}/{len(record['targets'])} 项已删")
    return True


async def _recycle(repo: Repository, record: dict[str, Any], report: RecoveryReport) -> bool:
    """查重回收: 库里那一行还在 (指着原路径) 就把挪走的放回去; 行已删掉就是做完了."""
    media = await repo.get_media_file(record["media_id"])
    label = f"查重回收 {Path(record['path']).name}"
    if media is None or media.path != record["path"]:
        return True
    stuck = moved = False
    for source, dest in reversed(record.get("moves", [])):
        if not _exists(dest):
            continue
        if _exists(source):
            stuck = True
            continue
        _move_back(Path(source), Path(dest), Path(record["library_root"]))
        moved = True
    if stuck:
        report.kept.append(f"{label}: 原位置又有了同名文件, 回收目录里的保留")
        return False
    if moved:
        report.reverted.append(label)
    return True


_HANDLERS = {"discard": _discard, "restore": _restore, "delete": _delete, "recycle": _recycle}


def raise_recovery_alert(board: AlertBoard, report: RecoveryReport) -> None:
    lines = [*report.reverted, *report.finished, *report.kept]
    if lines:
        board.raise_alert(
            CODE_MANUAL_OPS_RECOVERED,
            CODE_MANUAL_OPS_RECOVERED,
            "warning",
            finished=str(len(report.finished)),
            reverted=str(len(report.reverted)),
            kept=str(len(report.kept)),
            detail="; ".join(lines[:10]),
        )


async def recover_interrupted_ops(repo: Repository, records: Sequence[dict[str, Any]] | None = None) -> RecoveryReport:
    """逐条处理; 一条出错不影响别的, 也不挡启动."""
    report = RecoveryReport()
    for record in op_intents.pending() if records is None else records:
        try:
            if await _HANDLERS[record["op"]](repo, record, report):
                op_intents.done(record["token"])
        except Exception:
            logger.exception("interrupted operation recovery failed", op=record.get("op"), token=record.get("token"))
            report.kept.append(f"{record.get('op')}: 处理出错, 见日志")
    if report.finished or report.reverted or report.kept:
        logger.warning(
            "interrupted manual operations",
            finished=report.finished,
            reverted=report.reverted,
            kept=report.kept,
        )
    return report
