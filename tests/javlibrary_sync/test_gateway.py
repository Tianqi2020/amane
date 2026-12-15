"""站点读写网关: 页面判定 (登录页 / 认不出)、写接口参数与状态码处理、请求失败的分类."""

from typing import Any

import pytest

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
from amane.net.browser import FormPostResult
from amane.net.errors import FailureReason, SourceError
from amane.net.site_session import BUDGET_EXHAUSTED_DETAIL, CIRCUIT_OPEN_DETAIL
from tests.javlibrary_sync.conftest import load_fixture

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
