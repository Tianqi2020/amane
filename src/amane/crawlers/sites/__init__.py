from .airav import AiravCrawler
from .aurora import AuroraCrawler
from .avbase import AvbaseCrawler
from .avsox import AvsoxCrawler
from .avwiki import AvWikiCrawler
from .avwiki_perfect import AvWikiPerfectFilmCrawler  # (fork) avwiki_perfect
from .avwikidb import AvWikiDbCrawler  # (fork) avwikidb
from .caribbeancom import CaribbeanComCrawler
from .d2pass import (
    D2PassCrawler,
    MuramuraCrawler,
    OnePondoCrawler,
    PacoPacoMamaCrawler,
    TenMusumeCrawler,
)
from .dahlia import DahliaCrawler
from .deeps import DeepsCrawler
from .dmm import DmmCrawler
from .faleno import FalenoCrawler
from .fc2 import FC2Crawler
from .fc2club import FC2ClubCrawler
from .fc2ppvdb import FC2PPVDBCrawler
from .freejavbt import FreejavbtCrawler
from .getchu import GetchuCrawler
from .giga import GigaCrawler
from .gloryquest import GloryQuestCrawler
from .h4610 import C0930Crawler, H0930Crawler, H4610Crawler
from .heyzo import HeyzoCrawler
from .hmv import HmvCrawler  # (fork) HMV 来源
from .iqqtv import IqqtvCrawler
from .jav321 import Jav321Crawler
from .javbus import JavBusCrawler
from .javdatabase import JavDatabaseCrawler  # (fork) javdatabase
from .javdb import JavDBCrawler
from .javlibrary import JavLibraryCrawler
from .javten import JavtenCrawler  # (fork) javten
from .javtrailers import JavTrailersCrawler  # (fork) javtrailers
from .jptt import JpttCrawler  # (fork) JPTT
from .kin8 import Kin8Crawler
from .local_nfo import LocalNfoCrawler
from .mgstage import MGStageCrawler
from .minnano_film import MinnanoFilmCrawler
from .mousouzoku import MousouzokuCrawler
from .nagae import NagaeCrawler
from .official import OfficialCrawler
from .prestige import PrestigeCrawler
from .r18dev import R18DevCrawler
from .sod_select import SodSelectCrawler
from .sougouwiki_film import SougouWikiFilmCrawler
from .stashbox import JavStashCrawler, StashDbCrawler  # (fork) stash-box 来源
from .surugaya import SurugayaCrawler  # (fork) surugaya
from .theporndb import ThePornDBCrawler
from .waap import WaapCrawler
from .wayback_dmm import WaybackDmmCrawler
from .wayback_mgstage import WaybackMgstageCrawler  # (fork)
from .wayback_official import WaybackOfficialCrawler
from .xcity import XCityCrawler

__all__ = [
    "AiravCrawler",
    "AuroraCrawler",
    "AvWikiCrawler",
    "AvWikiDbCrawler",  # (fork) avwikidb
    "AvWikiPerfectFilmCrawler",  # (fork) avwiki_perfect
    "AvbaseCrawler",
    "AvsoxCrawler",
    "C0930Crawler",
    "CaribbeanComCrawler",
    "D2PassCrawler",
    "DahliaCrawler",
    "DeepsCrawler",  # (fork)
    "DmmCrawler",
    "FC2ClubCrawler",
    "FC2Crawler",
    "FC2PPVDBCrawler",
    "FalenoCrawler",
    "FreejavbtCrawler",
    "GetchuCrawler",
    "GigaCrawler",
    "GloryQuestCrawler",  # (fork)
    "H0930Crawler",
    "H4610Crawler",
    "HeyzoCrawler",
    "HmvCrawler",  # (fork) HMV 来源
    "IqqtvCrawler",
    "Jav321Crawler",
    "JavBusCrawler",
    "JavDBCrawler",
    "JavDatabaseCrawler",  # (fork) javdatabase
    "JavLibraryCrawler",
    "JavStashCrawler",  # (fork) stash-box 来源
    "JavTrailersCrawler",  # (fork) javtrailers
    "JavtenCrawler",  # (fork) javten
    "JpttCrawler",  # (fork) JPTT
    "Kin8Crawler",
    "LocalNfoCrawler",
    "MGStageCrawler",
    "MinnanoFilmCrawler",  # (fork)
    "MousouzokuCrawler",
    "MuramuraCrawler",
    "NagaeCrawler",  # (fork)
    "OfficialCrawler",
    "OnePondoCrawler",
    "PacoPacoMamaCrawler",
    "PrestigeCrawler",
    "R18DevCrawler",
    "SodSelectCrawler",
    "SougouWikiFilmCrawler",
    "StashDbCrawler",  # (fork) stash-box 来源
    "SurugayaCrawler",  # (fork) surugaya
    "TenMusumeCrawler",
    "ThePornDBCrawler",
    "WaapCrawler",  # (fork)
    "WaybackDmmCrawler",
    "WaybackMgstageCrawler",
    "WaybackOfficialCrawler",
    "XCityCrawler",
]
