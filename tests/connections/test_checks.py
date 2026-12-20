"""定时登录检查不绕过浏览器的失败暂停 (审核 S3); 用户主动检查照旧不受限."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from amane.config import SiteConfig
from amane.connections import checks
from amane.connections.checks import TRIGGER_MANUAL, check_site, skip_reason
from amane.connections.log import TRIGGER_SCHEDULED
from amane.connections.sites import LoginSite
from amane.crawlers.login_probe import LoginProbe, check_login
from amane.net.challenge import pause_bypass

PROBE = LoginProbe(path="/me", logged_in_markers=("ok",), logged_out_markers=("login",), login_cookie_names=("sid",))
SITE = LoginSite(site="demo", probe=PROBE, form=None)


class _Browser:
    def __init__(self, paused: bool) -> None:
        self._paused = paused

    def paused(self, site: str) -> bool:
        return self._paused and site == "demo"


def _runtime(paused: bool, crawler: object | None = None) -> Any:
    hot = SimpleNamespace(scraping=SimpleNamespace(site_config={"demo": SiteConfig(cookie={"sid": "x"})}))

    class _Factory:
        async def get(self, name: str) -> object | None:
            return crawler

    return cast(
        "Any",
        SimpleNamespace(
            sessions=None, browser=_Browser(paused), config=SimpleNamespace(hot=hot), factory=_Factory()
        ),
    )


def test_scheduled_check_is_skipped_while_the_browser_is_paused_but_manual_is_not() -> None:
    runtime = _runtime(True)
    assert skip_reason(runtime, SITE, 0.0) == "browser_paused"
    assert skip_reason(runtime, SITE, 0.0, manual=True) is None
    assert skip_reason(_runtime(False), SITE, 0.0) is None


@pytest.mark.asyncio
async def test_check_site_passes_the_trigger_to_the_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    async def fake_check(*args: object, **kwargs: object) -> object:
        seen.append(bool(kwargs.get("bypass_pause")))
        from amane.crawlers.login_probe import LoginCheck, LoginState

        return LoginCheck(LoginState.LOGGED_IN, url="u", marker="ok")

    from amane.crawlers.base import Crawler

    class _Crawler:
        client = object()
        base_url = "https://x.test"
        cookies = {"sid": "x"}
        headers: dict[str, str] = {}

    monkeypatch.setattr(checks, "Crawler", _Crawler)
    monkeypatch.setattr(checks, "check_login", fake_check)
    monkeypatch.setattr(checks, "record_check", lambda *a, **k: None)
    runtime = _runtime(False, _Crawler())
    assert await check_site(runtime, SITE, TRIGGER_SCHEDULED) is None
    assert await check_site(runtime, SITE, TRIGGER_MANUAL) is None
    assert seen == [False, True]
    assert Crawler is not None


@pytest.mark.asyncio
async def test_check_login_only_sets_the_bypass_when_asked() -> None:
    class _Client:
        def cookie_names(self, url: str, cookies: dict[str, str]) -> list[str]:
            return []

        async def get_html(self, url: str, **kwargs: object) -> str:
            _Client.during = pause_bypass.get()
            return "ok"

        during = False

    for flag in (True, False):
        await check_login(cast("Any", _Client()), PROBE, "https://x.test", {}, {}, bypass_pause=flag)
        assert _Client.during is flag
        assert pause_bypass.get() is False  # 用完还原
