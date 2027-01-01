"""(fork) R18_ROLLBACK: 退回上一版 r18.dev 库 (正式库与 ``<库名>_prev`` 对换, 再退一次就换回来).

换下的那一版的 ETag 记进状态文件的 ``skip_etag``: 定时检查遇到远端还是这一份时不自动导入 (手动带「强制重新导入」才导).
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..crawlers.r18dev import R18Importer
from ..crawlers.r18dev_version import (
    imported_at,
    load_state,
    reset_version_cache,
    update_state,
    version_snapshot,
)
from .models import R18RollbackPayload, R18RollbackResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import R18Config
    from ..net.http import WebClient

logger = structlog.get_logger()

__all__ = ["R18RollbackHandler"]


class R18RollbackHandler(TaskHandler[R18RollbackPayload, R18RollbackResult]):
    def __init__(self, config: R18Config, web_client: WebClient, state_dir: Path):
        super().__init__(payload_t=R18RollbackPayload, result_t=R18RollbackResult)
        self._config = config
        self._web = web_client
        self._state_dir = state_dir

    async def handle(self, payload: R18RollbackPayload) -> TaskResult[R18RollbackResult]:
        if not self._config.enabled:
            return TaskResult(success=False, error="r18.dsn 未配置, 无法退回")
        outcome = await R18Importer(self._config, self._web).rollback()
        if not outcome.success:
            return TaskResult(success=False, error=outcome.error)
        state = load_state(self._state_dir)
        previous = state.get("previous")
        # 库里的导入记录优先; 没有记录表的库看状态文件: 换下的是「当前」那组键, 换回来的是 ``previous``
        replaced = version_snapshot(outcome.replaced, {**state, "imported_at": imported_at(self._state_dir)})
        restored = version_snapshot(outcome.restored, previous if isinstance(previous, dict) else None)
        changes = {
            **restored,
            "previous": replaced,
            "skip_etag": replaced["etag"],  # 换下的那版没有 ETag 就清掉, 不留上一次的
            "last_status": "rolled_back",
            "last_check_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "affected": None,
            "available": None,
        }
        update_state(self._state_dir, **changes)
        reset_version_cache()
        logger.info("r18 rolled back", dump_date=restored["dump_date"])
        return TaskResult(
            success=True,
            result=R18RollbackResult(dump_date=restored["dump_date"], skipped_etag=replaced["etag"]),
        )
