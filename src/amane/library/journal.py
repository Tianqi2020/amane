"""测试模式的改动记账: 追加写的 JSONL, 每条写完 flush + fsync.

文件里有两种行: 意图行 (``begin``, 动磁盘之前写) 与完成行 (``done``, 成功后写, 带结果指纹).
读取时按 ``seq`` 合并; 只有意图行的条目是「可能做了一半」, 撤回按磁盘实况保守处理.
撤回每处理完一条追加一行 ``undone`` 标记 (fsync): 撤回中途崩溃后重跑, 跳过已撤回的条目, 不会对已放回的原件再动手.
记录与开关独立: 关掉测试模式后文件仍在, 仍可撤回或清空. 末行写到一半 (进程被杀) 时读取会跳过它.

进程内只有一份当前账本 (``get_journal`` / ``set_journal``): 写入点分散在 organize / media / library
的同步函数里, 逐层传参不现实. 账本未启用 (``active`` 为假) 时 ``fsops`` 里的原语直通原操作.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, ValidationError

logger = structlog.get_logger()

JOURNAL_FILENAME = "journal.jsonl"
TEST_MODE_DIRNAME = "test_mode"
HASH_LIMIT_BYTES = 64 * 1024 * 1024
"""不超过此大小的文件指纹用内容哈希; 更大的只比大小与修改时间."""
MTIME_TOLERANCE_NS = 5_000_000_000
"""大文件修改时间的容差: SMB 服务器可能在文件关闭后再改写一次写入时间."""


class JournalOp(StrEnum):
    MOVE = "move"
    """``path`` 挪到 ``dest``."""
    CREATE = "create"
    """amane 在 ``path`` 新建了条目; 完成行带指纹."""
    PRESERVE = "preserve"
    """``path`` 被挪进存放处 ``dest`` 而不是删除."""
    MKDIR = "mkdir"
    RMDIR = "rmdir"
    MEDIA_PATH = "media_path"
    """MediaFile ``media_file_id`` 的 path 从 ``path`` 改为 ``dest``; 整理到别的库时 ``library_id`` 是原所属库."""


class Fingerprint(BaseModel):
    """amane 写出条目时的外观; 撤回只删与之一致的条目."""

    kind: Literal["file", "link", "dir"]
    size: int | None = None
    sha256: str | None = None
    """小文件的内容哈希; 双方都有时比对不看修改时间."""
    mtime_ns: int | None = None
    """另一方没有哈希 (大文件或旧账本) 时按容差比对."""
    target: str | None = None
    """符号链接的目标文本."""


class JournalEntry(BaseModel):
    seq: int
    ts: str
    op: JournalOp
    task_id: int | None = None
    library_root: str | None = None
    path: str | None = None
    dest: str | None = None
    undo_root: str | None = None
    """PRESERVE: 存放处根目录 (``.amane_undo``); 清空记录时据此删除."""
    is_dir: bool = False
    media_file_id: int | None = None
    library_id: int | None = None
    """MEDIA_PATH: 改路径前的所属库 id; 撤回时连同路径一并改回. 其它条目为空."""
    done: bool = False
    ok: bool = True
    """完成行报告该操作没有生效 (已回滚或根本没发生); 撤回时无事可做."""
    fingerprint: Fingerprint | None = None
    undone: bool = False
    """撤回已处理完这一条 (见 ``mark_undone``); 重跑撤回时跳过, 但它仍参与 ``plan_undo`` 的配对判断."""

    @property
    def effective(self) -> bool:
        """撤回与计数要处理的条目: 没有明确失败的."""
        return not (self.done and not self.ok)


class _DoneLine(BaseModel):
    seq: int
    ok: bool = True
    fingerprint: Fingerprint | None = None


def fingerprint_of(path: Path) -> Fingerprint | None:
    """路径当前的指纹, 不跟随符号链接; 不存在返回 None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        try:
            return Fingerprint(kind="link", target=str(path.readlink()))
        except OSError:
            return None
    if stat.S_ISDIR(st.st_mode):
        return Fingerprint(kind="dir")
    if st.st_size > HASH_LIMIT_BYTES:
        return Fingerprint(kind="file", size=st.st_size, mtime_ns=st.st_mtime_ns)
    try:
        digest = hashlib.sha256()
        with path.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                digest.update(chunk)
    except OSError:
        return Fingerprint(kind="file", size=st.st_size, mtime_ns=st.st_mtime_ns)
    return Fingerprint(kind="file", size=st.st_size, sha256=digest.hexdigest(), mtime_ns=st.st_mtime_ns)


def same_print(left: Fingerprint, right: Fingerprint) -> bool:
    """两个指纹是否指同一份内容. 双方都有哈希时只看哈希; 否则看大小, 再按容差比修改时间."""
    if left.kind != right.kind or left.size != right.size or left.target != right.target:
        return False
    if left.sha256 is not None and right.sha256 is not None:
        return left.sha256 == right.sha256
    if left.kind != "file":
        return True
    if left.mtime_ns is None or right.mtime_ns is None:
        return False
    return abs(left.mtime_ns - right.mtime_ns) <= MTIME_TOLERANCE_NS


def _encode(payload: dict) -> bytes:
    return (json.dumps(payload, ensure_ascii=False) + chr(10)).encode("utf-8")


class ChangeJournal:
    """路径为 None 的账本永不启用, 用作未配置时的占位."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._enabled = False
        self._lock = threading.Lock()
        self._next_seq: int | None = None
        self.task_id_source: Callable[[], int | None] = lambda: None
        """当前任务 id 的来源, 由启动流程注入 (本模块不依赖 observability)."""

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def active(self) -> bool:
        return self._enabled and self._path is not None

    def set_active(self, enabled: bool) -> None:
        self._enabled = enabled

    # --- 写 ---

    def _append(self, payload: dict) -> None:
        assert self._path is not None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._truncate_torn_tail()
        with self._path.open("ab") as f:
            f.write(_encode(payload))
            f.flush()
            os.fsync(f.fileno())

    def _truncate_torn_tail(self) -> None:
        """末行没有换行 (上次写到一半被中断) 时截到最后一个换行, 免得新行粘在半行后面."""
        assert self._path is not None
        try:
            with self._path.open("r+b") as f:
                size = f.seek(0, os.SEEK_END)
                if size == 0:
                    return
                f.seek(size - 1)
                if f.read(1) == b"\n":
                    return
                f.seek(0)
                cut = f.read().rfind(b"\n") + 1
                f.truncate(cut)
                f.flush()
                os.fsync(f.fileno())
        except FileNotFoundError:
            return
        logger.warning("journal torn tail truncated", journal=str(self._path))

    @property
    def _seq_path(self) -> Path:
        assert self._path is not None
        return self._path.with_name(self._path.name + ".seq")

    def _read_seq_mark(self) -> int:
        try:
            return int(self._seq_path.read_text(encoding="ascii").strip())
        except OSError, ValueError:
            return 0

    def _write_seq_mark(self, mark: int) -> None:
        tmp = self._seq_path.with_name(self._seq_path.name + ".tmp")
        tmp.write_text(str(mark), encoding="ascii")
        tmp.replace(self._seq_path)

    def _alloc_seq(self) -> int:
        """单调且跨重启、清空都不复用的序号: 取现存记录里的最大值与计数器文件 (``retain`` 丢弃条目前写入) 的较大者."""
        if self._next_seq is None:
            top = max((e.seq for e in self._read_unlocked()), default=0)
            self._next_seq = max(top, self._read_seq_mark()) + 1
        seq = self._next_seq
        self._next_seq += 1
        return seq

    def begin(
        self,
        op: JournalOp,
        *,
        path: Path | str | None = None,
        dest: Path | str | None = None,
        library_root: Path | None = None,
        undo_root: Path | None = None,
        is_dir: bool = False,
        media_file_id: int | None = None,
        library_id: int | None = None,
    ) -> int:
        """先记后做: 返回 seq. 写入失败抛 ``OSError``, 调用方不得继续动磁盘."""
        with self._lock:
            seq = self._alloc_seq()
            entry = JournalEntry(
                seq=seq,
                ts=datetime.now(UTC).isoformat(),
                op=op,
                task_id=self.task_id_source(),
                library_root=str(library_root) if library_root is not None else None,
                path=str(path) if path is not None else None,
                dest=str(dest) if dest is not None else None,
                undo_root=str(undo_root) if undo_root is not None else None,
                is_dir=is_dir,
                media_file_id=media_file_id,
                library_id=library_id,
            )
            self._append(
                {"t": "begin", **entry.model_dump(mode="json", exclude={"done", "ok", "fingerprint", "undone"})}
            )
            return seq

    def begin_preserve(
        self,
        path: Path,
        *,
        library_root: Path | None,
        is_dir: bool,
        store: Callable[[int], tuple[Path, Path]],
    ) -> tuple[int, Path]:
        """PRESERVE 的意图行: 存放位置由 seq 决定, 在锁内算出后一并写入. 返回 (seq, 存放位置)."""
        with self._lock:
            seq = self._alloc_seq()
            undo_root, stored = store(seq)
            entry = JournalEntry(
                seq=seq,
                ts=datetime.now(UTC).isoformat(),
                op=JournalOp.PRESERVE,
                task_id=self.task_id_source(),
                library_root=str(library_root) if library_root is not None else None,
                path=str(path),
                dest=str(stored),
                undo_root=str(undo_root),
                is_dir=is_dir,
            )
            self._append(
                {"t": "begin", **entry.model_dump(mode="json", exclude={"done", "ok", "fingerprint", "undone"})}
            )
            return seq, stored

    def done(self, seq: int, *, ok: bool = True, fingerprint: Fingerprint | None = None) -> None:
        line = _DoneLine(seq=seq, ok=ok, fingerprint=fingerprint)
        with self._lock:
            self._append({"t": "done", **line.model_dump(mode="json", exclude_none=True)})

    def mark_undone(self, seq: int) -> None:
        """撤回处理完 ``seq`` 后立即落盘; 失败抛 ``OSError``, 调用方应中止撤回 (磁盘状态由重跑时的配对判断兜底)."""
        with self._lock:
            self._append({"t": "undone", "seq": seq})

    # --- 读 ---

    def _read_unlocked(self) -> list[JournalEntry]:
        if self._path is None or not self._path.is_file():
            return []
        entries: dict[int, JournalEntry] = {}
        with self._path.open("rb") as f:
            for raw in f:
                try:
                    data = json.loads(raw)
                    kind = data.pop("t")
                    if kind == "begin":
                        entry = JournalEntry.model_validate(data)
                        entries[entry.seq] = entry
                    elif kind == "undone":
                        target = entries.get(int(data["seq"]))
                        if target is not None:
                            target.undone = True
                    elif kind == "done":
                        done = _DoneLine.model_validate(data)
                        target = entries.get(done.seq)
                        if target is not None:
                            target.done = True
                            target.ok = done.ok
                            target.fingerprint = done.fingerprint
                except ValueError, KeyError, ValidationError, AttributeError:
                    logger.warning("journal line skipped", journal=str(self._path))
        return [entries[seq] for seq in sorted(entries)]

    def entries(self) -> list[JournalEntry]:
        """按 seq 升序的全部条目 (含明确失败的)."""
        with self._lock:
            return self._read_unlocked()

    def effective_entries(self) -> list[JournalEntry]:
        return [e for e in self.entries() if e.effective]

    # --- 重写 ---

    def retain(self, select: Callable[[list[JournalEntry]], list[JournalEntry]]) -> None:
        """在锁内读出当前全部条目, 只留 ``select`` 返回的 (原样, 含完成状态); 一个也不留则删除文件.

        撤回期间别处追加的条目由 ``select`` 决定去留, 不会被整文件覆盖吞掉.
        """
        with self._lock:
            if self._path is None:
                return
            current = self._read_unlocked()
            if current:
                # 条目要消失了: 先把已用过的最大序号记下来, 之后的序号不会与消失的条目重复.
                top = max(e.seq for e in current)
                if top > self._read_seq_mark():
                    self._write_seq_mark(top)
            keep = select(current)
            if not keep:
                self._path.unlink(missing_ok=True)
                return
            tmp = self._path.with_name(self._path.name + ".tmp")
            with tmp.open("wb") as f:
                for entry in keep:
                    begin = entry.model_dump(mode="json", exclude={"done", "ok", "fingerprint", "undone"})
                    f.write(_encode({"t": "begin", **begin}))
                    if entry.done:
                        done = _DoneLine(seq=entry.seq, ok=entry.ok, fingerprint=entry.fingerprint)
                        f.write(_encode({"t": "done", **done.model_dump(mode="json", exclude_none=True)}))
                    if entry.undone:
                        f.write(_encode({"t": "undone", "seq": entry.seq}))
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(self._path)

    def clear(self) -> None:
        self.retain(lambda _entries: [])


_current = ChangeJournal(None)


def get_journal() -> ChangeJournal:
    return _current


def set_journal(journal: ChangeJournal) -> ChangeJournal:
    """换上新的当前账本, 返回旧的 (测试用它还原)."""
    global _current  # noqa: PLW0603 测试模式账本是进程级单例 (见 docs/dev/upstream-sync.md 偏离表)
    previous = _current
    _current = journal
    return previous


def journal_path_for(data_dir: Path) -> Path:
    return data_dir / TEST_MODE_DIRNAME / JOURNAL_FILENAME
