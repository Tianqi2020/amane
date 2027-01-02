from typing import Self

from pydantic import BaseModel, Field, field_validator, model_validator

from ...enums import ActorGender
from ...parsing.actor_name import normalize_actor_name
from ...parsing.alias_clean import clean_actor_aliases, split_joined_alias, tidy_page_name
from ...parsing.bio_age import strip_current_age  # (fork)
from ...parsing.bio_template import drop_empty_bio  # (fork)
from ...parsing.bio_text import intro_tagline, strip_page_markup  # (fork)
from ...utils.dates import normalize_partial_date
from .film_numbers import expand_listed_numbers  # (fork)


def clean_overview(value: str | None) -> str | None:
    """(fork) 简介入库前的清洗, 与 ``ActorMetadata`` 的两道简介校验同一套 (先去页面样式, 再把空白模板 / 只有资料的文字当没有简介、去掉
    「现在多少岁」): 不经模型校验另填简介的路径 (``model_copy``) 要自己调它 (Q527 复审必修 3)."""
    return strip_current_age(drop_empty_bio(strip_page_markup(value)))


class ActorMetadata(BaseModel):
    """演员档案. ``name`` 与 ``aliases`` 写入时收成落库取值, 与影片出演者同一口径."""

    name: str | None = None
    aliases: list[str] = Field(default_factory=list)
    gender: ActorGender | None = None
    birthday: str | None = None
    birthplace: str | None = None
    birthday_from: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """(fork) 维基百科快照的生日取自哪里: ``wikidata`` (P569) 或 ``infobox`` (词条信息框); 只进 raw, 为空不写进快照 (旧快照没记)."""
    height: int | None = None
    bust: int | None = None
    waist: int | None = None
    hip: int | None = None
    cup: str | None = None
    overview: str | None = None
    tagline: str | None = None
    image_urls: list[str] = Field(default_factory=list)
    provider_ids: dict[str, str] = Field(default_factory=dict)
    source_url: str | None = None
    # 源站相对路径; 存入 raw 便于溯源, 不参与聚合标量.
    content_path: str | None = None
    # 以下三项只进 raw, 不参与聚合标量: 演员改名与同名判定由演员刮削处理读它们 (见 sougouwiki).
    current_name: str | None = None
    """来源认为的最新艺名."""
    current_name_basis: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """(fork) ``current_name`` 的依据 (avbase 按作品署名定, 见 ``aggregate/latest_stage_name.py``); 看过作品却定不下时 ``current_name`` 为空、这里写原因.
    为空时不写进快照 (其它来源与旧快照的哈希不变)."""
    credited_names: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 页面作品表里的每个署名 -> 最近一部非合集作品的日期, 只在合集上署过的为空串 (avbase, 见 ``avbase_credits.LatestCredit``); 只进 raw.
    为空时不写进快照 (其它来源与旧快照的哈希不变)."""
    original_credits: dict[str, list[list[str]]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 页面作品表里的每个署名 -> 它的原创作品 ``[日期, 片商, 作品号]`` (avbase, 见 ``avbase_credits.LatestCredit``); 只进 raw.
    为空时不写进快照."""
    alias_scopes: dict[str, list[str]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 别名 -> 页面写的适用范围 (minnano ``甲（某企划）`` 的括号): 这个别名只在那个片商 / 企划的片上用
    (``aggregate/alias_scope.py``); 只进 raw, 为空不写进快照."""
    solo_credits: dict[str, list[list[str]]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 页面作品表里的每个署名 -> 它的单人作品 ``[日期, 作品号, 收录它的作品号...]`` (含素人, 不含合集与认得出的再版; avbase, 定现名用); 只进 raw.
    为空时不写进快照."""
    name_ids: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 页面列出的名字 -> 它的 DMM 女优编号 (avbase 名字表的链接, 定现名时认「回到旧名」用); 只进 raw. 为空时不写进快照."""
    film_numbers: list[str] = Field(default_factory=list)
    """来源页面列出的作品番号 (大写), 用于确认页面与库里的演员是同一人."""
    film_costars: dict[str, list[str]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 页面条目写的页面主人以外的出演者 / 共演者 (番号 -> 名字), 只进 raw, 当出演线索 (``cast_ruling``); 为空不写进快照."""
    film_costars_read: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) 解析时读过共演者 (sougouwiki / avwiki_perfect): 区分「页面没写」(``film_costars`` 为空) 和早先的代码没解析; 只进 raw."""
    film_entries: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 番号 -> 条目写的「日期 片名开头」, 用来认出番号相同的另一部片 (``utils/film_page_date.py``); 只进 raw, 为空不写进快照."""
    note: str | None = None
    """来源页面给的备注原文 (如 avbase 的「男優」「男の娘」「ニューハーフ」); 只进 raw, 不参与聚合标量."""
    identity_unchecked: bool = False
    """因性别未知而放行查询、页面没给作品番号 (无法核对是同一个人) 的结果; 只进 raw 待审, 不参与聚合与写入."""
    film_titles: list[str] = Field(default_factory=list)
    """来源页面列出的作品标题 (原文); 页面不给番号时与库里影片的原文标题比对 (见 ``aggregate/actor_identity.py``)."""
    film_dates: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """页面不给番号时, 作品标题 -> 发售日 (``YYYY-MM-DD``): 标题加发售日与库里影片比对 (AV-LEAGUE); 为空时不写进快照 (其它来源与旧快照的哈希不变)."""
    films_complete: bool = False
    """页面列出的作品是否就是全部; 分页、截断或没认出分页栏时为 False (默认), 此时库里影片都比页面最早一部更早则不能据零重合判定不是同一人."""
    films_oldest: str | None = None
    """页面列出的作品里最早的日期 (``YYYY-MM-DD``); 无日期时为空."""
    source_gender: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """(fork) 来源给的原始性别标签 (stash-box 的 ``TRANSGENDER_FEMALE`` 等); 为空时不写进快照 (其它来源与旧快照的哈希不变), 供变性类演员标记读取."""
    name_labels: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 来源按语言给的名字标签 (维基数据的 ``labels``: 语言代码 -> 写法); 只进 raw, 供名称中文版判定公认中文名
    (``localized_names.sources.wiki_labels``). 为空时不写进快照 (其它来源与旧快照的哈希不变)."""
    fetched_at: str | None = None
    """取到该快照的 UTC 时间 (ISO 8601), 存量核对据此判断快照是否过期."""

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return tidy_page_name(normalize_actor_name(value))  # (fork) 带【登録重複】的页面主名也要认得出是展示名

    @field_validator("aliases")
    @classmethod
    def _clean_aliases(cls, value: list[str]) -> list[str]:
        # 与 ``FilmActor`` 同一判空口径: 归一后为空的名字不进入列表; 脚注 / 括号不成对 / 分区标题 / 占位值 / 作品标题式的垃圾别名挡掉
        # (``parsing/alias_clean.py``). 库里存着的旧快照重新校验时同样经过这里.
        out: list[str] = []
        for alias in value:
            out.extend(name for name in clean_actor_aliases(normalize_actor_name(alias)) if name not in out)
        return out

    @model_validator(mode="after")
    def _split_joined_name(self) -> Self:
        """(fork) 主名里连写着几个名字 (``碧しの（篠めぐみ）``、``若菜あゆみ＝椎名綾``) 时主名取第一个, 其余进别名: 整串认不出是展示名."""
        names = split_joined_alias(self.name) if self.name else []
        if len(names) > 1:
            self.name = names[0]
            self.aliases = list(dict.fromkeys([*names[1:], *self.aliases]))
        return self

    @field_validator("overview")
    @classmethod
    def _drop_page_markup(cls, value: str | None) -> str | None:
        return strip_page_markup(value)  # (fork) 页面样式代码与编辑标记; 库里存着的旧快照重新校验时同样经过这里

    @field_validator("tagline")
    @classmethod
    def _only_intro(cls, value: str | None) -> str | None:
        return intro_tagline(value)  # (fork) 只有年份、罗马字名或另一个名字的不是介绍

    @field_validator("overview")
    @classmethod
    def _drop_current_age(cls, value: str | None) -> str | None:
        # (fork) 空白模板当没有简介, 写着「现在多少岁」的会过时; 库里存着的旧快照重新校验时同样经过这里
        return strip_current_age(drop_empty_bio(value))

    @field_validator("film_numbers")
    @classmethod
    def _split_film_numbers(cls, value: list[str]) -> list[str]:
        # (fork) 「错号（正号）」两个都当候选 (``film_numbers.py``); 库里存着的旧快照重新校验时同样经过这里
        return expand_listed_numbers(value)

    @field_validator("birthday", mode="before")
    @classmethod
    def _normalize_birthday(cls, value: object) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            msg = "birthday must be a string"
            raise TypeError(msg)
        # (fork)
        return normalize_partial_date(value)  # 允许只有年份 / 年月 (占位日期降精度后的值)
