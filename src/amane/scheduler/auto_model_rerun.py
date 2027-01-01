"""(fork, 12-21 审计) 自动重跑里「要模型」的片没有任何任务重试: 模型可用时自动补一次带模型的重算并采用.

自动重跑 (``handlers/rule_rerun.py``) 不调模型, 需要模型才算得出的字段 (简介翻译、打码还原裁决) 只记「要模型」, 之前没人再回头做 (12-20 用户定: 模型不存在等条件满足后自动重试,
与 ``scheduler/auto_retranslate.py`` / ``auto_dedup_retry.py`` 同一思路).

- 对象: 当前重算结果里「要模型」标签以 ``translate`` 开头或是 ``adjudicate:unmask`` 的片 (``lineage.recompute.needs_model_movie_ids``), 只重算这些片 (``scope="metadata_ids"``, ``fields=["translation"]``), 关掉沿用上次结果 (``reuse_cache=False``, 否则「输入没变且上次要模型」会原样沿用), 带模型, 跑完离线采用差异;
- 条件 (两类各看各的模型): 缺译文的要翻译模型已启用、配好、简介在翻译字段里 (与 ``AutoRetranslate`` 同一口径, 看 ``hot.llm``), 翻译后端的闸合着
  (连不上 / 模型不在列表) 时等; 打码还原的要打码还原开着、裁决模型 (``nfo_import``) 配好. 没有排队 / 运行中的重算; 不可用就不排, 下一轮 (启动后也会查一次) 再看. 要译文而翻译模型暂时用不了的片整部先不算 (裁决模型没配置 / 关掉时不挡译文);
- 退避 (两类各记各的次数、各报各的用尽): 第 n 次后至少等 ``BACKOFF_BASE_SECONDS * 2**(n-1)`` 秒, 最多 ``MAX_ATTEMPTS`` 次 (次数存盘, 重启不清零; 出现上次没有的片, 或打码还原的裁决型号 / 备用型号设置变了, 才重新计数);
- ``llm.english_model`` 为空而这批片里有原文是罗马字的, 日志提示一次 (同一次运行里不重复, 不改设置).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple

import structlog

from .. import failures  # (fork)
from ..config import HotSettings
from ..config.manager import LlmTask
from ..db.models import TaskGroupKind, TaskStatus, TaskType
from ..handlers.models import RecomputePayload
from ..lineage import recompute as store_api
from ..llm.availability import translation_gate
from ..llm.router import task_settings, usable, with_unmask_fallback
from .auto_retranslate import plot_translation_configured
from .retry_counts import RetryCounts, RetryState

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..lineage.store import LineageStore

logger = structlog.get_logger()

__all__ = ["BACKOFF_BASE_SECONDS", "CHECK_INTERVAL_SECONDS", "MAX_ATTEMPTS", "AutoModelRerun"]

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1800.0
CHECK_INTERVAL_SECONDS = 600.0
FIRST_DELAY_SECONDS = 120.0
SOURCE = "model_rerun"


class _Kind(NamedTuple):
    """一类要模型的东西: 各记各的次数, 各报各的."""

    key: str
    alert: str
    what: str


# 翻译沿用原来的计数键 (存盘的旧次数就是它的)
_TRANSLATE = _Kind(SOURCE, "auto_model_rerun_exhausted", "译文")
_UNMASK = _Kind(f"{SOURCE}_unmask", "auto_model_rerun_unmask_exhausted", "打码还原")


class AutoModelRerun:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        get_store: Callable[[], LineageStore | None],
        clock: Callable[[], float] = time.time,
        *,
        counts: RetryCounts | None = None,
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._get_store = get_store
        self._clock = clock
        self._counts = counts or RetryCounts()
        self._english_hinted = False
        self._told_exhausted: set[str] = set()  # (fork)

    def translation_ready(self) -> bool:
        return plot_translation_configured(self._get_hot()) and translation_gate().reason is None

    def unmask_ready(self) -> bool:
        """打码还原开着, 裁决模型配好 (与 ``llm.adjudicator.build_adjudicator`` 同一口径)."""
        hot = self._get_hot()
        return hot.unmask.enabled and usable(hot.nfo_import, LlmTask.UNMASK)

    async def _hint_english_model(self, pending: set[int]) -> None:
        """没设英译模型、而待译的片里有原文是罗马字的: 提示一次 (这类简介会交给日译模型, 译不好)."""
        if self._english_hinted or self._get_hot().llm.english_model:
            return
        romanized = len(pending & await self._repo.romanized_plot_ids())
        if romanized:
            self._english_hinted = True
            logger.warning(
                "english_model empty, romanized originals translate with the default model",
                romanized=romanized,
                pending=len(pending),
            )

    async def tick(self) -> int | None:
        """有「要模型」的片且模型可用时排一次带模型的重算, 返回任务 id; 没排返回 ``None``."""
        store = self._get_store()
        if store is None:
            return None
        translating = await store_api.needs_model_movie_ids(store, "translate")
        unmasking = await store_api.needs_model_movie_ids(store, store_api.UNMASK_LABEL)
        hot = self._get_hot()
        configured = plot_translation_configured(hot)
        if translating and configured:
            await self._hint_english_model(translating)
        can_translate = configured and self.translation_ready()
        can_unmask = self.unmask_ready()
        # 翻译模型配好了却暂时用不了时, 要译文的片整部先不算: 重算会把「要译文」标签换掉.
        # 裁决模型只有配没配 (没有暂时连不上的状态), 没配置 / 关掉时不挡译文
        blocked: set[int] = set()
        if configured and not can_translate:
            blocked |= translating
        due: list[tuple[_Kind, set[int], int]] = []
        for kind, films, ready in ((_TRANSLATE, translating, can_translate), (_UNMASK, unmasking, can_unmask)):
            if not films:
                self._counts.clear(kind.key)
                self._clear_exhausted(kind)  # (fork)
                continue
            if not ready or not (films := films - blocked):
                continue  # 对应的模型没开 / 没配好 / 后端连不上: 下一轮再看
            state = self._counts.get(kind.key)
            if state.count and (films - set(state.seen) or state.settings != self._settings_of(kind, hot)):
                state = RetryState()  # 有上次没见过的片, 或裁决型号 / 备用设置变了: 重新计数
            if state.count >= MAX_ATTEMPTS:
                await self._report_exhausted(kind, len(films))  # (fork)
                continue
            self._clear_exhausted(kind)  # (fork)
            if state.count and state.last + BACKOFF_BASE_SECONDS * 2 ** (state.count - 1) > self._clock():
                continue
            due.append((kind, films, state.count + 1))
        if not due:
            return None
        if await self._repo.find_tasks(
            task_types=[TaskType.RECOMPUTE], statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING]
        ):
            return None
        if await self._repo.has_active_adopt_scrapes():  # (fork, Q337) 上一组重算排出的采用刮削做完再算
            return None
        pending = set().union(*(films for _, films, _ in due))
        group = await self._repo.create_task_group(
            TaskGroupKind.RECOMPUTE, "", {"source": SOURCE, "pending": len(pending)}
        )
        task = await self._repo.create_task_if_none_active(
            TaskType.RECOMPUTE,
            RecomputePayload(
                scope="metadata_ids",
                metadata_ids=sorted(pending),
                fields=["translation"],
                allow_model_calls=True,
                reuse_cache=False,
                adopt_differs=True,
            ),
            priority=-1,
            group_id=group.id,
        )
        if task is None:
            if group.id is not None:
                await self._repo.delete_task_group_if_empty(group.id)
            return None
        for kind, films, attempt in due:
            state = RetryState(attempt, self._clock(), tuple(sorted(films)), self._settings_of(kind, hot))
            self._counts.set(kind.key, state)
        logger.info("auto model rerun queued", pending=len(pending), attempts=[a for _, _, a in due], task_id=task.id)
        return task.id

    def _settings_of(self, kind: _Kind, hot: HotSettings) -> str:
        """(fork, Q539) 打码还原用的方式、型号与备用型号; 译文那一类不看设置 (返回空串)."""
        if kind is not _UNMASK:
            return ""
        settings = task_settings(with_unmask_fallback(hot.nfo_import, hot.unmask.fallback_model), LlmTask.UNMASK)
        return f"{settings.provider}|{settings.model}|{settings.fallback_model}"

    async def _report_exhausted(self, kind: _Kind, pending: int) -> None:  # (fork)
        """次数用完就不会再排了, 要说一声; 最后一次还在跑时先不说. 只报一次, 点过「知道了」不再冒出来."""
        if kind.alert in self._told_exhausted or await self._repo.find_tasks(
            task_types=[TaskType.RECOMPUTE], statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING]
        ):
            return
        self._told_exhausted.add(kind.alert)
        failures.note(
            kind.alert,
            f"有 {pending} 部片的{kind.what}补算试了 {MAX_ATTEMPTS} 次还没补上, 不再自动重试",
            f"补算完仍缺{kind.what}",
            threshold=1,
            hint="请到「任务」页看这几次重算为什么没成; 出现新的片会重新开始",
        )

    def _clear_exhausted(self, kind: _Kind) -> None:  # (fork)
        self._told_exhausted.discard(kind.alert)
        failures.ok(kind.alert)

    async def run(self) -> None:
        await asyncio.sleep(FIRST_DELAY_SECONDS)
        while True:
            try:
                await self.tick()
                failures.ok("auto_model_rerun")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("auto_model_rerun", "模型自动重跑一直失败", exc)
                logger.warning("auto model rerun failed", exc_info=True)
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
