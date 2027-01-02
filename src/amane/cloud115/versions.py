"""版本文件夹 (纯函数): 番号文件夹里按来源、破解模型、是否转码再分一层, 如 ``DMM-原版`` / ``DMM-NAS版`` / ``AI破解-L2DX版``.

来源与破解模型登记在设置 (``cloud115.sources`` / ``crack_models``). 一个文件属于哪个版本, 取第一个能定的:

1. 用户给这个文件选的;
2. 文件夹上的破解 / 流出标记 (判定与整理查重同一口径, ``parsing.file_info.judge_mosaic``);
3. 文件名里的破解 / 流出标记;
4. 从最近的文件夹往上逐级看: 用户给文件夹定的 (``cloud115.folder_rules``) → 名字就是版本文件夹 → 名字里有识别词.
   同一级命中几个不同的来源时不猜, 按定不了处理. 凭识别词认出来源时, 同级或再往上有破解 / 流出的识别词就以那个为准.

同时有破解和流出的算破解. 文件名写的与文件夹的标记一个是破解、一个是流出时先放「待审核」.

看的是文件**原来**的路径 (归档前的, 见 ``Cloud115Mark.origin``): 归档后原文件夹名已不在路径里. 设置改了以后按原路径重算, 已归档的随之换位置.
转码后的文件 (文件夹规则标明) 不看识别词: 它所在的文件夹说的是媒体库分类, 不是来源.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ..config.manager import Cloud115Grade
from ..parsing import ContentType, Mosaic
from ..parsing.file_info import (
    combine_marks,
    folder_mosaic,
    judge_mosaic,
    parse_file_info,
    says_uncensored_leak,
)
from .classify import MAX_NAME_BYTES, match_key

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from ..config.manager import Cloud115Config

SEPARATOR = "-"
"""文件夹名与重新打包后的文件名各部分之间的分隔符. 115 搜索要求写法与名字一致 (「_」或连写搜不到「-」连的), 因此全部用同一个, 与番号里的相同."""
TRANSCODED_LABEL = "NAS版"
"""由原档转码来的 (本机 / NAS 上播放用的那份)."""
CRACKED = "破解"
"""破解, 不知道用的哪个模型."""
AI_CRACKED = "AI破解"
LEAKED = "无码流出"
SUBTITLE = "字幕"
"""单独存放的字幕. 与 ``CRACKED`` / ``LEAKED`` 一样按登记表里的名字对上, 登记表里删掉就不再认."""
UNKNOWN_SELLER = "未知卖家"

UNKNOWN_LEVEL = len(Cloud115Grade) + 1
"""来源还没定的一份排在所有级别后面 (见 ``Version.level``)."""

_GRADES = tuple(Cloud115Grade)
_FC2_FOLDER = re.compile(r"FC2", re.IGNORECASE)
_FC2_NUMBER = re.compile(r"\d{5,}")
_GENERATION = re.compile(rf"{TRANSCODED_LABEL}{SEPARATOR}v(\d{{2,}})(?![a-z0-9])", re.IGNORECASE)


def generation_label(folder: str, generation: int) -> str:
    """转码包名里的版本说法: 版本文件夹名后面接版本号; 文件夹名本身不带."""
    return f"{folder}{SEPARATOR}v{generation:02d}"


def generation_of(name: str) -> int:
    """转码包名里写的版本号; 没写的按 0 (不是本程序转的)."""
    found = _GENERATION.search(name)
    return int(found[1]) if found else 0


def unnumbered_pack(name: str, folder: str, number: str) -> str | None:
    """``folder`` 是转码版文件夹、``name`` 是我们的包名而没有版本号时, 返回补上 v00 的名字; 否则为空."""
    if folder != TRANSCODED_LABEL and not folder.endswith(f"{SEPARATOR}{TRANSCODED_LABEL}"):
        return None
    film = rf"{re.escape(number)}(?: \[[^\]]*\])?(?:{SEPARATOR}(?:CD\d+|SP\d*))?(?:{SEPARATOR}FIX)?"
    pattern = rf"({film}{SEPARATOR}{re.escape(folder)})((?:{SEPARATOR}.*)?\.rar)"
    found = re.fullmatch(pattern, name, re.IGNORECASE)
    if found is None or _GENERATION.search(name):
        return None
    renamed = f"{generation_label(found[1], 0)}{found[2]}"
    return renamed if len(renamed.encode()) <= MAX_NAME_BYTES else None  # 太长的改不了名


@lru_cache(maxsize=65536)
def _mosaic(stem: str) -> Mosaic | None:
    return parse_file_info(text=stem).mosaic


def _word_pattern(word: str) -> re.Pattern[str]:
    """识别词的匹配: 不分大小写; 词的两端是字母数字时不匹配更长的英文词, 后面紧跟「-数字」(番号, 如 LADA-012) 时也不算."""
    text = re.escape(word.casefold())
    left = r"(?<![a-z0-9])" if word[:1].isascii() and word[:1].isalnum() else ""
    right = r"(?![a-z0-9])(?![-_]?\d{2,5}(?![a-z0-9]))" if word[-1:].isascii() and word[-1:].isalpha() else ""
    if not right and word[-1:].isascii() and word[-1:].isalnum():
        right = r"(?![a-z0-9])"
    return re.compile(f"{left}{text}{right}")


@dataclass(frozen=True, slots=True)
class _Entry:
    name: str
    """手动选择与文件夹规则里存的就是它."""
    original: str
    transcoded: str
    rank: int
    patterns: tuple[tuple[int, re.Pattern[str]], ...]
    """(词长, 匹配)."""
    grade: Cloud115Grade | None = None
    review: bool = False

    def hit(self, text: str) -> int:
        """命中的最长识别词的长度; 0 = 没命中."""
        return max((length for length, pattern in self.patterns if pattern.search(text)), default=0)


@dataclass(frozen=True, slots=True)
class Version:
    name: str
    folder: str
    transcoded: bool
    rank: int
    """登记表里的次序: 内容完全相同的几份, 留次序靠前的."""
    grade: Cloud115Grade | None = None
    """破解的没有级别."""
    review: bool = False
    """登记表里标明先放「待审核」, 或文件名与文件夹的标记不符."""
    conflict: str | None = None
    """(fork) 文件名与文件夹的标记不符时, 文件名写的那个版本."""

    @property
    def level(self) -> int:
        """越小越好: 登记的级别由高到低, 最后是破解的."""
        return _GRADES.index(self.grade) if self.grade is not None else len(_GRADES)


def _patterns(words: Iterable[str]) -> tuple[tuple[int, re.Pattern[str]], ...]:
    return tuple((len(word), _word_pattern(word)) for word in words)


def _entries(cfg: Cloud115Config) -> list[_Entry]:
    entries: list[_Entry] = []

    def add(
        name: str,
        original: str,
        transcoded: str,
        words: Iterable[str],
        *,
        grade: Cloud115Grade | None = None,
        review: bool = False,
    ) -> None:
        entries.append(_Entry(name, original, transcoded, len(entries), _patterns(words), grade, review))

    for source in cfg.sources:
        original = SEPARATOR.join(part for part in (source.name, source.label) if part)
        transcoded = f"{source.name}{SEPARATOR}{TRANSCODED_LABEL}"
        add(source.name, original, transcoded, source.words, grade=source.grade, review=source.review)
    for model in cfg.crack_models:
        base = f"{AI_CRACKED}{SEPARATOR}{model.name}"
        add(base, f"{base}版", f"{base}{SEPARATOR}{TRANSCODED_LABEL}", (model.name, *model.words))
    add(CRACKED, f"{CRACKED}版", f"{CRACKED}{SEPARATOR}{TRANSCODED_LABEL}", (CRACKED,))
    return entries


class Versions:
    def __init__(self, entries: Iterable[_Entry], rules: dict[str, tuple[str, bool]]) -> None:
        self._entries = {entry.name: entry for entry in entries}
        self._cracks = [e for e in self._entries.values() if e.name.startswith(f"{AI_CRACKED}{SEPARATOR}")]
        self._contents = [*self._cracks, *(e for name in (CRACKED, LEAKED) if (e := self._entries.get(name)))]
        self._folders = {e.original.casefold(): (e, False) for e in self._entries.values()} | {
            e.transcoded.casefold(): (e, True) for e in self._entries.values()
        }
        self._rules = rules
        self._word_hits: dict[tuple[str, tuple[str, ...]], tuple[_Entry | None, bool]] = {}
        """``_by_words`` 的结果, 按 (文字, 登记项名字): 上万个文件只有上千个不同的文件夹名. 随实例一起丢弃."""
        self._folder_hits: dict[tuple[tuple[str, ...], bool], _Entry | None] = {}
        """``_by_folders`` 的结果: 同一个文件夹里的文件只算一次. 随实例一起丢弃."""

    @classmethod
    def from_config(cls, cfg: Cloud115Config) -> Versions:
        return cls(_entries(cfg), {rule.path: (rule.version, rule.transcoded) for rule in cfg.folder_rules})

    @property
    def names(self) -> list[str]:
        """能手动选的版本, 按登记次序."""
        return list(self._entries)

    @property
    def levels(self) -> dict[str, int]:
        """各来源转码前的那份的级别 (``Version.level``)."""
        return {entry.name: self._version(entry, transcoded=False).level for entry in self._entries.values()}

    def _version(self, entry: _Entry, transcoded: bool) -> Version:
        folder = entry.transcoded if transcoded else entry.original
        return Version(
            name=entry.name,
            folder=folder,
            transcoded=transcoded,
            rank=entry.rank,
            grade=Cloud115Grade.CONVERTED if transcoded else entry.grade,
            review=entry.review,
        )

    def named(self, name: str, *, transcoded: bool = False) -> Version | None:
        entry = self._entries.get(name)
        return self._version(entry, transcoded) if entry is not None else None

    def _by_words(self, text: str, entries: Iterable[_Entry]) -> tuple[_Entry | None, bool]:
        """命中识别词的登记项, 词长的优先, 单说「破解」的让位给别的; 第二项为真 = 几个不同的项一样长, 定不了."""
        folded = text.casefold()
        entries = tuple(entries)
        key = (folded, tuple(entry.name for entry in entries))
        if (found := self._word_hits.get(key)) is None:
            found = self._word_hits[key] = self._match_words(folded, entries)
        return found

    @staticmethod
    def _match_words(folded: str, entries: tuple[_Entry, ...]) -> tuple[_Entry | None, bool]:
        hits = [(length, entry) for entry in entries if (length := entry.hit(folded))]
        hits = [hit for hit in hits if hit[1].name != CRACKED] or hits
        if not hits:
            return None, False
        longest = max(length for length, _ in hits)
        best = [entry for length, entry in hits if length == longest]
        return (best[0], False) if len(best) == 1 else (None, True)

    def _by_file_name(self, name: str) -> _Entry | None:
        stem = PurePosixPath(name).stem
        mosaic = _mosaic(stem)
        model, ambiguous = self._by_words(stem, self._cracks)
        if model is not None:
            return model
        if mosaic is Mosaic.CRACKED or ambiguous:
            return self._entries.get(CRACKED)
        # 「无码流出」是这个版本文件夹自己的名字; 查重的版本归无码是另一回事
        return self._entries.get(LEAKED) if mosaic is Mosaic.LEAKED or says_uncensored_leak(stem) else None

    def crack_model(self, parts: Iterable[str]) -> str | None:
        """路径各级名字 (文件名去掉扩展名, 由近到远) 里写着哪个破解模型; 没有或分不清为空."""
        for part in parts:
            entry, ambiguous = self._by_words(part, self._cracks)
            if entry is not None:
                return entry.name.removeprefix(f"{AI_CRACKED}{SEPARATOR}")
            if ambiguous:
                return None
        return None

    def is_transcoded(self, path: str) -> bool:
        """在标明「转码后」的文件夹里, 或在转码后的版本文件夹里 (来源待定的只叫 ``TRANSCODED_LABEL``)."""
        folders = path.split("/")[1:-1]
        if any(self._rules.get("/" + "/".join(folders[: i + 1]), ("", False))[1] for i in range(len(folders))):
            return True
        if not folders:
            return False
        last = folders[-1].casefold()
        return last == TRANSCODED_LABEL.casefold() or self._folders.get(last, (None, False))[1]

    def resolve(self, path: str, picked: str | None = None) -> Version | None:
        """``path`` (归档前的完整路径) 上的文件属于哪个版本; 定不了为空."""
        transcoded = self.is_transcoded(path)
        if picked is not None and (entry := self._entries.get(picked)) is not None:
            return self._version(entry, transcoded)
        *folders, name = path.split("/")[1:]
        named = self._by_file_name(name)
        found = self._by_folders(tuple(folders), transcoded)
        marked = found if self._mark_of(found) is not None else None
        folder_mark = combine_marks(self._mark_of(marked), folder_mosaic(folders))
        if folder_mark is Mosaic.UNCENSORED:
            folder_mark = None  # 无码是番号的属性, 115 的版本文件夹只分破解与流出
        judged = judge_mosaic(folder_mark, self._mark_of(named))
        if judged is None:
            entry = named or found
            # (fork) 有码番号的文件名单写「无码」算破解 (用户 12-27); 文件夹或文件名另写着版本的按那个
            stem = PurePosixPath(name).stem
            plain = named is None and _mosaic(stem) is Mosaic.UNCENSORED and not says_uncensored_leak(stem)
            if plain and parse_file_info(name).content_type is ContentType.CENSORED:
                entry = self._entries.get(CRACKED) or found
        else:
            # 同一类里认得出破解模型的优先: 文件夹的, 再是文件名的.
            alike = [e for e in (marked, named) if e is not None and self._mark_of(e) is judged]
            entry = next((e for e in alike if e in self._cracks), None) or next(iter(alike), None)
            entry = entry or self._entries.get(CRACKED if judged is Mosaic.CRACKED else LEAKED)
        if entry is None:
            return None
        version = self._version(entry, transcoded)
        if named is None or folder_mark is None or self._mark_of(named) is folder_mark:
            return version
        return replace(version, review=True, conflict=named.name)

    def _mark_of(self, entry: _Entry | None) -> Mosaic | None:
        """破解 / 流出的登记项对应的标记; 来源 (DMM 等) 与没有登记项为空."""
        if entry is None or entry not in self._contents:
            return None
        return Mosaic.LEAKED if entry.name == LEAKED else Mosaic.CRACKED

    def _by_folders(self, folders: tuple[str, ...], transcoded: bool) -> _Entry | None:
        key = (folders, transcoded)
        if key not in self._folder_hits:
            self._folder_hits[key] = self._match_folders(folders, transcoded)
        return self._folder_hits[key]

    def _match_folders(self, folders: tuple[str, ...], transcoded: bool) -> _Entry | None:
        for depth in range(len(folders), 0, -1):
            rule = self._entries.get(self._rules.get("/" + "/".join(folders[:depth]), ("", False))[0])
            if rule is not None:
                return rule
            known = self._folders.get(folders[depth - 1].casefold())
            if known is not None:
                return known[0]
            if transcoded:
                continue
            entry, ambiguous = self._by_words(folders[depth - 1], self._entries.values())
            if entry is not None or ambiguous:
                contents = (self._by_words(folder, self._contents)[0] for folder in reversed(folders[:depth]))
                found = [content for content in contents if content is not None]
                # 「流出/破解」两层分着写的算破解.
                best = next((e for e in found if self._mark_of(e) is Mosaic.CRACKED), None)
                return best or next(iter(found), entry)
        return None

    def source_folder(self, path: str, number: str) -> str:
        """``path`` (归档前的完整路径) 上定出来源的那一层文件夹的原名, 番号文件夹不算; 都定不出时取最近的一层."""
        folders = path.split("/")[1:-1]
        key = match_key(number)
        layers = [
            depth
            for depth in range(len(folders), 0, -1)
            if match_key(parse_file_info(text=folders[depth - 1]).number or "") != key
        ]
        transcoded = self.is_transcoded(path)
        found = next((d for d in layers if self._names_source(folders[:d], transcoded)), None)
        depth = found or next(iter(layers), None)
        return folders[depth - 1] if depth is not None else ""

    def _names_source(self, folders: Sequence[str], transcoded: bool) -> bool:
        """最后一层文件夹本身定得出来源."""
        rule = self._rules.get("/" + "/".join(folders), ("", False))[0]
        if rule in self._entries or folders[-1].casefold() in self._folders:
            return True
        return not transcoded and self._by_words(folders[-1], self._entries.values())[0] is not None

    def seller(self, path: str) -> str | None:
        """FC2 卖家: 名字带 FC2 的文件夹 (不是一部片的) 的下一级, 且它不是来源文件夹、不是番号文件夹."""
        folders = path.split("/")[1:-1]
        parents = [i for i, name in enumerate(folders) if _FC2_FOLDER.search(name) and not _FC2_NUMBER.search(name)]
        if not parents or parents[0] + 1 >= len(folders):
            return None
        name = folders[parents[0] + 1]
        if name == UNKNOWN_SELLER or name.casefold() in self._folders or _FC2_NUMBER.search(name):
            return None
        entry, ambiguous = self._by_words(name, self._entries.values())
        return None if entry is not None or ambiguous else name
