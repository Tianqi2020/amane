"""设置校验错误的整理: 逐字段、中文、脱敏."""

import pytest
from pydantic import BaseModel, Field, ValidationError, field_validator

from amane.api.config_errors import validation_error_items


class Inner(BaseModel):
    count: int = Field(ge=1)
    name: str = Field(min_length=2)
    mode: str = "a"

    @field_validator("mode")
    @classmethod
    def _mode(cls, v: str) -> str:
        if v == "bad":
            raise ValueError("模式不对, 请改成 a")
        return v


class Outer(BaseModel):
    inner: Inner
    items: list[Inner] = []


def errors_for(data: dict) -> list[dict[str, str]]:
    with pytest.raises(ValidationError) as info:
        Outer.model_validate(data)
    return validation_error_items(info.value, lambda t: t.replace("hunter2", "***"))


def test_paths_and_chinese_messages() -> None:
    items = errors_for({"inner": {"count": 0, "name": "x", "mode": "bad"}})
    assert {(i["field_path"], i["message"]) for i in items} == {
        ("inner.count", "不能小于 1"),
        ("inner.name", "太短, 至少 2 个字符"),
        ("inner.mode", "模式不对, 请改成 a"),
    }


def test_missing_wrong_type_and_list_index() -> None:
    items = errors_for({"items": [{"count": "x", "name": "ok"}]})
    got = {i["field_path"]: i["message"] for i in items}
    assert got["inner"] == "这一项必须填写"
    assert got["items.0.count"] == "须是整数"
    assert all("Value error" not in m and "Input" not in m for m in got.values())


def test_scrub_applies_to_path_and_message() -> None:
    items = errors_for({"inner": {"count": 1, "name": "ok", "mode": "bad"}, "hunter2": 1})
    assert all("hunter2" not in str(i) for i in items)
