"""RC1 G07-02: 写请求排在出站通道里时决定被删掉."""

from typing import Any

import pytest

from amane.crawlers.http import HttpClient
from amane.javlibrary_sync.diffs import DiffCategory
from amane.javlibrary_sync.gateway import HttpGateway
from amane.javlibrary_sync.plan import StateKind
from amane.net.browser import BrowserBackendName, SolverBackend
from tests.javlibrary_sync.conftest import writes_verified  # noqa: F401
from tests.javlibrary_sync.test_executor import Clock, FakeGateway, _cancel_all, _decide, _executor, _film
from tests.net.test_solver_post import _GET_WITH_CLEARANCE, SECRET, _pool, _Poster, _Web

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_a_write_that_went_out_after_the_cancel_stays_in_the_history(repo: Any) -> None:
    """``confirm`` 已经通过, 写请求在通道里排队时决定被清掉: 要么没写出去, 要么决定历史里留下这次写入."""
    await _film(repo, "AAA-001", ajax_id="11", watched=False)
    await _decide(repo, "AAA-001", DiffCategory.OWNED_LOCAL_ONLY)

    class Queued(FakeGateway):
        async def write(
            self,
            kind: StateKind,
            ajax_id: str,
            *,
            add: bool,
            video_code: str | None = None,
            confirm: Any = None,
        ) -> bool:
            if confirm is not None and not await confirm():
                return False
            await _cancel_all(repo)  # 名额与限速等待期间, 用户清掉了待执行决定
            return await super().write(kind, ajax_id, add=add, video_code=video_code)

    gateway = Queued(site={"AAA-001": "11"})
    await _executor(repo, gateway, Clock(), approve=False).run()

    history = await repo.javlibrary_decisions()
    assert gateway.writes == [] or [d.number for d in history] == ["AAA-001"], (
        f"写出去了 {gateway.writes}, 决定历史里是 {history}"
    )


async def test_a_decision_deleted_while_waiting_for_the_rate_permit_is_not_sent() -> None:
    """真的 ``HttpClient.post_form_via_solver``: 取限速许可期间决定没了, POST 不应该发出去."""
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
    assert (sent, len(poster.calls)) == (False, 0), "取消之后写请求照样发出去了"
