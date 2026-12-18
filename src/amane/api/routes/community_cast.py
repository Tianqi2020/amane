"""(fork) FC2 作品的社区记载出演者: 影片详情按需反查, 演员页汇总. 规则见 ``community_cast/service.py``."""

import structlog
from fastapi import APIRouter, HTTPException

from ...community_cast.service import (
    SITE,
    ActressView,
    RefreshOutcome,
    film_key,
    films_linked_to,
    is_due,
    match_actresses,
    refresh_film,
    utcnow,
    wiki_fc2_works,
)
from ...community_cast.store import STORE_FILENAME, CommunityCastStore, FilmCastRecord
from ...crawlers.sites.fc2cmadb import FC2CMADBCrawler
from ...net.errors import SourceError
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.community_cast import (
    ActorCommunityWorks,
    ActorFc2Work,
    ActorLinkedFilm,
    ActorWikiFc2,
    CommunityActorLink,
    CommunityActressItem,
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


@router.get("/actors/{actor_id}")
async def get_actor_community_works(actor_id: int, repo: RepoDep, config: ConfigDep) -> ActorCommunityWorks:
    """演员页: wiki 记载的 FC2 作品与 FC2CMADB 记录里链到这位演员的作品 (都不请求站点)."""
    actor = await repo.get_actor(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="actor not found")
    ids: dict[str, int | None] = {}

    async def metadata_id(number: str) -> int | None:
        if number not in ids:
            item = await repo.get_metadata_by_number(number)
            ids[number] = item.id if item is not None else None
        return ids[number]

    wiki = wiki_fc2_works(actor.raw)
    wiki_model = (
        ActorWikiFc2(
            works=[ActorFc2Work(number=n, metadata_id=await metadata_id(n)) for n in wiki.numbers],
            source_url=wiki.source_url,
            fetched_at=wiki.fetched_at,
        )
        if wiki is not None
        else None
    )
    path = config.cold.data_dir / STORE_FILENAME
    records = await CommunityCastStore(path).all_found(SITE) if path.exists() else []
    names = [actor.name, *await repo.get_actor_aliases(actor_id)]
    linked = [
        ActorLinkedFilm(
            number=link.record.number,
            metadata_id=await metadata_id(link.record.number),
            written=link.written,
            actress_name=link.actress.name,
            actress_url=link.actress.url,
            source_url=link.record.source_url,
            fetched_at=link.record.fetched_at,
        )
        for link in films_linked_to(records, names)
    ]
    return ActorCommunityWorks(wiki=wiki_model, linked=linked)
