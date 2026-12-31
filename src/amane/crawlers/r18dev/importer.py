"""把 r18 PostgreSQL dump 导入用户自备的 PG 实例.

全程在临时库进行; schema 校验通过后才换名为正式库 (先把旧库改名让位, 换名失败时改回; 两步之间正式库名短暂不存在).
导入失败不允许污染线上镜像; 坏 dump 最多导致一次被跳过的导入.
依赖外部 ``psql`` (容器需 postgresql-client).
"""

import asyncio
import gzip
import os
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

import structlog
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from ... import task_issues  # (fork)
from ...net.errors import RequestError
from ...secret_scrub import scrub_text
from ...utils.process import kill_and_reap
from .repository import R18Repository

if TYPE_CHECKING:
    from ...config import R18Config
    from ...net.http import WebClient

logger = structlog.get_logger()

_DUMP_MAX_BYTES = 8 * 1024**3
"""dump 压缩包的下载上限. 这份元数据 dump 的压缩包按百 MB 到 GB 计, 8 GiB 留出一个数量级的余量, 只挡失控传输与磁盘写满."""


class RemoteMeta(NamedTuple):
    filename: str
    size: int
    etag: str | None
    file_url: str

    def same_as(self, other: RemoteMeta | None) -> bool:
        if other is None:
            return False
        if self.etag and other.etag:
            return self.etag == other.etag
        return self.filename == other.filename and self.size == other.size


class R18Importer:
    def __init__(self, config: R18Config, web_client: WebClient):
        self.config = config
        self.client = web_client

    async def fetch_remote_meta(self) -> RemoteMeta | None:
        url = self.config.download_url
        if not url:
            return None

        try:
            resp = await self.client.request("HEAD", url, allow_redirects=False)
        except RequestError as exc:
            logger.warning("r18 download HEAD failed", error=exc.message)
            return None

        actual_url = resp.headers.get("Location") or url
        try:
            s3_resp = await self.client.request("HEAD", actual_url)
        except RequestError as exc:
            logger.warning("r18 dump HEAD failed", url=actual_url, error=exc.message)
            return None

        headers = s3_resp.headers
        return RemoteMeta(
            filename=urlsplit(actual_url).path.split("/")[-1] or "r18.sql.gz",  # (fork) 不带查询串
            size=int(headers.get("content-length", 0) or 0),
            etag=(headers.get("etag", "") or "").strip('"') or None,
            file_url=actual_url,
        )

    async def run(self, current_meta: RemoteMeta | None = None) -> tuple[bool, str, RemoteMeta | None]:
        # 与远程一致时跳过, 返回 success=True.
        if not self.config.dsn:
            return False, "r18.dsn 未配置", None

        admin_template = create_async_engine(
            self.config.admin_url("template1"), isolation_level="AUTOCOMMIT", hide_parameters=True
        )
        meta: RemoteMeta | None = None  # (fork, Q373) except 里要引用
        pending_db: str | None = None  # (fork, Q373) 还没换成正式库的临时库, 失败或取消时删掉
        try:
            # 探测远程 dump, 与已导入版本一致则跳过.
            meta = await self.fetch_remote_meta()
            if meta and meta.same_as(current_meta):
                logger.info("r18 dump unchanged, skip import", etag=meta.etag)
                return True, "", meta

            file_url = meta.file_url if meta else self.config.download_url
            filename = meta.filename if meta else "r18.sql.gz"
            if not file_url:
                return False, "无下载地址且未配置 download_url", None

            # 下载并解压.
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                archive = tmp_path / filename
                logger.debug("r18 import downloading", url=file_url, target=str(archive))
                if not await self.client.download(file_url, archive, max_bytes=_DUMP_MAX_BYTES):
                    return False, "下载 dump 失败", None
                logger.debug("r18 dump downloaded", path=str(archive), size=archive.stat().st_size)

                sql_file = tmp_path / (archive.stem or "r18.sql")
                logger.debug("r18 import decompressing", src=str(archive), dst=str(sql_file))
                await asyncio.to_thread(_gunzip, archive, sql_file)
                logger.debug("r18 dump decompressed", path=str(sql_file))

                temp_db = await self._temp_db_name(admin_template)
                logger.debug("r18 import creating temp db", db=temp_db)
                pending_db = temp_db  # (fork, Q373)
                async with admin_template.connect() as conn:
                    await _create_db(conn, temp_db)
                logger.debug("r18 import temp db created", db=temp_db)

                # 导入临时库并校验 schema.
                await self._psql_import(sql_file, temp_db)

                ok, verr = await self._validate(temp_db)
                if not ok:
                    logger.warning("r18 import schema validation failed", db=temp_db, error=verr)
                    return False, f"schema 校验失败, 已回滚: {verr}", None
                logger.debug("r18 import schema validated", db=temp_db)

                await self._ensure_indexes(temp_db)

                # 校验通过后换名.
                logger.debug("r18 import swapping db", old=temp_db, new=self.config.db_name)
                try:
                    await self._swap_db(admin_template, temp_db)  # (fork, Q374)
                except _LiveDbLost:  # (fork, Q374) 旧库改不回原名: 新旧两份都留着
                    pending_db = None
                    raise
                pending_db = None
                logger.debug("r18 import db swapped", old=temp_db, new=self.config.db_name)

                logger.debug("r18 import ensuring readonly role")
                await self._ensure_readonly_role(admin_template)

            logger.info("r18 import complete", db=self.config.db_name)
            return True, "", meta
        except Exception as e:
            logger.exception(
                "r18 import failed", db=self.config.db_name, meta=meta and meta._asdict()
            )  # (fork) 字典才过遮蔽
            return False, f"导入异常: {self._scrub(str(e))}", None
        finally:
            if pending_db is not None:  # (fork, Q373)
                await self._drop_leftover(admin_template, pending_db)
            await admin_template.dispose()

    async def _drop_leftover(self, admin_template, db_name: str) -> None:
        """(fork, Q373) 删掉用不上的临时库 / 旧库; 删不掉只告警, 不改变导入结果."""
        try:
            async with admin_template.connect() as conn:
                await _drop_db(conn, db_name)
        except Exception as exc:
            task_issues.warn("r18 删除临时库", db_name, exc)
            logger.warning("r18 import leftover db not dropped", db=db_name, error=self._scrub(str(exc)))

    async def _swap_db(self, admin_template, temp_db: str) -> None:
        """(fork, Q374) 旧库改名让位 -> 临时库改为正式名 -> 删旧库; 第二步失败时把旧库改回原名."""
        live = self.config.db_name
        old: str | None = None
        async with admin_template.connect() as conn:
            if await _db_exists(conn, live):
                old = temp_db.replace("_import_", "_old_")
                await _rename_db(conn, live, old)
            try:
                await _rename_db(conn, temp_db, live)
            except BaseException as exc:
                if old is not None:
                    try:
                        await _rename_db(conn, old, live)
                    except Exception as restore:
                        logger.error("r18 import live db not restored", old=old, temp=temp_db)
                        raise _LiveDbLost(f"换名失败且旧库改不回原名, 旧库在 {old}, 新库在 {temp_db}") from restore
                raise exc
        if old is not None:
            await self._drop_leftover(admin_template, old)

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
            _psql_dbname_arg(db_name),
            "-f",
            str(sql_file),
        ]
        env = os.environ.copy()
        if url.password:
            env["PGPASSWORD"] = url.password

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env
        )
        try:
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
        engine = create_async_engine(self.config.admin_url(db_name), hide_parameters=True)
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

    async def _ensure_readonly_role(self, admin_template) -> None:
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
            else:  # (fork, Q374) 设置里的密码写进已有的只读角色
                try:
                    await conn.exec_driver_sql(f"ALTER ROLE {role} PASSWORD {pw}")
                except Exception as exc:  # 异常文本带整条语句, 只留类型; 不因此判导入失败
                    hidden = RuntimeError(f"更新只读角色密码失败 ({type(exc).__name__}, 已隐藏语句内容)")
                    task_issues.warn("r18 只读角色密码", self.config.read_user, hidden)
                    logger.warning("r18 import role password not updated", error=str(hidden))
            await conn.execute(text(f"ALTER ROLE {role} SET statement_timeout = {self.config.read_timeout * 1000}"))

        db_engine = create_async_engine(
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


def _gunzip(src: Path, dst: Path) -> None:
    with gzip.open(src, "rb") as f_in, open(dst, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)


async def _quote_ident(conn: AsyncConnection, identifier: str) -> str:
    return (await conn.execute(text("SELECT quote_ident(:i)"), {"i": identifier})).scalar() or ""


async def _quote_literal(conn: AsyncConnection, literal: str) -> str:
    return (await conn.execute(text("SELECT quote_literal(:l)"), {"l": literal})).scalar() or ""


def _psql_dbname_arg(db_name: str) -> str:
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
