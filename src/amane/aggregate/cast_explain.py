"""(fork) 演员表改动的原因 (Q336): 把聚合结果上已有的信号对成原因码与中文一句话, 只描述程序的理由, 不改名单、不加标记.

**负责: S2 依据与解释** (``CastSignals`` / ``Explanation`` 与两张对照表已定, 函数体由 S2 实现; 分工见 ``lineage/cast_changes.py`` 顶部).

信号 (``CastSignals``) 有两种来法, 解释器只认这一个结构:

- 实时 (刮削 / 离线重算预览): ``signals_from_result(AggregateResult, ...)``, 刮削处 (S3) 另把反证缺口 (``costar_coverage_gaps``) 交进来;
- 补记 (S4): 按当时的任务结果、重算 detail、共演记录、快照重建出同一结构, 再调 ``annotate_all``.

规则 (S2 照这个顺序实现, 依据写进 ``signal`` / ``listings`` / ``pages`` / ``counter``):

- 加人: 用户采纳过 (``adopted``) → ``costar_adopted``; 共演条目 ``ADOPTED`` → 按 ``COSTAR_ADD_REASONS``; 合并警告 ``official_cast_added`` → ``official_cast``;
  在 ``agreed_cast`` 里 → ``agreed_cast``; 来源写法与名单写法不同、靠别名对上 → ``alias_mapped``; 两个以上独立组 → ``multi_source``;
  一个组 → ``single_source``.
- 删人: 用户撤回 (``revoked``) → ``costar_revoked``; ``field_notes['actors']`` 里男优去掉 → ``male_removed``; 合并警告 ``short_name_held`` /
  ``official_count_held`` / ``short_duplicate`` / ``simplified_name`` → 同名原因码 (后两个归 ``merged_duplicate``); 共演条目 ``PENDING`` / ``WITHDRAWN``
  → 按 ``COSTAR_REMOVE_REASONS``; 有反证缺口 → ``page_counter``; 列她的来源都被判成另一部片 → ``identity_excluded_source``;
  没有任何来源再列她 → ``no_source_lists``.
- 改名 / 改连接: 由写入路径给 (``ORIGIN_REASONS`` 与 ``annotate_cast``), 刮削路径里出现时按加人 / 删人的信号解释.
- 对不上任何一条 → ``unexplained`` (``signal`` 写看过哪些信号); 不用于「依据未留存」(那是补记的 ``evidence_lost``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from ..lineage.cast_changes import CastChange, CastEvidence, CoverageGap, Reason

if TYPE_CHECKING:
    from .models import AggregateResult


COSTAR_ADD_REASONS: Final[Mapping[str, Reason]] = {
    "profile_backed": Reason.PROFILE_BACKED,
    "actor_pages": Reason.PROFILE_BACKED,
    "identity_confirmed": Reason.PROFILE_BACKED,
    "list_backed": Reason.PROFILE_BACKED,
    "approved": Reason.COSTAR_ADOPTED,
    "single_source_no_conflict": Reason.SINGLE_SOURCE,
    "title_named": Reason.SINGLE_SOURCE,
    "wiki_listed": Reason.SINGLE_SOURCE,
    "unverified_credit": Reason.ALIAS_MAPPED,
    "identity_ambiguous": Reason.MULTI_SOURCE,
}
"""共演条目 ``ADOPTED`` 的 ``reason`` (``aggregate.rescue.CostarReason``) → 加人原因码; 原值照抄进 ``signal``. 没有 reason 的 ``ADOPTED`` 是两个以上
独立组 (``multi_source``). 草案, S2 逐条核对 ``CostarReason`` 的说明后可以改, 改了在提交说明里写理由."""

COSTAR_REMOVE_REASONS: Final[Mapping[str, Reason]] = {
    "single_source": Reason.SINGLE_SOURCE_SCREENED,
    "era_mismatch": Reason.SINGLE_SOURCE_SCREENED,
    "same_seat": Reason.SINGLE_SOURCE_SCREENED,
    "count_mismatch": Reason.SINGLE_SOURCE_SCREENED,
    "reference_only": Reason.SINGLE_SOURCE_SCREENED,
    "ts_signal": Reason.SINGLE_SOURCE_SCREENED,
    "possible_rename": Reason.SINGLE_SOURCE_SCREENED,
    "identity_suspect": Reason.SINGLE_SOURCE_SCREENED,
    "identity_ambiguous": Reason.SINGLE_SOURCE_SCREENED,
    "previously_listed": Reason.SINGLE_SOURCE_SCREENED,
    "short_name": Reason.SHORT_NAME_HELD,
    "official_count_matched": Reason.OFFICIAL_COUNT_HELD,
    "page_counter": Reason.PAGE_COUNTER,
    "page_unverified": Reason.SINGLE_SOURCE_SCREENED,
    "page_unmatched": Reason.SINGLE_SOURCE_SCREENED,
    "before_debut": Reason.PAGE_COUNTER,
    "male_protected": Reason.MALE_REMOVED,
    "duplicate_suspect": Reason.MERGED_DUPLICATE,
    "same_person": Reason.MERGED_DUPLICATE,
    "replaced_by_full_name": Reason.MERGED_DUPLICATE,
    "official_complete": Reason.OFFICIAL_COUNT_HELD,
    "mirror_only": Reason.SINGLE_SOURCE_SCREENED,
    "mirror_unchecked": Reason.SINGLE_SOURCE_SCREENED,
    "other_film": Reason.IDENTITY_EXCLUDED_SOURCE,
    "no_longer_conflict": Reason.COSTAR_WITHDRAWN,
    "superseded": Reason.COSTAR_WITHDRAWN,
    "unrevoked": Reason.COSTAR_WITHDRAWN,
}
"""共演条目 ``PENDING`` / ``WITHDRAWN`` 的 ``reason`` → 删人原因码 (人原来在名单、这次因这条没进); 原值照抄进 ``signal``. 草案, 同上由 S2 核对."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CastSignals:
    """解释器的全部输入 (纯数据; 实时与补记两种来法都填成这个结构)."""

    evidence: Mapping[str, CastEvidence] = field(default_factory=dict)
    """名字 → 来源 (``AggregateResult.cast_evidence`` 或补记重建的)."""
    costars: Sequence[Mapping[str, Any]] = ()
    """共演条目 (``AggregateResult.costars`` 的格式: ``name`` / ``status`` / ``reason`` / ``sources`` / ``groups`` / ``written`` / ``basis``)."""
    merge_warnings: Sequence[str] = ()
    """演员合并警告 (``AggregateResult.warnings`` 里 ``前缀:名字`` 形式的: ``official_cast_added`` / ``official_count_held`` / ``short_name_held`` ...)."""
    field_notes: Sequence[str] = ()
    """``field_notes['actors']`` (清洗、男优去掉等)."""
    rescue_notes: Sequence[Mapping[str, Any]] = ()
    agreed_cast: Sequence[Sequence[str]] = ()
    counter: Mapping[str, Sequence[CoverageGap]] = field(default_factory=dict)
    """名字 → 反证缺口 (刮削处由 ``costar_coverage_gaps`` 取; 补记按当时有效的资料页快照算)."""
    excluded_sources: Sequence[str] = ()
    """被判成另一部片的来源键 (``AggregateResult.excluded_sources`` 的 ``site``)."""
    adopted: Sequence[str] = ()
    """用户在共演待审里采纳过的名字."""
    revoked: Sequence[str] = ()
    """用户撤回的名字."""
    same_person: Callable[[str, str], bool] | None = None
    """同一人判断 (实时取引擎的 ``_Matcher``, 补记取演员别名表); 缺省按 ``match_key`` 相同."""
    evidence_from: Sequence[str] = ()
    """这批信号的出处 (补记用: ``task_result:<号>@<出处>`` / ``recompute:<run_id>`` ...), 原样进每行的 ``evidence_from``."""


class Explanation(NamedTuple):
    """解释器的结论. 比方案的 ``(reason_code, reason_text)`` 多一个 ``signal`` (原始信号照抄), 供审核对照原因码是怎么来的."""

    reason: Reason
    text: str
    signal: str | None = None


def signals_from_result(
    result: AggregateResult,
    *,
    counter: Mapping[str, Sequence[CoverageGap]] | None = None,
    adopted: Sequence[str] = (),
    revoked: Sequence[str] = (),
    same_person: Callable[[str, str], bool] | None = None,
) -> CastSignals:
    """从聚合结果取信号 (S2 实现; 读 ``result.cast_evidence`` / ``costars`` / ``warnings`` / ``field_notes`` / ``rescue_notes`` / ``agreed_cast`` /
    ``excluded_sources``). 纯函数."""
    raise NotImplementedError("S2: aggregate/cast_explain.py::signals_from_result")


def explain(change: CastChange, signals: CastSignals) -> Explanation:
    """一条变动的原因码与中文一句话 (S2 实现; 文字用 ``lineage.cast_changes.render_reason_text``). 纯函数, 不改名单."""
    raise NotImplementedError("S2: aggregate/cast_explain.py::explain")


def annotate_all(changes: Sequence[CastChange], signals: CastSignals) -> list[CastChange]:
    """给每条变动补 ``reason`` / ``reason_text`` / ``signal`` / ``listings`` / ``pages`` / ``counter`` / ``evidence_from`` (``dataclasses.replace``),
    其余字段不动 (S2 实现). 补记 (S4) 直接用."""
    raise NotImplementedError("S2: aggregate/cast_explain.py::annotate_all")


def annotate_from_result(
    changes: Sequence[CastChange],
    *,
    result: AggregateResult,
    counter: Mapping[str, Sequence[CoverageGap]] | None = None,
    adopted: Sequence[str] = (),
    revoked: Sequence[str] = (),
    same_person: Callable[[str, str], bool] | None = None,
) -> list[CastChange]:
    """``signals_from_result`` + ``annotate_all`` (S2 实现). 刮削处用 ``functools.partial(annotate_from_result, result=..., counter=...)``
    当 ``CastWrite.annotate``, 只在 store 真要写时才调, 信号一批只建一次."""
    raise NotImplementedError("S2: aggregate/cast_explain.py::annotate_from_result")


__all__ = [
    "COSTAR_ADD_REASONS",
    "COSTAR_REMOVE_REASONS",
    "CastSignals",
    "Explanation",
    "annotate_all",
    "annotate_from_result",
    "explain",
    "signals_from_result",
]
