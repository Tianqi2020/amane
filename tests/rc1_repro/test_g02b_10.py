"""G02b-10: 镜像补数据不应因某部片 ``raw`` 里没有某个站键而 KeyError.

``current.get(key) or raw[key]`` 只有在来源库给出假值载荷 (``{}``) 且 ``raw`` 里没有这个键时才会抛. 用真的来源库 (临时目录) 走写入口:
写一条空结果和一条只有内部标记的结果, 再跑补数据."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from amane.handlers.mirror_fill import fill_from_mirror
from amane.aggregate.models import SiteObservation
from amane.sources.store import SOURCES_DB_NAME, SourcesStore

from ..handlers.test_mirror_fill import _Db, _Repo


@pytest.mark.asyncio
async def test_empty_stored_snapshots_do_not_break_the_batch(tmp_path: Path) -> None:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    now = datetime.now(UTC)
    empties: list[dict[str, Any]] = [{}, {"number": "XYZ-101", "source_url": "u", "_stale": {"at": "x"}}]
    try:
        for index, payload in enumerate(empties):
            key = ("r18dev:jp", "r18dev:zh_cn")[index]
            await store.record_observations(
                subject_kind="movie",
                subject_key="XYZ-101",
                metadata_id=1,
                observations=[SiteObservation(key=key, payload=payload, detail_url=None, fetched_at=now)],
            )
        current = await store.current_movie_raw(1, "XYZ-101")
        assert all(current.values()), current
        repo = _Repo({})
        repo.meta.raw = {}

        class Mirror(_Db):
            pass

        async def newly_found(*_: object) -> dict[str, dict[str, Any]]:
            return {}

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("amane.handlers.mirror_fill._newly_found", newly_found)
            assert await fill_from_mirror(repo, store, Mirror(), [1]) == 0  # type: ignore[arg-type]
    finally:
        await store.close()
