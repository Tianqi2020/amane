"""(fork) 演员代码规范的守卫: Q366 / Q379 / Q383 / Q363."""

from __future__ import annotations

import ast
import re
from pathlib import Path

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
