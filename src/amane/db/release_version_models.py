"""影片版本的手动选择 (fork 自有; 业务见 ``amane.release_version``).

自动识别的版本不落库: 每次按来源快照与文件实测片长现算 (``release_version.detect``), 刮削结果变了就跟着变. 这里只存用户在详情页手动选的版本名,
名字对应 ``release_versions.categories`` 里的一项; 登记表里删掉或改名后, 这里的旧名照样显示, 标为「登记表里没有」.
"""

from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class MetadataReleaseVersion(SQLModel, table=True):
    __tablename__ = "metadata_release_versions"  # type: ignore[assignment]

    metadata_id: int = Field(foreign_key="metadata.id", primary_key=True, ondelete="CASCADE")
    name: str
    """手动选的版本名."""
    chosen_at: datetime = Field(default_factory=_utcnow)
