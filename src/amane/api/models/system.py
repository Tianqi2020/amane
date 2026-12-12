from typing import Literal

from pydantic import BaseModel


class DesktopResponse(BaseModel):
    version: str
    data_dir: str
    supervised: bool = False


class ReleaseResponse(BaseModel):
    current: str
    latest: str | None
    html_url: str | None
    newer: bool


class SystemAlertResponse(BaseModel):
    key: str
    code: str
    """``site_login_lost`` (params.site) / ``missing_dependency`` (params.package, params.fix); 界面按它本地化文案."""
    severity: Literal["warning", "error"]
    params: dict[str, str]
    since: float
    """unix 秒."""


class SystemAlertsResponse(BaseModel):
    items: list[SystemAlertResponse]
