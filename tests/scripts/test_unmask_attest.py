"""``scripts/unmask_attest.py`` 的离线读法 (文本 / sqlite) 与打码标题预筛."""

import runpy
import sqlite3
from pathlib import Path

SCRIPT = runpy.run_path(str(Path(__file__).parents[2] / "scripts" / "unmask_attest.py"))


def test_reads_text_and_sqlite_exports(tmp_path: Path) -> None:
    titles = ["痴●電車", "普通の題名", "レ＊プ"]
    text = tmp_path / "titles.txt"
    text.write_bytes(("\r\n".join(titles) + "\r\n").encode("utf-8"))
    assert SCRIPT["read_text_titles"](text) == titles
    db = tmp_path / "export.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE derived_video (title_ja TEXT)")
    conn.executemany("INSERT INTO derived_video VALUES (?)", [(t,) for t in [*titles, None]])
    conn.commit()
    conn.close()
    assert SCRIPT["read_sqlite_titles"](db) == titles
    assert SCRIPT["masked_only"](titles) == ["痴●電車", "レ＊プ"]
