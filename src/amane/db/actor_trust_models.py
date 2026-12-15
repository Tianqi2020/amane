"""用户认定「这个站对这位演员可信」的记录 (fork 自有; 业务见 ``amane.handlers.actor_withdraw``, 台账 Q181 后续).

演员刮削的身份核对结论 (``actor_identity_records``) 每次刮削整组重算, 不能存用户的判断. 用户在演员页 (或身份待审) 认定某站可信后记在这里:
之后该站不再被「不可信来源回撤」撤 (``actor_scraping.withdraw_untrusted``), 认定时还会按站还原此前被撤的内容 (见 ``ActorTrustRepoMixin``).
"""

from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ActorTrustedSite(SQLModel, table=True):
    __tablename__ = "actor_trusted_sites"  # type: ignore[assignment]

    actor_id: int = Field(foreign_key="actors.id", ondelete="CASCADE", primary_key=True)
    site: str = Field(primary_key=True)
    trusted_at: datetime = Field(default_factory=_utcnow)
    note: str = ""
