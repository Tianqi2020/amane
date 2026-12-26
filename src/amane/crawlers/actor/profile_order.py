"""(fork) 演员资料来源的默认顺序: 信息多的在前, 信息量相当时等待短的在前 (用户 2026-12-16).

依据: 各站字段覆盖的定性差异 (不是统计): minnano 与 avbase 的生日、身高、三围、罩杯、出生地覆盖最全且限速只有秒级; javdatabase
、av_league (生日 / 三围 / 出身, 第二个独立生日来源) 与 wikipedia 次之 (wikipedia 是简介的主要来源); avwiki_perfect 与 sougouwiki 主要补别名与少量字段, 限速更严; xslist (聚合站) 要经浏览器后端取页、约 5 秒一次, 排在 sougouwiki 之后; theporndb 只管欧美;
tmdb (主要补简介, 要令牌) 与 wikidata (只按已知编号查) 为低可信、只填空, 放最后; javdb 几乎不提供档案字段 (主要给别名、头像) 且按账号限速最慢, 放最后, 并改为按需请求 (``actor_scraping.javdb_mode``).

``dmm`` (女优档案: 官方档身高三围, 只按已知编号查、一位演员一次请求) 排最前: 生日以外的字段它的取值在同档同票时先到先得.

只改 ``profile_sites`` 的默认值 (``ActorScrapingConfig``); 头像来源顺序 (``image_sites``) 与站点注册顺序不动. 已保存的设置不受影响.
"""

from ...enums import SiteName

PROFILE_ORDER: tuple[SiteName, ...] = (
    SiteName.DMM,
    SiteName.MINNANO,
    SiteName.AVBASE,
    SiteName.JAVDATABASE,
    SiteName.AV_LEAGUE,
    SiteName.WIKIPEDIA,
    SiteName.AVWIKI_PERFECT,
    SiteName.SOUGOUWIKI,
    SiteName.XSLIST,
    SiteName.THEPORNDB,
    SiteName.JAVDB,
    SiteName.TMDB,
    SiteName.WIKIDATA,
)
"""实测排序: 资料量多到少, 同量按等待短到长; theporndb 只管欧美, 排在 javdb 之前."""


def default_profile_sites(available: tuple[SiteName, ...]) -> list[SiteName]:
    """``PROFILE_ORDER`` 里可用的站在前, 其余 (新增的来源) 按注册顺序接在后面."""
    ordered = [site for site in PROFILE_ORDER if site in available]
    return [*ordered, *(site for site in available if site not in ordered)]
