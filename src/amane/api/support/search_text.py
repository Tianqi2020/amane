"""(fork) 列表接口的搜索词: 去掉首尾空白, 去完是空就当没给."""

from typing import Annotated

from pydantic import AfterValidator


def _strip_blank(value: str | None) -> str | None:
    return (value.strip() or None) if value is not None else None


SearchText = Annotated[str | None, AfterValidator(_strip_blank)]
