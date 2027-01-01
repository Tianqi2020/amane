"""叙事日志与结构化产物同一目录、同一生命周期. WebClient 经 ContextVar 接入 HTTP 缓冲."""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
import sys
from collections import deque
from collections.abc import Generator
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog

from ..net.errors import FailureReason
from ..net.recording import bind_http_recorder_lookup, skip_http_body
from ..secret_scrub import account_names, scrub_body, scrub_names, scrub_text
from ..version import get_version
from . import shared_config  # (fork)
from .logging import SHARED_PROCESSORS
from .models import (
    OUTCOME_DETAIL_LIMIT,
    RECORD_VERSION,
    SECRETS_HOT_FILENAME,
    CaptureReason,
    HttpExchangeMeta,
    RecordManifest,
    SiteOutcomeKind,
    SiteOutcomeRecord,
    TaskSnapshot,
    TaskSummary,
)
from .redact import hot_slice_for_task, redact_hot

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import Task

_log = structlog.get_logger()
_NAMED_LOGGERS: dict[str, Any] = {}


def _caller_logger(depth: int = 2) -> Any:
    """按调用方所在的模块取日志器 (叙事方法 ``debug`` / ``info`` 等的调用方), 让日志的 ``logger`` 是真正产生它的模块.

    原来所有叙事记录都记在 ``amane.observability.recorder`` 名下, 按模块临时开 DEBUG (``logging.debug_modules``) 与按模块统计都无从谈起.
    """
    try:
        name = str(sys._getframe(depth).f_globals.get("__name__") or "amane")
    except ValueError:
        return _log
    found = _NAMED_LOGGERS.get(name)
    if found is None:
        found = _NAMED_LOGGERS[name] = structlog.get_logger(name) if name.startswith("amane") else _log
    return found


_recorder_ctx: ContextVar[Recorder | None] = ContextVar("task_recorder", default=None)
_task_id_ctx: ContextVar[int | None] = ContextVar("task_id", default=None)

#: 记 info 而不是 warning 的 HTTP 状态: 「页面不存在」是正常的查无此页.
_NOT_FOUND_STATUSES = frozenset({404, 410})


def get_recorder() -> Recorder | None:
    """无 begin 时为 None."""
    return _recorder_ctx.get()


@contextlib.contextmanager
def suppress_recorder() -> Generator[None]:
    """这一段里没有任务记录器 (日志只走普通日志): 一个任务里连续处理成千上万部片的离线重算, 不让记录器的内存随片数累积."""
    token = _recorder_ctx.set(None)
    try:
        yield
    finally:
        _recorder_ctx.reset(token)


def current() -> Recorder | _LogOnly:
    """无任务上下文时退回仅转发 logger 的空壳."""
    return _recorder_ctx.get() or _LogOnly(_log)


def get_task_id() -> int | None:
    return _task_id_ctx.get()


class TaskIdFilter(logging.Filter):
    def __init__(self, task_id: int) -> None:
        super().__init__()
        self._task_id = task_id

    def filter(self, record: logging.LogRecord) -> bool:
        return _task_id_ctx.get() == self._task_id


def task_dir_for(log_dir: Path, task_id: int) -> Path:
    return log_dir / "tasks" / f"task-{task_id}"


def remove_task_dir(log_dir: Path, task_id: int) -> None:
    path = task_dir_for(log_dir, task_id)
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def amane_version() -> str:
    return get_version()


@dataclass
class _PendingExchange:
    meta: HttpExchangeMeta
    body: bytes | None


@dataclass(frozen=True, slots=True)
class _LogOnly:
    """无 begin 时叙事转发 logger, 结构化落盘为空操作."""

    _logger: Any

    def debug(self, event: str, **kwargs: Any) -> None:
        _caller_logger().debug(event, **kwargs)

    def info(self, event: str, **kwargs: Any) -> None:
        _caller_logger().info(event, **kwargs)

    def warning(self, event: str, **kwargs: Any) -> None:
        _caller_logger().warning(event, **kwargs)

    def error(self, event: str, **kwargs: Any) -> None:
        _caller_logger().error(event, **kwargs)

    def exception(self, event: str, **kwargs: Any) -> None:
        _caller_logger().exception(event, **kwargs)

    def update_summary(self, **kwargs: Any) -> None:
        return None

    def record_site_outcome(
        self,
        *,
        site: str,
        outcome: SiteOutcomeKind,
        reason: FailureReason | None = None,
        http_status: int | None = None,
        detail: str | None = None,
    ) -> None:
        return None

    def site_outcomes(self, *, include_unqueried: bool = False) -> list[SiteOutcomeRecord]:
        return []

    def note_cache_hit(self, cache_key: str) -> None:
        return None

    def note_fallback_route(self, cache_key: str) -> None:
        return None

    def write_raw_cache(self, raw: dict[str, Any]) -> None:
        return None

    def record_http(self, **kwargs: Any) -> None:
        return None


class Recorder:
    """叙事方法经 structlog, 由本实例安装的 FileHandler 写入 task.log."""

    def __init__(self, root: Path, task_id: int):
        self.root = root
        self.task_id = task_id
        self.summary = TaskSummary()
        self._config_hot: str | None = None  # (fork) 设置快照共用副本的编号
        self._exchanges: list[_PendingExchange] = []
        # (fork) 留存正文的总量上限: 正文要到任务结束才落盘, 不设上限内存只增不减
        self._body_limit: int | None = None  # begin() 按 logging.capture_body_max_mb 设
        self._body_bytes = 0
        self._held_bodies: deque[_PendingExchange] = deque()
        self._seq = 0
        self._http_captured = False
        self._capture_reason = CaptureReason.NONE
        self._recorder_token: Token[Recorder | None] | None = None
        self._task_id_token: Token[int | None] | None = None
        self._log_handler: logging.FileHandler | None = None

    @classmethod
    def begin(cls, log_dir: Path, task: Task, hot: HotSettings) -> Recorder:
        assert task.id is not None
        root = task_dir_for(log_dir, task.id)
        root.mkdir(parents=True, exist_ok=True)
        (root / "summary.json").unlink(missing_ok=True)  # id 复用时删除残留刮削摘要
        # 旧版本在这里写过明文密钥旁路文件 (Q116); 任务目录从此不存任何密钥原值, id 复用时顺手清掉旧文件.
        legacy = root / SECRETS_HOT_FILENAME
        if legacy.exists():
            legacy.unlink(missing_ok=True)
            _log.info("removed legacy plaintext secrets file", path=str(legacy))
        rec = cls(root, task.id)
        rec._body_limit = hot.logging.capture_body_max_mb * 1024 * 1024  # (fork)
        rec._task_id_token = _task_id_ctx.set(task.id)
        rec._recorder_token = _recorder_ctx.set(rec)
        rec._install_log_handler()
        task_type = str(task.type)
        hot_dump = hot_slice_for_task(hot.model_dump(mode="json"), task_type)
        rec._write_config_and_snapshot(task, redact_hot(hot_dump))  # (fork)
        return rec

    def _write_config_and_snapshot(self, task: Task, config: dict[str, Any]) -> None:
        """(fork) 设置快照存共用副本, ``task.json`` 记编号; 共用副本写不进去时照旧在任务目录里写一份."""
        own = self.root / shared_config.TASK_CONFIG_FILENAME
        text = self._json_text(config)
        try:
            self._config_hot = shared_config.store(self.root.parent, text.encode("utf-8"))
        except OSError:
            _log.warning("shared task config write failed", task_id=self.task_id, exc_info=True)
            own.write_text(text, encoding="utf-8")
        self._write_task_snapshot(task)
        if self._config_hot is not None:  # 同 id 目录里残留的旧副本: 读取时它优先, 必须删掉
            try:
                own.unlink(missing_ok=True)
            except OSError:
                _log.warning("stale task config not removed", path=str(own), exc_info=True)

    def debug(self, event: str, **kwargs: Any) -> None:
        _caller_logger().debug(event, **kwargs)

    def info(self, event: str, **kwargs: Any) -> None:
        _caller_logger().info(event, **kwargs)

    def warning(self, event: str, **kwargs: Any) -> None:
        _caller_logger().warning(event, **kwargs)

    def error(self, event: str, **kwargs: Any) -> None:
        _caller_logger().error(event, **kwargs)

    def exception(self, event: str, **kwargs: Any) -> None:
        _caller_logger().exception(event, **kwargs)

    def record_http(
        self,
        *,
        method: str,
        url: str,
        status: int | None,
        error: str | None,
        content_type: str | None,
        body: bytes | None,
        elapsed_ms: int | None,
        queue_ms: int | None = None,
        attempts: int | None = None,
        capture_body: bool = True,
        exit: str | None = None,  # (fork) 出口名
    ) -> None:
        """body 只写入 http/, 不写入 task.log."""
        site = _site_from_context()
        self._seq += 1
        seq = self._seq
        body_file: str | None = None
        stored: bytes | None = None
        body_size = len(body) if body is not None else None
        if capture_body and body is not None and not skip_http_body():
            ext = _guess_ext(content_type, body)
            body_file = f"bodies/{seq:04d}{ext}"
            stored = body
        self._exchanges.append(
            exchange := _PendingExchange(
                meta=HttpExchangeMeta(
                    seq=seq,
                    site=site,
                    method=method.upper(),
                    url=url,
                    status=status,
                    error=error,
                    content_type=content_type,
                    body_file=body_file,
                    body_size=body_size,
                    elapsed_ms=elapsed_ms,
                    queue_ms=queue_ms,
                    exit=exit,  # (fork)
                ),
                body=stored,
            )
        )
        if stored is not None:  # (fork)
            self._hold_body(exchange, len(stored))
        payload: dict[str, Any] = {
            "seq": seq,
            "site": site,
            "method": method.upper(),
            "url": url,
            "status": status,
            "elapsed_ms": elapsed_ms,
        }
        if queue_ms is not None:
            payload["queue_ms"] = queue_ms
        if exit is not None:  # (fork)
            payload["exit"] = exit
        if error:
            payload["error"] = error
        if attempts is not None:
            payload["attempts"] = attempts
        if error and status in _NOT_FOUND_STATUSES:
            # 页面不存在是「没查到」, 结论由站点结果 (not_found) 另记; 记成警告只会淹没真正的错误 (Q203).
            self.info("http exchange", **payload)
        elif error:
            self.warning("http exchange", **payload)
        else:
            self.debug("http exchange", **payload)

    def _hold_body(self, exchange: _PendingExchange, size: int) -> None:
        """(fork) 超过上限时从最早的正文丢起 (失败原因多在后面的请求里), 丢掉的在元信息里标明."""
        self._held_bodies.append(exchange)
        self._body_bytes += size
        while self._body_limit is not None and self._body_bytes > self._body_limit:
            dropped = self._held_bodies.popleft()
            self._body_bytes -= len(dropped.body or b"")
            dropped.body = None
            dropped.meta.body_file = None
            dropped.meta.body_note = "正文未保存（超过每个任务的留存上限）"

    def update_summary(self, **kwargs: Any) -> None:
        self.summary = self.summary.model_copy(update=kwargs)

    def record_site_outcome(
        self,
        *,
        site: str,
        outcome: SiteOutcomeKind,
        reason: FailureReason | None = None,
        http_status: int | None = None,
        detail: str | None = None,
    ) -> None:
        """同站点多次上报合并: outcome 取更差; 已写入的 reason 不被后续默认值覆盖."""
        existing = self.summary.outcomes.get(site)
        if existing is None:
            record = SiteOutcomeRecord(
                site=site, outcome=outcome, reason=reason, http_status=http_status, detail=detail
            )
        else:
            record = existing.model_copy(
                update={
                    "outcome": _worse_outcome(existing.outcome, outcome),
                    "reason": existing.reason or reason,
                    "http_status": existing.http_status if existing.http_status is not None else http_status,
                    "detail": existing.detail or detail,
                }
            )
        self.summary = self.summary.model_copy(update={"outcomes": {**self.summary.outcomes, site: record}})

    def site_outcomes(self, *, include_unqueried: bool = False) -> list[SiteOutcomeRecord]:
        """本次任务已上报的站点结果, 按查询顺序; `detail` 截断后随任务结果返回.

        `include_unqueried` 供失败 / 取消时补交: 抓取中崩掉时站点已上报, 但调度顺序还没写进
        summary, 这些站点按完成顺序排在已查询站点之后.
        """
        sites = list(self.summary.sites_queried)
        if include_unqueried:
            sites += [site for site in self.summary.outcomes if site not in self.summary.sites_queried]
        out: list[SiteOutcomeRecord] = []
        for site in sites:
            record = self.summary.outcomes.get(site)
            if record is None:
                continue
            detail = record.detail
            if detail is not None and len(detail) > OUTCOME_DETAIL_LIMIT:
                record = record.model_copy(update={"detail": detail[:OUTCOME_DETAIL_LIMIT], "detail_truncated": True})
            out.append(record)
        return out

    def note_fallback_route(self, cache_key: str) -> None:
        """把该站的结果标成「兜底放行」; 站没有结果记录 (如被限流前就被取消) 时不凭空造一条."""
        existing = self.summary.outcomes.get(cache_key)
        if existing is None:
            return
        record = existing.model_copy(update={"fallback_route": True})
        self.summary = self.summary.model_copy(update={"outcomes": {**self.summary.outcomes, cache_key: record}})
        self.info("site retried by fallback route", cache_key=cache_key)

    def note_cache_hit(self, cache_key: str) -> None:
        self.record_site_outcome(site=cache_key, outcome=SiteOutcomeKind.CACHE_HIT)
        self.debug("site cache hit", cache_key=cache_key)

    def write_raw_cache(self, raw: dict[str, Any]) -> None:
        # 上游原始数据: 回放要用, 不做按值替换 (普通词的 cookie 值会把它改坏), 其中本就没有配置密钥
        self._write_json(self.root / "raw_cache.json", raw, scrub=False)

    def finalize(
        self,
        task: Task,
        *,
        success: bool,
        error: str | None,
        debug_capture: bool,
        capture_images: bool = False,
        capture_videos: bool = False,
    ) -> None:
        try:
            self._close_log_handler()
            self._write_task_snapshot(task)
            if self.summary.eligible_sites or self.summary.sites_queried or self.summary.outcomes:
                self._write_json(self.root / "summary.json", self.summary.model_dump(mode="json"))

            keep_http = (not success) or debug_capture
            if keep_http and self._exchanges:
                self._flush_http(self.root / "http", capture_images=capture_images, capture_videos=capture_videos)
                self._http_captured = True
                self._capture_reason = CaptureReason.DEBUG_FLAG if debug_capture and success else CaptureReason.FAILURE
            else:
                self._discard_http_bodies()
                self._http_captured = False
                self._capture_reason = CaptureReason.NONE

            manifest = RecordManifest(
                record_version=RECORD_VERSION,
                amane_version=amane_version(),
                created_at=datetime.now(UTC),
                task_id=self.task_id,
                redacted=True,
                http_captured=self._http_captured,
                capture_reason=self._capture_reason,
            )
            self._write_json(self.root / "manifest.json", manifest.model_dump(mode="json"))
        finally:
            self.close()

    def close(self) -> None:
        self._close_log_handler()
        # Worker stop / lifespan teardown may run in a different asyncio Context than begin();
        # ContextVar.reset then raises ValueError - clear tokens without resetting foreign context.
        if self._recorder_token is not None:
            with contextlib.suppress(ValueError):
                _recorder_ctx.reset(self._recorder_token)
            self._recorder_token = None
        if self._task_id_token is not None:
            with contextlib.suppress(ValueError):
                _task_id_ctx.reset(self._task_id_token)
            self._task_id_token = None

    def _install_log_handler(self) -> None:
        handler = logging.FileHandler(self.root / "task.log", encoding="utf-8")
        handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                processors=[
                    structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                    structlog.processors.JSONRenderer(),
                ],
                foreign_pre_chain=SHARED_PROCESSORS,
            )
        )
        handler.addFilter(TaskIdFilter(self.task_id))
        logging.getLogger("amane").addHandler(handler)
        self._log_handler = handler

    def _close_log_handler(self) -> None:
        handler = self._log_handler
        if handler is None:
            return
        self._log_handler = None
        root_logger = logging.getLogger("amane")
        root_logger.removeHandler(handler)
        handler.close()

    def _flush_http(self, http_dir: Path, *, capture_images: bool = False, capture_videos: bool = False) -> None:
        http_dir.mkdir(parents=True, exist_ok=True)
        (http_dir / "bodies").mkdir(parents=True, exist_ok=True)
        # (fork, Q490) 账号名先从全部正文里认出来: 别的页面里不在链接上的同一个名字也要换掉
        names = set().union(*(account_names(item.body) for item in self._exchanges if item.body is not None))
        with (http_dir / "index.jsonl").open("w", encoding="utf-8") as f:
            for item in self._exchanges:
                if item.body is not None and item.meta.body_file:
                    kind = classify_body(item.meta.content_type, item.meta.url, item.body)
                    allowed = (
                        kind == "text" or (kind == "image" and capture_images) or (kind == "video" and capture_videos)
                    )
                    if not allowed:
                        item.meta.body_file = None
                        item.meta.body_note = "正文未保存（二进制）"
                        item.body = None
                if item.body is not None and item.meta.body_file:
                    (http_dir / item.meta.body_file).write_bytes(scrub_body(item.body, names))
                f.write(scrub_names(scrub_text(item.meta.model_dump_json()), names) + "\n")  # (fork, Q490)

    def _discard_http_bodies(self) -> None:
        for item in self._exchanges:
            item.body = None
            item.meta.body_file = None

    def _write_task_snapshot(self, task: Task) -> None:
        assert task.id is not None
        snap = TaskSnapshot(
            id=task.id,
            type=str(task.type),
            status=str(task.status),
            payload=task.payload or {},
            result=task.result,
            error=task.error,
            priority=task.priority,
            created_at=task.created_at,
            started_at=task.started_at,
            finished_at=task.finished_at,
            config_hot=self._config_hot,  # (fork)
        )
        self._write_json(self.root / "task.json", snap.model_dump(mode="json"))

    @staticmethod
    def _json_text(data: Any, *, scrub: bool = True) -> str:
        # 兜底: 任务错误文本、站点 detail 等自由文本里可能带出配置原文, 落盘前遮蔽已知密钥值 (Q116)
        text = json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n"
        return scrub_text(text) if scrub else text

    @classmethod
    def _write_json(cls, path: Path, data: Any, *, scrub: bool = True) -> None:
        path.write_text(cls._json_text(data, scrub=scrub), encoding="utf-8")


def load_http_index(http_dir: Path) -> list[tuple[HttpExchangeMeta, bytes | None]]:
    index_path = http_dir / "index.jsonl"
    if not index_path.is_file():
        return []
    out: list[tuple[HttpExchangeMeta, bytes | None]] = []
    for line in index_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        meta = HttpExchangeMeta.model_validate_json(line)
        body: bytes | None = None
        if meta.body_file:
            body_path = http_dir / meta.body_file
            if body_path.is_file():
                body = body_path.read_bytes()
        out.append((meta, body))
    return out


def _site_from_context() -> str | None:
    try:
        ctx = structlog.contextvars.get_contextvars()
        site = ctx.get("site")
        return str(site) if site is not None else None
    except Exception:
        return None


_TEXT_CT_MARKERS = ("json", "xml", "html", "javascript", "ecmascript", "yaml", "x-www-form-urlencoded", "graphql")
_VIDEO_CT_MARKERS = ("mpegurl", "mp2t", "mp4", "matroska", "webm", "dash+xml")
_VIDEO_SUFFIXES = (".mp4", ".m4s", ".m4v", ".m3u8", ".ts", ".mkv", ".webm", ".mov", ".flv", ".avi", ".wmv", ".mpd")
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".ico", ".svg")
_IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"BM", b"RIFF")


def classify_body(content_type: str | None, url: str, body: bytes) -> str:
    """把响应正文归为 text / image / video / other; 优先看 content-type, 缺失或笼统时看 URL 后缀与前若干字节."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("image/"):
        return "text" if ct == "image/svg+xml" else "image"
    if ct.startswith("video/") or (any(m in ct for m in _VIDEO_CT_MARKERS) and not ct.startswith("text/")):
        return "video"
    if ct.startswith("text/") or any(m in ct for m in _TEXT_CT_MARKERS):
        return "text"
    if ct.startswith("audio/"):
        return "other"
    path = urlsplit(url).path.lower()
    if ct in ("", "application/octet-stream", "binary/octet-stream", "application/binary"):
        if path.endswith(_VIDEO_SUFFIXES):
            return "video"
        if path.endswith(_IMAGE_SUFFIXES) or body.startswith(_IMAGE_MAGIC):
            return "image"
        if not ct and _looks_like_text(body):
            return "text"
    return "other"


def _looks_like_text(body: bytes) -> bool:
    head = body[:2048]
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as e:
        # 只是截断在多字节字符中间, 不算二进制
        if e.start < len(head) - 4:
            return False
    return True


def _guess_ext(content_type: str | None, body: bytes) -> str:
    if content_type:
        ct = content_type.split(";")[0].strip().lower()
        if "json" in ct:
            return ".json"
        if "html" in ct:
            return ".html"
        if "xml" in ct:
            return ".xml"
        if ct.startswith("text/"):
            return ".txt"
    stripped = body.lstrip()[:1]
    if stripped in (b"{", b"["):
        try:
            json.loads(body)
            return ".json"
        except Exception:
            pass
    if stripped == b"<" or b"<html" in body[:200].lower():
        return ".html"
    return ".bin"


def _worse_outcome(a: SiteOutcomeKind, b: SiteOutcomeKind) -> SiteOutcomeKind:
    order = {SiteOutcomeKind.CACHE_HIT: 0, SiteOutcomeKind.OK: 1, SiteOutcomeKind.FAILED: 2}
    return a if order[a] >= order[b] else b


# 避免 net → observability 硬依赖
bind_http_recorder_lookup(get_recorder)
