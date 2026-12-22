"""就地超分低质图. 跳过判据是 ``meta`` 的 sr 标记且磁盘仍是记录的那份字节 (覆盖原文件, URL 不变).
单个失败不阻断整批.
"""

from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..media import UpscaleOutcome, needs_upscale, probe_size
from ..media.file_type import IMAGE_MIME_PREFIX, OCTET_STREAM_MIME, detect_media_type
from ..media.pipeline import sr_args_dict
from ..media.resource_store import internal_url_hash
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


_ACTOR_PAGE = 500


async def actor_avatar_locators(repo: Repository, store: ResourceStore) -> set[str]:
    """全部演员头像对应的资源 locator (``Resource.url``). ``image_urls`` 里的内部 URL 按 hash 解回."""
    out: set[str] = set()
    offset = 0
    while True:
        actors = await repo.list_actors(offset=offset, limit=_ACTOR_PAGE)
        for actor in actors:
            for url in actor.image_urls or []:
                token = internal_url_hash(url)
                if token is None:
                    out.add(url)
                    continue
                found = await store.get_by_url_hash(token)
                if found is not None:
                    out.add(found[0].url)
        offset += len(actors)
        if len(actors) < _ACTOR_PAGE:
            return out


async def held_resource_locators(repo: Repository, store: ResourceStore) -> set[str]:
    """(fork) 暂停处理影片引用的图片资源 locator (内部 URL 按 hash 解回; 派生图按它的源图一起算)."""
    out: set[str] = set()
    for film in await repo.held_films():
        urls = [*(film.poster_urls or []), *(film.thumb_urls or [])]
        for group in (film.extrafanart_urls or {}).values():
            urls.extend(group)
        for url in urls:
            token = internal_url_hash(url)
            found = await store.get_by_url_hash(token) if token is not None else None
            record = found[0] if found is not None else await store.get_by_url(url)
            out.add(record.url if record is not None else url)
            if record is not None and isinstance(src := (record.meta or {}).get("src"), str):
                out.add(src)
    return out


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
        self._repo = repo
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
        # 头像默认不超分 (``sr.actor_avatar``): 先收齐头像资源, 循环里跳过. 没给 repo 就无从分辨头像, 不过滤.
        avatars: set[str] = set()
        if not self._config.sr.actor_avatar:
            if self._repo is not None:
                avatars = await actor_avatar_locators(self._repo, self._store)
            else:
                logger.warning(
                    "sr.actor_avatar is off but no repo given: actor avatars cannot be told apart, not filtered"
                )
        scanned = upscaled = skipped = failed = held = 0
        stop_reason: str | None = None
        unloaded: list[str] = []

        for res in resources:
            if upscaled >= payload.limit:
                break
            scanned += 1

            if res.url in avatars:
                skipped += 1
                continue

            if self._repo is not None:  # (fork) 暂停处理影片的图不超分
                held_urls = await held_resource_locators(self._repo, self._store)
                if res.url in held_urls or (res.meta or {}).get("src") in held_urls:
                    held += 1
                    continue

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
                failed += 1  # 原图与旧成品都没动, 下次运行会重试
                logger.warning("upscale failed, original kept", url=res.url)
            else:
                skipped += 1

        logger.info("upscale completed", scanned=scanned, upscaled=upscaled, skipped=skipped, failed=failed)
        return TaskResult(
            success=failed == 0,
            result=UpscaleResult(
                scanned=scanned,
                upscaled=upscaled,
                skipped=skipped,
                failed=failed,
                stop_reason=stop_reason,
                held=held,
            ),
        )
