"""分类重名查重: 比对键相同的自动合并 (``facet_dedup.auto_merge`` 关闭时进审核页), 其余按规则候选与大模型分组, 把握高的自动合并, 其余进审核.

大模型只做「哪些名字是同一个」的判断, 不改名字; 没有配置大模型时只做确定性合并, 规则候选全部进审核.
大模型分出的组只有 ``facet_dedup.llm_auto_merge_kinds`` 里的分类才自动合并 (默认不含系列与标签), 其余进审核页.
开了标签翻译且目标是中文时, 标签组的标准名取已是目标字形的写法, 都不是就取转换后的写法; VR 固定写法优先于它.
每合并一组就提交 NFO 同步任务, 不在这里直接动文件; 导演的名字不在 NFO 同步范围内 (``NFO_SYNC_KINDS``), 合并导演只改库, NFO 里的旧名等下次重写 NFO 时更新.
写法变体 (平假名 / 片假名 / 罗马字 / 外部读音对得上, 见 ``utils/name_variants.py``) 成组的候选一律进审核, 不自动合并, 演员也一样.
演员另有一步: 逐个到 sougouwiki 核对艺名 (``facet_dedup.actor_name_check``), 改成最新艺名并处理重复的演员, 规则见 ``actor_stage_name.py``.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta

import structlog

from ..config import HotSettings
from ..crawlers.actor import ActorFetcher, ActorMetadata
from ..db.models import FacetDedupSource, FacetDedupStatus, FacetKind, TaskType
from ..db.repo_types import FacetChange, FacetDedupEntity, FacetGroupDraft
from ..db.repository import Repository
from ..enums import Language, SiteName
from ..llm.facet_dedup import DedupItem, FacetGroup, FacetGrouper
from ..net.errors import FailureReason, SourceError
from ..parsing import is_vr_tag
from ..parsing.genre_canon import Outcome
from ..utils.glyphs import is_target_glyph, to_target_glyphs
from ..utils.name_key import has_han_or_kana
from ..utils.name_variants import (
    Reading,
    ReadingSource,
    VariantEvidence,
    evidence_reason,
    has_kana,
    kana_key,
    romaji_keys,
    variant_matches,
)
from .actor_scrape import ActorCrawlerFactoryLike
from .actor_stage_name import StageNameUpdater
from .genre_canon import GenreCanonService, tag_target
from .models import FacetDedupPayload, FacetDedupResult
from .nfo_field_sync import nfo_sync_payload
from .protocol import TaskHandler, TaskResult
from .tag_translation import follow_tag_translations

logger = structlog.get_logger()

__all__ = ["FacetDedupHandler", "rule_candidates", "variant_candidates"]

_BATCH = 300
_MIN_AFFIX = 3
_MAX_CANDIDATE = 8
"""规则候选一组最多这么多个名字; 更多的前后缀撞车太含糊, 留给大模型从整份名单里判断."""
_PAREN = re.compile(r"^(.+)\((.+)\)$")
_NAME_CHECK_SITE = SiteName.SOUGOUWIKI
_NAME_CHECK_TTL = timedelta(days=30)
"""sougouwiki 快照超过这么久才再核对."""
_NAME_CHECK_MAX_FAILURES = 5
"""连续这么多个演员请求失败就停止核对 (站点不可达时不逐个等超时)."""
_LOOKUP_MISS_REASONS = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})


def _is_target_glyph(name: str, target: Language | None) -> bool:
    return target is None or is_target_glyph(name, target)


def _ranked(
    entities: Sequence[FacetDedupEntity],
    hint: str | None = None,
    *,
    kind: FacetKind | None = None,
    glyph_target: Language | None = None,
) -> list[FacetDedupEntity]:
    """影片数多的在前, 打平先看 ``hint`` (大模型建议的标准名), 再看 id.

    标签的 VR 例外: 组内有 ``VR_TAGS`` 里的写法时它排最前 (VR 判定要求标签整体等于该词表).
    其次 ``glyph_target`` 非空 (标签翻译目标是中文) 时, 已是目标字形的写法排在不是的前面.
    """
    is_tag = kind == FacetKind.TAG
    return sorted(
        entities,
        key=lambda e: (
            is_tag and not is_vr_tag(e.name),
            is_tag and not _is_target_glyph(e.name, glyph_target),
            -e.count,
            e.name != hint,
            e.id,
        ),
    )


def rule_candidates(entities: Sequence[FacetDedupEntity]) -> list[frozenset[str]]:
    """规则候选: ``A(B)`` 拆开后与别的实体键相等的, 以及短键是长键前缀或后缀的 (短键至少 3 个字符)."""
    by_key: dict[str, list[FacetDedupEntity]] = {}
    for entity in entities:
        if entity.match_key:
            by_key.setdefault(entity.match_key, []).append(entity)
    found: set[frozenset[str]] = set()
    for entity in entities:
        parsed = _PAREN.match(entity.match_key)
        if parsed is None:
            continue
        group = {entity.name}
        for part in parsed.groups():
            group.update(other.name for other in by_key.get(part, []) if other.id != entity.id)
        if len(group) >= 2:
            found.add(frozenset(group))
    keys = sorted(by_key, key=len)
    for index, short in enumerate(keys):
        if len(short) < _MIN_AFFIX:
            continue
        group = {entity.name for entity in by_key[short]}
        for long in keys[index + 1 :]:
            if len(long) > len(short) and (long.startswith(short) or long.endswith(short)):
                group.update(entity.name for entity in by_key[long])
        if 2 <= len(group) <= _MAX_CANDIDATE:
            found.add(frozenset(group))
    return sorted(found, key=sorted)


_MAX_BUCKET = 40
"""同一个归一键下超过这么多个名字就不当候选 (含糊的短键), 否则两两比对太多."""


def variant_candidates(
    entities: Sequence[FacetDedupEntity], readings: Mapping[str, Reading] | None = None
) -> list[tuple[frozenset[str], list[VariantEvidence]]]:
    """写法变体候选: 平假名 / 片假名 / 罗马字 / 外部读音对得上的名字成组, 每组附上各类依据 (同类取最高把握度).

    先按假名键与罗马字键分桶, 桶内两两用 ``variant_matches`` 确认, 有依据的连成组 (一组最多 ``_MAX_CANDIDATE`` 个,
    更大的太含糊, 不提). ``match_key`` 相同的名字不在这里比 (比对键合并已管).
    """
    buckets: dict[str, set[str]] = {}
    for entity in entities:
        keys = {f"k:{kana_key(entity.name)}"} if has_kana(entity.name) else set()
        keys |= {f"r:{key}" for key in romaji_keys(entity.name)}
        reading = readings.get(entity.name) if readings else None
        if reading is not None:
            keys |= {f"r:{key}" for text in (reading.kana, reading.romaji) if text for key in romaji_keys(text)}
        for key in keys:
            buckets.setdefault(key, set()).add(entity.name)
    parent: dict[str, str] = {}
    evidence: dict[frozenset[str], list[VariantEvidence]] = {}

    def find(name: str) -> str:
        while parent.setdefault(name, name) != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    for names in buckets.values():
        if not 2 <= len(names) <= _MAX_BUCKET:
            continue
        ordered = sorted(names)
        for index, first in enumerate(ordered):
            for second in ordered[index + 1 :]:
                pair = frozenset((first, second))
                if pair in evidence:
                    continue
                found = variant_matches(first, second, readings)
                if found:
                    evidence[pair] = found
                    parent[find(first)] = find(second)
    members: dict[str, set[str]] = {}
    for pair in evidence:
        for name in pair:
            members.setdefault(find(name), set()).add(name)
    result: list[tuple[frozenset[str], list[VariantEvidence]]] = []
    for group in members.values():
        if not 2 <= len(group) <= _MAX_CANDIDATE:
            continue
        best: dict[str, VariantEvidence] = {}
        for pair, found in evidence.items():
            if pair <= group:
                for item in found:
                    if item.kind not in best or item.confidence > best[item.kind].confidence:
                        best[item.kind] = item
        result.append((frozenset(group), sorted(best.values(), key=lambda e: (-e.confidence, e.kind))))
    return sorted(result, key=lambda item: sorted(item[0]))


class _Run:
    """一次查重的累计: 结果计数、待审草稿与要同步 NFO 的改名."""

    def __init__(self, kind: FacetKind) -> None:
        self.kind = kind
        self.result = FacetDedupResult(kind=kind)
        self.pending: list[tuple[FacetGroupDraft, dict[str, int]]] = []
        self.variants: dict[frozenset[str], list[VariantEvidence]] = {}
        """写法变体候选组 → 依据: 这类组一律进人工审核."""


class FacetDedupHandler(TaskHandler[FacetDedupPayload, FacetDedupResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        grouper: FacetGrouper | None = None,
        actor_factory: ActorCrawlerFactoryLike | None = None,
        reading_source: ReadingSource | None = None,
    ) -> None:
        super().__init__(payload_t=FacetDedupPayload, result_t=FacetDedupResult)
        self._repo = repo
        self._config = hot.facet_dedup
        self._glyph_target = hot.tag_glyph_target()
        self._grouper = grouper
        self._hot = hot
        self._genre_codes: dict[str, str] = {}
        """标签名 → 它映射到的 JavLibrary 类别 (只在标签查重一次运行内有效)."""

        self._actor_factory = actor_factory
        self._reading_source = reading_source
        self._stage_names = StageNameUpdater(repo, hot)

    async def handle(self, payload: FacetDedupPayload) -> TaskResult[FacetDedupResult]:
        run = _Run(payload.kind)
        declined = await self._repo.list_facet_dedup_declined(payload.kind)
        entities = await self._repo.list_facet_dedup_entities(payload.kind)
        await self.report_progress(0, 3, "按比对键合并")
        await self._merge_same_key(run, entities, declined)
        if payload.kind == FacetKind.ACTOR:
            # 艺名核对耗时长且随时可能被取消: 第一步的待审结果先落库.
            await self._repo.replace_pending_facet_dedup(payload.kind, run.pending)
            run.result.pending = len(run.pending)
            await self._check_names(run)
            await self._add_variant_drafts(run)
        else:
            await self.report_progress(1, 3, "查找相近的写法")
            held = {name for draft, _counts in run.pending for name in draft.names}
            remaining = [e for e in await self._repo.list_facet_dedup_entities(payload.kind) if e.name not in held]
            self._genre_codes = await self._load_genre_codes(payload.kind, remaining)
            await self._merge_similar(run, remaining, declined)
            await self._repo.replace_pending_facet_dedup(payload.kind, run.pending)
            run.result.pending = len(run.pending)
        await self.report_progress(3, 3, "完成")
        return TaskResult(success=True, result=run.result)

    async def _readings(self, kind: FacetKind, entities: Sequence[FacetDedupEntity]) -> Mapping[str, Reading]:
        """汉字名字的外部读音 (只有人名分类有); 来源缺失或查不到返回空表."""
        if self._reading_source is None or kind not in (FacetKind.ACTOR, FacetKind.DIRECTOR):
            return {}
        names = [e.name for e in entities if not has_kana(e.name) and not e.name.isascii()]
        return await self._reading_source.readings(names) if names else {}

    async def _variant_groups(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> list[frozenset[str]]:
        """算出写法变体候选 (记进 ``run.variants``), 返回没被用户判过「不是同一个」的组."""
        readings = await self._readings(run.kind, entities)
        groups = []
        for group, found in variant_candidates(entities, readings):
            if self._declined(sorted(group), declined) or self._distinct_genres(sorted(group)):
                continue
            run.variants[group] = found
            groups.append(group)
        return groups

    async def _add_variant_drafts(self, run: _Run) -> None:
        """演员没有大模型分组这一步: 写法变体候选直接作为待审组追加 (比对键相同的待审组里的名字除外)."""
        declined = await self._repo.list_facet_dedup_declined(run.kind)
        held = {name for draft, _counts in run.pending for name in draft.names}
        entities = [e for e in await self._repo.list_facet_dedup_entities(run.kind) if e.name not in held]
        by_name = {entity.name: entity for entity in entities}
        for group in await self._variant_groups(run, entities, declined):
            run.pending.append(self._variant_draft(run, group, by_name))
        await self._repo.replace_pending_facet_dedup(run.kind, run.pending)
        run.result.pending = len(run.pending)

    def _variant_draft(
        self, run: _Run, group: frozenset[str], by_name: dict[str, FacetDedupEntity]
    ) -> tuple[FacetGroupDraft, dict[str, int]]:
        members = self._ranked(run.kind, [by_name[name] for name in group])
        found = run.variants[group]
        reasons = "、".join(dict.fromkeys(evidence_reason(item) for item in found))
        draft = FacetGroupDraft(
            kind=run.kind,
            names=[e.name for e in members],
            suggested_canonical=self._canonical(run.kind, members),
            confidence=max(item.confidence for item in found),
            reason=f"{reasons}, 需要人工确认",
            source=FacetDedupSource.RULE,
        )
        return draft, {e.name: e.count for e in members}

    async def _load_genre_codes(self, kind: FacetKind, entities: Sequence[FacetDedupEntity]) -> dict[str, str]:
        if kind != FacetKind.TAG:
            return {}
        service = GenreCanonService(self._repo, tag_target(self._hot), [], record_unknown=False)
        decided = await service.decisions([e.name for e in entities])
        return {name: d.code for name, d in decided.items() if d.outcome is Outcome.MAPPED and d.code is not None}

    def _distinct_genres(self, names: Sequence[str]) -> bool:
        """组里的名字分属不同的 JavLibrary 类别 (如「美少女」与「美少女电影」): 类别表已经把它们分开, 不当重名提出."""
        return len({self._genre_codes[n] for n in names if n in self._genre_codes}) >= 2

    async def _check_names(self, run: _Run) -> None:
        """逐个向 sougouwiki 核对演员的艺名; 受站点限速, 演员多时较久. 请求失败的演员留到下次."""
        if self._actor_factory is None or not self._config.actor_name_check:
            return
        crawler = (await self._actor_factory.get_actor_crawlers([_NAME_CHECK_SITE])).get(_NAME_CHECK_SITE)
        if crawler is None:
            run.result.name_check_unavailable = True
            return
        stale_before = datetime.now(UTC) - _NAME_CHECK_TTL
        actor_ids = await self._repo.list_actors_for_name_check(stale_before=stale_before, site=str(_NAME_CHECK_SITE))
        failures = 0
        for done, actor_id in enumerate(actor_ids):
            await self.report_progress(done, len(actor_ids), f"核对艺名 {done}/{len(actor_ids)}")
            names = await self._repo.get_actor_lookup_names(actor_id)
            if not names:
                continue
            try:
                meta = await self._lookup_name(crawler, names)
            except SourceError as exc:
                failures += 1
                run.result.name_failed += 1
                logger.warning("actor name check failed", actor_id=actor_id, reason=str(exc.reason), error=str(exc))
                if failures >= _NAME_CHECK_MAX_FAILURES:
                    run.result.name_check_stopped = True
                    break
                continue
            failures = 0
            run.result.name_checked += 1
            await self._store_snapshot(actor_id, meta)
            if meta is None or not await self._stage_names.films_match(actor_id, meta):
                run.result.name_not_found += 1
                continue
            try:
                outcome = await self._stage_names.apply(actor_id, meta)
            except ValueError as exc:
                logger.warning("actor stage name skipped", actor_id=actor_id, error=str(exc))
                continue
            run.result.name_renamed += outcome.renamed
            run.result.name_merged += outcome.merged
            run.result.name_pending += outcome.pending

    @staticmethod
    async def _lookup_name(crawler: ActorFetcher, names: Sequence[str]) -> ActorMetadata | None:
        """按查找名逐个试, 命中即止; 站点答复「没有这个名字」换下一个名字, 其它失败向上抛."""
        for name in names:
            try:
                meta = await crawler.fetch(name)
            except SourceError as exc:
                if exc.reason not in _LOOKUP_MISS_REASONS:
                    raise
                continue
            if meta is not None:
                return meta
        return None

    async def _store_snapshot(self, actor_id: int, meta: ActorMetadata | None) -> None:
        """核对结果 (含没找到) 记进 ``raw``, 30 天内不再核对这个演员; 演员刮削读到它也不再重复请求."""
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        snapshot = (meta or ActorMetadata()).model_copy(update={"fetched_at": (meta and meta.fetched_at) or stamp})
        actor = await self._repo.get_actor(actor_id)
        if actor is None:
            return
        raw = {**(actor.raw or {}), str(_NAME_CHECK_SITE): snapshot.model_dump(exclude_none=False)}
        await self._repo.update_actor(actor_id, raw=raw)

    @staticmethod
    def _declined(names: Sequence[str], declined: Sequence[frozenset[str]]) -> bool:
        """这一组完全落在某次判过的集合里: 不再提出."""
        return any(frozenset(names) <= known for known in declined)

    @staticmethod
    def _overlaps_declined(names: Sequence[str], declined: Sequence[frozenset[str]]) -> bool:
        """组里至少两个名字同属某次判过「不是同一个」的集合: 不自动合并, 整组交人工."""
        wanted = frozenset(names)
        return any(len(wanted & known) >= 2 for known in declined)

    async def _merge_same_key(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        by_key: dict[str, list[FacetDedupEntity]] = {}
        for entity in entities:
            if entity.match_key:
                by_key.setdefault(entity.match_key, []).append(entity)
        for key in sorted(by_key):
            group = self._ranked(run.kind, by_key[key])
            if len(group) < 2:
                continue
            names = [entity.name for entity in group]
            canonical = self._canonical(run.kind, group)
            if self._declined(names, declined):
                run.result.skipped += 1
                continue
            draft = FacetGroupDraft(
                kind=run.kind,
                names=names,
                suggested_canonical=canonical,
                reason="写法只差空格、全半角、大小写或标点",
                source=FacetDedupSource.KEY,
            )
            # 纯拉丁字母的演员名 (AIKA / Aika) 写法差异可能是不同的人, 不自动合并.
            latin_actors = run.kind == FacetKind.ACTOR and not any(has_han_or_kana(name) for name in names)
            if latin_actors or not self._config.auto_merge or self._overlaps_declined(names, declined):
                if latin_actors:
                    draft.reason = "名字只含拉丁字母, 可能是不同的人, 需要人工确认"
                run.pending.append((draft, {e.name: e.count for e in group}))
                continue
            await self._auto_merge(run, draft, canonical)

    def _canonical(self, kind: FacetKind, ranked: Sequence[FacetDedupEntity]) -> str:
        """标准名: 排最前的写法; 标签组里没有已是目标字形的写法时取它转换后的写法 (VR 固定写法除外)."""
        name = ranked[0].name
        if kind != FacetKind.TAG or self._glyph_target is None or is_vr_tag(name):
            return name
        return to_target_glyphs(name, self._glyph_target)

    def _ranked(
        self, kind: FacetKind, entities: Sequence[FacetDedupEntity], hint: str | None = None
    ) -> list[FacetDedupEntity]:
        return _ranked(entities, hint, kind=kind, glyph_target=self._glyph_target)

    async def _auto_merge(self, run: _Run, draft: FacetGroupDraft, canonical: str) -> bool:
        merged = await self._repo.merge_facet_group(
            run.kind, draft.names, canonical, review=(draft, FacetDedupStatus.AUTO_MERGED)
        )
        if merged is None:
            run.result.skipped += 1
            return False
        run.result.auto_merged += 1
        await follow_tag_translations(
            self._repo, run.kind, merged.change, review_id=merged.review.id, mark_manual=False
        )
        await self._queue_sync(merged.change)
        return True

    async def _queue_sync(self, change: FacetChange) -> None:
        """每合并一组就立刻提交 NFO 同步, 查重中途取消或出错时已完成的合并也不会漏改 NFO."""
        if not self._config.sync_nfo:
            return
        sync = nfo_sync_payload(change.renames, change.metadata_ids)
        if sync is not None:
            await self._repo.create_task(TaskType.NFO_FIELD_SYNC, sync, priority=-1)

    async def _merge_similar(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        by_name = {entity.name: entity for entity in entities}
        candidates = [
            group
            for group in rule_candidates(entities)
            if not self._declined(sorted(group), declined) and not self._distinct_genres(sorted(group))
        ]
        candidates.extend(
            group for group in await self._variant_groups(run, entities, declined) if group not in candidates
        )
        evaluated: set[frozenset[str]] = set()
        consumed: set[str] = set()
        if self._grouper is None:
            run.result.llm_unconfigured = True
        else:
            ordered = sorted(entities, key=lambda e: (e.match_key, e.id))
            for start in range(0, len(ordered), _BATCH):
                batch = ordered[start : start + _BATCH]
                names = {entity.name for entity in batch}
                hints = [group for group in candidates if group <= names]
                answer = await self._grouper.group(
                    run.kind,
                    [DedupItem(name=e.name, count=e.count, prefixes=tuple(e.prefixes)) for e in batch],
                    [sorted(group) for group in hints],
                )
                if answer is None:
                    run.result.llm_failed = True
                    continue
                run.result.llm_used = True
                evaluated.update(hints)
                for group in answer:
                    await self._handle_llm_group(run, group, by_name, declined, consumed)
        for group in candidates:
            if group in evaluated or group & consumed:
                continue
            if group in run.variants:
                run.pending.append(self._variant_draft(run, group, by_name))
                continue
            members = self._ranked(run.kind, [by_name[name] for name in group])
            counts = {e.name: e.count for e in members}
            draft = FacetGroupDraft(
                kind=run.kind,
                names=[e.name for e in members],
                suggested_canonical=self._canonical(run.kind, members),
                reason="名字相近, 需要人工确认",
                source=FacetDedupSource.RULE,
            )
            run.pending.append((draft, counts))

    async def _handle_llm_group(
        self,
        run: _Run,
        group: FacetGroup,
        by_name: dict[str, FacetDedupEntity],
        declined: Sequence[frozenset[str]],
        consumed: set[str],
    ) -> None:
        names = [name for name in dict.fromkeys(group.names) if name in by_name]
        if (
            len(names) < 2
            or consumed.intersection(names)
            or self._declined(names, declined)
            or self._distinct_genres(names)
        ):
            run.result.skipped += 1
            return
        members = self._ranked(run.kind, [by_name[name] for name in names], group.canonical)
        canonical = self._canonical(run.kind, members)
        draft = FacetGroupDraft(
            kind=run.kind,
            names=[e.name for e in members],
            suggested_canonical=canonical,
            confidence=group.confidence,
            reason=group.reason,
            source=FacetDedupSource.LLM,
        )
        consumed.update(draft.names)
        consumed_names = frozenset(draft.names)
        if (
            self._config.auto_merge
            and run.kind in self._config.llm_auto_merge_kinds
            and group.confidence >= self._config.min_confidence
            and not self._overlaps_declined(draft.names, declined)
            and not any(len(consumed_names & variant) >= 2 for variant in run.variants)
        ):
            await self._auto_merge(run, draft, canonical)
        else:
            run.pending.append((draft, {e.name: e.count for e in members}))
