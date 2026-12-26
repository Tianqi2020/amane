"""演员头像没下到后按退避补下: 只取图, 不请求资料站. 网址与名字全部虚构."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import HotSettings
from amane.db.models import Actor
from amane.enums import ActorField
from amane.handlers.actor_image_retry import BATCH, retry_missing_avatars
from amane.handlers.actor_retry import ActorRetryScheduler

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

NOW = datetime(2026, 1, 10, tzinfo=UTC)
URL = "https://img.example.test/a.jpg"


class FakeStore:
    """只实现补图用到的几样: 哪些网址有图、取图、来源库里的下载记录."""

    def __init__(self, history: dict[str, list[dict[str, object]]] | None = None, *, ok: bool = True) -> None:
        self.rows: set[str] = set()
        self.history = history or {}
        self.ok = ok
        self.asked: list[tuple[str, float | None]] = []

    async def rows_for(self, urls):
        return {u: object() for u in urls if u in self.rows}

    async def acquire(self, url, client, *, kind, size_policy, recheck_hours=None):
        self.asked.append((url, recheck_hours))
        if not self.ok:
            return None
        self.rows.add(url)
        return None if not self.ok else url

    async def resolve(self, url):
        return None

    async def fetch_history(self, url):
        return self.history.get(url, [])


def _failed(status: int | None, hours_ago: float, **detail: object) -> dict[str, object]:
    return {
        "outcome": "http_error",
        "http_status": status,
        "fetched_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "detail": {"download": "failed", **detail},
    }


async def _actor(repo: Repository, name: str, urls: list[str], locked: list[str] | None = None) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=name, image_urls=urls, locked_fields=locked or [])
        session.add(actor)
        await session.commit()
        assert actor.id is not None
        return actor.id


async def _run(repo: Repository, store: FakeStore, **kwargs: object) -> int:
    return await retry_missing_avatars(
        repo,
        store,  # type: ignore[arg-type]
        AsyncMock(),
        HotSettings(),
        history=store.fetch_history,
        now=NOW,
        sleep=AsyncMock(),
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("records", "asked"),
    [
        ([_failed(429, 2)], True),
        ([_failed(503, 2)], True),
        ([_failed(None, 2)], True),
        ([_failed(429, 0.5)], False),
        ([_failed(429, 9), _failed(429, 2)], False),
        ([_failed(429, 9), _failed(429, 7)], True),
        ([_failed(429, 100)] * 4, False),
        ([_failed(404, 100)], False),
        ([{"outcome": "not_image", "http_status": 200, "fetched_at": NOW.isoformat(), "detail": {}}], False),
    ],
    ids=["429", "5xx", "timeout", "too_soon", "second_wait", "second_due", "used_up", "404", "not_image"],
)
async def test_only_temporary_failures_are_retried_with_backoff(
    repo: Repository, records: list[dict[str, object]], asked: bool
) -> None:
    await _actor(repo, "架空甲子", [URL])
    store = FakeStore({URL: records})
    await _run(repo, store)
    assert bool(store.asked) is asked


async def test_an_image_wrongly_refused_as_watermarked_is_tried_again(repo: Repository) -> None:
    avatar, cover = "https://c0.jdbstatic.com/avatars/ab/x.jpg", "https://c0.jdbstatic.com/covers/ab/x.jpg"
    await _actor(repo, "架空甲子", [avatar])
    await _actor(repo, "架空乙美", [cover])
    stamp = {
        "outcome": "suspect_rejected",
        "http_status": 200,
        "fetched_at": NOW.isoformat(),
        "detail": {"suspect": "stamp"},
    }
    store = FakeStore({avatar: [stamp] * 4, cover: [stamp]})
    await _run(repo, store)
    assert store.asked == [(avatar, 0)]


async def test_locked_or_already_downloaded_images_are_left_alone(repo: Repository) -> None:
    await _actor(repo, "架空甲子", [URL], [str(ActorField.IMAGE_URLS)])
    await _actor(repo, "架空乙美", ["https://img.example.test/b.jpg"])
    store = FakeStore()
    store.rows.add("https://img.example.test/b.jpg")
    await _run(repo, store)
    assert not store.asked


async def test_one_round_is_capped_and_alternates_between_hosts(repo: Repository) -> None:
    for index in range(BATCH + 5):
        await _actor(repo, f"架空{index}", [f"https://a.example.test/{index}.jpg"])
    await _actor(repo, "架空末", ["https://b.example.test/x.jpg"])
    store = FakeStore(ok=False)
    await _run(repo, store)
    assert len(store.asked) == BATCH
    assert store.asked[1][0] == "https://b.example.test/x.jpg"


async def test_the_scheduler_does_nothing_while_the_queue_is_paused(repo: Repository, tmp_path: Path) -> None:
    await _actor(repo, "架空甲子", [URL])
    store = FakeStore()
    scheduler = ActorRetryScheduler(
        repo,
        HotSettings,
        lambda: True,
        get_images=lambda: (store, AsyncMock()),  # type: ignore[arg-type, return-value]
    )
    await scheduler.tick()
    assert not store.asked
