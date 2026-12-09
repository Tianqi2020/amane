"""JavLibrary 类别表: 查看与改显示名、待审映射的列表与改判. 改名只改库, 不写 NFO."""

import structlog
from fastapi import APIRouter, HTTPException

from ...db.models import FacetKind
from ...db.repo_types import MetadataFacetChange
from ...enums import GenreMappingAction, GenreMappingOrigin, Language
from ...handlers.genre_canon import GenreCanonService, genre_display_name, tag_target
from ...parsing.genre_canon import Genre, GenreCanonicalizer, GenreKind, Outcome, genre_key, load_genres
from ...utils.name_key import match_key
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


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=409, detail=detail)


async def _check_new_names(
    repo: RepoDep,
    code: str,
    old_overrides: dict[str, tuple[str | None, str | None]],
    new_overrides: dict[str, tuple[str | None, str | None]],
    target: Language,
) -> None:
    """改名前用新覆盖值试判: 新名必须判回本类别, 且不能与别的类别重名或撞上库里不属于本类别的标签 (409)."""
    old_pair, new_pair = old_overrides.get(code, (None, None)), new_overrides.get(code, (None, None))
    for index, language in enumerate((Language.ZH_CN, Language.ZH_TW)):
        if old_pair[index] == new_pair[index]:
            continue
        probe = GenreCanonService(repo, language, [], record_unknown=False, overrides=new_overrides)
        name = (await probe.canonicalizer()).display_name(code)
        key = genre_key(name)
        for other in load_genres():
            if other.code == code or other.kind is GenreKind.ATTR:
                continue
            others = [other.ja, other.en, other.zh_cn_name, other.zh_tw_name]
            others.extend(v for v in new_overrides.get(other.code, (None, None)) if v)
            if any(genre_key(n) == key for n in others):
                raise _conflict(f"「{name}」已是类别「{other.ja}」的名字")
        decision = await probe.decision(name)
        if decision.outcome is not Outcome.MAPPED or decision.code != code:
            raise _conflict(f"「{name}」按现有映射不会判回这个类别 (已被判成别的类别、属性或表外分类)")
        if language is target:
            old_probe = GenreCanonService(repo, language, [], record_unknown=False, overrides=old_overrides)
            for entity in await repo.list_facet_dedup_entities(FacetKind.TAG):
                if genre_key(entity.name) != key:
                    continue
                before = await old_probe.decision(entity.name)
                if before.outcome is not Outcome.MAPPED or before.code != code:
                    raise _conflict(f"库里已有标签「{entity.name}」, 它不属于这个类别; 先在映射里处理它")


async def _follow_library(
    repo: RepoDep,
    old_overrides: dict[str, tuple[str | None, str | None]],
    code: str,
    old: str,
    new: str,
    target: Language,
) -> int:
    """只把属于本类别的标签 (按旧显示名判回本类别的) 在影片上换成新名, 不整体搬标签, 不写 NFO."""
    probe = GenreCanonService(repo, target, [], record_unknown=False, overrides=old_overrides)
    names = {
        entity.name
        for entity in await repo.list_facet_dedup_entities(FacetKind.TAG)
        if (await probe.decision(entity.name)).code == code
    }
    names.add(old)
    keys = {k for name in names for k in (match_key(name), genre_key(name))}
    changes: list[MetadataFacetChange] = []
    for film in await repo.list_tag_films_by_keys(keys):
        renamed = list(dict.fromkeys(new if tag in names else tag for tag in film.tags))
        if renamed != film.tags:
            changes.append(MetadataFacetChange(metadata_id=film.metadata_id, before=renamed, after=film.tags))
    return len(await repo.set_film_tags(changes)) if changes else 0


async def _rename(
    repo: RepoDep, config: ConfigDep, code: str, zh_cn: str | None, zh_tw: str | None
) -> GenreNameResponse:
    genre = _genre(code)
    if genre.kind is GenreKind.ATTR:
        raise HTTPException(status_code=400, detail="属性类不是分类, 没有显示名")
    target = tag_target(config.hot)
    old_overrides = await repo.list_genre_name_overrides()
    new_overrides = dict(old_overrides)
    cn, tw = (zh_cn or "").strip() or None, (zh_tw or "").strip() or None
    if cn is None and tw is None:
        new_overrides.pop(code, None)
    else:
        new_overrides[code] = (cn, tw)
    await _check_new_names(repo, code, old_overrides, new_overrides, target)
    old = await genre_display_name(repo, target, code)
    await repo.set_genre_name_override(code, cn, tw)
    new = await genre_display_name(repo, target, code)
    renamed: str | None = None
    changed = 0
    if old != new and target in (Language.ZH_CN, Language.ZH_TW):
        changed = await _follow_library(repo, old_overrides, code, old, new, target)
        renamed = old if changed else None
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
