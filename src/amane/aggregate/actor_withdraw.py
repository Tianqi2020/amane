"""(fork) 站点被判不可信之后, 回撤它此前写进演员档案的别名与字段 (台账 Q181 / PR 206 的存量与重刮后续).

``actor_identity.resolve_site_results`` 只管「这次合并用不用这个站」: 被判 ``HELD`` / ``SUSPECT`` / ``FOREIGN`` / ``UNCHECKED``
的站这次不写任何东西, 但它**此前** (旧规则下被采用时) 写进 ``actor_aliases`` 与 ``Actor.field_sources`` 的内容仍留在库里,
且别名会反过来替这些页面作证. 本模块只做计划 (纯函数, 不读库): 哪些别名、哪些字段要回撤, 字段回退到什么;
执行靠 ``Repository.apply_actor_corrections`` (原值与依据记在 ``actor_corrections``, 可按批次还原).

别名只在「所有列过它的来源站都不可信」时回撤: 没有站点列过它 (手工、旧 NFO 带来的) 的不动, 旧 NFO 不当证据也不当回撤依据.

**哪些站的内容才撤** (2026-12-15 数据安全审后收窄: 副本预演里 408 条别名约 380 条其实是同一个人的合法别名, 如 javdb 页主名是中文译名):

- ``FOREIGN`` / ``SUSPECT`` (有「不是同一人」的正面证据): 照撤;
- ``HELD`` / ``UNCHECKED`` (只是没有佐证, 不等于错人): 同时满足两条才撤 ——
  ① 这个站的页面与任何可信站之间, 除展示名以外没有共同名字 (有共同名字说明页面多半就是这个人);
  ② 展示名是多人共用的短名 (同 PR 225 艺名合并的口径 ``alias_is_shared``): 否则页面主名只是译名 / 异体写法, 没理由当别人.
- 用户认定可信的站 (``actor_trusted_sites``) 调用方已从 ``untrusted`` 里去掉, 永不回撤.

(fork) 上面的收窄只管别名. **字段** (含头像) 的来源站本次整条不用 (任何处置) 时一律回退: 按当前规则这个站的值不会被写进来,
留着就与重新刮一遍的结果不一致; 回退到本次被采用的来源, 没有就清空 (锁定的除外), 原值可按批次还原.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..crawlers.actor import ActorMetadata
from ..enums import ActorField, ActorGender
from .actor_dup import normalize_id
from .actor_identity import SiteStatus, identity_key, known_name_origins

__all__ = [
    "POSITIVE_EVIDENCE_STATUSES",
    "UNTRUSTED_STATUSES",
    "WITHDRAW_FIELDS",
    "AliasWithdrawal",
    "FieldWithdrawal",
    "ProviderIdWithdrawal",
    "WithdrawPlan",
    "plan_withdrawal",
    "unsupported_ids",
]

UNTRUSTED_STATUSES: frozenset[str] = frozenset(
    {
        SiteStatus.HELD.value,
        SiteStatus.SUSPECT.value,
        SiteStatus.FOREIGN.value,
        SiteStatus.UNCHECKED.value,
        SiteStatus.UNUSED.value,
    }
)
"""整条不用的处置; 这些站此前写进库里的内容才可能撤回 (撤不撤还要看下面的证据口径)."""

POSITIVE_EVIDENCE_STATUSES: frozenset[str] = frozenset({SiteStatus.FOREIGN.value, SiteStatus.SUSPECT.value})
"""有「不是同一人」的正面证据 (作品零重合 / 孤立且与独立来源冲突): 照撤. HELD / UNCHECKED 只是没有佐证."""

WITHDRAW_FIELDS: tuple[str, ...] = (
    "birthday",
    "height",
    "bust",
    "waist",
    "hip",
    "cup",
    "birthplace",
    "overview",
    "tagline",
    "gender",
    "image_urls",
)
"""能回撤的字段. ``image_urls`` 整份按来源站回退."""


@dataclass(frozen=True)
class AliasWithdrawal:
    name: str
    sites: tuple[str, ...]
    """列过这个别名的站 (全部不可信)."""


@dataclass(frozen=True)
class FieldWithdrawal:
    field: str
    old_value: object | None
    old_site: str
    new_value: str | int | list[str] | None
    """性别写枚举值 (``female`` ...); 头像是地址列表."""
    new_site: str | None
    """回退到的可信来源; ``None`` = 清空 (没有别的可信来源给值)."""


@dataclass(frozen=True)
class ProviderIdWithdrawal:
    """(fork) 外部编号 (``Actor.provider_ids`` 的一项): 只有整条不用的站的页面给过它, 被采用的站都没给."""

    key: str
    value: str
    sites: tuple[str, ...]


@dataclass
class WithdrawPlan:
    aliases: list[AliasWithdrawal] = field(default_factory=list)
    fields: list[FieldWithdrawal] = field(default_factory=list)
    provider_ids: list[ProviderIdWithdrawal] = field(default_factory=list)
    skipped_locked: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.aliases or self.fields or self.provider_ids)


def _fallback(
    name: str, kept: Mapping[str, ActorMetadata], order: Sequence[str]
) -> tuple[str | int | list[str] | None, str | None]:
    """可信来源里按资料来源顺序第一个给了值的 (值, 站)."""
    ordered = [s for s in order if s in kept] + [s for s in kept if s not in order]
    for site in ordered:
        value = getattr(kept[site], name, None)
        if isinstance(value, ActorGender):
            value = None if value is ActorGender.UNKNOWN else value.value
        if isinstance(value, list):
            urls = [v for v in value if isinstance(v, str) and v]
            if urls:
                return urls, site
            continue
        if isinstance(value, (str, int)) and value != "":
            return value, site
    return ([] if name == "image_urls" else None), None


def _page_keys(meta: ActorMetadata) -> set[str]:
    return {identity_key(n) for n in (meta.name, *meta.aliases) if n}


def _qualifying_sites(
    untrusted: Mapping[str, str],
    snapshots: Mapping[str, ActorMetadata],
    display_key: str,
    *,
    display_shared: bool,
) -> set[str]:
    """不可信站里内容真该撤的 (口径见模块说明)."""
    trusted_keys: set[str] = set()
    for site, meta in snapshots.items():
        if site not in untrusted:
            trusted_keys |= _page_keys(meta)
    out: set[str] = set()
    for site, status in untrusted.items():
        if status in POSITIVE_EVIDENCE_STATUSES:
            out.add(site)
            continue
        meta = snapshots.get(site)
        if meta is None or not display_shared:
            continue
        if not ((_page_keys(meta) - {display_key}) & trusted_keys):
            out.add(site)
    return out


def plan_withdrawal(
    *,
    display_name: str,
    aliases: Iterable[str],
    field_sources: Mapping[str, str],
    values: Mapping[str, object | None],
    untrusted: Mapping[str, str],
    snapshots: Mapping[str, ActorMetadata],
    kept: Mapping[str, ActorMetadata] | None = None,
    order: Sequence[str] = (),
    locked: Collection[ActorField] = (),
    display_shared: bool = False,
    provider_ids: Mapping[str, str] | None = None,
    blocked_aliases: Collection[str] = (),
    archived_ids: Mapping[str, Mapping[str, str]] | None = None,
    unproven: Collection[str] = (),
    keep_id_sites: Collection[str] = (),
    keep_image_sites: Collection[str] = (),
) -> WithdrawPlan:
    """回撤计划.

    ``unproven``: (fork) 只因依据不够判不用、没有反证的站 (``Resolution.lacking_sites``): 字段值与编号不撤, 别名照旧.

    ``keep_image_sites``: (fork) 网址照留的未采用站: 头像来源记着它们的不整份回退 (头像跟网址走).

    ``keep_id_sites``: (fork) 待审、没有反证、库里网址照留的站: 只是编号不撤 (编号跟网址走).

    ``untrusted``: 判定为整条不用的站 -> 处置 (本次核对结论, 本次不在场的站取上次的判定记录); 用户认定可信的站不在其中.
    ``display_shared``: 展示名是多人共用的短名 (``alias_is_shared``), HELD / UNCHECKED 的站要它为真才撤别名 (字段不看).
    ``snapshots``: 站点结果 (本次结果盖在库里存的快照上), 用来认别名出自哪些站.
    ``kept``: 本次被采用的站点结果, 字段回退到其中第一个给值的; 没有就清空 (性别例外: 保留原值, 只撤来源记录).
    ``values``: 演员当前的字段值 (记原值).
    ``blocked_aliases``: (fork, 用户 12-21 第 2 轮) 本次写入前被拦下的别名 (另一位演员的展示名、生日与强来源差 5 年以上的页面的主名, 见
    ``handlers/actor_scrape._clean_aliases``): 库里有、又是站点列过的照撤 (手工加的不动). 第 1 轮的「只有弱页面列过的别名也撤」已取消.
    ``provider_ids``: 演员当前的外部编号; 给过它的页面全是整条不用的站、被采用的站都没给的撤 (同字段口径, 不受别名收窄).
    ``archived_ids``: (审查第 3 轮) 编号键 -> {归一后的值: 归档里给过它的站}; 现存快照都没给过的编号, 归档证明是站点写进来的才清, 否则 (手填、来历不明) 不动.
    """
    plan = WithdrawPlan()
    if not untrusted and not blocked_aliases:
        return plan
    kept = kept or {}
    display_key = identity_key(display_name) if display_name else ""
    bad = _qualifying_sites(untrusted, snapshots, display_key, display_shared=display_shared)
    blocked = {key for name in blocked_aliases if (key := identity_key(name))}
    alias_locked = ActorField.ALIASES in locked

    names = [a for a in aliases if a and a != display_name and identity_key(a) != display_key]
    origins = known_name_origins(names, snapshots)
    for name in names:
        sites = origins.get(name, frozenset())
        if not sites or not (sites <= bad or identity_key(name) in blocked):
            continue  # 没有站点列过 (手工) 或还有可信的站列着、又没被拦: 不动
        if alias_locked:
            plan.skipped_locked.append(f"别名:{name}")
            continue
        plan.aliases.append(AliasWithdrawal(name, tuple(sorted(sites))))

    for fname in WITHDRAW_FIELDS:
        site = field_sources.get(fname)
        if site is None or site not in untrusted or site in unproven:  # (fork) 字段不受别名那套收窄 (见模块说明)
            continue
        if fname == "image_urls" and site in keep_image_sites:  # (fork) 头像跟网址走
            continue
        old = values.get(fname)
        # 不比库里现值与这一页快照: 简介 / 出身地是译文, 头像是物化后的本地地址, 与快照原文本来就对不上; 值出自这个站
        # (``field_sources``) 就按当前规则不该留着, 不论是该站现在这一页还是以前另一页给的.
        if ActorField(fname) in locked:
            plan.skipped_locked.append(fname)
            continue
        value, new_site = _fallback(fname, kept, order)
        if fname == "gender" and value is None:
            # 性别决定哪些站能查 (见 ``crawlers.actor.filter_sites_for_gender``), 没有可信来源给值时保留原值、只撤来源记录.
            value = old.value if isinstance(old, ActorGender) else ActorGender.UNKNOWN.value
        plan.fields.append(FieldWithdrawal(fname, old, site, value, new_site))
    # 外部编号只在有整条不用的站时才撤 (弱页面只影响别名, 不触发编号回撤: 编号来自站点快照以外的来源很常见)
    spared = {*unproven, *keep_id_sites}
    plan.provider_ids = (
        _provider_id_withdrawals(
            provider_ids or {},
            {site: status for site, status in untrusted.items() if site not in spared},
            snapshots,
            kept,
            archived_ids or {},
            spared,
        )
        if untrusted
        else []
    )
    return plan


def unsupported_ids(current: Mapping[str, str], snapshots: Mapping[str, ActorMetadata]) -> dict[str, str]:
    """现存快照都没给过的外部编号: 键 -> 归一后的值."""
    return {
        key: norm
        for key, value in current.items()
        if (norm := normalize_id(key, value)) is not None
        and not any(normalize_id(key, meta.provider_ids.get(key)) == norm for meta in snapshots.values())
    }


def _provider_id_withdrawals(
    current: Mapping[str, str],
    untrusted: Mapping[str, str],
    snapshots: Mapping[str, ActorMetadata],
    kept: Mapping[str, ActorMetadata],
    archived: Mapping[str, Mapping[str, str]],
    unproven: Collection[str] = (),
) -> list[ProviderIdWithdrawal]:
    """(fork) 外部编号按归一后的值认出处: 给过它的快照全是整条不用的站, 被采用的站没有一个给同一个值 -> 撤.
    现存快照都没给过的: 归档的旧快照给过 (``archived``) 才是站点写进来的残留, 有被采用的来源时清掉; 归档也没有的 (手填、来历不明) 不动."""
    out: list[ProviderIdWithdrawal] = []
    for key, value in current.items():
        norm = normalize_id(key, value)
        if norm is None:
            continue
        sites = {site for site, meta in snapshots.items() if normalize_id(key, meta.provider_ids.get(key)) == norm}
        if any(normalize_id(key, meta.provider_ids.get(key)) == norm for meta in kept.values()):
            continue
        if not sites:
            if kept and (site := archived.get(key, {}).get(norm)) and site not in unproven:
                out.append(ProviderIdWithdrawal(key, value, (site,)))
            continue
        if not sites <= untrusted.keys():
            continue
        out.append(ProviderIdWithdrawal(key, value, tuple(sorted(sites))))
    return out
