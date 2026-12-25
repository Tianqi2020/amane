"""质询先换指纹再交给浏览器 / solver; 能用的指纹按 host 记住并落盘; 只是指纹被拒时不暂停代理出口."""

from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING, Any

import pytest

from amane.net.errors import FailureReason, RequestError
from amane.net.http import _IMPERSONATE_OPTIONS, RateLimiters, WebClient, _FingerprintPicker
from tests.helpers import stub_web_session
from tests.net.test_http import _StubResponse

if TYPE_CHECKING:
    from pathlib import Path

_CHALLENGE = {"cf-mitigated": "challenge"}
_URL = "https://www.minnano-av.com/search_result.php?search_scope=actress&search_word=x"


class _Session:
    """按请求用的 TLS 指纹决定应答: ``bad`` 里的指纹被质询, 其余 200."""

    def __init__(self, bad: set[str] | None = None, *, all_bad: bool = False) -> None:
        self.bad = bad or set()
        self.all_bad = all_bad
        self.used: list[str] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        fingerprint = kwargs["impersonate"]
        self.used.append(fingerprint)
        if self.all_bad or fingerprint in self.bad:
            return _StubResponse(status=403, headers=_CHALLENGE)
        return _StubResponse(content=b"ok")


def _client(monkeypatch: pytest.MonkeyPatch, session: _Session, **kwargs: Any) -> WebClient:
    monkeypatch.setattr(random, "choice", lambda options: options[1])  # chrome124: minnano 会质询的那个
    client = WebClient(limiters=RateLimiters(default_rate=1000), max_retries=0, **kwargs)
    stub_web_session(monkeypatch, client, session)
    return client


@pytest.mark.asyncio
async def test_challenged_fingerprint_is_rotated_before_handing_over(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(bad={"chrome124"})
    client = _client(monkeypatch, session)
    resp = await client.request("GET", _URL, challenge_fails_fast=True)
    assert resp.status_code == 200
    assert session.used == ["chrome124", "chrome123"]  # 换一个就过, 不需要转浏览器
    # 之后同一 host 沿用能用的指纹
    await client.request("GET", _URL, challenge_fails_fast=True)
    assert session.used[-1] == "chrome123"


@pytest.mark.asyncio
async def test_all_fingerprints_challenged_hands_over_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    """javlibrary 这种全部指纹都被质询的站: 池里的指纹都试一遍就交出去; 试遍后该 host 记住, 下一次直接交出去."""
    session = _Session(all_bad=True)
    client = _client(monkeypatch, session)
    with pytest.raises(RequestError) as failure:
        await client.request("GET", _URL, challenge_fails_fast=True)
    assert failure.value.reason is FailureReason.CLOUDFLARE_CHALLENGE
    assert len(session.used) == len(_IMPERSONATE_OPTIONS)
    with pytest.raises(RequestError):  # 试遍的 host 记住了: 不再逐个试
        await client.request("GET", _URL, challenge_fails_fast=True)
    assert len(session.used) == len(_IMPERSONATE_OPTIONS) + 1


@pytest.mark.asyncio
async def test_rotation_takes_a_rate_limit_permit_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(all_bad=True)
    client = _client(monkeypatch, session)
    permits = 0

    class Counting:
        async def acquire(self) -> None:
            nonlocal permits
            permits += 1

    monkeypatch.setattr(client._limiters, "get", lambda _host, **_kw: Counting())
    with pytest.raises(RequestError):
        await client.request("GET", _URL, challenge_fails_fast=True)
    assert permits == len(session.used) == len(_IMPERSONATE_OPTIONS)


@pytest.mark.asyncio
@pytest.mark.parametrize(("rotations", "calls"), [(0, 1), (1, 2), (2, 3), (5, 6)])
async def test_challenge_rotations_count(monkeypatch: pytest.MonkeyPatch, rotations: int, calls: int) -> None:
    session = _Session(all_bad=True)
    client = _client(monkeypatch, session, challenge_rotations=rotations)
    with pytest.raises(RequestError):
        await client.request("GET", _URL, challenge_fails_fast=True)
    assert len(session.used) == calls


def test_setting_challenge_rotations() -> None:
    """``network.challenge_rotations`` 进了 ``build_network_stack``: 设成不同的值, ``WebClient`` 的换指纹次数随之不同."""
    from amane.app.runtime import build_network_stack
    from amane.config import HotSettings

    seen: list[int] = []
    for value in (0, 4):
        hot = HotSettings()
        hot.network.challenge_rotations = value
        stack = build_network_stack(hot)
        seen.append(stack.web_client._challenge_rotations)
    assert seen == [0, 4]


def test_picker_remembers_good_and_rejected_across_restarts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(random, "choice", lambda options: options[1])  # 默认 chrome124
    path = tmp_path / "fingerprints.json"
    first = _FingerprintPicker(_IMPERSONATE_OPTIONS, path)
    assert first.rotate("www.minnano-av.com") == "chrome123"
    first.succeeded("www.minnano-av.com", "chrome123")
    # 重启: 默认指纹随机挑到别的, 这个 host 仍用上次成功的; 被拒的不再试
    monkeypatch.setattr(random, "choice", lambda options: options[5])
    second = _FingerprintPicker(_IMPERSONATE_OPTIONS, path)
    assert second.select("www.minnano-av.com") == "chrome123"
    assert second.select("other.example") == "firefox135"


def test_rejected_fingerprint_expires(tmp_path: Path) -> None:
    now = [1000.0]
    picker = _FingerprintPicker(_IMPERSONATE_OPTIONS, tmp_path / "f.json", clock=lambda: now[0])
    picker.rotate("a.example")
    now[0] += _FingerprintPicker.REJECT_TTL + 1
    reloaded = _FingerprintPicker(_IMPERSONATE_OPTIONS, tmp_path / "f.json", clock=lambda: now[0])
    assert reloaded._live_rejected("a.example") == set()


@pytest.mark.asyncio
async def test_fingerprint_only_challenge_does_not_pause_the_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """只是指纹被质询、换指纹就过: 出口不被暂停 (lease.failed 不带质询标记)."""
    from amane.net import http as http_module

    session = _Session(bad={"chrome124"})
    client = _client(monkeypatch, session)
    flags: list[bool] = []

    class Lease:
        name = "jp1"
        proxy = None
        rotates_fingerprint = True
        plan = type("P", (), {"max_failovers": 0, "accounts": False})()

        def slot(self):  # type: ignore[no-untyped-def]
            return http_module.nullcontext()

        async def permit(self) -> None:
            return

        def confirm(self) -> None:
            return

        def ok(self) -> None:
            return

        def failed(self, **kw: Any) -> bool:
            flags.append(bool(kw.get("challenged")))
            return False

        def release(self) -> None:
            return

    class Router:
        async def begin(self, host: str | None, *, after: object = None) -> Lease:
            return Lease()

    client.exit_router = Router()  # type: ignore[assignment]
    await client.request("GET", _URL, challenge_fails_fast=True)
    assert flags == [False]  # 记了失败 (不是质询), 没有暂停出口
    assert asyncio.get_event_loop() is not None
