"""下载并导入 r18.dev dump. 状态持久化到 state_dir/r18_import.json, 远程未变化时跳过.
必须在 worker 中执行, 不能在 cron 循环内联 (下载体量为 GB 级).
dsn 未配置时返回失败, 不抛异常.

(fork) 结局 (``R18ImportResult.status``): ``no_url`` 没配数据包地址; ``unchanged`` 远端没变; ``remote_late`` 远端早该出新包却还没出;
``update_available`` 有新包但没开自动导入、也不是手动导入; ``skipped_version`` 远端这份是退回时换下的那版, 只认 ``force``; ``imported``.
换库前把本库影片在新旧两版里各查一遍 (``crawlers/r18dev/affected.py``), 查不到的过多就不换; 变化只出清单, 不写任何影片的值.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy.ext.asyncio import create_async_engine

from ..config.manager import VideoInfoConfig
from ..crawlers.models import FileDuration
from ..crawlers.r18dev import R18Importer, RemoteMeta
from ..crawlers.r18dev.affected import AffectedReport, LibraryFilm, compare_libraries, write_report
from ..crawlers.r18dev_version import (
    imported_at,
    instance_id,
    load_state,
    reset_version_cache,
    update_state,
    version_snapshot,
)
from ..enums import SiteName
from ..task_warnings import TaskWarning
from .facet_names_sync import FacetNamesSyncPayload, facet_names_followup
from .hot_source import HotSource
from .models import R18_LOST_SAMPLE_LIMIT, R18ImportPayload, R18ImportResult, R18ImportStatus
from .preferred_content_id import library_preferred_ids
from .protocol import FollowupTask, TaskHandler, TaskResult
from .scrape import sibling_hint  # (fork)

if TYPE_CHECKING:
    from ..config import R18Config
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..net.http import WebClient

logger = structlog.get_logger()

__all__ = ["R18ImportHandler"]

_FILM_BATCH = 500


def _published_at(meta: RemoteMeta) -> datetime | None:
    if meta.last_modified:
        try:
            return parsedate_to_datetime(meta.last_modified).astimezone(UTC)
        except ValueError, TypeError:
            pass
    if meta.dump_date:
        try:
            return datetime.fromisoformat(meta.dump_date).replace(tzinfo=UTC)
        except ValueError:
            pass
    return None


def _meta_from(data: dict[str, Any] | None) -> RemoteMeta | None:
    """状态文件或库里导入记录里的那份数据包信息; 缺关键项为 ``None``."""
    if not data:
        return None
    filename, etag = data.get("filename"), data.get("etag")
    if not isinstance(filename, str) and not isinstance(etag, str):
        return None
    return RemoteMeta(
        filename=filename if isinstance(filename, str) else "",
        size=data.get("size") or 0,
        etag=etag if isinstance(etag, str) else None,
        file_url=data.get("file_url") or "",
        last_modified=data.get("last_modified"),
        dump_date=data.get("dump_date"),
        source=data.get("source") or "entry",
    )


# (fork) ↓ 被拒的数据包: 哪道门槛对应哪项设置; 警告里用界面上的中文名
_GATE_SETTING = {"rows": "max_row_drop_pct", "lost": "max_lost_hits"}
_ROW_DROP_LABEL = "行数减少上限 (%)"
_IMPORT_NOW_LABEL = "现在导入"
_ALLOW_LOST_LABEL = "允许影片查不到"
# (fork) ↑


class R18ImportHandler(TaskHandler[R18ImportPayload, R18ImportResult]):
    def __init__(
        self,
        config: R18Config,
        web_client: WebClient,
        state_dir: Path,
        *,
        hot_source: HotSource | None = None,
        repo: Repository | None = None,  # (fork) 换库前比对本库影片; 没有就不比
    ):
        super().__init__(payload_t=R18ImportPayload, result_t=R18ImportResult)
        self._config = config
        self._hot_source = hot_source
        self._web = web_client
        self._state_dir = state_dir
        self._repo = repo
        self.now: Callable[[], datetime] = lambda: datetime.now(UTC)

    async def _ensure_indexes(self, importer: R18Importer) -> None:
        """(fork) 库里现有的镜像缺索引就补 (手工导入的、旧版本导入的); 已经有的不动."""
        built = await importer.ensure_indexes()
        if built is not None:
            logger.info("r18 indexes checked", built=built or "已有")

    def _record_check(self, status: str, *, success: bool, **changes: Any) -> None:
        stamp = self.now().isoformat(timespec="seconds")
        if success:
            changes["last_success_at"] = stamp
        update_state(self._state_dir, last_check_at=stamp, last_status=status, **changes)

    async def handle(self, payload: R18ImportPayload) -> TaskResult[R18ImportResult]:
        # (fork) ↓ 结局判定
        if not self._config.enabled:
            return TaskResult(success=False, error="r18.dsn 未配置, 无法导入")
        importer = R18Importer(self._config, self._web)
        if not self._config.download_url:
            # 未配置下载地址即「不自动导入」: 定时导入任务不应因此反复失败. (fork) 结果里标「已跳过」, 不当作更新成功.
            logger.info("r18 import skipped: download_url not configured")
            await self._ensure_indexes(importer)  # (fork)
            self._record_check("no_url", success=False)
            return TaskResult(
                success=True,
                result=R18ImportResult(imported=False, status="no_url"),
                warnings=[TaskWarning(step="已跳过", reason="没配数据包地址")],
            )

        meta = await importer.fetch_remote_meta()
        if meta is None:
            self._record_check("failed", success=False)
            return TaskResult(success=False, error="连不上数据包地址, 取不到远端数据包信息")

        state = load_state(self._state_dir)
        rejected = state.get("rejected")  # 上次没过门槛的那一份
        if not isinstance(rejected, dict):
            rejected = None
        elif rejected.get("etag") != meta.etag:
            update_state(self._state_dir, rejected=None)  # 远端换了新的一份
            rejected = None
        live_meta = await importer.read_meta()
        current = _meta_from(live_meta) or _meta_from(state)
        changed = payload.force or not meta.same_as(current)

        if changed and not payload.force and meta.etag and meta.etag == state.get("skip_etag"):
            return await self._skip(importer, meta, "skipped_version", available=None)
        if (
            changed
            and rejected is not None
            and not payload.force
            and (reason := self._still_rejected(rejected, payload))
        ):
            warning = TaskWarning(step="这份数据包上次没过门槛", reason=reason)
            return await self._skip(importer, meta, "update_available", available=meta._asdict(), warnings=[warning])
        if changed and not (self._config.auto_import or payload.import_now or payload.force):
            return await self._skip(importer, meta, "update_available", available=meta._asdict())
        if not changed:
            return await self._skip(importer, meta, "unchanged", available=None)
        replaced = version_snapshot(live_meta, {**state, "imported_at": imported_at(self._state_dir)})
        # 重导的就是正式库这一份 (只有 ``force`` 走得到): 上一版保持不动. 只认库里的导入记录, 状态文件可能和库对不上
        reimport = meta.same_as(_meta_from(live_meta))
        # (fork) ↑
        return await self._import(importer, meta, payload, replaced, reimport=reimport)  # (fork)

    def _still_rejected(self, rejected: dict[str, Any], payload: R18ImportPayload) -> str | None:
        """(fork) 上次没过门槛的那一份现在还要不要跳过: 要则返回警告文字, 能重下返回 ``None``.

        门槛设置改过就重下; 查不到门槛另可用 ``allow_lost_hits`` 放过, 行数门槛没有放行参数.
        没有 ``kind`` 的旧记录按查不到处理; 没记门槛值的当作没改过.
        """
        kind = "rows" if rejected.get("kind") == "rows" else "lost"
        setting = _GATE_SETTING[kind]
        current = getattr(self._config, setting)
        if rejected.get(setting, current) != current or (kind == "lost" and payload.allow_lost_hits):
            return None
        reason = rejected.get("reason")
        if kind == "rows":
            return (
                f"这份上次行数减少超过门槛：{reason}；要导入请先在设置里调高『{_ROW_DROP_LABEL}』"
                f"再手动导入（勾『{_IMPORT_NOW_LABEL}』）"
            )
        return (
            f"这份上次本库影片查不到的超过门槛：{reason}；"
            f"要导入请手动导入并勾『{_IMPORT_NOW_LABEL}』和『{_ALLOW_LOST_LABEL}』"
        )

    async def _skip(  # (fork)
        self,
        importer: R18Importer,
        meta: RemoteMeta,
        status: R18ImportStatus,
        *,
        available: dict[str, Any] | None,
        warnings: list[TaskWarning] | None = None,
    ) -> TaskResult[R18ImportResult]:
        """这次不换库: 记下检查结果; 远端早该出新包却还没出时另记下打算再查的时刻."""
        await self._ensure_indexes(importer)  # (fork) 远程没变也补建缺的索引
        await importer.ensure_readonly()  # 上次换库后授权可能没做成
        published = _published_at(meta)
        next_at: str | None = None
        late: dict[str, Any] | None = None
        late_after = timedelta(hours=self._config.late_after_hours)
        # 有新包待导入、退回时换下的那版: 都不是「远端没出新包」, 不记再查
        if status == "unchanged" and published is not None and self.now() - published > late_after:
            status = "remote_late"
            previous = load_state(self._state_dir).get("late_retry")
            count = (
                int(previous.get("count") or 0) + 1
                if isinstance(previous, dict) and previous.get("dump_date") == meta.dump_date
                else 0
            )
            if count < self._config.late_retry_max:
                next_at = (self.now() + timedelta(hours=self._config.late_retry_hours)).isoformat(timespec="seconds")
            late = {"dump_date": meta.dump_date, "count": count, "next_at": next_at}
        self._record_check(status, success=True, available=available, late_retry=late, remote_latest=meta.dump_date)
        return TaskResult(
            success=True,
            result=R18ImportResult(
                imported=False, status=status, etag=meta.etag, dump_date=meta.dump_date, next_check_at=next_at
            ),
            warnings=warnings or [],
        )

    async def _import(  # (fork) 换库与记状态
        self,
        importer: R18Importer,
        meta: RemoteMeta,
        payload: R18ImportPayload,
        replaced: dict[str, Any],
        *,
        reimport: bool,
    ) -> TaskResult[R18ImportResult]:
        outcome = R18ImportResult(imported=False, etag=meta.etag, dump_date=meta.dump_date)

        async def compare(old_db: str, new_db: str) -> AffectedReport:
            report = await self._compare(old_db, new_db)
            outcome.checked = report.checked
            outcome.unchanged = report.unchanged
            outcome.changed = len(report.changed)
            outcome.newly = report.newly_count
            outcome.lost = len(report.lost)
            outcome.both_missing = report.both_missing
            outcome.lost_numbers = report.lost_numbers[:R18_LOST_SAMPLE_LIMIT]
            previous = load_state(self._state_dir).get("affected")  # 状态还指着的清单不删
            pointed = previous.get("file") if isinstance(previous, dict) else None
            outcome.affected_file = await asyncio.to_thread(
                write_report,
                self._state_dir,
                meta.dump_date,
                report,
                keep=self._config.affected_keep,
                protect={Path(pointed).name} if isinstance(pointed, str) else set(),
            )
            return report

        success, error, _ = await importer.run(
            meta=meta,
            compare=compare if self._repo is not None else None,
            allow_lost_hits=payload.allow_lost_hits,
            instance_id=await asyncio.to_thread(instance_id, self._state_dir),
            same_as_live=reimport,
        )
        if not success:
            changes: dict[str, Any] = {}
            if importer.rejected and meta.etag:  # 没过门槛: 定时检查不再反复下这一份
                stamp = self.now().isoformat(timespec="seconds")
                kind = importer.rejected_kind
                setting = _GATE_SETTING[kind]
                changes["rejected"] = {
                    "etag": meta.etag,
                    "kind": kind,
                    "reason": importer.rejected,
                    "at": stamp,
                    setting: getattr(self._config, setting),
                }
            self._record_check("failed", success=False, **changes)
            return TaskResult(success=False, error=error, result=outcome)

        outcome.imported, outcome.status = True, "imported"
        reset_version_cache()
        affected = None
        if outcome.affected_file is not None:
            affected = {
                "file": outcome.affected_file,
                "changed": outcome.changed,
                "newly": outcome.newly,
                "lost": outcome.lost,
            }
        # 没开「保留上一版」或重导同一份时这次不动 ``<库名>_prev``, 它的记录也不动
        kept = {"previous": replaced} if self._config.keep_previous and not reimport else {}
        self._record_check(
            "imported",
            success=True,
            **meta._asdict(),
            imported_at=self.now().isoformat(timespec="seconds"),
            available=None,
            skip_etag=None,
            rejected=None,
            late_retry=None,
            remote_latest=meta.dump_date,
            affected=affected,
            **kept,
        )
        warnings = []
        if reimport and self._config.keep_previous:
            warnings.append(TaskWarning(step="重导同一份数据包", reason="上一版保持不动, 没有用这份替换它"))
        if outcome.lost:
            warnings.append(
                TaskWarning(
                    step="本库影片在新数据包里查不到",
                    reason=", ".join(outcome.lost_numbers[:10]),
                    count=outcome.lost,
                )
            )
        return TaskResult(success=True, result=outcome, followups=self._followups(), warnings=warnings)

    def _followups(self) -> list[FollowupTask]:  # (fork) 改成只预演
        """数据包换了, 接着按新的牌子名字出一次片商 / 厂牌同步的清单 (开关在 facet_names). (fork) 只预演, 不写库."""
        if self._hot_source is None:
            return []
        names = self._hot_source.hot().facet_names
        if not (names.enabled and names.sync_after_r18_import):
            return []
        preview = FacetNamesSyncPayload(dry_run=True).model_dump(mode="json")
        return [facet_names_followup().model_copy(update={"payload": preview})]

    # -- (fork) 本库影片比对 ------------------------------------------------

    async def _compare(self, old_db: str, new_db: str) -> AffectedReport:
        films = await self._library_films()
        concurrency = self._config.compare_concurrency
        engines = [
            create_async_engine(
                self._config.admin_url(name), pool_size=concurrency, max_overflow=0, hide_parameters=True
            )
            for name in (old_db, new_db)
        ]

        async def progress(done: int, total: int) -> None:
            await self.report_progress(done, total, "核对本库影片")

        try:
            return await compare_libraries(engines[0], engines[1], films, concurrency=concurrency, progress=progress)
        finally:
            for engine in engines:
                await engine.dispose()

    async def _library_films(self) -> list[LibraryFilm]:
        """本库全部影片的查询参数, 取法与刮削一致: 同号有几个条目才带线索, 时长取绑定文件, 带已核实的 content_id."""
        repo = self._repo
        assert repo is not None
        video_info = self._hot_source.hot().video_info if self._hot_source is not None else VideoInfoConfig()
        gate = asyncio.Semaphore(self._config.compare_concurrency)
        films: list[LibraryFilm] = []

        async def one(meta: Metadata, shared: bool, file_path: str | None, seconds: float | None) -> LibraryFilm:
            assert meta.id is not None
            hint = sibling_hint(meta, meta.variant or "") if shared else None
            async with gate:
                preferred = await library_preferred_ids(repo, meta, sites=(SiteName.R18DEV.value,), hint=hint)
            duration = (
                FileDuration(seconds, video_info.duration_tolerance_percent, video_info.duration_tolerance_minutes)
                if seconds
                else None
            )
            return LibraryFilm(
                meta.id,
                meta.number,
                hint=hint,
                file_duration=duration,
                file_path=file_path,
                preferred_cid=preferred.get(SiteName.R18DEV.value),
            )

        ids = await repo.list_metadata_ids(discarded=False)  # 只核对现存的影片
        for begin in range(0, len(ids), _FILM_BATCH):
            chunk = ids[begin : begin + _FILM_BATCH]
            metas = await repo.get_metadata_by_ids(chunk)
            siblings = await repo.list_metadata_by_numbers([m.number for m in metas])
            bound = await repo.bound_media_durations(chunk)
            pending = []
            for meta in metas:
                files = bound.get(meta.id or 0, [])
                # 第一个读得到副本时长的文件; 都读不到取第一个 (与 ``pick_bound_file`` 同)
                picked = next((pair for pair in files if pair[1]), files[0] if files else None)
                pending.append(
                    one(
                        meta,
                        len(siblings.get(meta.number, [])) > 1,
                        picked[0].path if picked else None,
                        picked[1] if picked else None,
                    )
                )
            films.extend(await asyncio.gather(*pending))
        return films
