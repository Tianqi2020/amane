"""(fork) 外部编号写回: 各采用页给的值不同时按独立来源组计票, 不再是「资料来源顺序里排前面的先占」.

同一个编号的不同写法 (整条网址 / 裸编号 / 大小写) 按 ``actor_dup.normalize_id`` 算一个值. 得票多的胜; 同一来源组内打平时保留库里现值.
(用户 12-30) **不同来源组打平时不采用编号** (网址照留): 库里没有的不写; 库里现值只靠只凭名字采用的页撑着的撤下 (``tie_unadopted``);
库里现值有核对通过的页给着的, 说不出错在哪, 原样留着.
胜出值与库里现值是同一个编号时保留库里原来的字符串 (不为改格式而改); 新写入的按项目现有写法存 (见 ``stored_form``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..parsing.actor_name import year_marked_base
from ..utils.name_key import match_key
from .actor_dup import normalize_id
from .actor_identity import source_group
from .actor_site_ids import credit_parts

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from ..crawlers.actor import ActorMetadata
    from .actor import AggregatedActor

__all__ = ["is_foreign_page", "pick_provider_id", "settle_provider_ids", "stored_form", "tie_unadopted"]

_BARE_KEYS = frozenset({"wikidata", "imdb", "tmdb", "twitter", "instagram"})
"""库里按裸编号 / 用户名存的键. 别的键照页面原样 (minnano 项目里存整条网址; iafd 等的网址最后一段不是编号)."""

_STASH_BOXES = frozenset({"javstash", "stashdb"})
"""编号计票里算一个来源: 两个 stash-box 库互相照抄外部链接 (开发库里两边都给的编号九成七相同), 当两票会压过另一组的正确值."""


def _id_group(site: str) -> str:
    return "stashbox" if site in _STASH_BOXES else source_group(site)


def stored_form(key: str, raw: str) -> str:
    """新写入库的字符串: ``_BARE_KEYS`` 从网址里取出编号, 大小写照页面原样 (wikidata 的 ``Q`` 大写)."""
    text = raw.strip()
    norm = normalize_id(key, text)
    if key not in _BARE_KEYS or norm is None:
        return text
    if key == "wikidata" and norm.startswith("q"):
        return norm.upper()
    path = text.split("?", 1)[0].split("#", 1)[0]
    at = path.casefold().rfind(norm)
    return path[at : at + len(norm)] if at >= 0 else text


def _tally(
    key: str, claims: Mapping[str, str], stored: str | None, backing: Mapping[str, str] | None
) -> tuple[dict[str, set[str]], dict[str, str], str | None]:
    """归一值 -> 投给它的来源组; 归一值 -> 页面原值; 库里现值归一后的值."""
    groups: dict[str, set[str]] = {}
    first: dict[str, str] = {}
    for site, raw in claims.items():
        if (norm := normalize_id(key, raw)) is None:
            continue
        groups.setdefault(norm, set()).add(_id_group(site))
        first.setdefault(norm, raw)
    kept = normalize_id(key, stored)
    if groups and kept is not None:
        spoken = set().union(*groups.values())
        for site, raw in (backing or {}).items():
            if normalize_id(key, raw) == kept and _id_group(site) not in spoken:
                groups.setdefault(kept, set()).add(_id_group(site))
    return groups, first, kept


def _leaders(groups: Mapping[str, set[str]]) -> list[str]:
    best = max(len(g) for g in groups.values())
    return [norm for norm, g in groups.items() if len(g) == best]


_MANY_ACCOUNTS = frozenset({"twitter", "instagram"})
"""(fork) 一人常有几个账号的键 (同 ``actor_identity.CHECKED_ID_KEYS`` 的说明): 两个值不同不算矛盾."""


def tie_unadopted(
    key: str,
    claims: Mapping[str, str],
    stored: str | None,
    backing: Mapping[str, str] | None = None,
    vouched: Collection[str] = (),
) -> bool:
    """(用户 12-30) 不同来源组打平, 这个编号不采用: 库里没有值, 或现值在打平的几方里却没有一个核对通过的页给着它 (只凭名字写进的).

    现值有核对通过的页给着、或不在打平的几方里 (这次没有页面说它错) 的为假. 社交账号 (``_MANY_ACCOUNTS``) 有现值时一律为假.
    ``vouched``: ``backing`` 里带着她唯一 DMM 署名编号的页所在站, 它们给的值不算「只凭名字」.
    """
    groups, first, kept = _tally(key, claims, stored, backing)
    if not groups:
        return False
    top = _leaders(groups)
    if len(top) < 2 or len(set().union(*(groups[n] for n in top))) < 2:
        return False
    if stored is None:
        return True
    if key in _MANY_ACCOUNTS:
        return False
    held = {normalize_id(key, raw) for site, raw in (backing or {}).items() if site in vouched}
    return kept in top and kept not in first and kept not in held


def pick_provider_id(
    key: str,
    claims: Mapping[str, str],
    stored: str | None,
    backing: Mapping[str, str] | None = None,
    vouched: Collection[str] = (),
) -> str | None:
    """``claims`` 是 站点 -> 该站给的值, 按资料来源顺序. 没有一个读得出编号时给 ``None`` (调用方照旧处理);
    不同来源组打平、不采用时也给 ``None`` (``tie_unadopted``, 调用方要先问它).

    ``backing`` 是全部采用页给的值, 含只凭名字采用、不写编号的页面 (``actor_identity.weak_sites``): 它们只给库里现值记票,
    不让别的值进库. 所在来源组已经由核对通过的页给了别的值时, 名字页这一票也不算 (同组不能两头记票).
    """
    groups, first, kept = _tally(key, claims, stored, backing)
    if not groups or tie_unadopted(key, claims, stored, backing, vouched):
        return None
    top = _leaders(groups)
    if stored is not None and kept is not None and (kept in top or len(top) > 1):
        return stored
    return stored_form(key, first[top[0]])


def _name_keys(names: Collection[str]) -> set[str]:
    return {key for name in names for part in credit_parts(year_marked_base(name) or name) if (key := match_key(part))}


def is_foreign_page(page: ActorMetadata | None, stored: str | None, own_names: Collection[str]) -> bool:
    """(fork, Q529) 按库里女优编号 ``stored`` 取到的 DMM 女优页, 页上的名字 (含旧名与读音) 没有一个是她的名字或别名: 这个编号是别人的."""
    if page is None or (kept := normalize_id("fanza", stored)) is None:
        return False
    if normalize_id("fanza", page.provider_ids.get("fanza")) != kept:
        return False
    theirs = _name_keys([page.name or "", *page.aliases])
    return bool(theirs) and not theirs & _name_keys(own_names)


def settle_provider_ids(
    merged: AggregatedActor,
    fetched: AggregatedActor,
    current: AggregatedActor,
    adopted: Mapping[str, ActorMetadata | None] | None = None,
    unadopted: set[str] | None = None,
    signed: Collection[str] = (),
    fanza_fix: str | None = None,
) -> AggregatedActor:
    """按 ``fetched.id_claims`` (本次可写编号的页给的值) 与 ``current`` (库内现值) 定 ``merged.provider_ids``; 只动本次有页面给值的键.

    ``adopted`` 是本次全部采用页 (``Resolution.kept``). ``unadopted`` 收下因不同来源组打平而不采用的键 (``fix_profile`` 据此记撤销记录).
    ``signed`` 是她的 DMM 女优编号 (``get_actor_dmm_ids``); 只有一个时, 带着它的名字页不算「只凭名字」.
    ``fanza_fix``: 已查实库里女优编号是别人的 (``is_foreign_page``) 时换成的号 (Q529). 没查实时一律不因署名对不上而改号:
    演员改名、重复登记会有几个都是她本人的官方号, 库里存哪一个都不算错.
    """
    ids = dict(merged.provider_ids)
    official = set(signed) if len(signed) == 1 else set()
    vouched = {
        site
        for site, meta in (adopted or {}).items()
        if meta and normalize_id("fanza", meta.provider_ids.get("fanza")) in official
    }
    for key, claims in fetched.id_claims.items():
        if key not in fetched.provider_ids:
            continue
        backing = {
            site: meta.provider_ids[key] for site, meta in (adopted or {}).items() if meta and key in meta.provider_ids
        }
        if tie_unadopted(key, claims, current.provider_ids.get(key), backing, vouched):
            ids.pop(key, None)
            if unadopted is not None:
                unadopted.add(key)
            continue
        if value := pick_provider_id(key, claims, current.provider_ids.get(key), backing, vouched):
            ids[key] = value
    if fanza_fix:
        ids["fanza"] = fanza_fix
    for key, value in ids.items():  # 不经计票新写入的 (别的路径带进来的页面原值) 同样按现有写法存
        if value != current.provider_ids.get(key):
            ids[key] = stored_form(key, value)
    return merged.model_copy(update={"provider_ids": ids})
