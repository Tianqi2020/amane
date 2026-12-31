"""(fork) 跳转页条目跟着原页移除; r18dev 数据包换了就重算."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.performer_flag import service
from amane.performer_flag.kinds import ListSource, SourceActor
from amane.performer_flag.store import ListStore

if TYPE_CHECKING:
    from amane.db.repository import Repository

_SRC = ListSource.NHPEDIA


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[ListStore]:
    s = ListStore(tmp_path / "performer-lists.db")
    yield s
    await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listed", "kept"),
    [
        ([], False),  # 原页与目标页都不在索引里: 条目移除
        (["A"], True),  # 原页还在: 保留
        (["B"], True),  # 原页消失、目标页本身在索引里: 保留
    ],
)
async def test_redirected_entry_follows_the_listed_pages(store: ListStore, listed: list[str], kept: bool) -> None:
    await store.list_pages(_SRC, [(p, p) for p in sorted({"A", *listed})])
    await store.upsert_actors([SourceActor(_SRC, "B", "B", ("B",), "https://example.invalid/b")])
    await store.mark_page(_SRC, "A", "actor", target="B")
    await store.retire_unlisted_pages(_SRC, listed)
    assert [a.key for a in await store.load_actors()] == (["B"] if kept else [])


@pytest.mark.asyncio
async def test_recompute_runs_again_when_the_r18_package_changes(
    repo: Repository, store: ListStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = 1

    async def fingerprint(_: Any) -> int:
        return version

    async def lookup(*_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(service, "r18_fingerprint", fingerprint)
    monkeypatch.setattr(service, "lookup_by_names", lookup)
    r18: Any = object()
    first = await service.recompute(repo, store, r18=r18)
    assert (await service.recompute(repo, store, r18=r18, last_digest=first.digest)).unchanged
    version = 2
    assert not (await service.recompute(repo, store, r18=r18, last_digest=first.digest)).unchanged
