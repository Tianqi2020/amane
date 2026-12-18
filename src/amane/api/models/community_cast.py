"""(fork) FC2 社区记载出演者的接口模型 (``api/routes/community_cast.py``)."""

from pydantic import BaseModel, Field

from ...crawlers.sites.fc2cmadb import CastState, WorksState


class CommunityActorLink(BaseModel):
    written: str = Field(description="站内写法 (主名或别名), 与演员库的展示名或别名精确相等")
    actor_id: int
    actor_name: str


class CommunityActressItem(BaseModel):
    actress_id: int
    name: str = Field(description="站内主名, 常是卖家起的噱头名")
    aliases: list[str]
    url: str
    matches: list[CommunityActorLink] = Field(description="对上演员库的写法; 只有这些算艺名")
    ambiguous: list[str] = Field(description="对上同名多人、没有链接的写法")


class FilmCastRecordModel(BaseModel):
    state: CastState
    source_url: str
    first_seen_at: str = Field(description="当前内容第一次取到的时间 (UTC)")
    fetched_at: str = Field(description="最近一次取得的时间 (UTC)")
    actresses: list[CommunityActressItem]


class FilmCommunityCast(BaseModel):
    number: str
    applicable: bool = Field(description="是不是 FC2 番号; 不是时其余字段没有意义")
    cookie_configured: bool = Field(description="fc2ppvdb (fc2cmadb.com) 站点设置里有 cookie")
    due: bool = Field(description="没有记录或记录已超过 30 天, 打开详情时应再查一次")
    attempt: CastState | None = Field(default=None, description="本次查询的结论 (只有刷新接口给)")
    error: str | None = Field(default=None, description="本次查询请求失败的原因 (失败类别), 记录不变")
    record: FilmCastRecordModel | None = None


class ActorFc2Work(BaseModel):
    number: str
    metadata_id: int | None = Field(description="片库里这部片的条目; 不在库里为空")


class ActorWikiFc2(BaseModel):
    works: list[ActorFc2Work]
    source_url: str | None
    fetched_at: str | None


class ActorLinkedFilm(BaseModel):
    number: str
    metadata_id: int | None
    written: str = Field(description="站内这条出演者里与演员名字相等的写法")
    actress_name: str
    actress_url: str
    source_url: str
    fetched_at: str


class Fc2cmadbWork(BaseModel):
    number: str
    metadata_id: int | None = Field(description="片库里这部片的条目; 不在库里为空")
    title: str
    release_date: str | None
    runtime: int | None = Field(description="分钟")
    seller: str | None
    removed: bool = Field(description="站内标了已下架")
    first_seen_at: str = Field(description="当前内容第一次取到的时间 (UTC)")


class ActorFc2cmadbActress(BaseModel):
    actress_id: int
    name: str = Field(description="站内主名, 常是卖家起的噱头名")
    aliases: list[str]
    url: str
    linked_numbers: list[str] = Field(description="把这位站内演员和本演员对上的作品记录")
    total: int | None = Field(description="站内作品总数; 没取过列表时为空")
    last_page: int | None
    pages: list[int] = Field(description="取过的页 (每页 30 部)")
    fetched_at: str | None
    works: list[Fc2cmadbWork] = Field(description="取过的页里的作品, 按发售日从新到旧")


class ActorCommunityWorks(BaseModel):
    wiki: ActorWikiFc2 | None = Field(description="素人系総合 wiki 演员页列的 FC2 作品 (社区记载)")
    linked: list[ActorLinkedFilm] = Field(description="FC2CMADB 记录里出演者写法对上这位演员的作品 (社区记载)")
    cookie_configured: bool = Field(description="fc2ppvdb (fc2cmadb.com) 站点设置里有 cookie")
    actresses: list[ActorFc2cmadbActress] = Field(description="对上这位演员的站内演员及取过的作品列表")
    discoverable: list[str] = Field(description="可用来反查站内演员、还没查过的 wiki 作品 (一次最多几部)")


class DiscoverResult(BaseModel):
    checked: list[str] = Field(description="这次反查了的作品")
    attempts: list[CastState] = Field(description="逐部的结论, 与 checked 对齐")
    error: str | None = Field(default=None, description="请求失败的原因 (失败类别); 失败后不再查后面的作品")


class ActressWorksRefresh(BaseModel):
    actress_id: int
    page: int
    attempt: WorksState | None = Field(default=None, description="这一页的结论; 请求失败时为空")
    error: str | None = Field(default=None, description="请求失败的原因 (失败类别), 记录不变")
