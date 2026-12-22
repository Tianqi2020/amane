"""(fork) 「暂停处理」标记的纯逻辑: 归一键、原因、一次取全部的快照、异常. 无数据库依赖, 各模块可直接引用.

调用方式见 ``docs/dev/processing-hold.md``.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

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


def hold_key(number: str) -> str:
    """番号的归一键: 大小写、短横线、空格、补零、门店码写法视为同一番号; FC2 的 ``PPV`` 词缀不参与; 空串不命中任何标记."""
    text = unicodedata.normalize("NFKC", number).strip()
    if not text:
        return ""
    if (article := fc2_article_id(text)) is not None:
        return f"fc2:{article}"
    if (western := parse_western_number(text)) is not None:
        return f"date:{western.studio}:{western.date}"
    return fold_key(canonical_number(text))


class ProcessingHeld(RuntimeError):
    """要处理的影片暂停处理中: 低层写盘 / 打包入口抛它; 调用方按「跳过」记, 不算失败."""

    def __init__(self) -> None:
        super().__init__(HELD_LABEL)


def paths_touch_holds(paths: Iterable[str], keys: frozenset[str]) -> bool:
    """这些路径的任一段 (文件名或目录名) 解析出的番号是否在 ``keys`` 里."""
    for path in paths:
        for part in path.replace("\\", "/").split("/"):
            number = parse_file_info(text=part).number if part else None
            if number and hold_key(number) in keys:
                return True
    return False


@dataclass(frozen=True, slots=True)
class ProcessingHoldSnapshot:
    state: HoldListState
    keys: frozenset[str]
    """没解除的归一键."""

    def holds(self, number: str) -> bool:
        """``number`` 是否暂停中. 清单还没初始化时抛 ``ProcessingHoldUnavailable``, 不返回假."""
        if self.state is not HoldListState.READY:
            raise ProcessingHoldUnavailable("暂停处理清单还没初始化")
        return hold_key(number) in self.keys
