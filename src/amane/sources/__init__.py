"""第一层来源库 (站点观测): 详情页原文库. 见 ``sources.pages``."""

from .pages import RAW_PAGES_DB_NAME, RawPageStore, is_raw_pages_file

__all__ = ["RAW_PAGES_DB_NAME", "RawPageStore", "is_raw_pages_file"]
