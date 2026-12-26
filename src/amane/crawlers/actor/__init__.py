"""资料来源 / 头像来源与影片爬虫隔离.

性别覆盖读 ``profile().genders``. ``register`` 顺序即默认 ``profile_sites`` / ``image_sites`` 优先级.
"""

from .base import ActorCrawler, ActorFetcher
from .models import ActorMetadata
from .registry import actor_registry
from .site_coverage import filter_sites_for_gender, site_allows_actor_gender
from .sites import (
    AvbaseActorCrawler,
    AvLeagueActorCrawler,  # (fork) av_league
    AvWikiPerfectActorCrawler,  # (fork) avwiki_perfect
    DmmActorCrawler,  # (fork) dmm 女优档案
    GFriendsActorCrawler,
    JavDatabaseActorCrawler,  # (fork) javdatabase
    JavDBActorCrawler,
    JavStashActorCrawler,  # (fork) stash-box 来源
    MinnanoActorCrawler,
    SougouWikiActorCrawler,
    StashDbActorCrawler,  # (fork) stash-box 来源
    ThePornDBActorCrawler,
    TmdbActorCrawler,  # (fork) tmdb
    WikidataActorCrawler,  # (fork) wikidata
    WikipediaActorCrawler,
    XsListActorCrawler,  # (fork) xslist
)

actor_registry.register(
    DmmActorCrawler
)  # (fork) dmm 女优档案 (按女优编号取身高三围, 官方档; 默认顺序见 profile_order.py)
actor_registry.register(MinnanoActorCrawler)
actor_registry.register(JavDBActorCrawler)
actor_registry.register(WikipediaActorCrawler)
actor_registry.register(GFriendsActorCrawler)
actor_registry.register(ThePornDBActorCrawler)
# 注册顺序即默认优先级; avbase 档案字段出现率低, 置于末尾.
actor_registry.register(AvbaseActorCrawler)
# 只提供名字, 排在最后, 不抢其它站的档案字段.
actor_registry.register(SougouWikiActorCrawler)
actor_registry.register(JavDatabaseActorCrawler)  # (fork) javdatabase (现有来源之后, 只填空)
actor_registry.register(AvWikiPerfectActorCrawler)  # (fork) avwiki_perfect (现有来源之后, 只填空)
actor_registry.register(JavStashActorCrawler)  # (fork) stash-box 来源 (注册在最后)
actor_registry.register(StashDbActorCrawler)  # (fork) stash-box 来源 (注册在最后)
actor_registry.register(AvLeagueActorCrawler)  # (fork) av_league (第二个生日来源, 默认顺序见 profile_order.py)
actor_registry.register(TmdbActorCrawler)  # (fork) tmdb (要令牌, 主要补简介, 只填空)
actor_registry.register(XsListActorCrawler)  # (fork) xslist (默认顺序见 profile_order.py)
actor_registry.register(WikidataActorCrawler)  # (fork) wikidata (按编号查人, 低可信只填空, 注册在最后)

__all__ = [
    "ActorCrawler",
    "ActorFetcher",
    "ActorMetadata",
    "AvLeagueActorCrawler",  # (fork) av_league
    "AvWikiPerfectActorCrawler",  # (fork) avwiki_perfect
    "AvbaseActorCrawler",
    "GFriendsActorCrawler",
    "JavDBActorCrawler",
    "JavDatabaseActorCrawler",  # (fork) javdatabase
    "JavStashActorCrawler",  # (fork) stash-box 来源
    "MinnanoActorCrawler",
    "SougouWikiActorCrawler",
    "StashDbActorCrawler",  # (fork) stash-box 来源
    "ThePornDBActorCrawler",
    "TmdbActorCrawler",  # (fork) tmdb
    "WikidataActorCrawler",  # (fork) wikidata
    "WikipediaActorCrawler",
    "XsListActorCrawler",  # (fork) xslist
    "actor_registry",
    "filter_sites_for_gender",
    "site_allows_actor_gender",
]
