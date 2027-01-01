"""RECOMPUTE: 离线重算. 用来源库的当前快照、按当前规则与设置, 在沙盒里跑一遍刮削管线 (``ScrapeHandler`` + ``scrape_sandbox``), 与主库里这部片的当前值比对.

复用刮削管线本身, 不另写一套聚合; 不请求网站、不读 NAS、不写主库 / 第二层的取值与判定 / NFO / 图片, 默认不调模型;
只有 ``adopt_differs`` (规则登记的自动重跑, ``handlers/rule_rerun.py``) 才在跑完后排离线采用的后续任务.
只写第二层 ``lineage.db`` 里的 ``recompute_runs`` / ``recompute_results`` (见 ``lineage/recompute.py``). 采用重算结果走 ``ScrapePayload(offline=True)`` 的普通刮削.

按影片 id 升序分批; 每批结束写一次结果与进度 (含 ``last_id``), 取消 / 中断后用 ``run_id`` 续跑; 单部片失败只记 ``failed``, 不影响其它.
(fork) 批内同时跑 ``concurrency`` 部 (沙盒、模型闸门、记录器都是 ContextVar, 各部互不串); 结果按 id 顺序落表, 游标仍只在整批落表后推进.
(fork) 可分给几个子进程算 (``recompute_pool``, 本进程只分发与落表); 子进程起不来时退回本进程计算. 允许调模型时各子进程共用父进程建的模型并发名额
(``llm/shared_slots.py``), 合起来不超过 ``llm.max_concurrency`` 与 CLI 的并发上限.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures  # (fork, Q336)
from ..aggregate.edition_decision import EditionFacts, EditionTolerance, conflicting_minutes  # (fork)
from ..build_info import code_version
from ..db.raw_archive import payload_sha256
from ..lineage import recompute as store_api
from ..lineage import runtime as lineage_runtime
from ..lineage.cast_changes import CastMember, ChangeKind, diff_cast  # (fork, Q336)
from ..lineage.first_layer import match_first_layer  # (fork)
from ..lineage.image_drift import last_materialized
from ..lineage.recorder import still_holders  # (fork)
from ..lineage.rule_changes import RULE_CHANGES, _last_processed_times
from ..lineage.store import JUDGMENTS, VALUES, VERDICTS  # (fork)
from ..llm.offline import OfflineGate, offline_gate
from ..llm.shared_slots import SharedModelSlots
from ..observability.recorder import get_task_id, suppress_recorder
from ..release_version.detect import usable_snapshots  # (fork)
from ..release_version.service import edition_conflict_answered, load_file_facts  # (fork)
from ..sources import runtime as sources_runtime
from ..sources.reparse import reparse_movies  # (fork)
from ..sources.reparse_sync import sync_reparsed  # (fork)
from .mirror_fill import fill_from_mirror  # (fork)
from .models import RecomputePayload, RecomputeResult, ScrapePayload
from .protocol import FollowupTask, RetryPlan, TaskHandler, TaskResult
from .recompute_pool import PoolUnavailable, RecomputePool, WorkerEntry, WorkerJob, auto_processes
from .rule_rerun import adopt_followups
from .scrape_sandbox import Sandbox, build_sandbox_raw, current_snapshots, sandbox
from .translation_retry import retry_followups  # (fork)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from ..config import RatingConfig
    from ..crawlers.r18dev import R18Database
    from ..db.facet_rules import RulesByKind
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from ..sources.store import SourcesStore
    from .scrape import ScrapeHandler

logger = structlog.get_logger()

__all__ = ["RecomputeHandler"]

CLI_TIMEOUT_SECONDS = 60.0
"""(fork) 重算里本机 Claude CLI 单次调用的时限 (设置里的更短时用设置的). 12-21 全库重算 81 次打码还原裁决中位 7 秒、P90 10 秒;
卡住的那一次 180 秒没有任何输出, 重试 5 秒就答完. 到时限后照旧由 CLI 客户端马上重试一次, 同批其它片不受影响."""


class RecomputeHandler(TaskHandler[RecomputePayload, RecomputeResult]):
    def __init__(
        self,
        repo: Repository,
        scrape: ScrapeHandler,
        rating_config: Callable[[], RatingConfig],
        llm_concurrency: Callable[[], int] = lambda: 2,
        *,
        worker: tuple[WorkerEntry, Path] | None = None,
        cli_concurrency: Callable[[], int] = lambda: 5,
        r18_db: R18Database | None = None,
    ) -> None:
        super().__init__(payload_t=RecomputePayload, result_t=RecomputeResult)
        self._repo = repo
        self._scrape = scrape
        self._rating_config = rating_config
        self._llm_concurrency = (
            llm_concurrency  # (fork) 调模型时同时重算几部的上限: 跟翻译器的并发名额 (llm.max_concurrency)
        )
        self._worker = worker  # (fork) 子进程入口与数据目录; 不给 (精简构造、测试) 时只在本进程计算
        self._r18_db = r18_db  # (fork) 本机 r18 镜像, 存量补项用 (``mirror_fill``)
        self._cli_concurrency = cli_concurrency  # (fork) 子进程共用的 CLI 并发名额 (``nfo_import.cli_max_concurrency``)

    async def _select(self, payload: RecomputePayload, lineage: LineageStore) -> list[int]:
        """范围 (``scope``) 再按字段组 (``fields``) 与来源站 (``sites``) 缩小; 几类条件取交集, 字段组与来源站内部取并集."""
        ids = await self._select_scope(payload, lineage)
        if not (payload.fields or payload.sites):
            return ids
        keep: set[int] | None = None
        if payload.fields:
            keep = await self._repo.metadata_ids_filtered(fields=[f for f in payload.fields if f != "translation"])
            if "translation" in payload.fields:
                translating = await store_api.translation_pending_movie_ids(lineage)
                keep = translating if len(payload.fields) == 1 else keep | translating
        if payload.sites:
            by_site = await self._repo.metadata_ids_filtered(sites=payload.sites)
            keep = by_site if keep is None else keep & by_site
        assert keep is not None
        return [i for i in ids if i in keep]

    async def _select_scope(self, payload: RecomputePayload, lineage: LineageStore) -> list[int]:
        if payload.scope == "metadata_ids":
            return sorted(set(payload.metadata_ids))
        live = sorted(await self._repo.live_metadata_ids())
        if payload.scope == "all":
            return live
        if payload.scope == "rule_change_id":
            change = next((c for c in RULE_CHANGES if c.id == payload.rule_change_id), None)
            if change is None or change.subject != "movie":
                raise ValueError(f"没有这条影片规则变更: {payload.rule_change_id}")
            since = change.effective_at
        else:
            if payload.stale_since is None:
                raise ValueError("scope=stale_since 要给 stale_since")
            since = payload.stale_since if payload.stale_since.tzinfo else payload.stale_since.replace(tzinfo=UTC)
        times = await _last_processed_times(lineage)
        return [i for i in live if (t := times.get(i)) is None or t < since]

    async def _reparse(
        self, sites: list[str], ids: list[int], sources: SourcesStore, lineage: LineageStore, run_id: str
    ) -> None:
        async def progress(done: int, total: int) -> None:
            await self.report_progress(done, total, "reparse")

        numbers = await self._repo.get_metadata_numbers(ids)
        await reparse_movies(
            sources,
            lineage,
            sites=sites,
            metadata_ids=set(ids),
            numbers={number.upper() for number in numbers.values()},
            roster=await self._repo.actor_match_entities(),
            run_id=run_id,
            task_id=get_task_id(),
            progress=progress,
        )
        await sync_reparsed(self._repo, sources, ids)
        if "r18dev_mirror" in sites and self._r18_db is not None:  # (fork) 查询规则改了: 重新解析补不出, 重查本机镜像
            await fill_from_mirror(self._repo, sources, self._r18_db, ids, task_id=get_task_id(), progress=progress)

    async def handle(self, payload: RecomputePayload) -> TaskResult[RecomputeResult]:
        lineage = lineage_runtime.get_store()
        sources = sources_runtime.get_store()
        if lineage is None or sources is None:
            return TaskResult(success=False, error="第二层 (lineage.db) 或来源库 (sources.db) 未启用, 无法离线重算")
        started = time.monotonic()
        try:
            ids = await self._select(payload, lineage)
        except ValueError as exc:
            return TaskResult(success=False, error=str(exc))
        params = payload.model_dump(mode="json", exclude={"metadata_ids"})
        params["metadata_count"] = len(payload.metadata_ids)
        task_id = get_task_id()
        resumed = None  # (fork) 停机后放回队列的任务接着上次的运行, 不从头再算
        if payload.run_id is None and task_id is not None:
            resumed = await store_api.unfinished_run_of(lineage, task_id, params)
        earlier = payload.run_id or resumed
        run_id = earlier or uuid.uuid4().hex[:12]
        if payload.reparse_sites:  # (fork) 解析代码改过: 先把存着的原文重新解析成新快照, 下面照常重算
            await self._reparse(payload.reparse_sites, ids, sources, lineage, run_id)
        previous = await store_api.get_run(lineage, run_id) if earlier else None
        counts: Counter[str] = Counter((previous or {}).get("counts") or {})
        if payload.allow_model_calls:
            # (fork) 用户 2026-12-21 定: 先译日文, 简介是英文的片排到最后, 日文都译完再切英译模型统一译 (见 ``llm/model_switch``).
            # 不按 id 顺序跑, 续跑看这次运行已经写进结果表的片, 不看游标.
            after = payload.after_id
            if after is not None:
                ids = [i for i in ids if i > after]
            if previous is not None:
                finished = await store_api.run_metadata_ids(lineage, run_id)
                ids = [i for i in ids if i not in finished]
            english = await self._repo.romanized_plot_ids()
            ids = [i for i in ids if i not in english] + [i for i in ids if i in english]
        elif payload.scope == "metadata_ids" and payload.rule_change_ids and payload.after_id is None:
            # (fork) 规则重跑缩小过的范围是排任务时现查的, 接着上次做时可能多出 id 更小的片: 按做过的跳过, 不看游标
            after = None
            if previous is not None:
                finished = await store_api.run_metadata_ids(lineage, run_id)
                ids = [i for i in ids if i not in finished]
        else:
            after = payload.after_id if payload.after_id is not None else (previous or {}).get("last_id")
            if after is not None:
                ids = [i for i in ids if i > after]
        total = len(ids) + int(counts["done"])
        rating_cfg = self._rating_config()

        async def save(state: str, last_id: int | None) -> None:
            """游标与计数只反映「结果已写进结果表」的那些片 (committed), 取消 / 崩溃时不会越过没保存的结果."""
            await store_api.save_run(
                lineage,
                run_id=run_id,
                scope=payload.scope,
                params=params,
                state=state,
                total=total,
                done=int(counts["done"]),
                counts=dict(counts),
                last_id=last_id,
                task_id=task_id,
                finished_at=datetime.now(UTC).isoformat(timespec="seconds") if state != "running" else None,
            )

        last_id: int | None = after
        await save("running", last_id)
        await self.report_progress(int(counts["done"]), total, "recompute")
        state = "done"
        retries: list[FollowupTask] = []  # (fork)
        failed_ids: list[int] = []  # (fork) 「重做失败项」只重算这些
        pool: RecomputePool | None = None
        try:
            # 调模型时同时重算的部数不超过翻译器的并发名额, 免得排队的请求在服务端撞上超时
            limit = min(payload.concurrency, max(1, self._llm_concurrency())) if payload.allow_model_calls else None
            gate = asyncio.Semaphore(limit or payload.concurrency)
            pacer = _Pacer(payload.max_per_second)
            processes = auto_processes(len(ids), payload.processes)
            if processes > 1:
                pool = await self._open_pool(processes, run_id, payload, rating_cfg)
            params["processes_used"] = pool.size if pool is not None else 1
            for batch_no, start in enumerate(range(0, len(ids), payload.batch)):
                chunk = ids[start : start + payload.batch]
                record = not payload.allow_model_calls  # 允许调模型的结果不是「需要模型」, 不记摘要也不沿用
                digests = await self._digests(chunk, sources, rating_cfg) if record else {}
                reused = await self._reusable(lineage, chunk, digests, run_id) if record and payload.reuse_cache else {}
                todo = [i for i in chunk if i not in reused]
                if not todo:
                    rows = []
                elif pool is not None:
                    rows = await pool.rows(batch_no, todo, pacer.wait)
                else:
                    rules = await self._repo.load_facet_rules()  # 名字规整预演用的规则, 一批只读一次
                    rows = await self.compute(todo, payload, sources, rating_cfg, run_id, rules, gate=gate, pacer=pacer)
                for row in rows:
                    if row["status"] == "needs_model" and (digest := digests.get(row["metadata_id"])):
                        row["inputs_digest"] = digest  # 下次输入不变时据此直接沿用这一行
                counts["reused"] += len(reused)
                rows = sorted([*rows, *reused.values()], key=lambda r: r["metadata_id"])
                pending: Counter[str] = Counter()
                for row in rows:
                    pending[row["status"]] += 1
                    if row["status"] == "failed":  # (fork)
                        failed_ids.append(row["metadata_id"])
                    pending["done"] += 1
                    for name in row.pop("_needs_model_fields", ()):
                        pending[f"model:{name}"] += 1
                    pending["legacy_reviews"] += int(row.pop("_legacy_reviews", 0))
                    pending["source_changed"] += int(row.pop("_source_changed", 0))
                    retries.extend(FollowupTask.model_validate(f) for f in row.pop("_translation_retry", ()))
                    for name in _loads(row["changed_fields"]):
                        pending[f"field:{name}"] += 1
                    for name in _loads(row["blocked_side_effects"]):
                        pending[f"blocked:{name}"] += 1
                batch_last = chunk[-1] if chunk else last_id
                await asyncio.shield(store_api.save_results(lineage, rows))
                counts.update(pending)  # 结果落表之后才推进计数与游标
                last_id = batch_last
                await save("running", last_id)
                await self.report_progress(int(counts["done"]), total, "recompute")
        except asyncio.CancelledError:
            state = "interrupted"
            raise
        except BaseException:
            state = "failed"
            raise
        finally:
            if pool is not None:
                await asyncio.shield(pool.close(force=state != "done"))
            await asyncio.shield(save(state, last_id))
        result = RecomputeResult(
            run_id=run_id,
            scope=payload.scope,
            total=total,
            done=int(counts["done"]),
            same=int(counts["same"]),
            differs=int(counts["differs"]),
            needs_model=int(counts["needs_model"]),
            failed=int(counts["failed"]),
            no_online_source=int(counts["no_online_source"]),
            by_field={k[6:]: v for k, v in counts.items() if k.startswith("field:")},
            blocked_side_effects={k[8:]: v for k, v in counts.items() if k.startswith("blocked:")},
            needs_model_fields={k[6:]: v for k, v in counts.items() if k.startswith("model:")},
            legacy_reviews=int(counts["legacy_reviews"]),
            source_changed=int(counts["source_changed"]),
            reused=int(counts["reused"]),
            last_id=last_id,
            complete=True,
            duration_s=round(time.monotonic() - started, 2),
            processes=int(params["processes_used"]),
            affected_only=payload.scope == "metadata_ids" and bool(payload.rule_change_ids),
        )
        followups: list[FollowupTask] = []
        if payload.adopt_differs:  # (fork) 规则登记的自动重跑: 有差异的排离线采用
            followups, result.auto_held = await adopt_followups(
                self._repo, lineage, run_id, hold_fewer_actors=bool(payload.reparse_sites)
            )
            result.auto_adopted = len(followups)
            result.translation_retries = len(retries)
            followups += retries  # 简介译文不合格的: 采用之后在队尾重译 (``translation_retry``)
        # 离线重算跑完的汇总 (逐片的结果在结果表里, 日志里只留这一条: 范围、各状态数、改动最多的字段、耗时)
        logger.info(
            "recompute finished",
            run_id=run_id,
            scope=str(payload.scope),
            affected_only=result.affected_only,
            total=result.total,
            done=result.done,
            same=result.same,
            differs=result.differs,
            needs_model=result.needs_model,
            failed=result.failed,
            no_online_source=result.no_online_source,
            top_fields=dict(sorted(result.by_field.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
            duration_s=result.duration_s,
            processes=result.processes,
            auto_adopted=result.auto_adopted,
            auto_held=len(result.auto_held),
        )
        again = None
        if failed_ids:  # (fork) 「重做失败项」只重算这几部
            update = {"scope": "metadata_ids", "metadata_ids": failed_ids, "run_id": None, "after_id": None}
            again = RetryPlan(
                "重算出错",
                payload.model_copy(update=update).model_dump(mode="json"),
                len(failed_ids),
                network=False,
            )
        return TaskResult(success=True, result=result, followups=followups, retry=again)

    async def _digests(self, ids: Sequence[int], sources: SourcesStore, rating_cfg: RatingConfig) -> dict[int, str]:
        """这批片各自的输入摘要: 主库当前行 (更新时间、锁) + 各站快照内容哈希 + 评分设置 + 规则变更登记 + 代码版本.
        取不到 (影片没了、读来源库出错) 的片不给摘要, 照常重算."""
        out: dict[int, str] = {}
        rating = rating_cfg.model_dump_json()
        for metadata_id in ids:
            try:
                meta = await self._repo.get_metadata(metadata_id)
                if meta is None:
                    continue
                snapshots = await current_snapshots(sources, self._repo, metadata_id, meta.number)
                built = build_sandbox_raw(meta.raw or {}, snapshots)
                out[metadata_id] = store_api.inputs_digest(
                    meta.updated_at.isoformat() if meta.updated_at else None,
                    meta.number,
                    meta.variant,
                    sorted(meta.locked_fields or []),
                    {key: payload_sha256(snap) for key, snap in sorted(built.raw.items()) if isinstance(snap, dict)},
                    rating,
                    [c.id for c in RULE_CHANGES],
                    code_version(),
                )
            except Exception:
                logger.debug("recompute digest unavailable", metadata_id=metadata_id, exc_info=True)
        return out

    async def _reusable(
        self, lineage: LineageStore, ids: Sequence[int], digests: dict[int, str], run_id: str
    ) -> dict[int, dict[str, Any]]:
        """输入摘要与上次「要模型」结果一致的片 -> 沿用的结果行 (已带逐片计数用的附加项)."""
        if not digests:
            return {}
        previous = await store_api.previous_needs_model(lineage, [i for i in ids if i in digests])
        out: dict[int, dict[str, Any]] = {}
        for metadata_id, prev in previous.items():
            if prev.get("inputs_digest") != digests.get(metadata_id):
                continue
            row = store_api.reused_row(prev, run_id)
            labels = _loads(row["needs_model"])
            row["_needs_model_fields"] = [
                n for n in store_api.COMPARED_FIELDS if n in store_api.needs_model_fields(labels)
            ]
            out[metadata_id] = row
        return out

    async def _open_pool(
        self, processes: int, run_id: str, payload: RecomputePayload, rating_cfg: RatingConfig
    ) -> RecomputePool | None:
        """(fork) 起子进程; 没配入口或起不来时返回 ``None`` (退回本进程计算), 原因记 warning. 允许调模型时建各子进程共用的模型并发名额."""
        if self._worker is None:
            return None
        entry, data_dir = self._worker
        job = WorkerJob(
            data_dir=str(data_dir),
            run_id=run_id,
            payload=payload.model_dump_json(),
            rating=rating_cfg.model_dump_json(),
            slots=SharedModelSlots.create(llm=self._llm_concurrency(), cli=self._cli_concurrency())
            if payload.allow_model_calls
            else None,
        )
        pool = RecomputePool(entry, job, processes, piece=payload.concurrency * 2)
        try:
            await pool.start()
        except PoolUnavailable as exc:
            logger.warning("recompute worker processes unavailable, computing in-process", error=str(exc))
            return None
        return pool

    async def compute(
        self,
        ids: Sequence[int],
        payload: RecomputePayload,
        sources: SourcesStore,
        rating_cfg: RatingConfig,
        run_id: str,
        rules: RulesByKind | None,
        *,
        gate: asyncio.Semaphore,
        pacer: _Pacer | None = None,
        slots: SharedModelSlots | None = None,
    ) -> list[dict[str, Any]]:
        """算一批影片的结果行 (按 ``ids`` 的顺序), 不落表; 同时在算的不超过 ``gate``. 本进程计算与子进程 (``app/recompute_worker.py``) 共用;
        ``slots`` 是子进程共用的模型并发名额 (只在子进程里给)."""

        async def run_one(metadata_id: int) -> dict[str, Any]:
            async with gate:
                if pacer is not None:
                    await pacer.wait()
                return await self._one(metadata_id, payload, sources, rating_cfg, run_id, rules, slots)

        # 等同批每一部都结束再处理异常: 不让某一部自己抛出时其余几部留在后台接着跑
        results = await asyncio.gather(*(run_one(i) for i in ids), return_exceptions=True)
        if errors := [r for r in results if isinstance(r, BaseException)]:
            raise next((e for e in errors if isinstance(e, asyncio.CancelledError)), errors[0])
        return [r for r in results if not isinstance(r, BaseException)]

    async def _legacy_review_fields(self, metadata_id: int) -> list[str]:
        return await _legacy_review_fields_of(self._repo, metadata_id)

    async def _one(
        self,
        metadata_id: int,
        payload: RecomputePayload,
        sources: SourcesStore,
        rating_cfg: RatingConfig,
        run_id: str,
        rules: RulesByKind | None = None,
        slots: SharedModelSlots | None = None,
    ) -> dict[str, Any]:
        number, variant = "", ""
        try:
            meta = await self._repo.get_metadata(metadata_id)
            if meta is None:
                return store_api.result_row(
                    run_id=run_id, metadata_id=metadata_id, number="", variant="", status="failed", error="影片已不存在"
                )
            number, variant = meta.number, meta.variant or ""
            reparsed: dict[str, list[dict[str, Any]]] = {}
            snapshots = await current_snapshots(sources, self._repo, metadata_id, number, reparsed=reparsed)
            built = build_sandbox_raw(meta.raw or {}, snapshots)
            sb = Sandbox(raw=built.raw, number=number, variant=variant, gate=_model_gate(payload, slots))
            scrape_payload = ScrapePayload(
                number=number, content_type=meta.content_type, variant=variant, no_organize=True
            )
            with suppress_recorder(), sandbox(sb), offline_gate(sb.gate):
                outcome = await self._scrape.handle(scrape_payload)
            if sb.blocked_writes:
                return store_api.result_row(
                    run_id=run_id,
                    metadata_id=metadata_id,
                    number=number,
                    variant=variant,
                    status="failed",
                    error="沙盒拦下了写操作 (程序缺陷): " + "、".join(sb.blocked_writes),
                )
            if not outcome.success or sb.outcome is None:
                # 来源库里只有旧 NFO 快照、网上一个来源也没有、在线刮削也找不到: 不是程序出错, 单列一个状态.
                offline_only = (
                    sb.outcome is None and sb.online_not_found and not any(k != "local_nfo" for k in built.raw)
                )
                return store_api.result_row(
                    run_id=run_id,
                    metadata_id=metadata_id,
                    number=number,
                    variant=variant,
                    status="no_online_source" if offline_only else "failed",
                    blocked_side_effects=sb.side_effects_blocked,
                    error=outcome.error or "重算没有产出结果",
                )
            candidate = sb.outcome.metadata
            facet_preview = await self._repo.preview_facet_names(
                number,
                metadata_id,
                {
                    "studio": candidate.studio,
                    "publisher": candidate.publisher,
                    "series": candidate.series,
                    "tags": list(candidate.tags),
                    "directors": list(candidate.directors),
                    "actors": [a.name for a in candidate.actors],
                },
                raw=sb.outcome.written_raw or sb.raw,  # (fork) 名字规整看重判之后的标记, 与真写库一致
                field_sources=sb.outcome.field_sources,
                locked_fields=sb.outcome.locked_fields,
                tag_glyph_target=sb.outcome.tag_glyph_target,
                rules_by_kind=rules,
            )
            legacy = await self._legacy_review_fields(metadata_id)
            # (fork) 该有版次冲突待审行而库里没有的: 算有差异, 走一次采用, 行由 ``_sync_rule_reviews`` 建.
            edition_reviews = await _missing_edition_review(self._repo, meta, self._scrape.edition_tolerance())
            # (fork) 上次联网物化的输入与结果: 候选与库里的图都没变时, 候选外的图 (探测 / 兜底补的) 不算差异
            materialized = await last_materialized(lineage_runtime.get_store(), number, variant)
            stored_unmask = {str(r.field): list(r.spans) for r in await self._repo.list_unmask_records(metadata_id)}
            cast_before = await _cast_members_of(self._repo, metadata_id)  # (fork, Q336)
            cmp = store_api.compare(
                meta,
                sb.outcome,
                rating_cfg,
                labels=sb.needs_model,
                raw=sb.raw,
                facet_preview=facet_preview,
                legacy_review_fields=legacy,
                edition_review_fields=edition_reviews,  # (fork)
                materialized=materialized,
                settled_hd=await self._scrape.settled_covers(meta, candidate),  # (fork)
                restored=await self._scrape.restorable_images(meta, sb.outcome.written_raw or sb.raw, candidate),
                stored_unmask=stored_unmask,
                stale_costar_names=await _stale_costar_names_of(self._repo, metadata_id),
                costar_changes=await _costar_changes_of(self._repo, metadata_id, sb.outcome),  # (fork)
                stale_hashes=await _stale_hashes(self._repo, meta, sources),  # (fork)
                reparsed_sites=reparsed,  # (fork)
                cast_before=cast_before,  # (fork, Q336)
                cast_gaps=await _cast_gaps_of(self._repo, meta, cast_before, facet_preview, candidate),
            )
            row = store_api.result_row(
                run_id=run_id,
                metadata_id=metadata_id,
                number=number,
                variant=variant,
                status=cmp.status,
                comparison=cmp,
                blocked_side_effects=sb.side_effects_blocked,
                raw_only_sites=built.raw_only_sites,
                sources_only_sites=built.sources_only_sites,
                changed_sites=built.changed_sites,
                sites=store_api.site_states(sb.outcome),
                rejudge_conflict=sb.outcome.rejudge_conflict,
                voided_witness_marks=sb.outcome.voided_witness_marks,
                agreed_cast=sb.outcome.agreed_cast,  # (fork)
            )
            # 逐片的附加计数 (运行汇总用, 落表前由调用方取走, 不是结果表的列)
            row["_needs_model_fields"] = list(cmp.needs_model) if cmp.labels else []
            if cmp.status == "differs":
                row["_legacy_reviews"] = int(bool(cmp.legacy_reviews))
                row["_source_changed"] = int(bool(cmp.source_changes))
            row["_translation_retry"] = [  # (fork)
                f.model_dump(mode="json")
                for f in retry_followups(
                    sb.outcome.plot_outcome if payload.adopt_differs else None,
                    metadata_id=metadata_id,
                    number=number,
                    content_type=meta.content_type,
                    variant=variant,
                )
            ]
            return row
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("recompute failed", metadata_id=metadata_id, number=number, exc_info=True)
            return store_api.result_row(
                run_id=run_id,
                metadata_id=metadata_id,
                number=number,
                variant=variant,
                status="failed",
                error=f"{type(exc).__name__}: {exc}"[:500],
            )


POSTER_UNSOURCED = "poster:unsourced"
LINK_UNSOURCED = "link:unsourced"


async def _stale_costar_names_of(repo: Any, metadata_id: int) -> list[str]:
    """库里这部片待审共演行里括号不配对的名字 (旧规则拆开的括号残段), 见 ``Comparison.stale_costars``."""
    from ..db.models import CostarStatus
    from ..parsing.actor_name import has_unbalanced_brackets

    rows = await repo.list_costar_records(metadata_id)
    return [r.name for r in rows if r.status is CostarStatus.PENDING and has_unbalanced_brackets(r.name)]


async def _costar_changes_of(repo: Any, metadata_id: int, outcome: Any) -> list[str]:
    """(fork) 库里待审的共演与这次判出的差别, 见 ``pending_costar_changes``."""
    from ..db.repos.costars import pending_costar_changes

    if not outcome.costar_record:
        return []
    rows = await repo.list_costar_records(metadata_id)
    entity_ids = await repo.actor_ids_by_name([r.name for r in rows] + [str(e["name"]) for e in outcome.costars])
    stale = [key for key, reason in (outcome.not_aggregated or {}).items() if str(reason).startswith("stale:")]
    unavailable = {str(site).split(":", 1)[0] for site in [*outcome.failed_sites, *stale]}
    return pending_costar_changes(rows, outcome.costars, entity_ids, unavailable)


async def _cast_members_of(repo: Any, metadata_id: int) -> list[CastMember] | None:
    """(fork, Q336) 库里名单带演员 id (重算预览用); 读不了返回 ``None``, 预览只按写法比."""
    try:
        return [CastMember(*item) for item in await repo.get_movie_cast_members(metadata_id)]
    except Exception:
        logger.warning("cast members unreadable", metadata_id=metadata_id, exc_info=True)
        return None


async def _cast_gaps_of(
    repo: Any,
    meta: Any,
    before: Sequence[CastMember] | None,
    facet_preview: Mapping[str, Any] | None,
    candidate: Any,
) -> dict[str, Any]:
    """(fork, Q336) 库里名单上、候选名单里没有的人的反证缺口 (重算预览写进原因). 读不了只记, 不挡重算."""
    try:
        names = (facet_preview or {}).get("actors") or [a.name for a in candidate.actors]
        gone = {
            change.person: {change.actor_id}
            for change in diff_cast(before or [], list(names))
            if change.change is ChangeKind.REMOVED and change.actor_id is not None
        }
        if not gone:
            return {}
        return await repo.costar_coverage_gaps(gone, meta.number, exclude_metadata_id=meta.id)
    except Exception as exc:
        logger.warning("cast change preview gaps unreadable", metadata_id=meta.id, exc_info=True)
        failures.lost("cast_changes", "演员表改动预览没算出来", exc)
        return {}


async def _pending_costars_of(repo: Any, metadata_id: int) -> list[str]:
    """(fork) 库里现在待审的共演, ``名字|原因``."""
    from ..db.models import CostarStatus

    rows = await repo.list_costar_records(metadata_id)
    return [f"{r.name}|{r.reason or ''}" for r in rows if r.status is CostarStatus.PENDING]


async def _stale_hashes(repo: Any, meta: Any, sources: SourcesStore) -> list[str]:
    """(fork) 现行第二层记录里能改记成第一层某一份的快照哈希 (``lineage/first_layer.py``), 以及没认出来源、现在认得出是借了剧照的
    海报 (记作 ``POSTER_UNSOURCED``) 和没认出来源、现在认得出的链接与站内编号 (记作 ``LINK_UNSOURCED``). 清理认快照在用只看取值与逐站结论两张表.

    逐站结论只追加、从不标「已取代」, 只看现行那次判定的 (历史判定里的旧哈希改不掉, 算进来的话采用多少次都还是「有差异」)."""
    store = lineage_runtime.get_store()
    if store is None:
        return []
    by_number = len(await repo.list_metadata_by_number(meta.number)) < 2
    found = await match_first_layer(sources, meta.raw, metadata_id=meta.id, number=meta.number, by_number=by_number)
    if not found.versions and not found.aliases:
        return []
    key = {"number": meta.number, "variant": meta.variant or ""}
    rows = await store.rows(VALUES, key)
    if judgments := await store.rows(JUDGMENTS, key):
        rows += await store.rows(VERDICTS, {**key, "judgment_id": judgments[-1]["id"]})
    stale = {str(row["payload_sha256"]) for row in rows if found.replacement(row) is not None}
    if any(
        row.get("field") == "poster_urls"
        and row.get("origin") == "unsourced"
        and still_holders(meta.raw or {}, (json.loads(row["value"]), row.get("resource_url")))
        for row in rows
    ):
        stale.add(POSTER_UNSOURCED)
    if any(row.get("origin") == "unsourced" and found.link_holder(row) is not None for row in rows):
        stale.add(LINK_UNSOURCED)
    return sorted(stale)


async def _legacy_review_fields_of(repo: Any, metadata_id: int) -> list[str]:
    """库里这部片留着的旧 NFO 判定行所在的字段: 非人工处理 (``MANUAL`` 是用户选的, 不动)、不是聚合规则待审 (``规则:`` 开头, 由聚合规则自己维护)."""
    from ..db.models import RULE_REASON_PREFIX, NfoReviewStatus

    rows, _ = await repo.list_nfo_reviews(metadata_id=metadata_id, limit=1000)
    return [
        str(row.review.field)
        for row in rows
        if row.review.status is not NfoReviewStatus.MANUAL
        # (fork) 旧格式的「片长对不上任何版本」版次待定行 (没有片长数字, 没有可看的依据): 算要结案的, 采用时撤掉
        and (not row.review.reason.startswith(RULE_REASON_PREFIX) or "版本的片长都对不上" in row.review.reason)
    ]


async def _missing_edition_review(repo: Any, meta: Any, tolerance: EditionTolerance) -> list[str]:
    """(fork) 该有版次冲突待审行 (``conflicting_minutes``) 而库里没有: 返回 ``["title"]``. 片名锁住、标题字段已有待审 / 处理过的行、
    用户手动选过版本、已有待处理的「片长不符」审核时都不建."""
    from ..db.models import NfoReviewStatus

    if "title" in {str(name) for name in meta.locked_fields}:
        return []
    facts = await load_file_facts(repo, meta.id)
    edition = EditionFacts(seconds=facts.seconds, height=facts.height, name=facts.name, tolerance=tolerance)
    if conflicting_minutes(usable_snapshots(meta.raw or {}), edition) is None:
        return []
    if await edition_conflict_answered(repo, meta.id):
        return []
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=1000)
    if any(str(row.review.field) == "title" and row.review.status is not NfoReviewStatus.SUPERSEDED for row in rows):
        return []
    return ["title"]


def _model_gate(payload: RecomputePayload, slots: SharedModelSlots | None) -> OfflineGate:
    """(fork) 这部片的模型闸门: 允许调模型时带上子进程共用的名额, 并把 CLI 单次时限缩到 ``CLI_TIMEOUT_SECONDS``."""
    if not payload.allow_model_calls:
        return OfflineGate(allow_calls=False)
    return OfflineGate(allow_calls=True, slots=slots, cli_timeout=CLI_TIMEOUT_SECONDS)


class _Pacer:
    """限速是「每秒最多几部」: 各部的开始时刻至少相隔 ``1 / per_second``; 一部本身就慢于间隔时不白等."""

    def __init__(self, per_second: int) -> None:
        self._interval = 1 / per_second
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self._interval
        await asyncio.sleep(max(0.0, delay))


def _loads(text: str) -> list[str]:
    return json.loads(text or "[]")
