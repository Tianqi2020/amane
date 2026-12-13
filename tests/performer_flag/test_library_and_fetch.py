import time
from collections.abc import Callable
from typing import Any

import pytest

from amane.net.errors import FailureReason, SourceError
from amane.performer_flag.fetch import HostFetcher, PageMissing, SyncStopped
from amane.performer_flag.library import film_from_row
from amane.utils.name_key import match_key


def snapshot(*actors: Any, tags: list[str] | None = None) -> dict[str, Any]:
    return {"actors": list(actors), "tags": tags or []}


def test_film_credits_ignore_old_nfo_and_stale_sources() -> None:
    raw = {
        "javbus": snapshot("那々未", {"name": "松嶋ナナミ"}),
        "local_nfo": snapshot("旧NFOだけの人"),
        "dmm": {**snapshot("花沢ひまり", tags=["ニューハーフ", "巨乳"]), "_stale": {"reason": "failed"}},
        "r18dev:jp": snapshot(tags=["女装・男の娘"]),
    }
    film = film_from_row(1, "REAL-923", raw)
    assert film.web_names == frozenset({match_key("那々未"), match_key("松嶋ナナミ")})
    assert film.dmm_names == ("女装・男の娘",)  # 过期的 dmm 快照不算
    assert film.key == "real:923"


def test_film_without_sources_has_no_evidence() -> None:
    film = film_from_row(1, "ZZZ-001", None)
    assert film.web_names == frozenset()
    assert film.dmm_names == ()


class FakeWeb:
    """只当 ``HttpClient.web_client`` 的门键用."""


class FakeClient:
    def __init__(self, handler: Callable[[str], Any]) -> None:
        self.web_client = FakeWeb()
        self._handler = handler
        self.calls: list[tuple[str, float]] = []

    async def get_json(self, url: str, **_: Any) -> Any:
        self.calls.append((url, time.monotonic()))
        return self._handler(url)

    async def get_bytes(self, url: str, **_: Any) -> bytes:
        self.calls.append((url, time.monotonic()))
        return self._handler(url)


@pytest.mark.asyncio
async def test_requests_to_one_host_are_serialised_at_the_minimum_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.crawlers.host_gate.INTERVAL_SCALE", 1.0)
    client = FakeClient(lambda url: [])
    fetcher = HostFetcher(client, "h.example", interval=0.05)  # type: ignore[arg-type]
    await fetcher.json("https://h.example/a")
    await fetcher.json("https://h.example/b")
    await fetcher.json("https://h.example/c")
    stamps = [t for _, t in client.calls]
    assert stamps[1] - stamps[0] >= 0.045
    assert stamps[2] - stamps[1] >= 0.045
    assert fetcher.requests == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429])
async def test_blocked_status_stops_immediately_without_retry(status: int) -> None:
    def boom(url: str) -> Any:
        raise SourceError(FailureReason.HTTP_ERROR, http_status=status, url=url)

    client = FakeClient(boom)
    fetcher = HostFetcher(client, "h.example", interval=0.0)  # type: ignore[arg-type]
    with pytest.raises(SyncStopped) as info:
        await fetcher.json("https://h.example/a")
    assert info.value.status == status
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_challenge_page_stops() -> None:
    client = FakeClient(lambda url: b"<html><title>Just a moment...</title></html>")
    fetcher = HostFetcher(client, "h.example", interval=0.0)  # type: ignore[arg-type]
    with pytest.raises(SyncStopped):
        await fetcher.text("https://h.example/a", encoding="utf-8")


@pytest.mark.asyncio
async def test_missing_page_is_not_a_stop() -> None:
    def gone(url: str) -> Any:
        raise SourceError(FailureReason.HTTP_ERROR, http_status=404, url=url)

    fetcher = HostFetcher(FakeClient(gone), "h.example", interval=0.0)  # type: ignore[arg-type]
    with pytest.raises(PageMissing):
        await fetcher.text("https://h.example/a", encoding="utf-8")
