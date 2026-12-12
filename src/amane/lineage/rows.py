"""字段值 -> ``field_values`` 的逐项行 (列表字段逐项一行, 按站的字典每站 / 每个地址一行)."""

from __future__ import annotations

from typing import Any

from . import fields as lineage_fields
from .store import dumps, value_hash


def expand(field: str, value: Any) -> list[tuple[int, str | None, Any]]:
    """返回 ``(item_index, item_group, item_value)`` 列表; 空值没有行 (值变空靠取代旧行表达)."""
    if value is None or value == "" or value == [] or value == {}:
        return []
    if field in lineage_fields.SCALAR_FIELDS or field in lineage_fields.DERIVED_FIELDS:
        return [(0, None, value)]
    if field in lineage_fields.LIST_FIELDS:
        return [(i, None, item) for i, item in enumerate(value)]
    if field == "extrafanart_urls":
        return [(i, site, url) for site, urls in value.items() for i, url in enumerate(urls)]
    if field in lineage_fields.GROUPED_FIELDS:
        return [(0, site, item) for site, item in value.items()]
    return [(0, None, value)]


def value_row(field: str, index: int, group: str | None, item: Any, **extra: Any) -> dict[str, Any]:
    resource = item if isinstance(item, str) and item.startswith(("http://", "https://")) else None
    return {
        "field": field,
        "item_index": index,
        "item_group": group,
        "value": dumps(item),
        "value_hash": value_hash(item),
        "resource_url": resource,
        **extra,
    }
