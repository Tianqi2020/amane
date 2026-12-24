"""(fork) 接口收到字面 ``***`` 不把已保存的密钥盖掉."""

from typing import Any

from pydantic import BaseModel, Field

from amane.config.secrets import SecretText, restore_secrets


class _Model(BaseModel):
    api_key: str = Field(default="", json_schema_extra={"x-secret": True})
    cookies: dict[str, SecretText] = Field(default_factory=dict)
    extra: dict[str, Any] = Field(default_factory=dict)
    note: str = ""


def test_literal_mask_keeps_the_saved_secret() -> None:
    current = {"api_key": "real", "cookies": {"a": "c"}, "extra": {"token": "t", "label": "x"}, "note": ""}
    patch = {"api_key": "***", "cookies": {"a": "***"}, "extra": {"token": "***", "label": "***"}, "note": "***"}

    assert restore_secrets(_Model, patch, current) == {
        "api_key": "real",
        "cookies": {"a": "c"},
        "extra": {"token": "t", "label": "***"},
        "note": "***",
    }
