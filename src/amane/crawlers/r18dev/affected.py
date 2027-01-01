"""(fork) 换库前后本库影片查到的内容有什么不同.

旧库 (正式库) 与新库 (临时库) 各用一个管理连接引擎, 只读. 查法与刮削同一套 (``sites/r18dev.py``): ``R18Repository.get_detail``, 带番号、年份提示、
文件时长、路径与库里已核实的 content_id. 结果分四类: 仍能查到且没变 / 有变化 / 新查到 / 查不到了. 任何一部查询出错整个比对失败
(查不了不能当成查不到). 结果里不带连接串、库名、密码.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ... import task_issues
from .repository import R18Repository

if TYPE_CHECKING:
    from pathlib import Path

    from ..models import FileDuration, SearchHint
    from .models import R18VideoDetail

AFFECTED_DIR = "r18_affected"
_CHUNK = 200
_REPORT_NAME = re.compile(r"(?:\d{4}-\d{2}-\d{2}|unknown)-(\d{13})\.json")


@dataclass(frozen=True, slots=True)
class LibraryFilm:
    """一部本库影片的查询参数."""

    metadata_id: int
    number: str
    hint: SearchHint | None = None
    file_duration: FileDuration | None = None
    file_path: str | None = None
    preferred_cid: str | None = None


@dataclass(slots=True)
class AffectedReport:
    checked: int = 0
    unchanged: int = 0
    both_missing: int = 0
    changed: list[dict[str, Any]] = field(default_factory=list)
    newly: list[dict[str, Any]] = field(default_factory=list)
    lost: list[dict[str, Any]] = field(default_factory=list)

    @property
    def found(self) -> int:
        """旧库查得到、新库仍查得到的部数."""
        return self.unchanged + len(self.changed)

    @property
    def newly_count(self) -> int:
        return len(self.newly)

    @property
    def lost_numbers(self) -> list[str]:
        return [str(item["number"]) for item in self.lost]


async def _lookup(sessions: async_sessionmaker[AsyncSession], film: LibraryFilm) -> R18VideoDetail | None:
    async with sessions() as session:
        repository = R18Repository(session)
        args = (film.number, film.hint.year if film.hint else None, film.file_duration, film.hint, film.file_path)
        if film.preferred_cid is not None:
            return await repository.get_detail(*args, preferred_cid=film.preferred_cid)
        return await repository.get_detail(*args)


def _flat(detail: R18VideoDetail) -> dict[str, Any]:
    """逐键展开一层 (``video.title_ja``)."""
    out: dict[str, Any] = {}
    for key, value in detail.model_dump(mode="json").items():
        if isinstance(value, dict):
            out.update({f"{key}.{name}": item for name, item in value.items()})
        else:
            out[key] = value
    return out


def _comparable(value: Any) -> Any:
    """列表按内容比: 关联表查询没有固定顺序的, 顺序不同不算变."""
    if isinstance(value, list):
        return sorted(json.dumps(item, sort_keys=True, ensure_ascii=False) for item in value)
    return value


def field_changes(old: R18VideoDetail, new: R18VideoDetail) -> dict[str, dict[str, Any]]:
    before, after = _flat(old), _flat(new)
    return {
        key: {"before": before.get(key), "after": after.get(key)}
        for key in sorted(before.keys() | after.keys())
        if _comparable(before.get(key)) != _comparable(after.get(key))
    }


def _classify(
    report: AffectedReport, film: LibraryFilm, old: R18VideoDetail | None, new: R18VideoDetail | None
) -> None:
    report.checked += 1
    item: dict[str, Any] = {"metadata_id": film.metadata_id, "number": film.number}
    if old is None:
        if new is None:
            report.both_missing += 1
        else:
            report.newly.append({**item, "content_id": new.video.content_id})
        return
    if new is None:
        report.lost.append({**item, "content_id": old.video.content_id})
    elif changes := field_changes(old, new):
        report.changed.append({**item, "content_id": new.video.content_id, "fields": changes})
    else:
        report.unchanged += 1


async def compare_libraries(
    old_engine: AsyncEngine,
    new_engine: AsyncEngine,
    films: Sequence[LibraryFilm],
    *,
    concurrency: int,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> AffectedReport:
    old_sessions = async_sessionmaker(old_engine, class_=AsyncSession, expire_on_commit=False)
    new_sessions = async_sessionmaker(new_engine, class_=AsyncSession, expire_on_commit=False)
    gate = asyncio.Semaphore(concurrency)
    report = AffectedReport()

    async def one(film: LibraryFilm) -> tuple[LibraryFilm, R18VideoDetail | None, R18VideoDetail | None]:
        async with gate:
            return film, await _lookup(old_sessions, film), await _lookup(new_sessions, film)

    for start in range(0, len(films), _CHUNK):
        if progress is not None:
            await progress(start, len(films))
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(one(film)) for film in films[start : start + _CHUNK]]
        except* Exception as errors:
            raise errors.exceptions[0] from None
        for task in tasks:
            _classify(report, *task.result())
    return report


def write_report(
    data_dir: Path, dump_date: str | None, report: AffectedReport, *, keep: int, protect: Collection[str] = ()
) -> str:
    """写进 ``数据目录/r18_affected/<数据包日期>-<毫秒>.json``, 只留最近 ``keep`` 份 (``protect`` 里的文件名另外保留); 返回相对数据目录的文件名."""
    name = f"{dump_date or 'unknown'}-{int(time.time() * 1000)}.json"
    folder = data_dir / AFFECTED_DIR
    folder.mkdir(parents=True, exist_ok=True)
    body = {
        "dump_date": dump_date,
        "checked": report.checked,
        "counts": {
            "unchanged": report.unchanged,
            "changed": len(report.changed),
            "newly": len(report.newly),
            "lost": len(report.lost),
            "both_missing": report.both_missing,
        },
        "changed": report.changed,
        "newly": report.newly,
        "lost": report.lost,
    }
    partial = folder / f"{name}.part"
    partial.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    partial.replace(folder / name)
    _prune_reports(folder, keep, protect)
    return f"{AFFECTED_DIR}/{name}"


def _prune_reports(folder: Path, keep: int, protect: Collection[str]) -> None:
    """按文件名里的毫秒时间留最近 ``keep`` 份清单; 别的文件不碰; 删不掉只告警."""
    found = [(int(match.group(1)), path) for path in folder.iterdir() if (match := _REPORT_NAME.fullmatch(path.name))]
    for _stamp, path in sorted(found, reverse=True)[keep:]:
        if path.name in protect:
            continue
        try:
            path.unlink()
        except OSError as exc:
            task_issues.warn("r18 清理旧清单", path.name, exc)
