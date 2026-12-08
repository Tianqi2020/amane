"""自动建立整理去向库: 视频模板按布局改写, 去向库取名."""

import re
from collections.abc import Collection

from ..enums import LibrarySeriesKind

# 开头的系列文件夹段: `{series}` 或带值映射的 `{series|原值=输出}`, 后面必须还有路径分隔符.
_SERIES_SEGMENT_RE = re.compile(r"^\{series(?:\|[^{}]*)?\}/")

ORGANIZE_NAME_SUFFIX = "-已整理"
MISFIT_NAME_SUFFIX_SINGLE = "-待移入系列"
MISFIT_NAME_SUFFIX_SERIES = "-待移入单集"


def opposite_kind(kind: LibrarySeriesKind) -> LibrarySeriesKind:
    """纠错库的布局与本库相反; 不检查时没有纠错库, 原样返回."""
    match kind:
        case LibrarySeriesKind.SINGLE:
            return LibrarySeriesKind.SERIES
        case LibrarySeriesKind.SERIES:
            return LibrarySeriesKind.SINGLE
        case LibrarySeriesKind.NONE:
            return LibrarySeriesKind.NONE


def misfit_name_suffix(own_kind: LibrarySeriesKind) -> str:
    """纠错库名后缀: 单集库收走的是系列片, 系列库收走的是单集片."""
    if own_kind is LibrarySeriesKind.SERIES:
        return MISFIT_NAME_SUFFIX_SERIES
    return MISFIT_NAME_SUFFIX_SINGLE


def rewrite_video_template(template: str, layout: LibrarySeriesKind) -> str:
    """把视频模板改成 ``layout`` 的布局. 空模板和「不检查」原样返回.

    单集布局去掉开头的系列文件夹段; 系列布局在开头不是系列文件夹段时补上 ``{series}/``.
    """
    if not template:
        return template
    match layout:
        case LibrarySeriesKind.NONE:
            return template
        case LibrarySeriesKind.SINGLE:
            return _SERIES_SEGMENT_RE.sub("", template, count=1)
        case LibrarySeriesKind.SERIES:
            return template if _SERIES_SEGMENT_RE.match(template) else "{series}/" + template


def unique_library_name(base: str, taken: Collection[str]) -> str:
    """重名则追加 `` 2``、`` 3``."""
    if base not in taken:
        return base
    n = 2
    while f"{base} {n}" in taken:
        n += 1
    return f"{base} {n}"
