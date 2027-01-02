"""(fork) 手动写盘操作的意图记录 (查重回收、删除、弃置、撤销弃置): 动手前先记, 做完删记录; 进程被强杀后, 启动时按留下的记录
收尾或退回 (``handlers/op_recovery.py``). 与整理的意图记录 (库表 ``organize_intents``) 同一个做法; 这几种操作不以单个视频文件行为单位,
所以记成数据目录里的小文件, 一次操作一个.

没配置目录时 (测试里默认) 什么都不记.
"""

import json
import os
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection

import structlog

logger = structlog.get_logger()

_store: Path | None = None
_recording: ContextVar[str | None] = ContextVar("amane_op_intent", default=None)


def configure(directory: Path | None) -> None:
    global _store  # noqa: PLW0603 启动时配置一次的记录目录, 文件操作底层直接用
    _store = directory


def new_token() -> str:
    return uuid.uuid4().hex[:8]


def _write(path: Path, record: dict[str, Any]) -> None:
    """先写临时名再改名并 fsync: 强杀时记录要么整份在, 要么没有."""
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    temp.replace(path)


def begin(op: str, **data: Any) -> str | None:
    """动手前记一条, 返回记录号; 记不下来抛 ``OSError`` (调用方不应动盘). 没配置目录返回 None."""
    if _store is None:
        return None
    _store.mkdir(parents=True, exist_ok=True)
    token = data.get("token") or new_token()
    _write(_store / f"{token}.json", {**data, "op": op, "token": token})
    return token


def done(token: str | None) -> None:
    if _store is None or token is None:
        return
    try:
        (_store / f"{token}.json").unlink(missing_ok=True)
    except OSError as exc:  # 留着无妨: 启动时按现状核对, 已做完的只清记录
        logger.warning("op intent not cleared", token=token, error=str(exc))


def mark_kept(token: str | None, reason: str, *, offline: bool = False) -> None:
    """恢复时拿不准而保留的记录标上原因; ``offline``: 只是盘现在读不到, 盘回来还要接着做, 不能被点掉."""
    if _store is None or token is None:
        return
    path = _store / f"{token}.json"
    try:
        _write(path, {**json.loads(path.read_text(encoding="utf-8")), "kept": reason, "offline": offline})
    except (OSError, ValueError) as exc:
        logger.warning("op intent not marked", token=token, error=str(exc))


def dismiss_kept(listed: Collection[str] | None = None) -> int:
    """用户处理完了: 删掉标了保留的记录 (只删记录, 不碰任何文件); 盘读不到的那些不删. 返回条数."""
    tokens = [
        record["token"]
        for record in pending()
        if record.get("kept") and not record.get("offline") and (listed is None or record["token"] in listed)
    ]
    for token in tokens:
        done(token)
    return len(tokens)


def pending() -> list[dict[str, Any]]:
    if _store is None or not _store.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(_store.glob("*.json")):
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except OSError, ValueError:
            logger.error("op intent unreadable", path=str(path))
    return out


def record_moves(token: str | None) -> None:
    """此后本协程 (含它放进线程池的调用) 里挪进回收目录的每一项都记进 ``token`` 这条; None 停止."""
    _recording.set(token)


def recording() -> str | None:
    return _recording.get()


def note_move(source: Path, dest: Path) -> None:
    """回收目录挪动之前调用: 记下从哪挪到哪, 好在中断后挪回."""
    token = _recording.get()
    if _store is None or token is None:
        return
    path = _store / f"{token}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record.setdefault("moves", []).append([str(source), str(dest)])
    _write(path, record)
