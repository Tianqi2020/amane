"""(fork) 演员的最新艺名: 不只看 sougouwiki 的页面跳转 (页面名多半停在旧名), 先看 avbase 逐部作品与库里影片的署名.

依次 (``decide_current_name``):

1. avbase 演员页原创单体作品最新一部的署名 (``crawlers/actor/avbase_credits.py``, 结果在 avbase 快照的
   ``current_name`` / ``current_name_basis``), 且这个名字另有一个与 avbase 不同来源组 (``source_group``) 的资料站页面
   (主名 / 现名 / 别名) 或这次的 sougouwiki 结果也记着: 「这个署名是这位演员」只有 avbase 一站说时不采用
   (素人企划给职业演员起的化名, avbase 也归到本人名下).
2. avbase 看过作品却定不下 (没有原创作品 / 两个名字并用)、或署名没有别站记载时: minnano 与 avbase 的主名是同一写法就用它.
   avbase 快照没看过作品 (旧格式, 没有 ``current_name_basis``) 时不走这条: 主名可能早已改过, 不能用旧快照把已经按作品定下的名字改回去
   (这样的存量由 ``handlers/actor_site_backfill.py::queue_avbase_credit_backfill`` 排 avbase 重刮补齐, 补齐后再按本规则定名).
   这条有两道护栏 (调用方传入当前展示名 ``display`` 时生效): 展示名要出现在两站任一页面的别名里 (证明是同一个人改的名, 不是两个人);
   官方出演者栏 (DMM) 现在仍署着展示名的不改 (影片署名还在用这个名字, 归官方署名的规则 ``official_cast.decide_official_name`` 管).
   展示名本身就是这个一致的主名时不用护栏 (结果就是不改): 护栏不能把「已经是现艺名」判成不通过再退到第 3 条改回旧名,
   否则每重算一遍来回翻 (审计 P2: 结果不能以当前展示名为输入翻转).
3. 库里影片的署名 (``film_name_credits.newest_credit``): 官方把旧名写在新名后面的括号里, 或最近的署名明显晚于别的名字的最近一次署名.
   要能证明它比当前展示名与 sougouwiki 页面名都新; 那个名字没在库里影片上署过的 (可能更晚才改) 不走这条.
4. minnano 与另一个来源组的资料站主名是同一写法 (第 2 条的护栏照查): avbase 按展示名找到了另一位 / 没有结果时靠它.
   两站的主名也会停在旧名, 所以排在能看出先后的依据之后; avbase 快照没看过作品时同第 2 条, 不走.
5. sougouwiki 页面跳转到的页面名 (``ActorMetadata.current_name``).

第 3 条以当前展示名为输入, 但只会从旧名走到新名: 结果与展示名无关, 展示名只决定证据够不够.

纯函数, 不读库. 调用方: ``handlers/actor_stage_name.py::StageNameUpdater.apply``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..crawlers.actor import ActorMetadata
from ..enums import SiteName
from ..utils.name_key import match_key
from .actor_identity import source_group
from .film_name_credits import NameCredit, newest_credit

__all__ = ["SOUGOUWIKI_BASIS", "CurrentName", "decide_current_name"]

SOUGOUWIKI_BASIS = "sougouwiki 记载的最新艺名"


@dataclass(frozen=True)
class CurrentName:
    name: str
    basis: str
    """依据, 写进改名 / 合并的审核记录."""


def decide_current_name(
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    display: str = "",
    official_names: Sequence[str] = (),
    credits: Sequence[NameCredit] = (),
) -> CurrentName | None:
    """按模块说明的顺序定最新艺名; ``snapshots``: 可信的站点快照 (站 -> 快照, 不含 sougouwiki), ``sougouwiki``: 这次的 sougouwiki 结果.

    ``display`` / ``official_names``: 当前展示名与官方出演者栏给这位演员署过的名字 (含括号里的写法), 用于第 2、4 条的两道护栏; ``display`` 为空不查.
    ``credits``: 库里影片对她的署名 (第 3 条)."""
    avbase = snapshots.get(str(SiteName.AVBASE))
    if avbase is not None and avbase.current_name_basis:
        reason = avbase.current_name_basis
        if avbase.current_name:
            site = _vouching_site(avbase.current_name, snapshots, sougouwiki)
            if site is not None:
                return CurrentName(avbase.current_name, f"{reason}, {site} 也记着这个名字")
            reason = f"avbase 署名「{avbase.current_name}」别的资料站都没记载"
        minnano = snapshots.get(str(SiteName.MINNANO))
        if (
            minnano is not None
            and minnano.name
            and avbase.name
            and match_key(minnano.name) == match_key(avbase.name)
            and _main_name_is_safe(display, official_names, minnano, avbase)
        ):
            return CurrentName(avbase.name, f"minnano 与 avbase 的主名一致 ({reason})")
    current = (sougouwiki.current_name or "").strip() if sougouwiki is not None else ""
    if (newest := newest_credit(credits, [display, current], [m.name or "" for m in snapshots.values()])) is not None:
        return CurrentName(newest.name, newest.basis)
    if (
        (avbase is None or avbase.current_name_basis)
        and (pair := _agreeing_pages(snapshots)) is not None
        and _main_name_is_safe(display, official_names, pair[0], pair[2])
    ):
        return CurrentName(pair[0].name or "", f"minnano 与 {pair[1]} 的主名一致")
    return CurrentName(current, SOUGOUWIKI_BASIS) if current else None


def _agreeing_pages(snapshots: Mapping[str, ActorMetadata]) -> tuple[ActorMetadata, str, ActorMetadata] | None:
    """第 4 条: minnano 的页面, 与它主名相同的另一个来源组的站和页面. 维基一组 (含 avbase) 不算: avbase 归第 1、2 条, 维基的条目名多是出道时的名字."""
    minnano = snapshots.get(str(SiteName.MINNANO))
    if minnano is None or not minnano.name:
        return None
    skipped = {source_group(str(SiteName.MINNANO)), source_group(str(SiteName.AVBASE))}
    for site, page in snapshots.items():
        if source_group(site) not in skipped and page.name and match_key(page.name) == match_key(minnano.name):
            return minnano, site, page
    return None


def _main_name_is_safe(display: str, official_names: Sequence[str], *pages: ActorMetadata) -> bool:
    """第 2、4 条的护栏: 展示名在两站任一页面的别名 (含主名 / 现名) 里, 且官方出演者栏没署展示名; ``display`` 为空不查."""
    shown = match_key(display)
    if not shown:
        return True
    if any(match_key(page.name) == shown for page in pages):
        return True  # (fork, 审计 P2) 展示名本身就是两站一致的主名: 不改名, 不受官方署名与别名护栏影响 (否则 f(A)=B 而 f(B)=A, 每算一遍翻一次)
    if any(match_key(n) == shown for n in official_names):
        return False
    return any(match_key(n) == shown for page in pages for n in (page.name, page.current_name, *page.aliases) if n)


def _vouching_site(name: str, snapshots: Mapping[str, ActorMetadata], sougouwiki: ActorMetadata | None) -> str | None:
    """与 avbase 不同来源组、页面上也记着 ``name`` 的站 (先看库里的可信快照, 再看这次的 sougouwiki 结果); 没有时 ``None``."""
    key = match_key(name)
    avbase_group = source_group(str(SiteName.AVBASE))
    pages = [(site, meta) for site, meta in snapshots.items() if source_group(site) != avbase_group]
    if sougouwiki is not None:
        pages.append((str(SiteName.SOUGOUWIKI), sougouwiki))
    for site, meta in pages:
        if key in {match_key(n) for n in (meta.name, meta.current_name, *meta.aliases) if n}:
            return site
    return None
