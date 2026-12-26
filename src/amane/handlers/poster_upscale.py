"""批量补做海报超分 (POSTER_UPSCALE). 刮削主流程不再超分, 这里集中处理库里「需要超分、还没做」的海报.

一次运行分三段:

1. **旧资源修复** (``_repair_legacy``): 早先版本就地覆盖了原图的资源 (``meta["sr"]`` 有、没有成品路径) 不论是不是海报
   (封面 thumb、海报、剧照……) 一律从 ``Resource.url`` 经 amane 自己的 ``WebClient`` 重新下载原图写回原位、清掉标记;
   下载失败 / 占位图 / 尺寸与旧标记推得的原图不符 / 写回失败的跳过 (盘上现有那份不动), 记失败时间, 7 天后再试.
   写回前把盘上那份旧超分结果另存进 ``resources-sr/legacy/`` (``meta["sr_legacy"]``, 只留存不对外提供), 原图与超分
   结果各存一份. 这一段与超分开关无关: ``sr.enabled`` 关着也照做, 只是不进入后两段 (Q148).
   以这些原图为源的自动裁切海报 (派生资源) 随之按原图重新裁切: 记录、文件路径与内部 URL 不变 (读取路径不会 404),
   只换内容并清掉超分标记; 手动裁切框因坐标按放大后的图量过, 不能自动重建, 记入 notes.
2. **判定** (``find_pending_posters``): 对象是影片 (未弃置) 的 ``Metadata.poster_urls`` 里第一张已有本地缓存的海报.
   Resource 的文件永远是来源原图, 超分成品另存 ``resources-sr/``, 参数记在 ``meta["sr"]``; 有有效成品即已超分.
   关闭期间刮到的、失败的海报没有成品, 都会被选中. 需要 = 按原图判: 最长边 < ``sr.max_dim_threshold``、
   短边 < ``sr.min_short_side`` 且文件 ≤ ``sr.max_bytes_threshold`` (须同时满足). ``force``: 已超分但标记参数
   (预设 / 倍数 / 格式 / 质量) 与当前设置不同的从原图重做. 超分成功但库内放图失败的海报记 ``sr_place_pending``,
   下次只重试放图.
3. **逐张超分并放图**: 已整理影片 (库内按模板算出的海报路径上已有文件, 且库没有设链接模板) 的海报按整理的方式
   (水印、逐字节比较、旧图进回收批次、写盘走 fsops 因而受测试模式记账) 换成新成品; ``scraping.keep_existing_images``
   开着时库内已有的海报原样保留. 取得库锁后重新读影片与条目, 确认第一张本地海报仍是这个资源才放.

窗口与显存: ``window_start`` / ``window_end`` (本机时间 HH:MM, 可跨午夜) 与绝对 ``deadline``: 开跑时与每张之前不在
窗口内就停 (``outside_window`` / ``deadline``), 做完当前这张才停, 剩余下次接着做. Ollama 显存守卫见 ``sr/gpu_guard.py``.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, tzinfo
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..config import HotSettings
from ..db.models import MediaFile, Metadata
from ..enums import WatermarkTarget
from ..library import TrashBatch, TrashBatchKind
from ..library.outputs import OutputKind, output_owner
from ..media import UpscaleOutcome, needs_upscale, probe_size
from ..media.file_type import IMAGE_MIME_PREFIX, OCTET_STREAM_MIME, detect_media_type
from ..media.images import crop_poster
from ..media.pipeline import sr_args_dict
from ..media.resource_store import (
    META_PLACE_PENDING,
    META_RECROP,
    META_RECROP_FAILED,
    RestoreFailure,
    internal_url_hash,
    unscaled_size,
)
from ..organize import normalize_link_template, resolve_companion_paths
from ..parsing import parse_file_info
from ..sr import run_SR
from ..sr.gpu_guard import GpuGate, HttpOllamaApi, OllamaApi
from ..utils.settle import write_in_thread
from ..utils.threads import in_thread
from ._common import LibraryTaskLocks, sync_effective_definition
from .file import LibraryImagePlacer, PlaceResult
from .hot_source import HotSource, log_hot_change
from .models import PosterUpscalePayload, PosterUpscaleResult
from .protocol import TaskHandler, TaskResult
from .upscale import held_resource_locators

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

# 批量超分每张海报开始前比对的设置段.
_POSTER_SCOPES = ("sr", "watermark", "scraping.jpeg_quality", "scraping.keep_existing_images", "scraping.crop_poster")
_REPAIR_BREAKER = 10
"""修复阶段连续这么多次下载失败就中止本次运行."""
SR_DISABLED_MESSAGE = "超分未启用: 到设置的「图像超分」打开后再运行"


@dataclass
class PosterCandidate:
    resource: Resource
    path: Path
    media: list[tuple[MediaFile, Metadata]] = field(default_factory=list)
    """用这张海报的影片文件."""
    legacy: bool = False
    """仍带旧标记 (早先就地覆盖了原图), 修复阶段没能取回原图: 本次不能超分."""
    place_only: bool = False
    """已有有效成品, 只差把它放进库内 (上次放图失败)."""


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
    """已超分、参数变了, 从原图重做."""
    LEGACY = "legacy"
    """带旧标记 (早先就地覆盖了原图): 要先修复 (取回原图), 默认就处理, 不需要 force."""
    PLACE = "place"
    """已有有效成品, 上次放图失败: 只重试放图."""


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

    if store.has_legacy_marker(record):
        # 旧标记: 默认就要处理 (旧成品是工具直出的 JPEG, 与现行输出管线不一致), 不需要 force. 按超分前的尺寸判.
        return _Verdict.LEGACY if wanted(unscaled_size(record, path), 0) else None
    if store.is_upscaled(record):
        marker = (record.meta or {})["sr"]
        if (record.meta or {}).get(META_PLACE_PENDING):
            return _Verdict.PLACE
        if not force or not _params_changed(marker, sr):
            return None
    verdict = _Verdict.REDO if store.is_upscaled(record) else _Verdict.FRESH
    try:
        file_bytes = path.stat().st_size
    except OSError:
        return None
    return verdict if wanted(probe_size(path), file_bytes) else None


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
        cand = by_url.setdefault(
            record.url,
            PosterCandidate(
                record, path, legacy=found_verdict is _Verdict.LEGACY, place_only=found_verdict is _Verdict.PLACE
            ),
        )
        cand.media.append((media, meta))
    return list(by_url.values())


@write_in_thread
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
    keep: bool,
) -> PlaceResult:
    with LibraryImagePlacer(
        config=config,
        file_info=file_info,
        content_type=content_type,
        watermark_dir=watermark_dir,
        library_root=library_root,
        trash_batch=batch,
        keep=keep,
    ) as placer:
        return placer.place(source, target, cover=WatermarkTarget.POSTER, kind=OutputKind.POSTER)


def _hhmm(text: str) -> time:
    hour, minute = (int(x) for x in text.split(":"))
    return time(hour, minute)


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
        ollama_factory: Callable[[str], OllamaApi] = HttpOllamaApi,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        gpu_poll_seconds: float = 60.0,
        tz: tzinfo | None = None,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=PosterUpscalePayload, result_t=PosterUpscaleResult)
        self._hot_source = hot_source
        """注入后, 每张海报开始前经它重取热配置与网络栈; 没注入时用下面构造时的那份."""
        self._repo = repo
        self._store = resource_store
        self._config = config
        self._client = web_client
        self._safe_dirs = safe_dirs
        self._watermark_dir = watermark_dir
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()
        self._clock = clock
        self._tz = tz
        """本机时区; 缺省取系统本地时间 (按日期换算, 夏令时切换日也对)."""
        self._gate = GpuGate(
            config, repo, ollama_factory=ollama_factory, clock=clock, sleep=sleep, poll_seconds=gpu_poll_seconds
        )

    def _hot(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._config

    def _current_client(self) -> WebClient | None:
        return self._hot_source.web_client() if self._hot_source is not None else self._client

    def _sr_producer_for(self, cfg: HotSettings) -> Callable[[Path, Path], Awaitable[bool]]:
        """超分产出函数绑定这一张开始时取到的 ``sr`` 设置, 与同一张用来比对的参数一致."""

        async def produce(src: Path, out: Path) -> bool:
            return (await run_SR(src, out, cfg.sr, self._store.data_dir)).success

        return produce

    # --- 时间窗口 (本机时间) ---

    def _local(self, moment: datetime) -> datetime:
        return moment.astimezone(self._tz) if self._tz is not None else moment.astimezone()

    def _at(self, day: date, at: time) -> datetime:
        if self._tz is not None:
            return datetime.combine(day, at, tzinfo=self._tz)
        return datetime.combine(day, at).astimezone()

    def _next_occurrence(self, now: datetime, at: time) -> datetime:
        local = self._local(now)
        end = self._at(local.date(), at)
        return end if end > now else self._at(local.date() + timedelta(days=1), at)

    def _deadline(self, payload: PosterUpscalePayload) -> datetime | None:
        """截止时刻: ``deadline`` 与 ``window_end`` (本机时间 HH:MM, 取开跑之后最近的那个时刻) 里更早的."""
        now = self._clock()
        points: list[datetime] = []
        if payload.deadline is not None:
            given = payload.deadline
            points.append(
                given if given.tzinfo else (given.replace(tzinfo=self._tz) if self._tz else given.astimezone())
            )
        if payload.window_end is not None:
            points.append(self._next_occurrence(now, _hhmm(payload.window_end)))
        return min(points) if points else None

    def _in_window(self, payload: PosterUpscalePayload) -> bool:
        if payload.window_start is None or payload.window_end is None:
            return True
        now = self._local(self._clock()).time()
        start, end = _hhmm(payload.window_start), _hhmm(payload.window_end)
        if start == end:
            return True
        return start <= now < end if start < end else (now >= start or now < end)

    def _stop_reason(self, payload: PosterUpscalePayload, deadline: datetime | None) -> str | None:
        if deadline is not None and self._clock() >= deadline:
            return "deadline"  # 跑着跑着到了截止: 先于「不在窗口」(截止时刻同时也是窗口的结尾)
        if not self._in_window(payload):
            return "outside_window"
        return None

    # --- 入口 ---

    async def handle(self, payload: PosterUpscalePayload) -> TaskResult[PosterUpscaleResult]:
        start_hot = self._hot()
        result = PosterUpscaleResult(enabled=start_hot.sr.enabled)
        deadline = self._deadline(payload)
        reason = self._stop_reason(payload, deadline)
        if reason is not None:
            result.stop_reason = reason
            logger.info("poster upscale not started", reason=reason)
            return TaskResult(success=True, result=result)

        # 取回被就地覆盖的原图是保住来源原始数据, 与超分开关无关: 超分关着也照做 (Q148), 只是不再往下超分.
        reason, attempted = await self._repair_legacy(payload, deadline, result)  # limit 也管修复阶段
        if not start_hot.sr.enabled:
            logger.warning("poster upscale not run: sr disabled", repaired=result.repaired, legacy=result.legacy_total)
            result.stop_reason = reason
            if result.legacy_total == 0:
                return TaskResult(success=False, result=result, error=SR_DISABLED_MESSAGE)
            finished = self._finish(result)
            if finished.success:
                self._note(result, f"已取回 {result.repaired} 张原图; 超分未开启, 本次不超分")
                return finished
            return TaskResult(success=False, result=result, error=SR_DISABLED_MESSAGE)
        if reason is not None:
            result.stop_reason = reason
            return self._finish(result)

        found = await find_pending_posters(
            self._repo,
            self._store,
            start_hot.sr,
            library_id=payload.library_id,
            media_file_ids=payload.media_file_ids,
            force=payload.force,
        )
        # 修复没能取回原图的 (已在 repair_failed 里记过原因) 本次不能超分.
        candidates = [c for c in found if not c.legacy]
        result.candidates = len(candidates)
        libraries = {lib.id: lib for lib in await self._repo.list_libraries() if lib.id is not None}
        batch = TrashBatch.start(TrashBatchKind.POSTER_UPSCALE)
        total = len(candidates)
        done = 0
        await self.report_progress(0, total, "upscale")
        baseline = start_hot
        for i, cand in enumerate(candidates, start=1):
            if payload.limit is not None and attempted >= payload.limit:
                break
            # 每张海报开始前重取热配置 (sr 判定与参数、JPEG 质量、水印、保留已有图片); 超分开关与候选清单仍是开跑时的.
            cfg = self._hot()
            if log_hot_change("poster", baseline, cfg, _POSTER_SCOPES, url=cand.resource.url):
                baseline = cfg
            if await self._held(cand):  # (fork) 暂停处理: 不超分、不换图
                result.held += 1
                done = i
                continue
            reason = self._stop_reason(payload, deadline)
            if reason is None and not cand.place_only:
                # 先判断是否确实要做 (判定到现在可能已变), 要做才过显存守卫.
                if not await self._still_needed(cand, payload.force, cfg):
                    result.skipped += 1
                    done = i
                    continue
                reason = await self._gate.wait(deadline, result.unloaded)
                if reason is not None and self._gate.busy_detail:  # (fork)
                    self._note(result, f"显卡按占用处理: {self._gate.busy_detail}")
            if reason is not None:
                result.stop_reason = reason
                break
            try:
                if cand.place_only:
                    await self._place_and_track(cand, libraries, batch, result, cfg)
                else:
                    attempted += await self._upscale_one(cand, payload, libraries, batch, result, cfg)
            except Exception as exc:  # 一张出错不能中断整批
                result.failed += 1
                self._note(result, f"{cand.resource.url}: 处理失败 ({exc})")
                logger.warning("poster upscale item failed", url=cand.resource.url, error=str(exc))
            done = i
            await self.report_progress(i, total, f"{i}/{total}")

        if result.stop_reason is not None or (payload.limit is not None and attempted >= payload.limit):
            result.remaining = max(total - done, 0)
        return self._finish(result)

    async def _held(self, cand: PosterCandidate) -> bool:
        """(fork) 用这张海报的任一影片暂停处理中."""
        return bool(await self._repo.held_media_ids([media.id for media, _ in cand.media]))

    async def _still_needed(self, cand: PosterCandidate, force: bool, cfg: HotSettings) -> bool:
        record = await self._store.get_by_url(cand.resource.url)
        if record is None:
            return False
        verdict = await _assess(self._store, record, self._store.full_path(record), cfg.sr, force)
        return verdict in (_Verdict.FRESH, _Verdict.REDO)

    def _finish(self, result: PosterUpscaleResult) -> TaskResult[PosterUpscaleResult]:
        logger.info("poster upscale completed", **result.model_dump(exclude={"type", "notes"}))
        ok = result.failed == 0 and result.place_failed == 0 and result.repair_failed == 0
        return TaskResult(success=ok, result=result)

    @staticmethod
    def _note(result: PosterUpscaleResult, text: str) -> None:
        if len(result.notes) < _NOTES_LIMIT:
            result.notes.append(text)

    # --- 旧资源修复 ---

    async def _resolve_record(self, url: str) -> Resource | None:
        token = internal_url_hash(url)
        if token is not None:
            found = await self._store.get_by_url_hash(token)
            return found[0] if found else None
        return await self._store.get_by_url(url)

    async def _repair_scope(self, payload: PosterUpscalePayload) -> set[str] | None:
        """修复阶段的范围: 载荷限定了库 / 影片文件时, 只含这些影片引用的资源 (及派生资源的源图); 否则不限 (None)."""
        if payload.media_file_ids is None and payload.library_id is None:
            return None
        files = await self._repo.list_media_files(limit=None, library_id=payload.library_id, ids=payload.media_file_ids)
        metadata = await self._repo.get_metadata_by_ids([f.metadata_id for f in files if f.metadata_id])
        urls: set[str] = set()
        for meta in metadata:
            urls.update(meta.poster_urls or [])
            urls.update(meta.thumb_urls or [])
            for group in (meta.extrafanart_urls or {}).values():
                urls.update(group)
        scope: set[str] = set()
        for url in urls:
            record = await self._resolve_record(url)
            if record is None:
                continue
            scope.add(record.url)
            src = (record.meta or {}).get("src")
            if isinstance(src, str):
                scope.add(src)
        return scope

    async def _repair_legacy(
        self, payload: PosterUpscalePayload, deadline: datetime | None, result: PosterUpscaleResult
    ) -> tuple[str | None, int]:
        """带旧标记的资源取回原图. 返回 (被拦下的原因, 已尝试数); 原因非空表示提前停下 (已做的保留, 下次接着做).

        范围跟随载荷 (限定了库 / 影片文件就只修这些), ``limit`` 也管这一段, 先建一次「源图 -> 派生裁切」映射.
        连续 ``_REPAIR_BREAKER`` 次下载失败 (连接 / 超时一类, 多半是网络或代理问题) 就熔断: ``repair_aborted``.
        """
        store = self._store
        records = await store.list_all()
        scope = await self._repair_scope(payload)
        dependents: dict[str, list[Resource]] = {}
        for rec in records:
            meta = rec.meta if isinstance(rec.meta, dict) else {}
            if meta.get("op") == "crop" and isinstance(meta.get("src"), str):
                dependents.setdefault(meta["src"], []).append(rec)
        legacy = [r for r in records if store.has_legacy_marker(r) and (scope is None or r.url in scope)]
        result.legacy_total = len(legacy)
        originals = [r for r in legacy if r.url.startswith(("http://", "https://"))]  # 其余是派生资源: 随源图重建
        attempts = consecutive = 0
        await self.report_progress(0, len(originals), "repair")
        for i, res in enumerate(originals, start=1):
            if payload.limit is not None and attempts >= payload.limit:
                break
            reason = self._stop_reason(payload, deadline)
            if reason is not None:
                return reason, attempts
            if not store.restore_due(res, now=self._clock()):
                result.repair_backoff += 1
                continue
            held_urls = await held_resource_locators(self._repo, store)  # (fork)
            if res.url in held_urls:
                result.held += 1
                continue
            attempts += 1
            try:
                # 先给以它为源的裁切海报打上「待重建」, 原图写回后清不掉的标记也能在下次接着重建.
                for dep in dependents.get(res.url, []):
                    await store.patch_meta(dep.url, set_={META_RECROP: True})
                client = self._current_client()
                failure = (
                    await store.restore_original(res, client, now=self._clock())
                    if client is not None
                    else RestoreFailure("没有可用的下载通道")
                )
            except Exception as exc:
                failure = RestoreFailure(f"处理出错: {exc}")
            if failure is not None:
                result.repair_failed += 1
                self._note(result, f"{res.url}: 无法取回原图, 已跳过 ({failure})")
                logger.warning("legacy original not restored", url=res.url, reason=str(failure))
                consecutive = consecutive + 1 if failure.download else 0
                if consecutive >= _REPAIR_BREAKER:
                    self._note(result, f"连续 {_REPAIR_BREAKER} 次下载失败, 本次不再继续修复旧资源")
                    return "repair_aborted", attempts
            else:
                result.repaired += 1
                consecutive = 0
            await self.report_progress(i, len(originals), f"repair {i}/{len(originals)}")
        return await self._recrop_derived(payload, deadline, result, scope), attempts

    async def _recrop_derived(
        self,
        payload: PosterUpscalePayload,
        deadline: datetime | None,
        result: PosterUpscaleResult,
        scope: set[str] | None,
    ) -> str | None:
        store = self._store
        for res in await store.list_all():
            meta = res.meta if isinstance(res.meta, dict) else {}
            if meta.get("op") != "crop" or not (store.has_legacy_marker(res) or meta.get(META_RECROP)):
                continue
            if meta.get(META_RECROP_FAILED) or (scope is not None and res.url not in scope):
                continue  # 已知无法自动重建的 (不再重试、不再重复记备注) / 不在本次范围
            reason = self._stop_reason(payload, deadline)
            if reason is not None:
                return reason
            held_urls = await held_resource_locators(self._repo, store)  # (fork)
            if res.url in held_urls or meta.get("src") in held_urls:
                result.held += 1
                continue
            failure, permanent = await self._recrop_one(res)
            if failure is None:
                result.recropped += 1
                continue
            result.recrop_failed += 1
            self._note(result, f"{res.url}: 无法按原图重新裁切, 已跳过 ({failure})")
            if permanent:
                await store.patch_meta(res.url, set_={META_RECROP_FAILED: failure})
        return None

    async def _recrop_one(self, res: Resource) -> tuple[str | None, bool]:
        """返回 (失败原因, 是否永久无法重建). 成功 (None, False)."""
        meta = res.meta or {}
        src_url, args = meta.get("src"), meta.get("args")
        if not isinstance(src_url, str) or not isinstance(args, str):
            return "缺少源图记录", True
        try:
            ratio = float(args)
        except ValueError:
            return "手动裁切框按放大后的图量过, 无法重建", True
        src = await self._store.get_by_url(src_url)
        if src is None or self._store.has_legacy_marker(src):
            return "源图还没取回原图", False
        src_path = self._store.full_path(src)
        quality = self._hot().scraping.jpeg_quality

        async def producer(dest: Path) -> bool:
            return await asyncio.to_thread(crop_poster, src_path, dest, poster_ratio=ratio, jpeg_quality=quality)

        failure = await self._store.rebuild_derived(res.url, producer)
        return failure, False

    # --- 逐张超分 ---

    async def _upscale_one(
        self,
        cand: PosterCandidate,
        payload: PosterUpscalePayload,
        libraries: Mapping[int, Library],
        batch: TrashBatch,
        result: PosterUpscaleResult,
        cfg: HotSettings,
    ) -> int:
        """返回计入「尝试」的数 (成功与失败 1, 跳过 0)."""
        outcome = await self._store.upscale_in_place(
            cand.resource, sr_args_dict(cfg.sr), self._sr_producer_for(cfg), force=payload.force
        )
        if outcome is UpscaleOutcome.UPSCALED:
            result.upscaled += 1
            await self._place_and_track(cand, libraries, batch, result, cfg)
            return 1
        if outcome is UpscaleOutcome.FAILED:
            result.failed += 1
            return 1
        if outcome is UpscaleOutcome.NO_ORIGINAL:
            result.repair_failed += 1
            self._note(result, f"{cand.resource.url}: 原图不在盘上, 已跳过")
        else:
            result.skipped += 1
        return 0

    async def _place_and_track(
        self,
        cand: PosterCandidate,
        libraries: Mapping[int, Library],
        batch: TrashBatch,
        result: PosterUpscaleResult,
        cfg: HotSettings,
    ) -> None:
        """放进库内; 有放图失败就记「待放图」(下次只重试放图), 全部成功就清掉."""
        ok = await self._update_library_posters(cand, libraries, batch, result, cfg)
        url = cand.resource.url
        if ok:
            await self._store.patch_meta(url, remove=[META_PLACE_PENDING])  # 放图成功一律清掉「待放图」
        else:
            result.place_pending += 1
            await self._store.patch_meta(url, set_={META_PLACE_PENDING: True})

    async def _update_library_posters(
        self,
        cand: PosterCandidate,
        libraries: Mapping[int, Library],
        batch: TrashBatch,
        result: PosterUpscaleResult,
        cfg: HotSettings,
    ) -> bool:
        """已整理 (库内海报路径上已有文件) 的影片: 用超分后的海报替换库内那份. 返回是否没有放图失败."""
        record = await self._store.get_by_url(cand.resource.url)
        if record is None:
            return True
        source = self._store.served(record)[0]
        ok = True
        for media, _ in cand.media:
            library = libraries.get(media.library_id) if media.library_id is not None else None
            if library is None:
                continue
            if normalize_link_template(library.link_template) is not None:
                self._note(result, f"{media.path}: 库设置了链接模板, 海报位置不确定, 只更新资源")
                continue
            try:
                async with await self._locks.get(media.library_id):
                    placed = await self._place_one(cand, media, library, source, batch, result, cfg)
            except Exception as exc:  # 一个文件出错不能中断整批
                logger.warning("library poster update failed", path=media.path, error=str(exc))
                result.place_failed += 1
                ok = False
                continue
            if placed is PlaceResult.WRITTEN:
                result.placed += 1
            elif placed is PlaceResult.KEPT:
                result.place_kept += 1
        return ok

    async def _place_one(
        self,
        cand: PosterCandidate,
        media: MediaFile,
        library: Library,
        source: Path,
        batch: TrashBatch,
        result: PosterUpscaleResult,
        cfg: HotSettings,
    ) -> PlaceResult | None:
        """库锁内重新读影片与条目 (判定到现在可能已变), 确认第一张本地海报仍是这个资源再渲染路径、放图."""
        if media.id is None:
            return None
        fresh = await self._repo.get_media_file(media.id)
        metadata = await self._repo.get_metadata(fresh.metadata_id) if fresh and fresh.metadata_id is not None else None
        if fresh is None or metadata is None or metadata.discarded_at is not None:
            self._note(result, f"{media.path}: 影片已不存在或已弃置, 跳过放图")
            return None
        first = await _local_poster(self._store, metadata.poster_urls or [])
        if first is None or first[0].url != cand.resource.url:
            self._note(result, f"{media.path}: 影片的海报已换成别的图, 跳过放图")
            return None
        definition = await sync_effective_definition(self._repo, fresh, is_vr=metadata.vr)
        file_info = replace(parse_file_info(fresh.path, has_subtitle=fresh.has_subtitle), definition=definition)
        genders = await self._repo.get_film_actor_genders(metadata)
        target = resolve_companion_paths(
            library,
            metadata,
            Path(fresh.path),
            file_info=file_info,
            safe_dirs=self._safe_dirs,
            actor_genders=genders,
        ).poster
        if not await asyncio.to_thread(target.is_file):
            return None  # 未整理或库里没有海报: 只更新资源
        if media.id not in await self._repo.organized_media_file_ids([fresh]):
            # 库内那份海报不一定是 amane 写的: 只替换有 DONE 整理记录 (确认是 amane 写出的) 的.
            self._note(result, f"{media.path}: 未经 amane 整理, 库内海报不动")
            return None
        with output_owner(
            metadata_id=metadata.id, media_file_id=fresh.id, number=metadata.number, library_id=library.id
        ):
            return await _place_poster(
                source,
                target,
                config=cfg,
                file_info=file_info,
                content_type=metadata.content_type,
                watermark_dir=self._watermark_dir,
                library_root=Path(library.root_for(target)),
                batch=batch,
                keep=cfg.scraping.keep_existing_images,
            )
