"""(fork, 用户 12-20 第 16 条) 演员展示名统一成资料站的现艺名: 纯函数, 不读库.

用户 12-16 定「署名用现艺名」. 官方出演者栏 (DMM 女优编号) 有作品证据的改名由 ``official_cast.decide_official_name`` 管; 这里管另一种存量:
库里的展示名是旧艺名, 官方署名里没有她 (没有女优编号 / 影片来源没署), 但两个独立的人物资料站 (``CURRENT_NAME_SITES``: minnano 与 avbase, 各自把当前艺名
写在页面主名上, 旧名放进别名) 的页面都核对通过 (作品或编号对上) 且主名一致、都不是现在的展示名, 展示名又出现在其中一个页面的别名里 (证明是同一人). 这时改成页面上的现名,
旧名留作别名. 只写在 sougouwiki / avwiki / wikipedia 等按旧名建页的站里的写法 (页面标题常是出道时的旧名) 不算反证, 但官方出演者栏仍署着展示名 (``official_names``)
的不改: 影片署名还在用这个名字, 归官方署名的规则管.

不看旧 NFO, 不凭名字相似: 要有「两站主名一致 + 身份核对通过 + 展示名在别名里」三样齐.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from ..utils.name_key import match_key

__all__ = ["CURRENT_NAME_SITES", "CurrentName", "PageNames", "decide_current_name"]

CURRENT_NAME_SITES: tuple[str, ...] = ("minnano", "avbase")
"""把「現名」写在页面主名上的人物资料站. 至少要有这么多个站 (``MIN_SITES``) 的页面一致才改."""

MIN_SITES = 2


@dataclass(frozen=True)
class PageNames:
    """一个站点页面上的主名与别名."""

    name: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class CurrentName:
    name: str
    sites: tuple[str, ...]
    """主名一致的站."""
    alias_sites: tuple[str, ...]
    """别名里写着旧展示名的站."""

    @property
    def basis(self) -> str:
        return f"{'、'.join(self.sites)} 页面主名一致, 其中 {'、'.join(self.alias_sites)} 的别名里有原展示名"


def decide_current_name(
    display: str,
    pages: Mapping[str, PageNames],
    accepted_sites: Collection[str],
    official_names: Sequence[str] = (),
) -> CurrentName | None:
    """规则见模块说明; 不用改 / 证据不足返回 ``None``.

    ``pages``: 站点 -> 页面主名与别名 (``Actor.raw``); ``accepted_sites``: 身份核对通过的站点; ``official_names``: 官方出演者栏 (含括号里的写法)
    给这个演员署过的名字, 其中有展示名的不改."""
    shown = match_key(display)
    if not shown or any(match_key(n) == shown for n in official_names):
        return None
    heads: dict[str, list[str]] = {}
    for site in CURRENT_NAME_SITES:
        page = pages.get(site)
        if page is None or not page.name or site not in accepted_sites:
            continue
        heads.setdefault(match_key(page.name), []).append(site)
    if not heads:
        return None
    key, sites = max(heads.items(), key=lambda item: len(item[1]))
    if len(heads) != 1 or len(sites) < MIN_SITES or key == shown:
        return None  # 两站说法不一 / 站数不够 / 已经是现名
    alias_sites = tuple(site for site in sites if any(match_key(alias) == shown for alias in pages[site].aliases))
    if not alias_sites:
        return None  # 页面别名里没有展示名: 没有证据说明是同一个人改的名
    return CurrentName(pages[sites[0]].name, tuple(sites), alias_sites)
