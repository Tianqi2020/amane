"""HTTP 限速器缓存 / 覆盖; RequestError 状态分类; 同源 Referer 注入; 重试次数; 指纹轮换; 站点代理; 流式下载与续传."""

import asyncio
import random
import time
import tracemalloc
from contextlib import asynccontextmanager, suppress
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import structlog.testing
from curl_cffi import CurlHttpVersion
from curl_cffi.const import CurlECode
from curl_cffi.requests import Headers
from curl_cffi.requests.exceptions import IncompleteRead

from amane.app.runtime import build_network_stack
from amane.config import HotSettings, SiteConfig
from amane.net.egress import EgressPolicy
from amane.net.errors import EgressRejected, FailureKind, FailureReason, RequestError, RequestFailure
from amane.net.exit_errors import proxy_was_down
from amane.net.http import (
    _IMPERSONATE_OPTIONS,
    _MAX_IMPERSONATE_ROTATIONS,
    _MAX_RESUMES,
    FAILURE_PERMANENT,
    FAILURE_SIZE_CAP,
    RateLimiters,
    WebClient,
    _FingerprintPicker,
    _with_same_origin_referer,
    parse_retry_after,
    site_proxy_overrides,
)
from amane.net.proxy_pool import ExitHealth, ExitRouter, ExitSpec, SitePlan
from tests.helpers import stub_web_session

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Mapping, Sequence

    from curl_cffi.requests.session import HttpMethod


class TestRequestError:
    def test_classifies_http_status(self):
        err = RequestError(
            "https://example.com", RequestFailure(kind=FailureKind.HTTP_STATUS, status=429, message="HTTP 429")
        )
        assert err.reason == FailureReason.RATE_LIMITED
        assert err.http_status == 429


class TestRateLimiters:
    def test_returns_cached_limiter(self):
        rl = RateLimiters(default_rate=5)
        assert rl.get("example.com") is rl.get("example.com")

    def test_different_hosts(self):
        rl = RateLimiters(default_rate=5)
        assert rl.get("a.com") is not rl.get("b.com")

    def test_custom_rate_sets_period(self):
        rl = RateLimiters(default_rate=5)
        limiter = rl.get("custom.com", rate=42.0)
        assert limiter.time_period == pytest.approx(1 / 42.0)

    def test_localhost_uses_high_rate(self):
        rl = RateLimiters(default_rate=5)
        assert rl.get("localhost").time_period == pytest.approx(1 / 300.0)
        assert rl.get("example.com").time_period == pytest.approx(1 / 5)

    def test_set_rate_replaces_limiter(self):
        rl = RateLimiters(default_rate=5)
        old = rl.get("example.com")
        rl.set_rate("example.com", 100.0)
        new = rl.get("example.com")
        assert old is not new
        assert new.time_period == pytest.approx(1 / 100.0)

    def test_from_config_network_rate_overrides(self):
        rl = RateLimiters.from_config({"api.example.com": 20.0}, {}, {}, default_rate=5)
        assert rl.get("api.example.com").time_period == pytest.approx(1 / 20.0)
        assert rl.get("other.com").time_period == pytest.approx(1 / 5)


_JAVBUS = frozenset({"www.javbus.com"})


class _StubResponse:
    http_version = 0

    def __init__(
        self,
        *,
        url: str = "",
        content: bytes = b"",
        status: int = 200,
        headers: dict[str, str] | None = None,
        chunks: Iterable[bytes] | None = None,
        stream: bool = False,
        fail_at_end: Exception | None = None,
    ) -> None:
        self.url = url
        self.content = content
        self.status_code = status
        self.headers = Headers(headers or {})
        self.history: list[Any] = []
        self._chunks = chunks if chunks is not None else [content]
        self._fail_at_end = fail_at_end
        # 真实 SDK 只在 stream 模式建这个事件; ``_close`` 据此中止传输, 非流式应答上该分支为空操作
        self.quit_now: asyncio.Event | None = asyncio.Event() if stream else None

    async def aiter_content(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        if self._fail_at_end is not None:
            raise self._fail_at_end

    async def aclose(self) -> None:
        return


class _StubSession:
    """替换 ``WebClient._session``: 按调用次序返回应答 (用尽后重复最后一个), 记录出站参数."""

    def __init__(self, *responses: _StubResponse) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses) or [_StubResponse()]

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        index = min(len(self.calls) - 1, len(self._responses) - 1)
        return self._responses[index]


class _RangeStubSession:
    """流式上游: 整段 GET 或按 ``Range: bytes=N-`` 续传, 记录每次请求.

    ``cut_after`` 逐次给出每次应答发出多少字节后断流 (用尽后不再断), ``honor_range=False`` 模拟忽略 Range
    直接回 200 整份的上游. ``declare_length`` 覆盖 Content-Length, 模拟长度声明与正文不符.
    """

    def __init__(
        self,
        body: bytes,
        *,
        cut_after: list[int] | None = None,
        honor_range: bool = True,
        declare_length: int | None = None,
        piece: int = 64 * 1024,
        extra_headers: dict[str, str] | None = None,
        cut_error: Exception | None = None,
        total_on_resume: int | None = None,
        omit_length: bool = False,
    ) -> None:
        self._body = body
        self._cut_after = list(cut_after or [])
        self._honor_range = honor_range
        self._declare_length = declare_length
        self._piece = piece
        self._extra_headers = extra_headers or {}
        self._cut_error = cut_error
        self._total_on_resume = total_on_resume
        self._omit_length = omit_length
        self.calls: list[tuple[str, str | None]] = []
        self.if_range: list[str | None] = []
        self.versions: list[Any] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        rng = (kwargs.get("headers") or {}).get("Range")
        self.calls.append((method, rng))
        self.if_range.append((kwargs.get("headers") or {}).get("If-Range"))
        self.versions.append(kwargs.get("http_version"))
        offset = int(rng.removeprefix("bytes=").removesuffix("-")) if rng and self._honor_range else 0
        payload = self._body[offset:]
        length = self._declare_length if self._declare_length is not None and offset == 0 else len(payload)
        headers = {
            **({} if self._omit_length and offset == 0 else {"Content-Length": str(length)}),
            **self._extra_headers,
        }
        status = 200
        if offset:
            status = 206
            total = self._total_on_resume if self._total_on_resume is not None else len(self._body)
            headers["Content-Range"] = f"bytes {offset}-{len(self._body) - 1}/{total}"
        cut = self._cut_after.pop(0) if self._cut_after else None
        sent = payload if cut is None else payload[:cut]
        chunks = (sent[i : i + self._piece] for i in range(0, len(sent), self._piece))
        return _StubResponse(
            url=url,
            status=status,
            headers=headers,
            chunks=chunks,
            stream=True,
            fail_at_end=(self._cut_error or IncompleteRead("cut", CurlECode.PARTIAL_FILE)) if cut is not None else None,
        )


class TestSameOriginReferer:
    @pytest.mark.parametrize(
        ("host", "headers", "expected"),
        [
            ("www.javbus.com", None, {"Referer": "https://www.javbus.com/"}),
            (
                "www.javbus.com",
                {"Accept-Language": "zh-CN"},
                {"Accept-Language": "zh-CN", "Referer": "https://www.javbus.com/"},
            ),
            # 调用方已给 Referer 时保持原值, 大小写不敏感
            ("www.javbus.com", {"referer": "https://other.example/"}, {"referer": "https://other.example/"}),
            ("example.com", None, None),
            (None, None, None),
        ],
    )
    def test_injects_only_on_declared_host_without_referer(
        self, host: str | None, headers: dict[str, str] | None, expected: dict[str, str] | None
    ):
        assert _with_same_origin_referer(host, headers, _JAVBUS) == expected

    def test_keeps_caller_headers_intact(self):
        headers = {"Accept-Language": "zh-CN"}
        result = _with_same_origin_referer("www.javbus.com", headers, _JAVBUS)
        assert headers == {"Accept-Language": "zh-CN"}
        assert result is not headers

    @pytest.mark.asyncio
    async def test_request_applies_injection(self, monkeypatch):
        client = WebClient(limiters=RateLimiters(default_rate=100), same_origin_referer_hosts=_JAVBUS)
        session = _StubSession()
        stub_web_session(monkeypatch, client, session)

        await client.request("GET", "https://www.javbus.com/pics/cover/1.jpg")

        assert session.calls[0]["headers"] == {"Referer": "https://www.javbus.com/"}


class TestRequestAttempts:
    """重试次数: 配置值是首次请求之外的重试次数; ``max_attempts`` 是总次数上限, 向下覆盖."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("max_retries", "max_attempts", "status", "expected_calls", "raises"),
        [
            # 未覆盖: 按配置的重试次数 (首次请求之外), 因此最多 1 + 3 次.
            (3, None, 200, 1, False),
            (3, None, 503, 4, True),
            (2, None, 503, 3, True),
            # 配置 0 表示不重试, 不是一次都不发.
            (0, None, 200, 1, False),
            (0, None, 503, 1, True),
            # 探测的单次尝试: 覆盖配置里的重试次数.
            (3, 1, 503, 1, True),
            (3, 2, 503, 2, True),
        ],
    )
    async def test_attempts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        max_retries: int,
        max_attempts: int | None,
        status: int,
        expected_calls: int,
        raises: bool,
    ):
        async def _no_sleep(_seconds: float) -> None:
            return None

        client = WebClient(max_retries=max_retries, limiters=RateLimiters(default_rate=100))
        session = _StubSession(_StubResponse(status=status))
        stub_web_session(monkeypatch, client, session)
        # 重试之间的等待与结论无关, 缩短测试墙钟.
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)

        if raises:
            with pytest.raises(RequestError):
                await client.request("GET", "https://example.com/x", max_attempts=max_attempts)
        else:
            await client.request("GET", "https://example.com/x", max_attempts=max_attempts)

        assert len(session.calls) == expected_calls


class _FakeRecorder:
    """只收 ``record_http`` 的参数."""

    def __init__(self) -> None:
        self.exchanges: list[dict[str, Any]] = []

    def record_http(self, **kwargs: Any) -> None:
        self.exchanges.append(kwargs)


class _SlowSession(_StubSession):
    def __init__(self, delay: float, *responses: _StubResponse) -> None:
        super().__init__(*responses)
        self._delay = delay

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        await asyncio.sleep(self._delay)
        return await super().request(method, url, **kwargs)


class _SlowLimiter:
    def __init__(self, delay: float) -> None:
        self._delay = delay

    async def acquire(self) -> None:
        await asyncio.sleep(self._delay)


class TestExchangeQueueTime:
    """Q184: 日志里 http exchange 的 elapsed_ms 只计发请求到收完, 等限速许可 / 并发名额的时间另记 queue_ms."""

    @staticmethod
    def _setup(
        monkeypatch: pytest.MonkeyPatch, session: _StubSession, limiter_delay: float
    ) -> tuple[WebClient, _FakeRecorder]:
        recorder = _FakeRecorder()
        monkeypatch.setattr("amane.net.recording._recorder_lookup", lambda: recorder)
        client = WebClient(limiters=RateLimiters(default_rate=100))
        stub_web_session(monkeypatch, client, session)
        monkeypatch.setattr(client._limiters, "get", lambda _host, **_kw: _SlowLimiter(limiter_delay))
        return client, recorder

    @pytest.mark.asyncio
    async def test_rate_limit_wait_counts_as_queue_not_elapsed(self, monkeypatch: pytest.MonkeyPatch):
        client, recorder = self._setup(monkeypatch, _StubSession(_StubResponse()), limiter_delay=1.5)
        await client.request("GET", "https://example.com/x")
        [ex] = recorder.exchanges
        assert ex["queue_ms"] >= 1450
        assert ex["elapsed_ms"] < 1000

    @pytest.mark.asyncio
    async def test_slow_request_counts_as_elapsed_not_queue(self, monkeypatch: pytest.MonkeyPatch):
        client, recorder = self._setup(monkeypatch, _SlowSession(1.5, _StubResponse()), limiter_delay=0.0)
        await client.request("GET", "https://example.com/x")
        [ex] = recorder.exchanges
        assert ex["elapsed_ms"] >= 1450
        assert ex["queue_ms"] < 1000

    @pytest.mark.asyncio
    async def test_failed_request_also_splits_queue(self, monkeypatch: pytest.MonkeyPatch):
        client = WebClient(max_retries=0, limiters=RateLimiters(default_rate=100))
        recorder = _FakeRecorder()
        monkeypatch.setattr("amane.net.recording._recorder_lookup", lambda: recorder)
        stub_web_session(monkeypatch, client, _StubSession(_StubResponse(status=404)))
        monkeypatch.setattr(client._limiters, "get", lambda _host, **_kw: _SlowLimiter(1.5))
        with pytest.raises(RequestError):
            await client.request("GET", "https://example.com/x")
        [ex] = recorder.exchanges
        assert ex["queue_ms"] >= 1450 and ex["elapsed_ms"] < 1000


_REAL_SLEEP = asyncio.sleep


class _FailingLimiter:
    """排队等了一会儿之后在 acquire 里出错 (模拟排队中途被取消 / 站点被停用)."""

    def __init__(self, delay: float) -> None:
        self._delay = delay

    async def acquire(self) -> None:
        await _REAL_SLEEP(self._delay)
        raise RuntimeError("boom")


def _slow_slot(delay: float) -> Any:
    @asynccontextmanager
    async def slot(_host: str | None) -> AsyncIterator[None]:
        await _REAL_SLEEP(delay)
        yield

    return slot


class TestQueueTimeAccounting:
    """Q184 补测: 多次尝试的排队累加, 排队中途出错也计排队, 失败日志的 duration_s 不含排队."""

    @pytest.mark.asyncio
    async def test_queue_accumulates_across_retries(self, monkeypatch: pytest.MonkeyPatch):
        recorder = _FakeRecorder()
        monkeypatch.setattr("amane.net.recording._recorder_lookup", lambda: recorder)
        client = WebClient(max_retries=1, limiters=RateLimiters(default_rate=100))
        stub_web_session(monkeypatch, client, _StubSession(_StubResponse(status=503), _StubResponse()))
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)  # 重试间隔不真等; 排队用 _REAL_SLEEP
        monkeypatch.setattr(client._limiters, "get", lambda _host, **_kw: _SlowLimiter(0.0))
        monkeypatch.setattr(client._limiters, "slot", _slow_slot(0.75))
        await client.request("GET", "https://example.com/x")
        [ex] = recorder.exchanges
        assert ex["queue_ms"] >= 1450  # 两次尝试各等一次名额
        assert ex["elapsed_ms"] < 1000

    @pytest.mark.asyncio
    async def test_queue_interrupted_by_error_still_counts(self, monkeypatch: pytest.MonkeyPatch):
        recorder = _FakeRecorder()
        monkeypatch.setattr("amane.net.recording._recorder_lookup", lambda: recorder)
        client = WebClient(max_retries=0, limiters=RateLimiters(default_rate=100))
        stub_web_session(monkeypatch, client, _StubSession(_StubResponse()))
        monkeypatch.setattr(client._limiters, "get", lambda _host, **_kw: _FailingLimiter(1.5))
        with pytest.raises(RequestError):
            await client.request("GET", "https://example.com/x")
        [ex] = recorder.exchanges
        assert ex["queue_ms"] >= 1450 and ex["elapsed_ms"] < 1000

    @pytest.mark.asyncio
    async def test_request_failed_log_duration_excludes_queue(self, monkeypatch: pytest.MonkeyPatch):
        client = WebClient(max_retries=0, limiters=RateLimiters(default_rate=100))
        stub_web_session(monkeypatch, client, _StubSession(_StubResponse(status=404)))
        monkeypatch.setattr(client._limiters, "get", lambda _host, **_kw: _SlowLimiter(1.5))
        with structlog.testing.capture_logs() as logs, pytest.raises(RequestError):
            await client.request("GET", "https://example.com/x")
        [failed] = [e for e in logs if e["event"] == "request failed"]
        assert failed["queue_s"] >= 1.45
        assert failed["duration_s"] < 1.0


async def _no_sleep(_seconds: float) -> None:
    return None


def _blocked_client(monkeypatch: pytest.MonkeyPatch, session: _StubSession, **kwargs: Any) -> WebClient:
    """默认指纹固定为列表首项, 否则无法断言换到了哪一个."""
    monkeypatch.setattr(random, "choice", lambda options: options[0])
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    client = WebClient(limiters=RateLimiters(default_rate=100), **kwargs)
    stub_web_session(monkeypatch, client, session)
    return client


class TestFingerprintPicker:
    def test_rotates_in_order_then_stops(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(random, "choice", lambda options: options[0])
        picker = _FingerprintPicker(_IMPERSONATE_OPTIONS)

        assert picker.select("a.com") == _IMPERSONATE_OPTIONS[0]
        assert [picker.rotate("a.com") for _ in _IMPERSONATE_OPTIONS] == [*_IMPERSONATE_OPTIONS[1:], None]
        # 试尽之后停在最后一个, 不再回到默认值
        assert picker.select("a.com") == _IMPERSONATE_OPTIONS[-1]

    def test_rotation_is_per_host(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(random, "choice", lambda options: options[0])
        picker = _FingerprintPicker(_IMPERSONATE_OPTIONS)

        assert picker.rotate("a.com") == _IMPERSONATE_OPTIONS[1]
        assert picker.select("b.com") == _IMPERSONATE_OPTIONS[0]


class TestImpersonateRotation:
    """403/406 判定为站点拦下此指纹: 换下一个未试过的指纹重发, 轮换不占重试预算."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "max_retries", "max_attempts", "expected_status"),
        [
            # 换过指纹就成功: 第二次请求用下一个指纹.
            (403, 2, None, 200),
            (406, 2, None, 200),
            # 资源不存在: 换指纹无意义, 只发一次.
            (404, 2, None, None),
            # 配置不重试 (max_retries=0) 与探测的单次尝试 (max_attempts=1) 都不阻止轮换.
            (403, 0, None, 200),
            (403, 0, 1, 200),
        ],
    )
    async def test_rotates_only_on_blocked_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        max_retries: int,
        max_attempts: int | None,
        expected_status: int | None,
    ):
        session = _StubSession(_StubResponse(status=status), _StubResponse(status=200))
        client = _blocked_client(monkeypatch, session, max_retries=max_retries)

        if expected_status is None:
            with pytest.raises(RequestError):
                await client.request("GET", "https://pics.example/x.jpg", max_attempts=max_attempts)
        else:
            resp = await client.request("GET", "https://pics.example/x.jpg", max_attempts=max_attempts)
            assert resp.status_code == expected_status

        impersonated = [call["impersonate"] for call in session.calls]
        assert impersonated == list(_IMPERSONATE_OPTIONS[: len(session.calls)])

    @pytest.mark.asyncio
    async def test_rotated_fingerprint_is_reused_for_host(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=403), _StubResponse(status=200), _StubResponse(status=200))
        client = _blocked_client(monkeypatch, session)
        url = "https://pics.example/x.jpg"

        assert (await client.request("GET", url)).status_code == 200
        assert (await client.request("GET", url)).status_code == 200

        # 第二个请求不再试探默认指纹
        assert [call["impersonate"] for call in session.calls] == [
            _IMPERSONATE_OPTIONS[0],
            _IMPERSONATE_OPTIONS[1],
            _IMPERSONATE_OPTIONS[1],
        ]

    @pytest.mark.asyncio
    async def test_other_host_keeps_process_default(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=403), _StubResponse(status=200), _StubResponse(status=200))
        client = _blocked_client(monkeypatch, session)

        await client.request("GET", "https://a.example/x.jpg")
        await client.request("GET", "https://b.example/x.jpg")

        assert [call["impersonate"] for call in session.calls] == [
            _IMPERSONATE_OPTIONS[0],
            _IMPERSONATE_OPTIONS[1],
            _IMPERSONATE_OPTIONS[0],
        ]

    @pytest.mark.asyncio
    async def test_rotation_budget_caps_extra_requests(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=403))
        client = _blocked_client(monkeypatch, session, max_retries=3)

        with pytest.raises(RequestError):
            await client.request("GET", "https://blocked.example/x.jpg")

        assert [call["impersonate"] for call in session.calls] == list(
            _IMPERSONATE_OPTIONS[: _MAX_IMPERSONATE_ROTATIONS + 1]
        )

    @pytest.mark.asyncio
    async def test_rejected_every_fingerprint_stops_rotating(self, monkeypatch: pytest.MonkeyPatch):
        """池里的指纹全被拒后不再换: 第三次起每次调用只发出一次请求."""
        session = _StubSession(_StubResponse(status=403))
        client = _blocked_client(monkeypatch, session)
        url = "https://blocked.example/x.jpg"

        for _ in range(3):
            with pytest.raises(RequestError):
                await client.request("GET", url)

        # 每次调用最多换 3 次 (4 个请求): 第一次试 4 个、第二次再试 4 个, 池 (9 个) 试尽后退回单次
        assert len(session.calls) == 4 + 4 + 1
        assert session.calls[-1]["impersonate"] == _IMPERSONATE_OPTIONS[-1]


_GLOBAL_PROXY = "http://127.0.0.1:7890"
_SITE_PROXY = "socks5://127.0.0.1:1080"


class TestSiteProxyOverrides:
    """站点级代理按 host 汇总, 与限速器取同一份 host 集合 (profile URL + 配置的 base_url)."""

    @pytest.mark.parametrize(
        ("config", "site_urls", "expected"),
        [
            # 站点代理: 该站点的每个 host 都映射到它, 配置的镜像域同样纳入
            (
                SiteConfig(proxy=_SITE_PROXY, base_url="https://mirror.example"),
                {"javdb": ["https://javdb.com", "https://javdb365.com"]},
                {"javdb.com": _SITE_PROXY, "javdb365.com": _SITE_PROXY, "mirror.example": _SITE_PROXY},
            ),
            # 站点关闭代理: 显式直连, 站点代理不再生效
            (SiteConfig(use_proxy=False, proxy=_SITE_PROXY), {"javdb": ["https://javdb.com"]}, {"javdb.com": None}),
            (SiteConfig(use_proxy=False), {"javdb": ["https://javdb.com"]}, {"javdb.com": None}),
            # 未配置站点代理: 该站点不进入结果, 沿用全局代理
            (SiteConfig(), {"javdb": ["https://javdb.com"]}, {}),
            # 站点没有已知 host: 不产生映射
            (SiteConfig(proxy=_SITE_PROXY), {}, {}),
        ],
    )
    def test_collects_overrides(self, config: SiteConfig, site_urls: dict[str, list[str]], expected: dict):
        assert site_proxy_overrides({"javdb": config}, site_urls) == expected

    def test_shared_host_keeps_last_site(self):
        """多个站点共享 host 时按遍历顺序最后一次写入生效 (与限速器同一口径)."""
        overrides = site_proxy_overrides(
            {"a": SiteConfig(proxy="http://127.0.0.1:1111"), "b": SiteConfig(proxy="http://127.0.0.1:2222")},
            {"a": ["https://shared.example"], "b": ["https://shared.example"]},
        )
        assert overrides == {"shared.example": "http://127.0.0.1:2222"}


class TestAssetDomainOverrides:
    """站点的图床域 (``CrawlerProfile.asset_domains``) 跟站点代理走, 匹配域本身与全部子域 (Q46)."""

    def test_asset_domain_follows_site_proxy(self):
        overrides = site_proxy_overrides(
            {"javdb": SiteConfig(proxy=_SITE_PROXY)}, {"javdb": ["https://javdb.com"]}, {"javdb": ["jdbstatic.com"]}
        )
        assert overrides == {"javdb.com": _SITE_PROXY, ".jdbstatic.com": _SITE_PROXY}

    def test_asset_domain_direct_when_site_disables_proxy(self):
        overrides = site_proxy_overrides(
            {"javdb": SiteConfig(use_proxy=False)}, {"javdb": ["https://javdb.com"]}, {"javdb": [".JDBStatic.com"]}
        )
        assert overrides[".jdbstatic.com"] is None

    def test_asset_domain_ignored_without_site_proxy(self):
        assert site_proxy_overrides({"javdb": SiteConfig()}, {}, {"javdb": ["jdbstatic.com"]}) == {}

    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("c0.jdbstatic.com", _SITE_PROXY),
            ("jdbstatic.com", _SITE_PROXY),
            ("a.b.jdbstatic.com", _SITE_PROXY),
            ("notjdbstatic.com", "http://global:1"),
            ("jdbstatic.com.evil.example", "http://global:1"),
            ("javdb.com", None),
        ],
    )
    @pytest.mark.asyncio
    async def test_proxy_for_matches_subdomains(self, host: str, expected: str | None):
        client = WebClient(
            proxy="http://global:1",
            proxy_overrides={".jdbstatic.com": _SITE_PROXY, "javdb.com": None},
            limiters=RateLimiters(default_rate=100),
        )
        assert client._proxy_for(host) == expected
        await client.close()


class TestProxyResolution:
    """代理按 host 解析: 站点级覆盖优先于全局, 调用方 ``use_proxy=False`` 强制直连."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "use_proxy", "expected"),
        [
            ("https://global.example/x", True, _GLOBAL_PROXY),
            ("https://site.example/x", True, _SITE_PROXY),
            # 站点显式关闭代理
            ("https://direct.example/x", True, None),
            # 本机服务 (solver) 强制直连, 站点代理也不生效
            ("https://site.example/x", False, None),
        ],
    )
    async def test_request_uses_host_proxy(
        self, monkeypatch: pytest.MonkeyPatch, url: str, use_proxy: bool, expected: str | None
    ):
        client = WebClient(
            proxy=_GLOBAL_PROXY,
            proxy_overrides={"site.example": _SITE_PROXY, "direct.example": None},
            limiters=RateLimiters(default_rate=100),
        )
        session = _StubSession()
        stub_web_session(monkeypatch, client, session)

        await client.request("GET", url, use_proxy=use_proxy)

        assert session.calls[0]["proxy"] == expected

    @pytest.mark.asyncio
    async def test_download_follows_host_proxy(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """下载的探测与正文请求走同一代理."""
        client = WebClient(
            proxy=_GLOBAL_PROXY,
            proxy_overrides={"pics.example": _SITE_PROXY},
            limiters=RateLimiters(default_rate=100),
        )
        session = _StubSession(_StubResponse(content=b"jpeg-bytes"))
        stub_web_session(monkeypatch, client, session)

        assert await client.download("https://pics.example/a.jpg", tmp_path / "a.jpg") is True

        assert {call["proxy"] for call in session.calls} == {_SITE_PROXY}


def _pinned_client(monkeypatch: pytest.MonkeyPatch, session: Any, fingerprint: str) -> WebClient:
    """进程默认指纹固定为 ``fingerprint``."""
    monkeypatch.setattr(random, "choice", lambda _options: fingerprint)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    client = WebClient(limiters=RateLimiters(default_rate=100))
    stub_web_session(monkeypatch, client, session)
    return client


class TestDownloadHttpVersion:
    """Firefox 指纹下资源下载改走 HTTP/1.1 (其 HTTP/2 拉大文件极慢); Chrome 指纹与非下载请求不设, 按指纹协商."""

    @pytest.mark.asyncio
    async def test_firefox_download_pins_http11_on_every_hop(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path, public_dns: None
    ):
        session = _StubSession(
            _StubResponse(status=302, headers={"Location": "https://cdn.example/final.mp4"}),
            _StubResponse(content=b"mp4-bytes", stream=True),
        )
        client = _pinned_client(monkeypatch, session, "firefox133")

        assert await client.download("https://public.example/a.mp4", tmp_path / "a.mp4", egress=EgressPolicy()) is True

        assert [call["url"] for call in session.calls] == [
            "https://public.example/a.mp4",
            "https://cdn.example/final.mp4",
        ]
        assert all(call["http_version"] == CurlHttpVersion.V1_1 for call in session.calls)

    @pytest.mark.asyncio
    async def test_chrome_download_keeps_negotiation(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        session = _StubSession(_StubResponse(content=b"mp4-bytes", stream=True))
        client = _pinned_client(monkeypatch, session, "chrome131")

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is True

        assert session.calls[0]["http_version"] is None

    @pytest.mark.asyncio
    async def test_plain_request_never_pins(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession()
        client = _pinned_client(monkeypatch, session, "firefox135")

        await client.request("GET", "https://pics.example/page")

        assert session.calls[0]["http_version"] is None

    @pytest.mark.asyncio
    async def test_version_follows_rotated_fingerprint(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """Firefox 被 403 拒后轮换到 Chrome: 重发那次不再固定 HTTP/1.1."""
        session = _StubSession(_StubResponse(status=403), _StubResponse(content=b"jpeg", stream=True))
        client = _pinned_client(monkeypatch, session, "firefox133")

        assert await client.download("https://pics.example/a.jpg", tmp_path / "a.jpg") is True

        assert [(call["impersonate"], call["http_version"]) for call in session.calls] == [
            ("firefox133", CurlHttpVersion.V1_1),
            (_IMPERSONATE_OPTIONS[0], None),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("fingerprint", "download_pool"), [("firefox133", "h1"), ("chrome131", "main")])
    async def test_pinned_downloads_use_separate_pool(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path, fingerprint: str, download_pool: str
    ):
        """1.1 下载单独一个连接池, 下载后同 host 的页面请求不会复用 1.1 连接 (共池时实测 javbus 页面变成 1.1).

        两个池共用同一个 cookie jar, 页面拿到的 cookie 下载照样带上."""
        monkeypatch.setattr(random, "choice", lambda _options: fingerprint)
        client = WebClient(limiters=RateLimiters(default_rate=100))
        assert client._h1_session is not client._session
        assert client._h1_session.cookies.jar is client._session.cookies.jar
        pools = {
            "main": _StubSession(_StubResponse(content=b"jpeg", stream=True), _StubResponse()),
            "h1": _StubSession(_StubResponse(content=b"jpeg", stream=True)),
        }
        monkeypatch.setattr(client, "_session", pools["main"])
        monkeypatch.setattr(client, "_h1_session", pools["h1"])

        assert await client.download("https://pics.example/a.jpg", tmp_path / "a.jpg") is True
        await client.request("GET", "https://pics.example/page")

        page_calls = [call["url"] for call in pools["main"].calls if call["url"].endswith("/page")]
        download_calls = [call["url"] for call in pools[download_pool].calls if call["url"].endswith(".jpg")]
        assert page_calls == ["https://pics.example/page"]
        assert download_calls == ["https://pics.example/a.jpg"]
        if download_pool == "h1":
            assert [call["url"] for call in pools["main"].calls] == ["https://pics.example/page"]

    @pytest.mark.asyncio
    async def test_resume_keeps_http11(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        session = _RangeStubSession(_STREAM_BODY, cut_after=[300_000])
        client = _pinned_client(monkeypatch, session, "firefox133")

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is True

        assert [rng for _, rng in session.calls] == [None, "bytes=300000-"]
        assert session.versions == [CurlHttpVersion.V1_1, CurlHttpVersion.V1_1]


_STREAM_BODY = bytes(range(256)) * 4096  # 1 MiB, 便于按偏移断言


def _stream_client(monkeypatch: pytest.MonkeyPatch, session: _RangeStubSession, *, max_retries: int = 2) -> WebClient:
    """经网络栈构造客户端: 接线与默认值走真实路径."""
    hot = HotSettings()
    hot.network.max_retries = max_retries
    client = build_network_stack(hot).web_client
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    stub_web_session(monkeypatch, client, session)
    return client


class TestStreamingDownload:
    @pytest.mark.asyncio
    async def test_single_get_for_whole_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """大文件也只发一次 GET: 不探测、不分块、不带 Range."""
        session = _RangeStubSession(_STREAM_BODY)
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is True

        assert session.calls == [("GET", None)]
        assert (tmp_path / "a.mp4").read_bytes() == _STREAM_BODY
        assert [p.name for p in tmp_path.iterdir()] == ["a.mp4"]

    @pytest.mark.asyncio
    async def test_counts_as_one_request_for_limiter(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """限速器按请求计数: 整段下载取一次许可."""
        session = _RangeStubSession(_STREAM_BODY)
        client = _stream_client(monkeypatch, session)
        acquired = 0

        class _CountingLimiter:
            async def acquire(self) -> None:
                nonlocal acquired
                acquired += 1

        monkeypatch.setattr(client._limiters, "get", lambda _host, **_kw: _CountingLimiter())

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is True

        assert acquired == 1

    @pytest.mark.asyncio
    async def test_resumes_with_range_after_cut(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """断流后从已写字节处续传, 结果与整份一致; 每次续传各取一次限速许可."""
        session = _RangeStubSession(_STREAM_BODY, cut_after=[300_000, 200_000])
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is True

        assert session.calls == [("GET", None), ("GET", "bytes=300000-"), ("GET", "bytes=500000-")]
        assert (tmp_path / "a.mp4").read_bytes() == _STREAM_BODY

    @pytest.mark.asyncio
    async def test_range_ignored_restarts_from_zero(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """续传请求回 200 (上游忽略 Range): 丢弃已写部分, 以这条应答整份重下, 不拼接出重复内容."""
        session = _RangeStubSession(_STREAM_BODY, cut_after=[300_000], honor_range=False)
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is True

        assert session.calls == [("GET", None), ("GET", "bytes=300000-")]
        assert (tmp_path / "a.mp4").read_bytes() == _STREAM_BODY

    @pytest.mark.asyncio
    async def test_resume_budget_exhausted_fails_and_cleans(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        session = _RangeStubSession(_STREAM_BODY, cut_after=[100_000] * 10)
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is False

        assert len(session.calls) == 1 + _MAX_RESUMES
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 410, 429, 403])
    async def test_download_http_error_log_level(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int):
        """Q220 / Q492: 下载失败只影响这一个资源, 下架、限速、拒绝都记 WARNING."""
        client = _blocked_client(
            monkeypatch, _StubSession(_StubResponse(url="https://pics.example/a.mp4", status=status))
        )
        with structlog.testing.capture_logs() as logs:
            assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is False
        failed = [e for e in logs if e["event"] == "download failed"]
        assert [e["log_level"] for e in failed] == ["warning"]
        assert failed[0]["status"] == status

    @pytest.mark.asyncio
    async def test_length_mismatch_fails(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """正文比声明长: 校验失败, 不留文件."""
        session = _RangeStubSession(_STREAM_BODY, declare_length=len(_STREAM_BODY) - 10)
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is False

        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_short_body_without_resume_support_fails(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """正文比声明短且上游一直短发: 续传用尽后失败, 不把残缺文件当成功."""
        session = _RangeStubSession(_STREAM_BODY, declare_length=len(_STREAM_BODY) + 10, honor_range=False)
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is False

        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_failed_download_keeps_existing_dest(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        dest = tmp_path / "a.mp4"
        dest.write_bytes(b"old")
        session = _RangeStubSession(_STREAM_BODY, cut_after=[100_000] * 10)
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", dest) is False

        assert dest.read_bytes() == b"old"

    @pytest.mark.asyncio
    async def test_memory_does_not_scale_with_file_size(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """流式写入: 峰值内存与文件大小无关 (整份读入内存时峰值至少等于文件大小)."""
        size = 24 * 1024 * 1024
        body = b"\x5a" * size
        session = _RangeStubSession(body, piece=256 * 1024)
        client = _stream_client(monkeypatch, session)

        tracemalloc.start()
        try:
            ok = await client.download("https://pics.example/big.mp4", tmp_path / "big.mp4")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert ok is True
        assert (tmp_path / "big.mp4").stat().st_size == size
        assert peak < size // 4

    @pytest.mark.asyncio
    async def test_content_encoding_restarts_without_range(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """带 Content-Encoding 的应答断流后不发 Range (已写的是解码后的字节): 从头重下, 内容不重复."""
        session = _RangeStubSession(
            _STREAM_BODY, cut_after=[300_000], extra_headers={"Content-Encoding": "gzip"}, declare_length=None
        )
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is True

        assert session.calls == [("GET", None), ("GET", None)]
        assert (tmp_path / "a.mp4").read_bytes() == _STREAM_BODY

    @pytest.mark.asyncio
    async def test_resume_sends_if_range(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """续传带 If-Range: 强 ETag 优先, 弱 ETag 不用, 退到 Last-Modified."""
        strong = _RangeStubSession(_STREAM_BODY, cut_after=[300_000], extra_headers={"ETag": '"abc"'})
        assert await _stream_client(monkeypatch, strong).download("https://pics.example/a", tmp_path / "a") is True
        assert strong.if_range == [None, '"abc"']

        weak = _RangeStubSession(
            _STREAM_BODY,
            cut_after=[300_000],
            extra_headers={"ETag": 'W/"x"', "Last-Modified": "Mon, 01 Jan 2024 00:00:00 GMT"},
        )
        assert await _stream_client(monkeypatch, weak).download("https://pics.example/b", tmp_path / "b") is True
        assert weak.if_range == [None, "Mon, 01 Jan 2024 00:00:00 GMT"]

    @pytest.mark.asyncio
    async def test_resume_total_change_fails(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """续传应答的总长与首次不同: 资源中途变了, 判失败而不是拼出混合文件."""
        session = _RangeStubSession(_STREAM_BODY, cut_after=[300_000], total_on_resume=len(_STREAM_BODY) + 5)
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is False

        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_total_from_resume_response_enables_length_check(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """首次应答没有长度: 用续传应答 Content-Range 的总长补上, 续传后正文不足总长不得判成功."""
        session = _RangeStubSession(
            _STREAM_BODY, cut_after=[300_000], omit_length=True, total_on_resume=len(_STREAM_BODY) + 5
        )
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is False

        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_non_curl_error_is_not_resumed(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """读流中的程序错误不是断流: 记日志并失败, 不重发请求."""
        session = _RangeStubSession(_STREAM_BODY, cut_after=[100_000], cut_error=ValueError("bug"))
        client = _stream_client(monkeypatch, session)

        assert await client.download("https://pics.example/a.mp4", tmp_path / "a.mp4") is False

        assert len(session.calls) == 1

    @pytest.mark.asyncio
    async def test_replace_retries_permission_error(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """目标被短暂占用时改名重试."""
        session = _RangeStubSession(_STREAM_BODY[:1000])
        client = _stream_client(monkeypatch, session)
        real_replace = Path.replace
        failures = 2

        def flaky(self: Path, target: Any) -> Path:
            nonlocal failures
            if failures:
                failures -= 1
                raise PermissionError("busy")
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", flaky)

        assert await client.download("https://pics.example/a.bin", tmp_path / "a.bin") is True
        assert (tmp_path / "a.bin").read_bytes() == _STREAM_BODY[:1000]

    @pytest.mark.asyncio
    async def test_real_socket_cut_resumes_with_range(self, tmp_path):
        """真实上游: 第一次只发一半就断连, Range 请求回 206 补齐; 共 2 次 GET, 内容一致.

        curl 的读流异常是 OSError 子类, 判成写盘失败就不会续传, 只有真实连接才能暴露.
        """
        body = bytes(range(256)) * 4096
        half = len(body) // 2
        requests: list[str | None] = []

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            raw = await reader.readuntil(b"\r\n\r\n")
            rng = next(
                (
                    line.split(b":", 1)[1].strip().decode()
                    for line in raw.split(b"\r\n")
                    if line.lower().startswith(b"range:")
                ),
                None,
            )
            requests.append(rng)
            try:
                if rng is None:
                    writer.write(
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    )
                    writer.write(body[:half])
                    await writer.drain()
                    return  # 声明了整份却只发一半, 随后正常关闭 (不用 RST: Windows 上会丢缓冲, 偶发失败)
                offset = int(rng.removeprefix("bytes=").removesuffix("-"))
                payload = body[offset:]
                writer.write(
                    (
                        f"HTTP/1.1 206 Partial Content\r\nContent-Length: {len(payload)}\r\n"
                        f"Content-Range: bytes {offset}-{len(body) - 1}/{len(body)}\r\nConnection: close\r\n\r\n"
                    ).encode()
                )
                writer.write(payload)
                await writer.drain()
            finally:
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = WebClient(limiters=RateLimiters(default_rate=100))
        try:
            ok = await asyncio.wait_for(
                client.download(f"http://127.0.0.1:{port}/a.mp4", tmp_path / "a.mp4"), timeout=30
            )
        finally:
            server.close()
            await server.wait_closed()
            await client.close()

        assert ok is True
        assert len(requests) == 2
        assert requests[0] is None and requests[1] is not None and requests[1].startswith("bytes=")
        assert (tmp_path / "a.mp4").read_bytes() == body

    @pytest.mark.asyncio
    async def test_reject_final_url_skips_body(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """终址被调用方拒收: 只发这一次 GET, 不读正文, 不落盘."""
        session = _RangeStubSession(_STREAM_BODY)
        client = _stream_client(monkeypatch, session)
        seen: list[str] = []

        def reject(final_url: str) -> bool:
            seen.append(final_url)
            return True

        assert await client.download("https://pics.example/a.jpg", tmp_path / "a.jpg", reject_final_url=reject) is False

        assert seen == ["https://pics.example/a.jpg"]
        assert session.calls == [("GET", None)]
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_http_error_fails(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        client = _blocked_client(monkeypatch, _StubSession(_StubResponse(url="https://pics.example/a.jpg", status=404)))

        assert await client.download("https://pics.example/a.jpg", tmp_path / "a.jpg") is False

        assert list(tmp_path.iterdir()) == []


class TestEgressGuard:
    """协议白名单对每次请求生效; 重定向由策略逐跳复查, 不交给 curl 跟随."""

    @pytest.mark.asyncio
    async def test_rejects_non_http_scheme_before_sending(self, monkeypatch: pytest.MonkeyPatch):
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession()
        stub_web_session(monkeypatch, client, session)

        with pytest.raises(RequestError):
            await client.request("GET", "file:///etc/passwd")

        assert session.calls == []

    @pytest.mark.asyncio
    async def test_rejects_private_target_before_sending(self, monkeypatch: pytest.MonkeyPatch):
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession()
        stub_web_session(monkeypatch, client, session)

        with pytest.raises(RequestError):
            await client.request("GET", "http://169.254.169.254/latest/meta-data/", egress=EgressPolicy())

        assert session.calls == []

    @pytest.mark.asyncio
    async def test_redirect_to_private_blocked(self, monkeypatch: pytest.MonkeyPatch, public_dns: None):
        """公开 URL 302 到内网: 只有首跳被发出, 第二跳在发出前被拒."""
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession(
            _StubResponse(status=302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        )
        stub_web_session(monkeypatch, client, session)

        with pytest.raises(RequestError):
            await client.request("GET", "https://public.example/logo.png", egress=EgressPolicy())

        assert [call["url"] for call in session.calls] == ["https://public.example/logo.png"]

    @pytest.mark.asyncio
    async def test_download_rejects_redirect_target_without_following(
        self, monkeypatch: pytest.MonkeyPatch, public_dns: None, tmp_path
    ):
        """下载的重定向目标被调用方拒收 (占位图): 不跟随, 只发首跳这一次请求."""
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession(
            _StubResponse(status=302, headers={"Location": "https://cdn.example/now_printing/now_printing.jpg"}),
            _StubResponse(content=b"placeholder-bytes", stream=True),
        )
        stub_web_session(monkeypatch, client, session)
        seen: list[str] = []

        def reject(final_url: str) -> bool:
            seen.append(final_url)
            return "now_printing" in final_url

        ok = await client.download(
            "https://public.example/a.jpg", tmp_path / "a.jpg", egress=EgressPolicy(), reject_final_url=reject
        )

        assert ok is False
        assert [call["url"] for call in session.calls] == ["https://public.example/a.jpg"]
        assert seen[-1] == "https://cdn.example/now_printing/now_printing.jpg"
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_redirect_to_public_followed(self, monkeypatch: pytest.MonkeyPatch, public_dns: None):
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession(
            _StubResponse(status=302, headers={"Location": "https://cdn.example/final.jpg"}),
            _StubResponse(content=b"jpeg-bytes"),
        )
        stub_web_session(monkeypatch, client, session)

        resp = await client.request("GET", "https://public.example/logo.png", egress=EgressPolicy())

        assert resp.content == b"jpeg-bytes"
        assert [call["url"] for call in session.calls] == [
            "https://public.example/logo.png",
            "https://cdn.example/final.jpg",
        ]
        assert all(call["allow_redirects"] is False for call in session.calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "method", "expected_method"),
        [
            (302, "POST", "GET"),
            (303, "POST", "GET"),
            # 探测用的 HEAD 不能被改成 GET, 否则会白读一遍正文
            (301, "HEAD", "HEAD"),
            (302, "HEAD", "HEAD"),
            (303, "HEAD", "HEAD"),
            # 301/302 只把 POST 改成 GET, 其它方法保留
            (301, "PUT", "PUT"),
            (307, "POST", "POST"),
            (308, "POST", "POST"),
        ],
    )
    async def test_redirect_rewrites_method(
        self,
        monkeypatch: pytest.MonkeyPatch,
        public_dns: None,
        status: int,
        method: str,
        expected_method: str,
    ):
        """重定向的方法改写与 curl 一致: 303 除 HEAD 外改 GET, 301/302 只改 POST."""
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession(
            _StubResponse(status=status, headers={"Location": "https://cdn.example/final.jpg"}),
            _StubResponse(content=b"ok"),
        )
        stub_web_session(monkeypatch, client, session)

        await client.request(cast("HttpMethod", method), "https://public.example/form", egress=EgressPolicy())

        assert [call["method"] for call in session.calls] == [method, expected_method]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "expected_body"),
        [
            # 改写成 GET 的跳转丢弃请求体
            (301, None),
            (302, None),
            (303, None),
            # 非改写重定向保留方法与请求体
            (307, b"payload"),
            (308, b"payload"),
        ],
    )
    async def test_redirect_body_follows_method(
        self, monkeypatch: pytest.MonkeyPatch, public_dns: None, status: int, expected_body: bytes | None
    ):
        """请求体只随方法一起改写, 与 curl 自身的跟随一致."""
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession(
            _StubResponse(status=status, headers={"Location": "https://cdn.example/final.jpg"}),
            _StubResponse(content=b"ok"),
        )
        stub_web_session(monkeypatch, client, session)

        await client.request("POST", "https://public.example/form", data=b"payload", egress=EgressPolicy())

        assert session.calls[0]["data"] == b"payload"
        assert session.calls[1]["data"] == expected_body
        assert session.calls[1]["json"] is None

    @pytest.mark.asyncio
    async def test_redirect_budget(self, monkeypatch: pytest.MonkeyPatch, public_dns: None):
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession(_StubResponse(status=302, headers={"Location": "https://public.example/loop"}))
        stub_web_session(monkeypatch, client, session)

        with pytest.raises(RequestError):
            await client.request("GET", "https://public.example/loop", egress=EgressPolicy(max_redirects=2))

        assert len(session.calls) == 3


_FAKE_LOOPBACK = "127.214.7.40"
"""本机 DNS 被改写时给出的回环段应答: 经代理的请求连不到它, 连接目标由代理解析."""


def _proxy_plan(*proxies: str | None) -> ExitRouter:
    """代理池里 ``pics.site.example`` 的出口: 每个代理一个出口, ``None`` 是直连出口."""
    exits = tuple(
        ExitSpec(name=f"e{i}", proxy=proxy, region="jp", group=f"e{i}", key=f"e{i}") for i, proxy in enumerate(proxies)
    )
    plan = SitePlan(sites=("site",), exits=exits, scope="site", sticky=False)
    return ExitRouter({"pics.site.example": plan}, ExitHealth(), RateLimiters(default_rate=100))


class TestProxiedSiteEgress:
    """(fork) 经代理发出时, 已登记站点的域名不按本机 DNS 的应答判内网 (``net/proxied_egress.py``)."""

    @pytest.fixture
    def fake_loopback_dns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _resolve(host: str, port: int) -> set[str]:
            try:
                return {str(ip_address(host))}
            except ValueError:
                return {_FAKE_LOOPBACK}

        monkeypatch.setattr("amane.net.egress.resolve_addresses", _resolve)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("proxy", "overrides", "router", "url", "use_proxy", "sent"),
        [
            # 全局 HTTP 代理 / socks5h: 站点图床由代理解析, 照常发出
            ("http://127.0.0.1:8080", {}, None, "https://pics.site.example/a.jpg", True, True),
            ("socks5h://127.0.0.1:1080", {}, None, "https://pics.site.example/a.jpg", True, True),
            # 站点级代理覆盖全局直连
            (None, {"pics.site.example": "http://127.0.0.1:8080"}, None, "https://pics.site.example/a.jpg", True, True),
            # 代理池里每个出口都是代理
            (
                None,
                {},
                _proxy_plan("http://127.0.0.1:8080", "http://127.0.0.1:8081"),
                "https://pics.site.example/a.jpg",
                True,
                True,
            ),
            # 直连、本机解析的 socks5、站点级直连、调用方要求直连: 本机应答就是连接目标, 照旧拒绝
            (None, {}, None, "https://pics.site.example/a.jpg", True, False),
            ("socks5://127.0.0.1:1080", {}, None, "https://pics.site.example/a.jpg", True, False),
            (
                "http://127.0.0.1:8080",
                {"pics.site.example": None},
                None,
                "https://pics.site.example/a.jpg",
                True,
                False,
            ),
            ("http://127.0.0.1:8080", {}, None, "https://pics.site.example/a.jpg", False, False),
            # 代理池里有直连出口: 这次可能直连, 照旧拒绝
            (None, {}, _proxy_plan("http://127.0.0.1:8080", None), "https://pics.site.example/a.jpg", True, False),
            # 不是站点域名 (含后缀相似的冒名域)、IP 字面量: 照旧拒绝
            ("http://127.0.0.1:8080", {}, None, "https://other.example/a.jpg", True, False),
            ("http://127.0.0.1:8080", {}, None, "https://evilsite.example/a.jpg", True, False),
            ("http://127.0.0.1:8080", {}, None, "http://127.0.0.1/a.jpg", True, False),
        ],
    )
    async def test_site_domain_via_proxy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        fake_loopback_dns: None,
        proxy: str | None,
        overrides: dict[str, str | None],
        router: ExitRouter | None,
        url: str,
        use_proxy: bool,
        sent: bool,
    ):
        client = WebClient(
            proxy=proxy,
            proxy_overrides=overrides,
            limiters=RateLimiters(default_rate=100),
            exit_router=router,
            site_domains=frozenset({"site.example"}),
        )
        session = _StubSession(_StubResponse(content=b"jpeg-bytes"))
        stub_web_session(monkeypatch, client, session)

        if sent:
            resp = await client.request("GET", url, egress=EgressPolicy(), use_proxy=use_proxy)
            assert resp.content == b"jpeg-bytes"
            assert [call["url"] for call in session.calls] == [url]
        else:
            with pytest.raises(EgressRejected, match="地址指向内网"):
                await client.request("GET", url, egress=EgressPolicy(), use_proxy=use_proxy)
            assert session.calls == []

    @pytest.mark.asyncio
    async def test_redirect_off_site_rechecked(self, monkeypatch: pytest.MonkeyPatch, fake_loopback_dns: None):
        """站点图床跳到别的主机: 第二跳不是站点域名, 照本机应答拒绝, 只发出首跳."""
        client = WebClient(
            proxy="http://127.0.0.1:8080",
            limiters=RateLimiters(default_rate=100),
            site_domains=frozenset({"site.example"}),
        )
        session = _StubSession(_StubResponse(status=302, headers={"Location": "http://intranet.other/x.jpg"}))
        stub_web_session(monkeypatch, client, session)

        with pytest.raises(EgressRejected):
            await client.request("GET", "https://pics.site.example/a.jpg", egress=EgressPolicy())

        assert [call["url"] for call in session.calls] == ["https://pics.site.example/a.jpg"]


class TestCloseResponse:
    """丢弃的应答: 先置中止标志再关闭; 关闭失败与空应答都不影响调用方."""

    @staticmethod
    def _stub(kind: str, records: list[str]) -> Any:
        class _Resp:
            def __init__(self) -> None:
                self.quit_now = asyncio.Event() if kind == "stream" else None

            async def aclose(self) -> None:
                aborted = self.quit_now is not None and self.quit_now.is_set()
                records.append("quit-then-close" if aborted else "close")
                if kind == "raises":
                    raise OSError("boom")

        return None if kind == "none" else _Resp()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            ("none", []),
            ("plain", ["close"]),
            # 非流式应答上置标志是空操作, 中止顺序只对流式应答可观察
            ("stream", ["quit-then-close"]),
            ("raises", ["close"]),
        ],
    )
    async def test_aborts_before_close(self, kind: str, expected: list[str]):
        records: list[str] = []

        await WebClient._close(self._stub(kind, records))

        assert records == expected


class TestBoundedDownload:
    """``max_bytes``: 不信任 Content-Length, 边收边写, 超限中止."""

    @pytest.mark.asyncio
    async def test_streams_under_cap(self, monkeypatch: pytest.MonkeyPatch, tmp_path, public_dns: None):
        client = WebClient(limiters=RateLimiters(default_rate=100))
        session = _StubSession(_StubResponse(content=b"x" * 1024))
        stub_web_session(monkeypatch, client, session)

        assert (
            await client.download(
                "https://pics.example/a.jpg", tmp_path / "a.bin", max_bytes=2048, egress=EgressPolicy()
            )
            is True
        )

        assert (tmp_path / "a.bin").read_bytes() == b"x" * 1024
        assert session.calls[0]["stream"] is True
        assert session.calls[0]["allow_redirects"] is False

    @pytest.mark.asyncio
    async def test_aborts_when_cap_exceeded(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """第三个分块越界时中止: 不落盘, 且必须切断上游而不是只停止消费."""
        client = WebClient(limiters=RateLimiters(default_rate=100))
        response = _StubResponse(chunks=[b"a" * 1024, b"b" * 1024, b"c" * 1024], stream=True)
        session = _StubSession(response)
        stub_web_session(monkeypatch, client, session)

        assert await client.download("https://pics.example/a.jpg", tmp_path / "a.bin", max_bytes=2048) is False

        assert not (tmp_path / "a.bin").exists()  # 失败不落盘
        assert response.quit_now is not None
        assert response.quit_now.is_set()

    @pytest.mark.asyncio
    async def test_failure_out_reports_size_cap(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        client = WebClient(limiters=RateLimiters(default_rate=100))
        stub_web_session(
            monkeypatch, client, _StubSession(_StubResponse(chunks=[b"a" * 1024, b"b" * 2048], stream=True))
        )
        failures: list[str] = []

        ok = await client.download(
            "https://pics.example/a.jpg", tmp_path / "a.bin", max_bytes=2048, failure_out=failures
        )

        assert ok is False and failures == [FAILURE_SIZE_CAP]

    @pytest.mark.asyncio
    async def test_failure_out_reports_permanent_request_errors(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path, public_dns: None
    ):
        """重定向超限与 TLS 校验失败标永久; 5xx 这类瞬时失败不标."""
        client = WebClient(limiters=RateLimiters(default_rate=100))
        loop = _StubSession(_StubResponse(status=302, headers={"Location": "https://public.example/loop"}))
        stub_web_session(monkeypatch, client, loop)
        failures: list[str] = []
        assert (
            await client.download(
                "https://public.example/loop",
                tmp_path / "a.bin",
                egress=EgressPolicy(max_redirects=1),
                failure_out=failures,
            )
            is False
        )
        assert failures == [FAILURE_PERMANENT]

        from curl_cffi import CurlError

        client = WebClient(max_retries=0, limiters=RateLimiters(default_rate=100))
        stub_web_session(
            monkeypatch,
            client,
            _CurlRaisingSession(CurlError("SSL certificate problem", CurlECode.PEER_FAILED_VERIFICATION)),
        )
        failures = []
        assert (
            await client.download("https://self-signed.example/a.jpg", tmp_path / "b.bin", failure_out=failures)
            is False
        )
        assert failures == [FAILURE_PERMANENT]

        client = WebClient(max_retries=0, limiters=RateLimiters(default_rate=100))
        stub_web_session(monkeypatch, client, _StubSession(_StubResponse(status=503)))
        failures = []
        statuses: list[int] = []
        assert (
            await client.download(
                "https://pics.example/c.jpg", tmp_path / "c.bin", failure_out=failures, status_out=statuses
            )
            is False
        )
        assert failures == [] and statuses == [503]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "answer", "expect"),
        [
            # DNS 把图床答成 127.x (过滤 / 劫持, 间歇出现): 拒绝但不标永久, 调用方按临时失败过一阵再试.
            ("https://image.example/a.jpg", "127.10.20.30", []),
            # IP 字面量的内网目标: 标永久.
            ("http://127.0.0.1/a.jpg", "127.0.0.1", [FAILURE_PERMANENT]),
        ],
    )
    async def test_failure_out_on_internal_target(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path, url: str, answer: str, expect: list[str]
    ):
        async def _resolve(host: str, port: int) -> set[str]:
            return {answer}

        monkeypatch.setattr("amane.net.egress.resolve_addresses", _resolve)
        client = WebClient(max_retries=0, limiters=RateLimiters(default_rate=100))
        session = _StubSession(_StubResponse(chunks=[b"x"], stream=True))
        stub_web_session(monkeypatch, client, session)
        failures: list[str] = []
        statuses: list[int] = []

        ok = await client.download(
            url, tmp_path / "a.bin", egress=EgressPolicy(), failure_out=failures, status_out=statuses
        )

        assert ok is False and failures == expect and statuses == []
        assert not (tmp_path / "a.bin").exists()

    @pytest.mark.asyncio
    async def test_cap_cuts_upstream_transfer(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """真实上游: 超限后连接被切断, 不会把整份正文传完 (只停止消费时服务端会发满).

        curl 在后台把正文读进无界队列, 消费方落后时 loopback 足以在越限之前传完整份正文, 判别随之失效.
        服务端因此先发出越过上限的一段, 等客户端开始中止才继续发送: 剩余正文能否发满只取决于连接是否被切断.
        """
        total = 64 * 1024 * 1024
        head = 1024 * 1024
        chunk = b"x" * 65536
        sent = 0
        aborting = asyncio.Event()
        finished = asyncio.Event()

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal sent
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: " + str(total).encode() + b"\r\nConnection: close\r\n\r\n"
            )
            try:
                for _ in range(total // len(chunk)):
                    if sent == head:
                        await aborting.wait()
                    writer.write(chunk)
                    await writer.drain()
                    sent += len(chunk)
            except ConnectionError:
                pass
            finally:
                finished.set()
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = WebClient(limiters=RateLimiters(default_rate=100))
        close = client._close

        async def close_after_signal(resp: Any) -> None:
            aborting.set()
            await close(resp)

        monkeypatch.setattr(client, "_close", close_after_signal)
        try:
            ok = await asyncio.wait_for(
                client.download(f"http://127.0.0.1:{port}/big.bin", tmp_path / "big.bin", max_bytes=128 * 1024),
                timeout=10,
            )
            assert ok is False
            await asyncio.wait_for(finished.wait(), timeout=10)
        finally:
            server.close()
            await server.wait_closed()
            await client.close()

        # 判别边界落在「有没有切断」: 内核收发缓冲会吃掉几 MiB, 不能按 MB 级余量断言
        assert sent < total // 2


class TestCloudflareChallenge:
    """质询应答: 调用方能转浏览器 (``challenge_fails_fast``) 时一次失败, 否则照旧轮换 / 重试, 日志按场合降级."""

    _BODY = b"<script>window._cf_chl_opt={cvId:'3'}</script>"
    _URL = "https://www.javlibrary.com/cn/"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "headers", "body"),
        [
            (403, {}, _BODY),
            (403, {"cf-mitigated": "challenge"}, b""),
            (429, {"cf-mitigated": "challenge"}, b""),
            (429, {}, _BODY),
            (503, {"cf-mitigated": "Challenge"}, b"x"),
            (503, {}, b"<title>Just a moment...</title> cloudflare"),
        ],
    )
    async def test_fast_fail_sends_single_request(
        self, monkeypatch: pytest.MonkeyPatch, status: int, headers: dict[str, str], body: bytes
    ):
        session = _StubSession(_StubResponse(status=status, headers=headers, content=body))
        client = _blocked_client(monkeypatch, session, max_retries=3)

        with pytest.raises(RequestError) as exc_info:
            await client.request("GET", self._URL, challenge_fails_fast=True)

        # 403 先换 ``challenge_rotations`` (默认 2) 个没试过的指纹再交出去; 429 / 503 不是「指纹被拒」的状态码, 不换
        assert len(session.calls) == (len(_IMPERSONATE_OPTIONS) if status == 403 else 1)
        assert exc_info.value.reason is FailureReason.CLOUDFLARE_CHALLENGE

    @pytest.mark.asyncio
    async def test_fast_fail_logs_info_only(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=403, content=self._BODY))
        client = _blocked_client(monkeypatch, session)

        with structlog.testing.capture_logs() as logs, pytest.raises(RequestError):
            await client.request("GET", self._URL, challenge_fails_fast=True)

        assert [e["log_level"] for e in logs if e["event"] == "request failed"] == ["info"]
        assert {e["log_level"] for e in logs if e["event"] == "impersonate rotated"} <= {"info"}

    @pytest.mark.asyncio
    async def test_without_fast_fail_still_rotates_and_final_failure_is_error(self, monkeypatch: pytest.MonkeyPatch):
        """get_json / get_bytes / download 等无处可转的调用: 轮换照旧, 过程日志降 info, 最终失败仍 error."""
        session = _StubSession(_StubResponse(status=403, content=self._BODY))
        client = _blocked_client(monkeypatch, session)

        with structlog.testing.capture_logs() as logs, pytest.raises(RequestError) as exc_info:
            await client.request("GET", self._URL)

        assert len(session.calls) == len(_IMPERSONATE_OPTIONS)  # 质询: 池里的指纹都试一遍 (``challenge_rotations``)
        assert exc_info.value.reason is FailureReason.CLOUDFLARE_CHALLENGE
        assert [e["log_level"] for e in logs if e["event"] == "request failed"] == ["error"]
        assert {e["log_level"] for e in logs if e["event"] == "impersonate rotated"} == {"info"}

    @pytest.mark.asyncio
    async def test_plain_403_rotates_and_logs_warning_and_error(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=403, content=b"forbidden"))
        client = _blocked_client(monkeypatch, session)

        with structlog.testing.capture_logs() as logs, pytest.raises(RequestError) as exc_info:
            await client.request("GET", "https://blocked.example/x", challenge_fails_fast=True)

        assert len(session.calls) == _MAX_IMPERSONATE_ROTATIONS + 1
        assert exc_info.value.reason is FailureReason.HTTP_ERROR
        assert [e["log_level"] for e in logs if e["event"] == "request failed"] == ["error"]
        assert {e["log_level"] for e in logs if e["event"] == "impersonate rotated"} == {"warning"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 406])
    async def test_rotate_on_block_false_sends_a_single_request(self, monkeypatch: pytest.MonkeyPatch, status: int):
        """(fork) 名单来源取页: 403 / 406 不换指纹重发, 只发 1 次."""
        session = _StubSession(_StubResponse(status=status, content=b"forbidden"))
        client = _blocked_client(monkeypatch, session)

        with pytest.raises(RequestError):
            await client.request("GET", "https://blocked.example/x", max_attempts=1, rotate_on_block=False)

        assert len(session.calls) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [429, 503])
    async def test_plain_retryable_status_still_retries_with_fast_fail(
        self, monkeypatch: pytest.MonkeyPatch, status: int
    ):
        """没有质询特征的 429 / 503 不是质询: 照常重试."""
        session = _StubSession(_StubResponse(status=status, content=b"slow down"))
        client = _blocked_client(monkeypatch, session, max_retries=2)

        with pytest.raises(RequestError):
            await client.request("GET", self._URL, challenge_fails_fast=True)

        assert len(session.calls) == 3


class TestFailFastStatuses:
    _URL = "https://archive.example/x"

    @pytest.mark.asyncio
    async def test_fail_fast_429_is_not_retried_and_carries_retry_after(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=429, content=b"slow", headers={"Retry-After": "42"}))
        client = _blocked_client(monkeypatch, session, max_retries=2)

        with pytest.raises(RequestError) as exc_info:
            await client.request("GET", self._URL, fail_fast_statuses=frozenset({429}))

        assert len(session.calls) == 1
        assert exc_info.value.reason is FailureReason.RATE_LIMITED
        assert exc_info.value.failure is not None and exc_info.value.failure.retry_after == 42.0

    @pytest.mark.asyncio
    async def test_download_fail_fast_429_reports_status_and_retry_after(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ):
        """(fork) 下载也能把 429 交给调用方: 不重试, 状态码与 Retry-After 带出."""
        session = _StubSession(_StubResponse(status=429, content=b"slow", headers={"Retry-After": "42"}))
        client = _blocked_client(monkeypatch, session, max_retries=2)
        statuses: list[int] = []
        waits: list[float] = []

        ok = await client.download(
            self._URL,
            tmp_path / "x.bin",
            status_out=statuses,
            fail_fast_statuses=frozenset({429}),
            retry_after_out=waits,
        )

        assert ok is False
        assert len(session.calls) == 1
        assert statuses == [429]
        assert waits == [42.0]

    @pytest.mark.asyncio
    async def test_other_retryable_status_still_retries(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=503, content=b"busy"))
        client = _blocked_client(monkeypatch, session, max_retries=2)

        with pytest.raises(RequestError):
            await client.request("GET", self._URL, fail_fast_statuses=frozenset({429}))

        assert len(session.calls) == 3

    @pytest.mark.asyncio
    async def test_default_429_still_retries(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=429, content=b"slow", headers={"Retry-After": "9"}))
        client = _blocked_client(monkeypatch, session, max_retries=2)

        with pytest.raises(RequestError):
            await client.request("GET", self._URL)

        assert len(session.calls) == 3


class TestParseRetryAfter:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("30", 30.0),
            (" 7 ", 7.0),
            ("0", None),
            (None, None),
            ("", None),
            ("soon", None),
            ("Thu, 01 Jan 1970 00:01:40 GMT", 60.0),
            ("Thu, 01 Jan 1970 00:00:10 GMT", None),
            ("Thu, 01 Jan 1970 00:01:40 -0000", 60.0),  # 无时区写法: 按 UTC, 不抛 OSError
            ("Thu, 01 Jan 1970 00:01:40 +0000", 60.0),
            ("Fri, 31 Dec 9999 23:59:59 GMT", 253402300799.0 - 40.0),
            ("inf", None),
            ("nan", None),
            ("Mon, 99 Foo 2020 99:99:99 GMT", None),
        ],
    )
    def test_parse(self, value: str | None, expected: float | None):
        assert parse_retry_after(value, now=40.0) == expected


class TestRemoteInfoAndHead:
    """``remote_info`` 口径、``head_info`` 对错误码的处理、``download`` 的 ``info_out``."""

    URL = "https://pics.example/a.jpg"

    @staticmethod
    def _info(headers: dict[str, str], *, status: int = 200, head: bool = False):
        from amane.net.http import remote_info

        resp = _StubResponse(url="https://pics.example/a.jpg", status=status, headers=headers)
        return remote_info(cast("Any", resp), "x", head=head)

    def test_content_encoding_makes_length_unknown(self):
        assert self._info({"Content-Length": "10", "Content-Encoding": "gzip"}).length is None

    def test_identity_encoding_counts_as_unencoded(self):
        assert self._info({"Content-Length": "10", "Content-Encoding": "identity"}).length == 10

    def test_illegal_content_length_is_unknown(self):
        assert self._info({"Content-Length": "abc"}).length is None
        assert self._info({}).length is None

    def test_head_zero_length_is_unknown_but_get_zero_is_kept(self):
        assert self._info({"Content-Length": "0"}, head=True).length is None
        assert self._info({"Content-Length": "0"}).length == 0

    def test_error_status_length_is_unknown_and_status_recorded(self):
        info = self._info({"Content-Length": "99", "Content-Type": "Application/XML"}, status=403)
        assert info.length is None
        assert info.status == 403
        assert info.content_type == "application/xml"

    @pytest.mark.asyncio
    async def test_head_405_is_not_a_failure(self, monkeypatch: pytest.MonkeyPatch):
        """405 带状态码交回: 不记 ERROR (通用失败路径), 调用方按 unverifiable 处理."""
        session = _StubSession(_StubResponse(url=self.URL, status=405))
        client = _blocked_client(monkeypatch, session)
        with structlog.testing.capture_logs() as logs:
            info = await client.head_info(self.URL)
        assert info is not None
        assert info.status == 405
        assert not [e for e in logs if e["log_level"] == "error"]
        assert len(session.calls) == 1

    @pytest.mark.asyncio
    async def test_host_with_repeated_405_is_not_probed_again(self, monkeypatch: pytest.MonkeyPatch):
        """Q221: 某主机对 HEAD 连续 3 次回 405 (期间没有成功) 后暂不再发 HEAD, 交回 skipped 的 405; 别的主机照常; 6 小时后重试."""
        session = _StubSession(_StubResponse(url=self.URL, status=405))
        client = _blocked_client(monkeypatch, session)
        for _ in range(3):
            info = await client.head_info(self.URL)
            assert info is not None and info.status == 405 and not info.skipped
        assert len(session.calls) == 3

        skipped = await client.head_info("https://pics.example/b.jpg")
        assert skipped is not None and skipped.skipped and skipped.status == 405
        assert len(session.calls) == 3  # 没有再发

        other = _StubSession(_StubResponse(url="https://other.example/a.jpg", status=200))
        stub_web_session(monkeypatch, client, other)
        assert await client.head_info("https://other.example/a.jpg") is not None
        assert len(other.calls) == 1

        assert client._head_skip_until["pics.example"] - time.monotonic() == pytest.approx(6 * 3600, abs=60)
        client._head_skip_until["pics.example"] = time.monotonic() - 1  # 6 小时过去
        stub_web_session(monkeypatch, client, session)
        retried = await client.head_info(self.URL)
        assert retried is not None and not retried.skipped
        assert len(session.calls) == 4

    @pytest.mark.asyncio
    async def test_405_streak_is_cleared_by_success(self, monkeypatch: pytest.MonkeyPatch):
        """Q221: 中间有一次成功, 连续计数清零: 405 / 405 / 200 / 405 / 405 之后仍照常发 HEAD."""
        statuses = [405, 405, 200, 405, 405]
        client = _blocked_client(monkeypatch, _StubSession(_StubResponse(url=self.URL, status=405)))
        for status in statuses:
            stub_web_session(monkeypatch, client, _StubSession(_StubResponse(url=self.URL, status=status)))
            info = await client.head_info(self.URL)
            assert info is not None and not info.skipped
        session = _StubSession(_StubResponse(url=self.URL, status=200))
        stub_web_session(monkeypatch, client, session)
        assert (await client.head_info(self.URL)) is not None
        assert len(session.calls) == 1

    @pytest.mark.asyncio
    async def test_head_403_does_not_rotate_fingerprint(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(url=self.URL, status=403, headers={"Content-Type": "application/xml"}))
        client = _blocked_client(monkeypatch, session)
        info = await client.head_info(self.URL)
        assert info is not None
        assert (info.status, info.content_type) == (403, "application/xml")
        assert len(session.calls) == 1  # 没换指纹重发
        assert client._fingerprints.select("pics.example") == _IMPERSONATE_OPTIONS[0]

    @pytest.mark.asyncio
    async def test_head_sends_identity_encoding_and_returns_headers(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(
            _StubResponse(url=self.URL, headers={"Content-Length": "42", "ETag": 'W/"x"', "Last-Modified": "lm"})
        )
        client = _blocked_client(monkeypatch, session)
        info = await client.head_info(self.URL)
        assert session.calls[0]["method"] == "HEAD"
        assert session.calls[0]["headers"]["Accept-Encoding"] == "identity"
        assert info is not None
        assert (info.length, info.etag, info.last_modified, info.status) == (42, 'W/"x"', "lm", 200)

    @pytest.mark.asyncio
    async def test_head_network_error_returns_none(self, monkeypatch: pytest.MonkeyPatch):
        from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError

        class _Boom:
            async def request(self, *_a: Any, **_k: Any) -> Any:
                raise CurlConnectionError("down")

        client = _blocked_client(monkeypatch, cast("Any", _StubSession()), max_retries=0)
        stub_web_session(monkeypatch, client, _Boom())
        assert await client.head_info(self.URL) is None

    @pytest.mark.asyncio
    async def test_download_fills_info_out_from_first_response_after_resume(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        session = _RangeStubSession(_STREAM_BODY, cut_after=[300_000], extra_headers={"ETag": '"e1"'})
        client = _stream_client(monkeypatch, session)
        out: list[Any] = []
        assert await client.download("https://pics.example/a.jpg", tmp_path / "a.jpg", info_out=out) is True
        assert len(out) == 1
        assert out[0].length == len(_STREAM_BODY)  # 首个应答的长度, 不是续传那段的
        assert out[0].etag == '"e1"'

    @pytest.mark.asyncio
    async def test_download_failure_leaves_info_out_empty(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        session = _RangeStubSession(_STREAM_BODY, cut_after=[100_000] * 10)
        client = _stream_client(monkeypatch, session)
        out: list[Any] = []
        assert await client.download("https://pics.example/a.jpg", tmp_path / "a.jpg", info_out=out) is False
        assert out == []


class _CurlRaisingSession:
    """每次请求都抛同一个 ``CurlError``, 记录出站参数."""

    def __init__(self, error: Exception) -> None:
        self.calls: list[dict[str, Any]] = []
        self._error = error

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        raise self._error


class TestTlsVerify:
    """Q145: 默认校验 HTTPS 证书; 只有 ``network.tls_insecure_hosts`` 里的主机 (含子域名) 放行."""

    def test_verifies_by_default(self):
        client = WebClient(limiters=RateLimiters(default_rate=100))
        assert client.verifies_tls("www.javbus.com")
        assert client.verifies_tls(None)

    def test_allowlist_matches_host_and_subdomains_only(self):
        client = WebClient(limiters=RateLimiters(default_rate=100), tls_insecure_hosts=["bad.example"])
        assert not client.verifies_tls("bad.example")
        assert not client.verifies_tls("img.BAD.example")
        assert client.verifies_tls("notbad.example")
        assert client.verifies_tls("bad.example.com")

    @pytest.mark.asyncio
    async def test_request_passes_verify_per_host(self, monkeypatch: pytest.MonkeyPatch):
        client = WebClient(limiters=RateLimiters(default_rate=100), tls_insecure_hosts=["bad.example"])
        session = _StubSession(_StubResponse(status=200))
        stub_web_session(monkeypatch, client, session)

        await client.request("GET", "https://good.example/x")
        await client.request("GET", "https://cdn.bad.example/x")

        assert [call["verify"] for call in session.calls] == [True, False]

    @pytest.mark.asyncio
    async def test_cert_failure_is_not_retried_and_names_setting(self, monkeypatch: pytest.MonkeyPatch):
        from curl_cffi import CurlError

        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        client = WebClient(max_retries=2, limiters=RateLimiters(default_rate=100))
        session = _CurlRaisingSession(CurlError("SSL certificate problem", CurlECode.PEER_FAILED_VERIFICATION))
        stub_web_session(monkeypatch, client, session)

        with pytest.raises(RequestError) as info:
            await client.request("GET", "https://self-signed.example/x")

        assert len(session.calls) == 1
        failure = info.value.failure
        assert failure is not None
        assert "network.tls_insecure_hosts" in failure.message

    @pytest.mark.asyncio
    async def test_other_curl_errors_still_retry(self, monkeypatch: pytest.MonkeyPatch):
        from curl_cffi import CurlError

        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        client = WebClient(max_retries=2, limiters=RateLimiters(default_rate=100))
        session = _CurlRaisingSession(CurlError("timed out", CurlECode.OPERATION_TIMEDOUT))
        stub_web_session(monkeypatch, client, session)

        with pytest.raises(RequestError):
            await client.request("GET", "https://slow.example/x")

        assert len(session.calls) == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("code", "use_proxy", "down"),
        [
            (CurlECode.COULDNT_CONNECT, True, True),
            (CurlECode.COULDNT_RESOLVE_PROXY, True, True),
            (CurlECode.COULDNT_CONNECT, False, False),  # 直连: 站点自己连不上
            (CurlECode.PROXY, True, False),  # 代理握手失败: SOCKS5 连不上目标站也报这个
            (CurlECode.OPERATION_TIMEDOUT, True, False),
        ],
    )
    async def test_refused_proxy_is_told_apart(
        self, monkeypatch: pytest.MonkeyPatch, code: CurlECode, use_proxy: bool, down: bool
    ) -> None:
        """(fork) 代理程序没开着: 请求没发到站点, 失败消息要能认出来 (重试次数据此不计)."""
        from curl_cffi import CurlError

        client = WebClient(max_retries=0, limiters=RateLimiters(default_rate=100), proxy="http://127.0.0.1:9")
        stub_web_session(monkeypatch, client, _CurlRaisingSession(CurlError("Failed to connect", code)))
        with pytest.raises(RequestError) as caught:
            await client.request("GET", "https://site.example/x", use_proxy=use_proxy)
        assert proxy_was_down(caught.value.detail) is down
        assert caught.value.reason is FailureReason.NETWORK

    def test_config_normalizes_hosts(self):
        hot = HotSettings.model_validate(
            {"network": {"tls_insecure_hosts": ["https://Bad.Example:8443/path", "bad.example", " ", "x.test"]}}
        )
        assert hot.network.tls_insecure_hosts == ["bad.example", "x.test"]
        assert HotSettings().network.tls_insecure_hosts == []

    def test_network_stack_wires_setting(self):
        hot = HotSettings.model_validate({"network": {"tls_insecure_hosts": ["bad.example"]}})
        stack = build_network_stack(hot)
        assert not stack.web_client.verifies_tls("bad.example")
        assert stack.web_client.verifies_tls("good.example")


class TestPeekBytes:
    """``peek_bytes``: 只取开头一段 (读图片尺寸), 带 Range, 读够即切断, 不抛异常."""

    URL = "https://pics.example/a.jpg"

    @pytest.mark.asyncio
    async def test_reads_only_limit_and_stops_consuming(self, monkeypatch: pytest.MonkeyPatch):
        body = bytes(range(256)) * 4
        consumed: list[int] = []

        class _Counting(_StubResponse):
            async def aiter_content(self) -> AsyncIterator[bytes]:
                for index, chunk in enumerate(self._chunks):
                    consumed.append(index)
                    yield chunk

        session = _StubSession(
            _Counting(url=self.URL, status=206, chunks=[body[:300], body[300:600], body[600:]], stream=True)
        )
        client = _blocked_client(monkeypatch, session)
        result = await client.peek_bytes(self.URL, 500)
        assert result.data == body[:500]
        assert (result.status, result.final_url, result.error) == (206, self.URL, None)
        assert consumed == [0, 1]  # 读够 500 字节就停, 第三块没有被消费
        assert session.calls[0]["method"] == "GET"
        assert session.calls[0]["headers"]["Range"] == "bytes=0-499"
        assert len(session.calls) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "headers", "data", "http_status"),
        [
            (200, {}, b"abc", 200),  # 忽略 Range 回 200 照样可用
            (404, {}, None, 404),
            (403, {}, None, 403),
            (500, {}, None, 500),
            (206, {"Content-Encoding": "gzip"}, None, 206),  # 编码流的字节位置不可信
        ],
    )
    async def test_status_and_encoding(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        headers: dict[str, str],
        data: bytes | None,
        http_status: int,
    ):
        session = _StubSession(_StubResponse(url=self.URL, status=status, headers=headers, content=b"abc", stream=True))
        client = _blocked_client(monkeypatch, session)
        result = await client.peek_bytes(self.URL, 100)
        assert (result.data, result.status) == (data, http_status)

    @pytest.mark.asyncio
    async def test_final_url_is_reported(self, monkeypatch: pytest.MonkeyPatch):
        final = "https://pics.example/common/now_printing.jpg"
        session = _StubSession(_StubResponse(url=final, status=200, content=b"abc", stream=True))
        client = _blocked_client(monkeypatch, session)
        assert (await client.peek_bytes(self.URL, 100)).final_url == final

    @pytest.mark.asyncio
    async def test_network_error_has_no_status(self, monkeypatch: pytest.MonkeyPatch):
        from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError

        class _Boom:
            async def request(self, *_a: Any, **_k: Any) -> Any:
                raise CurlConnectionError("down")

        client = _blocked_client(monkeypatch, cast("Any", _Boom()))
        result = await client.peek_bytes(self.URL, 100)
        assert (result.data, result.status) == (None, None)
        assert result.error

    @pytest.mark.asyncio
    async def test_private_address_is_refused_before_any_request(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(url=self.URL, content=b"abc", stream=True))
        client = _blocked_client(monkeypatch, session)
        result = await client.peek_bytes("http://127.0.0.1/a.jpg", 100, egress=EgressPolicy())
        assert (result.data, result.status) == (None, None)
        assert session.calls == []

    @pytest.mark.asyncio
    async def test_request_gate_skip_sends_nothing(self, monkeypatch: pytest.MonkeyPatch):
        """逐请求闸门 (账号停用 / 预算) 不放行: 没有请求发出, 也不抛异常."""

        class _Sessions:
            def request_gate(self, _host: str) -> str:
                return "budget exhausted"

            def record_request(self, _host: str) -> None:
                return

        session = _StubSession(_StubResponse(url=self.URL, content=b"abc", stream=True))
        client = _blocked_client(monkeypatch, session, sessions=cast("Any", _Sessions()))
        result = await client.peek_bytes(self.URL, 100)
        assert (result.data, result.status) == (None, None)
        assert session.calls == []


class TestLoggedUrlsRedacted:
    """(fork) 换指纹、重试、失败三处日志记脱敏后的地址: 订阅地址的 passkey 之类不进日志."""

    _URL = "https://tracker.example/rss?passkey=abc123def456&cat=4"

    @staticmethod
    def _assert_clean(logs: Sequence[Mapping[str, object]], *events: str) -> None:
        seen = {e["event"] for e in logs}
        assert set(events) <= seen, seen
        for entry in logs:
            assert "abc123def456" not in str(entry), entry

    @pytest.mark.asyncio
    async def test_rotation_and_failure(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=403, content=b"forbidden"))
        client = _blocked_client(monkeypatch, session)
        with structlog.testing.capture_logs() as logs, pytest.raises(RequestError):
            await client.request("GET", self._URL, challenge_fails_fast=True)
        self._assert_clean(logs, "impersonate rotated", "request failed")

    @pytest.mark.asyncio
    async def test_retry(self, monkeypatch: pytest.MonkeyPatch):
        session = _StubSession(_StubResponse(status=503, content=b"busy"))
        client = _blocked_client(monkeypatch, session, max_retries=2)
        with structlog.testing.capture_logs() as logs, pytest.raises(RequestError):
            await client.request("GET", self._URL)
        self._assert_clean(logs, "request retry", "request failed")


def test_log_scrubber_redacts_every_url_field() -> None:
    """(fork) 日志处理器把 url / *_url 字段一律脱敏: 网络层其余记 url=url 的地方 (403 换完指纹、TLS 失败等) 一并盖住."""
    from amane.secret_scrub import scrub_event_dict

    out = scrub_event_dict(
        None,
        "info",
        {
            "event": "host rejected every fingerprint",
            "url": "https://tracker.example/rss?passkey=abc123def456",
            "final_url": "https://tracker.example/dl?rsskey=zyx987wvu654",
            "note": "plain",
        },
    )
    assert "abc123def456" not in out["url"] and "zyx987wvu654" not in out["final_url"]
    assert out["note"] == "plain"
