"""(fork) 写请求总记录接口的模型."""

from datetime import datetime

from pydantic import BaseModel


class OperationLogItem(BaseModel):
    id: int
    at: datetime
    operator: str
    method: str
    path: str
    route: str | None
    status: int
    request_id: str | None
    duration_ms: float
    client: str | None
    approval: str | None


class OperationLogList(BaseModel):
    items: list[OperationLogItem]
    total: int
