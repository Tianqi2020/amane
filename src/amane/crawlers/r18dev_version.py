"""r18dev 本机镜像库的版本: 库指纹 (``pg_database.oid``)、数据包导入时间与导入器记下的远端 ETag.

第一层 (``sources.db``) 的 r18dev 页面记录靠它: 页面的 ``origin_version`` 是指纹, ``origin_time`` 是导入时间. 导入是「灌临时库再改名」,
每次导入指纹都会变. 导入时间只取导入器状态文件 (``r18_import.json``) 的修改时间; 没有状态文件 (手工导入的数据包) 时为空; 这里不再写 ``r18_seen.json`` (那份只给片商名同步的
``resolve_imported_at`` 用), 页面的 ``origin_version`` 在第一层里按 ``fetched_at`` 自然记下每个版本第一次出现的时刻.
**连接串与库名不出现在这里的任何返回值里**; 状态文件只读 ``etag`` / ``last_modified`` 两个键 (它还带下载地址, 不碰).
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

import structlog
from sqlalchemy import text

if TYPE_CHECKING:
    from pathlib import Path

    from .r18dev import R18Database

logger = structlog.get_logger()

STATE_FILENAME = "r18_import.json"
"""导入器写已导入版本的状态文件 (在数据目录下)."""
SEEN_FILENAME = "r18_seen.json"
"""片商名同步记「指纹第一次被见到」的文件 (``resolve_imported_at``); 第一层不读."""
BASIS_STATE_FILE = "state_file"
CACHE_SECONDS = 60.0
"""进程内缓存时间: 避免每部片多一次查询; 导入会换库、指纹跟着变, 这个时间内就能看到新版本."""


@dataclass(frozen=True, slots=True)
class R18Version:
    fingerprint: int | None
    imported_at: datetime | None
    basis: str | None
    """导入时间的依据 (``state_file``); 没有导入时间为 ``None``."""
    etag: str | None
    last_modified: str | None


def imported_at(state_dir: Path | None) -> str | None:
    """数据包的导入时间: 导入器写已导入版本的状态文件的修改时间; 没有这个文件为 ``None``."""
    if state_dir is None:
        return None
    try:
        stamp = (state_dir / STATE_FILENAME).stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")


async def r18_fingerprint(db: R18Database) -> int | None:
    """r18dev 库本身的指纹 (``pg_database.oid``): 导入是「灌临时库再改名」, 每次导入都会变; 查不到为 ``None``."""
    try:
        async with db.session() as session:
            result = await session.execute(text("SELECT oid FROM pg_database WHERE datname = current_database()"))
            rows = result.all()
        return int(rows[0][0]) if rows and rows[0][0] is not None else None
    except Exception as exc:  # 只是版本标记, 查不到就留空
        logger.debug("r18dev fingerprint unavailable", error=type(exc).__name__)
        return None


async def resolve_imported_at(
    db: R18Database, state_dir: Path | None, *, persist: bool
) -> tuple[str | None, str | None]:
    """数据包的导入时间与它的来源 (``state_file`` / ``first_seen``).

    导入器写的状态文件 (``r18_import.json``) 的修改时间优先; 没有这个文件 (手工导入的数据包不经过导入器) 时取 r18dev 库指纹第一次被见到的时间
    (``r18_seen.json``, 指纹换了就重记; ``persist`` 为假 (预演) 时只读不写); 两个都取不到才是 ``(None, None)``. 「第一次见到」晚于或等于真正的导入时间.
    """
    stamp = imported_at(state_dir)
    if stamp is not None:
        return stamp, BASIS_STATE_FILE
    if state_dir is None:
        return None, None
    fingerprint = await r18_fingerprint(db)
    if fingerprint is None:
        return None, None
    path = state_dir / SEEN_FILENAME
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        seen = None
    if (
        isinstance(seen, dict)
        and seen.get("fingerprint") == str(fingerprint)
        and isinstance(seen.get("first_seen"), str)
    ):
        return seen["first_seen"], "first_seen"
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if persist:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"fingerprint": str(fingerprint), "first_seen": now}), encoding="utf-8", newline="\n"
            )
        except OSError:
            logger.warning("r18dev first-seen stamp could not be saved", path=str(path), exc_info=True)
    return now, "first_seen"


def _state_keys(state_dir: Path | None) -> tuple[str | None, str | None]:
    """状态文件里的 ``etag`` 与 ``last_modified`` (只取这两个键, 别的一概不读); 没有 / 读不了为空."""
    if state_dir is None:
        return None, None
    try:
        data = json.loads((state_dir / STATE_FILENAME).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    etag, modified = data.get("etag"), data.get("last_modified")
    return (etag if isinstance(etag, str) else None, modified if isinstance(modified, str) else None)


_CACHE: WeakKeyDictionary[R18Database, tuple[float, R18Version]] = WeakKeyDictionary()


async def mirror_version(db: R18Database, data_dir: Path | None) -> R18Version:
    """镜像库此刻的版本 (进程内缓存 ``CACHE_SECONDS`` 秒)."""
    cached = _CACHE.get(db)
    now = time.monotonic()
    if cached is not None and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    fingerprint = await r18_fingerprint(db)
    stamp = await asyncio.to_thread(imported_at, data_dir)
    etag, last_modified = await asyncio.to_thread(_state_keys, data_dir)
    version = R18Version(
        fingerprint=fingerprint,
        imported_at=datetime.fromisoformat(stamp) if stamp is not None else None,
        basis=BASIS_STATE_FILE if stamp is not None else None,
        etag=etag,
        last_modified=last_modified,
    )
    _CACHE[db] = (now, version)
    return version
