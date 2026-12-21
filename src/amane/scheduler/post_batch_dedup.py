"""批量刮削全部结束后自动排一次分类查重 (fork, 台账 Q210; 系列 / 制作商 / 发行商 / 标签 12-21 起).

刮削按名字新建导演、演员实体, 只差全半角 / 大小写 / 标点的写法会各建一条, 站点改名的演员也会留下同一批站点 id 的两条实体.
这些查重任务原本只能手动提交, 刮削之后没人跑就一直留着. 现在一个请求分组 (批量提交、扫描、重新刮削、恢复...) 里的任务全部做完、
其中做完的刮削类任务 (SCRAPE / REFRESH, 演员刮削不算) 不少于 ``MIN_BATCH_TASKS`` 条、全局没有还在跑的刮削时, 排下面这些任务,
每个分组只排一次 (分组参数里的 ``post_dedup`` 标记). 它们在 worker 里互斥 (``MUTUALLY_EXCLUSIVE_TYPES``), 同一分类的查重任务也一个接一个跑 (``_SERIAL_FIELDS``):

1. 导演查重 (``FACET_DEDUP``, ``auto_only_key``): 只自动合并比对键相同的, 不调大模型, 打码还原与规则候选一律进审核页;
2. 演员查重: 同上, 不核对艺名 (逐个访问 sougouwiki 太慢, 手动提交时才做); 自动合并后会照常排 NFO 同步 (``facet_dedup.sync_nfo``);
3. 演员站点 id 核对 (``ACTOR_DUP_MERGE``, 台账 Q185): 强证据自动合并, 弱证据进审核页. 它原先只能手动提交, 刮削新建的改名演员
   (同一批站点 id 的两条实体) 因此一直留着; 12-15 开发库实测: 重刮后新建 N 个演员, 预演 4 组强证据 (浅田結梨 / 深田結梨等) 与 31 组弱证据没人跑.
4. 系列、制作商、发行商、标签查重 (``FACET_DEDUP``, ``deterministic_only``): 不靠大模型的自动合并照做 (比对键、DMM 系列编号、期号、
   复合片商、写法变体、打码还原; 受 ``facet_dedup.auto_merge`` 管), 不调大模型、不找相近写法 (留给手动查重), 待审只追加.
   原先这四类只能手动查重: 刮削 / 重算采用写出的新写法 (12-21 审计: MUDR-141 离线重刮后系列写成「女子高生」, 同系列另两部是 DMM 写法
   「女子○生」) 在分类页分成两个, 等到有人手动查重才并 (用户 12-17 定同一个 DMM 系列编号下的写法一律自动合并).

自动合并的口径一律沿用这些任务自己的规则 (含 ``facet_dedup.auto_merge``), 这里不另定标准.
"""

from collections.abc import Awaitable, Callable, Sequence

import structlog

from ..config import HotSettings
from ..db.models import FacetKind, TaskType
from ..db.repository import Repository
from ..handlers.models import ActorDupMergePayload, FacetDedupPayload

logger = structlog.get_logger()

__all__ = ["DETERMINISTIC_KINDS", "MIN_BATCH_TASKS", "PostBatchDedup", "chain_after", "settled_hooks"]

MIN_BATCH_TASKS = 5
"""分组里做完的刮削类任务至少这么多才算「一批」; 单部影片的手动刮削不触发."""

DETERMINISTIC_KINDS = (FacetKind.SERIES, FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.TAG)
"""批量刮削后按「只做确定性合并」查重的分类 (人名分类另走 ``auto_only_key``)."""


class PostBatchDedup:
    """挂在 worker 的分组通知上: 通知里的分组若刚做完一批刮削, 就排自动查重."""

    def __init__(self, repo: Repository, get_hot: Callable[[], HotSettings]) -> None:
        self._repo = repo
        self._get_hot = get_hot

    def wanted(self) -> list[tuple[TaskType, dict[str, object]]]:
        return [
            (
                TaskType.FACET_DEDUP,
                FacetDedupPayload(kind=FacetKind.DIRECTOR, auto_only_key=True).model_dump(mode="json"),
            ),
            (
                TaskType.FACET_DEDUP,
                FacetDedupPayload(kind=FacetKind.ACTOR, name_check=False, auto_only_key=True).model_dump(mode="json"),
            ),
            (TaskType.ACTOR_DUP_MERGE, ActorDupMergePayload(dry_run=False).model_dump(mode="json")),
            *(
                (TaskType.FACET_DEDUP, FacetDedupPayload(kind=kind, deterministic_only=True).model_dump(mode="json"))
                for kind in DETERMINISTIC_KINDS
            ),
        ]

    async def resume(self) -> None:
        """启动时扫一遍带「待查重」标记的分组, 补触发 (等价于不带新分组的一次通知)."""
        try:
            await self.on_groups([])
        except Exception:
            logger.warning("post-batch dedup resume failed", exc_info=True)

    async def on_groups(self, group_ids: Sequence[int]) -> None:
        if not self._get_hot().facet_dedup.auto_after_batch:
            return
        held = self._get_hot().worker.held_types
        # 推迟的分组 (条件满足但全局还有刮削在跑) 的「待查重」标记写在库里: 下一次任何分组通知 (那些刮削结束时会来) 或启动时再试,
        # 重启 / 重建 worker 都不丢, 保证最终触发 (PR 226 遗留).
        for group_id in dict.fromkeys([*await self._repo.pending_post_dedup_groups(), *group_ids]):
            outcome = await self._repo.queue_post_batch_dedup(group_id, MIN_BATCH_TASKS, self.wanted(), held)
            if outcome.created:
                logger.info("post-batch dedup queued", group_id=group_id, task_ids=[t.id for t in outcome.created])


def chain_after(
    refresh: Callable[[Sequence[int]], Awaitable[None]], after: Callable[[Sequence[int]], Awaitable[None]]
) -> Callable[[Sequence[int]], Awaitable[None]]:
    """先刷新分组状态, 再跑 ``after``; ``after`` 出错只记日志, 不影响状态推送."""

    async def run(group_ids: Sequence[int]) -> None:
        await refresh(group_ids)
        try:
            await after(group_ids)
        except Exception:
            logger.warning("post-batch dedup failed", exc_info=True)

    return run


def settled_hooks(*hooks: Callable[[Sequence[int]], Awaitable[None]]) -> Callable[[Sequence[int]], Awaitable[None]]:
    """(fork) 分组通知落地后依次跑几个钩子 (批量刮削后的查重、分类规则重跑的收尾); 一个出错只记日志, 不影响后面的."""

    async def run(group_ids: Sequence[int]) -> None:
        for hook in hooks:
            try:
                await hook(group_ids)
            except Exception:
                logger.warning(
                    "group settled hook failed", hook=getattr(hook, "__qualname__", str(hook)), exc_info=True
                )

    return run
