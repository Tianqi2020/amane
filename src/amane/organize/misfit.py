"""影片是否放错了库: 单集库收单集片, 系列库收系列片. 只看条目的系列."""

from ..enums import LibrarySeriesKind


def is_series_entry(series: str | None, *, active: bool = True) -> bool:
    """系列片: 条目有系列名 (去掉首尾空白, 含全角空格, 后非空), 且系列已激活 (``active``, 见 ``db/series_state.py``).

    (fork, 12-21 系列门槛) 系列只有 1 部 (未成系列) 时项目里照常记着系列, 但整理、NFO 都按单集处理, 所以这里不算系列片."""
    return active and bool(series and series.strip())


def is_misfit(kind: LibrarySeriesKind, series: str | None, *, active: bool = True) -> bool:
    """影片放错库. 只看条目的系列与它是否激活: (自定义) 文件夹里的单集片在系列库里同样算放错 (用户 12-18 定);
    未成系列的片按单集片算 (用户 12-21): 在系列库里放错, 在单集库里不算."""
    match kind:
        case LibrarySeriesKind.NONE:
            return False
        case LibrarySeriesKind.SINGLE:
            return is_series_entry(series, active=active)
        case LibrarySeriesKind.SERIES:
            return not is_series_entry(series, active=active)
