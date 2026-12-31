"""(fork) 撤销标签映射: 影片上因它换掉的标签还原, NFO 跟上."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import TaskType
from amane.db.raw_archive import get_archive_dir, set_archive_dir
from amane.handlers import GenreCanonicalizeHandler, GenreCanonicalizePayload
from amane.parsing.genre_canon import load_genres

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

NTR = next(g.code for g in load_genres() if g.ja == "寝取り、寝取られ")
ALIAS = "编出来的写法"


@pytest.fixture(autouse=True)
def archive(tmp_path: Path) -> Iterator[None]:
    previous = get_archive_dir()
    set_archive_dir(tmp_path / "archive")
    yield
    set_archive_dir(previous)


async def _tags(repo: Repository, number: str) -> list[str]:
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None
    return meta.tags


async def _map(client: AsyncClient, name: str = ALIAS, action: str = "map") -> None:
    body = {"source_name": name, "action": action, "code": NTR if action == "map" else None}
    assert (await client.put("genres/mappings", json=body)).status_code == 204


async def _converge(repo: Repository) -> None:
    handler = GenreCanonicalizeHandler(repo, HotSettings(), translator=None, judge=None)
    await handler.handle(GenreCanonicalizePayload(use_llm=False))


async def _revert_latest(client: AsyncClient) -> None:
    entry = (await client.get("genres/changes", params={"limit": 1})).json()[0]
    assert (await client.post(f"genres/changes/{entry['id']}/revert")).status_code == 204


async def test_revert_restores_converged_tags_and_keeps_other_origins(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("GRV-1", tags=[ALIAS, "剧情"])
    await repo.upsert_metadata("GRV-2", tags=["NTR"])
    await repo.upsert_metadata("GRV-3", tags=[ALIAS, "寝取り、寝取られ"])
    await _map(client)
    await _converge(repo)
    assert await _tags(repo, "GRV-1") == ["NTR", "剧情"]
    assert await _tags(repo, "GRV-3") == ["NTR"]

    await _revert_latest(client)

    assert await _tags(repo, "GRV-1") == [ALIAS, "剧情"]
    assert await _tags(repo, "GRV-2") == ["NTR"]
    assert sorted(await _tags(repo, "GRV-3")) == sorted(["NTR", ALIAS])
    tasks = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    renames = sorted((r["old"], r["new"]) for task in tasks for r in task.payload["renames"])
    assert renames == [("", ALIAS), ("NTR", ALIAS)]


async def test_delete_mapping_restores_films_scraped_after_it_from_snapshots(
    client: AsyncClient, repo: Repository
) -> None:
    """映射之后才刮的片没有改动记录, 按快照里的原文还原; 快照里另有写法得出同一类别的不删."""
    await _map(client)
    source = {"tags": "javdb"}
    await repo.upsert_metadata("GRW-1", tags=["NTR"], raw={"javdb": {"tags": [ALIAS]}}, field_sources=source)
    await repo.upsert_metadata(
        "GRW-2", tags=["NTR"], raw={"javdb": {"tags": ["寝取り、寝取られ"]}}, field_sources=source
    )
    both: dict[str, dict[str, object]] = {"javdb": {"tags": [ALIAS]}, "dmm": {"tags": ["寝取り、寝取られ"]}}
    await repo.upsert_metadata("GRW-3", tags=["NTR"], raw=both, field_sources=source)

    assert (await client.delete("genres/mappings", params={"source_name": ALIAS})).status_code == 200

    assert await _tags(repo, "GRW-1") == [ALIAS]
    assert await _tags(repo, "GRW-2") == ["NTR"]
    assert await _tags(repo, "GRW-3") == ["NTR"]  # 另一站的写法本来就得出它, 不知道取的是哪一站, 不动


async def test_old_nfo_and_other_sites_snapshots_are_no_evidence(client: AsyncClient, repo: Repository) -> None:
    """旧 NFO 快照不算依据; 只有标签字段当前来源站的快照能说明标签从哪个写法来."""
    await _map(client)
    nfo: dict[str, dict[str, object]] = {"local_nfo": {"tags": [ALIAS]}, "dmm": {"tags": ["剧情"]}}
    await repo.upsert_metadata("GRN-1", tags=["NTR"], raw=nfo, field_sources={"tags": "dmm"})
    await repo.upsert_metadata("GRN-2", tags=["NTR"], raw=nfo, field_sources={"tags": "local_nfo"})
    other: dict[str, dict[str, object]] = {"javdb": {"tags": [ALIAS]}, "dmm": {"tags": ["剧情"]}}
    await repo.upsert_metadata("GRN-3", tags=["NTR"], raw=other, field_sources={"tags": "dmm"})

    assert (await client.delete("genres/mappings", params={"source_name": ALIAS})).status_code == 200

    for number in ("GRN-1", "GRN-2", "GRN-3"):
        assert await _tags(repo, number) == ["NTR"]


async def test_a_record_is_ignored_once_the_tags_were_rewritten(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("GRS-1", tags=[ALIAS, "剧情"])
    await _map(client, action="attr")
    await _converge(repo)
    await repo.upsert_metadata("GRS-1", tags=["剧情", "巨乳"])  # 重刮重写, 不留改动记录

    await _revert_latest(client)

    assert await _tags(repo, "GRS-1") == ["剧情", "巨乳"]


async def test_changing_a_mapping_moves_converged_films_to_the_new_category(
    client: AsyncClient, repo: Repository
) -> None:
    await repo.upsert_metadata("GRC-1", tags=[ALIAS, "剧情"])
    await repo.upsert_metadata("GRC-2", tags=["NTR"])
    await _map(client)
    await _converge(repo)
    assert await _tags(repo, "GRC-1") == ["NTR", "剧情"]

    await _map(client, action="attr")

    assert await _tags(repo, "GRC-1") == ["剧情"]
    assert await _tags(repo, "GRC-2") == ["NTR"]


async def test_revert_brings_back_a_dropped_attribute_tag(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("GRX-1", tags=[ALIAS, "剧情"])
    await _map(client, action="attr")
    await _converge(repo)
    assert await _tags(repo, "GRX-1") == ["剧情"]

    await _revert_latest(client)

    assert sorted(await _tags(repo, "GRX-1")) == sorted([ALIAS, "剧情"])
