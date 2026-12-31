"""标签收敛到 JavLibrary 类别表: 唯一的一条管线与补救任务 ``GENRE_CANONICALIZE``.

管线 (``GenreCanonService``) 对一部片的原始标签依次: 丢生成型标签 (``parsing/generated_tags.py``) →
按映射换成类别显示名 / 丢属性类 / 换成表外分类的规范名 (``parsing/genre_canon.py``) →
剩下的 (未映射、待判、规范名含假名) 才交给 ``TagTranslator`` → 去重保序. 刮削与旧 NFO 审核路径经
``ScrapeHandler._translate_tags`` 调用 ``canonicalize``, 补救任务按批调用同一组方法.

补救任务只改库, 不建 NFO 同步任务, 不写任何 NFO: 未整理片在存储上的旧 NFO 不改写, 新 NFO 由整理时按库内数据写出.
待判的标签不挡流程: 判定前按原名保留为独立分类, 同时列在审核页; 用户改判后用 ``tags`` 载荷按标签重算生效.
"""

import asyncio
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from .. import failures  # (fork)
from ..config import DB_FILENAME, HotSettings, NfoConfig
from ..db.facet_rules import resolve_name
from ..db.models import FacetKind, GenreMapping, TaskType
from ..db.repo_types import FacetChange, FacetRename, GenreReviewDraft, MetadataFacetChange, TagFilmRaw
from ..db.repository import Repository
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ..enums import GenreMappingAction, GenreMappingOrigin, Language, MetadataField
from ..llm.genre_judge import GenreJudge, GenreVerdict, JudgeItem
from ..llm.protocol import Translator
from ..parsing.generated_tags import (
    NfoTagRules,
    clean_imported_tags,
    is_generated_tag,
    is_maker_tag,
    split_glued_tag,
)
from ..parsing.genre_canon import (
    LEARNED_MAPPING_REASON,
    Decision,
    GenreCanonicalizer,
    GenreKind,
    HitSource,
    MappingRef,
    Outcome,
    genre_key,
    learned_genre,
    learned_kind,
    load_seed,
)
from ..utils.name_key import match_key
from .hot_source import HotSource
from .models import GenreCanonicalizePayload, GenreCanonicalizeResult, ScrapePayload
from .nfo_follow import follow_nfo  # (fork)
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
_BACKUP_SUBDIR = "genre-canonicalize"
_BACKUP_KEEP = 5
"""真跑前的备份放 ``backups/genre-canonicalize/``, (fork) 保留规则见 ``db/backup_retention``."""
_LLM_BATCH = 40
_FIRST_ROUND = 0.8
_SECOND_ROUND = 0.7
MAX_JUDGE_NAME = 40
_JL_CODE = re.compile(r"^[0-9A-Za-z]{1,12}$")


def tag_target(hot: HotSettings) -> Language:
    """标签的目标语言: 设置里标签字段的语言, 没设按简体中文."""
    return hot.scraping.field_language.get(MetadataField.TAGS) or DEFAULT_TAG_TARGET


async def genre_display_name(repo: Repository, target: Language, code: str) -> str:
    """类别 ``code`` 在目标语言的当前显示名 (界面改名 > 内置改写 > 原名)."""
    service = GenreCanonService(repo, target, [], record_unknown=False)
    return (await service.canonicalizer()).display_name(code)


@dataclass
class GenreCounts:
    """一次收敛里按影片与标签关联数累计的数字."""

    mapped: int = 0
    attr_dropped: int = 0
    kept: int = 0
    split: int = 0
    blocked: int = 0

    def add(self, other: GenreCounts) -> None:
        """(fork) 把一部片的计数并进来."""
        self.mapped += other.mapped
        self.attr_dropped += other.attr_dropped
        self.kept += other.kept
        self.split += other.split
        self.blocked += other.blocked


@dataclass
class GenreOutcome:
    tags: list[str]
    failed: bool = False
    """有标签需要翻译却没有拿到译文."""


@dataclass
class _Context:
    mappings: dict[str, MappingRef] = field(default_factory=dict)
    rows: dict[str, GenreMapping] = field(default_factory=dict)


@dataclass
class _Resolved:
    decision: Decision
    text: str
    """翻译后的文本 (没有翻译就是原名); 待审行记的是它."""
    final: str | None
    """最终落库的名字 (过了治理规则); ``None`` 表示丢弃."""
    parts: tuple[str, ...] = ()
    """复合名拆开后各部分的最终名字 (``GenreCanonicalizer.compound_parts``); 非空时 ``final`` 不用, 落库的是这几个."""


class GenreCanonService:
    """一次运行 (一次刮削或一次补救任务) 内的管线; 判定结果按标签名缓存.

    对每个 (已清洗的) 标签: 按映射判定 → 需要翻译的 (未映射、待判、含假名的规范名) 收齐后一次批量翻译 →
    译文回过一次判定 (译文已被映射 / 判成属性 / 表外分类的照办) → 最终名字过治理规则 (屏蔽的不写) →
    仍未判定的译文记成待审行 (原文挂在 ``raw_names``).
    """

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
        lookup_only: bool = False,
        persist_translations: bool = True,
    ) -> None:
        self._repo = repo
        self._persist_translations = persist_translations
        """假则新译出的标签只在本次运行里用, 不写译名表 (离线重算)."""
        self._lookup_only = lookup_only
        """没有翻译器时仍查译名表 (表里有的照用, 没有的保留原名); 不问翻译器、不写表. 用于按刮削口径复算已有标签."""
        self._overrides = overrides
        """给定时取代库里的显示名覆盖 (改名前拿新值试判用)."""
        self._target = target
        self._rule_sets = list(rule_sets)
        self._translator = translator
        self._record = record_unknown
        self._use_cache = use_cache
        self._ctx = _Context()
        self._canon: GenreCanonicalizer | None = None
        self._resolved: dict[str, _Resolved] = {}
        self.failed: set[str] = set()
        self.recorded = 0

    def clean(
        self,
        tags: Sequence[str],
        number: str | None = None,
        makers: Sequence[str | None] = (),
        raw_names: Mapping[str, Sequence[str]] | None = None,
    ) -> list[str]:
        """第 1 步: 生成型标签丢弃, 拼坏的 ``X·4P`` 拆开; 给了这部片的片商 / 发行商 (``makers``) 时, 与它们同名的标签也丢
        (站点把厂牌写进分类, 不是影片类型, 见 ``is_maker_tag``). ``raw_names`` 是标签翻译前的原文 (库里存的是译文, 厂牌名要按原文比)."""
        cleaned = clean_imported_tags(tags, self._rule_sets, number)
        if not makers or not any(makers):
            return cleaned
        raws = raw_names or {}
        return [tag for tag in cleaned if not is_maker_tag(tag, makers, raw_names=raws.get(genre_key(tag), ()))]

    async def canonicalizer(self) -> GenreCanonicalizer:
        if self._canon is None:
            overrides = self._overrides if self._overrides is not None else await self._repo.list_genre_name_overrides()
            self._canon = GenreCanonicalizer(self._target, mappings=self._ctx.mappings, overrides=overrides)
            for row in await self._repo.list_learned_genres():
                try:
                    kind = GenreKind(row.kind)
                except ValueError:
                    logger.warning("learned genre has invalid kind, skipped", code=row.code, kind=row.kind)
                    continue
                self._canon.add_learned(learned_genre(row.code, row.name, kind))
            await self._add_manual_aliases(self._canon)
        return self._canon

    async def learn(self, pairs: Iterable[tuple[str, str]], number: str | None = None) -> int:
        """作品页上的 JavLibrary 类别 (代码, 名字) 进类别表的视图, 须在 ``resolve`` 之前调.

        名字已判成映射 / 属性 / 保留 (含 VR 写法) 的不动 (人工、大模型、种子优先). 其余: 代码在内置表里, 名字只当该
        代码的别名; 代码不在表里, 登记成「学到的类别」(默认内容类, 写法与内置属性类相同才算属性类). 两种都写一条
        来源为规则的映射行 (覆盖同名的待审行), 之后这个名字直接判成该类别, 不送大模型也不进待审. 不记库的服务
        (``record_unknown=False``) 只在本次运行里认. 写库失败只记 warning, 本次照常按类别判. 返回新登记的个数.
        """
        canon = await self.canonicalizer()
        todo = [(code.strip(), name.strip()) for code, name in pairs]
        todo = [(c, n) for c, n in todo if _JL_CODE.match(c) and n and len(n) <= MAX_JUDGE_NAME]
        if not todo:
            return 0
        await self._load_rows(n for _, n in todo)
        fresh: list[tuple[str, str, str]] = []
        for code, name in todo:
            if canon.decide(name).outcome in (Outcome.MAPPED, Outcome.ATTR, Outcome.KEPT, Outcome.PLAIN):
                continue
            genre = learned_genre(code, name, learned_kind(name))
            is_new = canon.add_learned(genre)
            if is_new:
                fresh.append((code, name, str(genre.kind)))
            else:
                canon.add_alias(name, code)
            self._ctx.mappings[genre_key(name)] = MappingRef(
                GenreMappingAction.MAP, code, None, GenreMappingOrigin.RULE, LEARNED_MAPPING_REASON
            )
            if self._record and not is_new:
                try:
                    with failures.watch("learned_mapping", "学到的类别映射没存"):
                        await self._repo.set_learned_genre_mapping(name, code)
                except Exception as e:
                    logger.warning("learned genre mapping not saved", code=code, error=str(e))
        if fresh and self._record:
            try:
                with failures.watch("learned_genres", "学到的类别没存进类别表"):
                    return await self._repo.add_learned_genres(fresh, number or "")
            except Exception as e:
                logger.warning("learned genres not saved", codes=[c for c, _, _ in fresh], error=str(e))
        return 0

    def hit_counts(self, names: Iterable[str]) -> dict[str, int]:
        """已 ``resolve`` 的名字按判定命中来源计数 (按去重后的名字); 未判定的 (未知 / 待判) 记在 ``pending``."""
        counts = dict.fromkeys((*(s.value for s in HitSource), "pending", "plain"), 0)
        for name in dict.fromkeys(names):
            resolved = self._resolved.get(name)
            if resolved is None:
                continue
            source = resolved.decision.source
            if resolved.parts:
                counts["table"] += 1  # 拆成了已映射的规范标签: 算类别表命中, 不算待判
            elif source is not None:
                counts[source.value] += 1
            elif resolved.decision.outcome in (Outcome.UNKNOWN, Outcome.REVIEW):
                counts["pending"] += 1
            elif resolved.decision.outcome is Outcome.PLAIN:
                counts["plain"] += 1
        return counts

    async def _add_manual_aliases(self, canon: GenreCanonicalizer) -> None:
        """(fork) 类别表 / 种子对原文有结论的标签, 归类与译名以类别表为准, 译名表里手改的译名不再盖过它.
        手改的写法只当该类别的别名认: 库里已经改成手改译名的标签, 再收敛时换回类别名."""
        rule = GenreCanonicalizer(self._target)
        for row in await self._repo.list_manual_tag_translations(self._target):
            decision = rule.decide(row.source)
            canon.add_synonym(row.translated, decision)

    def forget(self, names: Iterable[str]) -> None:
        """名字的映射被改写后丢掉缓存, 下次 ``resolve`` 重新判定."""
        for name in names:
            resolved = self._resolved.pop(name, None)
            for text in (name, resolved.text if resolved is not None else name):
                key = genre_key(text)
                self._ctx.mappings.pop(key, None)
                self._ctx.rows.pop(key, None)

    async def _load_rows(self, names: Iterable[str]) -> None:
        keys = [key for key in dict.fromkeys(genre_key(name) for name in names) if key not in self._ctx.rows]
        for key, row in (await self._repo.get_genre_mappings(keys)).items():
            self._ctx.rows[key] = row
            self._ctx.mappings[key] = MappingRef(row.action, row.code, row.keep_name, row.origin, row.reason)

    async def codes(self, names: Iterable[str]) -> dict[str, str | None]:
        """标签 → 映射到的类别代码 (属性类、表外分类、待判与未知为 ``None``). 只查映射, 不翻译、不记未知标签."""
        todo = list(dict.fromkeys(names))
        await self._load_rows(todo)
        canon = await self.canonicalizer()
        out: dict[str, str | None] = {}
        for name in todo:
            decision = canon.decide(name)
            out[name] = decision.code if decision.outcome is Outcome.MAPPED else None
        return out

    async def resolve(self, names: Iterable[str]) -> None:
        """判定这些 (已清洗的) 标签名: 取库里的映射、过映射表、批量翻译剩下的、译文回判、过治理规则, 并记下未知标签."""
        canon = await self.canonicalizer()
        todo = [name for name in dict.fromkeys(names) if name not in self._resolved]
        if not todo:
            return
        await self._load_rows(todo)
        decided = {name: canon.decide(name) for name in todo}
        split = self._compound_splits(canon, decided)

        translations = await self._translate(
            {d.name for name, d in decided.items() if name not in split and d.translate and d.name}
        )
        texts: dict[str, str] = {}
        for name, decision in decided.items():
            if name in split:
                texts[name] = name
                continue
            translated = translations.get(decision.name) if decision.translate and decision.name else None
            if decision.translate and decision.name and self._translator is not None and translated is None:
                self.failed.add(name)
            texts[name] = translated or (decision.name or name)
        await self._remember_learned_translations(decided, texts)
        # 译文回过一次判定: 译文已有映射 (或表外分类) 的照办; 命中属性的不采用, 记待审.
        attr_hits: dict[str, str] = {}
        await self._load_rows(text for name, text in texts.items() if text != name)
        for name, decision in list(decided.items()):
            text = texts[name]
            if name not in split and text != name and decision.outcome in (Outcome.UNKNOWN, Outcome.REVIEW):
                again = canon.decide(text)
                if again.outcome in (Outcome.MAPPED, Outcome.KEPT):
                    decided[name] = again
                    texts[name] = again.name or text
                elif again.outcome is Outcome.ATTR:
                    # 机翻的译文碰巧是属性词: 不据此丢标签, 片上保留原名, 留给人判 (不为属性词写任何行).
                    attr_hits[name] = text
                    texts[name] = name

        finals: dict[str, str | None] = {}
        for name, decision in decided.items():
            if name in split or decision.outcome is Outcome.ATTR:
                finals[name] = None
            elif decision.outcome is Outcome.KEPT and decision.translate:
                finals[name] = texts[name]
            elif decision.outcome in (Outcome.MAPPED, Outcome.KEPT, Outcome.PLAIN):
                finals[name] = decision.name
            else:
                finals[name] = texts[name]
        rules = (
            await self._repo.load_rules_for_names(
                {FacetKind.TAG: [f for f in (*finals.values(), *(p for ps in split.values() for p in ps)) if f]}
            )
        ).get(FacetKind.TAG, {})
        for name, decision in decided.items():
            final = finals[name]
            parts = tuple(dict.fromkeys(r for p in split.get(name, ()) if (r := resolve_name(p, rules)) is not None))
            self._resolved[name] = _Resolved(
                decision, texts[name], resolve_name(final, rules) if final is not None else None, parts
            )
        if self._record:
            if split:
                # 拆成规范标签的复合名不再是待判项: 之前记下的占位行 (含译文写法) 一并清掉
                await self._repo.delete_review_placeholders([*split, *(texts[n] for n in split if texts[n] != n)])
            self.recorded += await self._repo.add_genre_reviews(self._drafts(todo, attr_hits))

    def _compound_splits(self, canon: GenreCanonicalizer, decided: Mapping[str, Decision]) -> dict[str, list[str]]:
        """没有任何映射的复合名 (未知, 或只有刚记下的待判占位) 各部分都已是规范标签时拆开: 名字 → 各部分的规范名.

        人工留下的待判行 (用户明确要保留成一个) 不拆."""
        out: dict[str, list[str]] = {}
        for name, decision in decided.items():
            if decision.outcome not in (Outcome.UNKNOWN, Outcome.REVIEW):
                continue
            ref = self._ctx.mappings.get(genre_key(name))
            if ref is not None and ref.origin is GenreMappingOrigin.MANUAL:
                continue
            parts = canon.compound_parts(name)
            if parts is not None:
                out[name] = [d.name for d in parts if d.name]
        return out

    async def _remember_learned_translations(self, decided: Mapping[str, Decision], texts: Mapping[str, str]) -> None:
        """日 / 英目标下学到的类别翻成目标语言写法后, 把译文也记成该类别的映射 (下次收敛不再当未知标签进待审)."""
        for name, decision in decided.items():
            text = texts[name]
            if decision.source is not HitSource.LEARNED or decision.code is None or text == name:
                continue
            if decision.outcome is not Outcome.KEPT or not decision.translate:
                continue
            self._ctx.mappings[genre_key(text)] = MappingRef(
                GenreMappingAction.MAP, decision.code, None, GenreMappingOrigin.RULE, LEARNED_MAPPING_REASON
            )
            if self._record:
                try:
                    with failures.watch("learned_translation", "学到的类别译文映射没存"):
                        await self._repo.set_learned_genre_mapping(text, decision.code)
                except Exception as e:
                    logger.warning("learned genre translation mapping not saved", code=decision.code, error=str(e))

    def _drafts(self, names: Sequence[str], attr_hits: Mapping[str, str]) -> list[GenreReviewDraft]:
        """要记成待审行的名字: 译后仍未判定的 (记译文, 原文挂在后面), 或已是待审行但译文与原文不同 (只补原文)."""
        drafts: list[GenreReviewDraft] = []
        for name in names:
            resolved = self._resolved[name]
            outcome = resolved.decision.outcome
            if resolved.parts:
                continue  # 复合名已拆成规范标签, 不记待判
            if outcome is Outcome.UNKNOWN or (outcome is Outcome.REVIEW and resolved.text != name):
                suggested = resolved.decision.code
                reason = "复合类别名的一部分, 建议类别仅供参考" if suggested else ""
                if name in attr_hits:
                    reason = f"译文「{attr_hits[name]}」命中属性"
                drafts.append(GenreReviewDraft(resolved.text, name, suggested, reason))
        return drafts

    async def _translate(self, names: set[str]) -> dict[str, str | None]:
        """需要翻译的名字收齐后一次批量翻译 (查表优先, 剩下的并发问翻译器); 没有翻译器时为空 (``lookup_only`` 时只查表)."""
        if not names or (self._translator is None and not self._lookup_only):
            return {}
        try:
            return await TagTranslator(
                self._repo, self._translator, persist=self._persist_translations
            ).translate_names(sorted(names), self._target, use_cache=self._use_cache)
        except Exception as e:
            logger.warning("genre tag translation failed, keeping original", error=str(e))
            return dict.fromkeys(names)

    async def decision(self, name: str) -> Decision:
        """单个名字的判定 (含库里的映射行); 不翻译、不记待判."""
        await self.resolve([name])
        return self._resolved[name].decision

    async def decisions(self, names: Sequence[str]) -> dict[str, Decision]:
        """一批名字的判定 (一次 ``resolve``); 不翻译、不记待判."""
        await self.resolve(names)
        return {name: self._resolved[name].decision for name in names}

    def pending_judge(self, names: Mapping[str, int]) -> dict[str, int]:
        """还没有人或大模型判过的 (译后) 名字 → 影片数: 没有映射的, 或只有「刚记下」的待判行 (来源为规则)."""
        out: dict[str, int] = {}
        for name, count in names.items():
            resolved = self._resolved.get(name)
            if resolved is None or resolved.parts:
                continue
            outcome = resolved.decision.outcome
            if outcome is Outcome.REVIEW:
                row = self._ctx.rows.get(genre_key(resolved.text)) or self._ctx.rows.get(genre_key(name))
                if row is None or row.origin is not GenreMappingOrigin.RULE:
                    continue
            elif outcome is not Outcome.UNKNOWN:
                continue
            out[resolved.text] = out.get(resolved.text, 0) + count
        return out

    def apply(self, cleaned: Sequence[str], counts: GenreCounts | None = None) -> list[str]:
        """已清洗且已 ``resolve`` 的标签 → 最终标签 (去重保序); 把变化记进 ``counts``."""
        out: dict[str, None] = {}
        for tag in cleaned:
            resolved = self._resolved[tag]
            if resolved.parts:
                if counts is not None:
                    counts.split += 1
                for part in resolved.parts:
                    out.setdefault(part)
                continue
            final = resolved.final
            if counts is not None:
                if final is None and resolved.decision.outcome is Outcome.ATTR:
                    counts.attr_dropped += 1
                elif final is None:
                    counts.blocked += 1  # 被治理规则屏蔽
                elif final != tag and resolved.decision.outcome is Outcome.MAPPED:
                    counts.mapped += 1
                elif final != tag and resolved.decision.outcome is Outcome.KEPT:
                    counts.kept += 1
            if final is not None:
                out.setdefault(final)
        return list(out)

    def tag_renames(self, tags: Sequence[str], cleaned: Collection[str], number: str = "") -> list[FacetRename]:
        """(fork) 已 ``resolve`` 后, 这部片的每个标签换成了什么 (NFO 同步用; ``new`` 为空是删掉).

        清洗步骤丢掉的生成型标签不算: NFO 里同样字面的元素可能是按模板生成的. 因与厂牌同名丢掉的不是按模板生成的, 算删掉.
        """
        out: list[FacetRename] = []
        for tag in tags:
            if tag in cleaned:
                targets = self.apply([tag])
            elif (parts := split_glued_tag(tag)) is not None:
                targets = self.apply([p for p in parts if p in self._resolved])
            elif not is_generated_tag(tag, self._rule_sets, number):
                targets = []
            else:
                continue
            if targets != [tag]:
                new = targets[0] if targets else ""
                out.append(FacetRename(kind=FacetKind.TAG, old=tag, new=new, extra=targets[1:]))
        return out

    def review_names(self, cleaned_names: Iterable[str]) -> set[str]:
        """仍待判定的 (译后) 名字."""
        return {
            r.text
            for name in cleaned_names
            if (r := self._resolved.get(name)) is not None
            and not r.parts
            and r.decision.outcome in (Outcome.REVIEW, Outcome.UNKNOWN)
        }

    def texts(self, names: Iterable[str]) -> dict[str, str]:
        """原名 → 译后名字 (已 ``resolve`` 的)."""
        return {name: r.text for name in names if (r := self._resolved.get(name)) is not None}

    async def canonicalize(
        self,
        tags: Sequence[str],
        number: str | None = None,
        genre_codes: Sequence[tuple[str, str]] = (),
        makers: Sequence[str | None] = (),
    ) -> GenreOutcome:
        """整条管线: 一部片的原始标签 → 最终标签. ``genre_codes`` 是 JavLibrary 作品页的 (类别代码, 名字)."""
        if genre_codes:
            await self.learn(genre_codes, number)
        cleaned = self.clean(tags, number, makers)
        before = len(self.failed)
        await self.resolve(cleaned)
        logger.info("genre canonicalize hits", number=number, **self.hit_counts(cleaned))
        return GenreOutcome(tags=self.apply(cleaned), failed=len(self.failed) > before)


def group_tag_renames(
    per_film: Mapping[int, Sequence[FacetRename]],
) -> list[tuple[list[FacetRename], set[int]]]:
    """(fork) 按影片的标签改动并成几份 NFO 同步: 各片一致的旧名合成一份; 同一旧名在不同片上去向不同的单独成份,
    免得一部片的改法套到另一部上."""
    targets: dict[str, dict[tuple[str, tuple[str, ...]], tuple[FacetRename, set[int]]]] = {}
    for metadata_id, renames in per_film.items():
        for rename in renames:
            by_new = targets.setdefault(rename.old, {})
            by_new.setdefault((rename.new, tuple(rename.extra)), (rename, set()))[1].add(metadata_id)
    shared: list[FacetRename] = []
    shared_ids: set[int] = set()
    out: list[tuple[list[FacetRename], set[int]]] = []
    for by_new in targets.values():
        if len(by_new) == 1:
            rename, ids = next(iter(by_new.values()))
            shared.append(rename)
            shared_ids |= ids
        else:
            out.extend(([rename], ids) for rename, ids in by_new.values())
    if shared:
        out.insert(0, (shared, shared_ids))
    return out


class GenreCanonicalizeHandler(TaskHandler[GenreCanonicalizePayload, GenreCanonicalizeResult]):
    """``GENRE_CANONICALIZE``: 设置、翻译器与判定器每次任务开始时经 ``HotSource`` / ``judge_factory`` 重取, 改设置立即生效."""

    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        translator: Translator | None = None,
        judge: GenreJudge | None = None,
        hot_source: HotSource | None = None,
        judge_factory: Callable[[HotSettings], GenreJudge | None] | None = None,
        state_dir: Path | None = None,
    ) -> None:
        super().__init__(payload_t=GenreCanonicalizePayload, result_t=GenreCanonicalizeResult)
        self._repo = repo
        self._hot = hot
        self._translator = translator
        self._judge = judge
        self._hot_source = hot_source
        self._judge_factory = judge_factory
        self._state_dir = state_dir

    async def handle(self, payload: GenreCanonicalizePayload) -> TaskResult[GenreCanonicalizeResult]:
        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        translator = self._hot_source.translator() if self._hot_source is not None else self._translator
        # 与刮削同口径: 开了标签翻译才翻译; 预览不联网.
        if MetadataField.TAGS not in hot.llm.translate_fields or payload.dry_run:
            translator = None
        judge = self._judge_factory(hot) if self._judge_factory is not None else self._judge
        try:
            return await self._run(payload, hot, translator, judge)
        finally:
            if self._judge_factory is not None and judge is not None:
                await judge.aclose()

    async def _run(
        self,
        payload: GenreCanonicalizePayload,
        hot: HotSettings,
        translator: Translator | None,
        judge: GenreJudge | None,
    ) -> TaskResult[GenreCanonicalizeResult]:
        result = GenreCanonicalizeResult(dry_run=payload.dry_run)
        if not payload.dry_run and payload.tags is None:
            # 全库真跑 (与 confirm_all 同口径) 才做整库备份; 按标签的小范围重算不备份.
            # 备份先于任何写入 (含种子灌入): 备份不成功一行也不动. 没有数据目录 (精简构造) 时跳过.
            backup = await self._backup()
            if backup is False:
                reason = "数据库备份失败, 库里没有任何改动"
                return TaskResult(success=False, result=result, error=reason)
            result.backup = str(backup) if backup is not None else None
        target = tag_target(hot)
        rule_sets: list[NfoTagRules] = [hot.nfo.tags, NfoConfig().tags]
        service = GenreCanonService(
            self._repo,
            target,
            rule_sets,
            translator=translator,
            record_unknown=not payload.dry_run,
        )
        if not payload.dry_run:
            result.seeded = await self._repo.seed_genre_mappings(load_seed())

        await self.report_progress(0, 3, "读取影片标签")
        # (fork) 用户锁住标签的片由 ``set_film_tags`` 跳过 (A-18); 程序加的锁只挡刮削覆盖.
        films = await self._scope(payload)
        for film in films:
            await service.learn(film.genre_codes, film.number)
        raw_names = {genre_key(row.source_name): row.raw_names for row in await self._repo.list_genre_mappings()}
        cleaned = {film.metadata_id: service.clean(film.tags, film.number, film.makers, raw_names) for film in films}
        counts_by_name = Counter(name for tags in cleaned.values() for name in set(tags))
        await service.resolve(counts_by_name)
        hits_before = service.hit_counts(counts_by_name)

        if not payload.dry_run and payload.use_llm and judge is not None:
            await self.report_progress(1, 3, "大模型判定未知标签")
            result.llm_decided = await self._judge_pending(service, counts_by_name, judge)

        await self.report_progress(2, 3, "收敛标签")
        source = TaskType.GENRE_CANONICALIZE.value
        locked: set[int] = set()  # (fork) 因锁跳过的片
        if not payload.dry_run:  # (fork) 这一步按现值整个重算, 上次挡下的作废
            await self._repo.clear_locked_skips(FacetKind.TAG, source, [film.metadata_id for film in films])
        before = {name for film in films for name in film.tags}
        after: set[str] = set()
        counts = GenreCounts()
        emptied: list[int] = []
        renamed: dict[int, list[FacetRename]] = {}  # (fork) 影片 → 这次各标签换成了什么
        for start in range(0, len(films), _BATCH):
            batch = films[start : start + _BATCH]
            changes: list[MetadataFacetChange] = []
            for film in batch:
                kept_raw = set(cleaned[film.metadata_id])
                film_counts = GenreCounts()  # (fork) 一部一算, 不写的片不计入
                for tag in film.tags:
                    if tag in kept_raw:
                        continue
                    # 生成型标签丢弃; 拼坏的 X·4P 是拆开, 不算丢弃.
                    if split_glued_tag(tag) is not None:
                        film_counts.split += 1
                    else:
                        film_counts.attr_dropped += 1
                final = service.apply(cleaned[film.metadata_id], film_counts)
                renamed[film.metadata_id] = service.tag_renames(film.tags, kept_raw, film.number)  # (fork)
                if not final:
                    # (fork) 一个不剩 (全是属性词或被治理规则屏蔽): 库里的标签不改成空, 交离线刮削按字段链换站
                    # (``aggregate/tag_fallback.py``); 这里只有库里的标签, 拿不到别的站的快照.
                    emptied.append(film.metadata_id)
                    after.update(film.tags)
                    continue
                counts.add(film_counts)
                after.update(final)
                if final != film.tags:
                    changes.append(MetadataFacetChange(metadata_id=film.metadata_id, before=final, after=film.tags))
            if payload.dry_run:
                held = await self._repo.user_locked_films(FacetKind.TAG, [c.metadata_id for c in changes])
                locked.update(held)
                result.films_changed += len(changes) - len(held)
            else:
                applied = await self._repo.set_film_tags(changes, source=source, skipped=locked)
                result.films_changed += len(applied)
                await self._follow_nfo(applied, renamed, payload, hot)  # (fork) 逐批跟: 中途取消时改过的不漏
        result.locked_skipped = len(locked)
        result.tags_before = len(before)
        result.tags_after = len(after)
        result.mapped, result.attr_dropped, result.kept = counts.mapped, counts.attr_dropped, counts.kept
        result.split = counts.split
        result.blocked = counts.blocked
        result.pending_review = len(service.review_names(counts_by_name))
        # 命中计数按大模型判定后再算一次 (同一口径: 清洗后去重的原名), 各项之和 = 总数.
        hits_after = service.hit_counts(counts_by_name)
        result.hit_table, result.hit_seed = hits_after["table"], hits_after["seed"]
        result.hit_manual, result.hit_learned = hits_after["manual"], hits_after["learned"]
        result.hit_llm = hits_before["llm"]
        result.new_llm = hits_after["llm"] - hits_before["llm"]
        result.pending = hits_after["pending"]
        result.plain = hits_after["plain"]
        total = len(counts_by_name)
        result.miss_rate = round(((result.new_llm or 0) + (result.pending or 0)) / total, 4) if total else 0.0
        result.translation_failed = len(service.failed)
        result.rescrape_queued = await self._queue_rescrapes(emptied, dry_run=payload.dry_run)  # (fork)
        logger.info("genre canonicalize done", **result.model_dump(exclude={"type"}))
        await self.report_progress(3, 3, "完成")
        return TaskResult(success=True, result=result)

    async def _follow_nfo(
        self,
        applied: Sequence[MetadataFacetChange],
        renamed: Mapping[int, Sequence[FacetRename]],
        payload: GenreCanonicalizePayload,
        hot: HotSettings,
    ) -> None:
        """(fork) 改了标签的影片的 NFO 按 ``nfo_follow`` 的口径跟上."""
        for renames, ids in group_tag_renames({c.metadata_id: renamed.get(c.metadata_id, ()) for c in applied}):
            changes = [c for c in applied if c.metadata_id in ids]
            await follow_nfo(
                self._repo,
                FacetChange(renames=renames, changes=changes),
                sync_nfo=payload.sync_nfo,
                enabled=hot.facet_dedup.sync_nfo,
            )

    async def _queue_rescrapes(self, metadata_ids: Sequence[int], *, dry_run: bool) -> int:
        """(fork) 收敛后一个不剩的片排离线刮削 (``offline=True``: 来源库快照、不请求、不调模型; 不整理), 由刮削按字段链换站.
        dry_run 只计数."""
        if dry_run or not metadata_ids:
            return len(metadata_ids)
        payloads: list[ScrapePayload] = []
        for metadata_id in metadata_ids:
            meta = await self._repo.get_metadata(metadata_id)
            if meta is None:
                continue
            payloads.append(
                ScrapePayload(
                    number=meta.number,
                    content_type=meta.content_type,
                    variant=meta.variant or "",
                    offline=True,
                    no_organize=True,
                )
            )
        tasks = await self._repo.create_tasks(TaskType.SCRAPE, payloads) if payloads else []
        logger.info("genre canonicalize left films without tags, queued offline rescrape", queued=len(tasks))
        return len(tasks)

    async def _backup(self) -> Path | bool | None:
        """做数据库在线备份. 没有数据目录时跳过返回 ``None``; 做了返回路径; 失败返回 ``False``."""
        if self._state_dir is None:
            return None
        try:
            path = await asyncio.to_thread(
                backup_sqlite_database,
                self._state_dir / DB_FILENAME,
                dest_dir=self._state_dir / BACKUP_DIRNAME / _BACKUP_SUBDIR,
                keep=_BACKUP_KEEP,
                label="genre-canonicalize",
            )
        except Exception:
            logger.error("genre canonicalize backup failed", exc_info=True)
            return False
        return path if path is not None else False

    async def _scope(self, payload: GenreCanonicalizePayload) -> list[TagFilmRaw]:
        if payload.tags is not None:
            names = await self._with_raw_names(payload.tags)
            keys = {k for tag in names for k in (match_key(tag), genre_key(tag))}
            films = await self._repo.list_tag_films_by_keys(keys)
            return sorted(films, key=lambda f: f.metadata_id)
        films: list[TagFilmRaw] = []
        after = 0
        while page := await self._repo.list_film_tags(after, 2000):
            films.extend(film for film in page if film.tags)
            after = page[-1].metadata_id
        return films

    async def _with_raw_names(self, tags: Sequence[str]) -> set[str]:
        """待审行记的是翻译后的名字, 影片上可能还留着原文: 指定的标签连同它的原文 (或它译成的名字) 一并找影片."""
        names = set(tags)
        keys = {genre_key(tag) for tag in tags}
        for row in await self._repo.list_genre_mappings():
            raws = list(row.raw_names)
            if genre_key(row.source_name) in keys or any(genre_key(raw) in keys for raw in raws):
                names.add(row.source_name)
                names.update(raws)
        return names

    async def _judge_pending(self, service: GenreCanonService, counts: Counter[str], judge: GenreJudge) -> int:
        """未知标签交给大模型: 第一轮把握不低于 0.8 的直接生效, 其余带证据再判一轮, 不低于 0.7 生效, 否则留待审.

        问的是译后的名字 (库里落的就是它); 判定写成以它为键的映射行.
        """
        pending_counts = service.pending_judge(counts)
        # 过长的名字不送大模型 (提示词里的标签只当数据, 长文本多半是异常内容).
        pending = [name for name in pending_counts if len(name) <= MAX_JUDGE_NAME]
        if not pending:
            return 0
        decided = 0
        for start in range(0, len(pending), _LLM_BATCH):
            names = pending[start : start + _LLM_BATCH]
            verdicts = await judge.judge([JudgeItem(n, pending_counts[n]) for n in names], with_evidence=False)
            if verdicts is None:
                continue
            applied, rest = await self._write_verdicts(verdicts, _FIRST_ROUND, names)
            decided += applied
            if not rest:
                continue
            evidence = await self._repo.genre_evidence(rest)
            items = [
                JudgeItem(n, pending_counts[n], evidence[n].originals, evidence[n].sample_films, evidence[n].co_tags)
                for n in rest
            ]
            second = await judge.judge(items, with_evidence=True)
            if second is None:
                continue
            applied, _ = await self._write_verdicts(second, _SECOND_ROUND, rest, final=True)
            decided += applied
        affected = [name for name, text in service.texts(counts).items() if text in set(pending)]
        service.forget(affected)
        await service.resolve(affected)
        return decided

    async def _write_verdicts(
        self, verdicts: Sequence[GenreVerdict], threshold: float, asked: Sequence[str], *, final: bool = False
    ) -> tuple[int, list[str]]:
        """把达到门槛的判定写成映射行; 返回 (生效数, 还要再判的名字). ``final`` 时没达标的写成带理由的待审行.

        大模型给出的「属性丢弃」一律只进待审 (丢标签不可逆地改了影片, 要人点头); 手动行已存在而没写进去的不计数.
        """
        applied = 0
        answered: set[str] = set()
        rest: list[str] = []
        for verdict in verdicts:
            answered.add(verdict.tag)
            if verdict.action is GenreMappingAction.ATTR:
                await self._repo.set_genre_mapping(
                    verdict.tag,
                    GenreMappingAction.REVIEW,
                    GenreMappingOrigin.LLM,
                    confidence=verdict.confidence,
                    reason=f"大模型建议当属性丢弃: {verdict.reason}".strip(),
                )
                continue
            effective = verdict.action is not GenreMappingAction.REVIEW and verdict.confidence >= threshold
            if effective:
                written = await self._repo.set_genre_mapping(
                    verdict.tag,
                    verdict.action,
                    GenreMappingOrigin.LLM,
                    code=verdict.code if verdict.action is GenreMappingAction.MAP else None,
                    keep_name=verdict.tag if verdict.action is GenreMappingAction.KEEP else None,
                    confidence=verdict.confidence,
                    reason=verdict.reason,
                )
                applied += 1 if written else 0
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
