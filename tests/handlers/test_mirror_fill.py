"""(fork) 离线用本机镜像库给存量 r18dev 快照补空的导演 / 系列 / 厂牌; 原来认不出品番的片补一份快照. 不联网."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.r18dev.models import R18Named, R18Person, R18Video, R18VideoDetail
from amane.crawlers.r18dev.repository import R18Repository
from amane.handlers import recompute
from amane.handlers.mirror_fill import fill_from_mirror
from amane.handlers.rule_rerun import reparse_sites


class _Db:
    @asynccontextmanager
    async def session(self) -> AsyncIterator[object]:  # 查询本身换成假的
        yield object()


class _Meta:
    def __init__(self, raw: dict) -> None:
        self.number, self.raw = "XYZ-101", raw


class _Repo:
    def __init__(self, raw: dict) -> None:
        self.meta = _Meta(raw)
        self.replaced: dict = {}

    async def get_metadata(self, metadata_id: int) -> _Meta:
        return self.meta

    async def list_metadata_by_number(self, number: str) -> list:
        return [self.meta]

    async def replace_raw_snapshots(self, updates: dict, merge: Any) -> dict:
        self.replaced.update(updates)
        return {}


class _Sources:
    def __init__(self) -> None:
        self.written: dict[str, dict] = {}

    async def current_movie_raw(self, *args: Any, **kwargs: Any) -> dict:
        return {}

    async def record_observations(self, *, observations: list, **kwargs: Any) -> dict:
        self.written.update({o.key: o.payload for o in observations})
        return {}


def _detail() -> R18VideoDetail:
    return R18VideoDetail(
        video=R18Video(content_id="xyz00101", title_ja="题"),
        label=R18Named(id=5, name_ja="厂牌甲"),
        directors=[R18Person(id=3, name_kanji="导演甲")],
    )


def _patch(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> None:
    async def by_cid(self: R18Repository, content_id: str, number: str, file_duration: object = None):
        return _detail()

    async def by_number(self: R18Repository, number: str, *args: object, **kwargs: object):
        return _detail()

    async def video_rows(self: R18Repository, number: str) -> list[dict]:
        return rows

    monkeypatch.setattr(R18Repository, "get_detail_by_content_id", by_cid)
    monkeypatch.setattr(R18Repository, "get_detail", by_number)
    monkeypatch.setattr(R18Repository, "find_video_rows", video_rows)


async def _run(repo: _Repo, sources: _Sources) -> int:
    return await fill_from_mirror(repo, sources, _Db(), [1])  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_empty_fields_of_a_stored_snapshot_are_filled(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, [])
    old = {"number": "XYZ-101", "title": "题", "external_id": "xyz00101", "publisher": "原厂牌", "label_id": 1}
    repo, sources = _Repo({"r18dev:jp": old}), _Sources()
    assert await _run(repo, sources) == 1
    new = sources.written["r18dev:jp"]
    assert new["directors"] == ["导演甲"]
    assert (new["publisher"], new["label_id"]) == ("原厂牌", 1)  # 原有的值不动
    assert repo.replaced[1]["r18dev:jp"] == new


@pytest.mark.asyncio
async def test_snapshot_judged_as_another_film_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, [])
    old = {"number": "XYZ-101", "external_id": "xyz00101", "_identity": {"state": "excluded"}}
    sources = _Sources()
    assert await _run(_Repo({"r18dev:jp": old}), sources) == 0
    assert sources.written == {}


@pytest.mark.asyncio
async def test_film_only_findable_by_the_padded_number_gets_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, [{"content_id": "7abr101r", "dvd_id": "XYZ-000101"}])
    sources = _Sources()
    assert await _run(_Repo({"javdb": {"number": "XYZ-101"}}), sources) == 1
    assert sorted(sources.written) == ["r18dev:jp", "r18dev:zh_cn"]


@pytest.mark.asyncio
async def test_film_the_old_query_already_saw_is_not_queried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, [{"content_id": "xyz00101", "dvd_id": "XYZ-101"}])
    sources = _Sources()
    assert await _run(_Repo({"javdb": {"number": "XYZ-101"}}), sources) == 0


@pytest.mark.asyncio
async def test_rule_rerun_queries_the_mirror_for_the_pending_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """规则登记带的 ``r18dev_mirror`` 走到离线重算的补项步骤; 没配镜像时跳过."""
    assert "r18dev_mirror" in reparse_sites(["PR425-r18rec"])
    seen: list[list[int]] = []

    async def fill(repo: object, sources: object, r18: object, ids: list[int], **kwargs: object) -> int:
        seen.append(ids)
        return 0

    async def nothing(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(recompute, "fill_from_mirror", fill)
    monkeypatch.setattr(recompute, "reparse_movies", nothing)
    monkeypatch.setattr(recompute, "sync_reparsed", nothing)
    repo = AsyncMock()
    repo.get_metadata_numbers.return_value = {1: "XYZ-101"}
    for r18 in (None, _Db()):
        handler = recompute.RecomputeHandler(repo, AsyncMock(), AsyncMock(), r18_db=r18)  # type: ignore[arg-type]
        await handler._reparse(["r18dev_mirror"], [1], AsyncMock(), AsyncMock(), "run")
    assert seen == [[1]]
