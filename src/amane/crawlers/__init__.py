from ..enums import Language, MetadataField, SiteName
from .actor import (
    ActorCrawler,
    ActorMetadata,
    AvbaseActorCrawler,
    GFriendsActorCrawler,
    JavDBActorCrawler,
    MinnanoActorCrawler,
    SougouWikiActorCrawler,
    ThePornDBActorCrawler,
    WikipediaActorCrawler,
    actor_registry,
)
from .base import Crawler
from .http import HttpClient
from .models import FetchOptions, FilmActor, MediaMetadata, film_actors
from .registry import registry
from .sites import (
    AiravCrawler,
    AuroraCrawler,
    AvbaseCrawler,
    AvsoxCrawler,
    AvWikiCrawler,
    AvWikiDbCrawler,  # (fork) avwikidb
    AvWikiPerfectFilmCrawler,  # (fork) avwiki_perfect
    C0930Crawler,
    CaribbeanComCrawler,
    DahliaCrawler,
    DeepsCrawler,
    DmmCrawler,
    FalenoCrawler,
    FC2ClubCrawler,
    FC2Crawler,
    FC2PPVDBCrawler,
    FreejavbtCrawler,
    GetchuCrawler,
    GigaCrawler,
    GloryQuestCrawler,
    H0930Crawler,
    H4610Crawler,
    HeyzoCrawler,
    HmvCrawler,  # (fork) HMV 来源
    IqqtvCrawler,
    Jav321Crawler,
    JavBusCrawler,
    JavDatabaseCrawler,  # (fork) javdatabase
    JavDBCrawler,
    JavLibraryCrawler,
    JavStashCrawler,  # (fork) stash-box 来源
    JavtenCrawler,  # (fork) javten
    JavTrailersCrawler,  # (fork) javtrailers
    JpttCrawler,  # (fork) JPTT
    Kin8Crawler,
    LocalNfoCrawler,
    MGStageCrawler,
    MinnanoFilmCrawler,
    MousouzokuCrawler,
    MuramuraCrawler,
    NagaeCrawler,
    OfficialCrawler,
    OnePondoCrawler,
    PacoPacoMamaCrawler,
    PrestigeCrawler,
    R18DevCrawler,
    SodSelectCrawler,
    SougouWikiFilmCrawler,
    StashDbCrawler,  # (fork) stash-box 来源
    SurugayaCrawler,  # (fork) surugaya
    TenMusumeCrawler,
    ThePornDBCrawler,
    WaapCrawler,
    WaybackDmmCrawler,
    WaybackMgstageCrawler,  # (fork)
    WaybackOfficialCrawler,
    XCityCrawler,
)
from .sites.fc2cmadb import FC2CMADBCrawler  # (fork) fc2ppvdb 迁到 fc2cmadb.com

registry.register(JavDBCrawler)
registry.register(DmmCrawler)
registry.register(JavBusCrawler)
registry.register(MGStageCrawler)
registry.register(FC2Crawler)
registry.register(JavLibraryCrawler)
registry.register(FreejavbtCrawler)
registry.register(Jav321Crawler)
registry.register(AiravCrawler)
registry.register(AvsoxCrawler)
registry.register(CaribbeanComCrawler)
registry.register(OnePondoCrawler)
registry.register(TenMusumeCrawler)
registry.register(PacoPacoMamaCrawler)
registry.register(MuramuraCrawler)
registry.register(AvbaseCrawler)
registry.register(XCityCrawler)
registry.register(DahliaCrawler)
registry.register(FalenoCrawler)
registry.register(DeepsCrawler)  # (fork)
registry.register(GloryQuestCrawler)
registry.register(NagaeCrawler)
registry.register(WaapCrawler)
registry.register(MousouzokuCrawler)
registry.register(AuroraCrawler)
registry.register(GigaCrawler)
registry.register(Kin8Crawler)
registry.register(FC2ClubCrawler)
registry.register(FC2CMADBCrawler)  # (fork) 来源 ID fc2ppvdb 由 fc2cmadb.com 的爬虫实现, 上游 FC2PPVDBCrawler 不再注册
registry.register(GetchuCrawler)
registry.register(IqqtvCrawler)
registry.register(PrestigeCrawler)
registry.register(R18DevCrawler)
registry.register(ThePornDBCrawler)
registry.register(LocalNfoCrawler)  # (fork)
registry.register(OfficialCrawler)
registry.register(H4610Crawler)
registry.register(HeyzoCrawler)
registry.register(HmvCrawler)  # (fork) HMV 来源
registry.register(C0930Crawler)
registry.register(H0930Crawler)
registry.register(WaybackDmmCrawler)
registry.register(WaybackMgstageCrawler)
registry.register(WaybackOfficialCrawler)
registry.register(AvWikiCrawler)
registry.register(SougouWikiFilmCrawler)
registry.register(MinnanoFilmCrawler)
registry.register(JavDatabaseCrawler)  # (fork) javdatabase 兜底来源 (追加在末尾)
registry.register(AvWikiPerfectFilmCrawler)  # (fork) avwiki_perfect 兜底来源 (追加在末尾)
registry.register(JavTrailersCrawler)  # (fork) javtrailers 兜底来源 (追加在末尾)
registry.register(SurugayaCrawler)  # (fork) surugaya 兜底来源 (追加在末尾)
registry.register(JavStashCrawler)  # (fork) stash-box 来源 (追加在末尾)
registry.register(StashDbCrawler)  # (fork) stash-box 来源 (追加在末尾)
registry.register(SodSelectCrawler)  # (fork) SOD select 官网 (追加在末尾)
registry.register(JpttCrawler)  # (fork) JPTT 只补封面的兜底来源 (追加在末尾)
registry.register(JavtenCrawler)  # (fork) javten 兜底来源 (追加在末尾)
registry.register(AvWikiDbCrawler)  # (fork) avwikidb 只补空演员名单的兜底来源 (追加在末尾)

# 演员站在 amane.crawlers.actor 导入时注册.

__all__ = [
    "ActorCrawler",
    "ActorMetadata",
    "AiravCrawler",
    "AuroraCrawler",
    "AvWikiCrawler",
    "AvWikiDbCrawler",  # (fork) avwikidb
    "AvWikiPerfectFilmCrawler",  # (fork) avwiki_perfect
    "AvbaseActorCrawler",
    "AvbaseCrawler",
    "AvsoxCrawler",
    "C0930Crawler",
    "CaribbeanComCrawler",
    "Crawler",
    "DahliaCrawler",
    "DeepsCrawler",  # (fork)
    "DmmCrawler",
    "FC2ClubCrawler",
    "FC2Crawler",
    "FC2PPVDBCrawler",
    "FalenoCrawler",
    "FetchOptions",
    "FilmActor",
    "FreejavbtCrawler",
    "GFriendsActorCrawler",
    "GetchuCrawler",
    "GigaCrawler",
    "GloryQuestCrawler",  # (fork)
    "H0930Crawler",
    "H4610Crawler",
    "HeyzoCrawler",
    "HmvCrawler",  # (fork) HMV 来源
    "HttpClient",
    "IqqtvCrawler",
    "Jav321Crawler",
    "JavBusCrawler",
    "JavDBActorCrawler",
    "JavDBCrawler",
    "JavDatabaseCrawler",  # (fork) javdatabase
    "JavLibraryCrawler",
    "JavStashCrawler",  # (fork) stash-box 来源
    "JavTrailersCrawler",  # (fork) javtrailers
    "JavtenCrawler",  # (fork) javten
    "JpttCrawler",  # (fork) JPTT
    "Kin8Crawler",
    "Language",
    "MGStageCrawler",
    "MediaMetadata",
    "MetadataField",
    "MinnanoActorCrawler",
    "MinnanoFilmCrawler",  # (fork)
    "MousouzokuCrawler",
    "MuramuraCrawler",
    "NagaeCrawler",  # (fork)
    "OfficialCrawler",
    "OnePondoCrawler",
    "PacoPacoMamaCrawler",
    "PrestigeCrawler",
    "R18DevCrawler",
    "SiteName",
    "SodSelectCrawler",
    "SougouWikiActorCrawler",
    "SougouWikiFilmCrawler",
    "StashDbCrawler",  # (fork) stash-box 来源
    "SurugayaCrawler",  # (fork) surugaya
    "TenMusumeCrawler",
    "ThePornDBActorCrawler",
    "ThePornDBCrawler",
    "WaapCrawler",  # (fork)
    "WaybackDmmCrawler",
    "WaybackMgstageCrawler",
    "WaybackOfficialCrawler",
    "WikipediaActorCrawler",
    "XCityCrawler",
    "actor_registry",
    "film_actors",
    "registry",
]
