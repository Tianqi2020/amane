import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

import structlog
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import failures  # (fork)
from . import repos, rules_cache
from .shielded import new_session

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

    from ..config.manager import ActorScrapingConfig, RatingConfig
    from .embeddings import EmbeddingStore

logger = structlog.get_logger()


class MediaChangeHook(Protocol):
    """条目图片字段 (封面 / 剧照) 变化时的通知; 实现方负责自己的失败隔离."""

    async def metadata_changed(self, metadata_id: int) -> None: ...


class Repository(
    repos.ActorTrustRepoMixin,  # (fork) 须在它继承的 ActorFieldReviewsRepoMixin 之前
    repos.ActorSplitRepoMixin,  # (fork) 同上
    repos.ActorUnmergeRepoMixin,  # (fork) 须在它继承的 FacetDedupReviewsRepoMixin 之前
    repos.AliasReassignRepoMixin,  # (fork) 同上
    repos.InlineTasksRepoMixin,  # (fork) 须在 TasksRepoMixin 之前 (它的子类)
    repos.ActorFieldReviewsRepoMixin,
    repos.ActorOverviewRepoMixin,
    repos.AgentRepoMixin,
    repos.DuplicateReviewsRepoMixin,
    repos.FacetNamesRepoMixin,
    repos.FacetsRepoMixin,
    repos.LockedPendingRepoMixin,  # (fork)
    repos.FeedsRepoMixin,
    repos.GenresRepoMixin,
    repos.GenreChangesRepoMixin,  # (fork)
    repos.IdentityReviewsRepoMixin,
    repos.ImageReviewsRepoMixin,
    repos.LibrariesRepoMixin,
    repos.MediaRepoMixin,
    repos.MetadataRepoMixin,
    repos.NfoReviewsRepoMixin,
    repos.OrganizeHistoryRepoMixin,
    repos.OrganizeIntentsRepoMixin,
    repos.OrphansRepoMixin,
    repos.ActorRefreshRepoMixin,  # (fork)
    repos.ActorRetryRepoMixin,  # (fork)
    repos.ActorSiteBackfillRepoMixin,  # (fork)
    repos.JavlibrarySyncRepoMixin,  # (fork)
    repos.JavlibraryDiffRepoMixin,  # (fork)
    repos.DownloadsRepoMixin,  # (fork)
    repos.ForumRepoMixin,  # (fork)
    repos.PerformerFlagsRepoMixin,  # (fork)
    repos.BirthdayPlaceholdersRepoMixin,  # (fork)
    repos.BudgetRetryRepoMixin,  # (fork)
    repos.ActorIdentityEvidenceRepoMixin,  # (fork)
    repos.FacetDedupReviewsRepoMixin,  # 须在继承它的 ActorIdentityEvidenceRepoMixin 之后
    repos.ActorPageClaimsRepoMixin,  # (fork)
    repos.PinnedUrlsRepoMixin,  # (fork)
    repos.PostBatchDedupRepoMixin,  # (fork)
    repos.CastRosterRepoMixin,  # (fork)
    repos.RescueFailuresRepoMixin,  # (fork)
    repos.OnlineChecksRepoMixin,  # (fork)
    repos.SourceGapsRepoMixin,  # (fork)
    repos.ReviewRejudgeRepoMixin,  # (fork)
    repos.RuleRerunsRepoMixin,  # (fork)
    repos.ReleaseVersionsRepoMixin,  # (fork)
    repos.LocalizedNamesRepoMixin,  # (fork)
    repos.FacetCoversRepoMixin,  # (fork)
    repos.CompilationsRepoMixin,  # (fork) 合集识别
    repos.SoundRepoMixin,  # (fork) 合集识别的声纹
    repos.Cloud115RepoMixin,  # (fork) 115 网盘整理
    repos.Cloud115JobsRepoMixin,  # (fork) 115 上传与取回
    repos.Cloud115OriginalsRepoMixin,  # (fork) 115 原档重新打包
    repos.TranscodeRepoMixin,  # (fork) 视频转码
    repos.SeriesShelfRepoMixin,  # (fork)
    repos.SeriesActorHintsRepoMixin,  # (fork)
    repos.SeriesOfficialNamesRepoMixin,  # (fork)
    repos.ProvenanceRepoMixin,
    repos.SeriesFolderReviewsRepoMixin,
    repos.SchedulesRepoMixin,
    repos.SeriesCatalogsRepoMixin,
    repos.SourcesBackfillRepoMixin,
    repos.TagTranslationsRepoMixin,
    repos.TaskGroupsRepoMixin,
    repos.TaskTransientRepoMixin,  # (fork) 一时资源不够的任务退回队列
    repos.TasksRepoMixin,
    repos.CostarsRepoMixin,
    repos.ReviewSuggestionsRepoMixin,  # (fork)
    repos.UnmaskRepoMixin,
    repos.UndoRepoMixin,  # (fork) 撤销记录
    repos.OperationLogRepoMixin,  # (fork) 写请求总记录
    repos.UiSessionRepoMixin,  # (fork) 界面会话与无人模式
    repos.UnresolvedRepoMixin,
):
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        embeddings: EmbeddingStore | None = None,
        write_lock: asyncio.Lock | None = None,
        rating_config: Callable[[], RatingConfig] | None = None,
    ):
        self._engine = engine
        rules_cache.install(engine)  # (fork)
        self._write_lock = write_lock if write_lock is not None else asyncio.Lock()
        # 向量在 sidecar 库, 本库不持有其 schema; 级联删除经它清理.
        self._embeddings = embeddings
        self._media_hook: MediaChangeHook | None = None
        self._rating_config = rating_config
        self._group_notifier: Callable[[list[int]], None] | None = None
        self._actor_scrape_gate: Callable[[], bool] | None = None
        self._performer_flag_gate: Callable[[], bool] | None = None  # (fork)
        self._repost_gap: Callable[[], int] | None = None  # (fork)
        self._period_gap: Callable[[], int] | None = None  # (fork)
        self._actor_rules: Callable[[], ActorScrapingConfig] | None = None  # (fork)
        self._performer_flag_pending: Path | None = None  # (fork)

    @property
    def embeddings(self) -> EmbeddingStore | None:
        return self._embeddings

    def set_group_notifier(self, notifier: Callable[[list[int]], None] | None) -> None:
        """入队 / 取消等改变分组计数的写入据此通知推送节流; 热重载换 worker 时重设."""
        self._group_notifier = notifier

    def set_actor_scrape_gate(self, gate: Callable[[], bool] | None) -> None:
        """新建演员时是否自动排 ACTOR_SCRAPE 的开关读取; 运行时挂接, 每次现读热配置, 热重载后立即生效."""
        self._actor_scrape_gate = gate

    def set_performer_flag_gate(self, gate: Callable[[], bool] | None) -> None:  # (fork)
        """演员别名变动后是否排「变性/伪娘类标记重算」的开关读取; 运行时挂接, 每次现读热配置."""
        self._performer_flag_gate = gate

    def set_actor_rules(self, read: Callable[[], ActorScrapingConfig] | None) -> None:  # (fork)
        """``actor_scraping`` 段读取 (``actor_rules``); 运行时挂接, 每次现读热配置."""
        self._actor_rules = read

    def set_repost_gap(self, read: Callable[[], int] | None) -> None:  # (fork)
        """认重新上架的天数 (``actor_scraping.repost_gap_days``) 读取; 运行时挂接, 每次现读热配置."""
        self._repost_gap = read

    def repost_gap_days(self) -> int | None:  # (fork)
        """没挂接 (测试、脚本) 时 ``None``, 用默认值."""
        return None if self._repost_gap is None else self._repost_gap()

    def set_period_gap(self, read: Callable[[], int] | None) -> None:  # (fork)
        """名字算连续在用的天数 (``actor_scraping.name_period_gap_days``) 读取; 运行时挂接, 每次现读热配置."""
        self._period_gap = read

    def period_gap_days(self) -> int | None:  # (fork)
        return None if self._period_gap is None else self._period_gap()

    def set_performer_flag_pending(self, path: Path | None) -> None:  # (fork)
        """「标记待重算」的标记文件位置 (运行时挂接, 在数据目录下); 没挂接 (测试) 时标记是空操作."""
        self._performer_flag_pending = path

    def mark_performer_flags_pending(self) -> None:  # (fork)
        """刮削 / 改别名后只记一笔「待重算」; 真正的重算由 ``performer_flag.auto`` 循环按最短间隔排队 (批量刮削不会排出成百上千次全量重算).

        会在写会话的提交前钩子里调用: 写文件失败 (``OSError``) 只记 warning, 不抛 (否则改别名的事务会跟着回滚); 代价是这次变动要等下次触发才重算.
        """
        path = self._performer_flag_pending
        if path is None or path.exists():
            return
        try:
            with failures.watch("performer_flag_mark", "演员类别的待重算标记写不进"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(datetime.now(UTC).isoformat(timespec="seconds"), encoding="utf-8")
        except OSError:
            logger.warning("performer flag pending mark failed", path=str(path), exc_info=True)

    def performer_flags_pending(self) -> bool:  # (fork)
        path = self._performer_flag_pending
        return path is not None and path.exists()

    def clear_performer_flags_pending(self) -> None:  # (fork)
        path = self._performer_flag_pending
        if path is not None:
            path.unlink(missing_ok=True)

    def set_media_hook(self, hook: MediaChangeHook | None) -> None:
        """热重载替换语义服务时重设; 元数据写库路径据此重算向量."""
        self._media_hook = hook

    async def notify_media_changed(self, metadata_id: int) -> None:
        if self._media_hook is not None:
            await self._media_hook.metadata_changed(metadata_id)

    async def initialize(self) -> None:
        """``create_all`` 仅补缺表; schema 演进须经 Alembic."""
        async with self._write_lock, self._engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    def _session(self) -> AsyncSession:
        return new_session(self._engine)
