"""审核行的列值快照: 重审判定时取「行版本」、写库时核对、日志记前后值、撤销时按列还原."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import TypeAdapter
from pydantic_core import to_jsonable_python
from sqlmodel import SQLModel

from ...db.models import (
    ActorFieldReview,
    CostarRecord,
    DuplicateReview,
    FacetDedupReview,
    IdentityReview,
    ImageReview,
    NfoFieldReview,
    SeriesFolderReview,
    UnmaskRecord,
)

ROW_MODELS: dict[str, type[SQLModel]] = {
    "identity_reviews": IdentityReview,
    "image_reviews": ImageReview,
    "facet_dedup_reviews": FacetDedupReview,
    "nfo_field_reviews": NfoFieldReview,
    "series_folder_reviews": SeriesFolderReview,
    "duplicate_reviews": DuplicateReview,
    "actor_field_reviews": ActorFieldReview,
    "costar_records": CostarRecord,
    "unmask_records": UnmaskRecord,
}
"""日志里 ``row_table`` -> 模型; 撤销按它找行 (其余类别在对应批次注册)."""


def register_row_model(table: str, model: type[SQLModel]) -> None:
    ROW_MODELS[table] = model


def capture(row: object, columns: Iterable[str]) -> dict[str, Any]:
    """取这些列当前的值 (JSON 形态)."""
    return {name: to_jsonable_python(getattr(row, name)) for name in columns}


def snapshot_of(row: object, columns: Iterable[str]) -> str:
    """行版本: 所选列值的摘要 (判定与写入两端用同一组列)."""
    text = json.dumps(capture(row, sorted(columns)), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def restore(row: object, values: Mapping[str, Any]) -> None:
    """把 ``capture`` 记下的列值写回行 (按字段类型还原枚举 / 时间等)."""
    fields = type(row).model_fields  # type: ignore[attr-defined]
    for name, value in values.items():
        annotation = fields[name].annotation
        setattr(row, name, TypeAdapter(annotation).validate_python(value))
