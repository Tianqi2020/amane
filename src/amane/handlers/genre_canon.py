"""标签收敛到 JavLibrary 类别表: 唯一的一条管线与补救任务 ``GENRE_CANONICALIZE``.

管线 (``GenreCanonService``) 对一部片的原始标签依次: 丢生成型标签 (``parsing/generated_tags.py``) →
按映射换成类别显示名 / 丢属性类 / 换成表外分类的规范名 (``parsing/genre_canon.py``) →
剩下的 (未映射、待判、规范名含假名) 才交给 ``TagTranslator`` → 去重保序. 刮削与旧 NFO 审核路径经
``ScrapeHandler._translate_tags`` 调用 ``canonicalize``, 补救任务按批调用同一组方法.

补救任务只改库, 不建 NFO 同步任务, 不写任何 NFO: 未整理片在存储上的旧 NFO 不改写, 新 NFO 由整理时按库内数据写出.
待判的标签不挡流程: 判定前按原名保留为独立分类, 同时列在审核页; 用户改判后用 ``tags`` 载荷按标签重算生效.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

import structlog

from ..config import HotSettings, NfoConfig
from ..db.models import GenreMapping
from ..db.repo_types import MetadataFacetChange, TagFilmRaw
from ..db.repository import Repository
from ..enums import GenreMappingAction, GenreMappingOrigin, Language, MetadataField
from ..llm.genre_judge import GenreJudge, GenreVerdict, JudgeItem
from ..llm.protocol import Translator
from ..parsing.generated_tags import NfoTagRules, clean_imported_tags
from ..parsing.genre_canon import (
    Decision,
    GenreCanonicalizer,
    MappingRef,
    Outcome,
    genre_key,
    load_genres,
    load_seed,
)
from ..utils.name_key import match_key
from .models import GenreCanonicalizePayload, GenreCanonicalizeResult
from .protocol import TaskHandler, TaskResult
from .tag_translation import TagTranslator

logger = structlog.get_logger()

__all__ = [
    "DEFAULT_TAG_TARGET",
    "GenreCanonService",
    "GenreCanonicalizeHandler",
    "GenreCounts",
    "genre_display_name",
    "tag_target",
]

DEFAULT_TAG_TARGET = Language.ZH_CN
_BATCH = 500
_LLM_BATCH = 40
_FIRST_ROUND = 0.8
_SECOND_ROUND = 0.7


def tag_target(hot: HotSettings) -> Language:
    """标签的目标语言: 设置里标签字段的语言, 没设按简体中文."""
    return hot.scraping.field_language.get(MetadataField.TAGS) or DEFAULT_TAG_TARGET


async def genre_display_name(repo: Repository, target: Language, code: str) -> str:
    """类别 ``code`` 在目标语言的当前显示名 (手动译名 > 界面改名 > 内置改写 > 原名)."""
    service = GenreCanonService(repo, target, [], record_unknown=False)
    return (await service.canonicalizer()).display_name(code)


@dataclass
class GenreCounts:
    """一次收敛里按影片与标签关联数累计的数字."""

    mapped: int = 0
    attr_dropped: int = 0
    kept: int = 0


@dataclass
class GenreOutcome:
    tags: list[str]
    failed: bool = False
    """有标签需要翻译却没有拿到译文."""


@dataclass
class _Context:
    mappings: dict[str, MappingRef] = field(default_factory=dict)
    rows: dict[str, GenreMapping] = field(default_factory=dict)


class GenreCanonService:
    """一次运行 (一次刮削或一次补救任务) 内的管线; 判定结果按标签名缓存."""

    def __init__(
        self,
        repo: Repository,
        target: Language,
        rule_sets: Sequence[NfoTagRules],
        *,
        translator: Translator | None = None,
        record_unknown: bool = True,
        use_cache: bool = True,
        overrides: Mapping[str, tuple[str | None, str | None]] | None = None,
    ) -> None:
        self._repo = repo
        self._overrides = overrides
        """给定时取代库里的显示名覆盖 (改名前拿新值试判用)."""
        self._target = target
        self._rule_sets = list(rule_sets)
        self._translator = translator
        self._record = record_unknown
        self._use_cache = use_cache
        self._ctx = _Context()
        self._canon: GenreCanonicalizer | None = None
        self._decisions: dict[str, Decision] = {}
        self._final: dict[str, str | None] = {}
        self.failed: set[str] = set()
        self.recorded = 0

    def clean(self, tags: Sequence[str], number: str | None = None) -> list[str]:
        """第 1 步: 生成型标签丢弃, 拼坏的 ``X·4P`` 拆开."""
        return clean_imported_tags(tags, self._rule_sets, number)

    async def canonicalizer(self) -> GenreCanonicalizer:
        if self._canon is None:
            manual = await self._manual_names()
            overrides = self._overrides if self._overrides is not None else await self._repo.list_genre_name_overrides()
            self._canon = GenreCanonicalizer(
                self._target, mappings=self._ctx.mappings, overrides=overrides, manual_names=manual
            )
        return self._canon

    async def _manual_names(self) -> dict[str, str]:
        """用户在译名表手定的类别译名 (按类别日文名查, 只取手动行): 类别代码 → 译名."""
        genres = load_genres()
        rows = await self._repo.get_tag_translations([match_key(g.ja) for g in genres], self._target)
        return {g.code: row.translated for g in genres if (row := rows.get(match_key(g.ja))) is not None and row.manual}

    def forget(self, names: Iterable[str]) -> None:
        """名字的映射被改写后丢掉缓存, 下次 ``resolve`` 重新判定."""
        for name in names:
            self._decisions.pop(name, None)
            self._final.pop(name, None)
            key = genre_key(name)
            self._ctx.mappings.pop(key, None)
            self._ctx.rows.pop(key, None)

    async def resolve(self, names: Iterable[str]) -> None:
        """判定这些 (已清洗的) 标签名: 取库里的映射、过映射表、翻译剩下的, 并记下未知标签."""
        canon = await self.canonicalizer()
        todo = [name for name in dict.fromkeys(names) if name not in self._decisions]
        if not todo:
            return
        keys = [genre_key(name) for name in todo]
        for key, row in (await self._repo.get_genre_mappings(keys)).items():
            self._ctx.rows[key] = row
            self._ctx.mappings[key] = MappingRef(row.action, row.code, row.keep_name, row.origin)
        unknown: list[str] = []
        for name in todo:
            decision = canon.decide(name)
            self._decisions[name] = decision
            if decision.outcome is Outcome.UNKNOWN:
                unknown.append(name)
        if unknown and self._record:
            self.recorded += await self._repo.add_genre_reviews(unknown)
        for name in todo:
            self._final[name] = await self._finalize(name, self._decisions[name])

    async def decision(self, name: str) -> Decision:
        """单个名字的判定 (含库里的映射行); 不翻译、不记待判."""
        await self.resolve([name])
        return self._decisions[name]

    async def _finalize(self, name: str, decision: Decision) -> str | None:
        if decision.name is None:
            return None
        if not decision.translate or self._translator is None:
            return decision.name
        try:
            outcome = await TagTranslator(self._repo, self._translator).translate(
                [decision.name], self._target, use_cache=self._use_cache
            )
        except Exception as e:
            logger.warning("genre tag translation failed, keeping original", tag=name, error=str(e))
            self.failed.add(name)
            return decision.name
        if outcome.failed:
            self.failed.add(name)
        return outcome.tags[0] if outcome.tags else decision.name

    def pending_judge(self, names: Iterable[str]) -> list[str]:
        """还没有人或大模型判过的名字: 没有映射的, 或只有「刚记下」的待判行 (来源为规则)."""
        out: list[str] = []
        for name in dict.fromkeys(names):
            decision = self._decisions.get(name)
            if decision is None:
                continue
            if decision.outcome is Outcome.UNKNOWN:
                out.append(name)
            elif decision.outcome is Outcome.REVIEW:
                row = self._ctx.rows.get(genre_key(name))
                if row is not None and row.origin is GenreMappingOrigin.RULE:
                    out.append(name)
        return out

    def apply(self, cleaned: Sequence[str], counts: GenreCounts | None = None) -> list[str]:
        """已清洗且已 ``resolve`` 的标签 → 最终标签 (去重保序); 把变化记进 ``counts``."""
        out: dict[str, None] = {}
        for tag in cleaned:
            decision = self._decisions[tag]
            final = self._final[tag]
            if counts is not None:
                if final is None:
                    counts.attr_dropped += 1
                elif final != tag and decision.outcome is Outcome.MAPPED:
                    counts.mapped += 1
                elif final != tag and decision.outcome is Outcome.KEPT:
                    counts.kept += 1
            if final is not None:
                out.setdefault(final)
        return list(out)

    def review_names(self, cleaned_names: Iterable[str]) -> set[str]:
        return {
            name
            for name in cleaned_names
            if (d := self._decisions.get(name)) is not None and d.outcome in (Outcome.REVIEW, Outcome.UNKNOWN)
        }

    async def canonicalize(self, tags: Sequence[str], number: str | None = None) -> GenreOutcome:
        """整条管线: 一部片的原始标签 → 最终标签."""
        cleaned = self.clean(tags, number)
        before = len(self.failed)
        await self.resolve(cleaned)
        return GenreOutcome(tags=self.apply(cleaned), failed=len(self.failed) > before)


class GenreCanonicalizeHandler(TaskHandler[GenreCanonicalizePayload, GenreCanonicalizeResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        translator: Translator | None = None,
        judge: GenreJudge | None = None,
    ) -> None:
        super().__init__(payload_t=GenreCanonicalizePayload, result_t=GenreCanonicalizeResult)
        self._repo = repo
        self._hot = hot
        self._translator = translator
        self._judge = judge

    async def handle(self, payload: GenreCanonicalizePayload) -> TaskResult[GenreCanonicalizeResult]:
        result = GenreCanonicalizeResult(dry_run=payload.dry_run)
        target = tag_target(self._hot)
        rule_sets: list[NfoTagRules] = [self._hot.nfo.tags, NfoConfig().tags]
        service = GenreCanonService(
            self._repo,
            target,
            rule_sets,
            translator=None if payload.dry_run else self._translator,
            record_unknown=not payload.dry_run,
        )
        if not payload.dry_run:
            result.seeded = await self._repo.seed_genre_mappings(load_seed())

        await self.report_progress(0, 3, "读取影片标签")
        films = await self._scope(payload)
        cleaned = {film.metadata_id: service.clean(film.tags, film.number) for film in films}
        counts_by_name = Counter(name for tags in cleaned.values() for name in set(tags))
        await service.resolve(counts_by_name)

        if not payload.dry_run and payload.use_llm and self._judge is not None:
            await self.report_progress(1, 3, "大模型判定未知标签")
            decided = await self._judge_pending(service, counts_by_name)
            result.llm_decided = decided

        await self.report_progress(2, 3, "收敛标签")
        before = {name for film in films for name in film.tags}
        after: set[str] = set()
        counts = GenreCounts()
        for start in range(0, len(films), _BATCH):
            batch = films[start : start + _BATCH]
            changes: list[MetadataFacetChange] = []
            for film in batch:
                kept_raw = set(cleaned[film.metadata_id])
                counts.attr_dropped += sum(1 for tag in film.tags if tag not in kept_raw)  # 生成型标签
                final = service.apply(cleaned[film.metadata_id], counts)
                after.update(final)
                if final != film.tags:
                    changes.append(MetadataFacetChange(metadata_id=film.metadata_id, before=final, after=film.tags))
            if payload.dry_run:
                result.films_changed += len(changes)
            else:
                result.films_changed += len(await self._repo.set_film_tags(changes))
        result.tags_before = len(before)
        result.tags_after = len(after)
        result.mapped, result.attr_dropped, result.kept = counts.mapped, counts.attr_dropped, counts.kept
        result.pending_review = len(service.review_names(counts_by_name))
        result.translation_failed = len(service.failed)
        logger.info("genre canonicalize done", **result.model_dump(exclude={"type"}))
        await self.report_progress(3, 3, "完成")
        return TaskResult(success=True, result=result)

    async def _scope(self, payload: GenreCanonicalizePayload) -> list[TagFilmRaw]:
        if payload.tags is not None:
            keys = {k for tag in payload.tags for k in (match_key(tag), genre_key(tag))}
            films = await self._repo.list_tag_films_by_keys(keys)
            return sorted(films, key=lambda f: f.metadata_id)
        films: list[TagFilmRaw] = []
        after = 0
        while page := await self._repo.list_film_tags(after, 2000):
            films.extend(film for film in page if film.tags)
            after = page[-1].metadata_id
        return films

    async def _judge_pending(self, service: GenreCanonService, counts: Counter[str]) -> int:
        """未知标签交给大模型: 第一轮把握不低于 0.8 的直接生效, 其余带证据再判一轮, 不低于 0.7 生效, 否则留待审."""
        assert self._judge is not None
        pending = service.pending_judge(counts)
        if not pending:
            return 0
        decided = 0
        for start in range(0, len(pending), _LLM_BATCH):
            names = pending[start : start + _LLM_BATCH]
            verdicts = await self._judge.judge([JudgeItem(n, counts[n]) for n in names], with_evidence=False)
            if verdicts is None:
                continue
            applied, rest = await self._write_verdicts(verdicts, _FIRST_ROUND, names)
            decided += applied
            if not rest:
                continue
            evidence = await self._repo.genre_evidence(rest)
            items = [
                JudgeItem(n, counts[n], evidence[n].originals, evidence[n].sample_films, evidence[n].co_tags)
                for n in rest
            ]
            second = await self._judge.judge(items, with_evidence=True)
            if second is None:
                continue
            applied, _ = await self._write_verdicts(second, _SECOND_ROUND, rest, final=True)
            decided += applied
        service.forget(pending)
        await service.resolve(pending)
        return decided

    async def _write_verdicts(
        self, verdicts: Sequence[GenreVerdict], threshold: float, asked: Sequence[str], *, final: bool = False
    ) -> tuple[int, list[str]]:
        """把达到门槛的判定写成映射行; 返回 (生效数, 还要再判的名字). ``final`` 时没达标的写成带理由的待审行."""
        applied = 0
        answered: set[str] = set()
        rest: list[str] = []
        for verdict in verdicts:
            answered.add(verdict.tag)
            effective = verdict.action is not GenreMappingAction.REVIEW and verdict.confidence >= threshold
            if effective:
                await self._repo.set_genre_mapping(
                    verdict.tag,
                    verdict.action,
                    GenreMappingOrigin.LLM,
                    code=verdict.code if verdict.action is GenreMappingAction.MAP else None,
                    keep_name=verdict.tag if verdict.action is GenreMappingAction.KEEP else None,
                    confidence=verdict.confidence,
                    reason=verdict.reason,
                )
                applied += 1
            elif final:
                await self._repo.set_genre_mapping(
                    verdict.tag,
                    GenreMappingAction.REVIEW,
                    GenreMappingOrigin.LLM,
                    code=verdict.code if verdict.action is GenreMappingAction.MAP else None,
                    confidence=verdict.confidence,
                    reason=verdict.reason or "把握不足",
                )
            else:
                rest.append(verdict.tag)
        if not final:
            rest.extend(name for name in asked if name not in answered)
        return applied, rest
