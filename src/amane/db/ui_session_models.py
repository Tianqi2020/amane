"""(fork, Q501 / Q505) 界面专属凭据与无人模式. 库里只存会话密钥的哈希."""

from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


class UiSession(SQLModel, table=True):
    __tablename__ = "ui_session"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    secret_hash: str = Field(index=True, unique=True)
    """会话密钥的 sha256; 密钥本身只在浏览器的 HttpOnly cookie 里."""
    via: str
    """怎么签发的: ``launch`` (本机拉起) / ``approve:<会话编号>`` (已配对界面批准)."""
    label: str
    client: str | None = None
    issued_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_seen_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    renewed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime
    revoked_at: datetime | None = None


class AccessState(SQLModel, table=True):
    """只有一行. ``generation`` 与数据目录的标记文件对不上 = 库和上次跑时不是同一个状态 (见 ``api/access_generation.py``)."""

    __tablename__ = "access_state"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    generation: str


class UnattendedGrant(SQLModel, table=True):
    """每打开一次无人模式一行; 当前状态看最新那行."""

    __tablename__ = "unattended_grant"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    enabled_at: datetime
    expires_at: datetime | None = None
    """空 = 一直开, 直到手动关."""
    enabled_by: int | None = None
    """打开它的界面会话编号."""
    ended_at: datetime | None = None
    end_reason: str | None = None
    """``manual`` / ``reopened`` / ``expired`` / ``expired_while_stopped`` / ``restored_backup`` / ``nonce_reuse``."""
