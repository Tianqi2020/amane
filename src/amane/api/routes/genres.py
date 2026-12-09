"""JavLibrary 类别表: 查看与改显示名、待审映射的列表与改判. 改名只改库, 不写 NFO."""

import structlog
from fastapi import APIRouter, HTTPException

from ...db.models import FacetKind
from ...enums import GenreMappingAction, GenreMappingOrigin, Language
from ...handlers.genre_canon import genre_display_name, tag_target
from ...parsing.genre_canon import Genre, GenreCanonicalizer, GenreKind, genre_key, load_genres
from ..deps import ConfigDep, RepoDep
from ..models.genres import (
    GenreCatalogResponse,
    GenreItem,
    GenreMappingRequest,
    GenreNameRequest,
    GenreNameResponse,
    GenreReviewItem,
    GenreReviewListResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/genres", tags=["genres"])


def _genre(code: str) -> Genre:
    for genre in load_genres():
        if genre.code == code:
            return genre
    raise HTTPException(status_code=404, detail="类别不存在")


def _item(genre: Genre, override: tuple[str | None, str | None]) -> GenreItem:
    return GenreItem(
        code=genre.code,
        group=genre.group,
        kind=genre.kind,
        ja=genre.ja,
        jl_zh=genre.zh,
        en=genre.en,
        builtin_zh_cn=genre.zh_cn_name,
        builtin_zh_tw=genre.zh_tw_name,
        zh_cn=override[0] or genre.zh_cn_name,
        zh_tw=override[1] or genre.zh_tw_name,
        overridden=override != (None, None),
    )


@router.get("")
async def list_genres(repo: RepoDep) -> GenreCatalogResponse:
    overrides = await repo.list_genre_name_overrides()
    return GenreCatalogResponse(items=[_item(g, overrides.get(g.code, (None, None))) for g in load_genres()])


async def _rename(
    repo: RepoDep, config: ConfigDep, code: str, zh_cn: str | None, zh_tw: str | None
) -> GenreNameResponse:
    genre = _genre(code)
    if genre.kind is GenreKind.ATTR:
        raise HTTPException(status_code=400, detail="属性类不是分类, 没有显示名")
    target = tag_target(config.hot)
    old = await genre_display_name(repo, target, code)
    await repo.set_genre_name_override(code, zh_cn, zh_tw)
    new = await genre_display_name(repo, target, code)
    renamed: str | None = None
    changed = 0
    if old != new and target in (Language.ZH_CN, Language.ZH_TW):
        # 库里已有的这个类别的标签跟着改名: 只改库, 不写 NFO, 不留别名规则.
        change = await repo.move_library_tag(old, new, keep_rules=False)
        if change is not None:
            renamed = old
            changed = len(change.changes)
    overrides = await repo.list_genre_name_overrides()
    logger.info("genre display name changed", code=code, old=old, new=new, changed_metadata=changed)
    return GenreNameResponse(
        item=_item(genre, overrides.get(code, (None, None))), renamed_tag=renamed, changed_metadata=changed
    )


@router.put("/{code}/name")
async def set_genre_name(code: str, req: GenreNameRequest, repo: RepoDep, config: ConfigDep) -> GenreNameResponse:
    """改类别的中文显示名 (存库, 覆盖内置值); 库里已有的对应标签随之改名."""
    return await _rename(repo, config, code, req.zh_cn, req.zh_tw)


@router.delete("/{code}/name")
async def reset_genre_name(code: str, repo: RepoDep, config: ConfigDep) -> GenreNameResponse:
    """恢复内置显示名."""
    return await _rename(repo, config, code, None, None)


@router.get("/reviews")
async def list_genre_reviews(repo: RepoDep, config: ConfigDep) -> GenreReviewListResponse:
    """待审映射: 待判的标签 (判定前按原名保留为独立分类). 按影片数倒序."""
    from_rows = await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])
    counts: dict[str, int] = {}
    for entity in await repo.list_facet_dedup_entities(FacetKind.TAG):
        key = genre_key(entity.name)
        counts[key] = counts.get(key, 0) + entity.count
    canon = GenreCanonicalizer(tag_target(config.hot))
    items = [
        GenreReviewItem(
            source_name=row.source_name,
            film_count=counts.get(row.match_key, 0),
            suggested_code=row.code,
            suggested_name=canon.display_name(row.code) if canon.known_code(row.code) and row.code else None,
            confidence=row.confidence,
            reason=row.reason,
            origin=row.origin,
        )
        for row in from_rows
    ]
    items.sort(key=lambda item: (-item.film_count, item.source_name))
    return GenreReviewListResponse(items=items, total=len(items))


@router.put("/mappings", status_code=204)
async def set_genre_mapping(req: GenreMappingRequest, repo: RepoDep) -> None:
    """人工判定一个标签写法 (写成手动行, 之后自动写入不再覆盖). 对库里已有影片的生效由 ``genre_canonicalize`` 任务按标签重算."""
    if req.action is GenreMappingAction.REVIEW:
        raise HTTPException(status_code=400, detail="不能把标签判回待审")
    code: str | None = None
    if req.action is GenreMappingAction.MAP:
        if req.code is None:
            raise HTTPException(status_code=400, detail="映射到类别需要给出类别代码")
        genre = _genre(req.code)
        if genre.kind is GenreKind.ATTR:
            raise HTTPException(status_code=400, detail="属性类不是分类, 请选「属性丢弃」")
        code = genre.code
    await repo.set_genre_mapping(
        req.source_name.strip(),
        req.action,
        GenreMappingOrigin.MANUAL,
        code=code,
        keep_name=req.source_name.strip() if req.action is GenreMappingAction.KEEP else None,
        reason="人工判定",
    )
