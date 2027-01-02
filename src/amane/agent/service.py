from __future__ import annotations

import asyncio
import contextlib
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..config import AgentConfig, AgentThinkingMode
from ..db.models import DEFAULT_SESSION_TITLE, AgentSession, AgentSessionStatus
from .bridge import AgentRuntimeBridge
from .cache import ResultCache
from .executor import QueryExecutor
from .external import ToolSpec, build_registry
from .naming import generate_title
from .path_mask import PathMaskCapability  # (fork)
from .rows import CancelledRow, no_approvals
from .runtime import build_agent, build_model, parse_session_thinking
from .sql import ReadonlySqlSandbox
from .tools import AgentDeps
from .trace import SessionStore, delete_session_dir, session_dir

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic_ai import Agent, DeferredToolRequests
    from pydantic_ai.models import Model

    from ..db.repository import Repository


@dataclass
class AgentService:
    db_path: Path
    data_dir: Path
    repo: Repository
    cache: ResultCache
    config: AgentConfig
    sandbox: ReadonlySqlSandbox = field(init=False)
    executor: QueryExecutor = field(init=False)
    path_mask: PathMaskCapability = field(init=False, repr=False)
    """(fork) 整个进程一个: 重建 agent 时沿用占位符对照."""
    agent: Agent[AgentDeps, str | DeferredToolRequests] | None = field(init=False, default=None)
    naming_model: Model | None = field(init=False, default=None)
    _tool_registry: dict[str, ToolSpec] | None = field(init=False, default=None, repr=False)
    bridge: AgentRuntimeBridge = field(default_factory=AgentRuntimeBridge)
    _stores: OrderedDict[int, SessionStore] = field(default_factory=OrderedDict)
    """内存中的会话存储, 按最近使用排序 (队首最久未用); 容量与存活时间取 ``history_max_sessions`` / ``history_ttl_s``."""
    _touched: dict[int, float] = field(default_factory=dict)
    clock: Callable[[], float] = time.monotonic
    _turn_tasks: dict[int, asyncio.Task[None]] = field(default_factory=dict)
    _turn_reservations: set[int] = field(default_factory=set)
    """已占位但尚未登记后台任务的会话; 与 ``_turn_tasks`` 一起构成回合的唯一占用."""

    def __post_init__(self) -> None:
        self.sandbox = ReadonlySqlSandbox(self.db_path)
        self.executor = QueryExecutor(self.sandbox, self.cache)
        self.path_mask = PathMaskCapability(self.data_dir / "agent" / "path_mask.key")  # (fork)
        self.rebuild(self.config)

    @property
    def tool_registry(self) -> dict[str, ToolSpec]:
        """外部接入的工具目录. 与配置无关, 不随 ``rebuild`` 重建; (fork) 第一次用到时才建 (装配要几十毫秒, 不拖启动)."""
        if self._tool_registry is None:
            self._tool_registry = build_registry()
        return self._tool_registry

    def rebuild(self, config: AgentConfig) -> None:
        self.config = config
        self.cache.configure(ttl_s=config.result_cache_ttl_s, max_entries=config.result_cache_max_entries)
        self.agent = build_agent(config, path_mask=self.path_mask)
        self.naming_model = build_model(config) if config.api_key else None
        self._evict_stores()

    def store_for(self, session_id: int) -> SessionStore:
        store = self._stores.get(session_id)
        if store is None:
            store = SessionStore(session_dir(self.data_dir, session_id))
            self._stores[session_id] = store
        self._touch(session_id)
        self._evict_stores(keep=session_id)
        return store

    def _touch(self, session_id: int) -> None:
        self._touched[session_id] = self.clock()
        if session_id in self._stores:
            self._stores.move_to_end(session_id)

    def _is_busy(self, session_id: int, store: SessionStore) -> bool:
        """有占位、后台回合或落盘的 ``turn_running`` 的会话不可逐出: 写入方持有的就是这个实例."""
        task = self._turn_tasks.get(session_id)
        return session_id in self._turn_reservations or (task is not None and not task.done()) or store.turn_running

    def _evict_stores(self, *, keep: int | None = None) -> None:
        """逐出空闲的会话存储: 超过 ``history_ttl_s`` 未使用的, 以及超出 ``history_max_sessions`` 时最久未用的.

        逐出只丢弃内存中的回放缓存, 磁盘数据不动, 下次访问按需重新读取.
        """
        now = self.clock()
        ttl = self.config.history_ttl_s
        for session_id, store in list(self._stores.items()):
            if session_id == keep or self._is_busy(session_id, store):
                continue
            if now - self._touched.get(session_id, now) > ttl:
                self._drop_store(session_id)
        excess = len(self._stores) - self.config.history_max_sessions
        if excess <= 0:
            return
        for session_id, store in list(self._stores.items()):
            if excess <= 0:
                break
            if session_id == keep or self._is_busy(session_id, store):
                continue
            self._drop_store(session_id)
            excess -= 1

    def _drop_store(self, session_id: int) -> None:
        self._stores.pop(session_id, None)
        self._touched.pop(session_id, None)

    def is_turn_running(self, session_id: int) -> bool:
        task = self._turn_tasks.get(session_id)
        if task is not None and not task.done():
            return True
        return self.store_for(session_id).turn_running

    def try_begin_turn(self, session_id: int) -> bool:
        """原子地检查并占位: 会话空闲返回 True, 已有回合返回 False.

        检查与登记之间不得出现 ``await``: 一旦让出事件循环, 同会话的并发请求会一起通过检查,
        两个回合交错写同一份 trace. 占位不落盘, 只在本进程内.
        """
        if session_id in self._turn_reservations or self.is_turn_running(session_id):
            return False
        self._turn_reservations.add(session_id)
        return True

    def abort_turn(self, session_id: int) -> None:
        """撤销占位: 占位后未能启动后台任务时调用, 否则该会话一直被 409 拒绝, 或停在 turn_running."""
        self._turn_reservations.discard(session_id)
        store = self._stores.get(session_id)
        if store is not None and store.turn_running and session_id not in self._turn_tasks:
            store.set_turn_running(False)

    def track_turn(self, session_id: int, task: asyncio.Task[None]) -> None:
        """登记后台回合任务; 取消与删除会话据此终止它."""
        self._turn_reservations.discard(session_id)
        self._turn_tasks[session_id] = task

        def _clear(finished: asyncio.Task[None]) -> None:
            if self._turn_tasks.get(session_id) is finished:
                self._turn_tasks.pop(session_id, None)
            if session_id in self._stores:
                self._touch(session_id)

        task.add_done_callback(_clear)

    async def create_session(self, title: str = DEFAULT_SESSION_TITLE) -> AgentSession:
        session = await self.repo.create_agent_session(title=title)
        assert session.id is not None
        store = self.store_for(session.id)
        store.write_meta(
            {
                "session_id": session.id,
                "title": session.title,
                "turn_running": False,
                "thinking": None,
            }
        )
        return session

    async def name_session(self, session_id: int, prompt: str) -> str:
        """按首条用户输入生成标题并写回. 调用方与主回合并行执行, 不等待回合结束."""
        title = await generate_title(self.naming_model, prompt)
        if await self.repo.update_agent_session(session_id, title=title) is None:
            return title
        store = self.store_for(session_id)
        meta = store.read_meta()
        meta["title"] = title
        store.write_meta(meta)
        return title

    def session_thinking(self, session_id: int) -> AgentThinkingMode | None:
        return parse_session_thinking(self.store_for(session_id).read_meta().get("thinking"))

    def set_session_thinking(self, session_id: int, thinking: AgentThinkingMode | None) -> None:
        """thinking=None 表示继承全局默认."""
        store = self.store_for(session_id)
        meta = store.read_meta()
        meta["thinking"] = thinking if thinking is not None else None
        store.write_meta(meta)

    async def delete_session(self, session_id: int) -> bool:
        """回合进行中则先取消其后台任务."""
        task = self._turn_tasks.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # 回合已取消, 不会再新增未保留预设; 这些行随会话删除且删除路径不回传 id, 故先快照供缓存失效
        ephemeral_ids = [
            q.id
            for q in await self.repo.list_saved_queries(session_id=session_id)
            if q.id is not None and not q.persisted
        ]
        ok = await self.repo.delete_agent_session(session_id)
        if ok:
            for query_id in ephemeral_ids:
                self.cache.invalidate(query_id)
            self._drop_store(session_id)
            delete_session_dir(self.data_dir, session_id)
        return ok

    def _make_deps(self, session_id: int) -> AgentDeps:
        return AgentDeps(
            repo=self.repo,
            executor=self.executor,
            session_id=session_id,
            sql_timeout_ms=self.config.sql_timeout_ms,
            bridge=self.bridge,
        )

    async def cancel_turn(self, session_id: int) -> bool:
        """显式终止后台回合; 断连不会进入此路径."""
        session = await self.repo.get_agent_session(session_id)
        if session is None:
            raise KeyError(f"session {session_id} 不存在")
        if not self.is_turn_running(session_id):
            return False
        task = self._turn_tasks.get(session_id)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        else:
            # 无任务 (进程异常态): 补写终态并清除 turn_running
            await self._write_cancelled(session_id)
        return True

    async def _write_cancelled(self, session_id: int) -> None:
        store = self.store_for(session_id)
        await store.append_row(CancelledRow(type="cancelled"))
        await store.append_row(no_approvals())
        await self.repo.update_agent_session(session_id, status=AgentSessionStatus.ACTIVE)
        store.set_turn_running(False)
