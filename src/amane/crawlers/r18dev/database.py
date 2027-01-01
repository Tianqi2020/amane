"""独立 asyncpg 引擎, 不写入 Alembic, 不参与 HotSettings 热重载链.

dsn 未配置则不连. 实例由调用方持有并注入, 无全局单例.

(fork) 连不上 = 没取到, 不是「没有」: 建连有超时; 连接类错误按次数重试 (换库那一刻连接会被断开), 连续失败暂停一段时间;
``session()`` 抛出的连接类错误一律是 ``R18Unavailable``, 读库的各处据此不把这次当成「查不到」.
"""

import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

import asyncpg
import structlog
from sqlalchemy import exc as sa_exc
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from ... import failures, task_issues  # (fork)
from ...net.errors import FailureReason, SourceError  # (fork)

logger = structlog.get_logger()

# (fork) ↓ 连接类错误的判断与归一
ALERT_KEY = "r18_mirror"
ALERT_TITLE = "r18 镜像库连不上"
POOL_BUSY = "连接池等不到连接"
#: 除 08 (连接异常) 与 28 (认证失败) 两类外, 算「连不上」的 SQLSTATE: 库不存在、管理员终止、崩溃、暂不接受连接、库被删、连接数满.
#: 语句超时 (57014)、表缺失 (42P01)、权限不足 (42501) 不在内: 库连得上.
_CONNECTION_CODES = frozenset({"3D000", "57P01", "57P02", "57P03", "57P04", "53300"})


def is_connection_error(exc: BaseException) -> bool:
    """这个异常是不是「库连不上 / 连接断了」. SQLAlchemy 包着的拆 ``.orig`` 与 ``__cause__``."""
    seen: set[int] = set()
    pending: list[object] = [exc]
    while pending:
        error = pending.pop()
        if not isinstance(error, BaseException) or id(error) in seen:
            continue
        seen.add(id(error))
        # ``TimeoutError`` 是 ``OSError`` 的子类; ``sa_exc.TimeoutError`` 是连接池等不到连接.
        if isinstance(error, R18Unavailable | OSError | sa_exc.TimeoutError):
            return True
        if isinstance(error, sa_exc.DBAPIError) and error.connection_invalidated:
            return True
        code = getattr(error, "sqlstate", None)
        if isinstance(code, str) and (code.startswith(("08", "28")) or code in _CONNECTION_CODES):
            return True
        if isinstance(error, asyncpg.InterfaceError) and "connection is closed" in str(error):
            return True
        pending += [getattr(error, "orig", None), error.__cause__]
    return False


class R18Unavailable(SourceError):
    """(fork) r18 镜像库连不上: 这次没取到. ``detail`` 只带异常类型, 不带连接串."""

    def __init__(self, cause: str) -> None:
        self.cause = cause
        super().__init__(FailureReason.NETWORK, detail=f"{ALERT_TITLE} ({cause})")

    @classmethod
    def of(cls, error: BaseException) -> R18Unavailable:
        if isinstance(error, sa_exc.TimeoutError):
            return R18PoolBusy()
        inner = getattr(error, "orig", None) or error
        return cls(type(inner.__cause__ or inner).__name__)


class R18PoolBusy(R18Unavailable):
    """(fork) 连接池等不到连接: 本进程并发太多, 库本身没问题. 仍算没取到, 但不上「镜像库连不上」的告警."""

    def __init__(self, cause: str = POOL_BUSY) -> None:
        self.cause = cause
        SourceError.__init__(self, FailureReason.NETWORK, detail=cause)


def read_failure(exc: BaseException) -> SourceError:
    """(fork) 读库异常归一: 连接类为 ``R18Unavailable``, 其余 (表缺失、结构不符) 为 ``UNEXPECTED``. 两种都不是「没有」.
    总是返回新对象, 调用方可直接 ``raise ... from exc``."""
    if isinstance(exc, R18PoolBusy):
        return R18PoolBusy()
    if isinstance(exc, R18Unavailable):
        return R18Unavailable(exc.cause)
    if isinstance(exc, SourceError):
        return SourceError(exc.reason, detail=exc.detail)
    if is_connection_error(exc):
        return R18Unavailable.of(exc)
    return SourceError(FailureReason.UNEXPECTED, detail=f"r18 镜像库读取失败 ({type(exc).__name__})")


def report_read_failure(step: str, subject: str, exc: BaseException) -> SourceError:
    """(fork) 辅助查询没做成: 记进当前任务的警告, 连不上的另上告警栏. 返回归一后的异常供调用方决定抛不抛."""
    error = read_failure(exc)
    task_issues.warn(step, subject, error.detail or str(error))
    if isinstance(error, R18Unavailable) and not isinstance(error, R18PoolBusy):
        failures.note(ALERT_KEY, ALERT_TITLE, error)
    return error


# (fork) ↑


class R18Database:
    def __init__(
        self,
        read_url: str,
        *,
        echo: bool = False,
        pool_size: int = 5,
        max_overflow: int = 10,
        # (fork) ↓ 默认值与 ``R18Config`` 一致; 时钟与等待可注入 (测试)
        connect_timeout: int = 5,
        swap_retries: int = 2,
        breaker_failures: int = 3,
        breaker_pause_minutes: int = 10,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._read_url = read_url
        self._engine: AsyncEngine = create_async_engine(
            read_url,
            echo=echo,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_pre_ping=True,
            connect_args={"timeout": connect_timeout},  # (fork)
        )
        self._session_factory = async_sessionmaker(self._engine, class_=AsyncSession, expire_on_commit=False)
        # (fork) ↓
        self._connect_timeout = connect_timeout
        self._swap_retries = swap_retries
        self._breaker_failures = breaker_failures
        self._breaker_pause_s = breaker_pause_minutes * 60
        self._clock = clock
        self._sleep = sleep
        self._failed_in_a_row = 0
        self._paused_until: float | None = None
        self._paused_cause = ""

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @property
    def lookup_timeout_s(self) -> float:
        """(fork) 一次辅助查询的总时限: 每次建连都超时 + 各次重试间隔 (1、2、… 秒) + 5 秒查询余量."""
        waits = self._swap_retries * (self._swap_retries + 1) / 2
        return self._connect_timeout * (self._swap_retries + 1) + waits + 5

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession]:
        # 只读, 不提交; 异常时回滚.
        self._check_paused()  # (fork) 暂停期间不建连、不等超时
        async with self._session_factory() as session:
            await self._acquire(session)  # (fork)
            try:
                yield session
            except Exception as exc:
                with suppress(Exception):  # (fork) 连接已断时回滚也会失败, 不盖掉原来的异常
                    await session.rollback()
                if not isinstance(exc, R18Unavailable) and is_connection_error(exc):  # (fork) 查询中途断开
                    raise R18Unavailable.of(exc) from exc
                raise

    # (fork) ↓
    def _check_paused(self) -> None:
        if self._paused_until is None:
            return
        if self._clock() < self._paused_until:
            raise R18Unavailable(f"暂停读库中, 上次 {self._paused_cause}")
        # 到点放行; 失败计数保留, 仍连不上的话下一次失败就再暂停.
        self._paused_until = None
        logger.info("r18 mirror read pause ended")

    async def _acquire(self, session: AsyncSession) -> None:
        """先取连接: 连接类错误重试 (间隔 1、2、… 秒), 用完重试记一次失败."""
        for attempt in range(self._swap_retries + 1):
            try:
                await session.connection()
            except Exception as exc:
                if not is_connection_error(exc):
                    raise
                with suppress(Exception):
                    await session.rollback()
                if isinstance(exc, sa_exc.TimeoutError):
                    # 连接池等不到连接: 是本进程并发太多, 不是库连不上; 算没取到, 不重试、不计入暂停
                    raise R18Unavailable.of(exc) from exc
                if attempt == self._swap_retries:
                    self._note_failed(exc)
                    raise R18Unavailable.of(exc) from exc
                await self._sleep(attempt + 1)
            else:
                self._failed_in_a_row = 0
                if self._paused_until is not None:  # 暂停开始前已在途的请求连上了
                    self._paused_until = None
                    logger.info("r18 mirror read pause ended")
                failures.ok(ALERT_KEY)
                return

    def _note_failed(self, exc: BaseException) -> None:
        self._failed_in_a_row += 1
        if self._failed_in_a_row < self._breaker_failures or self._paused_until is not None:
            return
        error = R18Unavailable.of(exc)
        self._paused_until = self._clock() + self._breaker_pause_s
        self._paused_cause = type(getattr(exc, "orig", None) or exc).__name__
        logger.warning("r18 mirror unreachable, reads paused", pause_s=self._breaker_pause_s, cause=self._paused_cause)
        failures.note(ALERT_KEY, ALERT_TITLE, error, threshold=1)

    # (fork) ↑

    async def close(self) -> None:
        await self._engine.dispose()
