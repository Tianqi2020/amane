"""整理到别的库时写在库根的工作文件: 每部影片一行的记录 (CSV) 与任务结束时重写的进度 (TXT).

它们是给人看的日志, 不经 ``library.fsops``: 测试模式撤回时不删. 写出同样受 safe_dirs 约束, 失败只记警告,
不让整理失败. 文件名由 ``library/rules.py`` 登记, 扫描与清理清单据此忽略它们.
"""

import csv
import json
import threading
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel

from .. import failures  # (fork)
from ..library.rules import WORK_LOG_FILENAME, WORK_PROGRESS_FILENAME
from ..utils.path import is_any_descendant
from ..utils.settle import write_in_thread

logger = structlog.get_logger()

PROGRESS_LIST_LIMIT = 2000
"""进度文件最多逐行列出的剩余记录数; 超出的只写总数."""

CSV_HEADER = ("时间", "来源库", "番号", "原路径", "结果", "新路径", "说明")


class WorkResult(StrEnum):
    """记录里「结果」列的取值."""

    ORGANIZED = "已整理"
    MISFIT = "纠错移出"
    DUPLICATE = "重复待审"
    REVIEW_HANDLED = "重复审核已处理"
    """(fork) 查重期间那条重复审核已由用户处理: 本次不整理, 下次按最新状态重算."""
    SERIES_FOLDER = "系列文件夹待审"
    IDENTITY = "身份待审"
    UNRESOLVED = "待审项待处理"
    SEGMENTS_PENDING = "分段待齐"
    VERSION_MISMATCH = "版本待确认"
    TARGET_EXISTS = "目标已存在"
    UNSCRAPED = "未刮削跳过"
    RULE_SKIPPED = "规则跳过"
    FAILED = "失败"
    RESTORED = "已还原"
    """测试模式「全部还原」撤回了这部的整理: 文件回到原路径 (新路径列为还原后的位置). 旧行不改, 只追加 (Q95)."""


class RemainingFile(BaseModel):
    path: str
    scraped: bool


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _writable(path: Path, base: Path, safe_dirs: Sequence[Path] | None) -> bool:
    """与整理写出同一套边界: 在写入目录或 safe_dirs 之下; ``safe_dirs is None`` 不限制."""
    return safe_dirs is None or is_any_descendant(path, base, *safe_dirs)


PENDING_FILENAME = "organize_worklog_pending.jsonl"
"""(fork) 整理记录写不进去 (被别的程序占着) 的行先存在本机数据目录, 下次能写时补上."""

_PENDING_LOCK = threading.Lock()
"""(fork) 各库的写入在不同线程里, 排队文件是共用的: 读出改写整段加锁, 免得丢行."""


_WAITING: dict[Path, Counter[str]] = {}
"""(fork) 各排队文件里每个目录排了几行: 只读一次盘, 之后跟着写入改 (不用每写一行读整份)."""


def _load_pending(pending: Path) -> list[dict[str, Any]] | None:
    """排队的行; 读不出返回 None."""
    try:
        lines = pending.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        return None
    out: list[dict[str, Any]] = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:  # 写到一半被杀的末行
            continue
    return out


def _read_pending(pending: Path) -> list[dict[str, Any]]:
    return _load_pending(pending) or []


def _waiting(pending: Path) -> Counter[str]:
    if (counts := _WAITING.get(pending)) is None:
        items = _load_pending(pending)
        if items is None:  # 这次读不出: 不记, 下次再读
            return Counter()
        counts = _WAITING[pending] = Counter(item["directory"] for item in items)
    return counts


def _queue(pending: Path, directory: Path, *rows: Sequence[str]) -> int:
    """追加排队, 返回这个目录现在排了几行."""
    counts = _waiting(pending)
    pending.parent.mkdir(parents=True, exist_ok=True)
    with pending.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({"directory": str(directory), "row": list(row)}, ensure_ascii=False) + "\n")
    counts[str(directory)] += len(rows)
    return counts[str(directory)]


def pending_has(data_dir: Path | None, directory: Path, *needles: str) -> bool:
    """(fork) 排队待补的行里是否已有同时含这几段文字的一行."""
    if data_dir is None:
        return False
    return any(
        item["directory"] == str(directory) and all(n in ",".join(item["row"]) for n in needles)
        for item in _read_pending(data_dir / PENDING_FILENAME)
    )


@write_in_thread
def _append_row(
    directory: Path, safe_dirs: Sequence[Path] | None, row: Sequence[str], pending: Path | None = None
) -> None:
    _append_or_queue(directory, safe_dirs, [row], pending)


def _append_or_queue(
    directory: Path, safe_dirs: Sequence[Path] | None, rows: Sequence[Sequence[str]], pending: Path | None
) -> None:
    """(fork) 连同先前排队的行一起追加; 写不进去就把这几行排队 (没给排队文件则抛 ``OSError``)."""
    with _PENDING_LOCK:
        _append_locked(directory, safe_dirs, rows, pending)


def _append_locked(
    directory: Path, safe_dirs: Sequence[Path] | None, rows: Sequence[Sequence[str]], pending: Path | None
) -> None:
    target = directory / WORK_LOG_FILENAME
    if not _writable(target, directory, safe_dirs):
        logger.warning("organize worklog outside safe dirs", path=str(target))
        return
    queued: list[dict[str, Any]] = []
    mine: list[list[str]] = []
    try:
        if pending is not None and _waiting(pending)[str(directory)]:
            _write_rows(target, [])  # (fork) 先看写不写得进, 写不进就不用读排队文件
            queued = _read_pending(pending)
            mine = [item["row"] for item in queued if item["directory"] == str(directory)]
        _write_rows(target, [*mine, *rows])
    except OSError as exc:
        if pending is None:
            raise
        waiting = _queue(pending, directory, *rows)
        logger.warning("organize worklog row queued", path=str(target), waiting=waiting, error=str(exc))
        return
    if mine and pending is not None:
        rest = [item for item in queued if item["directory"] != str(directory)]
        temp = pending.with_suffix(".tmp")
        temp.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in rest), encoding="utf-8")
        temp.replace(pending)
        _waiting(pending).pop(str(directory), None)
        logger.info("organize worklog queued rows written", path=str(target), rows=len(mine))


def _write_rows(target: Path, rows: Sequence[Sequence[str]]) -> None:
    fresh = not target.exists() or target.stat().st_size == 0
    # 带 BOM 只在新建时写一次, Excel 直接打开不乱码; 追加时用无 BOM 的编码.
    with target.open("w" if fresh else "a", encoding="utf-8-sig" if fresh else "utf-8", newline="") as handle:
        writer = csv.writer(handle)
        if fresh:
            writer.writerow(CSV_HEADER)
        writer.writerows(rows)
        handle.flush()


@write_in_thread
def _write_progress(
    directory: Path,
    safe_dirs: Sequence[Path] | None,
    *,
    source_name: str,
    source_path: str,
    counts: Counter[WorkResult],
    remaining: Sequence[RemainingFile],
) -> None:
    target = directory / WORK_PROGRESS_FILENAME
    if not _writable(target, directory, safe_dirs):
        logger.warning("organize progress outside safe dirs", path=str(target))
        return
    lines = [
        "amane 整理进度",
        f"更新时间: {_now()}",
        f"来源库: {source_name} ({source_path})",
        "",
        "本次结果:",
        *(f"  {result.value}: {counts[result]}" for result in WorkResult),
        "",
        f"本库还剩 {len(remaining)} 条记录 (还在本库, 即没有整理完)",
    ]
    if len(remaining) > PROGRESS_LIST_LIMIT:
        lines.append(f"只列出前 {PROGRESS_LIST_LIMIT} 条, 共 {len(remaining)} 条")
    lines.append("")
    lines.extend(
        f"{'已刮削待处理' if item.scraped else '未刮削'}\t{item.path}" for item in remaining[:PROGRESS_LIST_LIMIT]
    )
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


class OrganizeWorklog:
    """一次 ORGANIZE 任务的工作文件写入; 写入位置是 ``directory`` (去向库根, 未设则本库根)."""

    def __init__(
        self,
        directory: Path,
        safe_dirs: Sequence[Path] | None,
        source_name: str,
        source_path: str,
        data_dir: Path | None = None,
    ) -> None:
        self._pending = data_dir / PENDING_FILENAME if data_dir is not None else None
        self._directory = directory
        self._safe_dirs = safe_dirs
        self._source_name = source_name
        self._source_path = source_path
        self.counts: Counter[WorkResult] = Counter()

    async def record(
        self,
        result: WorkResult,
        *,
        number: str | None,
        source: str,
        dest: str | Path | None = None,
        note: str = "",
    ) -> None:
        """追加一行并立即落盘; 写失败只记警告."""
        self.counts[result] += 1
        row = (
            _now(),
            self._source_name,
            number or "",
            source,
            result.value,
            "" if dest is None else str(dest),
            note,
        )
        try:
            with failures.watch("worklog", "库根的整理记录写不进"):
                await _append_row(self._directory, self._safe_dirs, row, self._pending)
        except OSError as exc:
            logger.warning("organize worklog write failed", path=str(self._directory), error=str(exc))

    async def finish(self, remaining: Sequence[RemainingFile]) -> None:
        """整份重写进度文件; 写失败只记警告."""
        try:
            with failures.watch("worklog_progress", "整理进度文件写不进"):
                await _write_progress(
                    self._directory,
                    self._safe_dirs,
                    source_name=self._source_name,
                    source_path=self._source_path,
                    counts=self.counts,
                    remaining=remaining,
                )
        except OSError as exc:
            logger.warning("organize progress write failed", path=str(self._directory), error=str(exc))


class RestoredMove(BaseModel):
    """测试模式撤回的一次视频挪动: ``moved_to`` 是整理后的位置, ``restored_to`` 是撤回后回到的原位置."""

    moved_to: str
    restored_to: str


@write_in_thread
def _record_restored(directory: Path, moves: Sequence[RestoredMove], pending: Path | None) -> bool:
    """库根已有工作文件时追加「已还原」行并在进度文件末尾注明; 没有工作文件的库不新建. 返回是否写了 (含排队待补)."""
    log = directory / WORK_LOG_FILENAME
    if not log.is_file():
        return False
    now = _now()
    rows = [
        (
            now,
            "",
            Path(move.restored_to).stem,
            move.moved_to,
            WorkResult.RESTORED.value,
            move.restored_to,
            "测试模式全部还原: 撤回整理, 文件回到原路径",
        )
        for move in moves
    ]
    _append_or_queue(directory, None, rows, pending)  # (fork) 被占用时与整理记录同样排队补写
    progress = directory / WORK_PROGRESS_FILENAME
    if progress.is_file():
        with progress.open("a", encoding="utf-8") as handle:
            handle.write(
                f"\n测试模式全部还原 ({now}): 撤回了 {len(moves)} 部的整理, 这些影片已回到原路径; "
                "上面的「本次结果」与剩余清单是还原前的, 以整理记录里的「已还原」行为准\n"
            )
    return True


async def record_restored(directory: Path, moves: Sequence[RestoredMove], data_dir: Path | None = None) -> bool:
    """测试模式撤回后同步库根的整理工作文件 (Q95); 写失败只记警告, 不让撤回失败.

    有意直接写文件、不经 fsops: 这几行是「还原」本身的历史, 不进测试模式的账, 再点一次撤回也不会把它们撤掉.
    这是「媒体库写盘一律走 fsops」的特意例外 (只追加库根的工作文件与进度文件, 不碰影片与附属文件).
    """
    if not moves:
        return False
    try:
        pending = data_dir / PENDING_FILENAME if data_dir is not None else None
        return await _record_restored(directory, moves, pending)
    except OSError as exc:
        logger.warning("organize worklog restore note failed", path=str(directory), error=str(exc))
        return False
