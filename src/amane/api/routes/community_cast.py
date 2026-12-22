"""(fork) FC2 作品的社区记载出演者: 影片详情按需反查, 演员页汇总. 规则见 ``community_cast/service.py``."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...community_cast.service import (
    SITE,
    ActressView,
    LinkedFilm,
    RefreshOutcome,
    discover_numbers,
    film_key,
    films_linked_to,
    is_due,
    linked_actresses,
    match_actresses,
    refresh_actress_works,
    refresh_film,
    utcnow,
    wiki_fc2_works,
)
from ...community_cast.store import STORE_FILENAME, ActressWorksRecord, CommunityCastStore, FilmCastRecord
from ...crawlers.parsing import fc2_number
from ...crawlers.sites.fc2cmadb import CastState, CommunityActress, FC2CMADBCrawler
from ...db.holds import HELD_LABEL
from ...db.models import Actor
from ...net.errors import SourceError
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.community_cast import (
    ActorCommunityWorks,
    ActorFc2cmadbActress,
    ActorFc2Work,
    ActorLinkedFilm,
    ActorWikiFc2,
    ActressWorksRefresh,
    CommunityActorLink,
    CommunityActressItem,
    DiscoverResult,
    Fc2cmadbWork,
    FilmCastRecordModel,
    FilmCommunityCast,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/community-cast", tags=["community-cast"])


def _store(config: ConfigDep) -> CommunityCastStore:
    return CommunityCastStore(config.cold.data_dir / STORE_FILENAME)


async def _crawler(runtime: RuntimeDep) -> FC2CMADBCrawler:
    crawler = await runtime.factory.get(SITE)
    if not isinstance(crawler, FC2CMADBCrawler):
        raise HTTPException(status_code=503, detail=f"{SITE} crawler unavailable")
    return crawler


async def _cookie_configured(runtime: RuntimeDep) -> bool:
    """演员页只读: 爬虫不可用时当作没登录, 不报错."""
    crawler = await runtime.factory.get(SITE)
    return isinstance(crawler, FC2CMADBCrawler) and bool(crawler.cookies)


async def _record_model(repo: RepoDep, record: FilmCastRecord) -> FilmCastRecordModel:
    views = await match_actresses(repo, record.actresses)
    names: dict[int, str] = {}
    for actor_id in {m.actor_id for v in views for m in v.matches}:
        actor = await repo.get_actor(actor_id)
        if actor is not None:
            names[actor_id] = actor.name
    return FilmCastRecordModel(
        state=record.state,
        source_url=record.source_url,
        first_seen_at=record.first_seen_at,
        fetched_at=record.fetched_at,
        actresses=[_actress_item(view, names) for view in views],
    )


def _actress_item(view: ActressView, names: dict[int, str]) -> CommunityActressItem:
    actress = view.actress
    return CommunityActressItem(
        actress_id=actress.actress_id,
        name=actress.name,
        aliases=list(actress.aliases),
        url=actress.url,
        matches=[
            CommunityActorLink(written=m.written, actor_id=m.actor_id, actor_name=names[m.actor_id])
            for m in view.matches
            if m.actor_id in names
        ],
        ambiguous=list(view.ambiguous),
    )


async def _film_response(
    number: str, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep, outcome: RefreshOutcome | None = None
) -> FilmCommunityCast:
    key = film_key(number)
    if key is None:
        return FilmCommunityCast(number=number, applicable=False, cookie_configured=False, due=False)
    crawler = await _crawler(runtime)
    record = outcome.record if outcome is not None else await _store(config).get(key, SITE)
    return FilmCommunityCast(
        number=key,
        applicable=True,
        cookie_configured=bool(crawler.cookies),
        due=is_due(record, utcnow()),
        attempt=outcome.attempt if outcome is not None else None,
        record=await _record_model(repo, record) if record is not None else None,
    )


@router.get("/films/{number}")
async def get_film_community_cast(
    number: str, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> FilmCommunityCast:
    """库里记着的社区记载出演者 (不请求站点)."""
    return await _film_response(number, repo, config, runtime)


@router.post("/films/{number}/refresh")
async def refresh_film_community_cast(
    number: str, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> FilmCommunityCast:
    """到 FC2CMADB 反查一次 (已登录时 2 个请求, 受该站限速与请求预算约束). 请求失败时 ``error`` 给失败类别, 记录不变."""
    key = film_key(number)
    if key is None:
        return await _film_response(number, repo, config, runtime)
    if await repo.is_held(key) or await repo.is_held(number):  # (fork) 暂停处理: 不向站点补查
        raise HTTPException(status_code=409, detail=HELD_LABEL)
    store = _store(config)
    try:
        outcome = await refresh_film(await _crawler(runtime), store, key)
    except SourceError as exc:  # 含 RequestError; 被闸挡下 (停用 / 熔断 / 预算) 也是这个
        reason = str(exc.reason)
        logger.warning("community cast refresh failed", number=key, reason=reason)
        response = await _film_response(key, repo, config, runtime)
        return response.model_copy(update={"error": reason})
    logger.info(
        "community cast refreshed",
        number=key,
        attempt=outcome.attempt if outcome else None,
        actresses=len(outcome.record.actresses) if outcome and outcome.record else 0,
    )
    return await _film_response(key, repo, config, runtime, outcome)


class _MetadataIds:
    """番号 → 片库条目 id, 同一请求里查过的记住."""

    def __init__(self, repo: RepoDep) -> None:
        self._repo = repo
        self._ids: dict[str, int | None] = {}

    async def get(self, number: str) -> int | None:
        if number not in self._ids:
            item = await self._repo.get_metadata_by_number(number)
            self._ids[number] = item.id if item is not None else None
        return self._ids[number]


async def _actor_links(
    actor_id: int, repo: RepoDep, store: CommunityCastStore | None
) -> tuple[Actor, list[str], list[LinkedFilm]]:
    """演员 (不存在时 404)、他的名字 (展示名与别名) 与记录里对上他的作品."""
    actor = await repo.get_actor(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="actor not found")
    names = [actor.name, *await repo.get_actor_aliases(actor_id)]
    records = await store.all_found(SITE) if store is not None else []
    return actor, names, films_linked_to(records, names)


async def _actress_model(
    actress: CommunityActress, numbers: list[str], works: ActressWorksRecord | None, ids: _MetadataIds
) -> ActorFc2cmadbActress:
    shown = works.actress if works is not None else actress
    return ActorFc2cmadbActress(
        actress_id=shown.actress_id,
        name=shown.name,
        aliases=list(shown.aliases),
        url=shown.url,
        linked_numbers=numbers,
        total=works.total if works is not None else None,
        last_page=works.last_page if works is not None else None,
        pages=list(works.pages) if works is not None else [],
        fetched_at=works.fetched_at if works is not None else None,
        works=[
            Fc2cmadbWork(
                number=(number := fc2_number(str(stored.work.video_id), ppv=False)),
                metadata_id=await ids.get(number),
                title=stored.work.title,
                release_date=stored.work.release_date,
                runtime=stored.work.runtime,
                seller=stored.work.seller,
                removed=stored.work.removed,
                first_seen_at=stored.first_seen_at,
            )
            for stored in (works.works if works is not None else ())
        ],
    )


@router.get("/actors/{actor_id}")
async def get_actor_community_works(
    actor_id: int, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> ActorCommunityWorks:
    """演员页: wiki 记载的 FC2 作品、FC2CMADB 记录里链到这位演员的作品与站内演员的作品列表 (都不请求站点)."""
    path = config.cold.data_dir / STORE_FILENAME
    store = CommunityCastStore(path) if path.exists() else None
    actor, _, links = await _actor_links(actor_id, repo, store)
    ids = _MetadataIds(repo)
    wiki = wiki_fc2_works(actor.raw)
    wiki_model = (
        ActorWikiFc2(
            works=[ActorFc2Work(number=n, metadata_id=await ids.get(n)) for n in wiki.numbers],
            source_url=wiki.source_url,
            fetched_at=wiki.fetched_at,
        )
        if wiki is not None
        else None
    )
    linked = [
        ActorLinkedFilm(
            number=link.record.number,
            metadata_id=await ids.get(link.record.number),
            written=link.written,
            actress_name=link.actress.name,
            actress_url=link.actress.url,
            source_url=link.record.source_url,
            fetched_at=link.record.fetched_at,
        )
        for link in links
    ]
    actresses = [
        await _actress_model(
            actress,
            [link.record.number for link in links if link.actress.actress_id == actress.actress_id],
            await store.works(SITE, actress.actress_id) if store is not None else None,
            ids,
        )
        for actress in linked_actresses(links)
    ]
    recorded = await store.recorded_numbers(SITE) if store is not None else set()
    return ActorCommunityWorks(
        wiki=wiki_model,
        linked=linked,
        cookie_configured=await _cookie_configured(runtime),
        actresses=actresses,
        discoverable=discover_numbers(wiki, recorded) if not actresses else [],
    )


@router.post("/actors/{actor_id}/discover")
async def discover_actor_actress(
    actor_id: int, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> DiscoverResult:
    """用 wiki 记载的、还没查过的几部作品到 FC2CMADB 反查出演者 (每部 2 个请求), 对上这位演员就停.

    请求失败或登录失效时停下, 已查到的照常入库.
    """
    store = _store(config)
    actor, names, _ = await _actor_links(actor_id, repo, store)
    crawler = await _crawler(runtime)
    result = DiscoverResult(checked=[], attempts=[])
    for number in discover_numbers(wiki_fc2_works(actor.raw), await store.recorded_numbers(SITE)):
        try:
            outcome = await refresh_film(crawler, store, number)
        except SourceError as exc:
            result.error = str(exc.reason)
            logger.warning("community cast discover failed", actor_id=actor_id, number=number, reason=result.error)
            break
        if outcome is None:
            continue
        result.checked.append(number)
        result.attempts.append(outcome.attempt)
        if outcome.attempt in (CastState.NOT_LOGGED_IN, CastState.LOGIN_EXPIRED):
            break
        if outcome.record is not None and films_linked_to([outcome.record], names):
            break
    logger.info("community cast discover", actor_id=actor_id, checked=result.checked, error=result.error)
    return result


@router.post("/actresses/{actress_id}/works/refresh")
async def refresh_actress_works_page(
    actress_id: int, config: ConfigDep, runtime: RuntimeDep, page: Annotated[int, Query(ge=1, le=1000)] = 1
) -> ActressWorksRefresh:
    """取 FC2CMADB 站内演员作品列表的一页 (每页 30 部, 2 个请求) 并入库. 请求失败时 ``error`` 给失败类别, 记录不变."""
    try:
        outcome = await refresh_actress_works(await _crawler(runtime), _store(config), actress_id, page)
    except SourceError as exc:
        reason = str(exc.reason)
        logger.warning("community actress works failed", actress_id=actress_id, page=page, reason=reason)
        return ActressWorksRefresh(actress_id=actress_id, page=page, error=reason)
    logger.info("community actress works", actress_id=actress_id, page=page, attempt=outcome.attempt)
    return ActressWorksRefresh(actress_id=actress_id, page=page, attempt=outcome.attempt)
