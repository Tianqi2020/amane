"""(fork) 第 14 批: 离线重算逐片结果、成果清单「需要重写的 NFO」表的服务端排序 (默认顺序不变, 升降序, 非法值 422, 翻页接得上)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.db.models import Metadata
from amane.library import fsops
from amane.library.outputs import OutputQuery, OutputsStore, output_owner, set_outputs
from amane.lineage import recompute as store_api

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _col(client: AsyncClient, url: str, key: str, **params: Any) -> list[Any]:
    resp = await client.get(url, params=params)
    assert resp.status_code == 200, resp.text
    return [i[key] for i in resp.json()["items"]]


async def _movie(app: FastAPI, number: str) -> int:
    async with app.state.runtime.repo._write_session() as session:
        row = Metadata(number=number)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


async def test_recompute_results_sort(client: AsyncClient, app: FastAPI, stop_worker: None) -> None:
    store = app.state.runtime.lineage_store
    specs = [
        ("SRT-001", "same", []),
        ("SRT-002", "failed", []),
        ("SRT-003", "differs", ["title"]),
        ("SRT-004", "needs_model", []),
        ("SRT-005", "differs", ["tags"]),
    ]
    rows = []
    for number, status, fields in specs:
        metadata_id = await _movie(app, number)
        row = store_api.result_row(run_id="rs", metadata_id=metadata_id, number=number, variant="", status=status)
        rows.append({**row, "changed_fields": str(fields).replace("'", '"')})
    await store_api.save_run(
        store, run_id="rs", scope="all", params={}, state="done", total=5, done=5, counts={}, last_id=1, task_id=None
    )
    await store_api.save_results(store, rows)
    url = "recompute/runs/rs/results"

    default = await _col(client, url, "number")
    assert default == [f"SRT-00{i}" for i in range(1, 6)]
    assert await _col(client, url, "number", sort="number", order="desc") == default[::-1]
    # 状态按语义顺序 (differs, needs_model, failed, same), 同状态按番号破平
    assert await _col(client, url, "number", sort="status") == ["SRT-003", "SRT-005", "SRT-004", "SRT-002", "SRT-001"]
    assert await _col(client, url, "number", sort="status", order="desc") == [
        "SRT-001",
        "SRT-002",
        "SRT-004",
        "SRT-003",
        "SRT-005",
    ]
    # 变了的字段先按个数再按字段键文本: [] < ["tags"] < ["title"]
    assert await _col(client, url, "number", sort="changed_fields") == [
        "SRT-001",
        "SRT-002",
        "SRT-004",
        "SRT-005",
        "SRT-003",
    ]
    first = await _col(client, url, "number", sort="status", page_size=2)
    second = await _col(client, url, "number", sort="status", page_size=2, page=2)
    third = await _col(client, url, "number", sort="status", page_size=2, page=3)
    assert first + second + third == await _col(client, url, "number", sort="status")
    assert (await client.get(url, params={"sort": "bogus"})).status_code == 422
    assert (await client.get(url, params={"sort": "number", "order": "up"})).status_code == 422


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


async def test_outputs_stale_sort(client: AsyncClient, store: OutputsStore, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    names = [("c.nfo", "N-3", '["title"]'), ("a.nfo", "N-1", '["tags"]'), ("b.nfo", "N-2", "[]")]
    for name, number, _ in names:
        path = root / name
        with output_owner(metadata_id=1):
            fsops.create(path, lambda p=path: p.write_text("x"), library_root=root)
    ids = {Path(r["path"]).name: r["id"] for r in store.list_rows(OutputQuery(kind="nfo"), limit=10)[0]}
    store.save_staleness(
        [(ids[name], "2026-12-17T00:00:00Z", None, "stale_values", fields, None) for name, _n, fields in names]
    )

    def listing(**params: Any):
        return _col(client, "outputs/stale", "path", **params)

    def base(paths: list[str]) -> list[str]:
        return [Path(p).name for p in paths]

    default = base(await listing())
    assert default == ["c.nfo", "a.nfo", "b.nfo"]  # id 升序 (创建顺序)
    assert base(await listing(sort="path")) == ["a.nfo", "b.nfo", "c.nfo"]
    assert base(await listing(sort="path", order="desc")) == ["c.nfo", "b.nfo", "a.nfo"]
    assert base(await listing(sort="fields")) == ["b.nfo", "a.nfo", "c.nfo"]
    assert base(await listing(sort="fields", order="desc")) == ["c.nfo", "a.nfo", "b.nfo"]
    first = base(await listing(sort="path", limit=1))
    rest = base(await listing(sort="path", offset=1))
    assert first + rest == base(await listing(sort="path"))
    assert (await client.get("outputs/stale", params={"sort": "bogus"})).status_code == 422
    assert (await client.get("outputs/stale", params={"sort": "path", "order": "up"})).status_code == 422
