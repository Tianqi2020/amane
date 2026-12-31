"""(fork) 合集判定不拿旧 NFO 的片名 (清单 A-16)."""

from dataclasses import replace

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


@pytest.mark.parametrize("field", ["release", "runtime", "studio", "actors"])
def test_other_fields_from_the_old_nfo_are_not_used(field: str) -> None:
    row = replace(_row("dmm"), release="2020-01-01", runtime=480, studio="甲社", actors=("甲",))
    empty = {"release": None, "runtime": None, "studio": "", "actors": ()}[field]
    assert getattr(_film(row), field) == getattr(row, field) != empty
    assert getattr(_film(replace(row, field_sources={field: "local_nfo"})), field) == empty
