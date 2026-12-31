"""站点读写网关: 页面判定 (登录页 / 认不出)、写接口参数与状态码处理、请求失败的分类."""

import asyncio
from typing import Any

import pytest

from amane.crawlers.http import HttpClient
from amane.javlibrary_sync.errors import ItemFailed, StopReason, SyncStopped
from amane.javlibrary_sync.gateway import (
    FAVORITE_TYPE,
    HttpGateway,
    describe_write_error,
    translate_source_error,
    write_error_code,
    write_succeeded,
)
from amane.javlibrary_sync.parse import ListKind
from amane.javlibrary_sync.plan import StateKind
from amane.net.browser import BrowserBackendName, FormPostResult, SolverBackend
from amane.net.errors import FailureReason, SourceError
from amane.net.site_session import BUDGET_EXHAUSTED_DETAIL, CIRCUIT_OPEN_DETAIL
from tests.javlibrary_sync.conftest import load_fixture
from tests.net.test_solver_post import _GET_WITH_CLEARANCE, SECRET, _pool, _Poster, _Web

pytestmark = pytest.mark.asyncio(loop_scope="function")

BASE = "https://www.javlibrary.com"
_LOGIN_PAGE = '<html><input type="text" id="userid"/><input type="password" id="password"/></html>'


class FakeClient:
    """``HttpClient`` 的最小替身: 记录请求, 回放页面或抛错; 总闸可编程."""

    def __init__(self) -> None:
        self.pages: dict[str, str | Exception] = {}
        self.post_result: FormPostResult | Exception = FormPostResult(200, '{"ERROR": 1}')
        self.gate: tuple[str | None, bool] = (None, False)
        self.gets: list[str] = []
        self.posts: list[tuple[str, dict[str, str]]] = []
        self.tripped: list[tuple[str | None, bool]] = []
        self.probes_ended = 0

    def access_gate(self) -> tuple[str | None, bool]:
        return self.gate

    def end_probe(self) -> None:
        self.probes_ended += 1

    def trip_login_circuit(self, detail: str | None = None, *, strong: bool = True, seq: int | None = None) -> None:
        self.tripped.append((detail, strong))

    async def get_html(self, url: str, **_: Any) -> str:
        self.gets.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page

    async def post_form_via_solver(self, url: str, *, data: dict[str, str], **_: Any) -> FormPostResult:
        self.posts.append((url, dict(data)))
        if isinstance(self.post_result, Exception):
            raise self.post_result
        return self.post_result


def _gateway(client: FakeClient) -> HttpGateway:
    return HttpGateway(client, BASE + "/")  # type: ignore[arg-type]


async def test_fetch_list_builds_url_and_parses_fixture() -> None:
    client = FakeClient()
    client.pages[f"{BASE}/cn/mv_wanted.php?page=3"] = load_fixture("wanted.html")

    page = await _gateway(client).fetch_list(ListKind.WANTED, 3)

    assert len(page.entries) == 20 and page.last_page == 23
    assert client.gets == [f"{BASE}/cn/mv_wanted.php?page=3"]


async def test_login_page_trips_the_existing_login_circuit_and_stops() -> None:
    client = FakeClient()
    client.pages[f"{BASE}/cn/mv_owned.php?page=1"] = _LOGIN_PAGE

    with pytest.raises(SyncStopped) as stopped:
        await _gateway(client).fetch_list(ListKind.OWNED, 1)

    assert stopped.value.reason is StopReason.LOGIN_LOST
    assert client.tripped == [("login_required", True)]


async def test_unrecognized_list_page_stops_without_tripping_login() -> None:
    client = FakeClient()
    client.pages[f"{BASE}/cn/mv_owned.php?page=1"] = "<html>changed</html>"

    with pytest.raises(SyncStopped) as stopped:
        await _gateway(client).fetch_list(ListKind.OWNED, 1)

    assert stopped.value.reason is StopReason.PAGE_UNRECOGNIZED and client.tripped == []


@pytest.mark.parametrize(
    ("gate_detail", "reason"),
    [
        (BUDGET_EXHAUSTED_DETAIL, StopReason.BUDGET_EXHAUSTED),
        (CIRCUIT_OPEN_DETAIL, StopReason.LOGIN_LOST),
        ("account_suspended", StopReason.ACCOUNT_SUSPENDED),
    ],
)
async def test_site_gate_blocks_before_any_request(gate_detail: str, reason: StopReason) -> None:
    client = FakeClient()
    client.gate = (gate_detail, False)

    with pytest.raises(SyncStopped) as stopped:
        await _gateway(client).fetch_list(ListKind.OWNED, 1)
    with pytest.raises(SyncStopped):
        await _gateway(client).write(StateKind.OWNED, "1", add=True)

    assert stopped.value.reason is reason
    assert client.gets == [] and client.posts == []


async def test_probe_slot_is_released_after_the_request() -> None:
    client = FakeClient()
    client.gate = (None, True)
    client.pages[f"{BASE}/cn/mv_owned.php?page=1"] = load_fixture("owned.html")

    await _gateway(client).fetch_list(ListKind.OWNED, 1)

    assert client.probes_ended == 1


async def test_write_payload_uses_the_type_mapping_and_ajax_id() -> None:
    client = FakeClient()
    gateway = _gateway(client)

    await gateway.write(StateKind.OWNED, "585446", add=True)
    await gateway.write(StateKind.WATCHED, "585446", add=False)

    # 站点脚本 (videocensored.min.js) 的对应: watched 1, owned 2, subscribed 3 —— 与页面按钮顺序不同.
    assert FAVORITE_TYPE == {"watched": 1, "owned": 2, "subscribed": 3}
    assert client.posts == [
        (f"{BASE}/ajax/ajax_cv_favoriteadd.php", {"type": "2", "targetid": "585446"}),
        (f"{BASE}/ajax/ajax_cv_favoriteremove.php", {"type": "1", "targetid": "585446"}),
    ]


@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        (FormPostResult(200, '{"ERROR": 1}'), None),
        (FormPostResult(204, ""), "http_204"),  # 不是站点脚本认的成功应答
        (FormPostResult(200, '{"ERROR": -2}'), "site_error_-2"),
        # 12-15 对真实账号实测的原样应答 (浏览器渲染 JSON 的 body 形态)
        (FormPostResult(200, '<html><head></head><body>{"ERROR":-1,"ID":""}</body></html>'), "site_error_-1"),
        (FormPostResult(403, "forbidden"), StopReason.WRITE_REJECTED),
        (FormPostResult(401, ""), StopReason.WRITE_REJECTED),
        (FormPostResult(500, "boom"), "http_500"),
        (FormPostResult(404, ""), "http_404"),
        (FormPostResult(200, _LOGIN_PAGE.replace("id=", 'type="password" id=')), StopReason.LOGIN_LOST),
    ],
    ids=["200", "204", "200-error", "body-wrapped-error-1", "403", "401", "500", "404", "login-page-body"],
)
async def test_write_status_handling(result: FormPostResult, outcome: StopReason | str | None) -> None:
    client = FakeClient()
    client.post_result = result
    gateway = _gateway(client)

    if outcome is None:
        await gateway.write(StateKind.OWNED, "1", add=True)
    elif isinstance(outcome, StopReason):
        with pytest.raises(SyncStopped) as stopped:
            await gateway.write(StateKind.OWNED, "1", add=True)
        assert stopped.value.reason is outcome
    else:
        with pytest.raises(ItemFailed) as failed:
            await gateway.write(StateKind.OWNED, "1", add=True)
        assert failed.value.category == outcome


@pytest.mark.parametrize(
    ("answers", "posts", "sent"),
    [([False], 0, False), ([True, False], 1, False), ([True, True], 2, None)],
    ids=["cancelled-after-reopening", "cancelled-before-retry", "retried"],
)
async def test_write_asks_before_every_post(answers: list[bool], posts: int, sent: bool | None) -> None:
    """每个写请求前都问一次 (含业务拒绝后的重试); 答否就不发."""
    client = FakeClient()
    client.pages[f"{BASE}/cn/?v=javmembxy4"] = load_fixture("detail.html")
    client.post_result = FormPostResult(200, '{"ERROR": -2}')
    asked = list(answers)

    async def confirm() -> bool:
        return asked.pop(0)

    write = _gateway(client).write(StateKind.OWNED, "585446", add=True, video_code="javmembxy4", confirm=confirm)
    if sent is None:
        with pytest.raises(ItemFailed):
            await write
    else:
        assert await write is sent

    assert len(client.posts) == posts and asked == []


async def test_write_sends_nothing_when_the_confirmation_fails() -> None:
    client = FakeClient()

    async def broken() -> bool:
        raise RuntimeError("db")

    with pytest.raises(RuntimeError):
        await _gateway(client).write(StateKind.OWNED, "1", add=True, confirm=broken)

    assert client.posts == []


async def test_solver_missing_stops_with_clear_reason() -> None:
    client = FakeClient()
    client.post_result = SourceError(FailureReason.CRAWLER_UNAVAILABLE, detail="solver not configured")

    with pytest.raises(SyncStopped) as stopped:
        await _gateway(client).write(StateKind.OWNED, "1", add=True)

    assert stopped.value.reason is StopReason.SOLVER_UNAVAILABLE


@pytest.mark.parametrize(
    ("reason", "detail", "expected"),
    [
        (FailureReason.RATE_LIMITED, BUDGET_EXHAUSTED_DETAIL, SyncStopped),
        (FailureReason.RATE_LIMITED, "429", SyncStopped),
        (FailureReason.CLOUDFLARE_CHALLENGE, None, SyncStopped),
        (FailureReason.LOGIN_REQUIRED, None, SyncStopped),
        (FailureReason.TIMEOUT, None, ItemFailed),
        (FailureReason.NOT_FOUND, None, ItemFailed),
        (FailureReason.SERVER_ERROR, None, ItemFailed),
    ],
)
async def test_source_error_classification(reason: FailureReason, detail: str | None, expected: type) -> None:
    assert isinstance(translate_source_error(SourceError(reason, detail=detail)), expected)


async def test_budget_exhaustion_is_told_apart_from_site_throttling() -> None:
    budget = translate_source_error(SourceError(FailureReason.RATE_LIMITED, detail=BUDGET_EXHAUSTED_DETAIL))
    throttled = translate_source_error(SourceError(FailureReason.RATE_LIMITED, detail="429"))

    assert isinstance(budget, SyncStopped) and budget.reason is StopReason.BUDGET_EXHAUSTED
    assert isinstance(throttled, SyncStopped) and throttled.reason is StopReason.SITE_BLOCKED


async def test_detail_and_search_use_site_urls() -> None:
    client = FakeClient()
    client.pages[f"{BASE}/cn/?v=javmembxy4"] = load_fixture("detail.html")
    client.pages[f"{BASE}/cn/vl_searchbyid.php?keyword=SSIS-961"] = load_fixture("detail.html")
    client.pages[f"{BASE}/cn/?v=broken"] = "<html>blocked</html>"
    gateway = _gateway(client)

    detail = await gateway.fetch_detail("javmembxy4")
    hit = await gateway.search("SSIS-961")

    assert detail.ajax_id == "585446" and hit.detail is not None and hit.detail.ajax_id == "585446"
    with pytest.raises(ItemFailed) as failed:
        await gateway.fetch_detail("broken")
    assert failed.value.category == "parse_error"


async def test_write_is_refused_while_the_type_mapping_is_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.javlibrary_sync.gateway.FAVORITE_TYPE_VERIFIED", False)
    client = FakeClient()

    with pytest.raises(SyncStopped) as stopped:
        await _gateway(client).write(StateKind.OWNED, "1", add=True)

    assert stopped.value.reason is StopReason.PARAMS_UNVERIFIED
    assert client.posts == []  # 一个请求也没发


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, '{"ERROR": 1}', True),
        (299, '{"ERROR": 3}', True),
        (200, '{"ERROR": 0}', False),
        (200, '{"ERROR": -2}', False),
        (200, '{"ERROR": true}', False),
        (200, '{"ERROR": "1"}', True),  # 站点脚本是 JS 的 ERROR > 0, 数字字符串也算
        (200, '{"ERROR": "x"}', False),
        (200, '<html><body><pre>{"ERROR":1}</pre></body></html>', True),  # 经浏览器渲染的 JSON
        (200, "<html><body><pre>{&quot;ERROR&quot;:2}</pre></body></html>", True),
        (200, '<html><body><pre>{"ERROR":-2}</pre></body></html>', False),
        (200, '<html><head></head><body>{"ERROR":1}</body></html>', True),
        (200, '<html><head></head><body>{"ERROR":-1,"ID":""}</body></html>', False),
        (200, '<html><body>prefix {"ERROR":1}</body></html>', False),  # 整体不是一个 JSON 对象
        (200, "[1]", False),
        (200, "ok", False),
        (204, "", False),
        (199, '{"ERROR": 1}', False),
        (300, '{"ERROR": 1}', False),
        (500, '{"ERROR": 1}', False),
        (200, _LOGIN_PAGE.replace("id=", 'type="password" id='), False),
    ],
)
def test_write_succeeded_requires_2xx_json_error_above_zero(status: int, body: str, expected: bool) -> None:
    assert write_succeeded(status, body) is expected


def test_write_error_code_reads_json_from_body_wrapped_responses() -> None:
    assert write_error_code('<html><head></head><body>{"ERROR":-1,"ID":""}</body></html>') == -1
    assert write_error_code("<html><body><pre>{&quot;ERROR&quot;:2}</pre></body></html>") == 2
    assert write_error_code("<html><body>nothing</body></html>") is None
    assert write_error_code('<html><body>x {"ERROR":1}</body></html>') is None


def test_describe_write_error_is_readable_for_known_and_unknown_codes() -> None:
    assert "ERROR -1" in describe_write_error(-1) and "登录" in describe_write_error(-1)
    assert "ERROR -7" in describe_write_error(-7)


# ---- 写入独占段: 打开详情页 → 立即写入, 中间不放别的 JavLibrary 请求 ----

_DETAIL_URL = f"{BASE}/cn/?v=javmembxy4"


class ExclusiveClient(FakeClient):
    """带 ``web_client.host_exclusive`` 的替身: 别的 JavLibrary 请求 (刮削) 与网关请求一样要过共享入口, 记录发出顺序."""

    def __init__(self) -> None:
        from amane.net.host_exclusive import HostExclusive

        super().__init__()
        self.host_exclusive = HostExclusive()
        self.web_client = self
        self.events: list[str] = []
        self.pages[_DETAIL_URL] = load_fixture("detail.html")
        self.post_results: list[FormPostResult] = []

    async def get_html(self, url: str, **_: Any) -> str:
        async with self.host_exclusive.shared("www.javlibrary.com"):
            self.events.append(f"get {url.rsplit('/', 1)[-1]}")
            await asyncio.sleep(0)
            return await super().get_html(url)

    async def post_form_via_solver(self, url: str, *, data: dict[str, str], **_: Any) -> FormPostResult:
        async with self.host_exclusive.shared("www.javlibrary.com"):
            self.events.append("post")
            await asyncio.sleep(0)
            if self.post_results:
                self.post_result = self.post_results.pop(0)
            return await super().post_form_via_solver(url, data=data)

    async def scrape_request(self, tag: str) -> None:
        """别的任务的 JavLibrary 请求 (刮削 / 检索 / 列表)."""
        async with self.host_exclusive.shared("www.javlibrary.com"):
            self.events.append(tag)


async def test_write_blocks_other_javlibrary_requests_between_open_and_post() -> None:
    client = ExclusiveClient()
    gateway = _gateway(client)
    writing = asyncio.create_task(gateway.write(StateKind.OWNED, "stale-id", add=True, video_code="javmembxy4"))
    await asyncio.sleep(0)  # 写入先占到独占段, 别的请求这时才来
    others = [asyncio.create_task(client.scrape_request(f"scrape{i}")) for i in range(3)]
    await writing
    await asyncio.gather(*others)

    assert client.events[:2] == ["get ?v=javmembxy4", "post"]  # 打开详情页后紧跟写入
    assert sorted(client.events[2:]) == ["scrape0", "scrape1", "scrape2"]  # 别的请求都等到写入完成才发出
    # 用的是刚打开的那一页上的 ajax_id, 不是传进来的旧值
    assert client.posts == [(f"{BASE}/ajax/ajax_cv_favoriteadd.php", {"type": "2", "targetid": "585446"})]


async def test_write_waits_for_inflight_request_then_runs_exclusively() -> None:
    client = ExclusiveClient()
    gateway = _gateway(client)
    release = asyncio.Event()

    async def slow_scrape() -> None:
        async with client.host_exclusive.shared("www.javlibrary.com"):
            client.events.append("scrape-start")
            await release.wait()
            client.events.append("scrape-end")

    running = asyncio.create_task(slow_scrape())
    await asyncio.sleep(0)
    writing = asyncio.create_task(gateway.write(StateKind.OWNED, "1", add=True, video_code="javmembxy4"))
    await asyncio.sleep(0.01)
    assert client.events == ["scrape-start"]  # 已在途的请求先做完, 写入段还没开始
    release.set()
    await asyncio.gather(running, writing)
    assert client.events == ["scrape-start", "scrape-end", "get ?v=javmembxy4", "post"]


async def test_film_segment_resolves_once_and_all_writes_reuse_the_opened_page() -> None:
    """一部片: 段内打开一次详情页, 拥有 + 看过两次写入都用它, 不再每个写入重开; 段内别的请求不插进来."""
    client = ExclusiveClient()
    gateway = _gateway(client)

    async def film() -> None:
        async with gateway.film_segment():
            detail = await gateway.fetch_detail("javmembxy4")
            await gateway.write(StateKind.OWNED, "stale", add=True, video_code="javmembxy4")
            await gateway.write(StateKind.WATCHED, "stale", add=True, video_code="javmembxy4")
            assert detail.ajax_id == "585446"

    writing = asyncio.create_task(film())
    await asyncio.sleep(0)
    others = [asyncio.create_task(client.scrape_request(f"scrape{i}")) for i in range(2)]
    await writing
    await asyncio.gather(*others)

    assert client.events[:3] == ["get ?v=javmembxy4", "post", "post"]  # 只开一次页面
    assert sorted(client.events[3:]) == ["scrape0", "scrape1"]
    assert [p[1]["targetid"] for p in client.posts] == ["585446", "585446"]  # 用的是页面上的 id, 不是传入的旧值


async def test_business_rejection_inside_a_segment_still_reopens_once() -> None:
    client = ExclusiveClient()
    client.post_results = [FormPostResult(200, '{"ERROR": -1}'), FormPostResult(200, '{"ERROR": 1}')]
    gateway = _gateway(client)

    async with gateway.film_segment():
        await gateway.fetch_detail("javmembxy4")
        await gateway.write(StateKind.OWNED, "1", add=True, video_code="javmembxy4")

    assert client.events == ["get ?v=javmembxy4", "post", "get ?v=javmembxy4", "post"]


async def test_business_rejection_reopens_the_page_and_retries_once() -> None:
    client = ExclusiveClient()
    client.post_results = [FormPostResult(200, '{"ERROR": -1}'), FormPostResult(200, '{"ERROR": 1}')]

    await _gateway(client).write(StateKind.OWNED, "1", add=True, video_code="javmembxy4")

    assert client.events == ["get ?v=javmembxy4", "post", "get ?v=javmembxy4", "post"]


async def test_business_rejection_twice_is_recorded_as_item_failed() -> None:
    client = ExclusiveClient()
    client.post_results = [FormPostResult(200, '{"ERROR": -1}'), FormPostResult(200, '{"ERROR": -1}')]

    with pytest.raises(ItemFailed) as failed:
        await _gateway(client).write(StateKind.OWNED, "1", add=True, video_code="javmembxy4")

    assert failed.value.category == "site_error_-1"
    assert client.events.count("post") == 2  # 只重试一次


async def test_http_failure_is_not_retried_and_write_without_code_skips_reopen() -> None:
    client = ExclusiveClient()
    client.post_results = [FormPostResult(500, "boom")]
    with pytest.raises(ItemFailed):
        await _gateway(client).write(StateKind.OWNED, "1", add=True, video_code="javmembxy4")
    assert client.events.count("post") == 1

    client2 = ExclusiveClient()
    await _gateway(client2).write(StateKind.OWNED, "9", add=True)  # 没有站内编号: 只写
    assert client2.events == ["post"]
    assert client2.posts[0][1]["targetid"] == "9"


# --- Q377 (G07-02) / Q378 (G07-12) ---


async def test_a_decision_deleted_while_waiting_for_the_rate_permit_is_not_sent() -> None:
    """真的 ``HttpClient.post_form_via_solver``: 取限速许可期间决定没了, POST 不发."""
    state = {"pending": True}

    class Waiting(_Web):
        async def acquire(self, *args: Any, **kwargs: Any) -> Any:
            state["pending"] = False  # 排限速时用户取消
            return await super().acquire(*args, **kwargs)

    web = Waiting([_GET_WITH_CLEARANCE])
    pool = _pool("http://solver.test:8191", web)
    poster = _Poster()
    backend = pool._instance(BrowserBackendName.SOLVER)
    assert isinstance(backend, SolverBackend)
    backend._clearance_poster = poster
    backend._sessionless.add("javlibrary")
    client = HttpClient(
        web,  # type: ignore[arg-type]
        pool,
        source="javlibrary",
        default_cookies={"session": SECRET},
        cookie_domains=frozenset({"javlibrary.com"}),
    )

    async def confirm() -> bool:
        return state["pending"]

    sent = await HttpGateway(client, "https://www.javlibrary.com").write(
        StateKind.OWNED, "11", add=True, confirm=confirm
    )

    assert web.acquired and state["pending"] is False
    assert (sent, len(poster.calls)) == (False, 0)


async def test_a_list_page_failing_for_a_non_network_reason_stops() -> None:
    client = FakeClient()
    url = f"{BASE}/cn/mv_owned.php?page=1"
    client.pages[url] = SourceError(FailureReason.HTTP_ERROR, url=url)

    with pytest.raises(SyncStopped) as stopped:
        await _gateway(client).fetch_list(ListKind.OWNED, 1)

    assert stopped.value.reason is StopReason.PAGE_UNRECOGNIZED
