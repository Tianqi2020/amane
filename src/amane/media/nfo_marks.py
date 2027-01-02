"""NFO 原地补丁: 只增删 ``<genre>`` / ``<tag>`` 里归某条规则管的文件相关标签 (中文字幕、分辨率、帧率) 与 3D 格式, 其它字节原样保留.

NFO 可能是 MDCx 等别的工具写的 (未转义的 ``&``、CDATA、CRLF、BOM), 因此按文本操作, 不经过 XML 解析再序列化.
"""

import contextlib
import hashlib
import os
import re
import shutil
import stat
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from xml.sax.saxutils import escape, unescape

import structlog
from pydantic import BaseModel, ConfigDict

from ..concurrency import stall  # (fork, Q425)
from ..config import NfoConfig, NfoTagRule
from ..db.models import FacetKind
from ..db.repo_types import FacetRename
from ..enums import NfoTagCategory, NfoTagElement
from ..library import fsops, outputs
from ..library.journal import get_journal
from ..library.rules import DEFAULT_TRAILER_PATTERN, is_skipped_media, is_video_media
from ..parsing import NFO_DEFINITION_LABELS, is_protected_vr_spelling
from ..parsing.nfo_files import NFO_SUFFIX, nfo_backup_path
from ..utils.name_key import match_key
from ..utils.settle import write_in_thread
from ..utils.threads import in_thread, read_in_thread
from .movie_nfo import sync_after_write
from .nfo_backup import NfoLookup, backup_nfo, find_nfo, read_only_refusal

logger = structlog.get_logger()

_UTF8_BOM = b"\xef\xbb\xbf"
_INDENT_STEP = "  "
_ENTITIES = {"&apos;": "'", "&quot;": '"'}
_MASK_RE = re.compile(r"<!\[CDATA\[.*?\]\]>|<!--.*?-->", re.DOTALL)
_ROOT_OPEN_RE = re.compile(r"<([A-Za-z_][\w:.\-]*)")
_FRAME_RATE_VALUE_RE = re.compile(r"\d+fps")


class PatchOutcome(StrEnum):
    CHANGED = "changed"
    UNCHANGED = "unchanged"
    FAILED = "failed"


class TagRule(BaseModel):
    """一类标签的规则: ``owns`` 判定某个元素值是否归它管, ``wanted`` 是应有的值 (None = 一个都不该有).

    ``element`` 是当前设置的写入位置. 归它管的元素, 只有「值等于 ``wanted`` 且所在元素属于 ``element``」的保留,
    其余 (旧值, 或位置不对) 一律删除, 再在 ``element`` 里补缺的 ``wanted``.
    """

    model_config = ConfigDict(frozen=True)

    owns: Callable[[str], bool]
    wanted: str | None
    element: NfoTagElement


class TextPatch(BaseModel):
    outcome: PatchOutcome
    text: str
    reason: str | None = None
    added: list[str] = []
    """新增了元素的标签值 (去重, 按出现顺序)."""
    removed: list[str] = []
    """被删除元素的标签值 (去重, 按出现顺序)."""


def _mask(text: str) -> str:
    """CDATA 与注释换成等长空格, 其中的 ``<genre>`` 之类不参与匹配; 下标与原文一致."""
    return _MASK_RE.sub(lambda m: " " * len(m.group()), text)


def _kinds(tag_elements: NfoTagElement) -> list[str]:
    return {
        NfoTagElement.BOTH: ["genre", "tag"],
        NfoTagElement.GENRE: ["genre"],
        NfoTagElement.TAG: ["tag"],
        NfoTagElement.NONE: [],
    }[tag_elements]


def _element_re(kind: str) -> re.Pattern[str]:
    # 名字后必须是空白或 ">", 否则 <tagline> 会被当成 <tag>; 自闭合 <tag/> 不算.
    return re.compile(rf"<{kind}(?:\s[^>]*?)?(?<!/)>(.*?)</{kind}\s*>", re.DOTALL)


def _value(content: str) -> str:
    """元素内容的取值: 去两侧空白, 还原实体; 未转义的裸 ``&`` (MDCx) 原样保留."""
    return unescape(content.strip(), _ENTITIES)


def _find_elements(text: str, kind: str, accept: Callable[[str], bool]) -> list[re.Match[str]]:
    return [m for m in _element_re(kind).finditer(_mask(text)) if accept(_value(text[m.start(1) : m.end(1)]))]


def _line_start(text: str, pos: int) -> int:
    return text.rfind("\n", 0, pos) + 1


def _line_end(text: str, pos: int) -> int:
    """``pos`` 所在行的换行符起点; 没有换行时为文本末尾."""
    idx = text.find("\n", pos)
    return len(text) if idx < 0 else idx


def _on_own_line(text: str, start: int, end: int) -> bool:
    return not text[_line_start(text, start) : start].strip() and not text[end : _line_end(text, end)].strip()


def _root_close(text: str) -> re.Match[str] | None:
    masked = _mask(text)
    opened = _ROOT_OPEN_RE.search(masked)
    if opened is None:
        return None
    closes = list(re.finditer(rf"</{re.escape(opened.group(1))}\s*>", masked))
    return closes[-1] if closes else None


def _root_indent_after_open(prev_line: str, root_name: str) -> str | None:
    """上一非空行恰是根开始标签时返回应有的子元素缩进."""
    if re.fullmatch(rf"<{re.escape(root_name)}(?:\s[^>]*)?>", prev_line.strip()):
        return prev_line[: len(prev_line) - len(prev_line.lstrip())] + _INDENT_STEP
    return None


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _insert_before_root_close(
    text: str, close: re.Match[str], render: Callable[[str, str], str], inline: str, newline: str
) -> str:
    """在根闭合标签前插入: 闭合标签独占一行时调用 ``render(缩进, 换行符)`` 得到整行 (含结尾换行), 否则就地插入 ``inline``."""
    start, end = close.span()
    if not _on_own_line(text, start, end):
        return text[:start] + inline + text[start:]
    line_start = _line_start(text, start)
    prev_lines = [ln.rstrip("\r") for ln in text[:line_start].split("\n") if ln.strip()]
    if not prev_lines:
        indent = _INDENT_STEP
    else:
        root_name = close.group(0)[2:].rstrip(">").strip()
        indent = _root_indent_after_open(prev_lines[-1], root_name) or _leading_ws(prev_lines[-1])
    return text[:line_start] + render(indent, newline) + text[line_start:]


def _ensure(text: str, kind: str, value: str) -> tuple[str, str | None, bool]:
    """确保存在 ``<kind>value</kind>``; 返回 (新文本, 失败原因, 是否新增)."""
    if _find_elements(text, kind, lambda v: v == value):
        return text, None, False
    newline = "\r\n" if "\r\n" in text else "\n"
    element = f"<{kind}>{escape(value)}</{kind}>"
    same_kind = list(_element_re(kind).finditer(_mask(text)))
    if same_kind:
        last = same_kind[-1]
        end = last.end()
        if _on_own_line(text, last.start(), end):
            indent = text[_line_start(text, last.start()) : last.start()]
            return text[:end] + newline + indent + element + text[end:], None, True
        return text[:end] + element + text[end:], None, True
    close = _root_close(text)
    if close is None:
        return text, "找不到根元素的闭合标签", False
    return (
        _insert_before_root_close(text, close, lambda indent, nl: indent + element + nl, element, newline),
        None,
        True,
    )


def _span_to_delete(text: str, start: int, end: int) -> tuple[int, int]:
    """元素独占一行时连同换行删整行, 否则只删元素文本."""
    if _on_own_line(text, start, end):
        return _line_start(text, start), min(_line_end(text, end) + 1, len(text))
    return start, end


def _remove(text: str, kind: str, accept: Callable[[str], bool]) -> tuple[str, list[str], int | None]:
    """删去值通过 ``accept`` 的 ``kind`` 元素; 返回 (新文本, 被删的值, 最后一处删除在新文本里的位置)."""
    # 先按原文判定是否独占一行, 再从后往前删, 下标不受影响.
    spans: list[tuple[int, int]] = []
    values: list[str] = []
    for m in _find_elements(text, kind, accept):
        values.append(_value(text[m.start(1) : m.end(1)]))
        spans.append(_span_to_delete(text, *m.span()))
    for start, end in reversed(spans):
        text = text[:start] + text[end:]
    return text, values, (spans[0][0] if spans else None)


# ---- <fileinfo><streamdetails><video><format3d> 结构 (Emby 的 3D 标记)

FORMAT3D_NONE = "NONE"
FORMAT3D_PREFIX = "format3d:"
"""增删列表里 format3d 的值带此前缀, 与标签值区分."""


def _section_re(name: str) -> re.Pattern[str]:
    return re.compile(rf"<{name}(?:\s[^>]*?)?(?<!/)>(.*?)</{name}\s*>", re.DOTALL)


def _find_video_section(text: str) -> re.Match[str] | None:
    """第一个位于 fileinfo > streamdetails 里的 ``<video>`` 段."""
    masked = _mask(text)
    for info in _section_re("fileinfo").finditer(masked):
        for details in _section_re("streamdetails").finditer(masked, info.start(1), info.end(1)):
            video = _section_re("video").search(masked, details.start(1), details.end(1))
            if video is not None:
                return video
    return None


def _insert_after(text: str, anchor: int, indent: str, element: str, newline: str) -> str:
    """在 ``anchor`` 之后插入元素: 该行 ``anchor`` 后没有别的内容则另起一行, 否则就地插入."""
    if text[anchor : _line_end(text, anchor)].strip():
        return text[:anchor] + element + text[anchor:]
    return text[:anchor] + newline + indent + element + text[anchor:]


def _insert_into_video(text: str, video: re.Match[str], element: str, newline: str) -> str:
    inner_start, inner_end = video.span(1)
    inner = text[inner_start:inner_end]
    if inner.strip():
        anchor = inner_start + len(inner.rstrip())
        indent = _leading_ws(text[_line_start(text, anchor) : anchor])
        return _insert_after(text, anchor, indent, element, newline)
    if "\n" not in inner:
        return text[:inner_start] + element + text[inner_start:]
    open_line = text[_line_start(text, video.start()) : video.start()]
    return _insert_after(text, inner_start, _leading_ws(open_line) + _INDENT_STEP, element, newline)


def _ensure_format3d(text: str, value: str) -> tuple[str, str | None]:
    """确保 video 段里有 ``<format3d>value</format3d>``; 没有该段时在根闭合标签前插入整段."""
    element = f"<format3d>{escape(value)}</format3d>"
    newline = "\r\n" if "\r\n" in text else "\n"
    video = _find_video_section(text)
    if video is not None:
        return _insert_into_video(text, video, element, newline), None
    if _section_re("fileinfo").search(_mask(text)) is not None:
        return text, "已有 fileinfo 段但缺 streamdetails 或 video, 不改动"
    close = _root_close(text)
    if close is None:
        return text, "找不到根元素的闭合标签"

    def render(indent: str, nl: str) -> str:
        step = _INDENT_STEP
        lines = [
            f"{indent}<fileinfo>",
            f"{indent}{step}<streamdetails>",
            f"{indent}{step * 2}<video>",
            f"{indent}{step * 3}{element}",
            f"{indent}{step * 2}</video>",
            f"{indent}{step}</streamdetails>",
            f"{indent}</fileinfo>",
        ]
        return nl.join(lines) + nl

    inline = f"<fileinfo><streamdetails><video>{element}</video></streamdetails></fileinfo>"
    return _insert_before_root_close(text, close, render, inline, newline), None


def _drop_empty_sections(text: str, pos: int) -> str:
    """删掉 ``pos`` 处因删除而变空的 video / streamdetails / fileinfo 段 (仅剩空白才删), 由内向外."""
    for name in ("video", "streamdetails", "fileinfo"):
        for m in _section_re(name).finditer(_mask(text)):
            if m.start() <= pos <= m.end() and not text[m.start(1) : m.end(1)].strip():
                start, end = _span_to_delete(text, *m.span())
                text = text[:start] + text[end:]
                pos = start
                break
        else:
            break
    return text


def patch_tags(text: str, rules: list[TagRule], *, format3d: str | None = None) -> TextPatch:
    """纯文本变换.

    标签: 各规则先删归它管的 genre / tag (不论当前 ``element``; 值与位置都符合当前设置的保留), 再按 ``element`` 补应有值.
    3D 格式三态: ``format3d`` 为 None 表示未知, 不碰已有的 ``<format3d>``; 为 "NONE" 表示明确没有, 删去所有 ``<format3d>``
    (删后变空的 video / streamdetails / fileinfo 段一并删); 其余为具体格式, 确保 video 段里恰有该值.
    """
    result = text
    removed: list[str] = []
    added: list[str] = []
    for rule in rules:
        for kind in ("genre", "tag"):
            keep_here = kind in _kinds(rule.element)
            result, values, _ = _remove(
                result, kind, lambda v, r=rule, k=keep_here: r.owns(v) and not (k and v == r.wanted)
            )
            removed.extend(values)
    for rule in rules:
        if rule.wanted is None:
            continue
        for kind in _kinds(rule.element):
            result, reason, inserted = _ensure(result, kind, rule.wanted)
            if reason is not None:
                return TextPatch(outcome=PatchOutcome.FAILED, text=text, reason=reason)
            if inserted:
                added.append(rule.wanted)

    if format3d is not None:
        wanted = None if format3d == FORMAT3D_NONE else format3d
        result, old_values, pos = _remove(result, "format3d", lambda v: v != wanted)
        removed.extend(FORMAT3D_PREFIX + v for v in old_values)
        if wanted is None and pos is not None:
            result = _drop_empty_sections(result, pos)
        if wanted is not None and not _find_elements(result, "format3d", lambda v: v == wanted):
            result, reason = _ensure_format3d(result, wanted)
            if reason is not None:
                return TextPatch(outcome=PatchOutcome.FAILED, text=text, reason=reason)
            added.append(FORMAT3D_PREFIX + wanted)

    if result == text:
        return TextPatch(outcome=PatchOutcome.UNCHANGED, text=text)
    return TextPatch(
        outcome=PatchOutcome.CHANGED,
        text=result,
        added=list(dict.fromkeys(added)),
        removed=list(dict.fromkeys(removed)),
    )


def _rule(options: NfoConfig, category: NfoTagCategory, value: str | None, *, present: bool = True) -> TagRule | None:
    """某类标签的规则; 写法为空、或该类的值未知时返回 None (不管理, 补丁不碰它).

    写入位置为 none 但写法非空时仍生成规则: 按写法清掉旧行, 只是不写新的 (``wanted`` 为 None).
    ``value`` 是该类的值, None 表示读不出 (不是「没有」): 此时不删已有同类标签.
    中文字幕没有值, 以 ``present`` 表示有无 (检测结果是确定的), 写法原样写入.
    其余两类只认值落在该类取值域里的标签, 写法前后缀再宽 (如 ``{value}P``) 也不会误删 ``VIP`` 之类的真实类型标签.
    """
    rule = options.tags[category]
    if not rule.template:
        return None
    writes = rule.element is not NfoTagElement.NONE
    if category in (NfoTagCategory.SUBTITLE, NfoTagCategory.DISCARDED):
        template = rule.template
        wanted = template if present and writes else None
        return TagRule(owns=lambda v: v == template, wanted=wanted, element=rule.element)
    if value is None:
        return None
    prefix, _, suffix = rule.template.partition("{value}")
    in_domain = _in_domain(category)
    return TagRule(
        owns=lambda v: v.startswith(prefix) and v.endswith(suffix) and in_domain(v[len(prefix) : len(v) - len(suffix)]),
        wanted=rule.text(value) if writes else None,
        element=rule.element,
    )


def _in_domain(category: NfoTagCategory) -> Callable[[str], bool]:
    """该类 ``{value}`` 可能取到的值: 分辨率为 ``nfo_definition_label`` 的全部输出, 帧率为 ``数字fps``."""
    if category is NfoTagCategory.DEFINITION:
        return NFO_DEFINITION_LABELS.__contains__
    return lambda v: _FRAME_RATE_VALUE_RE.fullmatch(v) is not None


def build_rules(
    options: NfoConfig, *, has_subtitle: bool, definition_label: str | None, frame_rate_label: str | None
) -> list[TagRule]:
    """文件相关的三类标签 (中文字幕、分辨率、帧率) 的规则; 写法为空的不生成. 影片类型、片商、发行商不在补丁范围."""
    candidates = [
        _rule(options, NfoTagCategory.SUBTITLE, None, present=has_subtitle),
        _rule(options, NfoTagCategory.DEFINITION, definition_label),
        _rule(options, NfoTagCategory.FRAME_RATE, frame_rate_label),
    ]
    return [rule for rule in candidates if rule is not None]


class FileMarksNfoOutcome(StrEnum):
    CHANGED = "changed"
    UNCHANGED = "unchanged"
    NO_NFO = "no_nfo"
    AMBIGUOUS = "ambiguous"
    SKIPPED_LINK = "skipped_link"
    FAILED = "failed"


class FileMarksNfoResult(BaseModel):
    outcome: FileMarksNfoOutcome
    path: Path | None = None
    reason: str | None = None
    added: list[str] = []
    removed: list[str] = []


def _failed(path: Path | None, reason: str) -> FileMarksNfoResult:
    return FileMarksNfoResult(outcome=FileMarksNfoOutcome.FAILED, path=path, reason=reason)


@stall.watching
def _locate_nfo(video_path: Path, nfo_path: Path | None, trailer_pattern: str | None) -> Path | NfoLookup:
    """已绑定条目优先用整理模板算出的 NFO 路径; 该文件不存在 (或未绑定) 时按视频旁的口径找, 兼容 MDCx 时代的命名.

    视频旁口径: 同名 ``{视频名}.nfo`` 优先, 否则取目录里唯一的 ``.nfo``; 目录里还有别的视频 (预告片不算) 时只认同名文件.
    平铺目录里 ``A.mp4`` 与 ``B.mp4`` 共用目录, 唯一的 ``A.nfo`` 不能当作 ``B`` 的 NFO.
    """
    if nfo_path is not None and nfo_path.is_file():
        return nfo_path
    found = find_nfo(video_path)
    if (
        isinstance(found, Path)
        and found != video_path.with_suffix(NFO_SUFFIX)
        and _has_other_video(video_path, trailer_pattern)
    ):
        return NfoLookup.AMBIGUOUS
    return found


@read_in_thread
def nfo_exists(video_path: Path, *, nfo_path: Path | None = None, trailer_pattern: str | None = None) -> bool:
    """更新文件标记会不会找到这个视频的 NFO (定位口径同 ``patch_nfo_file_marks``); 只读, 不写盘."""
    return isinstance(_locate_nfo(video_path, nfo_path, trailer_pattern), Path)


def _has_other_video(video_path: Path, trailer_pattern: str | None) -> bool:
    """目录里是否还有别的影片视频; 命中库预告片规则的文件是预告片, 不算."""
    try:
        return any(
            p != video_path and p.is_file() and is_video_media(p) and not is_skipped_media(p, trailer_pattern)
            for p in video_path.parent.iterdir()
        )
    except OSError:
        return False


def _discard_tmp(tmp: Path) -> None:
    """尽力删临时文件: 先去只读位 (原文件只读时 ``copymode`` 会带过来), 删不掉只记日志, 不影响调用方的错误."""
    with contextlib.suppress(OSError):
        tmp.chmod(stat.S_IWRITE | stat.S_IREAD)
    try:
        tmp.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("nfo temp file cleanup failed", path=str(tmp), error=str(exc))


def _write_atomic(nfo: Path, data: bytes, *, backup: bool, library_root: Path | None = None) -> bool:
    """写入 NFO (见 ``_write_nfo_bytes``), 成功后把弃置片文件夹里的 ``movie.nfo`` 副本同步到新内容 (没有副本时什么也不做)."""
    if (refusal := read_only_refusal(nfo)) is not None:  # (fork, Q607)
        raise PermissionError(refusal)
    backed_up = _write_nfo_bytes(nfo, data, backup=backup, library_root=library_root)
    sync_after_write(nfo, library_root=library_root)
    return backed_up


@stall.watching
def _write_nfo_bytes(nfo: Path, data: bytes, *, backup: bool, library_root: Path | None = None) -> bool:
    """先写同目录临时文件, 再改名顶替原文件; 失败时先还原已做过的备份, 再尽力删临时文件, 抛出原始错误. 返回是否做了备份.

    测试模式开启时不走临时文件 (库内不留可能被误判的残留): 按「保全原 NFO + 创建新 NFO」记账 (``fsops.create``),
    撤回即恢复原件.
    """
    if get_journal().active:
        return _write_journaled(nfo, data, backup=backup, library_root=library_root)
    tmp = nfo.with_name(f"{nfo.name}.{uuid.uuid4().hex[:8]}.tmp")
    moved_to: Path | None = None
    existed = False
    try:
        tmp.write_bytes(data)
        with contextlib.suppress(OSError):
            shutil.copymode(nfo, tmp)
        # 临时文件必须可写可删: 原文件只读本就应在顶替时失败, 但不能因此残留.
        with contextlib.suppress(OSError):
            tmp.chmod(stat.S_IWRITE | stat.S_IREAD)
        if backup:
            moved_to = backup_nfo.sync(nfo, library_root=library_root, is_amane_output=outputs.is_own_file).moved_to
        existed = os.path.lexists(nfo)
        tmp.replace(nfo)
    except OSError as exc:
        try:
            if moved_to is not None:
                try:
                    # 经 fsops: 备份当初是 fsops.move 改名的, 还原也要在成果清单里留下一行 (含额外备份: 写入失败也要挪回).
                    fsops.move(moved_to, nfo, library_root=library_root, mover=fsops.rename)
                except OSError as restore_exc:
                    raise OSError(f"{exc}; 还原备份也失败: {restore_exc}") from exc
        finally:
            _discard_tmp(tmp)
        raise
    # 不经 fsops 的原地顶替: 成功之后补记成果清单 (测试模式开着时走 _write_journaled, 由 fsops.create 记).
    outputs.record_write(
        nfo,
        kind=outputs.OutputKind.NFO,
        library_root=library_root,
        existed=existed,
        content_sha256=hashlib.sha256(data).hexdigest(),  # (fork, Q554)
    )
    return moved_to is not None and moved_to == nfo_backup_path(nfo)


def _write_journaled(nfo: Path, data: bytes, *, backup: bool, library_root: Path | None) -> bool:
    moved_to: Path | None = None
    try:
        if backup:
            moved_to = backup_nfo.sync(nfo, library_root=library_root, is_amane_output=outputs.is_own_file).moved_to
        fsops.create(nfo, lambda: nfo.write_bytes(data), library_root=library_root)
    except OSError as exc:
        if moved_to is not None:
            try:
                fsops.move(moved_to, nfo, library_root=library_root, mover=fsops.rename)
            except OSError as restore_exc:
                raise OSError(f"{exc}; 还原备份也失败: {restore_exc}") from exc
        raise
    return moved_to is not None and moved_to == nfo_backup_path(nfo)


@stall.watching  # (fork, Q425)
def _patch_nfo(
    video_path: Path,
    patch_text: Callable[[str], TextPatch],
    *,
    options: NfoConfig,
    nfo_path: Path | None,
    trailer_pattern: str | None,
    library_root: Path | None,
) -> FileMarksNfoResult:
    """定位视频旁的 NFO, 按 ``patch_text`` 打补丁并原子写回; 无变化不写盘. 不改数据库."""
    found = _locate_nfo(video_path, nfo_path, trailer_pattern)
    if found is NfoLookup.NONE:
        return FileMarksNfoResult(outcome=FileMarksNfoOutcome.NO_NFO)
    if found is NfoLookup.UNREADABLE:  # (fork)
        return _failed(video_path, "视频所在目录读不出, 不知道有没有 NFO")
    if found is NfoLookup.AMBIGUOUS:
        return FileMarksNfoResult(outcome=FileMarksNfoOutcome.AMBIGUOUS)
    nfo = found
    try:
        raw = nfo.read_bytes()
    except OSError as exc:
        return _failed(nfo, f"读取 NFO 失败: {exc}")
    bom = raw.startswith(_UTF8_BOM)
    try:
        text = (raw[len(_UTF8_BOM) :] if bom else raw).decode("utf-8")
    except UnicodeDecodeError:
        return _failed(nfo, "NFO 不是 UTF-8 编码")

    patch = patch_text(text)
    if patch.outcome is PatchOutcome.FAILED:
        return _failed(nfo, patch.reason or "补丁失败")
    if patch.outcome is PatchOutcome.UNCHANGED:
        return FileMarksNfoResult(outcome=FileMarksNfoOutcome.UNCHANGED, path=nfo)

    data = (_UTF8_BOM if bom else b"") + patch.text.encode("utf-8")
    try:
        _write_atomic(nfo, data, backup=options.backup_existing, library_root=library_root)
    except OSError as exc:
        logger.warning("nfo file marks patch failed", path=str(nfo), error=str(exc))
        return _failed(nfo, f"写入 NFO 失败: {exc}")
    logger.info("nfo file marks patched", path=str(nfo), added=patch.added, removed=patch.removed)
    return FileMarksNfoResult(outcome=FileMarksNfoOutcome.CHANGED, path=nfo, added=patch.added, removed=patch.removed)


@write_in_thread
def patch_nfo_file_marks(
    video_path: Path,
    *,
    has_subtitle: bool,
    definition_label: str | None,
    frame_rate_label: str | None,
    format3d: str | None,
    options: NfoConfig,
    nfo_path: Path | None = None,
    trailer_pattern: str | None = DEFAULT_TRAILER_PATTERN,
    library_root: Path | None = None,
) -> FileMarksNfoResult:
    """按视频是否有字幕、分辨率显示档位、帧率显示值与 3D 格式, 校正视频旁 NFO.

    分辨率 / 帧率为 None 表示读不出、``format3d`` 为 None 表示未知, 这几类不碰已有标签; ``format3d`` 为 "NONE" 才删.
    ``nfo_path`` 是整理模板算出的 NFO 路径 (已绑定条目), 存在则用它, 不存在则退回视频旁的口径找; 缺省直接按视频旁的口径找.
    ``trailer_pattern`` 是库的预告片规则 (文件名正则, 空表示关闭), 命中的视频不算「别的视频」.
    不改数据库. 无变化不写盘. 开启 ``backup_existing`` 时先按「只备份一次」保留原件为 ``.nfo.bak``;
    写入先落临时文件再改名顶替, 失败不会截断原文件.
    """
    rules = build_rules(
        options, has_subtitle=has_subtitle, definition_label=definition_label, frame_rate_label=frame_rate_label
    )
    return _patch_nfo(
        video_path,
        lambda text: patch_tags(text, rules, format3d=format3d),
        options=options,
        nfo_path=nfo_path,
        trailer_pattern=trailer_pattern,
        library_root=library_root,
    )


@write_in_thread
def patch_nfo_discard_mark(
    video_path: Path,
    *,
    discarded: bool,
    options: NfoConfig,
    trailer_pattern: str | None = DEFAULT_TRAILER_PATTERN,
    library_root: Path | None = None,
) -> FileMarksNfoResult:
    """在视频旁的 NFO 里加上 (``discarded``) 或去掉「弃置」标签, 写法随 ``nfo.tags``; 其它字节不变.

    ``video_path`` 可以已不在磁盘上: NFO 只按视频的名字与所在目录定位. 写法为空或写入位置为 none 时只会去掉旧标签.
    """
    rule = _rule(options, NfoTagCategory.DISCARDED, None, present=discarded)
    return _patch_nfo(
        video_path,
        lambda text: patch_tags(text, [] if rule is None else [rule]),
        options=options,
        nfo_path=None,
        trailer_pattern=trailer_pattern,
        library_root=library_root,
    )


def _load_nfo(nfo: Path) -> tuple[bool, str] | str:
    """读出 NFO 文本; 返回 (是否带 UTF-8 BOM, 去掉 BOM 的文本), 失败返回原因."""
    try:
        raw = nfo.read_bytes()
    except OSError as exc:
        return f"读取 NFO 失败: {exc}"
    bom = raw.startswith(_UTF8_BOM)
    try:
        return bom, (raw[len(_UTF8_BOM) :] if bom else raw).decode("utf-8")
    except UnicodeDecodeError:
        return "NFO 不是 UTF-8 编码"


def _store_nfo(nfo: Path, text: str, *, bom: bool, options: NfoConfig, library_root: Path | None) -> str | None:
    """按原有 BOM 写回 NFO (备份策略见 ``_write_atomic``); 失败返回原因."""
    data = (_UTF8_BOM if bom else b"") + text.encode("utf-8")
    try:
        _write_atomic(nfo, data, backup=options.backup_existing, library_root=library_root)
    except OSError as exc:
        logger.warning("nfo patch write failed", path=str(nfo), error=str(exc))
        return f"写入 NFO 失败: {exc}"
    return None


# ---- <rating>


class NfoRatingOutcome(StrEnum):
    CHANGED = "changed"
    UNCHANGED = "unchanged"
    NO_NFO = "no_nfo"
    AMBIGUOUS = "ambiguous"
    SKIPPED_LINK = "skipped_link"
    SKIPPED_UNBOUND = "skipped_unbound"
    SKIPPED_NO_RATING = "skipped_no_rating"
    FAILED = "failed"


class NfoRatingResult(BaseModel):
    outcome: NfoRatingOutcome
    path: Path | None = None
    reason: str | None = None
    old: str | None = None
    """补丁前 ``<rating>`` 的文本, 原文件没有该元素时为空."""
    new: str | None = None
    """补丁后 ``<rating>`` 的文本."""


class _RatingPatch(BaseModel):
    outcome: PatchOutcome
    text: str
    reason: str | None = None
    old: str | None = None


def format_rating(rating: float) -> str:
    """与 ``nfo.write_nfo`` 同写法: 十分制, 两位小数."""
    return f"{rating:.2f}"


def _top_level_ratings(text: str) -> list[re.Match[str]]:
    """根元素下直接的 ``<rating>``; Kodi 的 ``<ratings>`` 段里嵌套的同名元素不算."""
    masked = _mask(text)
    nested = [m.span() for m in _section_re("ratings").finditer(masked)]
    return [
        m for m in _element_re("rating").finditer(masked) if not any(start <= m.start() < end for start, end in nested)
    ]


def _same_rating(existing: str, wanted: str) -> bool:
    """数值相同即视为相同 (``8.5`` 与 ``8.50``); 现有值不是数字时视为不同."""
    try:
        return float(existing) == float(wanted)
    except ValueError:
        return False


def _insert_rating(text: str, element: str, newline: str) -> tuple[str, str | None]:
    """插入新的 ``<rating>``: 最后一个 ``</actor>`` 之后, 其次第一个 ``<runtime>`` 之前, 最后根闭合标签之前."""
    masked = _mask(text)
    actors = list(_element_re("actor").finditer(masked))
    if actors:
        last = actors[-1]
        end = last.end()
        if _on_own_line(text, last.start(), end):
            indent = text[_line_start(text, last.start()) : last.start()]
            return text[:end] + newline + indent + element + text[end:], None
        return text[:end] + element + text[end:], None
    runtime = _element_re("runtime").search(masked)
    if runtime is not None:
        start, end = runtime.span()
        if _on_own_line(text, start, end):
            line = _line_start(text, start)
            return text[:line] + text[line:start] + element + newline + text[line:], None
        return text[:start] + element + text[start:], None
    close = _root_close(text)
    if close is None:
        return text, "找不到根元素的闭合标签"
    return _insert_before_root_close(text, close, lambda indent, nl: indent + element + nl, element, newline), None


def patch_rating(text: str, rating: float) -> _RatingPatch:
    """纯文本变换: 把根下第一个 ``<rating>`` 的内容换成 ``rating`` (保留属性), 没有则插入; 数值相同不改.

    根元素缺失或没有闭合标签的 NFO (截断或并非 XML) 报失败, 不改动.
    """
    if _root_close(text) is None:
        return _RatingPatch(outcome=PatchOutcome.FAILED, text=text, reason="NFO 缺少完整的根元素, 疑似损坏")
    wanted = format_rating(rating)
    existing = _top_level_ratings(text)
    if existing:
        first = existing[0]
        old = _value(text[first.start(1) : first.end(1)])
        if _same_rating(old, wanted):
            return _RatingPatch(outcome=PatchOutcome.UNCHANGED, text=text, old=old)
        patched = text[: first.start(1)] + wanted + text[first.end(1) :]
        return _RatingPatch(outcome=PatchOutcome.CHANGED, text=patched, old=old)
    newline = "\r\n" if "\r\n" in text else "\n"
    patched, reason = _insert_rating(text, f"<rating>{wanted}</rating>", newline)
    if reason is not None:
        return _RatingPatch(outcome=PatchOutcome.FAILED, text=text, reason=reason)
    return _RatingPatch(outcome=PatchOutcome.CHANGED, text=patched)


@write_in_thread
def patch_nfo_rating(
    video_path: Path,
    *,
    rating: float,
    options: NfoConfig,
    nfo_path: Path | None = None,
    trailer_pattern: str | None = DEFAULT_TRAILER_PATTERN,
    library_root: Path | None = None,
) -> NfoRatingResult:
    """把视频旁 NFO 的 ``<rating>`` 校正为 ``rating`` (十分制, 两位小数), 其余字节不变.

    NFO 的定位、备份与写入方式同 ``patch_nfo_file_marks``; 无变化不写盘. 不改数据库.
    """
    found = _locate_nfo(video_path, nfo_path, trailer_pattern)
    if found is NfoLookup.NONE:
        return NfoRatingResult(outcome=NfoRatingOutcome.NO_NFO)
    if found is NfoLookup.UNREADABLE:  # (fork)
        return NfoRatingResult(outcome=NfoRatingOutcome.FAILED, reason="视频所在目录读不出, 不知道有没有 NFO")
    if found is NfoLookup.AMBIGUOUS:
        return NfoRatingResult(outcome=NfoRatingOutcome.AMBIGUOUS)
    nfo = found
    loaded = _load_nfo(nfo)
    if isinstance(loaded, str):
        return NfoRatingResult(outcome=NfoRatingOutcome.FAILED, path=nfo, reason=loaded)
    bom, text = loaded

    patch = patch_rating(text, rating)
    if patch.outcome is PatchOutcome.FAILED:
        return NfoRatingResult(outcome=NfoRatingOutcome.FAILED, path=nfo, reason=patch.reason or "补丁失败")
    wanted = format_rating(rating)
    if patch.outcome is PatchOutcome.UNCHANGED:
        return NfoRatingResult(outcome=NfoRatingOutcome.UNCHANGED, path=nfo, old=patch.old, new=wanted)

    error = _store_nfo(nfo, patch.text, bom=bom, options=options, library_root=library_root)
    if error is not None:
        return NfoRatingResult(outcome=NfoRatingOutcome.FAILED, path=nfo, reason=error)
    logger.info("nfo rating patched", path=str(nfo), old=patch.old, new=wanted)
    return NfoRatingResult(outcome=NfoRatingOutcome.CHANGED, path=nfo, old=patch.old, new=wanted)


# ---- 分类改名: 片商 / 发行商 / 系列 / 演员 / 影片类型标签 的名字原地替换


@dataclass(frozen=True, slots=True)
class _NameSlot:
    """NFO 里一处存放分类名的文本."""

    group: str
    """去重范围: 同一种元素 (如 ``tag`` 与 ``genre`` 各自成组) 内同值只留第一个."""
    element: tuple[int, int]
    """整个元素的区间, 去重时整个删掉 (演员是整个 ``<actor>`` 块)."""
    text: tuple[int, int]
    """被替换的文本区间 (含两侧空白)."""
    value: str
    prefix: str = ""
    suffix: str = ""
    """标签写法的前后缀: 只有 ``prefix + 名字 + suffix`` 整体才是这处文本."""

    @property
    def name(self) -> str:
        return self.value[len(self.prefix) : len(self.value) - len(self.suffix)]


def _simple_slots(
    text: str, element: str, *, group: str | None = None, prefix: str = "", suffix: str = ""
) -> list[_NameSlot]:
    slots: list[_NameSlot] = []
    for m in _element_re(element).finditer(_mask(text)):
        value = _value(text[m.start(1) : m.end(1)])
        if value.startswith(prefix) and value.endswith(suffix) and len(value) >= len(prefix) + len(suffix):
            slots.append(_NameSlot(group or element, m.span(), m.span(1), value, prefix, suffix))
    return slots


def _nested_name_slots(text: str, element: str) -> list[_NameSlot]:
    """``<element>`` 块里 ``<name>`` 的文本; ``<set>`` 另认没有子元素的旧写法 ``<set>名字</set>``."""
    masked = _mask(text)
    slots: list[_NameSlot] = []
    for block in _element_re(element).finditer(masked):
        inner_start, inner_end = block.span(1)
        name = _element_re("name").search(masked, inner_start, inner_end)
        if name is not None:
            slots.append(
                _NameSlot(element, block.span(), name.span(1), _value(text[name.start(1) : name.end(1)])),
            )
        elif element == "set" and "<" not in masked[inner_start:inner_end]:
            slots.append(_NameSlot(element, block.span(), block.span(1), _value(text[inner_start:inner_end])))
    return slots


def _tag_slots(text: str, rule: NfoTagRule | None) -> list[_NameSlot]:
    """标签写法 (片商 / 发行商 / 影片类型): 写法为空或不含值占位符时没有这类标签."""
    if rule is None or not rule.template or "{value}" not in rule.template:
        return []
    prefix, _, suffix = rule.template.partition("{value}")
    return [slot for kind in ("genre", "tag") for slot in _simple_slots(text, kind, prefix=prefix, suffix=suffix)]


def _slots_for(text: str, kind: FacetKind, options: NfoConfig) -> list[_NameSlot]:
    match kind:
        case FacetKind.STUDIO:
            return [
                *_simple_slots(text, "studio"),
                *_simple_slots(text, "maker"),
                *_tag_slots(text, options.tags.get(NfoTagCategory.STUDIO)),
            ]
        case FacetKind.PUBLISHER:
            return [
                *_simple_slots(text, "publisher"),
                *_simple_slots(text, "label"),
                *_tag_slots(text, options.tags.get(NfoTagCategory.PUBLISHER)),
            ]
        case FacetKind.SERIES:
            return [*_simple_slots(text, "series"), *_nested_name_slots(text, "set")]
        case FacetKind.ACTOR:
            return _nested_name_slots(text, "actor")
        case FacetKind.DIRECTOR:  # (fork)
            return _simple_slots(text, "director")
        case FacetKind.TAG:
            return _tag_slots(text, options.tags.get(NfoTagCategory.GENRES))
        case _:
            return []


def _clone_after(text: str, slot: _NameSlot, value: str) -> str:
    """紧跟 ``slot`` 所在元素写一个同样包装、值为 ``value`` 的元素 (元素独占一行时另起一行, 否则就地写)."""
    start, end = slot.element
    inner_start, inner_end = slot.text
    content = text[inner_start:inner_end]
    lead = content[: len(content) - len(content.lstrip())]
    trail = content[len(content.rstrip()) :]
    element = text[start:inner_start] + lead + escape(slot.prefix + value + slot.suffix) + trail + text[inner_end:end]
    if _on_own_line(text, start, end):
        newline = "\r\n" if "\r\n" in text else "\n"
        indent = text[_line_start(text, start) : start]
        return text[:end] + newline + indent + element + text[end:]
    return text[:end] + element + text[end:]


def _rename_slots(
    text: str,
    kind: FacetKind,
    old: str,
    new: str,
    options: NfoConfig,
    extra: Sequence[str] = (),
    keep: Collection[str] = (),
    rendered: str = "",
) -> str:
    """名字的比对键等于 ``old`` 的文本换成 ``new``; 替换后同组重复值只留第一个.

    (fork) ``old`` 为空表示加回 ``new``, 元素照 ``rendered`` (按现在的库内数据整份写出的 NFO) 里的样子; 那里没有的不加.
    ``new`` 为空表示删除 (整个元素); ``extra`` 是拆成多个名字时紧随新名写入的其余名字, 同组里已有的不重复写.
    """
    if not old:  # (fork)
        return _add_slots(text, kind, new, options, rendered, keep)
    key = match_key(old)
    # VR 标签是固定写法, 改名与字形转换都不动它 (除非新名本身也是 VR 写法).
    protect_vr = kind == FacetKind.TAG and not is_protected_vr_spelling(new)
    slots = [
        s
        for s in _slots_for(text, kind, options)
        if match_key(s.name) == key
        and s.name != new
        and (s.name == old or s.name not in keep)  # (fork) 字面是另一个现有名字的不动
        and not (protect_vr and is_protected_vr_spelling(s.name))
    ]
    if not slots:
        return text
    if not new:
        for slot in sorted(slots, key=lambda s: s.element[0], reverse=True):
            start, end = _span_to_delete(text, *slot.element)
            text = text[:start] + text[end:]
        return text
    replacing = {s.text for s in slots}
    present = [(s.group, s.name) for s in _slots_for(text, kind, options) if s.text not in replacing]
    present += [(s.group, new) for s in slots]
    for slot in sorted(slots, key=lambda s: s.text[0], reverse=True):
        start, end = slot.text
        content = text[start:end]
        lead = content[: len(content) - len(content.lstrip())]
        trail = content[len(content.rstrip()) :]
        replaced = lead + escape(slot.prefix + new + slot.suffix) + trail
        text = text[:start] + replaced + text[end:]
        moved = _NameSlot(
            slot.group,
            (slot.element[0], slot.element[1] + len(replaced) - (end - start)),
            (start, start + len(replaced)),
            slot.prefix + new + slot.suffix,
            slot.prefix,
            slot.suffix,
        )
        for name in reversed(extra):
            if not _already_there((n for group, n in present if group == slot.group), name, keep):
                text = _clone_after(text, moved, name)
                present.append((slot.group, name))
    seen: set[tuple[str, str]] = set()
    duplicates: list[tuple[int, int]] = []
    for slot in sorted(_slots_for(text, kind, options), key=lambda s: s.text[0]):
        if slot.name != new:
            continue
        if (slot.group, slot.value) in seen:
            duplicates.append(slot.element)
        seen.add((slot.group, slot.value))
    for element in sorted(set(duplicates), reverse=True):
        start, end = _span_to_delete(text, *element)
        text = text[:start] + text[end:]
    return text


def _already_there(present: Iterable[str], name: str, keep: Collection[str]) -> bool:
    """(fork, Q37) 这个实体是不是已经写着: 字面相同算; 只是比对键相同的, 它是这部片另一个现有名字 (``keep``) 时不算."""
    key = match_key(name)
    return any(found == name or (found not in keep and match_key(found) == key) for found in present)


def _add_slots(
    text: str, kind: FacetKind, name: str, options: NfoConfig, rendered: str, keep: Collection[str] = ()
) -> str:
    """(fork) 把 ``rendered`` 里名字是 ``name`` 的元素抄进 ``text``: 紧跟同类元素, 没有同类的放在末尾.
    只有一个值的元素 (片商、系列等, 标签写法除外) 已经有别的值时不加."""
    key = match_key(name)
    same_key = [s for s in _slots_for(rendered, kind, options) if match_key(s.name) == key]
    for wanted in [s for s in same_key if s.name == name] or same_key:  # (fork, Q37) 有字面一致的只抄它
        element = rendered[wanted.element[0] : wanted.element[1]]
        present = [s for s in _slots_for(text, kind, options) if s.group == wanted.group]
        single = kind not in (FacetKind.ACTOR, FacetKind.DIRECTOR, FacetKind.TAG) and wanted.group not in (
            "genre",
            "tag",
        )
        if _already_there((s.name for s in present), name, keep) or (single and present):
            continue
        newline = "\r\n" if "\r\n" in text else "\n"
        element = element.replace("\r\n", "\n").replace("\n", newline)
        if present:
            start, end = max((s.element for s in present), key=lambda span: span[1])
        else:
            end = text.rfind("</movie>")
            if end < 0:
                continue
            end = _line_start(text, end)
            text = text[:end] + "  " + element + newline + text[end:]
            continue
        indent = text[_line_start(text, start) : start] if _on_own_line(text, start, end) else ""
        text = text[:end] + (newline + indent if _on_own_line(text, start, end) else "") + element + text[end:]
    return text


def rename_facets_in_text(
    text: str,
    renames: Sequence[FacetRename],
    options: NfoConfig,
    keep: Mapping[FacetKind, Collection[str]] | None = None,
    rendered: str = "",
) -> TextPatch:
    """纯文本变换: 按改名逐条替换 NFO 里的片商 / 发行商 / 系列 / 演员名与影片类型标签, 其它字节不变."""
    result = text
    for rename in renames:
        if rename.old != rename.new:
            result = _rename_slots(
                result,
                rename.kind,
                rename.old,
                rename.new,
                options,
                rename.extra,
                (keep or {}).get(rename.kind, ()),
                rendered,
            )
    if result == text:
        return TextPatch(outcome=PatchOutcome.UNCHANGED, text=text)
    return TextPatch(
        outcome=PatchOutcome.CHANGED,
        text=result,
        added=list(dict.fromkeys(name for r in renames for name in (r.new, *r.extra) if name)),
        removed=list(dict.fromkeys(r.old for r in renames if r.old)),
    )


@in_thread
def patch_nfo_facet_renames(
    video_path: Path,
    *,
    renames: Sequence[FacetRename],
    options: NfoConfig,
    nfo_path: Path | None = None,
    trailer_pattern: str | None = DEFAULT_TRAILER_PATTERN,
    library_root: Path | None = None,
    keep: Mapping[FacetKind, Collection[str]] | None = None,
    rendered: str = "",
) -> FileMarksNfoResult:
    """把视频旁 NFO 里命中的旧名换成新名 (比对键相等即命中); 无变化不写盘, 写法与备份同 ``patch_nfo_file_marks``."""
    return _patch_nfo(
        video_path,
        lambda text: rename_facets_in_text(text, renames, options, keep, rendered),
        options=options,
        nfo_path=nfo_path,
        trailer_pattern=trailer_pattern,
        library_root=library_root,
    )
