"""视频同目录关联外挂字幕的发现与语言判定 (中字的依据).

三层口径 (`docs/dev/data-model.md`): 关联字幕文件的存在是第一层事实 (`MediaFile.has_external_subtitle`),
正文判定是第二层 (`chinese_subtitle` 与 `subtitle_judgement`), 生效值是 ``MediaFile.has_subtitle``.
本模块只产出判定记录, 不碰数据库; 读取只读前 ``SUBTITLE_READ_LIMIT_BYTES`` 字节, 不改文件.

判定记录的沿用: 字幕文件集合与每个文件的 (路径, size, mtime_ns) 都没变, ``rule_version`` 相同,
库开关一致时沿用旧记录, 不重读 (代码版本不是缓存键).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import failures
from ..build_info import code_version
from ..parsing.file_info import SUBTITLE_MATCH_VERSION, SubtitleIndex
from ..parsing.subtitle_language import (
    SUBTITLE_READ_LIMIT_BYTES,
    SUBTITLE_RULE_VERSION,
    SubtitleJudgement,
    SubtitleVerdict,
    judge_subtitle_bytes,
)
from ..utils.threads import in_thread

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence


class SubtitleOutcome:
    """判定记录的汇总结论 (``subtitle_judgement["outcome"]``)."""

    CHINESE = "chinese"
    JAPANESE = "japanese"
    OTHER = "other"
    UNREADABLE = "unreadable"  # 有字幕文件但全部读不出
    NONE = "none"  # 没有关联字幕文件
    DISABLED = "disabled"  # 库关闭了字幕发现


@dataclass(frozen=True, slots=True)
class SubtitleFile:
    """一份关联字幕及其缓存键 (``mtime_ns`` 与 ``size`` 来自 stat)."""

    path: Path
    size: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class SubtitleJudgementResult:
    """一次判定的结果: ``record`` 原样存进 ``MediaFile.subtitle_judgement``."""

    chinese: bool
    record: dict[str, Any]
    #: 沿用了旧记录, 没有读文件.
    reused: bool = False
    unreadable: tuple[tuple[Path, str], ...] = ()


def _extension_set(subtitle_extensions: Collection[str]) -> set[str]:
    return {f".{ext.lower().lstrip('.')}" for ext in subtitle_extensions}


def stat_subtitle(path: Path) -> SubtitleFile | None:
    """文件已不在返回 ``None``; (fork) 别的读取错误抛 ``OSError``: 读不到不等于没有字幕."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return SubtitleFile(path, info.st_size, info.st_mtime_ns)


@in_thread
def list_companion_subtitles(video_path: Path, subtitle_extensions: Sequence[str]) -> list[SubtitleFile]:
    """视频同目录 (不递归) 的关联字幕, 按文件名排序; 口径见 `parsing/file_info.py::SubtitleIndex`.

    空扩展名列表关闭发现. (fork) 目录读不到 (掉线 / 无权限 / 不在了) 抛 ``OSError``, 调用方保留库里原来的结论,
    不能当成没有字幕. 库扫描已经建好索引, 走扫描的调用方直接用命中里的字幕, 不调本函数.
    """
    extensions = _extension_set(subtitle_extensions)
    if not extensions:
        return []
    with os.scandir(video_path.parent) as entries:
        names = [entry.name for entry in entries if entry.is_file()]
    index = SubtitleIndex(names, extensions)
    matched = sorted(index.find(video_path), key=str.casefold)
    if skipped := index.unclaimed_prefixed(video_path):  # (fork)
        failures.note(
            f"prefixed_subtitle:{video_path}",
            "字幕名带厂商数字前缀, 同一文件夹里有几部片, 没有认给哪一部",
            f"{video_path.parent}: {', '.join(skipped)}",
            threshold=1,
            hint="确认是哪部的, 把字幕改成和视频同名",
        )
    found = (stat_subtitle(video_path.parent / name) for name in matched)
    return [item for item in found if item is not None]


def judge_subtitle_file(path: Path) -> SubtitleJudgement:
    """只读前 ``SUBTITLE_READ_LIMIT_BYTES`` 字节判定语言; 读取失败按读不出, 不抛异常, 不改文件."""
    try:
        with path.open("rb") as handle:
            data = handle.read(SUBTITLE_READ_LIMIT_BYTES + 1)
    except OSError as exc:
        return SubtitleJudgement(
            SubtitleVerdict.UNREADABLE, reason=f"读取失败: {exc.__class__.__name__}: {exc}", read_error=True
        )
    truncated = len(data) > SUBTITLE_READ_LIMIT_BYTES
    return judge_subtitle_bytes(data[:SUBTITLE_READ_LIMIT_BYTES], truncated=truncated)


def _cache_key(files: Sequence[SubtitleFile]) -> list[list[Any]]:
    return [[str(item.path), item.size, item.mtime_ns] for item in files]


def _previous_key(previous: Mapping[str, Any]) -> list[list[Any]]:
    return [[item.get("path"), item.get("size"), item.get("mtime_ns")] for item in previous.get("files", [])]


def is_read_error(item: Mapping[str, Any]) -> bool:
    """判定记录里的一份字幕是「读文件时偶发出错」(``OSError``), 不是空文件 / 编码不支持 / 二进制这类确定结论."""
    return item.get("read_error") is True


def can_reuse(
    previous: Mapping[str, Any] | None,
    files: Sequence[SubtitleFile],
    *,
    enabled: bool,
    extensions: Collection[str] = (),
) -> bool:
    """旧记录的规则版本、库开关、字幕扩展名与字幕文件集合 (路径 / size / mtime_ns) 都与现在一致.

    扩展名集合要写进记录并参与比较: 否则沿用的记录里扩展名是旧的, 之后「规则是否变过」就判不准.
    旧记录没有这个键时重读一次补上.
    """
    if previous is None or previous.get("rule_version") != SUBTITLE_RULE_VERSION:
        return False
    # (fork) 旧关联规则下记成没有字幕的: 重写一次记录, 记上现在的关联规则版本.
    if not previous.get("files") and previous.get("match_version", 1) != SUBTITLE_MATCH_VERSION:
        return False
    if (previous.get("outcome") == SubtitleOutcome.DISABLED) is enabled:
        return False
    if previous.get("extensions") != sorted(_extension_set(extensions)):
        return False
    # 偶发读失败 (网络盘抖动) 的记录不沿用, 不能缓存成长期结论, 下次扫描重读;
    # 空文件 / 编码不支持 / 二进制是确定结论: 文件内容一变 size 或 mtime 跟着变, 缓存键自然失效, 照常沿用.
    if any(is_read_error(item) for item in previous.get("files", [])):
        return False
    return _previous_key(previous) == _cache_key(files)


def _outcome(judgements: Sequence[SubtitleJudgement]) -> str:
    if not judgements:
        return SubtitleOutcome.NONE
    verdicts = {item.verdict for item in judgements}
    for verdict, outcome in (
        (SubtitleVerdict.CHINESE, SubtitleOutcome.CHINESE),
        (SubtitleVerdict.JAPANESE, SubtitleOutcome.JAPANESE),
        (SubtitleVerdict.OTHER, SubtitleOutcome.OTHER),
    ):
        if verdict in verdicts:
            return outcome
    return SubtitleOutcome.UNREADABLE


def _file_record(item: SubtitleFile, judgement: SubtitleJudgement) -> dict[str, Any]:
    return {
        "path": str(item.path),
        "size": item.size,
        "mtime_ns": item.mtime_ns,
        "verdict": judgement.verdict.value,
        "encoding": judgement.encoding,
        "han_ratio": round(judgement.han_ratio, 4),
        "kana_ratio": round(judgement.kana_ratio, 4),
        "zh_only_ratio": round(judgement.zh_only_ratio, 4),
        "zh_line_share": round(judgement.zh_line_share, 4),
        "letters": judgement.letters,
        "reason": judgement.reason,
        "read_error": judgement.read_error,
    }


def _record(outcome: str, files: list[dict[str, Any]], extensions: Collection[str]) -> dict[str, Any]:
    return {
        "judged_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "code_version": code_version(),
        "rule_version": SUBTITLE_RULE_VERSION,
        "match_version": SUBTITLE_MATCH_VERSION,
        "outcome": outcome,
        "chinese": outcome == SubtitleOutcome.CHINESE,
        "extensions": sorted(_extension_set(extensions)),
        "files": files,
    }


@in_thread
def judge_subtitle_files(
    files: Sequence[SubtitleFile],
    *,
    enabled: bool,
    previous: Mapping[str, Any] | None = None,
    extensions: Collection[str] = (),
) -> SubtitleJudgementResult:
    """逐份判定; 能沿用旧记录时不读文件. 读取在工作线程里做, 调用方 ``await``.

    库关闭字幕发现 (``enabled`` 为假) 记 ``disabled``, 没有字幕记 ``none``, 全部读不出记 ``unreadable``,
    三者生效值都是 False. 任一份判为中文即中文. ``extensions`` 是这次用的字幕扩展名, 记进判定记录.
    """
    if previous is not None and can_reuse(previous, files, enabled=enabled, extensions=extensions):
        return SubtitleJudgementResult(bool(previous.get("chinese")), dict(previous), reused=True)
    if not enabled:
        return SubtitleJudgementResult(False, _record(SubtitleOutcome.DISABLED, [], extensions))
    judgements = [judge_subtitle_file(item.path) for item in files]
    outcome = _outcome(judgements)
    record = _record(outcome, [_file_record(item, j) for item, j in zip(files, judgements, strict=True)], extensions)
    unreadable = tuple(
        (item.path, j.reason)
        for item, j in zip(files, judgements, strict=True)
        if j.verdict is SubtitleVerdict.UNREADABLE
    )
    return SubtitleJudgementResult(outcome == SubtitleOutcome.CHINESE, record, unreadable=unreadable)
