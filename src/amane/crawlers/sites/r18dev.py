"""查询离线 PostgreSQL 镜像, 不经 HTTP.

override ``fetch()``. PG 未配置 (``db is None``) 时返回 None. (fork) 查询失败抛 ``SourceError`` (连不上为 ``NETWORK``, 表缺失 / 结构不符
为 ``UNEXPECTED``): 聚合记成这个站失败 = 没取到, 不是「库里没有」, 也不中断别的来源.
"""

import json
import time
from typing import TYPE_CHECKING, override

from sqlalchemy.exc import SQLAlchemyError

from ... import failures, task_issues
from ...enums import Language, SiteName
from ...net.connectivity import ConnectivityOutcome, SkipReason
from ...plugins.models import SourceTrait
from .. import partial
from ..base import Crawler, CrawlerProfile
from ..http import capture_detail, record_source_page
from ..models import FetchOptions, MediaMetadata, SearchQuery
from ..preferred_id import preferred_for
from ..r18dev import R18Repository, content_id_candidates, read_failure, to_metadata
from ..r18dev.edition_cast import find_edition_cast  # (fork, Q338)
from ..r18dev_version import mirror_version

if TYPE_CHECKING:
    from pathlib import Path

    from ...config import SiteConfig
    from ..http import HttpClient
    from ..r18dev import R18Database
    from ..r18dev.models import R18VideoDetail


class R18DevCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        # base_url 仅占位 (本源不发 HTTP); 保留以满足注册表 / 限速器构建约定.
        return CrawlerProfile(
            name=SiteName.R18DEV, base_url="https://r18.dev", traits=frozenset({SourceTrait.MULTI_LANGUAGE})
        )

    def __init__(
        self,
        client: HttpClient,
        config: SiteConfig | None = None,
        db: R18Database | None = None,
        data_dir: Path | None = None,
    ):
        super().__init__(client, config=config)
        self._db = db
        self._data_dir = data_dir

    #: 镜像里同号的全部行都拿来比 (``R18Repository.get_detail`` 的 ``select_row_film``).
    picks_by_file_evidence = True
    #: 本机 PostgreSQL 镜像, 重新查询不发网络请求.
    local_mirror = True

    @override
    async def check_connectivity(self) -> ConnectivityOutcome:
        """本源无 HTTP 上游: 数据来自用户自备的离线 PG 镜像, 没有可探测的站点入口."""
        return ConnectivityOutcome.skipped(SkipReason.NO_HTTP_UPSTREAM)

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            return await self._fetch_detail(query, options)

    async def _fetch_detail(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        if self._db is None:
            self.logger.debug("disabled (no db), skip")
            return None

        language = options.language if options else None
        self.logger.debug("query start", candidates=content_id_candidates(query.number))
        t0 = time.monotonic()
        try:
            async with self._db.session() as session:
                repository = R18Repository(session)
                exact = (query.known_ids or {}).get(SiteName.R18DEV.value)
                if exact:
                    # 已知库里那一版: 只按 content_id 精确查 (不再过年份 / 片长的选行), 查不到返回空由调用方决定怎么退回
                    detail = await repository.get_detail_by_content_id(exact, query.number, query.file_duration)
                else:
                    year = query.hint.year if query.hint is not None else None
                    args = (query.number, year, query.file_duration, query.hint, query.file_path)
                    if (preferred := preferred_for(query, SiteName.R18DEV.value)) is not None:
                        # (fork) 库里已核实的 content_id; 没有时照原样调用 (不多传参数)
                        detail = await repository.get_detail(*args, preferred_cid=preferred)
                    else:
                        detail = await repository.get_detail(*args)
                if detail is not None and not detail.actresses:  # (fork, Q338)
                    detail = await self._with_edition_cast(repository, query.number, detail)
        except Exception as e:
            # (fork) 镜像未导入 / 表缺失 / 连接失败: 记成这个站失败 (没取到), 不当「没有」.
            self.logger.warning("query failed", error=str(e), duration_s=round(time.monotonic() - t0, 3))
            raise read_failure(e) from e

        elapsed = round(time.monotonic() - t0, 3)
        if detail is None:
            self.logger.info("miss", duration_s=elapsed)
            return None

        try:
            await self._record_row(detail, language)
        except Exception as exc:  # 第一层记录失败不能影响刮削
            self.logger.error("record source row failed", error=str(exc))
            failures.lost("r18_row", "r18 镜像原始行没记进来源库", exc)  # (fork)
        result = to_metadata(detail, query.number, language)
        self.logger.debug(
            "detail aggregated",
            content_id=detail.video.content_id,
            dvd_id=detail.video.dvd_id,
            actresses=len(detail.actresses),
            actors=len(detail.actors),
            directors=len(detail.directors),
            categories=len(detail.categories),
            has_trailer=detail.trailer_url is not None,
            edition=detail.edition.model_dump(mode="json") if detail.edition is not None else None,
        )
        self.logger.info("hit", content_id=detail.video.content_id, title=result.title, duration_s=elapsed)
        return result

    async def _with_edition_cast(
        self, repository: R18Repository, number: str, detail: R18VideoDetail
    ) -> R18VideoDetail:
        """(fork, Q338) 主行没有女优时带上同一作品别的版次的 (``r18dev/edition_cast.py``). 这步没做成不连累本体: 记任务告警,
        结果打上「版次没核全」, 下次重新请求."""
        try:
            async with repository.session.begin_nested():
                found = await find_edition_cast(repository, number, detail.video.content_id)
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            self.logger.warning("edition cast lookup failed", number=number, exc_info=True)
            task_issues.warn("取别的版次的出演者", number, type(exc).__name__)
            partial.missed(partial.EDITION)
            return detail
        if found is None:
            return detail
        content_id, people = found
        return detail.model_copy(update={"edition_cast": people, "edition_cast_cid": content_id})

    async def _record_row(self, detail: R18VideoDetail, language: Language | None) -> None:
        """镜像库里取到的这一行记进第一层 (``db`` 页面): 正文是原始行的规范 JSON (改了 ``to_metadata`` 也能重解析), 带库版本与导入时间.
        连接串与库名不写 (``origin_detail`` 只放白名单键)."""
        if self._db is None:
            return
        version = await mirror_version(self._db, self._data_dir)
        content_id = detail.video.content_id
        body = json.dumps(detail.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        record_source_page(
            method="DB",
            url=f"r18dev://{content_id}?lang={language.value if language is not None else 'default'}",
            body=body.encode("utf-8"),
            content_type="application/json",
            origin_kind="db",
            origin_time=version.imported_at,
            origin_version=str(version.fingerprint) if version.fingerprint is not None else None,
            origin_detail={
                "content_id": content_id,
                "dvd_id": detail.video.dvd_id,
                "imported_at_basis": version.basis,
                "dump_etag": version.etag,
                "dump_last_modified": version.last_modified,
            },
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return None
