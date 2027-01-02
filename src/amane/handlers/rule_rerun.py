"""(fork) 影片规则登记的自动重跑: 规则合入之后存量不会自己按新规则重算, 这里让开发版启动后自动补上.

形状: 启动时 (``app/bootstrap.py``, worker 启动前) ``queue_rule_rerun`` 找出还没重跑过的影片登记 (``RULE_CHANGES`` 里
``subject=movie`` 且 ``lineage/rule_reruns.py`` 没有记录的), 排一次全库离线重算 (``RecomputePayload`` 带 ``adopt_differs`` 与
``rule_change_ids``, 不调模型); 重算跑完时 (``handlers/recompute.py``) 用 ``adopt_followups`` 对这次运行「有差异」的片排离线采用
(后继任务, 与 ``POST /api/recompute/adopt`` 同一份载荷 ``adopt_payload``); 重算与采用都做完才记这些登记已重跑 (``handlers/facet_rule_rerun.py``).

- **不自动采用的**: 有字段从有值变成空 (``lost_fields``; 登记过的规则闸门明确拒绝造成 (差异明细带 ``gate_rejected``, 如系列闸) 或重新解析后来源不再给 (``reparsed_out``), 且标题 / 片商 / 发行日 / 片长都不变的除外) 的片留在结果里等人在「离线重算」里审, 只列进任务结果的 ``auto_held``;
  规则缺陷最常见的样子就是把一批片的某个字段清空, 这类改动要人看过.
- **不排的**: 库里没有影片时直接记成已重跑 (第二层还没建时不记, 也不建库); 已有离线重算在排队 / 运行时这次不排, 它结束的分组通知里再排;
  重算被取消 / 失败 / 重启打断不记已重跑, 下次启动接着那次运行记下的位置做 (代码没变时; ``resumable_run_id``).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..aggregate.edition_decision import DEFAULT_TOLERANCE, EditionTolerance
from ..aggregate.rescue import RescueReason
from ..aggregate.stale import IDENTITY_MARK
from ..crawlers.cast_names import clean_cast_names
from ..db.models import TaskGroupKind, TaskType
from ..lineage import append_only as ao
from ..lineage import recompute as store_api
from ..lineage.rule_changes import RULE_CHANGES, RuleChange
from ..lineage.rule_reruns import mark_rerun, rerun_rule_ids, resumable_run_id
from ..utils.name_key import match_key
from .models import RecomputePayload, ScrapePayload
from .protocol import FollowupTask
from .rule_targets import movie_targets  # (fork)

if TYPE_CHECKING:
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from ..sources.store import SourcesStore

logger = structlog.get_logger()

ADOPT_PRIORITY = -1
"""自动采用排在用户手动提交的任务之后."""


def adopt_payload(meta: Metadata, run_id: str | None = None) -> ScrapePayload:
    """采用一部片的重算结果: 来源库快照、不请求、不调模型 (``offline``), 不整理. ``run_id`` (Q336) 是来自哪次重算."""
    return ScrapePayload(
        number=meta.number,
        content_type=meta.content_type,
        variant=meta.variant or "",
        offline=True,
        no_organize=True,
        adopt_run_id=run_id,
    )


def _empty(value: Any) -> bool:
    return value is None or value == "" or (isinstance(value, Sequence | Mapping) and not value)


FILM_FIELDS = frozenset({"title", "studio", "release", "runtime"})
"""(fork) 认「是哪一部片」的字段: 它们会改时, 别的字段变空可能是换成了另一部片的后果, 不能只凭闸门的理由放行."""


def _withdrawn(key: str, sites: Mapping[str, Any]) -> bool:
    """(fork) 这个键 (``站`` 或 ``站:语言``) 的快照是不是被身份排除或降级了. 按键认: 同站另一语言的键被排除不算.

    本次判定按站名记 (盖住它的各语言键); 只记在 ``not_aggregated`` 里的是这次没重取也没重判的旧快照, 按完整键."""
    own = sites.get(key) or {}
    if own.get("remaster_dropped"):  # (fork, Q559) 另一版重制的链接和编号本来就不记
        return True
    if own.get("identity") or own.get("demoted") or own.get("not_aggregated") == "identity:excluded":
        return True
    whole = sites.get(key.split(":", 1)[0]) or {}
    return not own.get("not_aggregated") and bool(whole.get("identity") or whole.get("demoted"))


def _only_unverified(key: str, sites: Mapping[str, Any], raw: Mapping[str, Any]) -> bool:
    """(fork, Q558) 这个键被排除只是因为兜底结果没核实 (``rescue_unsure``: 一致的维度不够, 没有冲突). 本次判定给了理由的以本次为准,
    没重判的 (离线重算不放行这类标记) 看快照上的标记."""
    own = sites.get(key) or sites.get(key.split(":", 1)[0]) or {}
    mark = own.get("identity")
    if not mark:
        snapshot = raw.get(key)
        mark = snapshot.get(IDENTITY_MARK) if isinstance(snapshot, Mapping) else None
    return isinstance(mark, Mapping) and mark.get("reason") == str(RescueReason.UNSURE)


def lost_refs(
    detail: Mapping[str, Any],
    changed: Collection[str],
    sites: Mapping[str, Any],
    raw: Mapping[str, Any] | None = None,
) -> list[str]:
    """(fork) 链接 / 站内编号少了键、而那个键没有被身份排除或降级的字段: 同样不自动采用. ``raw`` 是影片的原始快照:
    只因没核实被排除的站 (``_only_unverified``) 不算被排除, 删它的链接也留给人看 (Q558)."""
    out = []
    for name in ("external_ids", "source_urls"):
        diff = detail.get(name)
        if name not in changed or not isinstance(diff, Mapping):
            continue
        missing = set(diff.get("stored") or {}) - set(diff.get("candidate") or {})
        if not all(_withdrawn(key, sites) and not _only_unverified(key, sites, raw or {}) for key in missing):
            out.append(name)
    return out


def lost_fields(detail: Mapping[str, Any], changed: Collection[str]) -> list[str]:
    """会改的字段 (``changed``) 里库里有值、算出来是空的; 差异明细 (``{字段: {stored, candidate}}``) 还含锁定字段, 采用不改, 不算.

    (fork) 规则闸门明确拒绝造成的变空 (明细带 ``gate_rejected``)、和库里值来自旧快照而重新解析后来源不再给的 (``reparsed_out``)、库里值取自旧 NFO 现在撤下的 (``nfo_dropped``) 不算,
    但只在标题 / 片商 / 发行日 / 片长都不变时: 它们也要变的留给人审 (27ID-009)."""
    same_film = FILM_FIELDS.isdisjoint(changed)
    return sorted(
        name
        for name, diff in detail.items()
        if name in changed
        and isinstance(diff, Mapping)
        and not _empty(diff.get("stored"))
        and _empty(diff.get("candidate"))
        and not (same_film and (diff.get("gate_rejected") or diff.get("reparsed_out") or diff.get("nfo_dropped")))
    )


def pending_movie_rules(done: set[str], changes: Sequence[RuleChange] = RULE_CHANGES) -> list[str]:
    """现在可以重跑的影片登记; 还要等别的登记做完的 (``RuleChange.after``) 不算."""
    known = {c.id for c in changes}
    return [
        c.id
        for c in changes
        if c.subject == "movie" and c.id not in done and all(i in done for i in c.after if i in known)
    ]


def reparse_sites(pending: Collection[str], changes: Sequence[RuleChange] = RULE_CHANGES) -> list[str]:
    """这批登记里解析代码改过的来源, 合并去重."""
    return list(dict.fromkeys(site for c in changes if c.id in pending for site in c.reparse))


async def queue_rule_rerun(
    repo: Repository,
    store: LineageStore | None,
    changes: Sequence[RuleChange] = RULE_CHANGES,
    *,
    sources: SourcesStore | None = None,
    edition_tolerance: EditionTolerance = DEFAULT_TOLERANCE,
) -> int | None:
    """有还没重跑过的影片登记时排一次全库离线重算 (带自动采用), 返回任务 id; 没排返回 ``None``.
    都标了 ``affected_only`` 时只算受影响的片 (``rule_targets.py``), 一部都没有也照排: 记完成、排补取都跟在它后面."""
    if store is None:
        return None
    if not await repo.has_live_metadata():
        # 库里没有影片: 记成已重跑; 第二层还没建 (新装) 时不为记这一笔去建库, 之后刮进来的片会让下次启动重算一遍 (结果都是相同)
        if Path(store.path).exists():
            await mark_rerun(store, pending_movie_rules(await rerun_rule_ids(store), changes), run_id="", task_id=None)
        return None
    pending = pending_movie_rules(await rerun_rule_ids(store), changes)
    if not pending:
        return None
    # (fork) 全是「只算受影响的片」的登记时缩小范围 (现查; 空范围也照样排, 跑完才走得到补取与记完成)
    marked = {c.id for c in changes if c.affected_only}
    narrowed = all(rule_id in marked for rule_id in pending)
    ids = (
        sorted(await movie_targets(pending, repo, store, sources, edition_tolerance=edition_tolerance))
        if narrowed
        else []
    )
    params: dict[str, object] = {"source": "rule_rerun", "rule_changes": len(pending)}
    if narrowed:
        params["affected_films"] = len(ids)
    group = await repo.create_task_group(TaskGroupKind.RECOMPUTE, "", params)
    task = await repo.create_task_if_none_active(
        TaskType.RECOMPUTE,
        RecomputePayload(
            scope="metadata_ids" if narrowed else "all",
            metadata_ids=ids,
            adopt_differs=True,
            rule_change_ids=pending,
            reparse_sites=reparse_sites(pending, changes),
            run_id=await resumable_run_id(store, pending),
        ),
        group_id=group.id,
    )
    if task is None:
        if group.id is not None:
            await repo.delete_task_group_if_empty(group.id)
        logger.info("rule rerun deferred, recompute already active", rule_changes=len(pending))
        return None
    logger.info("rule rerun queued", task_id=task.id, rule_changes=pending)
    if narrowed:
        logger.info("rule rerun limited to affected films", rule_changes=pending, films=len(ids), task_id=task.id)
    return task.id


def _people(value: object) -> set[str]:
    """(fork) 名单里的人 (同一名字的不同写法合并、占位值去掉)."""
    items = value if isinstance(value, list) else []
    names = (str(item.get("name", "")) if isinstance(item, Mapping) else str(item) for item in items)
    return {match_key(cleaned) for name in names for cleaned in clean_cast_names(name)}


def superseded_costars(
    detail: Mapping[str, Any], agreed: Sequence[Sequence[str]], single_source: Collection[str]
) -> list[str]:
    """(fork) 两个独立站点组的完整演员表一致 (``agreed``), 且其中一份的人都在算出的名单里时, 只靠单一来源补进、两份名单都没有的人撤下属于预期."""
    diff = detail.get("actors")
    if not isinstance(diff, Mapping) or not agreed:
        return []
    candidate = _people(diff.get("candidate"))
    lists = [_people(list(names)) for names in agreed]
    if not any(people and people <= candidate for people in lists):
        return []
    listed = set().union(*lists)
    return [name for name in single_source if not _people([name]) & listed]


def fewer_actors(detail: Mapping[str, Any], changed: Collection[str], expected: Collection[str] = ()) -> bool:
    """(fork) 演员会变少 (同一名字的不同写法合并、占位值去掉不算). ``expected`` 是撤下属于预期的人 (只凭演员资料页补进来的): 不算变少."""
    diff = detail.get("actors")
    if "actors" not in changed or not isinstance(diff, Mapping):
        return False
    ignored = _people(list(expected))
    return len(_people(diff.get("candidate")) - ignored) < len(_people(diff.get("stored")) - ignored)


async def adopt_followups(
    repo: Repository, store: LineageStore, run_id: str, *, hold_fewer_actors: bool = False
) -> tuple[list[FollowupTask], list[int]]:
    """这次运行里当前结果为「有差异」的片: 可自动采用的排离线采用, 有字段变空的不采用. 返回 (后继任务, 不采用的影片 id)."""
    conn = await store.connection()
    rows = await ao.current_rows(conn, store_api.RESULTS, {"run_id": run_id, "status": "differs"})
    followups: list[FollowupTask] = []
    held: list[int] = []
    for row in rows:
        metadata_id = int(row["metadata_id"])
        unpacked = store_api.unpack_detail(row.get("detail"))
        detail = unpacked.get("fields", {})
        changed = json.loads(row.get("changed_fields") or "[]")
        expected: list[str] = []
        if hold_fewer_actors:
            expected = await repo.page_added_costar_names(metadata_id)
            if agreed := unpacked.get("agreed_cast"):
                single = await repo.single_source_costar_names(metadata_id)
                expected += superseded_costars(detail, agreed, single)
        meta = await repo.get_metadata(metadata_id)
        if (
            lost_refs(detail, changed, unpacked.get("sites") or {}, meta.raw if meta is not None else None)
            or lost_fields(detail, changed)
            or (hold_fewer_actors and fewer_actors(detail, changed, expected))
        ):
            held.append(metadata_id)
            continue
        if meta is None:
            continue
        followups.append(
            FollowupTask(
                key=f"adopt:{metadata_id}",
                task_type=TaskType.SCRAPE,
                payload=adopt_payload(meta, run_id).model_dump(mode="json"),
                priority=ADOPT_PRIORITY,
            )
        )
    return followups, sorted(held)
