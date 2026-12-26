"""(fork) 演员版「查无」记忆 (``sources/actor_answers.py``): 什么样的「没有」可以沿用, 同一任务沿用自己已写的结果."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.aggregate.models import FetchAttempt, SiteObservation
from amane.sources import SOURCES_DB_NAME, SourcesStore, actor_answers
from amane.sources.actor_answers import (
    ActorAnswer,
    answers_of_task,
    asked_keys,
    decode_asked,
    encode_asked,
    load_actor_answers,
    miss_ttl,
    still_missing,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

_NOW = datetime(2026, 12, 20, tzinfo=UTC)
_ASKED = frozenset({"name:虚构花子", "name:虚构别名"})
_ONE = frozenset({"name:虚构花子"})


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    found = SourcesStore(tmp_path / SOURCES_DB_NAME)
    yield found
    await found.close()


def _miss(days: float = 1, asked: frozenset[str] | None = _ASKED) -> ActorAnswer:
    return ActorAnswer("miss", _NOW - timedelta(days=days), asked)


@pytest.mark.parametrize(
    ("answer", "keys", "max_age", "site", "expected"),
    [
        pytest.param(_miss(), _ASKED, 30, "minnano", True, id="最近一次没有"),
        pytest.param(None, _ASKED, 30, "minnano", False, id="没问过"),
        pytest.param(ActorAnswer("error", _NOW, _ASKED), _ASKED, 30, "minnano", False, id="没有之后出过错"),
        pytest.param(ActorAnswer("hit", _NOW), _ASKED, 30, "minnano", False, id="没有之后取到过"),
        pytest.param(_miss(30), _ASKED, 30, "minnano", False, id="刚好到期"),
        pytest.param(_miss(29), _ASKED, 0, "minnano", True, id="设置为0按30天"),
        pytest.param(_miss(31), _ASKED, 0, "minnano", False, id="设置为0仍会到期"),
        pytest.param(_miss(), _ASKED | {"name:新名"}, 30, "minnano", False, id="多一个名字"),
        pytest.param(_miss(), _ONE, 30, "minnano", True, id="少一个名字"),
        pytest.param(_miss(asked=None), _ASKED, 30, "minnano", True, id="旧记录"),
        pytest.param(_miss(asked=None), _ASKED | {"id:fanza:1"}, 30, "dmm", False, id="旧记录但现在有编号"),
        pytest.param(
            _miss(asked=None), _ASKED | {"url:https://x.invalid/1"}, 30, "minnano", False, id="旧记录但有网址"
        ),
    ],
)
def test_still_missing(
    answer: ActorAnswer | None, keys: frozenset[str], max_age: int, site: str, expected: bool
) -> None:
    assert still_missing(answer, keys, now=_NOW, ttl=miss_ttl(max_age), site=site) is expected


def test_invalidated_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(actor_answers.ACTOR_ANSWERS_INVALID_BEFORE, "minnano", _NOW.isoformat())
    assert not still_missing(_miss(), _ASKED, now=_NOW, ttl=miss_ttl(30), site="minnano")
    assert still_missing(_miss(), _ASKED, now=_NOW, ttl=miss_ttl(30), site="avbase")


def test_asked_keys_by_site() -> None:
    ids = {"fanza": "1", "tmdb": "2"}
    assert asked_keys("minnano", ["甲"], ids, "https://x.invalid/1") == {"name:甲", "url:https://x.invalid/1"}
    assert asked_keys("dmm", ["甲"], ids, None) == {"name:甲", "id:fanza:1"}
    assert asked_keys("tmdb", [], ids, None) == {"id:tmdb:2"}


@pytest.mark.parametrize("note", [None, "", "随手写的", "[1]", '{"asked": "甲"}', '{"asked": [1]}', '{"other": []}'])
def test_decode_asked_rejects_other_notes(note: str | None) -> None:
    assert decode_asked(note) is None


def test_asked_round_trip() -> None:
    assert decode_asked(encode_asked(_ASKED)) == _ASKED


async def _write(
    store: SourcesStore, task_id: int, at: datetime, *, hit: str | None = None, miss: str | None = None
) -> None:
    observations = (
        [SiteObservation(key=hit, payload={"name": "虚构花子"}, detail_url=None, fetched_at=at, pages=[])]
        if hit
        else []
    )
    attempts = [FetchAttempt(miss, "miss", at, reason="not_found", note=encode_asked(_ASKED))] if miss else []
    await store.record_observations(
        subject_kind="actor", subject_key="7", actor_id=7, task_id=task_id, observations=observations, attempts=attempts
    )


@pytest.mark.asyncio
async def test_latest_result_wins(store: SourcesStore) -> None:
    await _write(store, 1, _NOW - timedelta(days=2), miss="minnano")
    await _write(store, 1, _NOW - timedelta(days=2), miss="avbase")
    await _write(store, 2, _NOW - timedelta(days=1), hit="avbase")
    found = (await load_actor_answers(store, [7]))[7]
    assert (found["minnano"].outcome, found["minnano"].asked) == ("miss", _ASKED)
    assert found["avbase"].outcome == "hit"
    assert await load_actor_answers(store, [8]) == {}
    assert set(await load_actor_answers(store)) == {7}


@pytest.mark.asyncio
async def test_answers_of_task_ignores_older_task_with_same_number(store: SourcesStore) -> None:
    created = _NOW - timedelta(hours=1)
    await _write(store, 5, created - timedelta(days=9), hit="gfriends", miss="wikipedia")  # 同号旧任务
    await _write(store, 5, _NOW, hit="minnano", miss="avbase")
    await _write(store, 6, _NOW, hit="javdb")
    found = await answers_of_task(store, 7, 5, created.replace(tzinfo=None))
    assert set(found.snapshots) == {"minnano"}
    assert found.misses == {"avbase"}

    # 内容没变时本任务只写了 snapshot_seen, 也算取到过
    await _write(store, 8, _NOW, hit="gfriends")
    seen = await answers_of_task(store, 7, 8, created.replace(tzinfo=None))
    assert seen.snapshots == {"gfriends": {"name": "虚构花子"}}
