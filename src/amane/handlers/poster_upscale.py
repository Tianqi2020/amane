"""批量补做海报超分 (POSTER_UPSCALE). 刮削主流程不再超分, 这里集中处理库里「需要超分、还没做」的海报.

判定 (``find_pending_posters``, 无需迁移, 全部可从现有数据查出):

- 对象: 影片 (未弃置) 的 ``Metadata.poster_urls`` 里第一张已有本地缓存的海报 (内部 ``/api/resources/{hash}`` 或外部 URL),
  与整理取海报同一口径.
- 已超分: ``Resource.meta["sr"]`` 有标记, 且盘上仍是标记所指的那份字节 (``ResourceStore.is_upscaled``).
  超分关闭期间刮到的、超分失败的海报都没有标记, 因此都会被选中.
- 需要: 最长边小于 ``sr.max_dim_threshold``、短边小于 ``sr.min_short_side`` 且文件不超过 ``sr.max_bytes_threshold``
  (三者并存, 须同时满足). 已超分的按**原图**的尺寸与大小判.
- 原图: 超分前的原图留在 ``resources-orig/`` (数据目录内, 路径记在 ``meta["sr"]["orig"]``); 重新超分永远从原图出发.
- ``force``: 已超分、但标记里的参数 (预设 / 放大倍数 / 输出格式 / 质量) 与当前设置不同的, 从原图重做; 参数相同的不重做.
  已超分却没有原图的 (标记早于原图留存): 先从 ``Resource.url`` 重新下载原图, 下不到就跳过并记原因.

超分是就地覆盖 Resource 文件 (URL 不变). 影片已整理落盘 (库内按模板算出的海报路径上已有文件) 时, 再按整理的方式
(水印、逐字节比较、旧图进回收批次、写盘走 fsops 因而受测试模式记账) 把新海报写到库内; 未整理的只更新资源, 整理时自然用新图.
"""

import asyncio
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..config import HotSettings
from ..db.models import MediaFile, Metadata
from ..library import TrashBatch, TrashBatchKind
from ..media import UpscaleOutcome, needs_upscale, probe_size
from ..media.file_type import IMAGE_MIME_PREFIX, OCTET_STREAM_MIME, detect_media_type
from ..media.pipeline import sr_args_dict
from ..media.resource_store import internal_url_hash, unscaled_size
from ..organize import resolve_companion_paths
from ..parsing import parse_file_info
from ..sr import run_SR
from ..utils.threads import in_thread
from ._common import LibraryTaskLocks
from .file import LibraryImagePlacer, PlaceResult
from .models import PosterUpscalePayload, PosterUpscaleResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..config import SrConfig
    from ..db.models import Library, Resource
    from ..db.repository import Repository
    from ..media import ResourceStore
    from ..net.http import WebClient

logger = structlog.get_logger()

__all__ = ["PosterCandidate", "PosterUpscaleHandler", "find_pending_posters"]

_NOTES_LIMIT = 20
SR_DISABLED_MESSAGE = "超分未启用: 到设置的「图像超分」打开后再运行"


@dataclass
class PosterCandidate:
    resource: Resource
    path: Path
    media: list[tuple[MediaFile, Metadata]] = field(default_factory=list)
    """用这张海报的影片文件."""
    restore: bool = False
    """已超分却没有原图, 超分前要先取回原图."""


async def _local_poster(store: ResourceStore, urls: Sequence[str]) -> tuple[Resource, Path] | None:
    """第一张已有本地文件的海报; 不下载."""
    for url in urls:
        token = internal_url_hash(url)
        if token is not None:
            found = await store.get_by_url_hash(token)
            if found is not None:
                return found
            continue
        record = await store.get_by_url(url)
        if record is not None:
            path = store.full_path(record)
            if path.exists():
                return record, path
    return None


class _Verdict(StrEnum):
    FRESH = "fresh"
    """盘上是原图, 要超分."""
    REDO = "redo"
    """已超分、参数变了, 有原图, 从原图重做."""
    RESTORE = "restore"
    """已超分、参数变了, 没有原图: 先取回原图."""


def _params_changed(marker: dict, sr: SrConfig) -> bool:
    """标记里记下的参数与当前设置不同. 早于该字段的旧标记缺的键不参与比较 (旧 ``scale`` 即当时的放大倍数)."""
    current: dict[str, object] = {"preset": sr.preset, "outscale": sr.outscale, "output_format": sr.output_format}
    if sr.output_format != "png":
        current["jpeg_quality"] = sr.jpeg_quality
    recorded = {**marker, "outscale": marker.get("outscale", marker.get("scale"))}
    return any(key in recorded and recorded[key] != value for key, value in current.items())


@in_thread
def _assess(store: ResourceStore, record: Resource, path: Path, sr: SrConfig, force: bool) -> _Verdict | None:
    mime = record.mime_type
    if mime and mime != OCTET_STREAM_MIME:
        if not mime.startswith(IMAGE_MIME_PREFIX):
            return None
    else:
        detected = detect_media_type(path)
        if detected is None or not detected.startswith(IMAGE_MIME_PREFIX):
            return None

    def wanted(size: tuple[int, int] | None, file_bytes: int) -> bool:
        return needs_upscale(
            size,
            file_bytes,
            max_dim_threshold=sr.max_dim_threshold,
            max_bytes_threshold=sr.max_bytes_threshold,
            min_short_side=sr.min_short_side,
        )

    marker = (record.meta or {}).get("sr")
    if isinstance(marker, dict) and store.is_upscaled(record):
        if not force or not _params_changed(marker, sr):
            return None
        orig = store.original_path(record)
        if orig is None:
            # 没有原图: 按超分前的尺寸判, 文件大小无从得知 (不参与).
            return _Verdict.RESTORE if wanted(unscaled_size(record, path), 0) else None
        info = marker.get("orig") or {}
        size = (info["width"], info["height"]) if info.get("width") and info.get("height") else probe_size(orig)
        return _Verdict.REDO if wanted(size, orig.stat().st_size) else None
    try:
        file_bytes = path.stat().st_size
    except OSError:
        return None
    return _Verdict.FRESH if wanted(probe_size(path), file_bytes) else None


async def find_pending_posters(
    repo: Repository,
    store: ResourceStore,
    sr: SrConfig,
    *,
    library_id: int | None = None,
    media_file_ids: Sequence[int] | None = None,
    force: bool = False,
) -> list[PosterCandidate]:
    """待超分的海报资源 (按资源去重, 附带用它的影片文件); 顺序按首个影片文件 id 稳定."""
    files = await repo.list_media_files(limit=None, library_id=library_id, ids=media_file_ids)
    files = sorted((f for f in files if f.metadata_id is not None), key=lambda f: f.id or 0)
    metadata = {m.id: m for m in await repo.get_metadata_by_ids([f.metadata_id for f in files if f.metadata_id])}
    by_url: dict[str, PosterCandidate] = {}
    verdict: dict[str, _Verdict | None] = {}
    for media in files:
        meta = metadata.get(media.metadata_id)
        if meta is None or meta.discarded_at is not None or not meta.poster_urls:
            continue
        found = await _local_poster(store, meta.poster_urls)
        if found is None:
            continue
        record, path = found
        if record.url not in verdict:
            verdict[record.url] = await _assess(store, record, path, sr, force)
        found_verdict = verdict[record.url]
        if found_verdict is None:
            continue
        cand = by_url.setdefault(record.url, PosterCandidate(record, path, restore=found_verdict is _Verdict.RESTORE))
        cand.media.append((media, meta))
    return list(by_url.values())


@in_thread
def _place_poster(
    source: Path,
    target: Path,
    *,
    config: HotSettings,
    file_info,
    content_type,
    watermark_dir: Path | None,
    library_root: Path,
    batch: TrashBatch,
) -> PlaceResult:
    with LibraryImagePlacer(
        config=config,
        file_info=file_info,
        content_type=content_type,
        watermark_dir=watermark_dir,
        library_root=library_root,
        trash_batch=batch,
        keep=False,
    ) as placer:
        return placer.place(source, target, cover=True)


class PosterUpscaleHandler(TaskHandler[PosterUpscalePayload, PosterUpscaleResult]):
    def __init__(
        self,
        repo: Repository,
        resource_store: ResourceStore,
        config: HotSettings,
        *,
        web_client: WebClient | None = None,
        safe_dirs: Sequence[Path] | None = (),
        watermark_dir: Path | None = None,
        library_locks: LibraryTaskLocks | None = None,
    ) -> None:
        super().__init__(payload_t=PosterUpscalePayload, result_t=PosterUpscaleResult)
        self._repo = repo
        self._store = resource_store
        self._config = config
        self._client = web_client
        self._safe_dirs = safe_dirs
        self._watermark_dir = watermark_dir
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()

    async def _sr_producer(self, src: Path, out: Path) -> bool:
        return (await run_SR(src, out, self._config.sr, self._store.data_dir)).success

    async def handle(self, payload: PosterUpscalePayload) -> TaskResult[PosterUpscaleResult]:
        if not self._config.sr.enabled:
            logger.warning("poster upscale not run: sr disabled")
            return TaskResult(success=False, result=PosterUpscaleResult(enabled=False), error=SR_DISABLED_MESSAGE)

        candidates = await find_pending_posters(
            self._repo,
            self._store,
            self._config.sr,
            library_id=payload.library_id,
            media_file_ids=payload.media_file_ids,
            force=payload.force,
        )
        result = PosterUpscaleResult(candidates=len(candidates))
        libraries = {lib.id: lib for lib in await self._repo.list_libraries() if lib.id is not None}
        batch = TrashBatch.start(TrashBatchKind.UNKNOWN)
        attempted = 0
        total = len(candidates)
        await self.report_progress(0, total, "upscale")
        for i, cand in enumerate(candidates, start=1):
            if payload.limit is not None and attempted >= payload.limit:
                break
            if cand.restore:
                reason = (
                    await self._store.restore_original(cand.resource, self._client)
                    if self._client is not None
                    else "没有可用的下载通道"
                )
                if reason is not None:
                    self._skip_restore(result, cand, reason)
                    await self.report_progress(i, total, f"{i}/{total}")
                    continue
            outcome = await self._store.upscale_in_place(
                cand.resource, sr_args_dict(self._config.sr), self._sr_producer, force=payload.force
            )
            if outcome is UpscaleOutcome.UPSCALED:
                attempted += 1
                result.upscaled += 1
                await self._update_library_posters(cand, libraries, batch, result)
            elif outcome is UpscaleOutcome.FAILED:
                attempted += 1
                result.failed += 1
            elif outcome is UpscaleOutcome.NO_ORIGINAL:
                self._skip_restore(result, cand, "原图不在盘上")
            else:
                result.skipped += 1
            await self.report_progress(i, total, f"{i}/{total}")

        logger.info("poster upscale completed", **result.model_dump(exclude={"type"}))
        return TaskResult(success=result.failed == 0 and result.place_failed == 0, result=result)

    @staticmethod
    def _skip_restore(result: PosterUpscaleResult, cand: PosterCandidate, reason: str) -> None:
        result.restore_failed += 1
        if len(result.notes) < _NOTES_LIMIT:
            result.notes.append(f"{cand.resource.url}: 无法取回原图, 已跳过 ({reason})")
        logger.warning("poster original not restored", url=cand.resource.url, reason=reason)

    async def _update_library_posters(
        self,
        cand: PosterCandidate,
        libraries: dict[int | None, Library],
        batch: TrashBatch,
        result: PosterUpscaleResult,
    ) -> None:
        """已整理 (库内海报路径上已有文件) 的影片: 用超分后的海报替换库内那份."""
        source = self._store.full_path(cand.resource)
        for media, metadata in cand.media:
            library = libraries.get(media.library_id)
            if library is None:
                continue
            try:
                genders = await self._repo.get_actor_genders(metadata.actors)
                file_info = parse_file_info(media.path, has_external_subtitle=media.has_external_subtitle)
                target = resolve_companion_paths(
                    library,
                    metadata,
                    Path(media.path),
                    file_info=file_info,
                    safe_dirs=self._safe_dirs,
                    actor_genders=genders,
                ).poster
                if not await asyncio.to_thread(target.is_file):
                    continue  # 未整理或库里没有海报: 只更新资源
                async with await self._locks.get(media.library_id):
                    placed = await _place_poster(
                        source,
                        target,
                        config=self._config,
                        file_info=file_info,
                        content_type=metadata.content_type,
                        watermark_dir=self._watermark_dir,
                        library_root=Path(library.path),
                        batch=batch,
                    )
            except Exception as exc:  # 一个文件出错不能中断整批
                logger.warning("library poster update failed", path=media.path, error=str(exc))
                result.place_failed += 1
                continue
            if placed is PlaceResult.WRITTEN:
                result.placed += 1
