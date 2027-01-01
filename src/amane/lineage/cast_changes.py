"""(fork) 演员表改动的依据记录 (Q336): 每部片上每个人的每次加入 / 删出 / 改名 / 改连接 / 共演记录状态变化, 连同当时的依据, 只追加写进第二层 ``lineage.db``.

只描述程序 (或人) 当时的理由, 不改名单、不改判定、不加标记. 两张表:

- ``cast_changes``: 一部片上一个人的一次变动一行 (表结构见 ``CAST_CHANGE_COLUMNS``). 取代键 ``(metadata_id, person_key, track)``:
  每部片上每个人在每条轨道上的当前行是「现在为什么在 / 为什么不在」(``track=cast``) 或「共演记录现在为什么是这个状态」(``track=costar``),
  被取代的行是历史. 历史一律按 ``occurred_at`` 排, 不按 ``id``: 补记 (``certainty=reconstructed`` / ``unknown``) 是事后按时间插进去的.
- ``change_reviews``: Claude 线程逐条审过的改前改后清单导入后的结论 (``decided_by`` 是线程名, 不是用户决定), 与 ``cast_changes.triggered_by.rule_change_ids`` 对上.

两张表都带 ``number`` / ``variant`` / ``metadata_id``: 删除弃置片的数据 (``LineageStore.delete_film_records``) 时随片一起删, 与别的第二层表一致.

## 五路分工 (文件互不重叠; 细节见集成分支外的 split.md)

本文件 (骨架, 已实现并有测试): 数据类、常量、表结构、``person_key`` / ``event_key`` / ``diff_cast`` / ``change_to_row`` /
``decode_row`` / ``render_reason_text`` / ``ensure_cast_tables`` / ``record_cast_changes`` / ``record_change_reviews`` 与各读取函数.
之后的维护归 S1.

- **S1 记录底座**: ``lineage/trigger.py`` (实现)、``lineage/store.py`` (建表; ``record_judgment`` / ``record_changes`` 在同一事务里算前后差写本表;
  带锁的 ``record_cast_changes``)、``lineage/runtime.py`` (``flush_scope`` 算前后差; ``record_cast_changes`` 实现)、``lineage/guard.py``、
  ``lineage/recorder.py`` (演员行 ``derived_from`` 写全部支持站、index 0 写改前名单)、``lineage/trace.py`` (自检两项计数)、
  ``operator_context.py`` + ``api/middleware.py`` (把 ``X-Amane-Approval`` 原话带进上下文)、各 ``lineage_entry`` 仓库函数补 ``annotate_cast``
  (``db/repos/facet_helpers.py`` / ``locked_pending.py`` / ``metadata.py`` / ``actor_split.py`` / ``actor_unmerge.py`` / ``alias_reassign.py``,
  以及 ``handlers/facet_names_sync.py`` / ``facet_names_revert.py`` 里改到演员的).
- **S2 依据与解释**: ``aggregate/cast_evidence.py``、``aggregate/cast_explain.py`` (实现)、``aggregate/engine.py`` (导出 ``cast_evidence``)、
  ``aggregate/models.py`` (``AggregateResult.cast_evidence``).
- **S3 共演与刮削接线**: ``db/repos/costars.py`` (``_coverage_gaps`` 与读方法 ``costar_coverage_gaps``; 状态变化追加 ``costar_status`` 行)、
  ``reviews/rejudge/costar.py``、``handlers/scrape.py`` (改前 / 改后名单带演员 id, 交 ``CastWrite``; 触发; 新条目 basis; ``unexplained`` 警告)、
  ``handlers/scrape_sandbox.py`` (登记新读方法)、``handlers/rule_rerun.py`` / ``handlers/recompute.py`` / ``api/routes/recompute.py`` (``adopt_run_id``)、
  ``lineage/recompute.py`` (重算 detail 的 ``cast_changes`` 预览)、``handlers/models.py`` (骨架已加字段, 之后要改归 S3).
- **S4 补记**: 新 ``lineage/cast_backfill_sources.py`` (读取器: 备份发现与只读打开、跨现库 / 备份取任务、快照按时刻取有效版本、
  共演记录跨备份时间线、演员改名与更正记录; 已另派先做) 与新 ``lineage/cast_backfill.py`` (主流程)、``handlers/lineage_backfill.py`` (``steps``)、
  ``app/bootstrap.py`` / ``app/runtime.py`` (启动时排一次、处理器构造)、审核清单导入 (``change_reviews``).
- **S5 接口与界面**: ``api/routes/lineage.py``、``api/models/lineage.py`` (骨架已加模型)、``api/support/costars.py``、``api/models/costars.py``、
  前端 (``cast-changes-table.tsx`` 等)、中英 i18n、openapi 客户端、``docs/dev/lineage.md``.

## 反证缺口 (S3 实现, 写在这里供 S2 / S4 对齐)

``db/repos/costars.py``::

    @staticmethod
    def _coverage_gaps(
        accepted: Sequence[ActorIdentityRecord],
        raws: Mapping[int, dict[str, Any]],
        release: str | None,
        library_dates: Mapping[tuple[int, str], Sequence[str]],
        *,
        number: str | None = None,
    ) -> list[CoverageGap]: ...

- 判定与现行 ``_film_missing_in_covered_period`` 一字不变; 原函数保留为 ``bool(self._coverage_gaps(...))``, 由合同测试保证新旧等价.
  原函数遇到第一个缺口就返回, 新函数列出全部缺口 (``bool`` 结果相同).
- 每个缺口填 ``CoverageGap`` 的全部字段: ``high`` 取 min(快照取回日 → 身份记录的快照取回日 → 判定日, 库里能对上的最晚作品), ``high_basis`` 写
  实际取的是哪一个 (``HighBasis``); ``low`` / ``low_basis`` 同理 (``LowBasis``); ``neighbors`` 是作品表里与 ``number`` 同前缀、在本片两侧最近的已列番号
  (``number`` 为空时不算).
- 另加只读仓库方法 ``costar_coverage_gaps(ids_by_name, number, *, exclude_metadata_id=None) -> dict[str, tuple[CoverageGap, ...]]``
  (与 ``costar_identity_check`` 同一口径与同一批输入; 要登记进 ``handlers/scrape_sandbox.py`` 的 ``READ_METHODS``).
  ``costar_identity_check`` 的返回类型不变 (聚合按它判), 缺口另由刮削处对要记的人取.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from ..utils.name_key import match_key
from . import append_only as ao

if TYPE_CHECKING:
    import aiosqlite

# ---------------------------------------------------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------------------------------------------------


class ChangeKind(StrEnum):
    """一行记的是哪种变动 (``cast_changes.change``)."""

    ADDED = "added"
    """改后名单有、改前没有."""
    REMOVED = "removed"
    """改前名单有、改后没有 (``person`` / ``actor_id`` 取改前)."""
    RENAMED = "renamed"
    """同一个人换了写法 (同一演员 id 换展示名, 或调用方明确给了旧名 → 新名); ``person_before`` 是旧写法."""
    RELINKED = "relinked"
    """名单上同一个写法改连到另一位演员 (两边的演员 id 都已知且不同); ``actor_id_before`` / ``person_key_before`` 是原来连着的.
    (方案外新增: 方案把改连接只当原因码, 但按 ``person_key`` 拆成一删一加会丢掉「写法没变」这件事.)"""
    COSTAR_STATUS = "costar_status"
    """共演记录 (``costar_records``) 的状态变了; 前后状态在 ``costar`` 里. 名单本身不一定变."""


class Track(StrEnum):
    """取代键的第三维: 名单进出与共演记录状态各有各的「当前行」, 互不取代 (方案外新增, 理由同上)."""

    CAST = "cast"
    COSTAR = "costar"


TRACK_OF: Final[Mapping[ChangeKind, Track]] = {
    ChangeKind.ADDED: Track.CAST,
    ChangeKind.REMOVED: Track.CAST,
    ChangeKind.RENAMED: Track.CAST,
    ChangeKind.RELINKED: Track.CAST,
    ChangeKind.COSTAR_STATUS: Track.COSTAR,
}


class Certainty(StrEnum):
    """依据有多可靠 (``cast_changes.certainty``)."""

    RECORDED = "recorded"
    """写入当时记下的 (实时写; 或补记时信号全部来自当时的记录: 任务结果、重算 detail、共演记录)."""
    RECONSTRUCTED = "reconstructed"
    """事后按当时有效的快照推出来的; ``evidence_from`` 写清每条出处."""
    UNKNOWN = "unknown"
    """依据未留存; 原因码用 ``evidence_lost``, ``searched`` 列出查过哪些地方."""


class Reason(StrEnum):
    """原因码 (``cast_changes.reason``). 方案 1.3 的表全部列出; 方案外新增的在说明里写了理由. 中文说明模板见 ``REASON_TEXT``."""

    # 加人
    MULTI_SOURCE = "multi_source"
    """两个以上独立来源 (站点组) 列了她."""
    SINGLE_SOURCE = "single_source"
    """只有一个独立来源列了、能确认真实存在、没有反证 (清单 B-25 / R-01)."""
    OFFICIAL_CAST = "official_cast"
    """官方名单列了她."""
    PROFILE_BACKED = "profile_backed"
    """她本人的资料页列了本片, 据此补入 (共演原因 ``profile_backed`` / ``actor_pages`` / ``identity_confirmed`` / ``list_backed`` 都归这里, 原值在 ``signal``)."""
    AGREED_CAST = "agreed_cast"
    """两个独立站点组的完整名单一致 (``costar_gate``)."""
    COSTAR_ADOPTED = "costar_adopted"
    """用户 (或接口) 在共演待审里采纳的."""
    ALIAS_MAPPED = "alias_mapped"
    """来源写的是别名, 按演员库对到已有演员."""
    MANUAL = "manual"
    """手改或接口写 (加人、删人都用这个)."""
    # 删人
    NO_SOURCE_LISTS = "no_source_lists"
    """来源都不再列她."""
    MALE_REMOVED = "male_removed"
    """判为男优, 按规则从名单去掉."""
    PAGE_COUNTER = "page_counter"
    """有反证 (``counter`` 里写明哪个站、覆盖到哪天、缺了哪部、相邻番号)."""
    SINGLE_SOURCE_SCREENED = "single_source_screened"
    """单一来源筛查没通过, 转共演待审."""
    SHORT_NAME_HELD = "short_name_held"
    """只有一个站点组列出的短名, 没有取用, 转共演待审."""
    OFFICIAL_COUNT_HELD = "official_count_held"
    """片名人数与官方名单人数一致, 官方没列她, 不写入、转共演待审."""
    IDENTITY_EXCLUDED_SOURCE = "identity_excluded_source"
    """列了她的来源被判成另一部片."""
    MERGED_DUPLICATE = "merged_duplicate"
    """和名单里某人是同一人的不同写法, 合并去掉."""
    COSTAR_WITHDRAWN = "costar_withdrawn"
    """共演记录被撤回 (规则重审)."""
    COSTAR_REVOKED = "costar_revoked"
    """用户 (或接口) 在共演待审里撤回的."""
    FACET_DELETE = "facet_delete"
    """演员分类被删 (方案外新增: ``facet_delete`` 入口会把人从片上去掉, 归 ``manual`` 说不清是删了分类)."""
    # 改名、改连接
    ACTOR_RENAME = "actor_rename"
    """演员改展示名, 各片跟着改 (``facet_rewrite`` / ``facet_rename`` / ``facet_names``)."""
    ACTOR_SPLIT = "actor_split"
    """演员拆分 (或撤销拆分); ``triggered_by.refs`` 带 ``actor_corrections.id``."""
    ALIAS_REASSIGN = "alias_reassign"
    """别名改挂到另一位演员 (或撤销)."""
    RELINK = "relink"
    """名单上的写法改连到另一位演员 (``actor_relink``)."""
    # 共演记录状态 (``track=costar``; 方案外新增: 方案没给 ``costar_status`` 行定原因码)
    COSTAR_DECIDED = "costar_decided"
    """共演待审里由人定的 (采纳 / 撤回 / 撤销撤回); 谁定的在 ``decided_by``."""
    COSTAR_RECOMPUTED = "costar_recomputed"
    """刮削或重审按规则重算后状态变了; 规则给的原因在 ``costar.reason_after``."""
    # 其它写入口 (方案外新增: ``lineage_entry`` 里这几个入口也会改演员字段, 不该混进 ``manual``)
    CHOOSE_SOURCE = "choose_source"
    """用户在详情页给演员字段换了来源站."""
    NFO_REVIEW = "nfo_review"
    """旧 NFO 审核里定的."""
    MERGE_ENTRIES = "merge_entries"
    """两个条目合并."""
    # 兜底
    UNEXPLAINED = "unexplained"
    """有信号但对不上任何一条: 照实记; 实时写出现时任务结果加警告, 自检计数 (方案 1.6). 不用于「依据未留存」."""
    EVIDENCE_LOST = "evidence_lost"
    """补记时什么依据都没找到 (``certainty=unknown``); ``searched`` 列出查过哪些地方 (方案外新增: 与 ``unexplained`` 分开, 免得补记把自检计数冲掉)."""


ADD_REASONS: Final = frozenset(
    {
        Reason.MULTI_SOURCE,
        Reason.SINGLE_SOURCE,
        Reason.OFFICIAL_CAST,
        Reason.PROFILE_BACKED,
        Reason.AGREED_CAST,
        Reason.COSTAR_ADOPTED,
        Reason.ALIAS_MAPPED,
        Reason.MANUAL,
        Reason.CHOOSE_SOURCE,
        Reason.NFO_REVIEW,
        Reason.MERGE_ENTRIES,
    }
)
REMOVE_REASONS: Final = frozenset(
    {
        Reason.NO_SOURCE_LISTS,
        Reason.MALE_REMOVED,
        Reason.PAGE_COUNTER,
        Reason.SINGLE_SOURCE_SCREENED,
        Reason.SHORT_NAME_HELD,
        Reason.OFFICIAL_COUNT_HELD,
        Reason.IDENTITY_EXCLUDED_SOURCE,
        Reason.MERGED_DUPLICATE,
        Reason.COSTAR_WITHDRAWN,
        Reason.COSTAR_REVOKED,
        Reason.MANUAL,
        Reason.FACET_DELETE,
        Reason.CHOOSE_SOURCE,
        Reason.NFO_REVIEW,
        Reason.MERGE_ENTRIES,
    }
)
RENAME_REASONS: Final = frozenset({Reason.ACTOR_RENAME, Reason.ACTOR_SPLIT, Reason.ALIAS_REASSIGN, Reason.RELINK})
COSTAR_REASONS: Final = frozenset({Reason.COSTAR_DECIDED, Reason.COSTAR_RECOMPUTED})
FALLBACK_REASONS: Final = frozenset({Reason.UNEXPLAINED, Reason.EVIDENCE_LOST})


REASON_TEXT: Final[Mapping[Reason, str]] = {
    Reason.MULTI_SOURCE: "{n} 个独立来源列了{person}：{sites}",
    Reason.SINGLE_SOURCE: "只有 {sites} 列了{person}，没有反证，按单一来源采用（清单 B-25 / R-01）",
    Reason.OFFICIAL_CAST: "官方名单列了{person}（{sites}）",
    Reason.PROFILE_BACKED: "{person}本人的资料页列了本片（{pages}），据此补入",
    Reason.AGREED_CAST: "两个独立站点组的完整名单一致，含{person}（{sites}）",
    Reason.COSTAR_ADOPTED: "{person}是在共演待审里采纳的（{decided_by}）",
    Reason.ALIAS_MAPPED: "{sites} 写的是「{written}」，按演员库别名对到{person}",
    Reason.MANUAL: "手改或接口写入（{decided_by}）",
    Reason.NO_SOURCE_LISTS: "来源都不再列{person}",
    Reason.MALE_REMOVED: "{person}判为男优，按规则从名单去掉",
    Reason.PAGE_COUNTER: "有反证：{counter}",
    Reason.SINGLE_SOURCE_SCREENED: "只有 {sites} 列了{person}，单一来源筛查没通过（{detail}），转共演待审",
    Reason.SHORT_NAME_HELD: "「{person}」是只有一个站点组列出的短名，没有取用，转共演待审",
    Reason.OFFICIAL_COUNT_HELD: "片名人数与官方名单人数一致，官方没列{person}，不写入、转共演待审",
    Reason.IDENTITY_EXCLUDED_SOURCE: "列了{person}的来源（{sites}）被判成另一部片",
    Reason.MERGED_DUPLICATE: "{person}与名单里的{detail}是同一人的不同写法，合并去掉",
    Reason.COSTAR_WITHDRAWN: "共演记录被撤回（{detail}）",
    Reason.COSTAR_REVOKED: "{person}在共演待审里被撤回（{decided_by}）",
    Reason.FACET_DELETE: "演员分类「{person}」被删除（{decided_by}）",
    Reason.ACTOR_RENAME: "演员改展示名：{person_before} → {person}",
    Reason.ACTOR_SPLIT: "演员拆分（{detail}）",
    Reason.ALIAS_REASSIGN: "别名改挂到另一位演员（{detail}）",
    Reason.RELINK: "名单上的「{person}」改连到另一位演员（{detail}）",
    Reason.COSTAR_DECIDED: "共演待审里定的：{status_before} → {status_after}（{decided_by}）{detail}",
    Reason.COSTAR_RECOMPUTED: "按规则重算，共演记录 {status_before} → {status_after}（{detail}）",
    Reason.CHOOSE_SOURCE: "演员字段换了来源站（{detail}）",
    Reason.NFO_REVIEW: "旧 NFO 审核里定的（{decided_by}）",
    Reason.MERGE_ENTRIES: "两个条目合并（{detail}）",
    Reason.UNEXPLAINED: "对不上任何已记录的信号，原因未记（{detail}）",
    Reason.EVIDENCE_LOST: "依据未留存（查过：{searched}）",
}
"""中文一句话模板 (``reason_text`` 由程序生成, 不手写). 占位符没给或为空时留空, 空的全角括号一并去掉 (``render_reason_text``)."""


class TriggerKind(StrEnum):
    """由什么触发 (``CastTrigger.kind``)."""

    SCRAPE = "scrape"
    ADOPT = "adopt"
    """离线采用 (``offline`` 刮削; 带 ``run_id``)."""
    RULE_RERUN = "rule_rerun"
    """规则登记的自动重跑排的采用 (带 ``run_id`` 与 ``rule_change_ids``)."""
    COSTAR_DECISION = "costar_decision"
    REJUDGE = "rejudge"
    """共演重审 (``reviews/rejudge/costar.py``; 方案外新增: 它是程序重判, 不是刮削)."""
    MANUAL = "manual"
    ACTOR_RENAME = "actor_rename"
    ACTOR_SPLIT = "actor_split"
    ALIAS_REASSIGN = "alias_reassign"
    RELINK = "relink"
    OTHER = "other"
    """``ORIGIN_REASONS`` 里没有的写入口 (方案外新增, 不猜成 ``manual``); ``refs["origin"]`` 写入口名."""


ORIGIN_REASONS: Final[Mapping[str, tuple[Reason, TriggerKind]]] = {
    "facet_rewrite": (Reason.ACTOR_RENAME, TriggerKind.ACTOR_RENAME),
    "facet_rename": (Reason.ACTOR_RENAME, TriggerKind.ACTOR_RENAME),
    "facet_names": (Reason.ACTOR_RENAME, TriggerKind.ACTOR_RENAME),
    "facet_names_revert": (Reason.ACTOR_RENAME, TriggerKind.ACTOR_RENAME),
    "facet_delete": (Reason.FACET_DELETE, TriggerKind.MANUAL),
    "actor_relink": (Reason.RELINK, TriggerKind.RELINK),
    "actor_split": (Reason.ACTOR_SPLIT, TriggerKind.ACTOR_SPLIT),
    "actor_split_revert": (Reason.ACTOR_SPLIT, TriggerKind.ACTOR_SPLIT),
    "actor_alias_reassign": (Reason.ALIAS_REASSIGN, TriggerKind.ALIAS_REASSIGN),
    "actor_alias_reassign_revert": (Reason.ALIAS_REASSIGN, TriggerKind.ALIAS_REASSIGN),
    "write_fields": (Reason.MANUAL, TriggerKind.MANUAL),
    "update_metadata": (Reason.MANUAL, TriggerKind.MANUAL),
    "choose_source": (Reason.CHOOSE_SOURCE, TriggerKind.MANUAL),
    "nfo_review": (Reason.NFO_REVIEW, TriggerKind.MANUAL),
    "merge_entries": (Reason.MERGE_ENTRIES, TriggerKind.MANUAL),
    "undo_restore": (Reason.MANUAL, TriggerKind.MANUAL),
}
"""``lineage_entry`` / ``lineage_write`` 的 ``origin`` → (默认原因码, 触发种类), ``flush_scope`` 路径用 (S1). 表里没有的 origin
(如 ``upsert``) 记 ``unexplained`` / 触发 ``other``, ``signal`` 写 ``origin:<名字>``, 由自检计数暴露, 不猜. ``annotate_cast(reason=...)`` 给了原因时以它为准.
S1 核对每个入口是否真的会改演员字段, 有误就改这张表."""


class HighBasis(StrEnum):
    """覆盖期上限取的是哪一个 (``CoverageGap.high_basis``)."""

    CONTENT_FETCHED_AT = "content_fetched_at"
    """资料页快照内容里的取回日 (``raw[站].fetched_at``)."""
    RECORD_SNAPSHOT_FETCHED_AT = "record_snapshot_fetched_at"
    """身份记录上的快照取回日 (``ActorIdentityRecord.snapshot_fetched_at``)."""
    ASSESSED_AT = "assessed_at"
    """前两者都没有, 退回判定日 (``ActorIdentityRecord.assessed_at``)."""
    LIBRARY_LATEST = "library_latest"
    """库里能对上的作品里最晚的发行日 (比取回日更早时取它)."""


class LowBasis(StrEnum):
    """覆盖期下限取的是哪一个 (``CoverageGap.low_basis``)."""

    FILMS_OLDEST = "films_oldest"
    """站点给的作品表最早日期 (``raw[站].films_oldest``)."""
    LIBRARY_OLDEST = "library_oldest"
    """库里能对上的作品里最早的发行日."""


COVERED_PERIOD_RULE: Final = "covered_period"
"""``CoverageGap.rule`` 的取值: 覆盖本片发行日的资料页作品表里没有本片 (``costars._coverage_gaps``).
``aggregate/cast_counter.py`` 的别的反证由 S2 另定名写进 ``rule``."""


class ReviewVerdict(StrEnum):
    """线程审核结论 (``change_reviews.verdict``)."""

    CHANGE_OK = "change_ok"
    """改得对 (原来的值是错的, 写明为什么)."""
    CHANGE_WRONG = "change_wrong"
    """不该改 (原来是对的)."""
    UNSURE = "unsure"
    """说不出原来错在哪 / 标出来交用户定."""


# ---------------------------------------------------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CastMember:
    """名单上的一个人: 写法与当时连着的演员. ``actor_id`` 为 None 表示**不知道** (不是「没有演员」): 比对时当通配, 只靠写法配对."""

    name: str
    actor_id: int | None = None

    @property
    def person_key(self) -> str:
        return person_key(self.name, self.actor_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class SiteListing:
    """一个影片来源列了她 (``cast_changes.listings`` 的一项)."""

    site: str
    """来源键 (``avbase`` / ``r18dev:jp``)."""
    group: str | None = None
    """站点组 (独立来源数 = 组数)."""
    written: str
    """该来源里的写法."""
    person_id: str | None = None
    """来源自己的人物编号 (``source_person_id``)."""
    url: str | None = None
    fetched_at: str | None = None
    """快照取回时间 (补记时是 t 时刻有效的那份)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class PageListing:
    """她本人的一张资料页列了本片 (``cast_changes.pages`` 的一项)."""

    site: str
    actor_id: int | None = None
    """资料页属于哪位演员 (别名对过去时可能与 ``CastChange.actor_id`` 不同)."""
    person_id: str | None = None
    url: str | None = None
    fetched_at: str | None = None
    verdict: str | None = None
    """该站身份核对结果 (``accepted`` / ``unchecked`` / ``suspect`` ...)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CoverageGap:
    """一条反证 (``cast_changes.counter`` 的一项): 覆盖本片发行日的资料页作品表里没有本片."""

    rule: str = COVERED_PERIOD_RULE
    site: str
    actor_id: int | None = None
    person_id: str | None = None
    url: str | None = None
    low: str | None = None
    """覆盖期下限 (``YYYY-MM-DD``)."""
    low_basis: LowBasis | None = None
    high: str | None = None
    """覆盖期上限 (``YYYY-MM-DD``)."""
    high_basis: HighBasis | None = None
    release: str | None = None
    """本片发行日."""
    listed_count: int = 0
    """作品表条数."""
    neighbors: tuple[str, ...] = ()
    """作品表里与本片同前缀、在两侧最近的已列番号 (如 ``RBD-884`` / ``RBD-887``)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CastEvidence:
    """一个人在这次聚合里的来源 (``aggregate/cast_evidence.py`` 产出, ``AggregateResult.cast_evidence`` 按名字存)."""

    person: str
    """名单上的写法; 不在名单里的人是第一个列了她的来源里的写法."""
    actor_id: int | None = None
    in_cast: bool = True
    """在最终名单里."""
    listings: tuple[SiteListing, ...] = ()
    pages: tuple[PageListing, ...] = ()

    @property
    def supporters(self) -> tuple[str, ...]:
        """列了她的来源键 (去重保序); 演员行的 ``derived_from`` 写它."""
        return tuple(dict.fromkeys(item.site for item in self.listings))

    @property
    def groups(self) -> tuple[str, ...]:
        """列了她的站点组 (去重保序; 没有组的按来源键算)."""
        return tuple(dict.fromkeys(item.group or item.site for item in self.listings))


@dataclass(frozen=True, slots=True, kw_only=True)
class CostarTransition:
    """共演记录前后 (``cast_changes.costar``)."""

    record_id: int | None = None
    """变化时 ``costar_records.id`` (整组替换时会变, 只作参考; 事件以影片 + 人认)."""
    status_before: str | None = None
    status_after: str | None = None
    reason_before: str | None = None
    reason_after: str | None = None
    basis: str | None = None
    """变化后的依据文字 (``costar_records.basis`` 或程序生成的摘要)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CastTrigger:
    """由什么触发 (``cast_changes.triggered_by``; 方案里叫 ``trigger``, 列名避开 SQL 关键字)."""

    kind: TriggerKind
    task_id: int | None = None
    root_task_id: int | None = None
    task_type: str | None = None
    run_id: str | None = None
    """离线重算运行编号 (采用 / 规则重跑)."""
    rule_change_ids: tuple[str, ...] = ()
    operator: str | None = None
    """``operator_context`` 的操作者 (``ui`` / ``api:<名字>`` / ``task:<号>``)."""
    approval: str | None = None
    """接口写带的 ``X-Amane-Approval`` 原话."""
    refs: Mapping[str, Any] = field(default_factory=dict)
    """``annotate_cast(refs=...)`` 补的引用: ``actor_correction_id`` / ``old_name`` / ``new_name`` / ``split_plan`` 等."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CastChange:
    """一部片上一个人的一次变动 (``cast_changes`` 的一行, 不含公共列). ``diff_cast`` 只填结构字段, 依据由解释器 (S2) 补."""

    metadata_id: int | None
    number: str
    variant: str = ""
    change: ChangeKind
    person: str
    """名单上的写法 (改后; 删人时是改前)."""
    person_key: str
    actor_id: int | None = None
    person_before: str | None = None
    """``renamed`` / ``relinked``: 原来的写法."""
    person_key_before: str | None = None
    actor_id_before: int | None = None
    before_list: tuple[str, ...] = ()
    after_list: tuple[str, ...] = ()
    reason: Reason = Reason.UNEXPLAINED
    reason_text: str = ""
    signal: str | None = None
    """原始信号照抄 (共演原因码 / 合并警告 / ``field_notes`` 条目 / ``origin:<名字>``), 供审核对照原因码是怎么来的."""
    listings: tuple[SiteListing, ...] = ()
    pages: tuple[PageListing, ...] = ()
    counter: tuple[CoverageGap, ...] = ()
    costar: CostarTransition | None = None
    triggered_by: CastTrigger | None = None
    certainty: Certainty = Certainty.RECORDED
    evidence_from: tuple[str, ...] = ()
    """依据出处: ``task_result:153267`` / ``snapshot:javdb@2026-12-30T08:39`` / ``recompute:46efd43b10d7`` / ``backup:<文件名>`` / ``review:<文件名>``."""
    searched: tuple[str, ...] = ()
    """``certainty=unknown`` 时查过而没找到依据的地方 (同 ``evidence_from`` 的写法)."""
    judgment_id: int | None = None
    task_id: int | None = None
    occurred_at: str | None = None
    """变动发生的时间 (UTC ISO). 实时写取这批 ``field_values`` 的写入时间; 补记取那一批的时间; 只知道区间时是区间上限. 为空时写入时用当前时间."""
    occurred_after: str | None = None
    """只知道区间时的下限 (如「在 X 备份到 Y 备份之间」的 X)."""
    anchor: str = ""
    """事件锚 (见 ``values_anchor`` / ``emptied_anchor`` / ``costar_anchor``), 进 ``event_key``; 写入时不能为空."""
    source: str = ""
    """原写入路径 (同 ``field_values.source``: ``scrape`` / ``facet_rewrite`` / ``write_fields`` / ``costar`` ...); 补记照抄原批的."""
    decided_by: str | None = None
    note: str | None = None

    @property
    def track(self) -> Track:
        return TRACK_OF[self.change]


@dataclass(frozen=True, slots=True)
class CastChangeRow:
    """读出来的一行: 公共列加 ``CastChange``."""

    id: int
    created_at: str
    superseded_at: str | None
    superseded_by: int | None
    code_version: str
    change: CastChange

    @property
    def current(self) -> bool:
        return self.superseded_by is None


@dataclass(slots=True)
class CastNote:
    """``annotate_cast`` 记在 ``lineage_write`` 范围上的补充 (``Scope.cast_notes``), ``flush_scope`` 算前后差时用 (S1)."""

    reason: str | None = None
    """覆盖 ``ORIGIN_REASONS`` 给的默认原因码."""
    refs: dict[str, Any] = field(default_factory=dict)
    """进 ``CastTrigger.refs``."""
    renames: dict[str, str] = field(default_factory=dict)
    """旧写法 → 新写法: ``diff_cast(renames=...)`` 据此把一删一加配成 ``renamed``."""
    actor_ids_before: dict[str, int] | None = None
    """改前连着的演员: 写法 → 演员 id (``guard.note_cast_links`` 取; 键含展示名、别名与 ``key:<match_key>``). None 表示没取过, 即不知道."""
    actor_ids: dict[str, int] | None = None
    """改后连着的演员, 键同上."""
    names: list[str] | None = None
    """改后的名单; 只改了演员连接、名单写法没变时, ``flush_scope`` 靠它记 ``relinked``."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CastWrite:
    """调用方交给 ``record_scrape`` / ``LineageStore.record_judgment`` 的演员表写入上下文 (S3 建, S1 用).

    store 在写 ``field_values`` 的同一事务里: 改前名单 (``before`` 为 None 时读这部片现行的演员行, 演员 id 不知道) 与 ``after`` 做
    ``diff_cast``, 交 ``annotate`` 补原因与依据, 填 ``triggered_by`` / ``certainty`` / ``anchor`` / ``occurred_at`` 后写 ``cast_changes``.
    ``annotate`` 抛异常时照样写 (原因 ``unexplained``), 并按「写失败只记 error」记一笔, 不挡刮削.
    """

    after: Sequence[CastMember]
    before: Sequence[CastMember] | None = None
    annotate: Callable[[Sequence[CastChange]], Sequence[CastChange]] | None = None
    """刮削处用 ``functools.partial(cast_explain.annotate_from_result, result=..., counter=...)``; 只在 store 真要写时才调."""
    trigger: CastTrigger | None = None
    certainty: Certainty = Certainty.RECORDED
    renames: Mapping[str, str] = field(default_factory=dict)
    links_known: bool = False
    """``before`` / ``after`` 的 ``actor_id`` 是从关联行取全了的: None 表示没挂演员 (见 ``diff_cast``)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CastChangeFilter:
    """总表 (``list_all``) 的筛选; 各项取交集, 空的不筛."""

    reasons: tuple[str, ...] = ()
    certainties: tuple[str, ...] = ()
    changes: tuple[str, ...] = ()
    tracks: tuple[str, ...] = ()
    metadata_id: int | None = None
    actor_id: int | None = None
    """``actor_id`` 或 ``actor_id_before`` 是她."""
    since: str | None = None
    """``occurred_at >= since``."""
    until: str | None = None
    """``occurred_at < until``."""
    current_only: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ChangeReview:
    """线程审核清单的一条 (``change_reviews`` 的一行, 不含公共列)."""

    rule_change_id: str | None = None
    metadata_id: int | None = None
    number: str
    variant: str = ""
    field: str
    person: str | None = None
    before_value: str | None = None
    after_value: str | None = None
    verdict: ReviewVerdict
    reason: str = ""
    reviewer: str
    """线程名."""
    review_file: str
    """清单文件名 (不含路径)."""
    review_file_sha: str
    item_no: int | None = None
    """清单里的第几条 (从 1 起)."""
    reviewed_at: str | None = None


# ---------------------------------------------------------------------------------------------------------------------
# 表结构
# ---------------------------------------------------------------------------------------------------------------------

CAST_CHANGES: Final = "cast_changes"
CAST_CHANGE_COLUMNS: Final = (
    "metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', judgment_id INTEGER, task_id INTEGER, "
    "person TEXT NOT NULL, person_key TEXT NOT NULL, actor_id INTEGER, "
    "person_before TEXT, person_key_before TEXT, actor_id_before INTEGER, "
    "change TEXT NOT NULL, track TEXT NOT NULL, before_list TEXT NOT NULL, after_list TEXT NOT NULL, "
    "reason TEXT NOT NULL, reason_text TEXT NOT NULL DEFAULT '', signal TEXT, "
    "listings TEXT, pages TEXT, counter TEXT, costar TEXT, triggered_by TEXT, "
    "certainty TEXT NOT NULL, evidence_from TEXT, searched TEXT, "
    "occurred_at TEXT NOT NULL, occurred_after TEXT, anchor TEXT NOT NULL, event_key TEXT NOT NULL"
)
CAST_CHANGE_INDEXES: Final = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS ux_{CAST_CHANGES}_event ON {CAST_CHANGES}(event_key)",
    f"CREATE INDEX IF NOT EXISTS ix_{CAST_CHANGES}_person ON {CAST_CHANGES}(metadata_id, person_key, track)",
    f"CREATE INDEX IF NOT EXISTS ix_{CAST_CHANGES}_actor ON {CAST_CHANGES}(actor_id, occurred_at)",
    f"CREATE INDEX IF NOT EXISTS ix_{CAST_CHANGES}_actor_before ON {CAST_CHANGES}(actor_id_before) "
    "WHERE actor_id_before IS NOT NULL",
    f"CREATE INDEX IF NOT EXISTS ix_{CAST_CHANGES}_number ON {CAST_CHANGES}(number, variant)",
    f"CREATE INDEX IF NOT EXISTS ix_{CAST_CHANGES}_reason ON {CAST_CHANGES}(reason, certainty)",
    f"CREATE INDEX IF NOT EXISTS ix_{CAST_CHANGES}_occurred ON {CAST_CHANGES}(occurred_at)",
)
_CAST_JSON_COLUMNS: Final = (
    "before_list",
    "after_list",
    "listings",
    "pages",
    "counter",
    "costar",
    "triggered_by",
    "evidence_from",
    "searched",
)

CHANGE_REVIEWS: Final = "change_reviews"
CHANGE_REVIEW_COLUMNS: Final = (
    "rule_change_id TEXT, metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', field TEXT NOT NULL, "
    "person TEXT, before_value TEXT, after_value TEXT, verdict TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', "
    "reviewer TEXT NOT NULL, review_file TEXT NOT NULL, review_file_sha TEXT NOT NULL, item_no INTEGER, reviewed_at TEXT, "
    "item_key TEXT NOT NULL"
)
CHANGE_REVIEW_INDEXES: Final = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS ux_{CHANGE_REVIEWS}_item ON {CHANGE_REVIEWS}(item_key)",
    f"CREATE INDEX IF NOT EXISTS ix_{CHANGE_REVIEWS}_rule ON {CHANGE_REVIEWS}(rule_change_id, number, variant)",
    f"CREATE INDEX IF NOT EXISTS ix_{CHANGE_REVIEWS}_number ON {CHANGE_REVIEWS}(number, variant)",
)


async def ensure_cast_tables(conn: aiosqlite.Connection) -> None:
    """建 ``cast_changes`` 与 ``change_reviews`` (只追加格式, 公共列由底座补; 不经 Alembic). S1 在 ``LineageStore.connection`` 里调."""
    await ao.ensure_table(conn, CAST_CHANGES, CAST_CHANGE_COLUMNS, indexes=CAST_CHANGE_INDEXES)
    await ao.ensure_table(conn, CHANGE_REVIEWS, CHANGE_REVIEW_COLUMNS, indexes=CHANGE_REVIEW_INDEXES)


# ---------------------------------------------------------------------------------------------------------------------
# 键
# ---------------------------------------------------------------------------------------------------------------------


def person_key(name: str, actor_id: int | None = None) -> str:
    """有演员 id 时 ``actor:<id>``, 否则 ``name:<match_key(写法)>`` (``match_key`` 为空时退回去掉首尾空白的原写法)."""
    if actor_id is not None:
        return f"actor:{actor_id}"
    return f"name:{match_key(name) or name.strip()}"


def values_anchor(first_row_id: int) -> str:
    """这次写进的演员字段 ``field_values`` 第一行的 id: 刮削与 ``record_changes`` 两条路径、实时写与补记算出同一个锚."""
    return f"fv:{int(first_row_id)}"


def emptied_anchor(superseded_first_id: int) -> str:
    """名单变空 (没有新行): 被取代的那批演员行的第一行 id (一批只会被取代一次)."""
    return f"fv-empty:{int(superseded_first_id)}"


def costar_anchor(status_before: str | None, status_after: str | None, occurred_at: str) -> str:
    """共演记录状态变化: 前后状态与发生时间 (``costar_records`` 整组替换时 id 会变, 不用 id)."""
    return f"costar:{status_before or ''}>{status_after or ''}@{occurred_at}"


def event_key(metadata_id: int | None, judgment_id: int | None, person_key: str, change: str, *, anchor: str) -> str:
    """``sha256([metadata_id, judgment_id, person_key, change, anchor])`` (紧凑 JSON, 不转义非 ASCII), 唯一索引.

    比方案多了 ``anchor``: ``record_changes`` 路径沿用当前判定 id, 同一判定下同一人可能先删后加再删, 只凭前四项会撞成同一事件被跳过.
    锚取这批演员行第一行的 id (``values_anchor``), 实时写与补记算出来一样, 所以补记和实时写同一事件仍不重复.
    """
    if not anchor:
        raise ValueError("event_key 需要事件锚 (anchor)")
    payload = json.dumps(
        [metadata_id, judgment_id, person_key, str(change), anchor], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def review_item_key(review: ChangeReview) -> str:
    """``change_reviews.item_key``: 同一清单文件 (按内容哈希) 的同一条只导入一次."""
    payload = json.dumps(
        [review.review_file_sha, review.item_no, review.number, review.variant, review.field, review.person],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------------------------------------------------
# 前后差
# ---------------------------------------------------------------------------------------------------------------------


def _members(items: Sequence[CastMember | str]) -> list[CastMember]:
    return [item if isinstance(item, CastMember) else CastMember(str(item)) for item in items]


def _pair(
    before: list[CastMember],
    after: list[CastMember],
    left_b: list[int],
    left_a: list[int],
    pairs: dict[int, int],
    same: Callable[[CastMember, CastMember], bool],
) -> None:
    for ai in list(left_a):
        bi = next((b for b in left_b if same(before[b], after[ai])), None)
        if bi is not None:
            pairs[ai] = bi
            left_b.remove(bi)
            left_a.remove(ai)


def diff_cast(
    before: Sequence[CastMember | str],
    after: Sequence[CastMember | str],
    *,
    metadata_id: int | None = None,
    number: str = "",
    variant: str = "",
    renames: Mapping[str, str] | None = None,
    links_known: bool = False,
) -> list[CastChange]:
    """改前 / 改后名单的逐人差异 (纯函数). 只填结构字段; 原因默认 ``unexplained``, 由解释器补. 名单只是顺序变了不记.

    配对顺序 (每人最多配一次, 同名重复按位置各配各的):

    1. 两边演员 id 都已知且相同;
    2. 写法完全相同;
    3. ``renames`` 给的旧写法 → 新写法;
    4. ``match_key`` 相同 (全半角、大小写、简繁等).

    配上的一对: 两边 id 都已知且不同 → ``relinked``; 否则写法不同 → ``renamed``, 相同 → 没有变动 (一边 id 不知道不算变).
    ``links_known``: 两边的演员 id 是从关联行取全了的, None 就是「没挂演员」; 写法相同而一边没挂、一边挂着也记 ``relinked`` (补挂 / 摘掉).
    没配上的: 改后有的 → ``added``, 改前有的 → ``removed``. 输出顺序: 按改后名单顺序给出加入 / 改名 / 改连接, 再按改前顺序给出删出.
    """
    old = _members(before)
    new = _members(after)
    left_b = list(range(len(old)))
    left_a = list(range(len(new)))
    pairs: dict[int, int] = {}
    mapping = dict(renames or {})
    _pair(old, new, left_b, left_a, pairs, lambda b, a: b.actor_id is not None and b.actor_id == a.actor_id)
    _pair(old, new, left_b, left_a, pairs, lambda b, a: b.name == a.name)
    _pair(old, new, left_b, left_a, pairs, lambda b, a: mapping.get(b.name) == a.name)
    _pair(
        old, new, left_b, left_a, pairs, lambda b, a: bool(match_key(b.name)) and match_key(b.name) == match_key(a.name)
    )

    base: dict[str, Any] = {
        "metadata_id": metadata_id,
        "number": number,
        "variant": variant,
        "before_list": tuple(m.name for m in old),
        "after_list": tuple(m.name for m in new),
    }
    out: list[CastChange] = []
    for ai, member in enumerate(new):
        bi = pairs.get(ai)
        if bi is None:
            out.append(
                CastChange(
                    **base,
                    change=ChangeKind.ADDED,
                    person=member.name,
                    person_key=member.person_key,
                    actor_id=member.actor_id,
                )
            )
            continue
        prev = old[bi]
        relinked = prev.actor_id != member.actor_id and (
            (links_known and prev.name == member.name) or (prev.actor_id is not None and member.actor_id is not None)
        )
        if not relinked and prev.name == member.name:
            continue
        actor_id = member.actor_id if relinked or member.actor_id is not None else prev.actor_id
        out.append(
            CastChange(
                **base,
                change=ChangeKind.RELINKED if relinked else ChangeKind.RENAMED,
                person=member.name,
                person_key=person_key(member.name, actor_id),
                actor_id=actor_id,
                person_before=prev.name,
                person_key_before=prev.person_key if relinked else person_key(prev.name, actor_id),
                actor_id_before=prev.actor_id,
            )
        )
    out.extend(
        CastChange(
            **base,
            change=ChangeKind.REMOVED,
            person=old[bi].name,
            person_key=old[bi].person_key,
            actor_id=old[bi].actor_id,
        )
        for bi in left_b
    )
    return out


# ---------------------------------------------------------------------------------------------------------------------
# 中文说明
# ---------------------------------------------------------------------------------------------------------------------


class _Blank(dict[str, Any]):
    def __missing__(self, key: str) -> str:
        return ""


_EMPTY_PAREN = re.compile(r"（\s*）")


def render_reason_text(reason: Reason | str, **values: Any) -> str:
    """按 ``REASON_TEXT`` 的模板生成中文一句话. 没给的占位符留空, 空的全角括号去掉; 不认识的原因码原样返回码本身."""
    try:
        template = REASON_TEXT[Reason(reason)]
    except ValueError:
        return str(reason)
    filled = template.format_map(_Blank({k: ("" if v is None else v) for k, v in values.items()}))
    return _EMPTY_PAREN.sub("", filled).strip()


# ---------------------------------------------------------------------------------------------------------------------
# 行编解码
# ---------------------------------------------------------------------------------------------------------------------


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def change_to_row(change: CastChange) -> dict[str, Any]:
    """``CastChange`` → ``cast_changes`` 的业务列 (``ao.append_row`` 的 ``values``). ``occurred_at`` 为空时填当前时间; 算 ``event_key``."""
    occurred = change.occurred_at or ao.now_iso()
    return {
        "metadata_id": change.metadata_id,
        "number": change.number,
        "variant": change.variant or "",
        "judgment_id": change.judgment_id,
        "task_id": change.task_id,
        "person": change.person,
        "person_key": change.person_key,
        "actor_id": change.actor_id,
        "person_before": change.person_before,
        "person_key_before": change.person_key_before,
        "actor_id_before": change.actor_id_before,
        "change": str(change.change),
        "track": str(change.track),
        "before_list": _json(list(change.before_list)),
        "after_list": _json(list(change.after_list)),
        "reason": str(change.reason),
        "reason_text": change.reason_text,
        "signal": change.signal,
        "listings": _json([asdict(item) for item in change.listings]),
        "pages": _json([asdict(item) for item in change.pages]),
        "counter": _json([asdict(item) for item in change.counter]),
        "costar": _json(asdict(change.costar)) if change.costar is not None else None,
        "triggered_by": _json(asdict(change.triggered_by)) if change.triggered_by is not None else None,
        "certainty": str(change.certainty),
        "evidence_from": _json(list(change.evidence_from)),
        "searched": _json(list(change.searched)),
        "occurred_at": occurred,
        "occurred_after": change.occurred_after,
        "anchor": change.anchor,
        "event_key": event_key(
            change.metadata_id, change.judgment_id, change.person_key, change.change, anchor=change.anchor
        ),
    }


def _loads(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) and value else None


def _gap(item: Mapping[str, Any]) -> CoverageGap:
    data = dict(item)
    data["neighbors"] = tuple(data.get("neighbors") or ())
    data["low_basis"] = LowBasis(data["low_basis"]) if data.get("low_basis") else None
    data["high_basis"] = HighBasis(data["high_basis"]) if data.get("high_basis") else None
    return CoverageGap(**data)


def _trigger(item: Mapping[str, Any] | None) -> CastTrigger | None:
    if not item:
        return None
    data = dict(item)
    data["kind"] = TriggerKind(data["kind"])
    data["rule_change_ids"] = tuple(data.get("rule_change_ids") or ())
    data["refs"] = dict(data.get("refs") or {})
    return CastTrigger(**data)


def decode_row(row: Mapping[str, Any]) -> CastChangeRow:
    """``cast_changes`` 的一行 (``SELECT *``) → ``CastChangeRow``; ``change_to_row`` 的逆."""
    data: dict[str, Any] = {k: _loads(row.get(k)) if k in _CAST_JSON_COLUMNS else row.get(k) for k in row}
    costar = data.get("costar")
    change = CastChange(
        metadata_id=data.get("metadata_id"),
        number=str(data.get("number") or ""),
        variant=str(data.get("variant") or ""),
        change=ChangeKind(data["change"]),
        person=str(data.get("person") or ""),
        person_key=str(data.get("person_key") or ""),
        actor_id=data.get("actor_id"),
        person_before=data.get("person_before"),
        person_key_before=data.get("person_key_before"),
        actor_id_before=data.get("actor_id_before"),
        before_list=tuple(data.get("before_list") or ()),
        after_list=tuple(data.get("after_list") or ()),
        reason=Reason(data["reason"]),
        reason_text=str(data.get("reason_text") or ""),
        signal=data.get("signal"),
        listings=tuple(SiteListing(**item) for item in data.get("listings") or ()),
        pages=tuple(PageListing(**item) for item in data.get("pages") or ()),
        counter=tuple(_gap(item) for item in data.get("counter") or ()),
        costar=CostarTransition(**costar) if costar else None,
        triggered_by=_trigger(data.get("triggered_by")),
        certainty=Certainty(data["certainty"]),
        evidence_from=tuple(data.get("evidence_from") or ()),
        searched=tuple(data.get("searched") or ()),
        judgment_id=data.get("judgment_id"),
        task_id=data.get("task_id"),
        occurred_at=data.get("occurred_at"),
        occurred_after=data.get("occurred_after"),
        anchor=str(data.get("anchor") or ""),
        source=str(data.get("source") or ""),
        decided_by=data.get("decided_by"),
        note=data.get("note"),
    )
    return CastChangeRow(
        id=int(data["id"]),
        created_at=str(data.get("created_at") or ""),
        superseded_at=data.get("superseded_at"),
        superseded_by=data.get("superseded_by"),
        code_version=str(data.get("code_version") or ""),
        change=change,
    )


# ---------------------------------------------------------------------------------------------------------------------
# 写入 (连接级, 不提交时可放进调用方的事务; 带锁的 store 方法与「写失败只记 error」由 S1 包)
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WriteOutcome:
    ids: tuple[int, ...]
    """新写入的行 id."""
    skipped: int
    """``event_key`` 已有而跳过的条数 (补记重跑、实时写与补记重叠)."""


async def _current(
    conn: aiosqlite.Connection, metadata_id: int | None, key: str, track: str, exclude: int
) -> list[tuple[int, str]]:
    async with conn.execute(
        f"SELECT id, occurred_at FROM {CAST_CHANGES} WHERE metadata_id IS ? AND person_key = ? AND track = ? "
        "AND superseded_by IS NULL AND id <> ?",
        (metadata_id, key, track, exclude),
    ) as cur:
        return [(int(r[0]), str(r[1])) for r in await cur.fetchall()]


async def record_cast_changes(
    conn: aiosqlite.Connection, changes: Sequence[CastChange], *, commit: bool = True
) -> WriteOutcome:
    """逐条追加. 规则:

    - ``event_key`` 已有 → 跳过 (幂等).
    - 取代按发生时间, 不按写入先后: 同 ``(metadata_id, person_key, track)`` 的当前行发生得不比新行晚 → 被新行取代;
      比新行晚 (补记插进历史) → 新行一写进去就标为被那一行取代.
    - ``relinked`` / ``renamed`` 的 ``person_key_before`` 与 ``person_key`` 不同时 (改连接; 或演员 id 不知道、按写法算的键变了),
      另取代旧键在 ``cast`` 轨道上不比它晚的当前行 (旧键已不在名单上); 比它晚的不动.
    """
    ids: list[int] = []
    skipped = 0
    for change in changes:
        row = change_to_row(change)
        async with conn.execute(f"SELECT 1 FROM {CAST_CHANGES} WHERE event_key = ?", (row["event_key"],)) as cur:
            if await cur.fetchone() is not None:
                skipped += 1
                continue
        new_id = await ao.append_row(
            conn, CAST_CHANGES, row, source=change.source, decided_by=change.decided_by, note=change.note, commit=False
        )
        stamp = ao.now_iso()
        occurred = str(row["occurred_at"])
        for old_id, old_occurred in await _current(conn, change.metadata_id, change.person_key, row["track"], new_id):
            if old_occurred <= occurred:
                await conn.execute(
                    f"UPDATE {CAST_CHANGES} SET superseded_at = ?, superseded_by = ? WHERE id = ?",
                    (stamp, new_id, old_id),
                )
            else:
                await conn.execute(
                    f"UPDATE {CAST_CHANGES} SET superseded_at = ?, superseded_by = ? WHERE id = ? AND superseded_by IS NULL",
                    (stamp, old_id, new_id),
                )
        if (
            change.change in (ChangeKind.RELINKED, ChangeKind.RENAMED)
            and change.person_key_before
            and change.person_key_before != change.person_key
        ):
            for old_id, old_occurred in await _current(
                conn, change.metadata_id, change.person_key_before, Track.CAST, new_id
            ):
                if old_occurred <= occurred:
                    await conn.execute(
                        f"UPDATE {CAST_CHANGES} SET superseded_at = ?, superseded_by = ? WHERE id = ?",
                        (stamp, new_id, old_id),
                    )
        ids.append(new_id)
    if commit:
        await conn.commit()
    return WriteOutcome(tuple(ids), skipped)


async def record_change_reviews(
    conn: aiosqlite.Connection, reviews: Sequence[ChangeReview], *, source: str = "review_import", commit: bool = True
) -> WriteOutcome:
    """线程审核清单导入 (S4 用). ``item_key`` 已有的跳过; 纯日志表, 不取代. ``decided_by`` 记线程名."""
    ids: list[int] = []
    skipped = 0
    for review in reviews:
        key = review_item_key(review)
        async with conn.execute(f"SELECT 1 FROM {CHANGE_REVIEWS} WHERE item_key = ?", (key,)) as cur:
            if await cur.fetchone() is not None:
                skipped += 1
                continue
        values = {**asdict(review), "verdict": str(review.verdict), "item_key": key}
        ids.append(
            await ao.append_row(conn, CHANGE_REVIEWS, values, source=source, decided_by=review.reviewer, commit=False)
        )
    if commit:
        await conn.commit()
    return WriteOutcome(tuple(ids), skipped)


# ---------------------------------------------------------------------------------------------------------------------
# 读取 (表还没建时返回空: 只读打开的第二层不建表)
# ---------------------------------------------------------------------------------------------------------------------


async def _has_table(conn: aiosqlite.Connection, table: str) -> bool:
    async with conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)) as cur:
        return await cur.fetchone() is not None


async def _select(conn: aiosqlite.Connection, sql: str, params: Sequence[Any]) -> list[CastChangeRow]:
    async with conn.execute(sql, list(params)) as cur:
        names = [d[0] for d in cur.description]
        return [decode_row(dict(zip(names, r, strict=True))) for r in await cur.fetchall()]


async def list_for_movie(
    conn: aiosqlite.Connection, metadata_id: int, *, current_only: bool = False
) -> list[CastChangeRow]:
    """一部片的演员表改动 (影片详情「演员表改动记录」), 按发生时间升序."""
    if not await _has_table(conn, CAST_CHANGES):
        return []
    extra = " AND superseded_by IS NULL" if current_only else ""
    return await _select(
        conn,
        f"SELECT * FROM {CAST_CHANGES} WHERE metadata_id = ?{extra} ORDER BY occurred_at, id",
        (metadata_id,),
    )


async def list_for_actor(
    conn: aiosqlite.Connection, actor_id: int, *, limit: int = 200, offset: int = 0
) -> list[CastChangeRow]:
    """一位演员被加进 / 删出 / 改名 / 改连接的片 (演员详情「作品表改动」), 按发生时间降序. 改连接走掉的 (``actor_id_before``) 也算."""
    if not await _has_table(conn, CAST_CHANGES):
        return []
    return await _select(
        conn,
        f"SELECT * FROM {CAST_CHANGES} WHERE actor_id = ? OR actor_id_before = ? "
        "ORDER BY occurred_at DESC, id DESC LIMIT ? OFFSET ?",
        (actor_id, actor_id, int(limit), int(offset)),
    )


def _filter_sql(flt: CastChangeFilter) -> tuple[str, list[Any]]:
    parts: list[str] = []
    params: list[Any] = []
    for column, values in (
        ("reason", flt.reasons),
        ("certainty", flt.certainties),
        ("change", flt.changes),
        ("track", flt.tracks),
    ):
        if values:
            parts.append(f"{column} IN ({','.join('?' * len(values))})")
            params.extend(values)
    if flt.metadata_id is not None:
        parts.append("metadata_id = ?")
        params.append(flt.metadata_id)
    if flt.actor_id is not None:
        parts.append("(actor_id = ? OR actor_id_before = ?)")
        params.extend((flt.actor_id, flt.actor_id))
    if flt.since:
        parts.append("occurred_at >= ?")
        params.append(flt.since)
    if flt.until:
        parts.append("occurred_at < ?")
        params.append(flt.until)
    if flt.current_only:
        parts.append("superseded_by IS NULL")
    return (" WHERE " + " AND ".join(parts)) if parts else "", params


async def list_all(
    conn: aiosqlite.Connection, flt: CastChangeFilter | None = None, *, page: int = 1, page_size: int = 50
) -> tuple[list[CastChangeRow], int]:
    """全库的演员表改动 (修改记录页「演员表改动」标签), 按发生时间降序分页; 返回 (这一页, 总条数)."""
    if not await _has_table(conn, CAST_CHANGES):
        return [], 0
    where, params = _filter_sql(flt or CastChangeFilter())
    async with conn.execute(f"SELECT COUNT(*) FROM {CAST_CHANGES}{where}", params) as cur:
        total = int((await cur.fetchone() or (0,))[0])
    size = max(1, int(page_size))
    rows = await _select(
        conn,
        f"SELECT * FROM {CAST_CHANGES}{where} ORDER BY occurred_at DESC, id DESC LIMIT ? OFFSET ?",
        [*params, size, (max(1, int(page)) - 1) * size],
    )
    return rows, total


async def count_by_reason(conn: aiosqlite.Connection, *, current_only: bool = False) -> dict[str, int]:
    """各原因码的行数 (自检的 ``unexplained`` 计数、补记结果汇总用)."""
    if not await _has_table(conn, CAST_CHANGES):
        return {}
    extra = " WHERE superseded_by IS NULL" if current_only else ""
    async with conn.execute(f"SELECT reason, COUNT(*) FROM {CAST_CHANGES}{extra} GROUP BY reason") as cur:
        return {str(r[0]): int(r[1]) for r in await cur.fetchall()}


async def reviews_for(
    conn: aiosqlite.Connection, rule_change_ids: Sequence[str], *, number: str, variant: str = ""
) -> list[dict[str, Any]]:
    """这部片在这些规则登记下的线程审核结论 (影片页「审核时写的理由」), 按导入顺序."""
    if not rule_change_ids or not await _has_table(conn, CHANGE_REVIEWS):
        return []
    marks = ",".join("?" * len(rule_change_ids))
    async with conn.execute(
        f"SELECT * FROM {CHANGE_REVIEWS} WHERE rule_change_id IN ({marks}) AND number = ? AND variant = ? ORDER BY id",
        [*rule_change_ids, number, variant],
    ) as cur:
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r, strict=True)) for r in await cur.fetchall()]


__all__ = [
    "ADD_REASONS",
    "CAST_CHANGES",
    "CAST_CHANGE_COLUMNS",
    "CHANGE_REVIEWS",
    "CHANGE_REVIEW_COLUMNS",
    "COSTAR_REASONS",
    "COVERED_PERIOD_RULE",
    "FALLBACK_REASONS",
    "ORIGIN_REASONS",
    "REASON_TEXT",
    "REMOVE_REASONS",
    "RENAME_REASONS",
    "TRACK_OF",
    "CastChange",
    "CastChangeFilter",
    "CastChangeRow",
    "CastEvidence",
    "CastMember",
    "CastNote",
    "CastTrigger",
    "CastWrite",
    "Certainty",
    "ChangeKind",
    "ChangeReview",
    "CostarTransition",
    "CoverageGap",
    "HighBasis",
    "LowBasis",
    "PageListing",
    "Reason",
    "ReviewVerdict",
    "SiteListing",
    "Track",
    "TriggerKind",
    "WriteOutcome",
    "change_to_row",
    "costar_anchor",
    "count_by_reason",
    "decode_row",
    "diff_cast",
    "emptied_anchor",
    "ensure_cast_tables",
    "event_key",
    "list_all",
    "list_for_actor",
    "list_for_movie",
    "person_key",
    "record_cast_changes",
    "record_change_reviews",
    "render_reason_text",
    "review_item_key",
    "reviews_for",
    "values_anchor",
]
