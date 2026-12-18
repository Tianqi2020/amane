"""影片是否放错了库: 单集库收单集片, 系列库收系列片. 只看条目的系列."""

from ..enums import LibrarySeriesKind


def is_series_entry(series: str | None) -> bool:
    """条目的系列去掉首尾空白 (含全角空格) 后非空即为系列片."""
    return bool(series and series.strip())


def is_misfit(kind: LibrarySeriesKind, series: str | None) -> bool:
    """影片放错库. 只看条目的系列: (自定义) 文件夹里的单集片在系列库里同样算放错 (用户 12-18 定)."""
    match kind:
        case LibrarySeriesKind.NONE:
            return False
        case LibrarySeriesKind.SINGLE:
            return is_series_entry(series)
        case LibrarySeriesKind.SERIES:
            return not is_series_entry(series)
