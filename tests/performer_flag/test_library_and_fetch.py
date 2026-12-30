import asyncio
import json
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


REAL_923 = {
    "dmm": snapshot("木下ひまり（花沢ひまり）", tags=["ニューハーフ"]),
    "r18dev:jp": snapshot("木下ひまり（花沢ひまり）"),
    "javlibrary": snapshot("花沢ひまり"),
    "javbus": snapshot("那々未", "花沢ひまり"),
    "local_nfo": snapshot("那々未", "木下ひまり"),
}


def test_official_credits_win_over_crowd_sourced_names() -> None:
    """REAL-923: DMM / r18dev 署名只有木下ひまり; 那々未只有 javbus 列出, 不当署名, 只记为未证实."""
    film = film_from_row(327, "REAL-923", REAL_923)
    assert film.web_names == frozenset({match_key("木下ひまり"), match_key("花沢ひまり")})
    assert match_key("那々未") not in film.web_names
    assert film.unofficial_names == {match_key("那々未"): ("javbus",)}


def test_bracketed_credit_is_split_into_main_name_and_alias() -> None:
    film = film_from_row(1, "ABC-001", {"dmm": snapshot("木下ひまり（花沢ひまり）")})
    assert film.web_names == frozenset({match_key("木下ひまり"), match_key("花沢ひまり")})
    assert film.web_writings[match_key("木下ひまり")] == "木下ひまり"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 括号里的名字只在括号里出现: 记下它跟的主名
        ({"sougouwiki_film": snapshot("紗々原ゆり(りょうこ)")}, {"りょうこ": {"紗々原ゆり"}}),
        ({"dmm": snapshot("木下ひまり（花沢ひまり）")}, {"花沢ひまり": {"木下ひまり"}}),
        # 同一名字在别的站当主名署过: 不算只在括号里
        ({"dmm": snapshot("木下ひまり（花沢ひまり）"), "wayback_dmm": snapshot("花沢ひまり")}, {}),
        # 没有括号: 没有
        ({"javbus": snapshot("那々未")}, {}),
        # 只看用到的那一类来源: 有官方署名时, 众包站的括号写法不记
        ({"dmm": snapshot("木下ひまり"), "javbus": snapshot("那々未(ななみ)")}, {}),
    ],
)
def test_bracket_only_names_remember_their_main_name(raw: dict[str, Any], expected: dict[str, set[str]]) -> None:
    film = film_from_row(1, "ABC-001", raw)
    assert film.bracket_mains == {
        match_key(name): frozenset(match_key(m) for m in mains) for name, mains in expected.items()
    }


def test_without_official_credits_any_non_nfo_site_counts() -> None:
    film = film_from_row(1, "ABC-001", {"javbus": snapshot("那々未"), "local_nfo": snapshot("別人")})
    assert film.web_names == frozenset({match_key("那々未")})
    assert film.unofficial_names == {}


def test_film_without_sources_has_no_evidence() -> None:
    film = film_from_row(1, "ZZZ-001", None)
    assert film.web_names == frozenset()
    assert film.dmm_names == ()


class FakeWeb:
    """只当 ``HttpClient.web_client`` 的门键用."""

    exit_router = None


class FakeResponse:
    def __init__(self, value: Any) -> None:
        self._value = value

    @property
    def content(self) -> bytes:  # (fork) 页面给原始字节, JSON 给对象
        return self._value if isinstance(self._value, bytes) else json.dumps(self._value).encode()


class FakeClient:
    def __init__(self, handler: Callable[[str], Any]) -> None:
        self.web_client = FakeWeb()
        self._handler = handler
        self.calls: list[tuple[str, float]] = []
        self.max_attempts: list[int | None] = []
        self.rotate: list[bool] = []

    async def request(
        self, method: str, url: str, *, max_attempts: int | None = None, rotate_on_block: bool = True, **_: Any
    ) -> FakeResponse:
        assert method == "GET"
        self.calls.append((url, time.monotonic()))
        self.max_attempts.append(max_attempts)
        self.rotate.append(rotate_on_block)
        return FakeResponse(self._handler(url))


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
@pytest.mark.parametrize("status", [403, 429, 503, 408, 504])
async def test_blocked_status_stops_immediately_without_retry(status: int) -> None:
    def boom(url: str) -> Any:
        raise SourceError(FailureReason.HTTP_ERROR, http_status=status, url=url)

    client = FakeClient(boom)
    fetcher = HostFetcher(client, "h.example", interval=0.0)  # type: ignore[arg-type]
    with pytest.raises(SyncStopped) as info:
        await fetcher.json("https://h.example/a")
    assert info.value.status == status
    assert len(client.calls) == 1
    assert client.max_attempts == [1]  # 网络栈不得对这些状态 / 连接错误退避重试
    assert client.rotate == [False]  # 也不得换指纹重发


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


def test_recompute_lock_is_per_event_loop() -> None:
    """各事件循环各一把锁: 换了循环再争用不会 RuntimeError (模块级 asyncio.Lock 会绑定第一次争用的循环)."""
    from amane.performer_flag.service import _recompute_lock

    async def contend() -> int:
        order: list[int] = []

        async def hold(i: int) -> None:
            async with _recompute_lock():
                order.append(i)
                await asyncio.sleep(0)

        await asyncio.gather(hold(1), hold(2))
        return len(order)

    assert asyncio.run(contend()) == 2
    assert asyncio.run(contend()) == 2
