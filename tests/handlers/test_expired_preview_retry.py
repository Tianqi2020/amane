"""(fork) 依赖内存清单 / 预览的任务失效后不给重试."""

import pytest

from amane.db.models import TaskErrorKind
from amane.handlers.delete import DeleteHandler
from amane.handlers.models import DeletePayload


class _Gone:
    def get(self, _key: str) -> None:
        return None


@pytest.mark.asyncio(loop_scope="function")
async def test_expired_inventory_is_not_retryable() -> None:
    handler = DeleteHandler(None, _Gone(), None)  # pyright: ignore[reportArgumentType]
    outcome = await handler.handle(DeletePayload(library_id=1, inventory_id="gone"))
    assert outcome.error_kind is TaskErrorKind.PREVIEW_EXPIRED
    assert "重新扫描" in (outcome.error or "")
