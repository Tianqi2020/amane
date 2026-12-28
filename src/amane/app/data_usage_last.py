"""(fork) 数据占用页「资源」那一块的上一次结果 (``resources`` 目录逐个文件对账, 要几秒): 页面先给它看, 同时照常重新统计.

只在内存里, 重启后没有. 单独成模块是为了让 ``app/runtime.py`` 能直接构造, 不牵出整个 ``data_usage`` 包.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .data_usage.models import DataUsageResponse


@dataclass
class LastResources:
    response: DataUsageResponse | None = None
    generation: int = 0
    """清除一次加一: 清除之前开始的统计算完也不记."""

    def forget(self) -> None:
        self.response = None
        self.generation += 1
