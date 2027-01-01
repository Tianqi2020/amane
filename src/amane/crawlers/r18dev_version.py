"""r18dev 本机镜像库的版本: 库指纹 (``pg_database.oid``)、数据包导入时间与导入器记下的远端 ETag.

第一层 (``sources.db``) 的 r18dev 页面记录靠它: 页面的 ``origin_version`` 是指纹, ``origin_time`` 是导入时间. 导入是「灌临时库再改名」,
每次导入指纹都会变. (fork) 导入器在库里写一张导入记录表 (``amane_import_meta``), 版本先从这张表读 (各实例看到同一份);
没有表时照旧取导入器状态文件 (``r18_import.json``) 里记的导入时间 (老状态文件取修改时间); 没有状态文件 (手工导入的数据包) 时为空; 这里不再写 ``r18_seen.json`` (那份只给片商名同步的
``resolve_imported_at`` 用), 页面的 ``origin_version`` 在第一层里按 ``fetched_at`` 自然记下每个版本第一次出现的时刻.
**连接串与库名不出现在这里的任何返回值里**; 版本里只带状态文件的 ``etag`` / ``last_modified`` 这类键 (它还带下载地址, 不带出).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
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
BASIS_DB_META = "db_meta"
"""(fork) 导入时间取自库里的导入记录表."""
INSTANCE_FILENAME = "r18_instance_id"
"""(fork) 数据目录下区分实例 (开发版 / 正式版) 的随机编号; 不含路径."""
CACHE_SECONDS = 60.0
"""进程内缓存时间: 避免每部片多一次查询; 导入会换库、指纹跟着变, 这个时间内就能看到新版本."""


@dataclass(frozen=True, slots=True)
class R18Version:
    fingerprint: int | None
    imported_at: datetime | None
    basis: str | None
    """导入时间的依据 (``state_file`` / ``db_meta``); 没有导入时间为 ``None``."""
    etag: str | None
    last_modified: str | None
    dump_date: str | None = None  # (fork)
    filename: str | None = None  # (fork)
    instance_id: str | None = None  # (fork) 导入这份库的实例


def load_state(state_dir: Path | None) -> dict[str, Any]:
    """(fork) 状态文件内容; 没有 / 读不了 / 不是对象为空字典."""
    if state_dir is None:
        return {}
    try:
        data = json.loads((state_dir / STATE_FILENAME).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _mtime_stamp(state_dir: Path) -> str | None:
    try:
        stamp = (state_dir / STATE_FILENAME).stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")


def update_state(state_dir: Path, **changes: Any) -> None:
    """(fork) 状态文件里改这几个键, 其余保留. 老状态文件 (只在导入时写, 修改时间就是导入时间) 第一次改写时把导入时间记下来,
    免得之后每次检查都把「导入时间」往后推."""
    state = load_state(state_dir)
    if state and "imported_at" not in state and "last_check_at" not in state:
        state["imported_at"] = _mtime_stamp(state_dir)
    state.update(changes)
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / STATE_FILENAME
    partial = path.with_name(f"{path.name}.part")
    partial.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8", newline="\n")
    partial.replace(path)


def imported_at(state_dir: Path | None) -> str | None:
    """数据包的导入时间: 状态文件里记的 ``imported_at``; 老状态文件取修改时间; 没有这个文件、或只检查过没导入过为 ``None``."""
    if state_dir is None:
        return None
    state = load_state(state_dir)
    stamp = state.get("imported_at")
    if isinstance(stamp, str):
        return stamp
    if "imported_at" in state or "last_check_at" in state:
        return None
    return _mtime_stamp(state_dir)


VERSION_KEYS = ("filename", "size", "etag", "last_modified", "dump_date", "source", "imported_at")
"""(fork) 状态文件里描述「这一版」的键."""
SOURCE_UNKNOWN = "unknown"
"""(fork) 这一版不是经 amane 导入的, 什么都不知道."""


def version_snapshot(*records: Mapping[str, Any] | None) -> dict[str, Any]:
    """(fork) 依次取第一份认得出是哪个数据包 (有文件名或 ETag) 的记录 (库里的导入记录、状态文件); 都认不出记 ``source="unknown"``."""
    for record in records:
        if record and (record.get("filename") or record.get("etag")):
            out = {key: record.get(key) for key in VERSION_KEYS}
            if isinstance(stamp := out["imported_at"], datetime):
                out["imported_at"] = stamp.isoformat(timespec="seconds")
            return out
    return {**dict.fromkeys(VERSION_KEYS), "source": SOURCE_UNKNOWN}


def import_key(etag: Any, imported_at: Any, filename: Any) -> str:
    """(fork) 区分「这是哪一次导入」的键: ``etag|导入时间|文件名``."""
    stamp = imported_at.isoformat() if isinstance(imported_at, datetime) else imported_at
    return "|".join(str(part or "") for part in (etag, stamp, filename))


def external_key(meta: Mapping[str, Any] | None, own_id: str | None) -> str | None:
    """(fork) 库里的导入记录是外部程序 (或另一个实例) 写的就返回这次导入的键; 没有记录、或是本实例导入的为 ``None``."""
    if not meta or meta.get("instance_id") == own_id:
        return None
    return import_key(meta.get("etag"), meta.get("imported_at"), meta.get("filename"))


def read_instance_id(data_dir: Path | None) -> str | None:
    """(fork) 本实例的编号; 还没有为 ``None``."""
    if data_dir is None:
        return None
    try:
        return (data_dir / INSTANCE_FILENAME).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def instance_id(data_dir: Path) -> str:
    """(fork) 本实例的编号, 没有就生成一个写进数据目录."""
    if found := read_instance_id(data_dir):
        return found
    value = str(uuid.uuid4())
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / INSTANCE_FILENAME).write_text(value, encoding="utf-8", newline="\n")
    return value


async def _db_meta(db: R18Database) -> dict[str, Any] | None:
    """(fork) 库里的导入记录 (只读角色可读); 没有表 / 读不了为 ``None``."""
    try:
        async with db.session() as session:
            row = (await session.execute(text("SELECT * FROM public.amane_import_meta LIMIT 1"))).mappings().first()
        return dict(row) if isinstance(row, Mapping) else None
    except Exception as exc:  # 手工导入的库没有这张表
        logger.debug("r18dev import meta unavailable", error=type(exc).__name__)
        return None


async def db_import_record(db: R18Database | None) -> dict[str, Any] | None:
    """(fork) 定时检查用: 经运行时的只读库读导入记录; 没启用 / 没有表 / 读不了为 ``None``."""
    return None if db is None else await _db_meta(db)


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


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


_CACHE: WeakKeyDictionary[R18Database, tuple[float, R18Version]] = WeakKeyDictionary()


def reset_version_cache() -> None:
    """(fork) 导入 / 退回后丢掉缓存的版本."""
    _CACHE.clear()


async def mirror_version(db: R18Database, data_dir: Path | None) -> R18Version:
    """镜像库此刻的版本 (进程内缓存 ``CACHE_SECONDS`` 秒)."""
    cached = _CACHE.get(db)
    now = time.monotonic()
    if cached is not None and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    fingerprint = await r18_fingerprint(db)
    if fingerprint is None:
        # (fork) 连不上: 版本记成没取到, 不缓存, 也不拿状态文件里可能是旧版的导入时间顶上
        return R18Version(fingerprint=None, imported_at=None, basis=None, etag=None, last_modified=None)
    meta = await _db_meta(db)
    if meta is not None:
        stamp_at = meta.get("imported_at")
        version = R18Version(
            fingerprint=fingerprint,
            imported_at=stamp_at if isinstance(stamp_at, datetime) else None,
            basis=BASIS_DB_META if isinstance(stamp_at, datetime) else None,
            etag=_text(meta.get("etag")),
            last_modified=_text(meta.get("last_modified")),
            dump_date=_text(meta.get("dump_date")),
            filename=_text(meta.get("filename")),
            instance_id=_text(meta.get("instance_id")),
        )
    else:
        stamp = await asyncio.to_thread(imported_at, data_dir)
        state = await asyncio.to_thread(load_state, data_dir)
        version = R18Version(
            fingerprint=fingerprint,
            imported_at=datetime.fromisoformat(stamp) if stamp is not None else None,
            basis=BASIS_STATE_FILE if stamp is not None else None,
            etag=_text(state.get("etag")),
            last_modified=_text(state.get("last_modified")),
            dump_date=_text(state.get("dump_date")),
            filename=_text(state.get("filename")),
        )
    _CACHE[db] = (now, version)
    return version
