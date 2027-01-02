"""字段一律 Optional + 默认值. 列变 NULL 时降级为空, 不抛错.

列被删除或改名由导入期 schema 校验拦截. 只覆盖 repository 显式 SELECT 的列.
"""

import datetime

from pydantic import BaseModel, Field

from ...enums import Language
from ..editions import EditionRef


class R18Person(BaseModel):
    id: int | None = None
    name_romaji: str | None = None
    name_kanji: str | None = None
    name_kana: str | None = None

    def best(self, language: Language | None = None) -> str | None:
        # JP / EN 指定时不允许回退其它语言; 未指定则日文优先再回退 romaji.
        if language is Language.JP:
            return self.name_kanji or self.name_kana
        if language is Language.EN:
            return self.name_romaji
        return self.name_kanji or self.name_kana or self.name_romaji


class R18Named(BaseModel):
    id: int | None = None
    name_en: str | None = None
    name_ja: str | None = None

    def best(self, language: Language | None = None) -> str | None:
        # JP / EN 指定时不允许回退其它语言; 未指定则日文优先再回退英文.
        if language is Language.JP:
            return self.name_ja
        if language is Language.EN:
            return self.name_en
        return self.name_ja or self.name_en


class R18Video(BaseModel):
    content_id: str
    service_code: str | None = None
    dvd_id: str | None = None
    title_en: str | None = None
    title_ja: str | None = None
    comment_en: str | None = None
    comment_ja: str | None = None
    runtime_mins: int | None = None
    release_date: datetime.date | None = None
    sample_url: str | None = None
    jacket_full_url: str | None = None
    jacket_thumb_url: str | None = None
    gallery_full_first: str | None = None
    gallery_full_last: str | None = None
    gallery_thumb_first: str | None = None
    gallery_thumb_last: str | None = None


class R18SeriesWork(BaseModel):
    """系列清单只要的几列; 与 ``R18Video`` 同一张表, 不取详情关联表."""

    content_id: str
    service_code: str | None = None
    dvd_id: str | None = None
    title_ja: str | None = None
    title_en: str | None = None  # (fork) 日文标题为空时的兜底
    release_date: datetime.date | None = None
    jacket_thumb_url: str | None = None
    jacket_full_url: str | None = None
    gallery_full_first: str | None = None
    gallery_full_last: str | None = None
    gallery_thumb_first: str | None = None
    gallery_thumb_last: str | None = None
    # (fork) 出演女优 (各取日文名优先), 按片里的顺序; DMM 一览已不列的作品只能从这里拿到演员.
    actresses: list[str] = Field(default_factory=list)


class R18Product(BaseModel):
    """(fork) 一部作品的一行商品 (配信 / 通販 / 租赁), 系列清单补资料用 (``crawlers/series_facts.py``)."""

    content_id: str
    dvd_id: str | None = None
    service_code: str | None = None
    release_date: datetime.date | None = None
    runtime_mins: int | None = None
    actresses: list[str] = Field(default_factory=list)


class R18WorkTraits(BaseModel):
    """系列清单判定作品种类要的两样: 片长与相关分类 (``crawlers/series_kinds.py``)."""

    runtime_mins: int | None = None
    category_ids: list[int] = []


class R18VideoDetail(BaseModel):
    # 主行: 有配信行取配信行, 否则取通販行 / 其它; 关联表 (演员 / 分类 / 预告片) 按主行 content_id 查.
    video: R18Video
    # 同号的通販 (mono) 行, 仅当主行是配信行且库里另有通販行时给出: 实体发售日与实体封面来自它.
    mono_video: R18Video | None = None
    maker: R18Named | None = None
    label: R18Named | None = None
    series: R18Named | None = None
    actresses: list[R18Person] = []
    actors: list[R18Person] = []
    directors: list[R18Person] = []
    categories: list[R18Named] = []
    trailer_url: str | None = None
    # 主行是按文件片长换到的商品 (特典版 / 分割版 / 另一个普通商品) 时给出; 没换为 None.
    edition: EditionRef | None = None
    # 片长对不上而查过同号商品时, 其中内容不同的商品 (特典版 / 分割版) 的记录.
    edition_candidates: list[EditionRef] = []
    # (fork, Q338) 主行没有女优时, 同一作品别的版次登记的女优与那一版的 content_id (``edition_cast``).
    edition_cast: list[R18Person] = []
    edition_cast_cid: str | None = None
