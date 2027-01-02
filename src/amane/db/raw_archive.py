"""被覆盖 / 被移除之前的原始快照归档, 与字段改前改后记录 (数据三层方案第 0 期: 止血).

库里的 ``Metadata.raw`` / ``Actor.raw`` 是各站原始快照, 重刮、整份替换、站点身份核对排除、合并、清空人物资料都会让旧快照
消失. 这里在内容被替换或移除之前, 先往数据目录下追加一行 JSON (只增不改, 之后迁移到新表时可据此补回):

- ``archive/raw-snapshots-YYYYMM.jsonl``: 一行一份被覆盖 / 被移除的站点快照 (``archive_snapshot``).
- ``archive/field-changes-YYYYMM.jsonl``: 一行一次字段改动的改前改后 (``record_field_change``).

内容没变不写. 追加用进程内锁串行, utf-8, 一行一个对象.
(fork) 归档是覆盖 / 删除之前的最后一份旧值: **文件写不进时抛 ``ArchiveWriteError``**, 调用方 (都在写库事务里) 随之中止这次覆盖,
宁可没更新也不丢旧值. 内容本身序列化不出 (不是磁盘问题, 重试也一样) 只记 error 并计入告警, 不挡写入.
目录由启动时 ``set_archive_dir`` 指定 (数据目录下的 ``archive``); 没指定 (例如单元测试) 时什么也不写.
"""

import contextlib
import hashlib
import json
import threading
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from .. import failures, operator_context  # (fork)
from ..net.urls import normalize_detail_url

logger = structlog.get_logger()

ARCHIVE_DIRNAME = "archive"

REASON_OVERWRITTEN = "overwritten"
"""同一站的快照被新内容覆盖."""
REASON_REPLACED_WHOLE = "replaced_whole"
"""整份 raw 被替换, 这一站没有出现在新内容里."""
REASON_DROPPED_MISMATCH = "dropped_mismatch"
"""站点身份核对不符 (错片), 该站快照被删."""
REASON_MERGE_DISCARDED = "merge_discarded"
"""合并时目标已有同站且内容不同, 来源的快照被丢弃."""
REASON_ACTOR_CLEARED = "actor_cleared"
"""「清空人物资料」."""
REASON_FILM_DELETED = "film_deleted"
"""删除影片: 级联删掉整份 raw 之前."""

ARCHIVE_ERROR_MARKER = "旧值归档写不进"
"""(fork) ``ArchiveWriteError`` 文字里的固定标记 (任务系统据此当作一时的问题重试)."""


class ArchiveWriteError(RuntimeError):
    """(fork) 旧值归档写不进: 这次覆盖 / 删除不能做."""

    def __init__(self, cause: OSError) -> None:
        super().__init__(f"{ARCHIVE_ERROR_MARKER}, 这次没有覆盖 ({failures.reason_of(cause)})")


def _unarchivable(error: Exception) -> None:
    failures.lost("archive_content", "有旧值归档不了 (内容无法写成文本)", error)


_lock = threading.Lock()
_archive_dir: Path | None = None
_blocked = False  # (fork) 上次写归档遇到磁盘错误, 还没证实能写了
_probed = 0.0
PROBE_INTERVAL_S = 60.0
_PROBE_BYTES = 4 * 1024 * 1024


def archive_blocked() -> bool:
    """(fork) 归档现在写不进 (任务系统据此暂停认领联网刮削). 每分钟试写一次, 写得进就放行并撤掉告警."""
    global _blocked, _probed
    if not _blocked or _archive_dir is None:
        return False
    if time.monotonic() - _probed < PROBE_INTERVAL_S:
        return True
    _probed = time.monotonic()
    probe = _archive_dir / ".write-probe"
    try:
        _archive_dir.mkdir(parents=True, exist_ok=True)
        with probe.open("wb") as handle:
            handle.write(bytes(_PROBE_BYTES))
    except OSError:
        return True
    finally:
        with contextlib.suppress(OSError):
            probe.unlink(missing_ok=True)
    _blocked = False
    failures.ok("raw_archive")
    return False


def set_archive_dir(path: Path | None) -> None:
    """指定归档目录 (启动时设为数据目录下的 ``archive``); ``None`` 关闭归档."""
    global _archive_dir, _blocked
    _archive_dir = path
    _blocked = False


def get_archive_dir() -> Path | None:
    return _archive_dir


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _safe_encode(text: str) -> bytes:
    """UTF-8 编码, 孤立代理字符 (截断的表情等) 写成字面的反斜杠转义文本而不抛 ``UnicodeEncodeError``; 哈希与落盘同一口径."""
    return text.encode("utf-8", errors="backslashreplace")


def canonical_bytes(value: object) -> bytes:
    """规范 JSON 的字节 (``payload_sha256`` 就是对它 (去标记后) 取哈希); 来源库的 ``snapshots.payload`` 压缩的也是它."""
    return _safe_encode(canonical_json(value))


def strip_marks(value: object) -> object:
    """Mapping 去掉顶层 ``_`` 开头的标记键 (``_stale`` / ``_identity`` / ``_rescue`` ...), 其余原样返回."""
    if isinstance(value, Mapping):
        return {k: v for k, v in value.items() if not str(k).startswith("_")}
    return value


def comparable_payload(value: object) -> object:
    """**只用于比较** (不改正文、不改哈希): 去掉标记键与 ``same_number_check`` 记号, 并把 ``source_url`` 换成规范化后的网址 (去跟踪参数, 见 ``normalize_detail_url``).

    规范化上线前写进库的快照, ``source_url`` 还带 ``i3_ord`` 之类的跟踪参数; 上线后第一次重刮, 新快照的网址已规范化, 内容其实没变,
    不能因此判成 ``overwritten`` 再归档一遍, 回填去重也按这个口径比."""
    stripped = strip_marks(value)
    if isinstance(stripped, Mapping) and _CHECK_NOTE in stripped:  # (fork) 核对记号不是来源给的内容
        stripped = {key: item for key, item in stripped.items() if key != _CHECK_NOTE}
    if isinstance(stripped, Mapping) and isinstance(stripped.get("source_url"), str):
        return {**stripped, "source_url": normalize_detail_url(stripped["source_url"])}
    return stripped


_CHECK_NOTE = "same_number_check"
"""(fork) ``MediaMetadata.same_number_check``: 「这份是知道文件时长时取的」的记号."""


def comparable_sha256(value: object) -> str:
    """``comparable_payload`` 的内容哈希: 只给去重 / 比对用, 落库的 ``payload_sha256`` 仍是 ``payload_sha256`` (不改口径)."""
    return hashlib.sha256(canonical_bytes(comparable_payload(value))).hexdigest()


def payload_sha256(value: object) -> str:
    """内容哈希; 值是 Mapping 时先去掉顶层 ``_`` 开头的标记键, 同一份快照只因多了个标记不会算出不同的哈希 (第一层、第二层共用此口径)."""
    return hashlib.sha256(canonical_bytes(strip_marks(value))).hexdigest()


def _current_task_id() -> int | None:
    from ..observability import get_task_id  # 延迟导入: observability 依赖更多模块, 避免 db 层导入环

    return get_task_id()


def _append_many(prefix: str, rows: Sequence[dict[str, Any]], *, now: datetime) -> bool:
    """一次打开、一次写入全部 ``rows``. 文件写不进抛 ``ArchiveWriteError``; 序列化出错只记 error 并返回假."""
    directory = _archive_dir
    if directory is None or not rows:
        return False
    first = rows[0]
    try:
        data = b"".join(
            _safe_encode(json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str) + "\n") for row in rows
        )
        with _lock:
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / f"{prefix}-{now:%Y%m}.jsonl").open("ab") as handle:
                handle.write(data)
    except Exception as exc:
        logger.error(
            "archive write failed",
            archive=prefix,
            kind=first.get("kind"),
            subject_id=first.get("subject_id"),
            site=first.get("site"),
            reason=first.get("reason") or first.get("field"),
            rows=len(rows),
            error=str(exc),
        )
        if isinstance(exc, OSError):
            global _blocked, _probed
            _blocked, _probed = True, time.monotonic()
            failures.note(
                "raw_archive",
                "旧值归档写不进: 相关资料暂不覆盖, 新的刮削暂停, 能写了自动继续",
                exc,
                threshold=1,
                hint=failures.AUTO_RETRY,
            )
            raise ArchiveWriteError(exc) from exc
        _unarchivable(exc)
        return False
    _blocked = False
    failures.ok("raw_archive")
    return True


def _append(prefix: str, row: dict[str, Any], *, now: datetime) -> bool:
    return _append_many(prefix, [row], now=now)


def _snapshot_row(
    *,
    kind: str,
    subject_id: int | None,
    subject: str | None,
    site: str,
    reason: str,
    payload: object,
    task_id: int | None,
    extra: Mapping[str, Any] | None,
    now: datetime,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "archived_at": now.isoformat(),
        "kind": kind,
        "subject_id": subject_id,
        "subject": subject,
        "site": site,
        "reason": reason,
        "task_id": task_id if task_id is not None else _current_task_id(),
        "payload": payload,
        "payload_sha256": payload_sha256(payload),
    }
    if extra:
        row["extra"] = dict(extra)
    return row


def archive_snapshot(
    *,
    kind: str,
    subject_id: int | None,
    subject: str | None,
    site: str,
    reason: str,
    payload: object,
    task_id: int | None = None,
    extra: Mapping[str, Any] | None = None,
) -> bool:
    """追加一份被覆盖 / 移除的快照. ``kind``: ``metadata`` / ``actor``; ``subject`` 是番号或演员名;
    ``extra`` 是补充说明 (如合并时被丢弃快照来自哪个来源条目)."""
    try:
        now = datetime.now(UTC)
        row = _snapshot_row(
            kind=kind,
            subject_id=subject_id,
            subject=subject,
            site=site,
            reason=reason,
            payload=payload,
            task_id=task_id,
            extra=extra,
            now=now,
        )
        return _append("raw-snapshots", row, now=now)
    except ArchiveWriteError:
        raise
    except Exception as exc:  # 哈希 / 序列化出错不能让刮削写入失败 (重试也一样)
        _unarchivable(exc)
        logger.error(
            "archive snapshot failed",
            kind=kind,
            subject_id=subject_id,
            site=site,
            reason=reason,
            error=str(exc),
            exc_info=True,
        )
        return False


def archive_rows(rows: Sequence[dict[str, Any]]) -> bool:
    """(fork) 删除前的整批备份追加进 ``raw-snapshots-YYYYMM.jsonl``; 写不成返回假 (调用方据此不删)."""
    try:
        return _append_many("raw-snapshots", rows, now=datetime.now(UTC)) if rows else True
    except ArchiveWriteError:
        return False


_STALE_MARK = "_stale"
"""同 ``amane.aggregate.stale.STALE_MARK`` (不在此 import, 免得 db 层引入 aggregate 包); 测试守着两者一致."""
_IDENTITY_MARK = "_identity"
"""同 ``amane.aggregate.stale.IDENTITY_MARK``: 身份核对给被排除 / 搁置的站快照打的标记, 快照本身保留在 raw 里."""


def _same_content(new: Any, old: Any) -> bool:
    """新旧快照内容相同: 只差顶层 ``_`` 开头的标记键 (``_stale``: 沿用旧快照、每次任务都刷新 ``at``; ``_identity``: 身份核对标记 ...)
    不算改动, 旧内容仍在 ``raw`` 里, 不必归档 (否则每次重刮都把同一份内容再归档一遍). ``source_url`` 比较时用规范化后的值
    (只差跟踪参数的不算改动, 见 ``comparable_payload``)."""
    if new == old:
        return True
    return isinstance(new, Mapping) and isinstance(old, Mapping) and comparable_payload(new) == comparable_payload(old)


def archive_raw_changes(
    *,
    kind: str,
    subject_id: int | None,
    subject: str | None,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
    drop_sites: Collection[str] = (),
    reason: str | None = None,
) -> int:
    """比较写入前后的 ``raw`` (键是站名或 ``site:lang``), 把旧的、被覆盖或被移除的快照归档, 返回归档条数.

    旧内容和新内容相同不写. 原因: 指定 ``reason`` 时全用它; 否则站在 ``drop_sites`` 里是 ``dropped_mismatch``,
    新内容里没有这个键是 ``replaced_whole``, 内容不同是 ``overwritten``.
    所有站的快照一次打开、一次写入 (调用方常在数据库写锁里). 文件写不进抛 ``ArchiveWriteError``; ``raw`` 不是 dict 之类的
    内容问题只记 error, 返回 0, 不能让删除影片 / upsert 永远失败.
    """
    try:
        if not old or _archive_dir is None:
            return 0
        after = new or {}
        dropped = set(drop_sites)
        now = datetime.now(UTC)
        rows: list[dict[str, Any]] = []
        for key, payload in old.items():
            if key in after and _same_content(after[key], payload):
                continue
            if reason is not None:
                why = reason
            elif key.split(":", 1)[0] in dropped:
                why = REASON_DROPPED_MISMATCH
            elif key not in after:
                why = REASON_REPLACED_WHOLE
            else:
                why = REASON_OVERWRITTEN
            rows.append(
                _snapshot_row(
                    kind=kind,
                    subject_id=subject_id,
                    subject=subject,
                    site=key,
                    reason=why,
                    payload=payload,
                    task_id=None,
                    extra=None,
                    now=now,
                )
            )
        return len(rows) if rows and _append_many("raw-snapshots", rows, now=now) else 0
    except ArchiveWriteError:
        raise
    except Exception as exc:
        _unarchivable(exc)
        logger.error("archive raw changes failed", kind=kind, subject_id=subject_id, error=str(exc), exc_info=True)
        return 0


def _field_change_row(
    *,
    kind: str,
    subject_id: int | None,
    subject: str | None,
    field: str,
    before: object,
    after: object,
    source: str,
    task_id: int | None,
    now: datetime,
) -> dict[str, Any] | None:
    if canonical_json(before) == canonical_json(after):
        return None
    row = {
        "changed_at": now.isoformat(),
        "kind": kind,
        "subject_id": subject_id,
        "subject": subject,
        "field": field,
        "before": before,
        "after": after,
        "source": source,
        "task_id": task_id if task_id is not None else _current_task_id(),
    }
    if source == "manual":  # (fork) 手改另记是谁改的; 旧行没有这一项
        row["operator"] = operator_context.or_current(source)
    return row


def record_field_change(
    *,
    kind: str,
    subject_id: int | None,
    subject: str | None,
    field: str,
    before: object,
    after: object,
    source: str,
    task_id: int | None = None,
) -> bool:
    """追加一次字段改动的改前改后; 值没变不写. ``source`` 是任务类型或 ``manual``; ``subject`` 是番号 / 名字."""
    return (
        record_field_changes(
            kind=kind,
            field=field,
            source=source,
            items=[(subject_id, subject, before, after)],
            task_id=task_id,
        )
        > 0
    )


def record_field_changes(
    *,
    kind: str,
    field: str,
    source: str,
    items: Sequence[tuple[int | None, str | None, object, object]],
    task_id: int | None = None,
) -> int:
    """同一字段的一批改前改后, 一次打开文件写完 (调用方常在写锁里, 不为每条单独开关文件).

    ``items`` 是 ``(subject_id, subject, before, after)``; 值没变的不写. 返回写入条数; 文件写不进抛 ``ArchiveWriteError``.
    """
    if _archive_dir is None or not items:
        return 0
    try:
        now = datetime.now(UTC)
        rows = [
            row
            for subject_id, subject, before, after in items
            if (
                row := _field_change_row(
                    kind=kind,
                    subject_id=subject_id,
                    subject=subject,
                    field=field,
                    before=before,
                    after=after,
                    source=source,
                    task_id=task_id,
                    now=now,
                )
            )
            is not None
        ]
    except Exception as exc:
        _unarchivable(exc)
        logger.error(
            "archive field change failed", kind=kind, field=field, source=source, error=str(exc), exc_info=True
        )
        return 0
    return len(rows) if _append_many("field-changes", rows, now=now) else 0


def read_field_changes(kind: str, subject_id: int, limit: int) -> list[dict[str, Any]]:
    """(fork) 某个对象的改前改后记录, 新的在前, 最多 ``limit`` 条. 读按月的文件, 从最新的月份往回; 读不了的行跳过."""
    directory = _archive_dir
    if directory is None:
        return []
    needle = f'"subject_id":{subject_id},'.encode()
    found: list[dict[str, Any]] = []
    for path in sorted(directory.glob("field-changes-*.jsonl"), reverse=True):
        rows: list[dict[str, Any]] = []
        with path.open("rb") as handle:
            for line in handle:
                if needle not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("kind") == kind and row.get("subject_id") == subject_id:
                    rows.append(row)
        found.extend(reversed(rows))
        if len(found) >= limit:
            break
    return found[:limit]


def read_field_changes_of(kind: str, field: str) -> Iterator[dict[str, Any]]:
    """(fork) 某类对象某个字段的全部改前改后记录 (各来源), 旧的在前; 读不了的行跳过."""
    directory = _archive_dir
    if directory is None:
        return
    needle = f'"field":"{field}"'.encode()
    for path in sorted(directory.glob("field-changes-*.jsonl")):
        with path.open("rb") as handle:
            for line in handle:
                if needle not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("kind") == kind and row.get("field") == field:
                    yield row
