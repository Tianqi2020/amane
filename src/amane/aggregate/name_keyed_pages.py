"""(fork) 按罗马字归页的资料站 (javdatabase): 读音相同的几个人的作品挂在同一页, 日文主名与资料只属于其中一位 (纯函数, 无 I/O).

作品对得上只证明她的片写着这个读音, 不证明页面的日文主名、生日、三围是她的. 主名是汉字假名时另要一条依据, 任一条即可:

- 主名 / 现名就是展示名, 或另一个作品核对通过的页面列着它 (太短、只有名没有姓的不算);
- 库里影片的网上出演名单写的就是这个名字;
- 页面生日与另一个作品核对通过 (或主名就是展示名) 的页面是同一个日期 (错开一天、同一个月日只差年份也算, 占位日期不算, 见 ``birthday_slip``);
- 库里她的影片就在页面作品表里, 页面上的名字没有一个是库里另一位的, 又没有生日可比 (页面或别的页面没写): 没有反证, 照旧用.

都没有的整页不用 (不进待审): 主名多半是同音的另一个人. 页面只给罗马字主名时没有别人的名字可混, 不在此列.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping

from ..crawlers.actor.models import ActorMetadata
from ..enums import SiteName
from ..utils.name_key import has_han_or_kana
from .birthday_slip import agreeing_sites

__all__ = ["NAME_KEYED_SITES", "NOT_OWN_PAGE_SITES", "misfiled_page"]

NAME_KEYED_SITES: frozenset[str] = frozenset({"javdatabase"})
"""人物编号就是名字罗马字的站: 编号相同不说明是同一个人, 编号不同也不说明是两个人."""

NOT_OWN_PAGE_SITES: frozenset[str] = frozenset(
    {*NAME_KEYED_SITES, SiteName.GFRIENDS.value, SiteName.AVWIKI_PERFECT.value}
)
"""不算「给一个人单立一页」的站: gfriends 的编号就是名字, javdatabase 按罗马字归页, avwiki_perfect 同样按名字."""


def misfiled_page(
    site: str,
    meta: ActorMetadata,
    *,
    hers: bool,
    birthdays: Mapping[str, str | None],
    is_placeholder: Callable[[str, str], bool],
    group_of: Callable[[str], str],
    own_film: bool = False,
) -> str | None:
    """这一页的日文主名没有一条依据说是她的时, 返回不用的原因. ``hers``: 名字已有依据; ``birthdays``: 能作证的页面的生日 (站点 -> 生日);
    ``own_film``: 库里她的影片在页面作品表里, 且页面名字不牵涉库里另一位."""
    if site not in NAME_KEYED_SITES or hers or not meta.name or not has_han_or_kana(meta.name):
        return None
    checked = {other: value for other, value in birthdays.items() if other != site}
    if agreeing_sites({site}, {**checked, site: meta.birthday}, is_placeholder, group_of):
        return None
    comparable = bool(meta.birthday) and any(checked.values())
    if own_film and not comparable:
        return None
    return (
        f"{site} 按罗马字归页, 作品对得上只说明读音相同; 页面主名「{meta.name}」不是这个演员, 别的核对通过的页面没有列着它,"
        f" {'生日也对不上' if comparable else '也没有生日可对'}: 多半是同音的另一个人, 不用"
    )


def vouches_for_others(
    site: str, meta: ActorMetadata, display_keys: Collection[str], key: Callable[[str], str]
) -> bool:
    """这一页的作品表能不能替别的站作证: 按罗马字归页的站, 日文主名不是展示名时混着同音的别人的片, 不能."""
    return (
        site not in NAME_KEYED_SITES
        or not meta.name
        or not has_han_or_kana(meta.name)
        or key(meta.name) in display_keys
    )
