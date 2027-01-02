"""(fork) 演员代码规范的守卫: Q366 / Q379 / Q383 / Q363."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import amane

_ROOT = Path(amane.__file__).parent


def _source(name: str) -> str:
    return (_ROOT / name).read_text(encoding="utf-8")


def _defined(name: str) -> set[str]:
    nodes = ast.walk(ast.parse(_source(name)))
    return {n.name for n in nodes if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}


def test_q366_legacy_nfo_key_and_wiki_group_are_written_once() -> None:
    assert _source("aggregate/actor_merge.py").count('"local_nfo"') == 1
    assert _source("aggregate/cast_ruling.py").count('= "sougouwiki_film"') == 1
    assert "MIN_FOREIGN_FILMS" not in _source("aggregate/actor_identity.py")
    assert "independent_count" not in _defined("aggregate/actor_merge.py")


def test_q379_unreferenced_actor_definitions_stay_removed() -> None:
    gone = {
        "handlers/actor_stage_name.py": "hard_contradictions",
        "handlers/identity.py": "merge_identity_findings",
        "handlers/legacy_nfo.py": "site_evidence",
        "db/repos/identity_reviews.py": "_site_runtimes",
    }
    assert [name for path, name in gone.items() if name in _defined(path)] == []


def test_q383_actor_profile_field_list_is_not_copied() -> None:
    for path in ("db/repos/actor_unmerge.py", "db/repos/actor_split.py"):
        assert not re.search(r'"birthday",\s*"birthplace",\s*"height"', _source(path)), path


def test_q363_avbase_backfill_queueing_is_written_once() -> None:
    assert _source("handlers/actor_site_backfill.py").count('refresh_sites=["avbase"], no_organize=True)') == 1


def test_q383_film_page_row_matches_page_person() -> None:
    from dataclasses import fields

    from amane.aggregate.cast_ruling import PagePerson
    from amane.db.repos import costars

    assert getattr(costars.FilmPageRow, "_fields", ()) == tuple(f.name for f in fields(PagePerson))


def test_q419_no_fixed_name_reflection_in_actor_capability_probes() -> None:
    probe = re.compile(r'(getattr|hasattr)\(\s*[^()]*(\([^()]*\))?[^()]*,\s*"')
    files = (
        "handlers/actor_online.py",
        "handlers/actor_site_backfill.py",
        "handlers/budget_retry.py",
        "handlers/javdb_preview.py",
    )
    assert [path for path in files if probe.search(_source(path))] == []
    scrape = _source("handlers/actor_scrape.py")
    for name in ("not_configured_reason", "fill_only", "needs_romaji_name", "base_url", "client", "exit_router"):
        assert not re.search(rf'getattr\([^\n]*"{name}"', scrape), name


def test_q379_actor_inner_imports_either_sit_at_the_top_or_say_why() -> None:
    bare: list[str] = []
    for name in ("actor_costar_recheck", "actor_dup_merge", "budget_retry", "facet_official_ids"):
        source = _source(f"handlers/{name}.py")
        lines = source.split("\n")
        for fn in ast.walk(ast.parse(source)):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            inner = sorted({n.lineno for n in ast.walk(fn) if isinstance(n, ast.ImportFrom)})
            # 连着的几行导入共用第一行的理由
            bare += [f"{name}:{n}" for n in inner if n - 1 not in inner and "导入" not in lines[n - 1]]
    assert bare == []


def test_q419_actor_upstream_files_mark_fork_blocks() -> None:
    import subprocess
    import sys

    root = _ROOT.parents[1]
    base = subprocess.run(["git", "rev-parse", "-q", "--verify", "v0.33.3^{commit}"], cwd=root, capture_output=True)
    if base.returncode:
        pytest.skip("浅克隆里没有上游标签 v0.33.3")
    result = subprocess.run(
        [sys.executable, "scripts/check_fork_marks.py"], cwd=root, capture_output=True, encoding="utf-8"
    )
    assert result.returncode == 0, result.stdout
