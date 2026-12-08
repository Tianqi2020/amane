"""影片是否放错了库: 单集库收单集片, 系列库收系列片. 只看条目的系列与文件所在文件夹."""

from pathlib import Path, PurePath

from ..enums import LibrarySeriesKind
from ..utils.path import nfc_path
from .series_folder import is_exempt_folder


def is_series_entry(series: str | None) -> bool:
    """条目的系列去掉首尾空白 (含全角空格) 后非空即为系列片."""
    return bool(series and series.strip())


def in_exempt_folder(video: str | Path, library_root: str | Path) -> bool:
    """视频在库根之下, 且库根与视频之间任一层文件夹以 ``(自定义)`` 开头. 不在库根下时为 False."""
    try:
        relative = PurePath(nfc_path(str(video))).relative_to(nfc_path(str(library_root)))
    except ValueError:
        return False
    return any(is_exempt_folder(part) for part in relative.parts[:-1])


def is_misfit(kind: LibrarySeriesKind, series: str | None, video: str | Path, library_root: str | Path) -> bool:
    """影片放错库. ``(自定义)`` 文件夹内的单集片在系列库里不算放错."""
    match kind:
        case LibrarySeriesKind.NONE:
            return False
        case LibrarySeriesKind.SINGLE:
            return is_series_entry(series)
        case LibrarySeriesKind.SERIES:
            return not is_series_entry(series) and not in_exempt_folder(video, library_root)
