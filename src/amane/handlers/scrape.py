import asyncio
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from structlog.contextvars import bind_contextvars

from ..aggregate import (
    SCALAR_FIELDS,
    AggregatedMetadata,
    CrawlerLike,
    FieldLanguage,
    RuleQuery,
    aggregate,
    compile_priority,
)
from ..aggregate.reconcile import Verdict, assess_difference, reconcile
from ..crawlers.models import MediaMetadata, SearchHint, SearchQuery
from ..crawlers.site_roles import builtin_descriptors
from ..crawlers.sites.local_nfo import find_legacy_nfo, parse_nfo
from ..db.facet_rules import RulesByKind
from ..db.models import Metadata, NfoReviewStatus, TaskStatus, TaskType
from ..db.siblings import match_sibling, year_of
from ..enums import ActorGender, MetadataField, SiteName
from ..llm.adjudicator import IdentityAdjudicator, IdentityQuestion
from ..media import materialize_images
from ..observability import current
from ..observability.models import SiteOutcomeKind
from ..organize.duplicates import NfoSummary, nfo_summary
from ..plugins.models import SourceDescriptor, SourceTrait
from ..utils.text import strip_promo_boilerplate
from ._common import ensure_oshash, finalize_media_file
from .identity import record_identity
from .legacy_nfo import NFO_SOURCE, ImportOutcome, apply_import, judge_identity
from .models import (
    ActorScrapePayload,
    CacheKind,
    LegacyNfoSummary,
    OrganizePayload,
    ScrapePayload,
    ScrapeResult,
)
from .protocol import FollowupTask, TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..aggregate import AggregateResult
    from ..config import HotSettings
    from ..db.models import MediaFile
    from ..db.repository import Repository
    from ..llm import Translator
    from ..llm.adjudicator import ConflictAdjudicator, IdentityRuling
    from ..media import ResourceStore
    from ..net.http import WebClient

# 进度: 聚合按已满足标量字段计数; 其后固定两步 (物化图片 / 持久化).
_PROGRESS_POST_STEPS = 2


class CrawlerFactoryLike(Protocol):
    async def get_crawlers(self, names: Iterable[str]) -> dict[str, CrawlerLike]: ...


class ScrapeHandler(TaskHandler[ScrapePayload, ScrapeResult]):
    """不移动库内文件; 库目录落盘由 ORGANIZE 负责."""

    def __init__(
        self,
        repo: Repository,
        factory: CrawlerFactoryLike,
        resource_store: ResourceStore,
        pipeline_config: HotSettings,
        web_client: WebClient | None = None,
        translator: Translator | None = None,
        source_catalog: Sequence[SourceDescriptor] | None = None,
        *,
        adjudicator: ConflictAdjudicator | None = None,
    ):
        super().__init__(payload_t=ScrapePayload, result_t=ScrapeResult)
        self._adjudicator = adjudicator
        self._repo = repo
        self._factory = factory
        self._config = pipeline_config
        self._web_client = web_client
        self._resource_store = resource_store
        self._translator = translator
        # 调度事实只从来源目录读取: 内置来源的 descriptor 由 profile() 合成, 插件来源由插件声明.
        catalog = source_catalog if source_catalog is not None else builtin_descriptors()
        self._multi_language_sources = frozenset(d.id for d in catalog if SourceTrait.MULTI_LANGUAGE in d.traits)
        self._partial_sources = frozenset(d.id for d in catalog if SourceTrait.NEEDS_PARTIAL in d.traits)
        self._file_hash_sources = frozenset(d.id for d in catalog if SourceTrait.USES_FILE_HASH in d.traits)

    async def handle(self, payload: ScrapePayload) -> TaskResult[ScrapeResult]:
        bind_contextvars(number=payload.number)

        content_type = payload.content_type
        progress_total = len(SCALAR_FIELDS) + _PROGRESS_POST_STEPS
        rec = current()

        file = None
        if payload.media_file_id:
            file = await self._repo.get_media_file(media_id=payload.media_file_id)
        # 同号有多个条目时, 先定下这次刮的是哪一个, 以及要的是哪一部片; 没有兄弟条目时 variant 为空、hint 为 None.
        variant, hint = await self._identify(payload, file)

        # 启用 metadata 缓存时读取 raw 快照.
        use_metadata_cache = CacheKind.metadata in payload.use_cache
        db_data = await self._repo.get_metadata_by_number(payload.number, variant) if use_metadata_cache else None
        if db_data is not None and db_data.raw:
            rec.write_raw_cache(db_data.raw)

        # 校验 content_type 路由; 无资格站点则失败.
        route = self._config.scraping.content_routes.get(content_type)
        # 设置 nfo_import.auto_on_scrape 开启时, 只要有对应的媒体文件就按旧 NFO 导入流程走,
        # 不依赖载荷标记 (库扫描与重启前已入队的任务载荷里没有它).
        read_legacy_nfo = payload.legacy_nfo or (self._config.nfo_import.auto_on_scrape and file is not None)
        if read_legacy_nfo and route:
            # 旧 NFO 导入时 NFO 不进字段链, 而是与网上结果逐字段比对.
            route = [site for site in route if site != SiteName.LOCAL_NFO]
        if not route:
            rec.warning("no eligible crawlers for content type", content_type=content_type)
            return TaskResult(success=False, error=f"内容类型 {content_type} 没有可用来源")
        rec.info("scraping started", content_type=str(content_type), crawlers=route)
        rec.update_summary(eligible_sites=[str(s) for s in route])

        crawlers = await self._factory.get_crawlers(route)
        if not crawlers:
            current().warning("no crawlers available", requested=route)
            return TaskResult(success=False, error=f"番号 {payload.number} 没有可用来源")

        if payload.legacy_nfo and file is None:
            return TaskResult(success=False, error="旧 NFO 导入需要视频文件")

        # 仅当本次可用来源声明需要指纹时计算 oshash.
        file_hash = file.oshash if file else None
        if file is not None and file_hash is None and any(name in self._file_hash_sources for name in crawlers):
            file_hash = await ensure_oshash(self._repo, file)

        q = SearchQuery(
            payload.number,
            file.path if file else None,
            file_hash,
            payload.content_type,
            hint=hint,
        )

        field_priority = compile_priority(
            route, self._config.scraping.field_priority, self._config.scraping.field_blacklist
        )
        field_language = self._config.scraping.field_language

        await self.report_progress(0, progress_total, "fetch")

        async def _on_fetch_progress(current: int, _total: int, message: str = "") -> None:
            # aggregate 上报的 current 是已满足标量字段数; 分母由 handler 统一为含后续步骤的 total.
            await self.report_progress(current, progress_total, message)

        # 出站: 执行获取图 (execute_graph), 声明依赖的来源在第二段; 按 use_cache 复用 raw 快照.
        result = await aggregate(
            q,
            crawlers,
            field_priority,
            field_language,
            db_data.raw if db_data else None,
            on_progress=_on_fetch_progress,
            multi_lang_sites=self._multi_language_sources,
            deferred_sites=frozenset(name for name in crawlers if name in self._partial_sources),
            load_rules=self._load_rules,
        )

        if hint is not None and not result.raw and file is not None and not read_legacy_nfo:
            # 同号有兄弟条目, 而没有任何站点给出这一部片: 用文件旁的旧 NFO 作数据来源, 不算失败.
            result = await self._fallback_local_nfo(q, result, field_language)

        # 站点结果已由引擎 _fetch_one 逐条上报到 summary.outcomes; 这里只记录调度顺序.
        rec.update_summary(sites_queried=list(result.sites_queried))

        legacy: tuple[LegacyNfoSummary, ImportOutcome] | None = None
        legacy_failure: str | None = None
        if read_legacy_nfo and file is not None:
            imported = await self._import_legacy_nfo(payload.number, file.path, result, file.duration)
            if isinstance(imported, str):
                # 自动读取只是顺带: 没有 / 读不了旧 NFO 时按普通刮削处理, 失败原因不进错误信息.
                legacy_failure = imported if payload.legacy_nfo else None
            else:
                legacy = imported

        # 标量可以全空: 只要有来源返回结果, 海报 / 评分 / external_id 仍可入库.
        if not result.raw:
            current().warning("no data found from any source", failed_sites=result.failed_sites)
            # 失败也要能回答"为什么刮不到": 站点明细随失败结果落库.
            return TaskResult(
                success=False,
                error=f"未找到 {payload.number} 的元数据"
                + (f"; {legacy_failure}" if legacy_failure is not None else ""),
                result=ScrapeResult(
                    field_sources=result.field_sources,
                    failed_sites=list(result.failed_sites),
                    outcomes=current().site_outcomes(),
                ),
            )

        # 获取结束: 进度分子对齐标量字段数, 其后为物化与持久化.
        await self.report_progress(len(SCALAR_FIELDS), progress_total, "fetch")

        # 翻译文本字段; 失败不阻断刮削.
        if self._translator is not None:
            await self._translate_metadata(result.metadata, field_language, CacheKind.trans in payload.use_cache)

        # 物化到 Resource; 失败保留原始 URL.
        poster_out = result.metadata.poster_urls
        thumb_out = result.metadata.thumb_urls
        trailer_out = result.metadata.trailer_urls
        if self._web_client is not None:
            try:
                materialized = await materialize_images(
                    result.metadata.poster_urls,
                    result.metadata.thumb_urls,
                    result.metadata.trailer_urls,
                    self._resource_store,
                    self._web_client,
                    self._config,
                    self._resource_store.data_dir,
                    content_type=content_type,
                    extrafanart_urls=result.metadata.extrafanart_urls,
                )
                poster_out = materialized.poster_urls
                thumb_out = materialized.thumb_urls
                trailer_out = materialized.trailer_urls
            except Exception:
                current().warning("image materialization failed, keeping raw urls", number=payload.number)

        await self.report_progress(len(SCALAR_FIELDS) + 1, progress_total, "materialize")

        # 写库并关联 MediaFile. Metadata.actors 仍是展示名; 性别写入 Actor 空位.
        cast = result.metadata.actors
        meta = await self._repo.upsert_metadata(
            number=payload.number,
            variant=variant,
            content_type=payload.content_type,
            actor_genders={item.name: item.gender for item in cast if item.gender != ActorGender.UNKNOWN},
            title=result.metadata.title,
            actors=[item.name for item in cast],
            studio=result.metadata.studio,
            publisher=result.metadata.publisher,
            release=result.metadata.release,
            release_physical=result.metadata.release_physical,
            release_digital=result.metadata.release_digital,
            runtime=result.metadata.runtime,
            tags=result.metadata.tags,
            series=result.metadata.series,
            plot=result.metadata.plot,
            directors=result.metadata.directors,
            poster_urls=poster_out,
            thumb_urls=thumb_out,
            trailer_urls=trailer_out,
            extrafanart_urls=result.metadata.extrafanart_urls,
            scores={s.site: s.score for s in result.metadata.scores},
            external_ids=result.metadata.external_ids,
            source_urls=result.metadata.source_urls,
            field_sources=result.field_sources,
            raw=result.raw,
            # metadata 缓存生效时 raw 只替换/新增, 本次未取得的站点快照保留.
            merge_raw=use_metadata_cache,
        )

        assert meta.id is not None
        if legacy is not None:
            _, outcome = legacy
            await self._repo.replace_nfo_reviews(meta.id, outcome.reviews)
            if payload.media_file_id is not None:
                await record_identity(self._repo, payload.media_file_id, meta.id, outcome.identity)
            if outcome.locked:
                await self._repo.set_metadata_locks(
                    meta.id, {*(MetadataField(f) for f in meta.locked_fields), *outcome.locked}
                )

        await finalize_media_file(self._repo, payload.media_file_id, meta.id)

        # 为尚未刮削的演员扇出 ACTOR_SCRAPE.
        actor_followups = await self._actor_scrape_followups(meta.actors)
        # 库开启自动整理时为本次刮削的文件扇出 ORGANIZE.
        organize_followups = await self._auto_organize_followups(payload, file)

        await self.report_progress(progress_total, progress_total, "done")

        current().info(
            "scrape completed",
            metadata_id=meta.id,
            sites_used=len(set(result.field_sources.values())),
            fields_resolved=len(result.field_sources),
            failed_sites=result.failed_sites,
            actor_followups=len(actor_followups),
            organize_followups=len(organize_followups),
        )

        return TaskResult(
            success=True,
            result=ScrapeResult(
                metadata_id=meta.id,
                field_sources=result.field_sources,
                failed_sites=result.failed_sites,
                outcomes=current().site_outcomes(),
                legacy_nfo=legacy[0] if legacy is not None else None,
            ),
            followups=[*actor_followups, *organize_followups],
        )

    async def _identify(self, payload: ScrapePayload, file: MediaFile | None) -> tuple[str, SearchHint | None]:
        """同号有多个条目 (兄弟条目) 时定下刮哪一个, 以及要的是哪一部片; 否则 ``(payload.variant, None)``.

        条目的选取: 载荷指明的 variant, 其次文件已绑定的同号条目, 其次文件旁旧 NFO 的年份与兄弟条目对得上者,
        都没有就是主条目. hint 取自文件旁的旧 NFO (年份 / 片商 / 演员 / 标题); 无法读取时取条目自己已有的值.
        """
        siblings = await self._repo.list_metadata_by_number(payload.number)
        if len(siblings) < 2:
            return payload.variant, None
        summary = await self._legacy_summary(file) if file is not None else None
        chosen: Metadata | None = None
        if payload.variant:
            chosen = next((m for m in siblings if m.variant == payload.variant), None)
        elif file is not None and file.metadata_id is not None:
            chosen = next((m for m in siblings if m.id == file.metadata_id), None)
        if chosen is None and not payload.variant and (file is None or file.metadata_id is None):
            chosen = match_sibling(siblings, summary.year if summary is not None else None)
        variant = chosen.variant if chosen is not None else payload.variant
        hint = self._build_hint(summary, chosen, variant)
        current().info(
            "same number siblings",
            siblings=[m.variant for m in siblings],
            variant=variant,
            hint_year=hint.year if hint is not None else None,
        )
        return variant, hint

    async def _legacy_summary(self, file: MediaFile) -> NfoSummary | None:
        library = await self._repo.get_library(file.library_id)
        return await asyncio.to_thread(nfo_summary, file, library.trailer_pattern if library is not None else None)

    @staticmethod
    def _build_hint(summary: NfoSummary | None, chosen: Metadata | None, variant: str) -> SearchHint | None:
        if summary is not None:
            year = summary.year
            if year is None and variant.isdigit() and len(variant) == 4:
                year = int(variant)
            hint = SearchHint(
                year=year,
                studio=summary.studio,
                publisher=summary.publisher,
                actors=tuple(summary.actors),
                title=summary.title,
            )
        elif chosen is not None:
            year = year_of(chosen.release) or (int(variant) if variant.isdigit() and len(variant) == 4 else None)
            hint = SearchHint(
                year=year,
                studio=chosen.studio,
                publisher=chosen.publisher,
                actors=tuple(chosen.actors),
                title=chosen.title,
            )
        elif variant.isdigit() and len(variant) == 4:
            hint = SearchHint(year=int(variant))
        else:
            return None
        return None if hint.is_empty else hint

    async def _fallback_local_nfo(
        self, query: SearchQuery, failed: AggregateResult, field_language: FieldLanguage
    ) -> AggregateResult:
        """全部站点都没有结果时, 以旧 NFO (local_nfo 站) 单站聚合; 没有该来源或无法读取 NFO 时原样返回."""
        crawlers = await self._factory.get_crawlers([SiteName.LOCAL_NFO])
        if not crawlers:
            return failed
        current().info("no site matched the hint, falling back to legacy nfo", number=query.number)
        fallback = await aggregate(
            query,
            crawlers,
            compile_priority([SiteName.LOCAL_NFO], {}, {}),
            field_language,
            None,
            multi_lang_sites=self._multi_language_sources,
            load_rules=self._load_rules,
        )
        if not fallback.raw:
            return failed
        fallback.failed_sites = [*failed.failed_sites, *fallback.failed_sites]
        fallback.sites_queried = [*failed.sites_queried, *fallback.sites_queried]
        return fallback

    async def _import_legacy_nfo(
        self, number: str, video_path: str, result: AggregateResult, file_duration: float | None = None
    ) -> tuple[LegacyNfoSummary, ImportOutcome] | str:
        """读旧 NFO 并就地改写 ``result``: 比对、裁决、补值, NFO 快照并入 ``raw``.

        找不到或解析失败时返回原因, 本次按普通刮削处理. 网上没有任何结果时全部字段取 NFO.
        """
        rec = current()
        found = await find_legacy_nfo(Path(video_path), number)
        if found is None:
            rec.info("legacy nfo not found", video=video_path)
            return "视频旁没有找到旧 NFO"
        nfo_path, content = found
        nfo = parse_nfo(content, number)
        if nfo is None:
            rec.warning("legacy nfo unparsable", path=str(nfo_path))
            return f"旧 NFO 无法解析: {nfo_path}"

        online_found = bool(result.raw)
        site_results = {key: MediaMetadata.model_validate(value) for key, value in result.raw.items()}
        comparisons = reconcile(nfo, result.metadata if online_found else None, site_results)
        conflicts = [c for c in comparisons if c.verdict is Verdict.CONFLICT]
        min_confidence = self._config.nfo_import.min_confidence
        # 差别很大时同一次请求里再问「视频是不是这部片」; 否则请求与只裁决字段时完全一样.
        assessment = assess_difference(comparisons, file_duration)
        rulings = {}
        identity: IdentityRuling | None = None
        adjudicator = self._adjudicator
        if assessment.large and isinstance(adjudicator, IdentityAdjudicator):
            question = IdentityQuestion(
                file_duration_minutes=file_duration / 60 if file_duration is not None else None,
                comparisons=comparisons,
            )
            answer = await adjudicator.adjudicate_identity(number, conflicts, question)
            rulings, identity = answer.rulings, answer.identity
        elif conflicts and adjudicator is not None:
            rulings = await adjudicator.adjudicate(number, conflicts)
        outcome = apply_import(result.metadata, comparisons, rulings, min_confidence=min_confidence)
        outcome.identity = judge_identity(
            assessment, comparisons, identity, file_duration=file_duration, min_confidence=min_confidence
        )
        result.raw[NFO_SOURCE] = nfo.model_dump()
        result.field_sources.update(result.metadata.field_sources)

        summary = LegacyNfoSummary(
            nfo_path=str(nfo_path),
            online_found=online_found,
            filled_from_nfo=[str(c.field) for c in comparisons if c.verdict is Verdict.NFO_ONLY],
            decided_by_llm=[
                str(r.field) for r in outcome.reviews if r.status is NfoReviewStatus.LLM and r.confidence is not None
            ],
            pending_review=[str(r.field) for r in outcome.reviews if r.status is NfoReviewStatus.PENDING],
            identity_held=outcome.identity is not None,
        )
        rec.info(
            "legacy nfo imported",
            path=str(nfo_path),
            conflicts=len(conflicts),
            pending=outcome.pending,
            identity=outcome.identity.verdict.value if outcome.identity is not None else None,
            online_found=online_found,
        )
        return summary, outcome

    async def _load_rules(self, names: RuleQuery) -> RulesByKind | None:
        """按本次候选名取治理规则, 供聚合在取值前折叠分类字段.

        读取失败只保证取值期不中断: 落库期仍会按本行候选名重读一次, 那一步失败照常让任务失败.
        """
        try:
            return await self._repo.load_rules_for_names(names)
        except Exception:
            current().warning("facet rules unavailable, resolving without rules", kinds=sorted(str(k) for k in names))
            return None

    def failure_result(self, payload: ScrapePayload) -> ScrapeResult | None:
        """抓取之后崩掉时, 站点明细仍要能回答"为什么刮不到"."""
        outcomes = current().site_outcomes(include_unqueried=True)
        if not outcomes:
            return None
        return ScrapeResult(
            field_sources={},
            failed_sites=[row.site for row in outcomes if row.outcome is SiteOutcomeKind.FAILED],
            outcomes=outcomes,
        )

    async def _auto_organize_followups(self, payload: ScrapePayload, file: MediaFile | None) -> list[FollowupTask]:
        """库开启自动整理时为本次刮削的那一个文件描述 ORGANIZE 后继.

        范围只有该文件, 且后继只在父成功后创建, 因此整理必然发生在它刮削完成之后.
        按番号刮削没有可落盘的 `MediaFile` (库因此未知), 不在此列; `media_file_id` 非空但读不到
        文件或库说明索引与任务不一致, 记 debug 后不链.
        ``priority=-1``: 不抢占交互提交的任务; 自动整理彼此仍按 FIFO.

        整段 ``except`` 只为不让已写库的刮削任务转为 FAILED; 这一支不可达于任何预期输入, 出现即模型或
        数据库有问题, 按异常记日志. 此时整理不会发生, 该文件停在「已刮削未落盘」, 与完成事务失败同属不覆盖窗口.
        """
        if payload.media_file_id is None:
            return []
        if file is None or file.id is None:
            current().debug("auto organize skipped: media file missing", media_file_id=payload.media_file_id)
            return []
        try:
            library = await self._repo.get_library(file.library_id)
            if library is None:
                current().debug("auto organize skipped: library missing", library_id=file.library_id)
                return []
            if not library.auto_organize:
                return []
            # 测试模式撤回排队或运行时不再派自动整理: 否则刚挪回的文件会被整理走. 撤回做完后由用户或下次刮削再触发.
            if await self._repo.list_tasks(
                statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=(TaskType.TEST_MODE_UNDO,), limit=1
            ):
                current().info("auto organize skipped: test mode undo pending", media_file_id=file.id)
                return []
            organize = OrganizePayload(library_id=file.library_id, media_file_ids=[file.id])
            return [
                FollowupTask(
                    key=f"organize:{file.id}",
                    task_type=TaskType.ORGANIZE,
                    payload=organize.model_dump(mode="json"),
                    priority=-1,
                )
            ]
        except Exception:
            current().exception("failed to build auto organize followup", media_file_id=file.id)
            return []

    async def _actor_scrape_followups(self, actor_names: list[str]) -> list[FollowupTask]:
        """为尚未刮削的影片演员描述 ACTOR_SCRAPE 后继; 失败不阻断主流程.

        ``meta.actors`` 已是 FacetRule 后的规范名, 与 sync_metadata_facets 创建的 Actor 对应, 缺失名静默跳过.
        跳过 ``Actor.raw`` 非空者 (站点快照可复用).
        ``priority=-1``: 批量产生的演员任务不能抢占影片任务.
        """
        if not self._config.actor_scraping.auto_scrape or not actor_names:
            return []
        try:
            actors = await self._repo.get_actors_by_names(actor_names)
            return [
                FollowupTask(
                    key=f"actor-scrape:{actor.id}",
                    task_type=TaskType.ACTOR_SCRAPE,
                    payload=ActorScrapePayload(actor_id=actor.id).model_dump(mode="json"),
                    priority=-1,
                )
                for actor in actors
                if actor.id is not None and not actor.raw
            ]
        except Exception:
            current().warning("failed to build actor scrape followups", actors=actor_names)
            return []

    async def _translate_metadata(
        self, metadata: AggregatedMetadata, field_language: FieldLanguage, use_cache: bool
    ) -> None:
        """就地翻译 ``llm.translate_fields`` 中的文本标量. 单字段失败不影响其余, 全程不抛.
        ``use_cache`` 为 False 时跳过译文缓存读取, 但仍刷新缓存.
        """
        assert self._translator is not None
        fields = self._config.llm.translate_fields
        if MetadataField.TITLE in fields and metadata.title:
            translated = await self._translate_field(metadata.title, field_language, MetadataField.TITLE, use_cache)
            if translated:
                metadata.title = translated
        if MetadataField.PLOT in fields and metadata.plot:
            translated = await self._translate_field(metadata.plot, field_language, MetadataField.PLOT, use_cache)
            # 译文里可能带出机翻的宣传套话 (缓存里的旧译文也一样), 落库前再清一遍; 清空则保留原文.
            translated = strip_promo_boilerplate(translated)
            if translated:
                metadata.plot = translated

    async def _translate_field(
        self, value: str, field_language: FieldLanguage, field: MetadataField, use_cache: bool
    ) -> str | None:
        """翻译单字段; 异常忽略. 无目标语言或失败时返回 None."""
        assert self._translator is not None
        target = field_language.get(field)
        if target is None:
            return None
        try:
            result = await self._translator.translate(value, target, field, use_cache=use_cache)
        except Exception as e:
            current().warning("translation failed, keeping original", field=str(field), error=str(e))
            return None
        if result:
            current().debug("field translated", field=str(field), target=str(target))
        return result
