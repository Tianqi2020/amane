from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str
    warnings: list[str] = []
    """(fork) 不影响运行、但用户该知道的问题 (如 rar 版本过旧); 没登录的请求拿到的总是空的."""
