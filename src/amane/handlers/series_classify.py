"""系列清单作品分类: 把清单里的分割版、合集、重发与各种版本标出来, 默认从系列页与缺片统计里隐藏. (fork)

规则在 ``crawlers/series_kinds.py`` (确定性), 拿不准的作品问大模型 (``llm/series_kind.py``). 只写清单表的种类相关列, 不动影片、不动媒体库文件.

- 每次分类整个清单重新跑一遍规则 (原片、基础番号在不在清单里是判定依据, 新作品会改变旧作品的结果), 规则定下的直接写入, 规则不再成立的退回正片;
- 大模型只问「规则拿不准、且还没有当前规则版本的大模型答复」的作品; 把握度达到 0.8 (本模块固定, 不随调查重的门槛变) 才采用非正片的答复,
  不够的按正片显示, 理由留着; 没配大模型或请求失败时拿不准的一律按正片, 下次分类再问;
- (fork) 规则没有结论 (没判定也没疑例) 时保留大模型的合集判定, 不看版本 (说的是作品自身, 补日文标题把版本归零后仍成立; 没有疑例就没有可重问的),
  规则明确排除合集的除外; 有疑例时仍按版本: 版本旧的重问;
- (fork) ``use_llm=False`` 时规则撤回了原来的非正片判定、改成疑例的, 先退回正片, 下次分类再问大模型;
- (fork) 合集识别认定是合集 / 重新剪辑的番号记「合集」/「重发」, 来源 ``compilation``, 优先于规则与大模型、不问大模型;
  结论撤掉后按规则重判; 盖掉大模型的回答时另存原答案, 撤掉时疑例仍在、规则版本没变就恢复原答案, 不重问;
- 人工改过的 (``manual``) 不覆盖. ``dry_run`` 只算不写 (也不问大模型, 只数出要问的部数).
"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import structlog

from .. import task_issues  # (fork)
from ..compilation.numbers import number_key  # (fork)
from ..crawlers.series import SeriesLookupError  # (fork)
from ..crawlers.series_facts import WorkFact, WorkKey, dmm_page_runtime
from ..crawlers.series_kinds import (
    BEST_CATEGORY_IDS,
    LONG_CATEGORY_IDS,
    LONG_RUNTIME_MINS,
    RULE_VERSION,
    KindEntry,
    SeriesKindCase,
    classify_kinds,
)
from ..db.models import SeriesCatalogWork, SeriesKindSource, SeriesWorkKind
from ..db.repos import WorkKindUpdate, WorkTraitsUpdate
from ..enum_text import enum_text  # (fork)
from ..llm.series_kind import KindQuestion, KindRuling, SeriesKindJudge, batch_questions

if TYPE_CHECKING:
    from ..crawlers.series import SeriesCatalogSource
    from ..db.repos import SeriesKindHint
    from ..db.repository import Repository
    from ..sources import SourcesStore

logger = structlog.get_logger()

__all__ = ["ClassifyReport", "SeriesKindClassifier"]


@dataclass
class ClassifyReport:
    catalogs: int = 0
    works: int = 0
    kinds: Counter[str] = field(default_factory=Counter)
    """分类后各种类的作品数 (含人工分类的与大模型此前判定的)."""
    rule: int = 0
    """规则定下的非正片数."""
    asked: int = 0
    """送给大模型的作品数 (dry_run 时是将要送的部数)."""
    adopted: int = 0
    """大模型答复被采用的非正片数."""
    low_confidence: int = 0
    """大模型判了非正片但把握度不够、按正片显示的部数."""
    unavailable: int = 0
    """规则拿不准、却没问到大模型 (没配、请求失败、答漏) 而按正片显示的部数."""
    undecided: int = 0
    """大模型明确答拿不准、暂按正片显示的部数."""
    changed: int = 0
    """种类或原片有变化的作品数."""
    traits_fetched: int = 0
    """本次从 r18dev 取到片长与分类的作品数."""
    warnings: list[str] = field(default_factory=list)
    """(fork) 官方资料库没查成而跳过的清单."""

    def add(self, other: ClassifyReport) -> None:
        self.catalogs += other.catalogs
        self.works += other.works
        self.kinds.update(other.kinds)
        self.rule += other.rule
        self.undecided += other.undecided
        self.asked += other.asked
        self.adopted += other.adopted
        self.low_confidence += other.low_confidence
        self.unavailable += other.unavailable
        self.changed += other.changed
        self.traits_fetched += other.traits_fetched
        self.warnings.extend(other.warnings)


@dataclass
class _Pending:
    row: SeriesCatalogWork
    case: SeriesKindCase
    question: KindQuestion


def _labels(entry: KindEntry) -> tuple[str, ...]:
    out: list[str] = []
    if BEST_CATEGORY_IDS.intersection(entry.category_ids):
        out.append("ベスト・総集編分类")
    if LONG_CATEGORY_IDS.intersection(entry.category_ids) or (entry.runtime_mins or 0) >= LONG_RUNTIME_MINS:
        out.append("4 小时以上")
    return tuple(out)


def _same(row: SeriesCatalogWork, update: WorkKindUpdate) -> bool:
    return (row.kind, row.kind_source, row.kind_reason, row.kind_of, row.kind_version, row.llm_answer) == (
        update.kind,
        update.source,
        update.reason,
        update.of,
        update.version,
        update.llm_answer,
    )


def _moved(row: SeriesCatalogWork, update: WorkKindUpdate) -> bool:
    """种类或原片变了 (只是来源、理由或版本号更新不算变化)."""
    return (row.kind, row.kind_of) != (update.kind, update.of)


def _llm_answer(row: SeriesCatalogWork) -> dict[str, Any]:
    """(fork) 大模型原答案的留底 (``SeriesCatalogWork.llm_answer``)."""
    return {
        "kind": row.kind.value,
        "kind_of": row.kind_of,
        "kind_reason": row.kind_reason,
        "kind_version": row.kind_version,
    }


class SeriesKindClassifier:
    def __init__(
        self,
        repo: Repository,
        judge: SeriesKindJudge | None = None,
        min_confidence: Callable[[], float] = lambda: 0.8,
        sources: SourcesStore | None = None,  # (fork, Q534)
    ) -> None:
        self._repo = repo
        self._sources = sources
        self._judge = judge
        self._min_confidence = min_confidence

    async def classify(
        self,
        catalog_ids: Sequence[int],
        source: SeriesCatalogSource | None,
        *,
        dry_run: bool = False,
        use_llm: bool = True,
    ) -> ClassifyReport:
        report = ClassifyReport()
        updates: list[WorkKindUpdate] = []
        pending: list[_Pending] = []
        hints = await self._repo.compilation_series_kinds()  # (fork)
        for catalog_id in catalog_ids:
            catalog = await self._repo.get_series_catalog(catalog_id)
            if catalog is None:
                continue
            report.catalogs += 1
            rows = await self._repo.list_series_catalog_works(catalog_id)
            try:
                await self._fill_traits(rows, source, report, dry_run=dry_run)
                await self._fill_facts(rows, source, dry_run=dry_run)
            except SeriesLookupError as e:  # (fork) 缺资料下的结论会盖掉原来的, 这个清单这次不判
                report.warnings.append(f"清单 {catalog.name}: {e}")
                continue
            self._plan(catalog.name, rows, report, updates, pending, use_llm=use_llm, hints=hints)
        if use_llm:
            await self._ask(pending, report, updates, dry_run=dry_run)
        # (fork) use_llm=False (规则登记的自动重跑): 规则判不出的作品原样不动 (不写「待大模型判定」, 免得盖掉以前大模型的判定)
        if not dry_run:
            await self._repo.apply_series_work_kinds(updates)
        return report

    async def _fill_traits(
        self,
        rows: list[SeriesCatalogWork],
        source: SeriesCatalogSource | None,
        report: ClassifyReport,
        *,
        dry_run: bool,
    ) -> None:
        """还没取过片长与分类的作品去 r18dev 取 (``rows`` 就地更新, 非 dry_run 时落库); 没配 r18dev 就只按标题规则."""
        # 没有片长的每次分类都再取 (本地镜像的批量查询, 很便宜): 镜像第一次没有、后来补上的作品不会永远没有片长,
        # 否则片长缺失会让分割版只能交大模型.
        todo = [row for row in rows if row.content_id and (not row.traits_checked or row.runtime_mins is None)]
        if not todo or source is None:
            return
        found = await source.work_traits([row.content_id for row in todo if row.content_id])
        if found is None:
            return
        saved: list[WorkTraitsUpdate] = []
        for row in todo:
            traits = found.get(row.content_id or "")
            if traits is None:
                if row.traits_checked:
                    continue  # 已取过、这次镜像仍没有: 不动已有的片长与分类, 也不重写
                row.runtime_mins, row.category_ids = None, []
            else:
                row.runtime_mins = traits.runtime_mins if traits.runtime_mins is not None else row.runtime_mins
                row.category_ids = list(traits.category_ids)
                report.traits_fetched += 1
            row.traits_checked = True
            if row.id is not None:
                saved.append(WorkTraitsUpdate(row.id, row.runtime_mins, row.category_ids))
        if not dry_run:
            await self._repo.save_series_work_traits(saved)

    async def _fill_facts(
        self, rows: list[SeriesCatalogWork], source: SeriesCatalogSource | None, *, dry_run: bool
    ) -> None:
        """(fork) 按作品编号从官方资料库更新清单资料 (``crawlers/series_facts.py``): 片长首选同一商品编号的 DMM 页, 其次官方资料库, 发售日与演员只补空的,
        另记实体发售日 (以这次算出的为准, 算不出就清掉: 它只是镜像原始行的推导值, 没有手工填写; 镜像里认不出这部作品时不动).
        ``rows`` 就地更新, 判种类用的就是新值."""
        if source is None:
            return
        by_id = {row.id: row for row in rows if row.id is not None}
        keys = [WorkKey(i, row.content_id, row.number, row.release) for i, row in by_id.items()]
        found = {fact.work_id: fact for fact in await source.work_facts(keys)}
        changed: list[WorkFact] = []
        unlisted: list[WorkTraitsUpdate] = []  # 镜像里认不出、只有 DMM 页片长的作品
        for work_id, row in by_id.items():
            fact = found.get(work_id)
            page_mins = await self._page_runtime(row)
            if fact is None:
                if page_mins and page_mins != row.runtime_mins:
                    row.runtime_mins = page_mins
                    unlisted.append(WorkTraitsUpdate(work_id, page_mins, row.category_ids))
                continue
            if page_mins:
                fact = replace(fact, runtime_mins=page_mins)
            new = (
                row.release or fact.release,
                fact.official_release,
                row.actors or fact.actors,
                fact.runtime_mins or row.runtime_mins,
            )
            if new != (row.release, row.official_release, row.actors, row.runtime_mins):
                row.release, row.official_release, row.actors, row.runtime_mins = new
                changed.append(fact)
        if not dry_run:
            await self._repo.save_series_work_facts(changed)
            await self._repo.save_series_work_traits(unlisted)

    async def _page_runtime(self, row: SeriesCatalogWork) -> int | None:
        """(fork, Q534, A-08) 片长首选 DMM: 来源库里同一商品编号的 DMM 页片长. 官方资料库同一商品编号的配信行可能与 DMM 页不一样.
        没有这样的页返回 ``None``, 照官方资料库的."""
        cid = row.content_id
        if self._sources is None or not cid:
            return None
        pages = await self._sources.movie_detail_payloads(subject_key=row.number.upper(), site_key="dmm")
        return dmm_page_runtime(cid, pages or [])

    def _plan(
        self,
        series_name: str,
        rows: list[SeriesCatalogWork],
        report: ClassifyReport,
        updates: list[WorkKindUpdate],
        pending: list[_Pending],
        *,
        use_llm: bool,
        hints: Mapping[str, SeriesKindHint],
    ) -> None:
        entries = [
            KindEntry(
                r.number,
                r.content_id,
                r.title,
                r.release,
                r.runtime_mins,
                tuple(r.category_ids or ()),
                tuple(r.actors or ()),
            )
            for r in rows
        ]
        by_number = {e.number: e for e in entries}
        outcome = classify_kinds(entries, series_name)
        for row in rows:
            report.works += 1
            if row.id is None:
                continue
            if row.kind_source is SeriesKindSource.MANUAL:
                report.kinds[row.kind.value] += 1
                continue
            # (fork) 合集识别认定的. 版本不套: 比对键去掉了分隔符, 租赁版 ``T-28523`` 会撞上卖断版 ``T28-523``
            verdict = outcome.verdicts.get(row.number)
            edition = row.kind is SeriesWorkKind.EDITION or (
                verdict is not None and verdict.kind is SeriesWorkKind.EDITION
            )
            if not edition and (hint := hints.get(number_key(row.number))) is not None:
                answer = _llm_answer(row) if row.kind_source is SeriesKindSource.LLM else row.llm_answer
                target = WorkKindUpdate(
                    row.id, hint.kind, SeriesKindSource.COMPILATION, hint.reason, hint.of, RULE_VERSION, answer
                )
                report.kinds[target.kind.value] += 1
                if not _same(row, target):
                    updates.append(target)
                    report.changed += _moved(row, target)
                continue
            case = outcome.cases.get(row.number)
            # 大模型的回答只对它回答的那个疑例有效: 规则改判后疑例不在了 (比如对方被认成租赁版), 旧回答作废.
            kept_llm = case is not None and row.kind_source is SeriesKindSource.LLM and row.kind_version == RULE_VERSION
            if verdict is not None:
                report.rule += 1
                target = WorkKindUpdate(
                    row.id, verdict.kind, SeriesKindSource.RULE, verdict.reason, verdict.of, RULE_VERSION
                )
            elif kept_llm:
                report.kinds[row.kind.value] += 1
                continue
            elif (
                row.kind_source is SeriesKindSource.COMPILATION
                and (saved := row.llm_answer) is not None
                and (
                    saved["kind_version"] == RULE_VERSION
                    if case is not None
                    # 没有疑例就没有可重问的: 合集判定照下面的保留规则, 不看版本
                    else saved["kind"] == SeriesWorkKind.COMPILATION.value and row.number not in outcome.not_compilation
                )
            ):  # (fork) 合集结论撤掉了: 恢复被它盖掉的大模型回答
                target = WorkKindUpdate(
                    row.id,
                    SeriesWorkKind(saved["kind"]),
                    SeriesKindSource.LLM,
                    saved["kind_reason"],
                    saved["kind_of"],
                    saved["kind_version"],
                )
            elif (
                case is None
                and row.kind_source is SeriesKindSource.LLM
                and row.kind is SeriesWorkKind.COMPILATION
                and row.number not in outcome.not_compilation
            ):  # (fork)
                report.kinds[row.kind.value] += 1
                continue
            elif (
                case is not None
                and not use_llm
                and row.kind_source in (SeriesKindSource.RULE, SeriesKindSource.COMPILATION)
                and row.kind is not SeriesWorkKind.ORIGINAL
            ):  # (fork) 原来的规则 / 合集识别判定已撤回; 这次不问大模型也不能留着
                target = WorkKindUpdate(
                    row.id, SeriesWorkKind.ORIGINAL, SeriesKindSource.RULE, f"待大模型判定 ({case.why})", None, 0
                )
            elif case is not None:
                entry = by_number[row.number]
                origin = by_number.get(case.origin) if case.origin else None
                origin_row = next((r for r in rows if r.number == case.origin), None) if case.origin else None
                question = KindQuestion(
                    number=row.number,
                    title=row.title or "",
                    series=series_name,
                    why=case.why,
                    release=row.release,
                    runtime_mins=row.runtime_mins,
                    labels=_labels(entry),
                    origin=case.origin,
                    origin_title=origin.title if origin else None,
                    origin_release=origin.release if origin else None,
                    origin_runtime_mins=origin.runtime_mins if origin else None,
                    actors=tuple(row.actors or ()),
                    origin_actors=tuple(origin_row.actors or ()) if origin_row else (),
                )
                pending.append(_Pending(row, case, question))
                continue
            else:
                target = WorkKindUpdate(row.id, SeriesWorkKind.ORIGINAL, None, None, None, RULE_VERSION)
            report.kinds[target.kind.value] += 1
            if not _same(row, target):
                updates.append(target)
                report.changed += _moved(row, target)

    async def _ask(
        self, pending: list[_Pending], report: ClassifyReport, updates: list[WorkKindUpdate], *, dry_run: bool
    ) -> None:
        by_question = {id(p.question): p for p in pending}
        rulings: dict[int, KindRuling] = {}
        if self._judge is not None and dry_run:
            report.asked = len(pending)
        elif self._judge is not None:
            for batch in batch_questions([p.question for p in pending]):
                report.asked += len(batch)
                answer = await self._judge.judge(batch)
                if answer is None:
                    task_issues.warn("请模型判定系列类型", f"{len(batch)} 部作品", "模型没有给出可用的答复")  # (fork)
                    continue
                by_number = {q.number: q for q in batch}
                for ruling in answer:
                    question = by_number.get(ruling.number)
                    if question is not None:
                        rulings[id(question)] = ruling
        threshold = self._min_confidence()
        for key, item in by_question.items():
            row = item.row
            assert row.id is not None
            ruling = rulings.get(key)
            if ruling is None:
                if not (dry_run and self._judge is not None):  # 预演不问大模型, 要问的部数记在 asked
                    report.unavailable += 1
                report.kinds[SeriesWorkKind.ORIGINAL.value] += 1
                target = WorkKindUpdate(
                    row.id, SeriesWorkKind.ORIGINAL, SeriesKindSource.RULE, f"待大模型判定 ({item.case.why})", None, 0
                )
            elif ruling.kind is None:  # 大模型明确说拿不准: 先按正片显示, 留着理由, 规则版本 0 = 下次分类再问
                report.undecided += 1
                report.kinds[SeriesWorkKind.ORIGINAL.value] += 1
                target = WorkKindUpdate(
                    row.id,
                    SeriesWorkKind.ORIGINAL,
                    SeriesKindSource.RULE,
                    f"大模型拿不准, 暂按正片: {ruling.reason or '(没写理由)'}",
                    None,
                    0,
                )
            elif ruling.kind is not SeriesWorkKind.ORIGINAL and ruling.confidence >= threshold:
                report.adopted += 1
                report.kinds[ruling.kind.value] += 1
                target = WorkKindUpdate(
                    row.id,
                    ruling.kind,
                    SeriesKindSource.LLM,
                    f"大模型 (把握 {ruling.confidence:.2f}): {ruling.reason}",
                    ruling.original,
                    RULE_VERSION,
                )
            else:
                low = ruling.kind is not SeriesWorkKind.ORIGINAL
                report.low_confidence += 1 if low else 0
                report.kinds[SeriesWorkKind.ORIGINAL.value] += 1
                note = (
                    f"大模型判{enum_text(ruling.kind)}但把握 {ruling.confidence:.2f} 低于 {threshold:.2f}, 按正片"
                    if low
                    else f"大模型判正片 (把握 {ruling.confidence:.2f})"
                )
                target = WorkKindUpdate(
                    row.id,
                    SeriesWorkKind.ORIGINAL,
                    SeriesKindSource.LLM,
                    f"{note}: {ruling.reason}",
                    None,
                    RULE_VERSION,
                )
            if not _same(row, target):
                updates.append(target)
                report.changed += _moved(row, target)
