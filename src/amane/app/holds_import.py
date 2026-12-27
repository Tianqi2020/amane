"""(fork) 暂停处理清单文件 ``processing-holds.csv`` 不再导入: 数据目录里有它时只记一条 warning, 不读、不改名、不删.

标记只经界面或 ``POST /holds`` 增加.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger()

HOLDS_FILE = "processing-holds.csv"


def warn_holds_file(data_dir: Path) -> None:
    if (data_dir / HOLDS_FILE).exists():
        logger.warning("processing holds file is no longer imported, left untouched", file=HOLDS_FILE)
