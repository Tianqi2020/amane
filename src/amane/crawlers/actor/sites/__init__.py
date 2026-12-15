from .avbase import AvbaseActorCrawler
from .avwiki_perfect import AvWikiPerfectActorCrawler  # (fork) avwiki_perfect
from .gfriends import GFriendsActorCrawler
from .javdatabase import JavDatabaseActorCrawler  # (fork) javdatabase
from .javdb import JavDBActorCrawler
from .minnano import MinnanoActorCrawler
from .sougouwiki import SougouWikiActorCrawler
from .theporndb import ThePornDBActorCrawler
from .wikipedia import WikipediaActorCrawler

__all__ = [
    "AvWikiPerfectActorCrawler",  # (fork) avwiki_perfect
    "AvbaseActorCrawler",
    "GFriendsActorCrawler",
    "JavDBActorCrawler",
    "JavDatabaseActorCrawler",  # (fork) javdatabase
    "MinnanoActorCrawler",
    "SougouWikiActorCrawler",
    "ThePornDBActorCrawler",
    "WikipediaActorCrawler",
]
