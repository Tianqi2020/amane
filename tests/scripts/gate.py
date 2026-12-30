"""写库脚本测试共用: 三道关的假参数; 用完即关的连接 (留着不关会被当成「应用开着库」)."""

import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path

GATE = ["--operator", "测试", "--approval", "测试用的同意原话"]


@contextmanager
def connect(db: Path) -> Generator[sqlite3.Connection]:
    with closing(sqlite3.connect(db)) as con, con:
        yield con
