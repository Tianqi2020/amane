"""(fork) 演员的最新艺名: 不只看 sougouwiki 的页面跳转 (页面名多半停在旧名), 先看 avbase 逐部作品的署名.

依次 (``decide_current_name``):

1. avbase 演员页原创单体作品最新一部的署名 (``crawlers/actor/avbase_credits.py``, 结果在 avbase 快照的
   ``current_name`` / ``current_name_basis``).
2. avbase 看过作品却定不下时 (没有原创作品 / 两个名字并用): minnano 与 avbase 的主名是同一写法就用它.
   avbase 快照没看过作品 (旧格式, 没有 ``current_name_basis``) 时不走这条: 主名可能早已改过, 不能用旧快照把已经按作品定下的名字改回去.
3. sougouwiki 页面跳转到的页面名 (``ActorMetadata.current_name``).

纯函数, 不读库. 调用方: ``handlers/actor_stage_name.py::StageNameUpdater.apply``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ..crawlers.actor import ActorMetadata
from ..enums import SiteName
from ..utils.name_key import match_key

__all__ = ["SOUGOUWIKI_BASIS", "CurrentName", "decide_current_name"]

SOUGOUWIKI_BASIS = "sougouwiki 记载的最新艺名"


@dataclass(frozen=True)
class CurrentName:
    name: str
    basis: str
    """依据, 写进改名 / 合并的审核记录."""


def decide_current_name(snapshots: Mapping[str, ActorMetadata], sougouwiki: ActorMetadata | None) -> CurrentName | None:
    """按模块说明的顺序定最新艺名; ``snapshots``: 可信的站点快照 (站 -> 快照), ``sougouwiki``: 这次的 sougouwiki 结果."""
    avbase = snapshots.get(str(SiteName.AVBASE))
    if avbase is not None and avbase.current_name_basis:
        if avbase.current_name:
            return CurrentName(avbase.current_name, avbase.current_name_basis)
        minnano = snapshots.get(str(SiteName.MINNANO))
        if minnano is not None and minnano.name and avbase.name and match_key(minnano.name) == match_key(avbase.name):
            return CurrentName(avbase.name, f"minnano 与 avbase 的主名一致 ({avbase.current_name_basis})")
    current = (sougouwiki.current_name or "").strip() if sougouwiki is not None else ""
    return CurrentName(current, SOUGOUWIKI_BASIS) if current else None
