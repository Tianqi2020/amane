"""``scripts/unmask_attest.py`` 的离线读法 (文本 / sqlite) 与打码标题预筛."""

import runpy
import sqlite3
from pathlib import Path

import pytest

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


def test_password_is_taken_from_the_environment_only(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = SCRIPT["resolve_source"]
    monkeypatch.delenv("AMANE_R18DEV_URL", raising=False)
    for dsn in (
        "postgresql://u:fake-pass@h/db",
        "postgresql+asyncpg://u:fake-pass@h/db",
        "postgres://u@h/db?password=fake-pass",
        "PostgreSQL://u:fake-pass@h/db",
    ):
        with pytest.raises(SystemExit) as refused:
            resolve([dsn])
        assert "AMANE_R18DEV_URL" in str(refused.value) and "fake-pass" not in str(refused.value)
    assert resolve(["postgresql://u@h/db"]) == "postgresql://u@h/db"
    assert resolve(["titles.txt"]) == "titles.txt"
    with pytest.raises(SystemExit):
        resolve([])
    monkeypatch.setenv("AMANE_R18DEV_URL", "postgresql+asyncpg://u:fake-pass@h/db")
    assert resolve([]) == "postgresql://u:fake-pass@h/db"


def test_lexicon_is_written_into_the_repository() -> None:
    assert (SCRIPT["DATA_DIR"] / SCRIPT["LEXICON_FILE"]).is_file()
    assert SCRIPT["DATA_DIR"] == Path(__file__).parents[2] / "src" / "amane" / "data"
