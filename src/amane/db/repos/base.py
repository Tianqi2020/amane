from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

import structlog
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import UnaryExpression

from ..shielded import POST_COMMIT_KEY, PRE_COMMIT_KEY

#: 写会话 ``info`` 里本事务入队任务所属分组 (``set[int]``) 的键, 提交后据此通知分组计数.
ENQUEUED_GROUPS_KEY = "enqueued_group_ids"
RELINK_AFTER_COMMIT_KEY = "relink_names_after_commit"
"""(B11) 提交前钩子记下的「待补挂名字」: 提交后另开事务补挂, 不在首个事务的写锁里扫全表."""
PERFORMER_FLAG_PENDING_KEY = "performer_flag_pending_actors"  # (fork)
"""写会话 ``info`` 里「改了别名、标记待重算」的演员 id 集合; 提交前钩子把它们并进一条排队中的 PERFORMER_FLAG_RECOMPUTE."""

logger = structlog.get_logger()

if TYPE_CHECKING:
    import asyncio
    from collections.abc import AsyncGenerator, Callable, Iterable, Iterator

    from sqlalchemy.orm import Mapped
    from sqlalchemy.sql.elements import ColumnElement
    from sqlmodel.ext.asyncio.session import AsyncSession

    from ...config.manager import ActorScrapingConfig, RatingConfig
    from ..embeddings import EmbeddingStore
    from ..repository import MediaChangeHook

# SQLite 单条语句的绑定变量上限 (3.32+ 为 32766). 500 给语句里其它占位留余量.
SQL_IN_CHUNK_SIZE = 500


def chunks[T](items: list[T]) -> Iterator[list[T]]:
    """按 ``SQL_IN_CHUNK_SIZE`` 分批绑定数量随数据增长的 id 列表.

    整批 id 放进一条语句会超过 SQLite 的绑定变量上限, 报 ``too many SQL variables``.
    """
    for start in range(0, len(items), SQL_IN_CHUNK_SIZE):
        yield items[start : start + SQL_IN_CHUNK_SIZE]


def no_index[T](column: Mapped[T]) -> ColumnElement[T]:
    """(fork) ``+列``: 这个条件不许 SQLite 用该列的索引, 让它走别的条件的索引. 值不变, 绑定参数仍按列类型."""
    element = cast("ColumnElement[T]", column)
    return UnaryExpression(element, operator=operators.custom_op("+"), type_=element.type)


async def acquire_write_lock(session: AsyncSession) -> None:
    """读改写路径先取得写锁, 使判定与写入同处一个事务.

    pysqlite 只在 DML 前发出 ``BEGIN``, 纯 SELECT 落在事务之外, 先查后写的判定会被并发
    提交绕开. 会话此前不得已有未结束的事务, 临界区内不允许出现联网或磁盘等待.
    见 docs/dev/database.md.
    """
    connection = await session.connection()
    await connection.exec_driver_sql("BEGIN IMMEDIATE")


class RepositoryMixinBase:
    """子类须提供 ``_session()`` 与所属主数据库的写入锁."""

    _write_lock: asyncio.Lock
    # 向量 sidecar 与图片变化通知的钩子; 仅条目写路径与级联删除使用.
    _embeddings: EmbeddingStore | None
    _media_hook: MediaChangeHook | None
    # 读取当前热配置的评分段; None 时按 priority 派生 (等同未启用综合评分).
    _rating_config: Callable[[], RatingConfig] | None
    # 请求分组计数变化的通知钩子 (运行时挂接到推送节流); None 时不通知.
    _group_notifier: Callable[[list[int]], None] | None
    # 「新建演员时是否自动排 ACTOR_SCRAPE」的开关读取 (运行时挂接到 ``actor_scraping.auto_scrape``); None 时不排.
    _actor_scrape_gate: Callable[[], bool] | None
    # (fork) 「变性/伪娘类演员标记」是否启用的读取 (运行时挂接); None 时改别名不排重算.
    _performer_flag_gate: Callable[[], bool] | None
    # (fork) 演员判定规则里能调的数值的读取 (运行时挂接到 ``actor_scraping``); None 时用默认值.
    _actor_rules: Callable[[], ActorScrapingConfig] | None

    def actor_rules(self) -> ActorScrapingConfig:  # (fork)
        """现读热配置的 ``actor_scraping`` 段; 没挂接 (测试、脚本) 时是默认值."""
        if self._actor_rules is not None:
            return self._actor_rules()
        from ...config.manager import ActorScrapingConfig

        return ActorScrapingConfig()

    _write_generation: int = 0

    @property
    def write_generation(self) -> int:
        """(fork) 经写会话提交过几次. 数据页清资源时, 两批之间它变了就重新核对引用."""
        return self._write_generation

    def _note_write(self) -> None:  # (fork)
        self._write_generation += 1

    def _session(self) -> AsyncSession:
        raise NotImplementedError

    @asynccontextmanager
    async def _write_session(self) -> AsyncGenerator[AsyncSession]:
        async with self._write_lock, self._session() as session:
            # 本事务新建的演员在 commit 前、同一事务里排上 ACTOR_SCRAPE: 回滚时入队一起撤销, 取消也不丢任务.
            session.info[PRE_COMMIT_KEY] = self._enqueue_created_actors
            session.info[POST_COMMIT_KEY] = self._note_write  # (fork)
            yield session
            groups = session.info.pop(ENQUEUED_GROUPS_KEY, None)
            relink = session.info.pop(RELINK_AFTER_COMMIT_KEY, None)
        if groups:
            self._notify_groups(groups)
        if relink:
            await self._relink_after_commit(relink)

    async def _enqueue_created_actors(self, session: AsyncSession) -> None:
        raise NotImplementedError

    async def _relink_after_commit(self, names: Iterable[str]) -> None:
        raise NotImplementedError

    def _notify_groups(self, group_ids: Iterable[int | None]) -> None:
        raise NotImplementedError

    def mark_performer_flags_pending(self) -> None:  # (fork)
        raise NotImplementedError

    async def notify_media_changed(self, metadata_id: int) -> None:
        raise NotImplementedError
