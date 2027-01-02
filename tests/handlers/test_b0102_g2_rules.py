"""(fork) B 批 0102 第 2 组的重算登记: 每条挑中该挑的片、不挑不该挑的."""

from __future__ import annotations

from typing import cast

import pytest

from amane.db.repository import Repository
from amane.handlers.rule_targets import MOVIE_TARGETS
from amane.lineage.rule_changes import RULE_CHANGES
from amane.media import ResourceStore

_MOVIE = (
    "b0102-excluded-refs",
    "b0102-release-majority",
    "b0102-title-typo",
    "b0102-fresh-site-refs",
    "b0102-avbase-verified-stills",
)


async def _pick(rule: str, repo: Repository) -> set[int]:
    return await MOVIE_TARGETS[rule](repo, cast("object", None), None)  # type: ignore[arg-type]


async def _film(repo: Repository, number: str, **fields: object) -> int:
    await repo.upsert_metadata(number=number, **fields)  # type: ignore[arg-type]
    film = await repo.get_metadata_by_number(number, "")
    assert film is not None and film.id is not None
    return film.id


def test_registrations_are_listed_and_affected_only() -> None:
    changes = {c.id: c for c in RULE_CHANGES}
    for rule in _MOVIE:
        assert changes[rule].affected_only
        assert rule in MOVIE_TARGETS
    stills = changes["b0102-avbase-verified-stills"]
    assert stills.reparse == ("avbase",) and stills.refetch == ("avbase",) and stills.refetch_targeted
    assert "names_sync" in changes["b0102-names-sync"].plans


@pytest.mark.asyncio
async def test_excluded_refs(repo: Repository) -> None:
    raw = {"javdb": {"_identity": {"state": "excluded", "reason": "x"}}}
    stale = await _film(repo, "TST-001", raw=raw, source_urls={"javdb": "https://example.test/a"})
    await _film(repo, "TST-002", raw=raw, source_urls={"dmm": "https://example.test/b"})
    assert await _pick("b0102-excluded-refs", repo) == {stale}


@pytest.mark.asyncio
async def test_split_release(repo: Repository) -> None:
    split = await _film(repo, "TST-001", raw={"dmm": {"release": "2020-01-01"}, "javbus": {"release": "2020-01-02"}})
    await _film(repo, "TST-002", raw={"dmm": {"release": "2020-01-01"}, "javbus": {"release": "2020-01-01"}})
    assert await _pick("b0102-release-majority", repo) == {split}


@pytest.mark.asyncio
async def test_maker_title(repo: Repository) -> None:
    maker = await _film(repo, "TST-001", title="朝", field_sources={"title": "prestige"})
    await _film(repo, "TST-002", title="朝", field_sources={"title": "dmm"})
    assert await _pick("b0102-title-typo", repo) == {maker}


@pytest.mark.asyncio
async def test_unmerged_refs(repo: Repository) -> None:
    raw = {"javdb": {"score": 4.0, "source_url": "https://example.test/a"}}
    missing = await _film(repo, "TST-001", raw=raw)
    await _film(repo, "TST-002", raw=raw, scores={"javdb": 8.0}, source_urls={"javdb": "https://example.test/a"})
    await _film(repo, "TST-003", raw={"javdb": {"score": 4.0, "_identity": {"state": "excluded", "reason": "x"}}})
    assert await _pick("b0102-fresh-site-refs", repo) == {missing}


@pytest.mark.asyncio
async def test_avbase_unpictured(repo: Repository, tmp_path: pytest.TempPathFactory) -> None:
    ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")  # type: ignore[operator]
    gone = {"dmm": ["https://example.test/gone-1.jpg"]}
    bare = await _film(repo, "TST-001", raw={"avbase": {}}, extrafanart_urls=gone)
    await _film(repo, "TST-002", raw={"dmm": {}}, extrafanart_urls=gone)
    assert await _pick("b0102-avbase-verified-stills", repo) == {bare}
