"""(fork) 合集判定不拿旧 NFO 的片名 (清单 A-16)."""

import pytest

from amane.compilation.service import _film
from amane.db.repos.compilations import CompilationFilmRow


def _row(source: str, raw: str = "{}") -> CompilationFilmRow:
    return CompilationFilmRow(
        id=1,
        number="ABC-001",
        title="総集編 8時間",
        release=None,
        runtime=None,
        studio=None,
        series=None,
        actors=(),
        tags=(),
        tags_locked=False,
        field_sources={"title": source},
        raw=raw,
    )


@pytest.mark.parametrize("source", ["local_nfo", "local_nfo:ja"])
def test_title_from_the_old_nfo_is_not_used(source: str) -> None:
    row = _row(source, raw='{"local_nfo": {"title": "総集編 8時間"}}')
    assert (row.judging_title, _film(row).title) == ("", "")


@pytest.mark.parametrize("source", ["dmm", "manual", ""])
def test_other_titles_are_still_used(source: str) -> None:
    row = _row(source)
    assert (row.judging_title, _film(row).title) == ("総集編 8時間", "総集編 8時間")
