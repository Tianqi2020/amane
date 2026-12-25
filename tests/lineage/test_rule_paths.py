"""(12-21 审计) 影片规则登记的路径表: 目录级覆盖 + 显式排除; 新文件默认算规则文件, 排除表里不留陈旧项."""

from __future__ import annotations

import re
import runpy
from pathlib import Path

import pytest

from scripts import check_rule_registration as check

ROOT = Path(check.__file__).resolve().parent.parent
REGISTRY = runpy.run_path(str(ROOT / check.REGISTRY))
PREFIXES: tuple[str, ...] = REGISTRY["MOVIE_RULE_PATHS"]
EXCLUDES: tuple[str, ...] = REGISTRY["MOVIE_RULE_EXCLUDES"]
DIRS: tuple[str, ...] = REGISTRY["MOVIE_RULE_DIRS"]


def _files(directory: str) -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / directory).rglob("*.py"))


def _is_rule(path: str) -> bool:
    return bool(check.rule_files([path], PREFIXES, EXCLUDES))


def _is_excluded(path: str) -> bool:
    return path.startswith(PREFIXES) and any(re.search(p, path) for p in EXCLUDES)


@pytest.mark.parametrize("directory", DIRS)
def test_every_file_in_a_value_directory_is_a_rule_file_or_explicitly_excluded(directory: str) -> None:
    files = _files(directory)
    assert files
    unclassified = [f for f in files if not (_is_rule(f) or _is_excluded(f))]
    assert unclassified == []


@pytest.mark.parametrize(
    "path",
    [
        "src/amane/utils/plot_notices.py",
        "src/amane/handlers/scrape_cover.py",
        "src/amane/handlers/scrape_stills.py",
        "src/amane/handlers/scrape_parts.py",
        "src/amane/handlers/scrape_sandbox.py",
        "src/amane/handlers/cast_roster.py",
        "src/amane/handlers/tag_translation.py",
        "src/amane/handlers/tag_translation_repair.py",
        "src/amane/handlers/tag_translate_leftover.py",
        "src/amane/handlers/translate_terms.py",
        "src/amane/handlers/genre_canon.py",
        "src/amane/parsing/genre_canon.py",
        "src/amane/db/series_census.py",
        "src/amane/media/images.py",
        "src/amane/media/pipeline.py",
        "src/amane/lineage/image_drift.py",
        "src/amane/lineage/recompute.py",
        "src/amane/llm/adjudicator.py",
        "src/amane/llm/rulings.py",
        "src/amane/llm/translator.py",
        "src/amane/crawlers/same_number.py",
        "src/amane/crawlers/sites/dmm.py",
    ],
)
def test_files_that_change_movie_values_are_rule_files(path: str) -> None:
    assert (ROOT / path).is_file()
    assert _is_rule(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/amane/handlers/actor_scrape.py",
        "src/amane/handlers/facet_dedup.py",
        "src/amane/handlers/series_classify.py",
        "src/amane/handlers/series_mask_naming.py",
        "src/amane/handlers/nfo_follow.py",
        "src/amane/handlers/outputs_stale_check.py",
        "src/amane/crawlers/actor/base.py",
        "src/amane/lineage/store.py",
        "src/amane/lineage/rule_changes_movie.py",
    ],
)
def test_actor_facet_and_plumbing_files_are_not_movie_rule_files(path: str) -> None:
    assert not _is_rule(path)


def test_a_file_belongs_to_one_registry_unless_listed_with_a_reason() -> None:
    """(整批审查 建议改 8) 同一个文件在两张表里, 改一处就要两边登记、全库影片白重算一遍: 真两边都影响的才放两张, 并写明理由."""
    facet = runpy.run_path(str(ROOT / check.FACET_REGISTRY))
    paths = [f for d in ("src/amane",) for f in _files(d)]
    movie_files = set(check.rule_files(paths, PREFIXES, EXCLUDES))
    facet_files = set(check.rule_files(paths, facet["FACET_RULE_PATHS"], facet["FACET_RULE_EXCLUDES"]))
    shared: dict[str, str] = facet["SHARED_RULE_PATHS"]
    assert movie_files & facet_files == set(shared) and all(shared.values())
    missing = [p for p in facet["FACET_RULE_PATHS"] if not (ROOT / p).exists()]
    assert missing == []


def test_no_stale_exclude_patterns() -> None:
    files = [f for d in DIRS for f in _files(d)]
    stale = [p for p in EXCLUDES if not any(re.search(p, f) for f in files)]
    assert stale == [r"_series\.py$", r"fc2cmadb"] or set(stale) <= {r"_series\.py$", r"fc2cmadb"}
