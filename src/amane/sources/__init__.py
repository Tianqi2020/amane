"""第一层来源库 (站点观测): 详情页原文库与来源库. 见 ``sources.pages`` / ``sources.store``.

``store`` 依赖 db / lineage (重), 而导出模块在很早就要用 ``is_raw_pages_file``: 这里只直接导入轻量的 ``pages``,
``SourcesStore`` 等名字按需加载 (否则 ``observability.export`` -> ``sources`` -> ``db`` 会与 config / aggregate 成环).
"""

from typing import TYPE_CHECKING, Any

from .pages import RAW_PAGES_DB_NAME, RawPageStore, is_raw_pages_file

if TYPE_CHECKING:
    from .store import SOURCES_DB_NAME, SourcesStore, decode_payload, is_sources_file

_LAZY = frozenset({"SOURCES_DB_NAME", "SourcesStore", "decode_payload", "is_sources_file"})

__all__ = [
    "RAW_PAGES_DB_NAME",
    "SOURCES_DB_NAME",
    "RawPageStore",
    "SourcesStore",
    "decode_payload",
    "is_raw_pages_file",
    "is_sources_file",
]


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        from . import store  # noqa: PLC0415  # 延后加载: 包入口不连带载入存储层

        return getattr(store, name)
    raise AttributeError(name)
