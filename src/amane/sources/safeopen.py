"""来源库 / 原文库共用的安全打开: 旁路写入不能把坏库越写越坏.

``sources.db`` 与 ``raw-pages.db`` 是旁路 (写失败不挡刮削), 所以打开时必须自己先确认「这是一个好的、认识的 SQLite 库」:

1. **连接前同步预检** (``precheck``): 主文件非空时头 16 字节必须是 ``SQLite format 3\\0``; 主文件不存在或 0 字节、却留着非空的
   ``-wal`` / ``-journal`` 时拒绝 (那是一个丢了主文件的库, 新建会把留下的日志当成新库的一部分回放, 数据人工处理).
2. 已存在的非空文件用 ``mode=rw`` 打开 (不会悄悄新建), 只有新建才用 ``rwc``.
3. ``user_version = 0`` 却已有不认识的表: 拒绝 (不是本程序建的库).
4. 打开失败只记一次 error, 之后冷却 ``COOLDOWN_SECONDS`` (10 分钟) 不再重试、不再刷日志; 重启后再试.

拒绝与失败统一抛 ``DatabaseUnavailable`` (``RuntimeError`` 子类), 旁路调用方据此静默放弃.
"""

from __future__ import annotations

import time
from pathlib import Path, PurePath, PureWindowsPath
from urllib.parse import quote

import aiosqlite
import structlog

from .. import failures

logger = structlog.get_logger()

SQLITE_MAGIC = b"SQLite format 3\x00"
COOLDOWN_SECONDS = 600.0


class DatabaseUnavailable(RuntimeError):
    """库打不开 / 不安全: 旁路写入应放弃, 不重试."""


class DatabaseTooNew(DatabaseUnavailable):
    """(fork) 库的表结构版本比本程序认识的新 (程序被退回旧版): 不读不写, 写入方要让任务记失败."""


def too_new(
    name: str, found: int, known: int, *, consequence: str = "这个库现在不读不写, 本应记进去的内容会丢"
) -> DatabaseTooNew:
    """(fork) 记 error 并进告警栏, 返回要抛的异常."""
    message = f"{name} 的表结构版本 {found} 比本程序认识的新 (本程序认到 {known})"
    logger.error("sqlite database newer than program", db=name, db_version=found, code_version=known)
    failures.note(
        f"db_newer:{name}",
        f"{name} 是更新版本的程序写过的",
        f"{message}. {consequence}",
        threshold=1,
        hint="换回新版程序; 一定要用旧版时, 停掉程序后用升级前备份换回这个库 (见 docs/dev/database.md「退回旧版」)",
    )
    return DatabaseTooNew(message)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def precheck(path: Path | str, name: str) -> bool:
    """同步预检; 返回「文件已存在且非空」(True 时用 ``mode=rw`` 打开). 不安全抛 ``DatabaseUnavailable``."""
    main = Path(path)
    size = _size(main)
    if size == 0:
        stray = [s for s in ("-wal", "-journal") if _size(main.with_name(main.name + s)) > 0]
        if stray:
            raise DatabaseUnavailable(
                f"{name} 主文件{'不存在' if not main.exists() else '是空的'}, 却留着非空的 {'/'.join(stray)}: 拒绝打开, 请人工处理"
            )
        return False
    try:
        with main.open("rb") as handle:
            head = handle.read(len(SQLITE_MAGIC))
    except OSError as exc:
        raise DatabaseUnavailable(f"{name} 读不了: {exc}") from exc
    if head != SQLITE_MAGIC:
        raise DatabaseUnavailable(f"{name} 不是 SQLite 库 (文件头不对): 拒绝打开, 请人工处理")
    return True


def _uri(path: Path, mode: str) -> str:
    return _uri_of(path.resolve(), mode)


def sqlite_uri(path: Path | str, mode: str) -> str:
    """``sqlite3.connect(..., uri=True)`` 用的 URI (同步连接也要处理 UNC 与盘符路径, 与本模块异步打开同一写法)."""
    return _uri(Path(path), mode)


def _uri_of(resolved: PurePath, mode: str) -> str:
    """SQLite URI. UNC 路径 (``\\\\server\\share\\x.db``) 不能用 ``as_uri()`` 的 ``file://server/share/...`` (SQLite 只认空的或 localhost 的
    authority, 会报 invalid uri authority), 要写成空 authority 加 ``//server/share/...``, 即 ``file:////server/share/x.db``."""
    text = str(resolved)
    if text.startswith("\\\\?\\UNC\\"):
        resolved = PureWindowsPath("\\\\" + text[8:])
        text = str(resolved)
    if text.startswith("\\\\") and not text.startswith("\\\\?\\"):
        return f"file://{quote(PureWindowsPath(text).as_posix(), safe='/:')}?mode={mode}"
    if isinstance(resolved, PureWindowsPath) and resolved.drive:
        # 不用 ``as_uri()``: 在非 Windows 上 ``Path(PureWindowsPath)`` 是相对路径会抛错, ``PurePath.as_uri`` 在 3.14 已弃用.
        return f"file:///{quote(resolved.as_posix(), safe='/:')}?mode={mode}"
    return f"{Path(resolved).as_uri()}?mode={mode}"


async def open_guarded(path: Path | str, name: str, known_tables: frozenset[str]) -> aiosqlite.Connection:
    """预检后打开; 还没写任何东西时检查「user_version=0 却有不认识的表」. 调用方在其后自行建表 / 设版本."""
    main = Path(path)
    exists = precheck(main, name)
    conn = await aiosqlite.connect(_uri(main, "rw" if exists else "rwc"), uri=True)
    try:
        if exists:
            async with conn.execute("PRAGMA user_version") as cur:
                row = await cur.fetchone()
            if int(row[0]) == 0 if row else True:
                async with conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ) as cur:
                    unknown = sorted({str(r[0]) for r in await cur.fetchall()} - known_tables)
                if unknown:
                    raise DatabaseUnavailable(
                        f"{name} 的表结构版本是 0 却有不认识的表 {unknown}: 不是本程序建的库, 拒绝打开"
                    )
    except BaseException:
        await conn.close()
        raise
    return conn


class OpenBackoff:
    """打开失败后的冷却: 期间 ``check`` 直接抛 (不记日志), ``fail`` 只在这里记一次 error."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._until = 0.0
        self._reason = ""
        self._error: type[DatabaseUnavailable] = DatabaseUnavailable

    def check(self) -> None:
        if self._until and time.monotonic() < self._until:
            raise self._error(self._reason)  # (fork) 冷却期内仍分得清是不是「库比程序新」
        self._until = 0.0

    def fail(self, exc: BaseException) -> DatabaseUnavailable:
        self._reason = f"{self._name} 打开失败 (冷却 {int(COOLDOWN_SECONDS // 60)} 分钟内不再重试): {exc}"
        self._until = time.monotonic() + COOLDOWN_SECONDS
        self._error = type(exc) if isinstance(exc, DatabaseUnavailable) else DatabaseUnavailable
        logger.error("sqlite open failed", db=self._name, error=str(exc), cooldown_s=COOLDOWN_SECONDS)
        if isinstance(exc, DatabaseUnavailable):
            return exc
        return DatabaseUnavailable(self._reason)
