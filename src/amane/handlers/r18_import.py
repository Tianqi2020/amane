"""下载并导入 r18.dev dump. ETag 持久化到 state_dir/r18_import.json, 远程未变化时跳过.
必须在 worker 中执行, 不能在 cron 循环内联 (下载体量为 GB 级).
dsn 未配置时返回失败, 不抛异常.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..crawlers.r18dev import R18Importer, RemoteMeta
from .facet_names_sync import facet_names_followup
from .hot_source import HotSource
from .models import R18ImportPayload, R18ImportResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import R18Config
    from ..net.http import WebClient

logger = structlog.get_logger()


class R18ImportHandler(TaskHandler[R18ImportPayload, R18ImportResult]):
    def __init__(
        self, config: R18Config, web_client: WebClient, state_dir: Path, *, hot_source: HotSource | None = None
    ):
        super().__init__(payload_t=R18ImportPayload, result_t=R18ImportResult)
        self._config = config
        self._hot_source = hot_source
        self._web = web_client
        self._state_path = state_dir / "r18_import.json"

    def _load_meta(self) -> RemoteMeta | None:
        if not self._state_path.exists():
            return None
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return RemoteMeta(**data)
        except ValueError, TypeError, OSError:
            return None

    def _save_meta(self, meta: RemoteMeta) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(meta._asdict()), encoding="utf-8")

    async def _ensure_indexes(self, importer: R18Importer) -> None:
        """(fork) 库里现有的镜像缺索引就补 (手工导入的、旧版本导入的); 已经有的不动."""
        built = await importer.ensure_indexes()
        if built is not None:
            logger.info("r18 indexes checked", built=built or "已有")

    async def handle(self, payload: R18ImportPayload) -> TaskResult[R18ImportResult]:
        if not self._config.enabled:
            return TaskResult(success=False, error="r18.dsn 未配置, 无法导入")
        if not self._config.download_url:
            # 未配置下载地址即「不自动导入」: 定时导入任务不应因此反复失败.
            logger.info("r18 import skipped: download_url not configured")
            await self._ensure_indexes(R18Importer(self._config, self._web))  # (fork)
            return TaskResult(success=True, result=R18ImportResult(imported=False, etag=None))

        # 远程未变化则跳过下载; force 时忽略比对.
        current = None if payload.force else self._load_meta()
        importer = R18Importer(self._config, self._web)
        success, error, meta = await importer.run(current_meta=current)

        if not success:
            return TaskResult(success=False, error=error)

        # 远程 HEAD 探测失败时 meta 为 None; 有 meta 才更新状态.
        imported = not (current is not None and meta is not None and meta.same_as(current))
        if meta is not None and imported:
            self._save_meta(meta)
        if not imported:
            await self._ensure_indexes(importer)  # (fork) 远程没变也补建缺的索引

        # 数据包换了, 接着按新的牌子名字同步一次片商 / 厂牌名 (开关在 facet_names).
        followups = []
        if imported and self._hot_source is not None:
            names = self._hot_source.hot().facet_names
            if names.enabled and names.sync_after_r18_import:
                followups.append(facet_names_followup())
        return TaskResult(
            success=True,
            result=R18ImportResult(imported=imported, etag=meta.etag if meta else None),
            followups=followups,
        )
