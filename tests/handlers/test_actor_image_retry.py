"""演员头像没下到后按退避补下: 只取图, 不请求资料站. 网址与名字全部虚构."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from amane.aggregate.actor_avatar import order_avatars, prune_xslist
from amane.config import HotSettings
from amane.db.models import Actor
from amane.db.repo_types import WriteMode
from amane.enums import ActorField
from amane.handlers import actor_image_retry, actor_retry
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
        self.broken: set[str] = set()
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

    async def unusable_urls(self, urls):
        return {u for u in urls if u in self.broken}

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


@pytest.mark.parametrize("paused", [True, False])
async def test_the_scheduler_does_nothing_while_the_queue_is_paused(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, paused: bool
) -> None:
    await _actor(repo, "架空甲子", [URL])
    store = FakeStore()
    sources = SimpleNamespace(resource_fetch_history=store.fetch_history)
    monkeypatch.setattr(actor_retry.sources_runtime, "get_store", lambda: sources)
    scheduler = ActorRetryScheduler(
        repo,
        HotSettings,
        lambda: paused,
        get_images=lambda: (store, AsyncMock()),  # type: ignore[arg-type, return-value]
    )
    await scheduler.tick()
    assert bool(store.asked) is not paused


async def test_a_list_changed_during_the_round_is_not_overwritten(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor_id = await _actor(repo, "架空甲子", [URL, "https://img.example.test/old.jpg"])
    newer = [URL, "https://img.example.test/new.jpg"]

    class Rescraped(FakeStore):
        async def acquire(self, url, client, *, kind, size_policy, recheck_hours=None):
            await repo.update_actor(actor_id, mode=WriteMode.AUTO, image_urls=newer)
            return await super().acquire(url, client, kind=kind, size_policy=size_policy, recheck_hours=recheck_hours)

    async def reversed_order(urls, _store):
        return list(reversed(urls))

    monkeypatch.setattr(actor_image_retry, "order_avatars", reversed_order)

    assert await _run(repo, Rescraped()) == 1

    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.image_urls == newer


async def test_a_failure_that_leaves_no_record_backs_off(repo: Repository) -> None:
    await _actor(repo, "架空甲子", [URL])
    store = FakeStore(ok=False)
    unrecorded: dict[str, tuple[int, datetime]] = {}
    asked: list[int] = []
    for hours in (0, 0.5, 1, 6, 7, 31, 100):
        await retry_missing_avatars(
            repo,
            store,  # type: ignore[arg-type]
            AsyncMock(),
            HotSettings(),
            history=store.fetch_history,
            now=NOW + timedelta(hours=hours),
            sleep=AsyncMock(),
            unrecorded=unrecorded,
        )
        asked.append(len(store.asked))
    assert asked == [1, 1, 2, 2, 3, 4, 4]


# (fork) xslist 头像: 只在别的站没有够大的时候取

XSLIST = "https://xslist.org/kojav/model2/0/1.jpg"


class SizedStore(FakeStore):
    """``files``: 已下到的网址 -> 本地文件."""

    def __init__(self, files: dict[str, Path], history: dict[str, list[dict[str, object]]] | None = None) -> None:
        super().__init__(history)
        self.files = files
        self.rows = set(files)

    async def resolve(self, url):
        return self.files.get(url)


def _picture(path: Path, width: int, height: int) -> Path:
    Image.new("RGB", (width, height)).save(path)
    return path


@pytest.mark.parametrize(("side", "expected"), [(400, []), (399, [XSLIST])])
async def test_xslist_only_when_nothing_large_enough(
    repo: Repository, tmp_path: Path, side: int, expected: list[str]
) -> None:
    await _actor(repo, "架空一", [URL, XSLIST])
    store = SizedStore({URL: _picture(tmp_path / "a.jpg", side, side)})

    await _run(repo, store)

    assert [url for url, _ in store.asked] == expected


@pytest.mark.parametrize(("hours", "expected"), [(2, [XSLIST]), (0.5, [])])
async def test_xslist_403_backs_off_and_retries(repo: Repository, hours: float, expected: list[str]) -> None:
    await _actor(repo, "架空二", [XSLIST])
    store = SizedStore({}, {XSLIST: [_failed(403, hours)]})

    await _run(repo, store)

    assert [url for url, _ in store.asked] == expected


@pytest.mark.parametrize(
    ("other", "mine", "first"),
    [(None, (125, 125), XSLIST), ((300, 300), (250, 374), XSLIST), ((400, 400), (250, 374), URL)],
)
async def test_order_puts_xslist_first_only_when_larger(
    tmp_path: Path, other: tuple[int, int] | None, mine: tuple[int, int], first: str
) -> None:
    files = {XSLIST: _picture(tmp_path / "x.jpg", *mine)}
    if other is not None:
        files[URL] = _picture(tmp_path / "a.jpg", *other)

    ordered = await order_avatars([URL, XSLIST] if other else [XSLIST], SizedStore(files))  # type: ignore[arg-type]

    assert ordered[0] == first
    assert sorted(ordered) == sorted(files)


async def test_order_keeps_other_sites_order(tmp_path: Path) -> None:
    second = "https://img.example.test/b.jpg"
    store = SizedStore({second: _picture(tmp_path / "b.jpg", 500, 500)})

    assert await order_avatars([XSLIST, URL, second], store) == [URL, second, XSLIST]  # type: ignore[arg-type]


async def test_prune_drops_unneeded_xslist_url_only_when_not_downloaded(tmp_path: Path) -> None:
    large = {URL: _picture(tmp_path / "a.jpg", 400, 400)}

    assert await prune_xslist([URL, XSLIST], SizedStore(large)) == [URL]  # type: ignore[arg-type]
    held = {**large, XSLIST: _picture(tmp_path / "x.jpg", 125, 125)}
    assert await prune_xslist([URL, XSLIST], SizedStore(held)) == [URL, XSLIST]  # type: ignore[arg-type]
    assert await prune_xslist([URL, XSLIST], SizedStore({})) == [URL, XSLIST]  # type: ignore[arg-type]
