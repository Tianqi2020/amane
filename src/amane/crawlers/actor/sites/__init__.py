from .av_league import AvLeagueActorCrawler  # (fork) av_league
from .avbase import AvbaseActorCrawler
from .avwiki_perfect import AvWikiPerfectActorCrawler  # (fork) avwiki_perfect
from .dmm_actress import DmmActorCrawler  # (fork) dmm 女优档案
from .gfriends import GFriendsActorCrawler
from .javdatabase import JavDatabaseActorCrawler  # (fork) javdatabase
from .javdb import JavDBActorCrawler
from .minnano import MinnanoActorCrawler
from .sougouwiki import SougouWikiActorCrawler
from .stashbox import JavStashActorCrawler, StashDbActorCrawler  # (fork) stash-box 来源
from .theporndb import ThePornDBActorCrawler
from .tmdb import TmdbActorCrawler  # (fork) tmdb
from .wikidata import WikidataActorCrawler  # (fork) wikidata
from .wikipedia import WikipediaActorCrawler
from .xslist import XsListActorCrawler  # (fork) xslist

__all__ = [
    "AvLeagueActorCrawler",  # (fork) av_league
    "AvWikiPerfectActorCrawler",  # (fork) avwiki_perfect
    "AvbaseActorCrawler",
    "DmmActorCrawler",  # (fork) dmm 女优档案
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
]
