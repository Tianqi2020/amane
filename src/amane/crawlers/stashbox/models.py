"""stash-box GraphQL 响应的读模型. 只声明用到的字段; null 与字段缺失等价 (见 ``ResponseModel``)."""

from pydantic import Field

from ...enums import ActorGender
from ..models import ResponseModel

GENDERS: dict[str, ActorGender] = {
    "FEMALE": ActorGender.FEMALE,
    "TRANSGENDER_FEMALE": ActorGender.FEMALE,
    "MALE": ActorGender.MALE,
}
"""stash-box 性别取值 → 项目性别; 其余取值 (TRANSGENDER_MALE / INTERSEX / NON_BINARY) 与缺省一律 unknown."""


class Named(ResponseModel):
    name: str = ""


class Url(ResponseModel):
    url: str = ""
    site: Named | None = None


class Image(ResponseModel):
    url: str = ""
    width: int = 0
    height: int = 0


class Performer(ResponseModel):
    id: str = ""
    name: str = ""
    disambiguation: str = ""
    aliases: list[str] = Field(default_factory=list)
    gender: str = ""
    birth_date: str = ""
    country: str = ""
    height: int | None = None
    cup_size: str = ""
    band_size: int | None = None
    waist_size: int | None = None
    hip_size: int | None = None
    deleted: bool = False
    merged_into_id: str = ""
    urls: list[Url] = Field(default_factory=list)
    images: list[Image] = Field(default_factory=list)


class Appearance(ResponseModel):
    """场景里的出演者: ``as`` 是该片署名, 与档案名可以不同."""

    as_name: str = Field(default="", alias="as")
    performer: Performer = Field(default_factory=Performer)


class Studio(ResponseModel):
    id: str = ""
    name: str = ""
    parent: Named | None = None


class Fingerprint(ResponseModel):
    hash: str = ""
    algorithm: str = ""
    duration: int | None = None
    submissions: int = 0


class Scene(ResponseModel):
    id: str = ""
    title: str = ""
    code: str = ""
    release_date: str = ""
    date: str = ""
    duration: int | None = None
    director: str = ""
    deleted: bool = False
    studio: Studio | None = None
    tags: list[Named] = Field(default_factory=list)
    performers: list[Appearance] = Field(default_factory=list)
    fingerprints: list[Fingerprint] = Field(default_factory=list)


class ScenesPage(ResponseModel):
    count: int = 0
    scenes: list[Scene] = Field(default_factory=list)


class PerformersPage(ResponseModel):
    count: int = 0
    performers: list[Performer] = Field(default_factory=list)


class GraphQLError(ResponseModel):
    message: str = ""


class ScenesData(ResponseModel):
    queryScenes: ScenesPage = Field(default_factory=ScenesPage)


class PerformersData(ResponseModel):
    queryPerformers: PerformersPage = Field(default_factory=PerformersPage)


class ScenesEnvelope(ResponseModel):
    data: ScenesData | None = None
    errors: list[GraphQLError] = Field(default_factory=list)


class PerformersEnvelope(ResponseModel):
    data: PerformersData | None = None
    errors: list[GraphQLError] = Field(default_factory=list)
