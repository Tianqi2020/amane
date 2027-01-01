"""(fork) R18_ROLLBACK: 退回上一版 r18.dev 库 (正式库与 ``<库名>_prev`` 对换, 再退一次就换回来).

换下的那一版的 ETag 记进状态文件的 ``skip_etag``: 定时检查遇到远端还是这一份时不自动导入 (手动带「强制重新导入」才导).
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..crawlers.r18dev import R18Importer
from ..crawlers.r18dev_version import reset_version_cache, update_state
from .models import R18RollbackPayload, R18RollbackResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import R18Config
    from ..net.http import WebClient

logger = structlog.get_logger()

__all__ = ["R18RollbackHandler"]

_META_KEYS = ("filename", "size", "etag", "last_modified", "dump_date", "source")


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
        restored = outcome.restored or {}
        changes: dict[str, Any] = {key: restored.get(key) for key in _META_KEYS}
        stamp = restored.get("imported_at")
        changes["imported_at"] = stamp.isoformat(timespec="seconds") if isinstance(stamp, datetime) else None
        changes["last_status"] = "rolled_back"
        changes["last_check_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        changes["affected"] = None
        changes["available"] = None
        if outcome.replaced_etag is not None:
            changes["skip_etag"] = outcome.replaced_etag
        update_state(self._state_dir, **changes)
        reset_version_cache()
        logger.info("r18 rolled back", dump_date=restored.get("dump_date"))
        return TaskResult(
            success=True,
            result=R18RollbackResult(dump_date=restored.get("dump_date"), skipped_etag=outcome.replaced_etag),
        )
