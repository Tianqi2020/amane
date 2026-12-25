"""(fork) 「暂停处理」标记的纯逻辑: 归一键、原因、一次取全部的快照、异常. 无数据库依赖, 各模块可直接引用.

调用方式见 ``docs/dev/processing-hold.md``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from ..crawlers.parsing import fc2_article_id, parse_western_number
from ..crawlers.work_number import canonical_number
from ..javlibrary_sync.codes import fold_key
from ..parsing import parse_file_info

#: 任务结果 / 接口里对被跳过项的统一说明.
HELD_LABEL = "暂停处理"
HELD_SKIP_REASON = "processing_hold"


class HoldReason(StrEnum):
    AGE_UNVERIFIED = "age_unverified"
    """年龄待核实."""
    OTHER = "other"


class HoldListState(StrEnum):
    READY = "READY"
    """导入过清单, 或有人确认过「没有要暂停的」."""
    NOT_INITIALIZED = "NOT_INITIALIZED"


class ProcessingHoldUnavailable(RuntimeError):
    """标记读不出来 (读库失败、清单文件坏了), 或要求清单已就绪而还没就绪. 调用方必须停下, 不能当作「没有标记」."""


#: 各种长横线、减号、长音符都按短横线认 (NFKC 之后).
_DASHES = str.maketrans(dict.fromkeys("‐‑‒–—―−﹘﹣ー・", "-"))
#: 番号后面的版本 / 分段尾巴 (``-C`` ``-V`` ``-UC`` ``-4K`` ``-CD1`` ``中字``): 去掉后按本体也认.
_VERSION_TAIL = re.compile(
    r"^(?P<base>(?=.*[A-Za-z])(?:.*\d)|\d+-\d+)(?:[- ]?(?:CD\d+|PART\d+|4K|8K|[A-Za-z]{1,4}|[^\x00-\x7f]+))+$",
    re.IGNORECASE,
)


def _normalize(number: str) -> str:
    return unicodedata.normalize("NFKC", number).translate(_DASHES).strip()


def hold_key(number: str) -> str:
    """番号直接归一的键: 大小写、各种横线、点、下划线、空格、补零、门店码写法视为同一番号; FC2 的 ``PPV`` 词缀不参与.

    不含字母数字的串没有键 (空串). 比对不要直接用它, 用 ``touches`` / ``match_keys``.
    """
    text = _normalize(number)
    if not any(c.isalnum() for c in text):
        return ""
    if (western := parse_western_number(text)) is not None:
        return f"date:{western.studio}:{western.date}"
    text = text.replace(".", "-").replace("_", "-")
    if (article := fc2_article_id(text)) is not None:
        return f"fc2:{article}"
    return fold_key(canonical_number(text))


def _without_version(number: str) -> str:
    text = _normalize(number).replace("_", "-").replace(".", "-")
    match = _VERSION_TAIL.match(text)
    return match["base"] if match else text


@lru_cache(maxsize=65536)
def match_keys(number: str) -> frozenset[str]:
    """一个番号写法的全部比对键: 直接归一、去掉版本尾巴、按文件名规则解析后归一. 宁可多认, 不漏认.

    标记和要处理的番号两边都这样取键, 有任一相同即算同一番号 (所以同号的全部版本一起命中).
    """
    if not hold_key(number):
        return frozenset()
    forms = [number, _without_version(number)]
    if parsed := parse_file_info(text=_normalize(number)).number:
        forms += [parsed, _without_version(parsed)]
    return frozenset(key for form in forms if (key := hold_key(form)))


def touches(number: str | None, keys: frozenset[str]) -> bool:
    """``number`` 是否命中这批键. 全部比对 (仓库层、快照、路径) 都走这里."""
    return bool(number) and not keys.isdisjoint(match_keys(number))


@lru_cache(maxsize=65536)
def path_numbers(path: str) -> tuple[str, ...]:
    """路径里可能是番号的串: 每一段 (文件名去扩展名、目录名) 本身, 以及按规则解析出来的番号."""
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if not parts:
        return ()
    last = parts[-1]
    out = [*parts[:-1], Path(last).stem if Path(last).suffix else last]
    out += [parsed for part in parts if (parsed := parse_file_info(text=part).number)]
    if parsed := parse_file_info(path).number:
        out.append(parsed)
    return tuple(out)


def path_recognized(path: str) -> bool:
    """按番号规则能从路径里认出番号."""
    return any(part and parse_file_info(text=part).number for part in path.replace("\\", "/").split("/"))


class ProcessingHeld(RuntimeError):
    """要处理的影片暂停处理中: 低层写盘 / 打包入口抛它; 调用方按「跳过」记, 不算失败."""

    def __init__(self) -> None:
        super().__init__(HELD_LABEL)


def paths_touch_holds(paths: Iterable[str], keys: frozenset[str]) -> bool:
    """这些路径的任一段 (文件名或目录名) 是否命中 ``keys``."""
    return any(touches(number, keys) for path in paths for number in path_numbers(path))


def keeps_trash_batch(originals: Sequence[str], keys: frozenset[str]) -> bool:
    """回收批次能不能自动永久删除的反面: 有生效标记时, 含暂停的片、有认不出番号的路径、或没有台账的批次都留给人处理."""
    if not keys:
        return False
    return not originals or paths_touch_holds(originals, keys) or not all(map(path_recognized, originals))


@dataclass(frozen=True, slots=True)
class HiddenFilms:
    """不给智能助手 (大模型) 看的内容: 暂停影片的条目、文件, 与认得出它们的文字."""

    keys: frozenset[str]
    metadata_ids: frozenset[int]
    media_ids: frozenset[int]
    needles: tuple[str, ...]
    """番号写法与片名 (已 casefold): 出现在任何文字列里的行都不给."""

    @property
    def count(self) -> int:
        return len(self.metadata_ids)

    def mentions(self, value: object) -> bool:
        if not isinstance(value, str):
            return False
        text = value.casefold()
        return any(needle in text for needle in self.needles)

    def asks_about(self, text: str) -> bool:
        """这段话 / 这条查询是不是点名问暂停的片."""
        return self.mentions(text) or any(touches(word, self.keys) for word in _WORD.findall(text))


_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-‐-―−]*[A-Za-z0-9]")


@dataclass(frozen=True, slots=True)
class ProcessingHoldSnapshot:
    state: HoldListState
    keys: frozenset[str]
    """没解除的归一键."""

    def holds(self, number: str) -> bool:
        """``number`` 是否暂停中. 清单还没初始化时抛 ``ProcessingHoldUnavailable``, 不返回假."""
        if self.state is not HoldListState.READY:
            raise ProcessingHoldUnavailable("暂停处理清单还没初始化")
        return touches(number, self.keys)
