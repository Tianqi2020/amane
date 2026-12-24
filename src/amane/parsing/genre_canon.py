"""标签收敛到 JavLibrary 类别表: 类别表与内置别名种子的载入, 以及单个标签的判定 (纯函数, 不碰库).

类别表 ``data/javlibrary_genres.json`` 的 ``kind`` 为 ``attr`` 的是属性类 (媒体、单体作品、R-18 等), 不算分类.
内置别名种子 ``data/genre_seed.json`` 只放 DMM / javdb / MDCx 通用的标签写法. 判定优先级与整条管线见
``handlers/genre_canon.py``; 这里只回答「这个标签按已知映射该怎么处理」.
"""

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from importlib.resources import files

from ..enums import GenreMappingAction, GenreMappingOrigin, Language
from ..utils.glyphs import SHINJITAI_FOLD, to_target_glyphs
from ..utils.language import has_kana, is_chinese_target
from ..utils.name_key import match_key
from .file_info import is_protected_vr_spelling
from .generated_tags import is_generated_tag

__all__ = [
    "LEARNED_MAPPING_REASON",
    "Decision",
    "Genre",
    "GenreCanonicalizer",
    "GenreKind",
    "HitSource",
    "MappingRef",
    "Outcome",
    "SeedMapping",
    "genre_key",
    "learned_genre",
    "learned_kind",
    "load_genres",
    "load_seed",
    "only_attribute_tags",
]


_NAME_PARTS = re.compile(r"[、・･·／/]")
"""复合类别名的分隔符: 顿号、中点 (全半角), 以及斜线 (全半角, Q107)."""


class GenreKind(StrEnum):
    CONTENT = "content"
    ATTR = "attr"


LEARNED_MAPPING_REASON = "JavLibrary 作品页代码"
"""作品页类别代码写下的映射行的理由 (按类别表名字比对算 table 命中)."""


class HitSource(StrEnum):
    """一次判定命中的来源 (统计用)."""

    TABLE = "table"
    """类别表名字比对 (含学到的别名并入表内代码)."""
    SEED = "seed"
    MANUAL = "manual"
    LLM = "llm"
    LEARNED = "learned"
    """从 JavLibrary 作品页学到的隐藏类别."""


class Outcome(StrEnum):
    MAPPED = "mapped"
    ATTR = "attr"
    KEPT = "kept"
    REVIEW = "review"
    """已知但待人工判定: 判定前按原名保留."""
    UNKNOWN = "unknown"
    """没有任何映射: 按原名保留并记一条待判映射."""
    PLAIN = "plain"
    """VR 写法等靠写法识别的标签: 原样保留, 不记待判."""


@dataclass(frozen=True, slots=True)
class Genre:
    code: str
    ja: str
    zh: str
    """JavLibrary 的简中名 (机翻, 不用来显示)."""
    zh_tw: str
    en: str
    group: str
    kind: GenreKind
    zh_cn_name: str
    """内置的简中显示名: 有改写取改写, 否则同 ``zh``."""
    zh_tw_name: str


@dataclass(frozen=True, slots=True)
class SeedMapping:
    alias: str
    action: GenreMappingAction
    code: str | None
    keep_name: str | None
    confidence: float
    reason: str


@dataclass(frozen=True, slots=True)
class MappingRef:
    """已知映射 (库里的一行或内置种子)."""

    action: GenreMappingAction
    code: str | None = None
    keep_name: str | None = None
    origin: GenreMappingOrigin = GenreMappingOrigin.SEED
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Decision:
    outcome: Outcome
    name: str | None
    """落库的名字; 属性类为 ``None``. 待判与未知类是原名, 仍要过翻译器 (``translate``)."""
    code: str | None = None
    """映射到的类别; 未知 / 待判时是建议的类别 (复合类别名拆出的部分命中, 不自动映射)."""
    translate: bool = False
    source: HitSource | None = None
    """命中的来源; 未知 / 待判为 ``None``."""


@lru_cache(maxsize=1)
def _builtin_attr_keys() -> frozenset[str]:
    """内置表里属性类的名字与种子里判属性的别名 (比对键, 先 NFKC): 学到的类别只有写法与它们相同才算属性."""
    keys: set[str] = set()
    for genre in load_genres():
        if genre.kind is GenreKind.ATTR:
            for name in (genre.ja, genre.zh, genre.zh_tw, genre.en, genre.zh_cn_name, genre.zh_tw_name):
                keys.add(genre_key(unicodedata.normalize("NFKC", name)))
    keys.update(
        genre_key(unicodedata.normalize("NFKC", row.alias))
        for row in load_seed()
        if row.action is GenreMappingAction.ATTR
    )
    return frozenset(keys)


def learned_kind(name: str) -> GenreKind:
    """学到的类别默认内容类; 只有写法 (NFKC 后的比对键) 与内置表里的属性类名字 / 属性别名相同才算属性类."""
    return (
        GenreKind.ATTR if genre_key(unicodedata.normalize("NFKC", name)) in _builtin_attr_keys() else GenreKind.CONTENT
    )


def only_attribute_tags(tags: Iterable[str], number: str | None = None) -> bool:
    """(fork) 一个来源的标签全是属性类 (``learned_kind``) 或生成型 (``generated_tags.is_generated_tag``): 收敛后一个分类都不剩.
    聚合取标签时跳过这样的来源 (``engine._resolve_scalars``). 只看内置类别表与种子, 库里的映射行不在这里; 空列表为否."""
    names = [name for name in tags if name and name.strip()]
    return bool(names) and all(
        learned_kind(name) is GenreKind.ATTR or is_generated_tag(name, number=number) for name in names
    )


def learned_genre(code: str, name: str, kind: GenreKind) -> Genre:
    """学到的类别 → 同一结构的类别: 简中显示名用作品页给的名字, 繁中按字形转换; 日 / 英没有 (留空, 显示时回退原标签交翻译)."""
    return Genre(
        code=code,
        ja="",
        zh=name,
        zh_tw=name,
        en="",
        group="learned",
        kind=kind,
        zh_cn_name=name,
        zh_tw_name=to_target_glyphs(name, Language.ZH_TW),
    )


def genre_key(name: str) -> str:
    """映射表的比对键: 日文新字体先折成简体, 再取名字比对键."""
    return match_key(name.translate(SHINJITAI_FOLD))


@lru_cache(maxsize=1)
def load_genres() -> tuple[Genre, ...]:
    raw: list[dict[str, str]] = json.loads(files("amane.data").joinpath("javlibrary_genres.json").read_bytes())
    return tuple(
        Genre(
            code=row["code"],
            ja=row["ja"],
            zh=row["zh"],
            zh_tw=row["zh_tw"],
            en=row["en"],
            group=row["group"],
            kind=GenreKind(row["kind"]),
            zh_cn_name=row["zh_cn_name"],
            zh_tw_name=row["zh_tw_name"],
        )
        for row in raw
    )


@lru_cache(maxsize=1)
def load_seed() -> tuple[SeedMapping, ...]:
    raw: list[dict[str, str | float | None]] = json.loads(files("amane.data").joinpath("genre_seed.json").read_bytes())
    return tuple(
        SeedMapping(
            alias=str(row["alias"]),
            action=GenreMappingAction(str(row["action"])),
            code=str(row["code"]) if row["code"] else None,
            keep_name=str(row["keep_name"]) if row["keep_name"] else None,
            confidence=float(row["confidence"] or 0),
            reason=str(row["reason"] or ""),
        )
        for row in raw
    )


class GenreCanonicalizer:
    """按已知映射判定标签. 优先级: ``mappings`` (库里的行, 手动 > 规则 / 大模型 > 种子) > 内置种子 > 类别表名字.

    显示名优先级: ``overrides`` (界面改的显示名) > 内置改写 > JavLibrary 原名.
    """

    def __init__(
        self,
        target: Language,
        *,
        mappings: Mapping[str, MappingRef] | None = None,
        overrides: Mapping[str, tuple[str | None, str | None]] | None = None,
    ) -> None:
        self._target = target
        self._mappings = mappings if mappings is not None else {}
        self._overrides = overrides or {}
        self._genres = {genre.code: genre for genre in load_genres()}
        self._learned: set[str] = set()
        self._aliased: set[str] = set()
        """作品页给出的别名比对键 (指向表内或学到的类别)."""
        self._seed = {genre_key(row.alias): MappingRef(row.action, row.code, row.keep_name) for row in load_seed()}
        for row in load_seed():
            if row.action is GenreMappingAction.KEEP and row.keep_name:
                # 规范名本身再次出现时认得它 (重跑不把它当未知标签).
                self._seed.setdefault(genre_key(row.keep_name), MappingRef(row.action, keep_name=row.keep_name))
        self._keep_groups: dict[str, list[str]] = {}
        for row in load_seed():
            if row.action is GenreMappingAction.KEEP and row.keep_name:
                self._keep_groups.setdefault(row.keep_name, []).append(row.alias)
        self._by_name: dict[str, str] = {}
        self._parts: dict[str, str] = {}
        """复合类别名拆出的部分 → 类别: 只用来给待审行建议类别, 不自动映射."""
        self.ambiguous_parts: set[str] = set()
        """拆出的复合名部分里, 因与完整名同键或被多个类别共有而没有加入索引的比对键."""
        for genre in load_genres():
            names = [genre.ja, genre.en, genre.zh_cn_name, genre.zh_tw_name]
            names.extend(self._zh_name(genre, language) for language in (Language.ZH_CN, Language.ZH_TW))
            names.append(self.display_name(genre.code))
            for name in names:
                self._by_name.setdefault(genre_key(name), genre.code)
        self._add_name_parts()

    def add_learned(self, genre: Genre) -> bool:
        """把学到的类别并入类别表的视图: 认得它的名字与代码. 代码已在表里 (内置或已并入) 时不动, 返回 ``False``."""
        if genre.code in self._genres:
            return False
        self._genres[genre.code] = genre
        self._learned.add(genre.code)
        for name in (genre.zh_cn_name, genre.zh_tw_name, self.display_name(genre.code)):
            self._by_name.setdefault(genre_key(name), genre.code)
        return True

    def add_alias(self, name: str, code: str) -> None:
        """作品页上表内类别的写法 (类别表里没有收录的名字) 也认作该类别; 名字已有归属时不动."""
        if code in self._genres:
            key = genre_key(name)
            self._by_name.setdefault(key, code)
            if self._by_name[key] == code:
                self._aliased.add(key)

    def add_synonym(self, name: str, decision: Decision) -> None:
        """(fork) ``name`` 按与 ``decision`` (类别或种子规范名) 同样的结论认; 名字已有归属时不动."""
        if decision.outcome is Outcome.MAPPED and decision.code is not None:
            self.add_alias(name, decision.code)
        elif decision.outcome is Outcome.KEPT and decision.name:
            self._seed.setdefault(genre_key(name), MappingRef(GenreMappingAction.KEEP, keep_name=decision.name))

    def is_learned(self, code: str) -> bool:
        return code in self._learned

    def _add_name_parts(self) -> None:
        """复合类别名 (``寝取り、寝取られ`` 等) 按「、」「・」「／」(``_NAME_PARTS``) 拆出的各部分也能命中该类别.

        只拆日文名与两种中文显示名 (不拆 JavLibrary 机翻名). 命中只当建议: 判成待审并带上建议类别, 不自动映射.
        拆出的部分与某类别的完整名同键, 或被不同类别拆出同一个部分 (有歧义) 时都不加, 记进 ``ambiguous_parts``;
        只有一个字的部分太泛, 不加.
        """
        owners: dict[str, set[str]] = {}
        for genre in load_genres():
            names = [genre.ja, genre.zh_cn_name, genre.zh_tw_name]
            names.extend(self._zh_name(genre, language) for language in (Language.ZH_CN, Language.ZH_TW))
            names.append(self.display_name(genre.code))
            for name in names:
                parts = _NAME_PARTS.split(name)
                if len(parts) < 2:
                    continue
                for part in parts:
                    key = genre_key(part)
                    if len(key) >= 2:
                        owners.setdefault(key, set()).add(genre.code)
        for key, codes in owners.items():
            if key in self._by_name or len(codes) > 1:
                self.ambiguous_parts.add(key)
            else:
                self._parts[key] = next(iter(codes))

    def _zh_name(self, genre: Genre, language: Language) -> str:
        override = self._overrides.get(genre.code, (None, None))
        if language is Language.ZH_TW:
            return override[1] or genre.zh_tw_name
        return override[0] or genre.zh_cn_name

    def display_name(self, code: str) -> str:
        """类别在目标语言的显示名."""
        genre = self._genres[code]
        match self._target:
            case Language.JP:
                return genre.ja or self._zh_name(genre, Language.ZH_CN)
            case Language.EN:
                return genre.en or self._zh_name(genre, Language.ZH_CN)
            case _:
                return self._zh_name(genre, self._target)

    def known_code(self, code: str | None) -> bool:
        return code is not None and code in self._genres

    def _lookup(self, key: str) -> MappingRef | None:
        """已知映射. 优先级: 库里的人工 / 大模型 / 规则判定 > 内置种子 > 库里的种子行与刚记下的待判占位 (可能是旧版本)."""
        row = self._mappings.get(key)
        placeholder = row is not None and (
            row.origin is GenreMappingOrigin.SEED
            or (row.origin is GenreMappingOrigin.RULE and row.action is GenreMappingAction.REVIEW)
        )
        if row is not None and not placeholder:
            return row
        return self._seed.get(key) or row

    def keep_name(self, keep_name: str, tag: str) -> str:
        """表外分类的规范名按目标语言写: 简中取规范名, 繁中转字形; 日文 / 英文取组内同语言的写法, 没有就保留原名."""
        match self._target:
            case Language.ZH_CN:
                return keep_name
            case Language.ZH_TW:
                return to_target_glyphs(keep_name, Language.ZH_TW)
            case Language.JP:
                members = [keep_name, *self._keep_groups.get(keep_name, [])]
                return next((m for m in members if has_kana(m)), tag)
            case _:
                members = [keep_name, *self._keep_groups.get(keep_name, [])]
                return next((m for m in members if m.isascii() and any(c.isalpha() for c in m)), tag)

    def _ref_source(self, key: str, ref: MappingRef) -> HitSource:
        """已知映射的来源: 库里的人工行 / 大模型行, 其余 (种子、规则) 算种子."""
        row = self._mappings.get(key)
        if row is ref:
            match ref.origin:
                case GenreMappingOrigin.MANUAL:
                    return HitSource.MANUAL
                case GenreMappingOrigin.LLM:
                    return HitSource.LLM
                case GenreMappingOrigin.RULE if ref.reason == LEARNED_MAPPING_REASON:
                    return HitSource.TABLE
        return HitSource.SEED

    def compound_parts(self, tag: str) -> list[Decision] | None:
        """复合名拆开: 按「、」「・」「／」拆成至少两部分, 每一部分各自已映射到类别 (``MAPPED``) 时返回各部分的判定, 否则 ``None``.

        用于库里与种子都没有收录的复合名 (``ミニ系・小柄`` = ``ミニ系`` + ``小柄``): 各部分都是已有的规范标签就拆成多个标签,
        不当成一个新标签. 站点本来就当一个分类、已在映射 / 类别表里的复合名 (``3P・4P``、``寝取り・寝取られ・NTR``) 不走这里,
        只有部分已知 (另一部分是未知词) 的也不拆, 交人工判定. 每部分至少 2 个字符."""
        parts = [part.strip() for part in _NAME_PARTS.split(tag)]
        if len(parts) < 2 or any(len(genre_key(part)) < 2 for part in parts):
            return None
        decisions = [self.decide(part) for part in parts]
        if all(d.outcome is Outcome.MAPPED and d.name for d in decisions):
            return decisions
        return None

    def decide(self, tag: str) -> Decision:
        key = genre_key(tag)
        ref = self._lookup(key)
        if ref is not None and ref.action is GenreMappingAction.REVIEW and ref.origin is not GenreMappingOrigin.MANUAL:
            # 待审行 (规则占位或大模型待审) 挡不住作品页认出的类别: 学到的类别 / 作品页别名按类别判.
            known = self._by_name.get(key)
            if known is not None and (known in self._learned or key in self._aliased):
                ref = None
        source = self._ref_source(key, ref) if ref is not None else None
        if ref is None:
            code = self._by_name.get(key)
            if code is not None and code in self._learned and is_protected_vr_spelling(tag):
                return Decision(Outcome.PLAIN, tag)
            if code is None:
                if is_protected_vr_spelling(tag):
                    return Decision(Outcome.PLAIN, tag)
                return Decision(Outcome.UNKNOWN, tag, self._parts.get(key), translate=True)
            ref = MappingRef(GenreMappingAction.MAP, code)
            source = HitSource.LEARNED if code in self._learned else HitSource.TABLE
        match ref.action:
            case GenreMappingAction.ATTR:
                return Decision(Outcome.ATTR, None, source=source)
            case GenreMappingAction.MAP:
                if ref.code is None or ref.code not in self._genres:
                    return Decision(Outcome.UNKNOWN, tag, translate=True)
                if self._genres[ref.code].kind is GenreKind.ATTR:
                    return Decision(Outcome.ATTR, None, ref.code, source=source)
                if ref.code in self._learned:
                    if is_protected_vr_spelling(tag):
                        return Decision(Outcome.PLAIN, tag)
                    source = HitSource.LEARNED
                    if self._target in (Language.JP, Language.EN):
                        # 学到的类别只有中文名: 非中文目标语言回退原标签, 交上层翻译 (失败就留原标签);
                        # 写法已不是中文名的 (翻译后的目标语言写法) 原样保留, 不再翻译.
                        genre = self._genres[ref.code]
                        is_zh = key in {genre_key(genre.zh_cn_name), genre_key(genre.zh_tw_name)}
                        return Decision(Outcome.KEPT, tag, ref.code, translate=is_zh, source=source)
                return Decision(Outcome.MAPPED, self.display_name(ref.code), ref.code, source=source)
            case GenreMappingAction.KEEP:
                name = self.keep_name(ref.keep_name, tag) if ref.keep_name else tag
                return Decision(
                    Outcome.KEPT, name, translate=is_chinese_target(self._target) and has_kana(name), source=source
                )
            case _:
                return Decision(Outcome.REVIEW, tag, ref.code, translate=True)
