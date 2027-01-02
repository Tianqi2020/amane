"""离线重算 (``RECOMPUTE``) 的比较口径与结果存放 (第二层 ``lineage.db`` 的 ``recompute_runs`` / ``recompute_results``).

**比较** (``compare``): 沙盒里按当前规则与第一层快照算出的值 (``AggregatedMetadata``) 对照主库里这部片当前写着的值; 只比「刮削会写进库」的文本 / 数值 /
名单字段, 图片与预告地址 (``poster_urls`` / ``thumb_urls`` / ``trailer_urls`` / ``extrafanart_urls``) 要物化才定下来, v1 不比, 列进 ``not_compared``.
比较是精确的 (名单按 lineage 的 ``expand`` 逐项、按顺序比); 名字类字段 (片商 / 发行商 / 系列 / 导演 / 演员 / 标签) 只有写法不同 (``match_key`` 相同: 全半角、大小写、简繁) 的
另标 ``spelling_only`` (仍算差异, 不当 same, 界面单独标出, 方便人审); 综合评分按当前评分设置重新派生.
锁定的字段重算也不会改, 单列为 ``locked`` (不计入 ``changed``); 需要模型才算得出的字段 (闸门记下的 ``translate:<字段>`` 等) 单列为 ``needs_model``, 也不计入.

**存放**: 两张表按第二层的只追加格式 (``lineage/append_only.py``) 建在 ``lineage.db`` 里, 重算不写 ``field_values`` / ``identity_judgments``:

- ``recompute_runs``: 一次运行一行 (进度 / 计数变化时追加新行取代旧行, 键 ``run_id``);
- ``recompute_results``: 每部片只留最新一次的结果 (键 ``metadata_id``, 新行取代旧行); ``detail`` 是 zstd 压缩的 JSON, 只有 ``differs`` 的才有:
  ``{"fields": {字段: {"stored": 库里值, "candidate": 算出值}}}``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from compression import zstd
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import structlog

from .. import failures  # (fork, Q336)
from ..aggregate.actor_merge import OFFICIAL_ACTOR_SITES
from ..aggregate.barred import withdrawal_detail, withdrawn_images
from ..aggregate.cast_explain import annotate_from_result  # (fork, Q336)
from ..aggregate.content_retype import retyped
from ..aggregate.identity import NO_POSITIVE_DIMENSION, is_legacy_mark
from ..aggregate.rating import compute_rating, score_counts_from_raw
from ..aggregate.reconcile import NFO_NEVER_FIELDS
from ..aggregate.stale import IDENTITY_MARK, STALE_MARK
from ..aggregate.unmask import UnmaskMethod, UnmaskStatus, wildcard_equal
from ..enums import MetadataField
from ..utils.name_key import match_key
from ..utils.text import normalize_long_text
from . import append_only as ao
from .cast_changes import CastChange, CastMember, CoverageGap, diff_cast  # (fork, Q336)
from .image_drift import Materialized, image_drift

if TYPE_CHECKING:
    from ..config import RatingConfig
    from ..db.models import Metadata, SortOrder
    from ..db.review_sort import RecomputeResultSortField
    from ..handlers.scrape_sandbox import SandboxOutcome
    from .store import LineageStore

logger = structlog.get_logger()

RUNS = "recompute_runs"
RESULTS = "recompute_results"

RUN_COLUMNS = (
    "run_id TEXT NOT NULL, scope TEXT NOT NULL, params TEXT, state TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 0, "
    "done INTEGER NOT NULL DEFAULT 0, counts TEXT, last_id INTEGER, task_id INTEGER, finished_at TEXT"
)
RESULT_COLUMNS = (
    "run_id TEXT NOT NULL, metadata_id INTEGER NOT NULL, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', "
    "status TEXT NOT NULL, changed_fields TEXT, needs_model TEXT, locked_fields TEXT, blocked_side_effects TEXT, "
    "raw_only_sites TEXT, sources_only_sites TEXT, changed_sites TEXT, spelling_only TEXT, digest TEXT, detail BLOB, error TEXT"
)
RUN_INDEXES = (f"CREATE INDEX IF NOT EXISTS ix_{RUNS}_run ON {RUNS}(run_id)",)
RESULT_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS ix_{RESULTS}_run ON {RESULTS}(run_id, status)",
    f"CREATE INDEX IF NOT EXISTS ix_{RESULTS}_movie ON {RESULTS}(metadata_id)",
    # 按番号查 (删除弃置片数据时按 番号+版本 逐部删): 没有它每部片扫一次整表
    f"CREATE INDEX IF NOT EXISTS ix_{RESULTS}_number ON {RESULTS}(number, variant)",
)

Status = Literal["same", "differs", "needs_model", "failed", "no_online_source"]
STATUSES: tuple[Status, ...] = ("same", "differs", "needs_model", "failed", "no_online_source")
"""``no_online_source``: 来源库里只有旧 NFO 快照 (``local_nfo``), 没有任何网上来源, 在线刮削也找不到 (「未找到元数据」); 不是程序出错, 不计 ``failed``."""

LEGACY_SOURCE = "local_nfo"
"""字段来源记旧 NFO 的写法 (``Metadata.field_sources`` 里的值)."""

NAME_FIELDS = ("studio", "publisher", "series")
NAME_LIST_FIELDS = ("actors", "tags", "directors")
PLAIN_FIELDS = ("title", "release", "release_physical", "release_digital", "runtime", "plot")
DICT_FIELDS = ("external_ids", "source_urls")
COMPARED_FIELDS: tuple[str, ...] = (*PLAIN_FIELDS, *NAME_FIELDS, *NAME_LIST_FIELDS, "scores", "rating", *DICT_FIELDS)
NOT_COMPARED_FIELDS: tuple[str, ...] = ("poster_urls", "thumb_urls", "trailer_urls", "extrafanart_urls")
"""不逐值比较: 地址要等物化 (下载 / 裁切) 才定下来, 重算停在物化之前. (fork) 只看现值还在不在候选里 (``lineage/image_drift.py``),
不在就算进差异 (采用排「只重做图片」)."""

UNMASK_FIELDS = ("title", "plot", "series")
"""打码还原裁决 (``adjudicate:unmask``) 会改的字段."""

_LOCK_NAME: dict[str, str] = {
    "release_physical": MetadataField.RELEASE,
    "release_digital": MetadataField.RELEASE,
    "scores": MetadataField.SCORE,
    "rating": MetadataField.SCORE,
}


def lock_name(field_name: str) -> str:
    """比较字段对应的锁定名 (``Metadata.locked_fields`` 里的写法)."""
    return str(_LOCK_NAME.get(field_name, field_name))


def needs_model_fields(labels: Sequence[str]) -> set[str]:
    """闸门记下的步骤标签对应哪些比较字段: ``translate:title`` -> title; ``adjudicate:a,b`` -> a, b; ``adjudicate:unmask`` (打码还原) -> title / plot / series;
    标签类别判定 -> 标签; 分类查重 -> 标签 / 演员 / 导演 / 片商 / 发行商 / 系列. **身份裁决** (``adjudicate`` 不带字段) 与不认识的标签 (含 ``cli:*``) 影响整部片
    取哪些来源, 保守地让全部比较字段都标 needs_model."""
    out: set[str] = set()
    for label in labels:
        head, _, tail = label.partition(":")
        parts = [part for part in tail.split(",") if part]
        if head == "translate":
            out.update(parts or ("title", "plot"))
        elif head == "adjudicate" and parts:
            for part in parts:
                out.update(UNMASK_FIELDS if part == "unmask" else (part,))
        elif head == "genre_judge":
            out.add("tags")
        elif head == "facet_dedup":
            out.update(("tags", "actors", "directors", "studio", "publisher", "series"))
        else:  # 身份裁决 / 不认识的标签: 整部片都不能下结论
            out.update(COMPARED_FIELDS)
    return {("tags" if name in {"genre", "genres"} else name) for name in out}


def keep_for_model(labels: Sequence[str]) -> tuple[frozenset[MetadataField], bool]:
    """离线采用时, 闸门记下的「需要模型」步骤 (``labels``) 让哪些字段保留库里现值: 返回 (可锁字段集合, 外部 ID / 来源网址是否也保留).

    与 ``needs_model_fields`` 同一口径; 身份裁决之类整部片都不能下结论的标签让全部比较字段 (连同图片字段) 都保留.
    """
    names = needs_model_fields(labels)
    fields: set[MetadataField] = set()
    for name in names:
        try:
            fields.add(MetadataField(lock_name(name)))
        except ValueError:
            continue  # external_ids / source_urls 不是可锁字段, 见返回值第二项
    if names >= set(COMPARED_FIELDS):
        fields.update(
            (
                MetadataField.POSTER_URLS,
                MetadataField.THUMB_URLS,
                MetadataField.TRAILER_URLS,
                MetadataField.EXTRAFANART,
            )
        )
    return frozenset(fields), bool(names & set(DICT_FIELDS))


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _keys(names: Sequence[str]) -> list[str]:
    return [match_key(n) for n in names if n and n.strip()]


def candidate_values(
    outcome: SandboxOutcome, stored: Metadata, rating_cfg: RatingConfig, raw: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """沙盒算出的比较字段取值 (与 ``upsert_metadata`` 写库的口径一致)."""
    meta = outcome.metadata
    scores = {s.site: s.score for s in meta.scores}
    locked = lock_name("scores") in {str(f) for f in (stored.locked_fields or [])}
    return {
        "title": meta.title,
        "studio": meta.studio,
        "publisher": meta.publisher,
        "series": meta.series,
        "release": meta.release,
        "release_physical": meta.release_physical,
        "release_digital": meta.release_digital,
        "runtime": meta.runtime,
        "plot": normalize_long_text(meta.plot),
        "actors": [a.name for a in meta.actors],
        "tags": list(meta.tags),
        "directors": list(meta.directors),
        "scores": scores,
        "rating": compute_rating(
            scores, score_counts_from_raw(raw if raw is not None else stored.raw or {}), rating_cfg, locked=locked
        ),
        "external_ids": dict(meta.external_ids),
        "source_urls": dict(meta.source_urls),
    }


def stored_values(stored: Metadata) -> dict[str, Any]:
    return {name: getattr(stored, name) for name in COMPARED_FIELDS}


def _equal(name: str, stored: Any, candidate: Any) -> bool:
    """精确比较 (写法不同不算相等). 演员名单按顺序逐项比 (主演在前, 顺序有意义; 候选已是写库规整后的名单); 标签 / 导演只是顺序不同不算差异."""
    if name in NAME_LIST_FIELDS:
        a = [str(x) for x in (stored or [])]
        b = [str(x) for x in (candidate or [])]
        return a == b if name == "actors" else sorted(a) == sorted(b)
    if name in NAME_FIELDS:
        return _text(stored) == _text(candidate)
    if name == "rating":
        if stored is None or candidate is None:
            return stored is None and candidate is None
        return abs(float(stored) - float(candidate)) < 0.005
    if name == "scores":
        return {k: round(float(v), 2) for k, v in (stored or {}).items()} == {
            k: round(float(v), 2) for k, v in (candidate or {}).items()
        }
    if name in DICT_FIELDS:
        return dict(stored or {}) == dict(candidate or {})
    if name == "runtime":
        return (stored or None) == (candidate or None)
    return _text(stored) == _text(candidate)


def _spelling_only(name: str, stored: Any, candidate: Any) -> bool:
    """名字类字段: 精确比较不同, 但 ``match_key`` 逐项相同 (只是写法不同)."""
    if name in NAME_LIST_FIELDS:
        return _keys(list(stored or [])) == _keys(list(candidate or []))
    if name in NAME_FIELDS:
        a, b = _text(stored), _text(candidate)
        return a is not None and b is not None and match_key(a) == match_key(b)
    return False


@dataclass
class Comparison:
    status: Status
    changed: list[str] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)
    """候选与库里不同、但被锁定 (重算 / 采用都不会改) 的字段."""
    needs_model: list[str] = field(default_factory=list)
    """需要模型才算得出的比较字段 (没法比, 不计入 ``changed``)."""
    labels: list[str] = field(default_factory=list)
    spelling_only: list[str] = field(default_factory=list)
    """``changed`` 里只有写法不同 (``match_key`` 相同) 的字段, 界面单独标出."""
    detail: dict[str, dict[str, Any]] = field(default_factory=dict)
    """``changed`` 与 ``locked`` 字段的 ``{stored, candidate}``."""
    source_changes: dict[str, dict[str, str | None]] = field(default_factory=dict)
    """值没变、来源变了的字段 (库里记着取自旧 NFO 或这次身份核对挡在外面的站, 重算后取自别的站): 字段 -> ``{stored, candidate}`` 来源名.
    采用后写库刮削把来源改记成现在的站, 所以也算 ``differs``."""
    identity_marks: list[str] = field(default_factory=list)
    """(fork) 库里还留着以前用旧 NFO 当证人判出来的排除 / 搁置标记的站 (``voided_witness_marks``): 重算结果「相同」时没有任何东西去改写库里的标记;
    算 ``differs``, 采用 (离线刮削重判) 时旧标记让位给这次的判定, 或 (旧 NFO 与别的站一起判的、这次照旧沿用的) 去掉旧 NFO 这个依据."""
    identity_marks_cleared: list[str] = field(default_factory=list)
    """(fork) ``identity_marks`` 里这次该去掉标记 (不换新标记) 的旧格式键: 采用后标记不再是旧格式就算处理完, 快照带 ``_stale`` 也不算漏打."""
    identity_marks_unheld: list[str] = field(default_factory=list)
    """(fork) ``identity_marks`` 里库里是「没有正面一致」held、这次不再是的键: 采用后库里标记仍是它才算没改."""
    unmask_records: list[str] = field(default_factory=list)
    """(fork) 打码字没有被库里的还原记录完整覆盖的字段 (标题 / 系列 / 简介): 这次的判定里有记录里没有的打码处 (词表与来源都定不了的保留 / 待审也要有一条判定);
    采用 (离线刮削) 时补记."""
    unmask_missing: dict[str, list[list[Any]]] = field(default_factory=dict)
    """(fork) ``unmask_records`` 各字段库里没记上的打码判定 ``[起点, 打码写法, 状态]``: 采用后据此核对是否记上了."""
    legacy_reviews: list[str] = field(default_factory=list)
    """库里还留着的旧 NFO 判定行 (非人工处理、不是聚合规则待审、字段没锁) 的字段: 按新规则 (旧 NFO 不参与判断) 这些行会结案; 采用后写库刮削的 ``replace_nfo_reviews`` 才真正清掉它们."""
    stale_hashes: list[str] = field(default_factory=list)
    """(fork) 现行第二层记录里第一层找不到的快照哈希 (按 ``raw`` 现算、而第一层有原来那一份): 字段没变也要采用, 写库刮削才会改记."""
    stale_costars: list[str] = field(default_factory=list)
    """库里还留着的待审共演行里括号不配对的名字 (旧规则拆开的括号残段): 影片字段没变也要采用, 写库刮削整组替换共演记录才会换掉它们 (并清掉只靠它们保护的空演员)."""
    edition_reviews: list[str] = field(default_factory=list)
    """(fork) 该新增版次待审行而库里没有的字段; 采用后建行."""
    costar_changes: list[str] = field(default_factory=list)
    cast_changes: list[dict[str, Any]] = field(default_factory=list)
    """(fork, Q336) 采用后演员表会怎么变、各是什么原因 (只是预览, 不参与状态与候选哈希)."""
    """(fork) 待审的共演与库里不同 (``+名字|原因`` / ``-名字|原因``): 影片字段没变也要采用, 写库刮削整组替换共演记录才会更新. 演员字段锁着或要模型时不比."""


def barred_sites(outcome: SandboxOutcome) -> frozenset[str]:
    """(fork) 这次身份核对挡在外面的站 (排除 / 搁置, 以及因 ``_identity`` 标记没进聚合的): 库里字段来源记着它们时, 值即便相同也要改记来源."""
    sites = {str(item.get("site")) for item in (*outcome.excluded, *outcome.held)}
    sites |= {key for key, reason in outcome.not_aggregated.items() if reason.startswith("identity:")}
    return frozenset(sites)


UNMASK_LABEL = "adjudicate:unmask"
"""(fork) 打码还原裁决要模型时记下的标签."""

GATE_REJECTED_PREFIX = "gate_rejected:"
"""字段笔记的写法 ``gate_rejected:<来源键>:<理由>`` (``aggregate/engine.py`` 的 ``GATE_REJECTED_NOTE``)."""


def _gate_rejection(outcome: SandboxOutcome, name: str, stored: Any, candidate: Any) -> dict[str, str]:
    """(fork, 12-21) 候选是空、且库里这个值正是登记过的规则闸门明确拒绝的 (字段笔记 ``gate_rejected:<来源>:<理由>``, 那个来源快照里的值与库里的
    是同一个): 返回 ``{"gate_rejected": 那一条的理由}``, 自动重跑采用时这类「有值变空」照常采用 (``handlers/rule_rerun.py::lost_fields``).

    仍留给人审的 (返回空): 来源没了 / 抓取失败; 闸门拒的是别的值; 官方来源也给过这个值 (官方给的被拒多半是规则判错)."""
    if candidate not in (None, "", [], {}):
        return {}
    snapshots: Mapping[str, Any] = getattr(outcome, "written_raw", None) or {}
    keys = sorted(snapshots, key=len, reverse=True)  # 键可能带语言 (``r18dev:jp``), 先认长的
    reasons: list[str] = []
    for note in (getattr(outcome, "field_notes", None) or {}).get(name, ()):
        if not note.startswith(GATE_REJECTED_PREFIX):
            continue
        body = note.removeprefix(GATE_REJECTED_PREFIX)
        key = next((k for k in keys if body.startswith(f"{k}:")), None)
        if key is None or not _same_value(stored, snapshots[key].get(name)):
            continue
        if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES:
            return {}
        reasons.append(body.removeprefix(f"{key}:"))
    return {"gate_rejected": reasons[0]} if reasons else {}


def _reparsed_out(
    outcome: SandboxOutcome,
    name: str,
    value: Any,
    candidate: Any,
    reparsed: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, str]:
    """(fork) 候选是空、且库里这个值是某来源重新解析前的旧快照给的 (``reparsed``: 站点键 -> 旧内容)、这个来源用存着的原页重新解析后不再给 (解析规则改了): 返回 ``{"reparsed_out": 来源键}``,
    自动重跑采用时照常采用. 重新抓取后页面少了值的 (不在 ``reparsed``)、这个来源被身份排除 / 搁置、或别的来源还给着这个值的, 返回空."""
    if candidate not in (None, "", [], {}) or value in (None, "", [], {}):
        return {}
    after: Mapping[str, Any] = getattr(outcome, "written_raw", None) or {}
    barred = barred_sites(outcome)
    usable = {key: snap for key, snap in after.items() if key not in barred}
    if any(_equal(name, value, snap.get(name)) for snap in usable.values()):
        return {}
    for key in sorted(reparsed.keys() & usable.keys()):
        if usable[key].get(name) in (None, "", [], {}) and any(
            _equal(name, value, old.get(name)) for old in reparsed[key]
        ):
            return {"reparsed_out": key}
    return {}


def _nfo_dropped(stored: Metadata, name: str, candidate: Any) -> dict[str, bool]:
    """(fork) 候选是空、``name`` 是不取旧 NFO 的字段 (``NFO_NEVER_FIELDS``: 标签、系列)、库里这个值取自旧 NFO: 返回 ``{"nfo_dropped": True}``,
    自动重跑采用时照常撤下 (清单 A-41). 别的字段不标: 旧 NFO 的值按字段兜底 (清单 A-16), 不能当可撤的值清掉."""
    source = str((stored.field_sources or {}).get(name) or "")
    if name not in NFO_NEVER_FIELDS or candidate not in (None, "", [], {}) or source.split(":", 1)[0] != LEGACY_SOURCE:
        return {}
    return {"nfo_dropped": True}


def _same_value(stored: Any, refused: Any) -> bool:
    """来源的值与库里的值是同一个名字: 只有写法不同 (全半角 / 大小写 / 简繁), 或库里存的是来源打码写法还原后的 (「女子●生」存成「女子校生」, 通配对得上)."""
    ours, theirs = _text(stored), _text(refused)
    if ours is None or theirs is None:
        return False
    a, b = match_key(ours), match_key(theirs)
    return a == b or wildcard_equal(b, a)


def _newly_excluded_stale(stored: Metadata, outcome: SandboxOutcome) -> list[str]:
    """(fork) 库里没标记、这次判成另一部片的旧快照键: 字段没变也要采用, 标记才写得进库."""
    before: Mapping[str, Any] = stored.raw or {}
    return [
        key
        for key, snap in (getattr(outcome, "written_raw", None) or {}).items()
        if (old := before.get(key)) is not None
        and STALE_MARK in old
        and IDENTITY_MARK not in old
        and isinstance(mark := snap.get(IDENTITY_MARK), Mapping)
        and mark.get("state") == "excluded"
    ]


def _held_unmatched(snapshot: object) -> bool:
    """(fork) 库里这份快照标着「没有正面一致」的 held."""
    mark = snapshot.get(IDENTITY_MARK) if isinstance(snapshot, Mapping) else None
    return isinstance(mark, Mapping) and mark.get("state") == "held" and mark.get("basis") == NO_POSITIVE_DIMENSION


def _unheld_marks(stored: Metadata, outcome: SandboxOutcome) -> list[str]:
    """(fork) 库里是 held (``no_positive_match``)、这次变成别的状态或没有标记的快照键: 字段没变也要采用, 标记和身份待审才改得掉."""
    written = getattr(outcome, "written_raw", None) or {}
    return [
        key
        for key, old in (stored.raw or {}).items()
        if _held_unmatched(old) and (new := written.get(key)) is not None and not _held_unmatched(new)
    ]


def _rejudged_legacy_marks(stored: Metadata, outcome: SandboxOutcome) -> list[str]:
    """(fork) 旧格式身份标记 (``is_legacy_mark``) 这次去掉或换成新标记的快照键: 字段没变也要采用, 库里的标记才改得掉."""
    before: Mapping[str, Any] = stored.raw or {}
    return [
        key
        for key, snap in (getattr(outcome, "written_raw", None) or {}).items()
        if isinstance(old := before.get(key), Mapping)
        and is_legacy_mark(mark := old.get(IDENTITY_MARK))
        and snap.get(IDENTITY_MARK) != mark
    ]


def _compare_withdrawn(result: Comparison, stored: Metadata, outcome: SandboxOutcome, locked: Collection[str]) -> None:
    """(fork) 库里还在用被排除站的图片 / 预告片 (正在用的那张之外的也算): 记进差异, 采用时撤下."""
    raw = {**(stored.raw or {}), **(getattr(outcome, "written_raw", None) or {})}
    for name, value in withdrawn_images(stored, raw, outcome.metadata, locked).items():
        if name not in result.changed:
            result.detail[name] = withdrawal_detail(stored, name, value)
            result.changed.append(name)


def _unmask_changes(
    spans: Sequence[Mapping[str, Any]], stored: Sequence[Mapping[str, Any]]
) -> set[tuple[int, str, str]]:
    """(fork) 这次的打码判定里库里记录没有的 ``(起点, 打码写法, 状态)``. 库里是大模型填的 (或判为保留原样的, Q568)、这次待审的不算:
    离线重算不问模型, 待审只说明这次没有沿用上答复, 采用了反而把定好的变回待审. 例外: 库里判为保留、这次来源给了写法的要算."""
    have = {(item.get("start"), item.get("masked"), item.get("status")) for item in stored}
    by_model = {
        (item.get("start"), item.get("masked")): item.get("status")
        for item in stored
        if item.get("method") == UnmaskMethod.LLM and item.get("status") in (UnmaskStatus.APPLIED, UnmaskStatus.KEPT)
    }
    return {
        (item["start"], item["masked"], item["status"])
        for item in spans
        if (item["start"], item["masked"], item["status"]) not in have
        and not (
            item["status"] == UnmaskStatus.REVIEW
            and (kept := by_model.get((item["start"], item["masked"]))) is not None
            and not (kept == UnmaskStatus.KEPT and item.get("sources"))
        )
    }


def cast_preview(
    stored: Metadata,
    outcome: SandboxOutcome,
    before: Sequence[CastMember | str],
    names: Sequence[str],
    gaps: Mapping[str, Sequence[CoverageGap]] | None = None,
) -> list[dict[str, Any]]:
    """(fork, Q336) 库里名单换成候选名单时逐人的变动与原因 (精简 JSON). 解释出错只记, 返回空表, 不挡重算."""
    try:
        result = outcome.aggregate_result
        if result is None:
            return []
        changes = diff_cast(
            before,
            list(names),
            metadata_id=stored.id,
            number=stored.number,
            variant=stored.variant or "",
        )
        if not changes:
            return []
        explained = annotate_from_result(
            changes,
            result=result,
            counter=gaps,
            adopted=tuple(outcome.approved_costars),
            revoked=tuple(outcome.revoked_costars),
        )
        return [_preview_item(change) for change in explained]
    except Exception as exc:
        logger.error("cast change preview failed", metadata_id=stored.id, exc_info=True)
        failures.lost("cast_changes", "演员表改动预览没算出来", exc)
        return []


def _preview_item(change: CastChange) -> dict[str, Any]:
    return {
        "change": str(change.change),
        "person": change.person,
        "person_before": change.person_before,
        "actor_id": change.actor_id,
        "reason": str(change.reason),
        "reason_text": change.reason_text,
        "basis": {
            "listings": [{"site": i.site, "written": i.written} for i in change.listings],
            "pages": [{"site": i.site, "url": i.url} for i in change.pages],
            "counter": [
                {"site": g.site, "low": g.low, "high": g.high, "release": g.release, "neighbors": list(g.neighbors)}
                for g in change.counter
            ],
        },
    }


def compare(
    stored: Metadata,
    outcome: SandboxOutcome,
    rating_cfg: RatingConfig,
    *,
    labels: Sequence[str] = (),
    raw: Mapping[str, Any] | None = None,
    facet_preview: Mapping[str, Any] | None = None,
    legacy_review_fields: Sequence[str] = (),
    edition_review_fields: Sequence[str] = (),  # (fork)
    materialized: Materialized | None = None,
    settled_hd: Collection[str] = (),
    restored: Mapping[str, Sequence[str]] | None = None,  # (fork, Q573)
    stored_unmask: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    stale_costar_names: Sequence[str] = (),
    costar_changes: Sequence[str] = (),
    stale_hashes: Collection[str] = (),
    reparsed_sites: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    cast_before: Sequence[CastMember] | None = None,
    cast_gaps: Mapping[str, Sequence[CoverageGap]] | None = None,
) -> Comparison:
    """库里当前值 vs 沙盒算出的值. 状态: ``differs`` (有可采用的差异; 值没变但来源从旧 NFO 或被挡的站改成别的站、或有按新规则要结案的旧 NFO 判定行, 也算) >
    ``needs_model`` (只剩要模型才能算的) > ``same``."""
    have = stored_values(stored)
    want = candidate_values(outcome, stored, rating_cfg, raw)
    if facet_preview:
        want.update(facet_preview)  # 写库时名字还要经过规则 / 归并, 候选取预演后的值
    locked_now = {str(f) for f in (stored.locked_fields or [])}
    blocked = needs_model_fields(labels)
    result = Comparison(status="same", labels=list(labels))
    for name in COMPARED_FIELDS:
        if name in blocked:
            result.needs_model.append(name)
            continue
        if _equal(name, have[name], want[name]):
            continue
        spelling = _spelling_only(name, have[name], want[name])
        result.detail[name] = {
            "stored": have[name],
            "candidate": want[name],
            **({"spelling_only": True} if spelling else {}),
            # (fork) 候选里还有定不下的打码处: 列出候选写法, 采用后进「打码还原」审核由人定
            **({"unmask_review": outcome.unmask_review[name]} if name in outcome.unmask_review else {}),
            **_gate_rejection(outcome, name, have[name], want[name]),
            **_reparsed_out(outcome, name, have[name], want[name], reparsed_sites or {}),
            **_nfo_dropped(stored, name, want[name]),
        }
        if lock_name(name) in locked_now:
            result.locked.append(name)
            continue
        result.changed.append(name)
        if spelling:
            result.spelling_only.append(name)
    for name, diff in image_drift(
        stored, outcome.metadata, locked_now, materialized=materialized, settled_hd=settled_hd
    ).items():  # (fork)
        result.detail[name] = diff
        result.changed.append(name)
    for name, urls in (restored or {}).items():  # (fork, Q573) 现用网址是占位图, 重做图片时换回记过的那张
        result.detail[name] = {"stored": next(iter(getattr(stored, name) or []), None), "candidate": urls[0]}
        if name not in locked_now and name not in result.changed:
            result.changed.append(name)
    typed = retyped(stored.content_type, stored.number, getattr(outcome, "written_raw", None))  # (fork)
    if typed is not stored.content_type:
        result.detail["content_type"] = {"stored": str(stored.content_type), "candidate": str(typed)}
        result.changed.append("content_type")
    _compare_withdrawn(result, stored, outcome, locked_now)  # (fork) 被排除站供的图片
    stored_sources = dict(getattr(stored, "field_sources", None) or {})
    new_sources = dict(getattr(outcome, "field_sources", None) or {})
    barred = barred_sites(outcome)  # (fork)
    for name, was in stored_sources.items():
        now = new_sources.get(name)
        if (
            (was == LEGACY_SOURCE or was in barred)
            and now != was
            and name not in result.changed
            and name not in blocked
        ):
            if lock_name(name) in locked_now:
                continue
            result.source_changes[name] = {"stored": was, "candidate": now}
    result.legacy_reviews = sorted({f for f in legacy_review_fields if lock_name(f) not in locked_now})
    result.edition_reviews = sorted({f for f in edition_review_fields if lock_name(f) not in locked_now})  # (fork)
    rejudged = _rejudged_legacy_marks(stored, outcome)  # (fork)
    written = getattr(outcome, "written_raw", None) or {}
    result.identity_marks_cleared = sorted(key for key in rejudged if written[key].get(IDENTITY_MARK) is None)
    result.identity_marks_unheld = sorted(set(_unheld_marks(stored, outcome)) - set(rejudged))  # (fork)
    result.identity_marks = sorted(
        {
            *(getattr(outcome, "voided_witness_marks", None) or ()),
            *_newly_excluded_stale(stored, outcome),
            *rejudged,
            *result.identity_marks_unheld,
        }
    )
    if stored_unmask is not None:  # (fork) None = 调用方没给库里的记录, 不比
        for name, spans in (getattr(outcome, "unmask_spans", None) or {}).items():
            if lock_name(name) in locked_now or name in blocked:
                continue
            missing = _unmask_changes(spans, stored_unmask.get(name, ()))
            if missing:
                result.unmask_missing[name] = [list(item) for item in sorted(missing)]
        result.unmask_records = sorted(result.unmask_missing)
    result.stale_costars = sorted(set(stale_costar_names))
    result.stale_hashes = sorted(set(stale_hashes))  # (fork)
    if "actors" not in blocked and lock_name("actors") not in locked_now:  # (fork)
        result.costar_changes = sorted(set(costar_changes))
    if (
        result.changed
        or result.source_changes
        or result.legacy_reviews
        or result.edition_reviews
        or result.identity_marks
        or result.unmask_records
        or result.stale_costars
        or result.stale_hashes
        or result.costar_changes
    ):
        result.status = "differs"
    elif labels:
        result.status = "needs_model"
    if "actors" in result.changed:  # (fork, Q336)
        result.cast_changes = cast_preview(
            stored, outcome, cast_before or list(stored.actors), want["actors"], cast_gaps
        )
    return result


def site_states(outcome: Any) -> dict[str, dict[str, Any]]:
    """沙盒结果里各站的状态 (站键 -> 状态), 检查脚本直接读它, 不必自己复算; 没有任何特殊状态的站不出现.

    ``demoted`` 版次降级 (``{dimensions, reason}``); ``identity`` 身份判定 ``excluded`` / ``held`` / ``disputed`` (带 ``dimensions`` /
    ``reason`` / ``conflicts_with``); ``rescue`` 兜底站这次的结果 (``accepted`` 被采用 / ``unused`` / ``discarded`` / ``not_found`` /
    ``failed`` / ``skipped`` / ``timeout``, 带 ``reason``), ``rescue_adopted`` 是否被采用, ``rescue_fields`` 它补上的字段 (没补上为空表);
    ``same_number`` 同号多部片的挑片结果 (``status`` 为 ``picked`` 带 ``file_minutes`` / ``url``, 或 ``undecided``); ``not_aggregated``
    有快照却没进聚合的原因 (``identity:<state>`` / ``stale:<reason>``); ``remaster_dropped`` 文件不是重制版, 这个重制版快照的链接与编号不记."""
    out: dict[str, dict[str, Any]] = {}

    def entry(site: str) -> dict[str, Any]:
        return out.setdefault(site, {})

    def basis(item: Mapping[str, Any]) -> dict[str, Any]:
        return {
            k: item[k] for k in ("dimensions", "reason", "conflicts_with", "basis") if item.get(k) not in (None, [], "")
        }

    for kind, items in (("excluded", outcome.excluded), ("held", outcome.held), ("disputed", outcome.disputed)):
        for item in items:
            entry(str(item["site"]))["identity"] = {"status": kind, **basis(item)}
    for item in outcome.demoted:
        entry(str(item["site"]))["demoted"] = basis(item)
    for key, state in (getattr(outcome, "same_number", None) or {}).items():
        entry(key)["same_number"] = dict(state)
    for key, reason in (getattr(outcome, "not_aggregated", None) or {}).items():
        entry(key)["not_aggregated"] = reason
    for key in getattr(outcome, "remaster_dropped", None) or ():  # (fork, Q559)
        entry(key)["remaster_dropped"] = True
    accepted = set(outcome.rescue_accepted)
    for report in outcome.rescue_report:
        key = str(report.get("key") or report.get("site"))
        fields = sorted(report.get("fields") or [])
        entry(key).update(
            rescue=str(report.get("status")),
            rescue_adopted=key in accepted or report.get("status") == "accepted",
            rescue_fields=fields,
            **({"rescue_reason": report["reason"]} if report.get("reason") else {}),
        )
    return out


def pack_detail(
    detail: Mapping[str, Any],
    sites: Mapping[str, Any] | None = None,
    rejudge_conflict: Sequence[str] = (),
    voided_witness_marks: Sequence[str] = (),
    extra: Mapping[str, Any] | None = None,
) -> bytes:
    body: dict[str, Any] = {"fields": detail, **(extra or {})}
    if sites:
        body["sites"] = sites
    if rejudge_conflict:
        body["rejudge_conflict"] = list(rejudge_conflict)
    if voided_witness_marks:
        body["voided_witness_marks"] = list(voided_witness_marks)
    return zstd.compress(json.dumps(body, ensure_ascii=False, default=str, sort_keys=True).encode())


def unpack_detail(blob: bytes | None) -> dict[str, Any]:
    if not blob:
        return {}
    return json.loads(zstd.decompress(bytes(blob)).decode("utf-8"))


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# --- 存放 ---


async def save_run(
    store: LineageStore,
    *,
    run_id: str,
    scope: str,
    params: Mapping[str, Any],
    state: str,
    total: int,
    done: int,
    counts: Mapping[str, int],
    last_id: int | None,
    task_id: int | None,
    finished_at: str | None = None,
) -> None:
    conn = await store.connection()
    await ao.append_row(
        conn,
        RUNS,
        {
            "run_id": run_id,
            "scope": scope,
            "params": _j(params),
            "state": state,
            "total": total,
            "done": done,
            "counts": _j(dict(counts)),
            "last_id": last_id,
            "task_id": task_id,
            "finished_at": finished_at,
        },
        key={"run_id": run_id},
        source="recompute",
        decided_by="system",
    )


async def save_results(store: LineageStore, rows: Sequence[Mapping[str, Any]], *, note: str | None = None) -> None:
    """一批结果一起写: 每部片原先当前的结果行被这次的取代 (按 ``metadata_id``)."""
    if not rows:
        return
    conn = await store.connection()
    await ao.append_rows(
        conn, RESULTS, rows, key_columns=("metadata_id",), source="recompute", decided_by="system", note=note
    )


def candidate_digest(cmp: Comparison) -> str:
    """可采用的候选摘要: 可改字段 (``changed``) 的候选值哈希. 采用时核对它还等于审过的那份, 不等 (之后又重算过) 就拒绝."""
    body: dict[str, Any] = {n: cmp.detail[n]["candidate"] for n in sorted(cmp.changed)}
    if cmp.source_changes:
        body["_sources"] = cmp.source_changes
    if cmp.legacy_reviews:
        body["_legacy_reviews"] = cmp.legacy_reviews
    if cmp.edition_reviews:  # (fork)
        body["_edition_reviews"] = cmp.edition_reviews
    if cmp.identity_marks:
        body["_identity_marks"] = cmp.identity_marks
    if cmp.identity_marks_cleared:  # (fork)
        body["_identity_marks_cleared"] = cmp.identity_marks_cleared
    if cmp.identity_marks_unheld:  # (fork)
        body["_identity_marks_unheld"] = cmp.identity_marks_unheld
    if cmp.unmask_records:
        body["_unmask_records"] = cmp.unmask_records
    if cmp.stale_costars:
        body["_stale_costars"] = cmp.stale_costars
    if cmp.costar_changes:  # (fork)
        body["_costar_changes"] = cmp.costar_changes
    if cmp.stale_hashes:  # (fork)
        body["_stale_hashes"] = cmp.stale_hashes
    text = json.dumps(body, ensure_ascii=False, default=str, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def result_row(
    *,
    run_id: str,
    metadata_id: int,
    number: str,
    variant: str,
    status: Status,
    comparison: Comparison | None = None,
    blocked_side_effects: Sequence[str] = (),
    raw_only_sites: Sequence[str] = (),
    sources_only_sites: Sequence[str] = (),
    changed_sites: Sequence[str] = (),
    sites: Mapping[str, Any] | None = None,
    rejudge_conflict: Sequence[str] = (),
    voided_witness_marks: Sequence[str] = (),
    agreed_cast: Sequence[Sequence[str]] = (),
    error: str | None = None,
) -> dict[str, Any]:
    cmp = comparison
    fields = cmp.detail if cmp is not None and cmp.status == "differs" else {}
    extra = (
        {
            "source_changes": cmp.source_changes,
            "legacy_reviews": cmp.legacy_reviews,
            "edition_reviews": cmp.edition_reviews,  # (fork)
            "unmask_records": cmp.unmask_records,
            "unmask_missing": cmp.unmask_missing,
            "identity_marks": cmp.identity_marks,
            "identity_marks_cleared": cmp.identity_marks_cleared,  # (fork)
            "identity_marks_unheld": cmp.identity_marks_unheld,  # (fork)
            "stale_costars": cmp.stale_costars,
            "stale_hashes": cmp.stale_hashes,
            "costar_changes": cmp.costar_changes,
        }
        if cmp is not None
        and cmp.status == "differs"
        and (
            cmp.source_changes
            or cmp.legacy_reviews
            or cmp.edition_reviews
            or cmp.unmask_records
            or cmp.identity_marks
            or cmp.stale_costars
            or cmp.stale_hashes
            or cmp.costar_changes
        )
        else {}
    )
    if cmp is not None and cmp.status == "differs" and cmp.cast_changes:  # (fork, Q336)
        extra = {**extra, "cast_changes": cmp.cast_changes}
    if agreed_cast and fields:  # (fork) 两个独立站点组一致的完整演员表, 自动采用据此撤下单一来源补入的人
        extra = {**extra, "agreed_cast": [list(names) for names in agreed_cast]}
    return {
        "run_id": run_id,
        "metadata_id": metadata_id,
        "number": number,
        "variant": variant,
        "status": status,
        "changed_fields": _j(cmp.changed) if cmp else "[]",
        "needs_model": _j(cmp.labels) if cmp else "[]",
        "locked_fields": _j(cmp.locked) if cmp else "[]",
        "blocked_side_effects": _j(list(blocked_side_effects)),
        "raw_only_sites": _j(list(raw_only_sites)),
        "sources_only_sites": _j(list(sources_only_sites)),
        "changed_sites": _j(list(changed_sites)),
        "spelling_only": _j(cmp.spelling_only) if cmp else "[]",
        "digest": candidate_digest(cmp) if cmp is not None and cmp.status == "differs" else None,
        "detail": pack_detail(fields, sites, rejudge_conflict, voided_witness_marks, extra)
        if fields or sites or rejudge_conflict or voided_witness_marks or extra
        else None,
        "error": error,
    }


def inputs_digest(*parts: Any) -> str:
    """一部片重算时输入的摘要: 输入 (主库当前值、各站快照、规则与设置、代码版本) 没变, 上次「要模型」的结果就还成立, 不必再把整条管线跑一遍."""
    text = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:24]


async def previous_needs_model(store: LineageStore, metadata_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """这些片当前的结果行里「要模型」的那些 (含摘要); 其它状态的不返回. 复用时整行拷贝, 只换运行编号."""
    if not metadata_ids:
        return {}
    conn = await store.connection()
    marks = ",".join("?" * len(metadata_ids))
    async with conn.execute(
        f"SELECT * FROM {RESULTS} WHERE superseded_by IS NULL AND status = 'needs_model' "
        f"AND inputs_digest IS NOT NULL AND metadata_id IN ({marks})",
        list(metadata_ids),
    ) as cur:
        names = [d[0] for d in cur.description]
        return {int(r[names.index("metadata_id")]): dict(zip(names, r, strict=True)) for r in await cur.fetchall()}


async def needs_model_movie_ids(store: LineageStore, prefix: str) -> set[int]:
    """当前结果行里「要模型」标签以 ``prefix`` 开头的片 (如 ``translate`` = 上次重算因为没开模型而没法翻译的片).

    (fork) 只看标签不看状态: 同一部片还有别的差异时状态记的是 ``differs``, 照样要模型."""
    if not Path(store.path).exists():  # (fork) 第二层还没建: 没有结果行, 不为查一下去建库
        return set()
    conn = await store.connection()
    async with conn.execute(
        f"SELECT metadata_id FROM {RESULTS} WHERE superseded_by IS NULL "
        f"AND EXISTS (SELECT 1 FROM json_each({RESULTS}.needs_model) WHERE value LIKE ? || '%')",
        [prefix],
    ) as cur:
        return {int(r[0]) for r in await cur.fetchall()}


async def translation_pending_movie_ids(store: LineageStore) -> set[int]:
    """(fork) 上次重算记下要模型的片: 缺译文 (``translate``) 或打码还原裁决 (``adjudicate:unmask``)."""
    translating = await needs_model_movie_ids(store, "translate")
    return translating | await needs_model_movie_ids(store, UNMASK_LABEL)


async def differs_movie_ids(store: LineageStore) -> set[int]:
    """(fork) 当前结果行还是「有差异」(没采用的) 的片."""
    if not Path(store.path).exists():
        return set()
    conn = await store.connection()
    rows = await ao.current_rows(conn, RESULTS, {"status": "differs"})
    return {int(row["metadata_id"]) for row in rows}


async def run_metadata_ids(store: LineageStore, run_id: str) -> set[int]:
    """(fork) 这次运行已经写进结果表 (且没被后来的运行取代) 的片: 不按 id 顺序跑的运行据此续跑."""
    conn = await store.connection()
    async with conn.execute(
        f"SELECT metadata_id FROM {RESULTS} WHERE superseded_by IS NULL AND run_id = ?", [run_id]
    ) as cur:
        return {int(r[0]) for r in await cur.fetchall()}


def reused_row(previous: Mapping[str, Any], run_id: str) -> dict[str, Any]:
    """把上次的「要模型」结果行拷成这次运行的一行 (去掉底座列, 换运行编号)."""
    row = {k: v for k, v in previous.items() if k != "id" and k not in ao.COMMON_COLUMNS}
    row["run_id"] = run_id
    return row


def _decode(row: dict[str, Any], *, with_detail: bool) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k not in ("detail", "inputs_digest")}
    for key in (
        "changed_fields",
        "needs_model",
        "locked_fields",
        "blocked_side_effects",
        "raw_only_sites",
        "sources_only_sites",
        "changed_sites",
        "spelling_only",
    ):
        out[key] = json.loads(row.get(key) or "[]")
    if with_detail:
        unpacked = unpack_detail(row.get("detail"))
        out["detail"] = unpacked.get("fields", {})
        out["sites"] = unpacked.get("sites", {})
        out["rejudge_conflict"] = unpacked.get("rejudge_conflict", [])
        out["voided_witness_marks"] = unpacked.get("voided_witness_marks", [])
        out["source_changes"] = unpacked.get("source_changes", {})
        out["legacy_reviews"] = unpacked.get("legacy_reviews", [])
        out["edition_reviews"] = unpacked.get("edition_reviews", [])  # (fork)
        out["unmask_records"] = unpacked.get("unmask_records", [])
        out["stale_costars"] = unpacked.get("stale_costars", [])
        out["stale_hashes"] = unpacked.get("stale_hashes", [])  # (fork)
        out["costar_changes"] = unpacked.get("costar_changes", [])  # (fork)
        out["cast_changes"] = unpacked.get("cast_changes", [])  # (fork, Q336)
    return out


# (fork) 逐片结果的排序字段 (``RecomputeResultSortField`` 的值) -> SQL 表达式 (白名单; 请求值不进 SQL).
# 状态按语义顺序 (有差异 -> 要模型 -> 失败 -> 相同), 不按字母.
_RESULT_SORT_COLUMNS = {
    "number": "number {d}",
    "status": "CASE status WHEN 'differs' THEN 0 WHEN 'needs_model' THEN 1 WHEN 'failed' THEN 2 WHEN 'no_online_source' THEN 3 ELSE 4 END {d}",
    "changed_fields": "json_array_length(changed_fields) {d}, changed_fields",  # 先按个数, 再按字段键文本
}


async def unfinished_run_of(store: LineageStore, task_id: int, params: Mapping[str, Any]) -> str | None:
    """(fork) 这个任务按同样的参数开过、没跑完的运行: 停机后放回队列的同一个任务接着它跑.

    任务编号可能被重用, 参数对不上的不认; 同样参数的只看最新那次, 它已经跑完就从头开新的."""
    conn = await store.connection()
    rows = await ao.current_rows(conn, RUNS, {"task_id": task_id}, order_by="id")
    for row in reversed(rows):
        stored = json.loads(row.get("params") or "{}")
        stored.pop("processes_used", None)  # 开跑后才记的实际进程数, 不是任务参数
        if stored == dict(params):
            return None if row["state"] == "done" else str(row["run_id"])
    return None


async def list_runs(store: LineageStore, limit: int = 50) -> list[dict[str, Any]]:
    conn = await store.connection()
    rows = await ao.current_rows(conn, RUNS, order_by="id")
    out = []
    for row in reversed(rows[-limit:]):
        row = dict(row)
        row["params"] = json.loads(row.get("params") or "{}")
        row["counts"] = json.loads(row.get("counts") or "{}")
        out.append(row)
    return out


async def get_run(store: LineageStore, run_id: str) -> dict[str, Any] | None:
    conn = await store.connection()
    rows = await ao.current_rows(conn, RUNS, {"run_id": run_id})
    if not rows:
        return None
    row = dict(rows[-1])
    row["params"] = json.loads(row.get("params") or "{}")
    row["counts"] = json.loads(row.get("counts") or "{}")
    return row


async def list_results(
    store: LineageStore,
    run_id: str,
    *,
    status: str | None = None,
    field_name: str | None = None,
    offset: int = 0,
    limit: int = 50,
    sort: RecomputeResultSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> tuple[list[dict[str, Any]], int]:
    """某次运行的当前结果行 (被后来的运行取代的不算), 按番号排 (``sort`` 给定时先按所选字段, 同键仍按番号、id, 翻页才稳定); ``field_name`` 筛 ``changed_fields`` 含该字段的. 返回 (一页, 总数).
    过滤与分页都在 SQL 里做 (不把整次运行的结果拉进内存); 不取 ``detail`` 大字段."""
    conn = await store.connection()
    async with conn.execute(f"PRAGMA table_info({RESULTS})") as cur:
        columns = [str(r[1]) for r in await cur.fetchall() if str(r[1]) != "detail"]
    clauses = ["superseded_by IS NULL", "run_id = ?"]
    params: list[Any] = [run_id]
    if status:
        clauses.append("status = ?")
        params.append(status)
    if field_name:
        clauses.append("EXISTS (SELECT 1 FROM json_each(changed_fields) WHERE value = ?)")
        params.append(field_name)
    where = " AND ".join(clauses)
    async with conn.execute(f"SELECT COUNT(*) FROM {RESULTS} WHERE {where}", params) as cur:
        counted = await cur.fetchone()
        total = int(counted[0]) if counted else 0
    order_by = "number, id"
    if sort is not None:
        direction = "DESC" if order == "desc" else "ASC"
        order_by = f"{_RESULT_SORT_COLUMNS[sort].format(d=direction)}, number, id"
    async with conn.execute(
        f"SELECT {', '.join(columns)} FROM {RESULTS} WHERE {where} ORDER BY {order_by} LIMIT ? OFFSET ?",
        [*params, max(1, limit), max(0, offset)],
    ) as cur:
        rows = [dict(zip(columns, r, strict=True)) for r in await cur.fetchall()]
    return [_decode(r, with_detail=False) for r in rows], total


async def list_rescrape_needs(
    store: LineageStore, run_id: str, metadata_ids: Sequence[int] | None = None
) -> dict[int, list[str]]:
    """某次运行里「需要定向重刮」的影片 (影片 id -> 站名): 跨站一致性判这些站选错了片, 但离线重算只读缓存不能联网重取
    (``sites[站].same_number.status == needs_rescrape``). 只看当前结果行; 给 ``metadata_ids`` 时只看这些影片."""
    return {mid: sites for mid, (sites, _hint) in (await list_rescrape_plan(store, run_id, metadata_ids)).items()}


async def list_rescrape_plan(
    store: LineageStore, run_id: str, metadata_ids: Sequence[int] | None = None
) -> dict[int, tuple[list[str], dict[str, Any]]]:
    """同 ``list_rescrape_needs``, 另带胜出那部片的线索 (``same_number.hint``; 没有记录时为空字典): 定向重刮第一次请求就带上."""
    conn = await store.connection()
    wanted = set(metadata_ids) if metadata_ids is not None else None
    out: dict[int, tuple[list[str], dict[str, Any]]] = {}
    async with conn.execute(
        f"SELECT metadata_id, detail FROM {RESULTS} WHERE superseded_by IS NULL AND run_id = ? AND detail IS NOT NULL",
        (run_id,),
    ) as cur:
        rows = await cur.fetchall()
    for metadata_id, blob in rows:
        if wanted is not None and metadata_id not in wanted:
            continue
        sites = unpack_detail(blob).get("sites", {})
        names = sorted(
            {
                str(key).split(":", 1)[0]
                for key, state in sites.items()
                if isinstance(state, Mapping) and (state.get("same_number") or {}).get("status") == "needs_rescrape"
            }
        )
        hint: dict[str, Any] = {}
        for state in sites.values():
            if (
                isinstance(state, Mapping)
                and (note := state.get("same_number"))
                and note.get("status") == "needs_rescrape"
            ):
                hint = dict(note.get("hint") or hint)
        if names:
            out[int(metadata_id)] = (names, hint)
    return out


async def get_result(store: LineageStore, metadata_id: int) -> dict[str, Any] | None:
    conn = await store.connection()
    rows = await ao.current_rows(conn, RESULTS, {"metadata_id": metadata_id})
    return _decode(rows[-1], with_detail=True) if rows else None
