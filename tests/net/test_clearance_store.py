"""(fork) 过盾 clearance 跨重启保留: 只对打开的来源; cookie 全部是假值."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from amane.net.backends import persisted_clearance_scopes
from amane.net.browser import _CLEARANCE_MAX_AGE_S, SolverBackend
from amane.net.clearance_store import CLEARANCE_FILE, ClearanceStore

if TYPE_CHECKING:
    from pathlib import Path

UA = "Mozilla/5.0 (Macintosh; rv:150.0) Gecko/20100101 Firefox/150.0"
CHALLENGE = "<html><script>window._cf_chl_opt = {};</script>Just a moment...</html>"
NOW = 1_800_000_000.0


class _Web:
    """不支持会话的 solver: 每次页面请求都给一个假的 cf_clearance."""

    def __init__(self, expires: float | None = None) -> None:
        self.expires = expires
        self.solved = 0

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        payload = kwargs["json"]
        if payload["cmd"] != "request.get":
            body: dict[str, Any] = {"status": "error", "message": "unsupported"}
            return _Response(400, body)
        self.solved += 1
        cookie = {"name": "cf_clearance", "value": "fake-value", "domain": ".example.org"}
        if self.expires is not None:
            cookie["expires"] = self.expires  # type: ignore[assignment]
        solution = {"response": "<html>solved</html>", "status": 200, "userAgent": UA, "cookies": [cookie]}
        return _Response(200, {"status": "ok", "solution": solution})


class _Response:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code = status
        self.text = json.dumps(body)

    def json(self) -> Any:
        return json.loads(self.text)


class _Refusing(_Web):
    """过不了盾的 solver: 直连被拒后拿不到新的 clearance."""

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        if kwargs["json"]["cmd"] == "request.get":
            return _Response(200, {"status": "error", "message": "challenge not solved"})
        return await super().request(method, url, **kwargs)


class _Fetcher:
    def __init__(self, *results: tuple[int, str]) -> None:
        self.results = list(results)
        self.cookies: list[dict[str, str]] = []

    async def __call__(self, url: str, ua: str, cookies: Any, *args: Any) -> tuple[int, str]:
        self.cookies.append(dict(cookies))
        return self.results.pop(0)


def _solver(path: Path, web: _Web, fetcher: _Fetcher, *, now: float = NOW) -> SolverBackend:
    return SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type,return-value]
        url="http://solver.test:8191",
        default_timeout=1000,
        reuse_clearance=True,
        clearance_fetcher=fetcher,
        clearance_store=ClearanceStore(path, {"xslist"}, wall_clock=lambda: now),
    )


async def _solve(path: Path, scope: str, **web: Any) -> None:
    await _solver(path, _Web(**web), _Fetcher()).get_page("https://example.org/a", scope=scope)


def test_only_declared_sources_ask_to_keep_their_clearance() -> None:
    assert persisted_clearance_scopes() == {"xslist", "surugaya", "avwikidb"}


@pytest.mark.asyncio
async def test_clearance_is_reused_after_a_restart(tmp_path: Path) -> None:
    path = tmp_path / CLEARANCE_FILE
    await _solve(path, "xslist")
    web, fetcher = _Web(), _Fetcher((200, "<html>direct</html>"))

    page = await _solver(path, web, fetcher, now=NOW + 60).get_page("https://example.org/b", scope="xslist")

    assert page == ("<html>direct</html>", None)
    assert web.solved == 0 and fetcher.cookies == [{"cf_clearance": "fake-value"}]


@pytest.mark.asyncio
async def test_javlibrary_clearance_is_neither_written_nor_loaded(tmp_path: Path) -> None:
    path = tmp_path / CLEARANCE_FILE
    await _solve(path, "javlibrary")
    assert not path.exists()

    entry = {"cookies": [], "user_agent": UA, "obtained_at": NOW, "expires_at": None}
    path.write_text(json.dumps({"javlibrary": entry}), encoding="utf-8")
    assert _solver(path, _Web(), _Fetcher()).has_clearance("javlibrary") is False


@pytest.mark.parametrize(
    ("expires", "later"),
    [(None, _CLEARANCE_MAX_AGE_S + 1), (NOW + 60, 120)],
    ids=["放太久", "到期"],
)
@pytest.mark.asyncio
async def test_stale_clearance_is_not_loaded(tmp_path: Path, expires: float | None, later: float) -> None:
    path = tmp_path / CLEARANCE_FILE
    await _solve(path, "xslist", expires=expires)

    assert _solver(path, _Web(), _Fetcher(), now=NOW + later).has_clearance("xslist") is False
    assert json.loads(path.read_text(encoding="utf-8")) == {}


@pytest.mark.asyncio
async def test_rejected_clearance_is_removed_from_the_file(tmp_path: Path) -> None:
    path = tmp_path / CLEARANCE_FILE
    await _solve(path, "xslist")
    solver = _solver(path, _Refusing(), _Fetcher((403, CHALLENGE)))

    await solver.get_page("https://example.org/b", scope="xslist")

    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_unreadable_file_is_ignored(tmp_path: Path) -> None:
    for content in ("not json", "[1, 2]", json.dumps({"xslist": {"cookies": 5}})):
        path = tmp_path / CLEARANCE_FILE
        path.write_text(content, encoding="utf-8")
        assert ClearanceStore(path, {"xslist"}).load(1e9) == {}


def test_failed_write_is_swallowed_and_leaves_no_temp_file(tmp_path: Path) -> None:
    store = ClearanceStore(tmp_path / CLEARANCE_FILE, {"xslist"})
    # 不能序列化的值: json.dump 抛 TypeError, 不能冒到取页那一层
    store.save("xslist", [{"name": "cf_clearance", "value": object()}], "UA", None)  # type: ignore[dict-item]
    assert not (tmp_path / CLEARANCE_FILE).exists()
    assert [p.name for p in tmp_path.iterdir()] == []
