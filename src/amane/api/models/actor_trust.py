"""(fork) 演员来源站采信与回撤还原的接口模型."""

from pydantic import BaseModel, Field


class TrustedSiteRequest(BaseModel):
    site: str = Field(min_length=1, description="来源站名 (与演员来源追溯里的站名一致)")
    note: str = ""


class TrustedSitesResponse(BaseModel):
    sites: list[str]


class TrustSiteResponse(BaseModel):
    trusted: bool
    newly_trusted: bool
    reverted: int = Field(description="按站还原的别名 / 字段项数")
    skipped: list[str] = Field(default_factory=list)


class WithdrawRevertResponse(BaseModel):
    reverted: int
    skipped: list[str] = Field(default_factory=list)
