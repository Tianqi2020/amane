"""把 r18 PostgreSQL dump 导入用户自备的 PG 实例.

全程在临时库进行; schema 校验通过后才换名为正式库 (先把旧库改名让位, 换名失败时改回; 两步之间正式库名短暂不存在).
导入失败不允许污染线上镜像; 坏 dump 最多导致一次被跳过的导入.
依赖外部 ``psql`` (容器需 postgresql-client).
"""

import asyncio
import gzip
import hashlib
import math
import os
import re
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence  # (fork) AsyncGenerator
from contextlib import asynccontextmanager, suppress  # (fork)
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol  # (fork) Literal
from urllib.parse import quote, urlencode, urljoin, urlsplit

import structlog
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from ... import task_issues  # (fork)
from ...net.errors import RequestError
from ...secret_scrub import scrub_text
from ...utils.process import kill_and_reap
from ...version import get_version
from .repository import R18Repository

if TYPE_CHECKING:
    from ...config import R18Config
    from ...net.http import WebClient

logger = structlog.get_logger()

_DUMP_MAX_BYTES = 8 * 1024**3
"""dump 压缩包的下载上限. 这份元数据 dump 的压缩包按百 MB 到 GB 计, 8 GiB 留出一个数量级的余量, 只挡失控传输与磁盘写满."""

PROGRAM_UA = "amane" if get_version() == "unknown" else f"amane/{get_version()}"
"""(fork) 对数据包入口用程序自己的 UA (浏览器式 UA 会被 Cloudflare 质询); 不带任何个人信息、网址或邮箱."""

META_TABLE = "amane_import_meta"
"""(fork) 导入记录表 (一行), 换名前建在新库里, 各实例从库里读版本."""

ROW_COUNT_TABLES = ("derived_video", "derived_actress", "derived_video_actress")
"""(fork) 换库前比行数的主表 (都在结构探针里)."""

_TEMP_PREFIX = "amane-r18-import-"
_LOCK_KEY = 0x72313864657601
"""(fork) 导入与退回互斥的 advisory lock 键 (任意固定值)."""
_LOCK_DB = "postgres"
"""(fork) 持锁连接所在的库: advisory lock 按库区分, 各实例须连同一个; 不能用 ``template1`` (有别的会话连着时 ``CREATE DATABASE`` 会失败)."""
BUSY_MESSAGE = "另一个 r18dev 导入或退回在跑"  # (fork)
_ETAG_PART_MIB = (5, 8, 15, 16, 64)
_DUMP_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})\.sql\.gz$")
_MD5_ETAG = re.compile(r"([0-9a-fA-F]{32})(?:-(\d+))?")


class RemoteMeta(NamedTuple):
    filename: str
    size: int
    etag: str | None
    file_url: str
    last_modified: str | None = None  # (fork)
    dump_date: str | None = None
    """(fork) 数据包日期 ``YYYY-MM-DD``: 文件名里的日期, 取不到用 ``Last-Modified`` 的日期."""
    source: str = "entry"
    """(fork) ``entry`` (数据包地址) / ``bucket`` (存储桶目录)."""

    def same_as(self, other: RemoteMeta | None) -> bool:
        if other is None:
            return False
        if self.etag and other.etag:
            return self.etag == other.etag
        return self.filename == other.filename and self.size == other.size


class AffectedLike(Protocol):
    """(fork) 本库影片比对结果里导入器要看的部分 (``affected.AffectedReport``)."""

    @property
    def checked(self) -> int: ...

    @property
    def found(self) -> int: ...

    @property
    def newly_count(self) -> int: ...

    @property
    def lost_numbers(self) -> Sequence[str]: ...


type CompareDatabases = Callable[[str, str], Awaitable[AffectedLike]]
"""(fork) ``(正式库名, 临时库名) -> 比对结果``; 只读两边."""


class RollbackOutcome(NamedTuple):
    success: bool
    error: str = ""
    replaced: Mapping[str, Any] | None = None
    """(fork) 被换下的那一版的导入记录 (没有记录表为 ``None``)."""
    restored: Mapping[str, Any] | None = None
    """(fork) 换回来的那一版的导入记录 (没有记录表为 ``None``)."""


class R18Importer:
    def __init__(self, config: R18Config, web_client: WebClient):
        self.config = config
        self.client = web_client
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep  # (fork) 换名重试的等待 (测试可换)
        self.rejected: str | None = None
        """(fork) 最近一次 ``run`` 因没过门槛 (行数、本库影片查不到) 而没换库时的原因."""
        self.rejected_kind: Literal["rows", "lost"] = "lost"
        """(fork) ``rejected`` 有值时是哪一道门槛."""

    @asynccontextmanager
    async def _exclusive(self) -> AsyncGenerator[bool]:
        """(fork) 跨 worker / 实例互斥: 交出是否拿到锁; 退出时释放 (连接断开也自动释放)."""
        engine = create_async_engine(
            self.config.admin_url(_LOCK_DB), isolation_level="AUTOCOMMIT", hide_parameters=True
        )
        try:
            async with engine.connect() as conn:
                key = {"k": _LOCK_KEY}
                locked = bool((await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), key)).scalar())
                try:
                    yield locked
                finally:
                    if locked:
                        with suppress(Exception):  # 长时间空闲的连接可能已被服务器断开, 锁随之释放
                            await conn.execute(text("SELECT pg_advisory_unlock(:k)"), key)
        finally:
            await engine.dispose()

    async def fetch_remote_meta(self) -> RemoteMeta | None:
        """(fork) 远端最新一份数据包的信息; 取不到为 ``None``.

        入口给跳转就跟过去, 直接给 ``.gz`` 文件地址的照用; 其余 (质询页、连不上) 退到存储桶目录取日期最新的一份.
        """
        url = self.config.download_url
        if not url:
            return None

        actual_url: str | None = None  # (fork)
        source = "entry"
        try:
            # (fork)
            resp = await self.client.request("HEAD", url, headers={"User-Agent": PROGRAM_UA}, allow_redirects=False)
        except RequestError as exc:
            logger.warning("r18 download HEAD failed", error=exc.message)
        else:  # (fork)
            location = resp.headers.get("Location")
            if location:
                actual_url = urljoin(url, location)
            elif urlsplit(url).path.endswith(".gz"):
                actual_url = url  # 设置里直接填的文件地址
        if actual_url is None:
            if not self.config.bucket_list_url:
                return None
            actual_url = await self._bucket_latest()
            source = "bucket"
            if actual_url is None:
                return None

        try:
            s3_resp = await self.client.request("HEAD", actual_url, headers={"User-Agent": PROGRAM_UA})  # (fork)
        except RequestError as exc:
            logger.warning("r18 dump HEAD failed", url=actual_url, error=exc.message)
            return None

        headers = s3_resp.headers
        filename = urlsplit(actual_url).path.split("/")[-1] or "r18.sql.gz"  # (fork) 不带查询串
        last_modified = headers.get("last-modified") or None
        return RemoteMeta(
            filename=filename,  # (fork)
            size=int(headers.get("content-length", 0) or 0),
            etag=(headers.get("etag", "") or "").strip('"') or None,
            file_url=actual_url,
            last_modified=last_modified,  # (fork)
            dump_date=dump_date_of(filename, last_modified),
            source=source,
        )

    async def _bucket_latest(self) -> str | None:
        """(fork) 存储桶目录 (S3 ListObjectsV2) 里文件名日期最新的一份的地址; 读不到为 ``None``."""
        base = self.config.bucket_list_url
        latest: tuple[str, str] | None = None
        token: str | None = None
        for _ in range(20):  # 一页 1000 个键, 20 页足够
            listing = base if token is None else f"{base}&{urlencode({'continuation-token': token})}"
            try:
                resp = await self.client.request("GET", listing, headers={"User-Agent": PROGRAM_UA})
                root = ET.fromstring(resp.text)
            except (RequestError, ET.ParseError) as exc:
                logger.warning("r18 bucket listing failed", error=str(exc))
                return None
            for node in root.findall("{*}Contents"):
                key = node.findtext("{*}Key") or ""
                if (found := _DUMP_DATE.search(key)) and (latest is None or found.group(1) > latest[0]):
                    latest = (found.group(1), key)
            token = root.findtext("{*}NextContinuationToken")
            if not token:
                break
        if latest is None:
            logger.warning("r18 bucket listing has no dump")
            return None
        parts = urlsplit(base)
        return f"{parts.scheme}://{parts.netloc}/{quote(latest[1])}"

    async def run(
        self,
        current_meta: RemoteMeta | None = None,
        *,
        meta: RemoteMeta | None = None,
        compare: CompareDatabases | None = None,
        allow_lost_hits: bool = False,
        instance_id: str | None = None,
        same_as_live: bool = False,
    ) -> tuple[bool, str, RemoteMeta | None]:
        # 与远程一致时跳过, 返回 success=True. (fork) ``meta`` 给了就不再探测远端; ``compare`` 给了且正式库在时, 换名前比本库影片;
        # ``same_as_live``: 重导的就是正式库这一份, 上一版保持不动.
        if not self.config.dsn:
            return False, "r18.dsn 未配置", None

        admin_template = create_async_engine(
            self.config.admin_url("template1"), isolation_level="AUTOCOMMIT", hide_parameters=True
        )
        self.rejected = None  # (fork)
        pending_db: list[str] = []  # (fork, Q373) 还没换成正式库的临时库, 失败或取消时删掉
        try:
            async with self._exclusive() as locked:  # (fork)
                if not locked:
                    return False, BUSY_MESSAGE, None
                try:
                    await self._clean_leftovers(admin_template)  # (fork) 以前被强杀时留下的临时库与临时目录
                    # 探测远程 dump, 与已导入版本一致则跳过.
                    if meta is None:
                        meta = await self.fetch_remote_meta()
                    if meta and meta.same_as(current_meta):
                        logger.info("r18 dump unchanged, skip import", etag=meta.etag)
                        return True, "", meta

                    file_url = meta.file_url if meta else self.config.download_url
                    filename = meta.filename if meta else "r18.sql.gz"
                    if not file_url:
                        return False, "无下载地址且未配置 download_url", None

                    # 下载并解压.
                    with tempfile.TemporaryDirectory(prefix=_TEMP_PREFIX) as tmp:
                        sql_file, error = await self._download_dump(
                            Path(tmp), file_url, filename, meta.etag if meta else None
                        )
                        if sql_file is None:
                            return False, error, None
                        temp_db = await self._temp_db_name(admin_template)
                        logger.debug("r18 import creating temp db", db=temp_db)
                        pending_db.append(temp_db)  # (fork, Q373)
                        if error := await self._load_temp_db(admin_template, temp_db, sql_file):
                            return False, error, None
                        # (fork) 行数与本库命中的门槛; 任一条不过就不换名 (临时库在 finally 里删)
                        if error := await self._gate(admin_template, temp_db, compare, allow_lost_hits):
                            self.rejected = error
                            return False, error, None
                        await self._write_meta(temp_db, meta, instance_id)

                        # 校验通过后换名.
                        logger.debug("r18 import swapping db", old=temp_db, new=self.config.db_name)
                        try:  # (fork, Q374)
                            await self._swap_db(
                                admin_template, temp_db, keep=self.config.keep_previous and not same_as_live
                            )
                        except _LiveDbLost:  # (fork, Q374) 旧库改不回原名: 新旧两份都留着
                            pending_db.clear()
                            raise
                        pending_db.clear()
                        logger.debug("r18 import db swapped", old=temp_db, new=self.config.db_name)

                        # (fork) 已经换完: 授权没做成只记警告, 不能算整次失败 (状态还要照常记下)
                        await self._grant_readonly(admin_template)

                    logger.info("r18 import complete", db=self.config.db_name)
                    return True, "", meta
                finally:
                    for leftover in pending_db:  # (fork, Q373) 在锁内删
                        await self._drop_leftover(admin_template, leftover)
        except Exception as e:
            logger.exception(
                "r18 import failed", db=self.config.db_name, meta=meta and meta._asdict()
            )  # (fork) 字典才过遮蔽
            return False, f"导入异常: {self._scrub(str(e))}", None
        finally:
            await admin_template.dispose()

    async def _download_dump(
        self, tmp_path: Path, file_url: str, filename: str, etag: str | None
    ) -> tuple[Path | None, str]:
        """(fork) 下载、核对校验值、解压; 返回 SQL 文件, 失败时是 ``(None, 错误文案)``."""
        archive = tmp_path / filename
        logger.debug("r18 import downloading", url=file_url, target=str(archive))
        if not await self.client.download(file_url, archive, max_bytes=_DUMP_MAX_BYTES):
            return None, "下载 dump 失败"
        logger.debug("r18 dump downloaded", path=str(archive), size=archive.stat().st_size)
        if error := await self._verify_checksum(archive, etag):  # (fork)
            return None, error

        sql_file = tmp_path / (archive.stem or "r18.sql")
        logger.debug("r18 import decompressing", src=str(archive), dst=str(sql_file))
        await asyncio.to_thread(_gunzip, archive, sql_file)
        logger.debug("r18 dump decompressed", path=str(sql_file))
        return sql_file, ""

    async def _load_temp_db(self, admin_template, temp_db: str, sql_file: Path) -> str | None:
        """(fork) 建临时库、灌数据、查结构、建索引; 结构不过返回错误文案."""
        async with admin_template.connect() as conn:
            await _create_db(conn, temp_db)
        logger.debug("r18 import temp db created", db=temp_db)

        # 导入临时库并校验 schema.
        await self._psql_import(sql_file, temp_db)

        ok, verr = await self._validate(temp_db)
        if not ok:
            logger.warning("r18 import schema validation failed", db=temp_db, error=verr)
            return f"schema 校验失败, 已回滚: {verr}"
        logger.debug("r18 import schema validated", db=temp_db)

        await self._ensure_indexes(temp_db)
        return None

    async def _gate(
        self, admin_template, temp_db: str, compare: CompareDatabases | None, allow_lost_hits: bool
    ) -> str | None:
        """(fork) 换库前与正式库比行数和本库影片; 没有正式库不比."""
        async with admin_template.connect() as conn:
            if not await _db_exists(conn, self.config.db_name):
                return None
        if compare is not None:  # 手工灌的正式库缺索引时单条查询要几秒, 比对前先补 (失败只告警)
            await self._ensure_indexes(self.config.db_name)
        if error := await self._check_row_counts(temp_db):
            self.rejected_kind = "rows"
            return error
        if compare is None:
            return None
        self.rejected_kind = "lost"
        return self._check_lost_hits(await compare(self.config.db_name, temp_db), allow_lost_hits)

    # -- (fork) 只读角色 ---------------------------------------------------

    async def _grant_readonly(self, admin_template) -> None:
        """换名之后建只读角色并授权; 没做成只记警告."""
        logger.debug("r18 import ensuring readonly role")
        try:
            await self._ensure_readonly_role(admin_template)
        except Exception as exc:
            message = self._scrub(str(exc))
            task_issues.warn("r18 已换库、授权没做成", self.config.db_name, message)
            logger.warning("r18 readonly grant failed", db=self.config.db_name, error=message)

    async def _readonly_login_works(self) -> bool:
        """(fork) 设置里的只读账号和密码现在连不连得上正式库."""
        engine = None
        try:
            engine = create_async_engine(
                self.config.read_url(), connect_args={"timeout": self.config.connect_timeout}, hide_parameters=True
            )
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception as exc:  # 账号还没建 / 密码改了: 照常建或改
            logger.debug("r18 readonly login failed", error=type(exc).__name__)
            return False
        finally:
            if engine is not None:
                await engine.dispose()

    async def ensure_readonly(self) -> None:
        """(fork) 不换库时给正式库补一次只读授权 (上次换库后可能没做成); 正式库不在就不做, 失败只记警告."""
        live = self.config.db_name
        admin = None
        try:
            admin = create_async_engine(
                self.config.admin_url("template1"), isolation_level="AUTOCOMMIT", hide_parameters=True
            )
            async with admin.connect() as conn:
                if not await _db_exists(conn, live):
                    return
            # 连得上就不再发密码 (``ALTER ROLE ... PASSWORD`` 的语句可能进 PG 日志); 授权与超时照常补
            await self._ensure_readonly_role(admin, set_password=not await self._readonly_login_works())
        except Exception as exc:
            message = self._scrub(str(exc))
            task_issues.warn("r18 补只读授权", live, message)
            logger.warning("r18 readonly grant failed", db=live, error=message)
        finally:
            if admin is not None:
                await admin.dispose()

    async def _drop_leftover(self, admin_template, db_name: str) -> None:
        """(fork, Q373) 删掉用不上的临时库 / 旧库; 删不掉只告警, 不改变导入结果."""
        try:
            async with admin_template.connect() as conn:
                await _drop_db(conn, db_name)
        except Exception as exc:
            task_issues.warn("r18 删除临时库", db_name, exc)
            logger.warning("r18 import leftover db not dropped", db=db_name, error=self._scrub(str(exc)))

    async def _swap_db(self, admin_template, temp_db: str, *, keep: bool) -> None:
        """(fork, Q374) 旧库改名让位 -> 临时库改为正式名 -> 删旧库; 任一步失败时把已改的名改回.
        ``keep`` 时旧库改名为 ``<库名>_prev`` 留一版: 更早的那份先挪到 ``_old_<毫秒>``, 全部成功后才删, 失败时改回来.
        不 ``keep`` 时 ``_prev`` 不动."""
        live = self.config.db_name
        aside = f"{live}_old_{temp_db.rsplit('_', 1)[-1]}"
        async with admin_template.connect() as conn:
            done: list[tuple[str, str]] = []
            replacing = await _db_exists(conn, live)
            try:
                if replacing:
                    target = aside
                    if keep:
                        target = self.previous_db_name
                        if await _db_exists(conn, target):
                            await _rename_db(conn, target, aside)
                            done.append((target, aside))
                    await self._rename_live(conn, live, target)
                    done.append((live, target))
                await _rename_db(conn, temp_db, live)
            except BaseException:
                await self._undo_swap(conn, done, temp_db)
                raise
            leftover = replacing and await _db_exists(conn, aside)
        if leftover:
            await self._drop_leftover(admin_template, aside)

    async def _rename_live(self, conn: AsyncConnection, live: str, target: str) -> None:
        """(fork) 正式库让位: 有连接赖着时改名会失败, 按 ``swap_retries`` 重试 (``_rename_db`` 每次先断开连接)."""
        for attempt in range(self.config.swap_retries + 1):
            try:
                await _rename_db(conn, live, target)
                return
            except Exception:
                if attempt == self.config.swap_retries:
                    raise
                logger.warning("r18 live db rename failed, retrying", db=live, attempt=attempt + 1, exc_info=True)
                await self._sleep(attempt + 1)

    async def _undo_swap(self, conn: AsyncConnection, done: list[tuple[str, str]], temp_db: str) -> None:
        """(fork, Q374) 换名失败后倒着改回; 正式库改不回原名抛 ``_LiveDbLost``."""
        live = self.config.db_name
        for old, new in reversed(done):
            try:
                await _rename_db(conn, new, old)
            except Exception as restore:
                logger.error("r18 import db name not restored", current=new, wanted=old, temp=temp_db)
                if old == live:
                    raise _LiveDbLost(f"换名失败且旧库改不回原名, 旧库在 {new}, 新库在 {temp_db}") from restore
                task_issues.warn("r18 上一版库名没改回", old, f"现在叫 {new}: {self._scrub(str(restore))}")

    @property
    def previous_db_name(self) -> str:
        return f"{self.config.db_name}_prev"

    # -- (fork) 残留清理 --------------------------------------------------

    async def _clean_leftovers(self, admin_template) -> None:
        """删掉本库名下残留的临时库 / 让位旧库 / 退回中间库与系统临时目录里的残留目录. 正式库不在时不删任何库 (旧库可能是仅有的一份);
        开着保留上一版却没有 ``_prev`` 时, 让位旧库与中间库也不删 (强杀在换名中途, 它就是上一版). 只认本程序的格式
        (后缀后是 13 位毫秒), 手工起名的不碰. 还有别的连接在用的库 (另一个实例正在导入) 不动; 删不掉只告警."""
        await asyncio.to_thread(_clean_temp_dirs, time.time(), self.config.stale_temp_hours * 3600)
        live = self.config.db_name
        pattern = re.compile(rf"{re.escape(live)}_(?:import|rb|old)_\d{{13}}")
        try:
            async with admin_template.connect() as conn:
                if not await _db_exists(conn, live):
                    return
                names = [n for n in await _list_databases(conn) if pattern.fullmatch(n)]
                only_copy = self.config.keep_previous and not await _db_exists(conn, self.previous_db_name)
                busy = {n for n in names if await _connection_count(conn, n)}
        except Exception as exc:
            task_issues.warn("r18 清理残留临时库", live, self._scrub(str(exc)))
            return
        for name in names:
            if only_copy and not name.startswith(f"{live}_import_"):
                task_issues.warn("r18 清理残留临时库", name, f"没有 {self.previous_db_name}, 它可能是上一版, 不删")
                continue
            if name in busy:
                task_issues.warn("r18 清理残留临时库", name, "还有连接在用, 这次不删")
                continue
            await self._drop_leftover(admin_template, name)

    # -- (fork) 换库前的核对 ----------------------------------------------

    async def _verify_checksum(self, archive: Path, etag: str | None) -> str | None:
        """下载下来的包按 S3 的 ETag 核对; 返回错误文案, 过了或没法核对 (只告警) 为 ``None``."""
        found = _MD5_ETAG.fullmatch(etag or "")
        if found is None:
            task_issues.warn("r18 校验值核对", archive.name, "远端没给 MD5 形式的 ETag, 这次没核对")
            return None
        digest, parts = found.group(1).lower(), found.group(2)
        if parts is None:
            actual = await asyncio.to_thread(file_md5, archive)
            return None if actual == digest else f"校验值对不上, 已回滚: ETag {etag}, 整文件 MD5 {actual}"
        count = int(parts)
        size = archive.stat().st_size
        sizes = [mib * 1024**2 for mib in _ETAG_PART_MIB if math.ceil(size / (mib * 1024**2)) == count]
        for part_size in sizes:
            if await asyncio.to_thread(multipart_etag, archive, part_size) == f"{digest}-{count}":
                return None
        tried = ", ".join(str(x // 1024**2) for x in sizes) or "无"
        return f"校验值对不上, 已回滚: ETag {etag}, 文件 {size} 字节, 试过的段长 (MiB): {tried}"

    async def _count_rows(self, db_name: str) -> dict[str, int]:
        """主表行数; 表读不出的不在结果里."""
        engine = create_async_engine(self.config.admin_url(db_name), hide_parameters=True)
        out: dict[str, int] = {}
        try:
            for table in ROW_COUNT_TABLES:
                try:
                    async with engine.connect() as conn:
                        # table 来自本模块常量
                        out[table] = int((await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar() or 0)
                except ProgrammingError as exc:
                    task_issues.warn("r18 行数核对", f"{db_name}.{table}", self._scrub(str(exc)))
        finally:
            await engine.dispose()
        return out

    async def _check_row_counts(self, temp_db: str) -> str | None:
        old = await self._count_rows(self.config.db_name)
        new = await self._count_rows(temp_db)
        keep = 1 - self.config.max_row_drop_pct / 100
        for table, before in old.items():
            after = new.get(table, 0)
            if after < before * keep:
                return (
                    f"行数减少超过 {self.config.max_row_drop_pct:g}%, 已回滚: {table} 现在 {before} 行, 新包 {after} 行"
                )
        return None

    def _check_lost_hits(self, report: AffectedLike, allow_lost_hits: bool) -> str | None:
        lost = report.lost_numbers
        if allow_lost_hits or len(lost) <= self.config.max_lost_hits:
            return None
        listed = ", ".join(lost[:50]) + (" 等" if len(lost) > 50 else "")
        return (
            f"本库影片查不到的超过 {self.config.max_lost_hits} 部, 已回滚: 核对 {report.checked} 部, "
            f"仍能查到 {report.found}、新查到 {report.newly_count}、查不到 {len(lost)} ({listed})"
        )

    # -- (fork) 导入记录表 ------------------------------------------------

    async def _write_meta(self, db_name: str, meta: RemoteMeta | None, instance_id: str | None) -> None:
        engine = create_async_engine(self.config.admin_url(db_name), isolation_level="AUTOCOMMIT", hide_parameters=True)
        try:
            async with engine.connect() as conn:
                await conn.execute(text(f"DROP TABLE IF EXISTS {META_TABLE}"))
                await conn.execute(
                    text(
                        f"CREATE TABLE {META_TABLE} (imported_at timestamptz NOT NULL, filename text, etag text, "
                        "size bigint, last_modified text, dump_date text, source text, instance_id text, "
                        "amane_version text)"
                    )
                )
                await conn.execute(
                    text(
                        f"INSERT INTO {META_TABLE} VALUES (:imported_at, :filename, :etag, :size, :last_modified, "
                        ":dump_date, :source, :instance_id, :amane_version)"
                    ),
                    {
                        "imported_at": datetime.now(UTC),
                        "filename": meta.filename if meta else None,
                        "etag": meta.etag if meta else None,
                        "size": meta.size if meta else None,
                        "last_modified": meta.last_modified if meta else None,
                        "dump_date": meta.dump_date if meta else None,
                        "source": meta.source if meta else None,
                        "instance_id": instance_id,
                        "amane_version": get_version(),
                    },
                )
        finally:
            await engine.dispose()

    async def read_meta(self, db_name: str | None = None) -> dict[str, Any] | None:
        """库里的导入记录 (默认正式库); 没有表、库不在、读不了都为 ``None``."""
        engine = None
        try:
            engine = create_async_engine(self.config.admin_url(db_name or self.config.db_name), hide_parameters=True)
            async with engine.connect() as conn:
                row = (await conn.execute(text(f"SELECT * FROM {META_TABLE} LIMIT 1"))).mappings().first()
            return dict(row) if isinstance(row, Mapping) else None
        except Exception as exc:
            logger.debug("r18 import meta unavailable", error=type(exc).__name__)
            return None
        finally:
            if engine is not None:
                await engine.dispose()

    # -- (fork) 退回上一版 ------------------------------------------------

    async def rollback(self) -> RollbackOutcome:
        """正式库 -> ``_rb_``, ``_prev`` -> 正式库, ``_rb_`` -> ``_prev`` (再退一次就换回来); 哪步失败都把已改的名改回.
        换名前先核 ``_prev`` 的结构; 与导入互斥."""
        if not self.config.dsn:
            return RollbackOutcome(False, "r18.dsn 未配置")
        try:
            async with self._exclusive() as locked:
                if not locked:
                    return RollbackOutcome(False, BUSY_MESSAGE)
                return await self._rollback_locked()
        except Exception as exc:
            logger.exception("r18 rollback failed", db=self.config.db_name)
            return RollbackOutcome(False, f"退回异常: {self._scrub(str(exc))}")

    async def _rollback_locked(self) -> RollbackOutcome:
        live, prev = self.config.db_name, self.previous_db_name
        admin = create_async_engine(
            self.config.admin_url("template1"), isolation_level="AUTOCOMMIT", hide_parameters=True
        )
        try:
            async with admin.connect() as conn:
                if not await _db_exists(conn, prev):
                    return RollbackOutcome(False, f"没有上一版可退回 (库 {prev} 不存在)")
            ok, verr = await self._validate(prev)
            if not ok:
                return RollbackOutcome(False, f"上一版库结构检查不过, 没有退回: {self._scrub(verr)}")
            current = await self.read_meta(live)
            rb = f"{live}_rb_{int(time.time() * 1000)}"
            async with admin.connect() as conn:
                done: list[tuple[str, str]] = []
                steps = [(prev, live)]
                if await _db_exists(conn, live):
                    steps = [(live, rb), (prev, live), (rb, prev)]
                try:
                    for old, new in steps:
                        if old == live:  # 第一步: 正式库让位, 有连接赖着时重试
                            await self._rename_live(conn, old, new)
                        else:
                            await _rename_db(conn, old, new)
                        done.append((old, new))
                except BaseException as exc:
                    for old, new in reversed(done):
                        try:
                            await _rename_db(conn, new, old)
                        except Exception as restore:
                            logger.error("r18 rollback names not restored", current=new, wanted=old)
                            raise _LiveDbLost(f"退回失败且库名改不回: {new} 应为 {old}") from restore
                    raise exc
            # 名字已经换完: 补授权 / 索引没做成只记警告 (报失败会引人重跑, 重跑又换回去)
            await self._grant_readonly(admin)
            await self._ensure_indexes(live)
            return RollbackOutcome(True, replaced=current, restored=await self.read_meta(live))
        finally:
            await admin.dispose()

    def _scrub(self, message: str) -> str:
        """异常文本里的 read_password / dsn 密码换成 ``***`` (驱动与 psql 的报错可能原样带出连接串)."""
        secrets = {self.config.read_password}
        if self.config.dsn:
            try:
                secrets.add(make_url(self.config.dsn).password or "")
            except Exception:
                secrets.add(self.config.dsn)
        for secret in sorted((x for x in secrets if x), key=len, reverse=True):
            message = message.replace(secret, "***")
        return scrub_text(message)

    async def _temp_db_name(self, engine) -> str:
        # 临时库名用 PG clock, 避免客户端时钟不确定.
        async with engine.connect() as conn:
            epoch = (await conn.execute(text("SELECT (extract(epoch from clock_timestamp()) * 1000)::bigint"))).scalar()
        return f"{self.config.db_name}_import_{epoch}"

    async def _psql_import(self, sql_file: Path, db_name: str) -> None:
        # dump 含 COPY / 函数等, 必须用原生 psql -f.
        if not self.config.dsn:
            raise RuntimeError("r18.dsn 未配置")
        logger.info("r18 import psql starting", db=db_name, file=str(sql_file), size=sql_file.stat().st_size)
        url = make_url(self.config.dsn)
        cmd = [
            self.config.psql_path,
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            url.host or "localhost",
            "-p",
            str(url.port or 5432),
            "-U",
            url.username or "postgres",
            "-d",
            _psql_dbname_arg(db_name),  # (fork)
            "-f",
            str(sql_file),
        ]
        env = os.environ.copy()
        if url.password:
            env["PGPASSWORD"] = url.password

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env
        )
        try:  # (fork)
            _, stderr = await proc.communicate()
        except asyncio.CancelledError:
            # 导入任务被取消 (Q23): psql 不能留在后台继续往临时库写.
            await kill_and_reap(proc)
            raise
        if proc.returncode != 0:
            raise RuntimeError(f"psql 导入失败 (退出码 {proc.returncode}): {stderr.decode(errors='replace')[:2000]}")
        logger.info("r18 import psql done", db=db_name)

    async def _validate(self, db_name: str) -> tuple[bool, str]:
        # 任一探针失败即不兼容, 拒绝换名.
        logger.debug("r18 import validating schema", db=db_name, probes=len(R18Repository.schema_probes()))
        engine = create_async_engine(self.config.admin_url(db_name), hide_parameters=True)  # (fork)
        try:
            async with engine.connect() as conn:
                for probe in R18Repository.schema_probes():
                    try:
                        await conn.execute(text(probe))
                    except Exception as e:
                        return False, f"探针失败 [{probe[:60]}...]: {e}"
            return True, ""
        finally:
            await engine.dispose()

    async def ensure_indexes(self) -> list[str] | None:
        """(fork) 不导入时给正式库补建缺的索引; 返回新建的索引名, 建失败 (只告警) 为 ``None``."""
        return await self._ensure_indexes(self.config.db_name)

    async def _ensure_indexes(self, db_name: str) -> list[str] | None:
        """补建查询依赖的索引; 失败只影响查询速度, 不拒绝导入. 返回新建的索引名, 失败为 ``None``."""
        engine = None
        built: list[str] = []
        try:
            engine = create_async_engine(
                self.config.admin_url(db_name), isolation_level="AUTOCOMMIT", hide_parameters=True
            )
            async with engine.connect() as conn:
                # 官方 dump 已带的索引名是 PG 自动取的, 与这里的名字不同: 按定义里的表达式比, 已有同样表达式的索引就不再建.
                existing = {
                    R18Repository.index_signature(str(row[0]))
                    for row in await conn.execute(
                        text("SELECT indexdef FROM pg_indexes WHERE tablename = 'derived_video'")
                    )
                }
                for statement in R18Repository.index_statements():
                    if R18Repository.index_signature(statement) in existing:
                        continue
                    await conn.execute(text(statement))
                    built.append(statement.split("IF NOT EXISTS ", 1)[-1].split()[0])
        except Exception as exc:
            task_issues.warn("r18 镜像建索引", db_name, exc)
            logger.warning("r18 import ensure indexes failed", db=db_name, exc_info=True)
            return None
        finally:
            if engine is not None:
                await engine.dispose()
        return built

    # (fork) set_password: 检查时只读账号连得上就不改密码
    async def _ensure_readonly_role(self, admin_template, *, set_password: bool = True) -> None:
        async with admin_template.connect() as conn:
            role = await _quote_ident(conn, self.config.read_user)
            db = await _quote_ident(conn, self.config.db_name)
            pw = await _quote_literal(conn, self.config.read_password)

            # (fork, Q374) None = 角色不存在; 真 = 带超级用户 / 建角色 / 建库权限, 不是只读角色
            privileged = (
                await conn.execute(
                    text("SELECT rolsuper OR rolcreaterole OR rolcreatedb FROM pg_roles WHERE rolname = :r"),
                    {"r": self.config.read_user},
                )
            ).scalar()
            if privileged is None:
                try:
                    # exec_driver_sql: text() 会把密码里的 ":word" 当成绑定参数
                    await conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD {pw}")
                except Exception as exc:
                    # PG 不支持参数化 PASSWORD; 驱动异常文本会带整条语句 (含明文密码), 只留类型, 切断异常链.
                    raise RuntimeError(f"创建只读角色失败 ({type(exc).__name__}, 已隐藏语句内容)") from None
                logger.debug("r18 import readonly role created", role=self.config.read_user)
            elif privileged or self.config.read_user == make_url(self.config.dsn or "").username:  # (fork, Q374)
                logger.warning("r18 import role password not changed (privileged role)", role=self.config.read_user)
            elif set_password:  # (fork, Q374) 设置里的密码写进已有的只读角色
                try:
                    await conn.exec_driver_sql(f"ALTER ROLE {role} PASSWORD {pw}")
                except Exception as exc:  # 异常文本带整条语句, 只留类型; 不因此判导入失败
                    hidden = RuntimeError(f"更新只读角色密码失败 ({type(exc).__name__}, 已隐藏语句内容)")
                    task_issues.warn("r18 只读角色密码", self.config.read_user, hidden)
                    logger.warning("r18 import role password not updated", error=str(hidden))
            await conn.execute(text(f"ALTER ROLE {role} SET statement_timeout = {self.config.read_timeout * 1000}"))

        db_engine = create_async_engine(  # (fork)
            self.config.admin_url(self.config.db_name), isolation_level="AUTOCOMMIT", hide_parameters=True
        )
        try:
            async with db_engine.connect() as conn:
                await conn.execute(text(f"GRANT CONNECT ON DATABASE {db} TO {role}"))
                await conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
                await conn.execute(text(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}"))
                await conn.execute(text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {role}"))
        finally:
            await db_engine.dispose()


class _LiveDbLost(RuntimeError):
    """(fork, Q374) 换名失败且旧库没能改回原名."""


def dump_date_of(filename: str, last_modified: str | None) -> str | None:
    """(fork) 数据包日期: 文件名里的 ``YYYY-MM-DD``, 取不到用 ``Last-Modified`` 的日期."""
    if found := _DUMP_DATE.search(filename):
        return found.group(1)
    if not last_modified:
        return None
    try:
        return parsedate_to_datetime(last_modified).astimezone(UTC).date().isoformat()
    except ValueError, TypeError:
        return None


def file_md5(path: Path) -> str:
    """(fork) 整文件 MD5 (分块读)."""
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        while chunk := f.read(1024**2):
            digest.update(chunk)
    return digest.hexdigest()


def multipart_etag(path: Path, part_size: int) -> str:
    """(fork) S3 分段上传的 ETag: 各段 MD5 拼起来再 MD5, 加 ``-段数``. 分块读, 不整份进内存."""
    parts: list[bytes] = []
    with open(path, "rb") as f:
        while True:
            digest = hashlib.md5(usedforsecurity=False)
            left = part_size
            while left and (chunk := f.read(min(left, 1024**2))):
                digest.update(chunk)
                left -= len(chunk)
            if left == part_size:
                break
            parts.append(digest.digest())
    return f"{hashlib.md5(b''.join(parts), usedforsecurity=False).hexdigest()}-{len(parts)}"


def _clean_temp_dirs(now: float, stale_s: float) -> None:
    """(fork) 删系统临时目录里本导入器留下的、超过 ``stale_s`` 秒没动过的目录 (进程被强杀时不会自己清)."""
    for path in Path(tempfile.gettempdir()).glob(f"{_TEMP_PREFIX}*"):
        try:
            stale = path.is_dir() and now - path.stat().st_mtime > stale_s
        except OSError:
            continue
        if stale:
            shutil.rmtree(path, ignore_errors=True)
            if path.exists():
                task_issues.warn("r18 清理临时目录", str(path), "删不掉")


async def _list_databases(conn: AsyncConnection) -> list[str]:
    return [str(row[0]) for row in (await conn.execute(text("SELECT datname FROM pg_database"))).all()]


async def _connection_count(conn: AsyncConnection, db_name: str) -> int:
    return int(
        (await conn.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = :d"), {"d": db_name})).scalar()
        or 0
    )


def _gunzip(src: Path, dst: Path) -> None:
    with gzip.open(src, "rb") as f_in, open(dst, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)


async def _quote_ident(conn: AsyncConnection, identifier: str) -> str:
    return (await conn.execute(text("SELECT quote_ident(:i)"), {"i": identifier})).scalar() or ""


async def _quote_literal(conn: AsyncConnection, literal: str) -> str:
    return (await conn.execute(text("SELECT quote_literal(:l)"), {"l": literal})).scalar() or ""


def _psql_dbname_arg(db_name: str) -> str:  # (fork)
    """``psql -d`` 的值里只要含 ``=`` 或以 ``postgresql://`` 开头, 就会被当作连接串展开 (能改主机、用户等).
    统一写成 ``dbname='...'`` 形式并转义 ``\\`` 与 ``'``, 库名只会被当作库名."""
    escaped = db_name.replace("\\", "\\\\").replace("'", "\\'")
    return f"dbname='{escaped}'"


async def _db_exists(conn: AsyncConnection, db_name: str) -> bool:
    return (
        await conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :d"), {"d": db_name})
    ).scalar() is not None


async def _create_db(conn: AsyncConnection, db_name: str) -> None:
    ident = await _quote_ident(conn, db_name)
    await conn.execute(text(f"CREATE DATABASE {ident}"))


async def _drop_db(conn: AsyncConnection, db_name: str) -> None:
    await conn.execute(
        text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :d AND pid <> pg_backend_pid()"),
        {"d": db_name},
    )
    ident = await _quote_ident(conn, db_name)
    await conn.execute(text(f"DROP DATABASE IF EXISTS {ident}"))


async def _rename_db(conn: AsyncConnection, old: str, new: str) -> None:
    await conn.execute(
        text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :d AND pid <> pg_backend_pid()"),
        {"d": old},
    )
    old_i = await _quote_ident(conn, old)
    new_i = await _quote_ident(conn, new)
    await conn.execute(text(f"ALTER DATABASE {old_i} RENAME TO {new_i}"))
