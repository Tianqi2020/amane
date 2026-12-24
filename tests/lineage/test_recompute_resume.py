"""(fork) 停机后放回队列的重算任务接着上次的运行."""

from typing import TYPE_CHECKING

import pytest

from amane.lineage import recompute as store_api
from amane.lineage.store import LineageStore

if TYPE_CHECKING:
    from pathlib import Path

_PARAMS: dict[str, object] = {"scope": "all", "run_id": None, "metadata_count": 0}


async def _save(store: LineageStore, run_id: str, state: str, done: int, **extra: object) -> None:
    await store_api.save_run(
        store,
        run_id=run_id,
        scope="all",
        params={**_PARAMS, **extra},
        state=state,
        total=8,
        done=done,
        counts={"done": done},
        last_id=done,
        task_id=7,
    )


@pytest.mark.asyncio
async def test_only_the_latest_unfinished_run_with_the_same_params_is_resumed(tmp_path: Path) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    try:
        await _save(store, "a", "running", 0)
        await _save(store, "a", "interrupted", 4, processes_used=2)
        assert await store_api.unfinished_run_of(store, 7, _PARAMS) == "a"
        run = await store_api.get_run(store, "a")
        assert run is not None and run["done"] == run["counts"]["done"] == 4  # 接上后从这里往下数
        assert await store_api.unfinished_run_of(store, 7, {**_PARAMS, "scope": "stale"}) is None
        assert await store_api.unfinished_run_of(store, 8, _PARAMS) is None
        await _save(store, "a", "done", 8, processes_used=2)
        assert await store_api.unfinished_run_of(store, 7, _PARAMS) is None
    finally:
        await store.close()
