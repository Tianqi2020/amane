"""(fork) R18_ROLLBACK: 退回上一版 r18.dev 库 (正式库与 ``<库名>_prev`` 对换, 再退一次就换回来).

库由外部程序导入时 (数据包地址为空、导入记录不是本实例写的) 不换名, 直接失败并说明在导入端怎么退.

换下的那一版的 ETag 记进状态文件的 ``skip_etag``: 定时检查遇到远端还是这一份时不自动导入 (手动带「强制重新导入」才导).
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..crawlers.r18dev import R18Importer
from ..crawlers.r18dev import external as r18_external
from ..crawlers.r18dev_version import (
    external_key,
    imported_at,
    load_state,
    read_instance_id,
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
        if not self._config.download_url and (error := await self._refuse_external()):
            return TaskResult(success=False, error=error)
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

    async def _refuse_external(self) -> str | None:
        """外部导入的库换不了名 (amane 用的是只读账号): 返回说明; 可以照常退回为 ``None``."""
        live = self._config.db_name
        try:
            meta = await r18_external.read_record(self._config, live)
        except Exception as exc:
            return f"读不到库里的导入记录（{r18_external.error_name(exc)}），没法确认是不是外部导入，没有退回"
        if meta is None or external_key(meta, read_instance_id(self._state_dir)) is None:
            return None
        return (
            f"这份库由外部程序导入（{meta.get('instance_id') or '未写明'}），amane 用的账号不能换库；"
            f"退回要在导入端做：{r18_external.rollback_hint(self._config, meta.get('etag'), meta, lead=False)}"
        )
