"""(fork) 各依赖项的操作记录: 每项一个文件 ``{log_dir}/dependencies/<名称>.log``, 一行一条."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

import structlog
from pydantic import BaseModel, ValidationError

from .. import failures  # (fork)

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger()

type EntryLevel = Literal["info", "warning", "error"]

_KEEP_BYTES = 512 * 1024
"""超过时只留后一半."""


class Entry(BaseModel):
    at: datetime
    level: EntryLevel
    text: str


class Journal:
    def __init__(self, folder: Path) -> None:
        self._folder = folder

    def path(self, name: str) -> Path:
        return self._folder / f"{name}.log"

    def write(self, name: str, text: str, level: EntryLevel = "info") -> None:
        """(同步) 写不进时只记程序日志, 不影响操作本身."""
        entry = Entry(at=datetime.now(UTC), level=level, text=text)
        path = self.path(name)
        try:
            with failures.watch("dependency_journal", "依赖安装日志写不进"):
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.is_file() and path.stat().st_size > _KEEP_BYTES:
                    tail = path.read_bytes()[-_KEEP_BYTES // 2 :]
                    path.write_bytes(tail[tail.find(b"\n") + 1 :])
                with path.open("a", encoding="utf-8") as out:
                    out.write(entry.model_dump_json() + "\n")
        except OSError as exc:
            logger.warning("dependency journal not written", dependency=name, problem=type(exc).__name__)

    def read(self, name: str, limit: int) -> list[Entry]:
        """(同步) 最近的 ``limit`` 条, 旧的在前. 认不出的行跳过."""
        try:
            with self.path(name).open(encoding="utf-8", errors="replace") as source:
                lines = deque(source, maxlen=limit)
        except OSError:
            return []
        entries: list[Entry] = []
        for line in lines:
            try:
                entries.append(Entry.model_validate_json(line))
            except ValidationError:
                continue
        return entries
