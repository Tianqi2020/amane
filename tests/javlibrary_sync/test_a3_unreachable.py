"""(fork) 清单页取不到是「连不上」, 不说成被拦."""

import pytest

from amane.javlibrary_sync.errors import StopReason, SyncStopped
from amane.javlibrary_sync.gateway import HttpGateway
from amane.javlibrary_sync.parse import ListKind
from amane.net.errors import FailureReason, SourceError


class _Offline:
    async def get_html(self, url: str) -> str:
        raise SourceError(FailureReason.NETWORK)


@pytest.mark.asyncio(loop_scope="function")
async def test_offline_list_page_stops_as_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.javlibrary_sync.gateway.guard_site_access", lambda client, url: False)
    gateway = HttpGateway(_Offline(), "https://example.invalid/")  # pyright: ignore[reportArgumentType]
    with pytest.raises(SyncStopped) as stopped:
        await gateway.fetch_list(ListKind.OWNED, 1)
    assert stopped.value.reason is StopReason.UNREACHABLE
