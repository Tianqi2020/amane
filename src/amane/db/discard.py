"""弃置影片的落库记录: ``Metadata.discard`` JSON 列的形状."""

from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from ..parsing.file_info import VideoSize


class DiscardedMember(BaseModel):
    """压缩包里的一个文件: 原路径 (弃置前在媒体库里的位置) 与字节数."""

    path: str
    size: int


class DiscardedArchive(BaseModel):
    """一个视频连同它的外挂字幕打成的 rar."""

    library_id: int
    archive_path: str
    video: DiscardedMember
    subtitles: list[DiscardedMember] = Field(default_factory=list)
    data_path: str | None = None
    """(fork) 同一文件夹里的 ``.data`` 包 (项目数据: 字段与来源、演员、分类、弃置原因、NFO、封面海报; 见 ``library/discard_pack.py``) 的路径;
    早于这项规则的旧记录与补写前为 ``None`` (存量不回头补: 补写要写 115, 只经用户发起的补写任务)."""
    password_id: str | None = None
    """打包所用密码的指纹 (``library/rar.py::password_fingerprint``, 新旧两种格式见该函数); 未加密、或早于该字段的旧记录为 ``None``."""

    key_id: str | None = None
    """(fork) 视频包用的钥匙编号 (``discard.keys``); 旧记录只有指纹."""
    data_password_id: str | None = None
    data_key_id: str | None = None
    """(fork) ``.data`` 包的密码指纹与钥匙编号; 没加密为 ``None``."""
    internal_path: str | None = None
    """(fork) ``.internal`` 包 (本机缓存文件) 的路径; 还没打包 (115 不可用、存量) 为 ``None``."""
    internal_password_id: str | None = None
    internal_key_id: str | None = None
    picture: VideoSize | None = None
    """(fork) 视频的分辨率、帧率与时长, 上传到 115 时写进文件名; 旧记录与读不出的为 ``None``."""

    @property
    def members(self) -> list[DiscardedMember]:
        return [self.video, *self.subtitles]


class DiscardRecord(BaseModel):
    """弃置状态: 原因、评价与每个视频对应的压缩包. 时间在 ``Metadata.discarded_at``."""

    reasons: list[str] = Field(default_factory=list)
    comment: str = ""
    archives: list[DiscardedArchive] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PackFile:
    """(fork) 刚写好的一个包: 字节数与 SHA-1 (大写十六进制, 与 ``cloud115_files.sha1`` 同写法); 读不出来的为 ``None``."""

    size: int | None = None
    sha1: str | None = None
    remote_path: str | None = None
    """传到 115 以后的位置; 没传过为空."""

    @property
    def has_sums(self) -> bool:
        """登记过 SHA-1 的都是打包时带 ``SHA1SUMS`` 的新包; 解开时没有清单就是坏了, 不能当旧包."""
        return self.sha1 is not None


@dataclass(frozen=True, slots=True)
class DeletedFilm:
    """(fork) 「删除弃置片的数据」删掉的一部片的快照 (删之前取下): 清它在数据目录里的缓存文件要用它引用的资源地址."""

    id: int
    number: str
    variant: str
    poster_urls: list[str] = field(default_factory=list)
    thumb_urls: list[str] = field(default_factory=list)
    trailer_urls: list[str] = field(default_factory=list)
    extrafanart_urls: dict[str, list[str]] = field(default_factory=dict)


class DiscardedCountMismatch(Exception):
    """「删除全部弃置片的数据」的确认数量与此刻的弃置片数量对不上 (在删除所在的事务里核对, 不删任何东西)."""

    def __init__(self, actual: int) -> None:
        super().__init__(f"弃置片现有 {actual} 部, 与确认的数量不符")
        self.actual = actual
