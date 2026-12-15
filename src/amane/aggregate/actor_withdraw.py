"""(fork) 站点被判不可信之后, 回撤它此前写进演员档案的别名与字段 (台账 Q181 / PR 206 的存量与重刮后续).

``actor_identity.resolve_site_results`` 只管「这次合并用不用这个站」: 被判 ``HELD`` / ``SUSPECT`` / ``FOREIGN`` / ``UNCHECKED``
的站这次不写任何东西, 但它**此前** (旧规则下被采用时) 写进 ``actor_aliases`` 与 ``Actor.field_sources`` 的内容仍留在库里,
且别名会反过来替这些页面作证. 本模块只做计划 (纯函数, 不读库): 哪些别名、哪些字段要回撤, 字段回退到什么;
执行靠 ``Repository.apply_actor_corrections`` (原值与依据记在 ``actor_corrections``, 可按批次还原).

别名只在「所有列过它的来源站都不可信」时回撤: 没有站点列过它 (手工、旧 NFO 带来的) 的不动, 旧 NFO 不当证据也不当回撤依据.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..crawlers.actor import ActorMetadata
from ..enums import ActorField, ActorGender
from .actor_identity import SiteStatus, identity_key, known_name_origins

__all__ = [
    "UNTRUSTED_STATUSES",
    "WITHDRAW_FIELDS",
    "AliasWithdrawal",
    "FieldWithdrawal",
    "WithdrawPlan",
    "plan_withdrawal",
]

UNTRUSTED_STATUSES: frozenset[str] = frozenset(
    {SiteStatus.HELD.value, SiteStatus.SUSPECT.value, SiteStatus.FOREIGN.value, SiteStatus.UNCHECKED.value}
)
"""整条不用的处置; 这些站此前写进库里的内容要撤回."""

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
)
"""能回撤的标量 / 文本字段. ``image_urls`` 是多来源列表, 不在此列 (头像另有占位与来源裁决)."""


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
    new_value: str | int | None
    """性别写枚举值 (``female`` ...)."""
    new_site: str | None
    """回退到的可信来源; ``None`` = 清空 (没有别的可信来源给值)."""


@dataclass
class WithdrawPlan:
    aliases: list[AliasWithdrawal] = field(default_factory=list)
    fields: list[FieldWithdrawal] = field(default_factory=list)
    skipped_locked: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.aliases or self.fields)


def _fallback(
    name: str, kept: Mapping[str, ActorMetadata], order: Sequence[str]
) -> tuple[str | int | None, str | None]:
    """可信来源里按资料来源顺序第一个给了值的 (值, 站)."""
    ordered = [s for s in order if s in kept] + [s for s in kept if s not in order]
    for site in ordered:
        value = getattr(kept[site], name, None)
        if isinstance(value, ActorGender):
            value = None if value is ActorGender.UNKNOWN else value.value
        if isinstance(value, (str, int)) and value != "":
            return value, site
    return None, None


def plan_withdrawal(
    *,
    display_name: str,
    aliases: Iterable[str],
    field_sources: Mapping[str, str],
    values: Mapping[str, object | None],
    untrusted_sites: Collection[str],
    snapshots: Mapping[str, ActorMetadata],
    kept: Mapping[str, ActorMetadata] | None = None,
    order: Sequence[str] = (),
    locked: Collection[ActorField] = (),
) -> WithdrawPlan:
    """回撤计划.

    ``untrusted_sites``: 判定为整条不用的站 (本次核对结论, 本次不在场的站取上次的判定记录).
    ``snapshots``: 站点结果 (本次结果盖在库里存的快照上), 用来认别名出自哪些站.
    ``kept``: 本次被采用的站点结果, 字段回退到其中第一个给值的; 没有就清空 (性别例外: 保留原值, 只撤来源记录).
    ``values``: 演员当前的字段值 (只用来记原值与跳过已是目标值的项).
    """
    bad = set(untrusted_sites)
    plan = WithdrawPlan()
    if not bad:
        return plan
    kept = kept or {}
    display_key = identity_key(display_name) if display_name else ""
    alias_locked = ActorField.ALIASES in locked

    names = [a for a in aliases if a and a != display_name and identity_key(a) != display_key]
    origins = known_name_origins(names, snapshots)
    for name in names:
        sites = origins.get(name, frozenset())
        if not sites or not sites <= bad:
            continue  # 没有站点列过 (手工) 或还有可信的站列着: 不动
        if alias_locked:
            plan.skipped_locked.append(f"别名:{name}")
            continue
        plan.aliases.append(AliasWithdrawal(name, tuple(sorted(sites))))

    for fname in WITHDRAW_FIELDS:
        site = field_sources.get(fname)
        if site is None or site not in bad:
            continue
        if ActorField(fname) in locked:
            plan.skipped_locked.append(fname)
            continue
        value, new_site = _fallback(fname, kept, order)
        old = values.get(fname)
        if fname == "gender" and value is None:
            # 性别决定哪些站能查 (见 ``crawlers.actor.filter_sites_for_gender``), 没有可信来源给值时保留原值、只撤来源记录.
            value = old.value if isinstance(old, ActorGender) else ActorGender.UNKNOWN.value
        plan.fields.append(FieldWithdrawal(fname, old, site, value, new_site))
    return plan
