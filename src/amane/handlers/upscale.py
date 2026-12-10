"""就地超分低质图. 跳过判据是 ``meta`` 的 sr 标记且磁盘仍是记录的那份字节 (覆盖原文件, URL 不变).
单个失败不阻断整批.
"""

from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..media import UpscaleOutcome, needs_upscale, probe_size
from ..media.file_type import IMAGE_MIME_PREFIX, OCTET_STREAM_MIME, detect_media_type
from ..media.pipeline import sr_args_dict
from ..sr import run_SR
from ..sr.gpu_guard import GpuGate, OllamaApi
from .models import UpscalePayload, UpscaleResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..media import ResourceStore

logger = structlog.get_logger()


def _is_image(mime: str | None, path: Path) -> bool:
    # 记录给出确定类型时直接判定; 未定 (含通用二进制占位) 时按内容复核.
    if mime and mime != OCTET_STREAM_MIME:
        return mime.startswith(IMAGE_MIME_PREFIX)
    detected = detect_media_type(path)
    return detected is not None and detected.startswith(IMAGE_MIME_PREFIX)


class UpscaleHandler(TaskHandler[UpscalePayload, UpscaleResult]):
    def __init__(
        self,
        resource_store: ResourceStore,
        config: HotSettings,
        *,
        repo: Repository | None = None,
        ollama_factory: Callable[[str], OllamaApi] | None = None,
    ):
        super().__init__(payload_t=UpscalePayload, result_t=UpscaleResult)
        self._store = resource_store
        self._config = config
        # 与 POSTER_UPSCALE 同一个显存守卫; 没给 repo (查不到排队的翻译任务) 时不检查.
        self._gate = None
        if repo is not None:
            self._gate = (
                GpuGate(config, repo, ollama_factory=ollama_factory) if ollama_factory else GpuGate(config, repo)
            )

    async def _sr_producer(self, src: Path, out: Path) -> bool:
        result = await run_SR(src, out, self._config.sr, self._store.data_dir)
        return result.success

    async def handle(self, payload: UpscalePayload) -> TaskResult[UpscaleResult]:
        if not self._config.sr.enabled:
            logger.warning("upscale not run: sr disabled")
            return TaskResult(
                success=False,
                result=UpscaleResult(scanned=0, upscaled=0, skipped=0, failed=0, enabled=False),
                error="超分未启用: 到设置的「图像超分」打开后再运行",
            )
        max_dim = payload.max_dim_threshold or self._config.sr.max_dim_threshold
        max_bytes = payload.max_bytes_threshold or self._config.sr.max_bytes_threshold

        resources = await self._store.list_all()
        scanned = upscaled = skipped = failed = 0
        stop_reason: str | None = None
        unloaded: list[str] = []

        for res in resources:
            if upscaled >= payload.limit:
                break
            scanned += 1

            full = self._store.full_path(res)
            if not _is_image(res.mime_type, full):
                skipped += 1
                continue

            size = probe_size(full)
            file_bytes = full.stat().st_size if full.exists() else 0
            # 超分处的判据是标记加盘上字节; 已超分的图尺寸已达阈值, 在此跳过.
            if not needs_upscale(
                size,
                file_bytes,
                max_dim_threshold=max_dim,
                max_bytes_threshold=max_bytes,
                min_short_side=self._config.sr.min_short_side,
            ):
                skipped += 1
                continue

            if self._gate is not None:
                stop_reason = await self._gate.wait(None, unloaded)
                if stop_reason is not None:
                    scanned -= 1
                    break
            # 存量标记与盘上字节不一致的行照常进入超分, 由锁内判据决定重跑或跳过.
            outcome = await self._store.upscale_in_place(res, sr_args_dict(self._config.sr), self._sr_producer)
            if outcome is UpscaleOutcome.UPSCALED:
                upscaled += 1
            elif outcome is UpscaleOutcome.FAILED:
                failed += 1
            else:
                skipped += 1

        logger.info("upscale completed", scanned=scanned, upscaled=upscaled, skipped=skipped, failed=failed)
        return TaskResult(
            success=failed == 0,
            result=UpscaleResult(
                scanned=scanned, upscaled=upscaled, skipped=skipped, failed=failed, stop_reason=stop_reason
            ),
        )
