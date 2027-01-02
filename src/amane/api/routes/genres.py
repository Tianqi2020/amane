"""JavLibrary 类别表: 查看与改显示名、待审映射的列表与改判. 改名与撤销映射改到影片标签时 NFO 按设置同步 (``facet_dedup.sync_nfo``)."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query, Request

from ...db.models import FacetKind, FacetRuleChange, GenreMapping
from ...db.repo_types import FacetChange, FacetRename, MetadataFacetChange, UndoConflictError
from ...db.repos.genre_changes import LOG_MAPPING, LOG_NAME, LOG_TRANSLATION, mapping_row  # (fork)
from ...enums import GenreMappingAction, GenreMappingOrigin, Language
from ...handlers.genre_canon import GenreCanonService, genre_display_name, tag_target
from ...handlers.genre_revert import MappingRevert, prepare_revert, restore_film_tags, revert_renames  # (fork)
from ...parsing.genre_canon import Genre, GenreKind, Outcome, genre_key, learned_genre, load_genres, load_seed
from ...utils.name_key import match_key
from ..deps import ConfigDep, RepoDep
from ..models.genres import (
    GenreCatalogResponse,
    GenreChangeItem,
    GenreItem,
    GenreMappingDeleted,
    GenreMappingDeleteResponse,
    GenreMappingRequest,
    GenreNameRequest,
    GenreNameResponse,
    GenreReviewItem,
    GenreReviewListResponse,
    LearnedGenreItem,
    LearnedGenreListResponse,
)
from ..support.change_log import request_actor  # (fork)
from ..support.facet_sync import submit_change_sync  # (fork)

logger = structlog.get_logger()

router = APIRouter(prefix="/genres", tags=["genres"])


async def _genre(repo: RepoDep, code: str) -> Genre:
    """内置类别, 或从 JavLibrary 作品页学到的类别 (可作人工映射目标、可改显示名)."""
    for genre in load_genres():
        if genre.code == code:
            return genre
    for row in await repo.list_learned_genres():
        if row.code == code:
            try:
                return learned_genre(row.code, row.name, GenreKind(row.kind))
            except ValueError:
                break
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
            row = (await repo.get_genre_mappings([key])).get(key)
            if row is not None and row.code is not None and row.reason == _OLD_NAME_REASON:
                owner = next((g.ja for g in load_genres() if g.code == row.code), row.code)
                raise _conflict(f"「{name}」是类别「{owner}」改名前的旧名, 先在映射里改掉它再用")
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
    config: ConfigDep,
    old_overrides: dict[str, tuple[str | None, str | None]],
    code: str,
    old: str,
    new: str,
    target: Language,
) -> tuple[int, int]:
    """返回 (改了的影片数, 因用户锁住没改的影片数). 只把属于本类别的标签 (按旧显示名判回本类别的) 在影片上换成新名, 不整体搬标签."""
    probe = GenreCanonService(repo, target, [], record_unknown=False, overrides=old_overrides)
    entities = [entity.name for entity in await repo.list_facet_dedup_entities(FacetKind.TAG)]
    decided = await probe.decisions(entities)
    # 只认确实映射到本类别的; 待审的建议类别、复合名拆出的部分 (未知但带建议) 不是本类别的标签.
    names = {name for name, d in decided.items() if d.outcome is Outcome.MAPPED and d.code == code}
    names.add(old)
    keys = {k for name in names for k in (match_key(name), genre_key(name))}
    changes: list[MetadataFacetChange] = []
    for film in await repo.list_tag_films_by_keys(keys):
        renamed = list(dict.fromkeys(new if tag in names else tag for tag in film.tags))
        if renamed != film.tags:
            changes.append(MetadataFacetChange(metadata_id=film.metadata_id, before=renamed, after=film.tags))
    await repo.retarget_locked_skips(FacetKind.TAG, names - {new}, new)  # (fork) 上次挡下的跟着换新名 / 撤掉
    locked: set[int] = set()
    applied = await repo.set_film_tags(changes, source="manual", skipped=locked) if changes else []
    gone = sorted({tag for c in applied for tag in c.after if tag not in c.before})  # (fork) after 是改前
    renames = [FacetRename(kind=FacetKind.TAG, old=tag, new=new) for tag in gone]
    await submit_change_sync(repo, config, FacetKind.TAG, FacetChange(renames=renames, changes=applied))
    return len(applied), len(locked)


_OLD_NAME_REASON = "改显示名前的旧名"


async def _remember_old_names(repo: RepoDep, code: str, old_pair: tuple[str | None, str | None]) -> None:
    """改名前给旧的自定义名各写一条手动映射 (指向本类别): 旧 NFO 再导入时仍认得它; 已有映射行的不动."""
    names = [name for name in old_pair if name]
    existing = await repo.get_genre_mappings([genre_key(name) for name in names])
    for name in names:
        if genre_key(name) not in existing:
            await repo.set_genre_mapping(
                name, GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code, reason=_OLD_NAME_REASON
            )


async def _rename(
    repo: RepoDep,
    config: ConfigDep,
    code: str,
    zh_cn: str | None,
    zh_tw: str | None,
    actor: str,
    expect: tuple[str | None, str | None] | None = None,  # (fork, Q432) 撤回: 现值仍是它才写
) -> GenreNameResponse:
    genre = await _genre(repo, code)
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
    try:
        old_pair = await repo.set_genre_name_override(code, cn, tw, expect=expect)  # (fork) 改前值与写同一事务
    except UndoConflictError as exc:
        raise _conflict(str(exc)) from exc
    await _remember_old_names(repo, code, old_pair or (None, None))
    await repo.record_genre_change(  # (fork)
        LOG_NAME,
        actor,
        code,
        None if old_pair is None else {"zh_cn": old_pair[0], "zh_tw": old_pair[1]},
        None if cn is None and tw is None else {"zh_cn": cn, "zh_tw": tw},
    )
    new = await genre_display_name(repo, target, code)
    renamed: str | None = None
    changed = locked = 0
    if old != new and target in (Language.ZH_CN, Language.ZH_TW):
        changed, locked = await _follow_library(repo, config, old_overrides, code, old, new, target)
        renamed = old if changed else None
    overrides = await repo.list_genre_name_overrides()
    logger.info("genre display name changed", code=code, old=old, new=new, changed_metadata=changed)
    return GenreNameResponse(
        item=_item(genre, overrides.get(code, (None, None))),
        renamed_tag=renamed,
        changed_metadata=changed,
        locked_skipped=locked,
    )


@router.put("/{code}/name")
async def set_genre_name(
    code: str, req: GenreNameRequest, repo: RepoDep, config: ConfigDep, request: Request
) -> GenreNameResponse:
    """改类别的中文显示名 (存库, 覆盖内置值); 库里已有的对应标签随之改名."""
    return await _rename(repo, config, code, req.zh_cn, req.zh_tw, request_actor(request))


@router.delete("/{code}/name")
async def reset_genre_name(code: str, repo: RepoDep, config: ConfigDep, request: Request) -> GenreNameResponse:
    """恢复内置显示名."""
    return await _rename(repo, config, code, None, None, request_actor(request))


@router.get("/learned")
async def list_learned_genres(repo: RepoDep) -> LearnedGenreListResponse:
    """学到的 JavLibrary 类别: 来自作品页、类别页未列出, 内置表没有; 标签收敛已把它们当类别, 供以后并入内置表."""
    rows = await repo.list_learned_genres()
    items = [
        LearnedGenreItem(
            code=row.code,
            name=row.name,
            kind=GenreKind(row.kind),
            source=row.source,
            first_number=row.first_number,
            created_at=row.created_at,
        )
        for row in rows
        if row.kind in {k.value for k in GenreKind}
    ]
    return LearnedGenreListResponse(items=items, total=len(items))


@router.get("/reviews")
async def list_genre_reviews(repo: RepoDep, config: ConfigDep) -> GenreReviewListResponse:
    """待审映射: 待判的标签 (判定前按原名保留为独立分类). 同一个标签只出一行 (原文行并入译名行), 按影片数倒序."""
    target = tag_target(config.hot)
    rows = await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])
    by_key = {row.match_key: row for row in rows}
    translated = await repo.get_tag_translations([match_key(row.source_name) for row in rows], target)
    merged_into: dict[str, str] = {}
    """被并入的行 (按键) → 并入哪一行."""
    for row in rows:
        # 原文行并入译名行; 译名表里原文译成的名字也有待审行时同样并入它.
        for raw in row.raw_names:
            key = genre_key(raw)
            if key != row.match_key and key in by_key:
                merged_into.setdefault(key, row.match_key)
        if (tr := translated.get(match_key(row.source_name))) is not None:
            key = genre_key(tr.translated)
            if key != row.match_key and key in by_key:
                merged_into.setdefault(row.match_key, key)
    groups: dict[str, list[GenreMapping]] = {}
    for row in rows:
        head = row.match_key
        seen = {head}
        while head in merged_into and merged_into[head] not in seen:
            head = merged_into[head]
            seen.add(head)
        groups.setdefault(head, []).append(row)
    counts: dict[str, int] = {}
    for entity in await repo.list_facet_dedup_entities(FacetKind.TAG):
        key = genre_key(entity.name)
        counts[key] = counts.get(key, 0) + entity.count
    canon = await GenreCanonService(repo, target, [], record_unknown=False).canonicalizer()
    items: list[GenreReviewItem] = []
    for head, members in groups.items():
        row = by_key[head]
        names = [m.source_name for m in members if m is not row]
        raws = list(dict.fromkeys([*row.raw_names, *names, *(r for m in members for r in m.raw_names)]))
        raws = [raw for raw in raws if genre_key(raw) != head]
        keys = {head, *(genre_key(raw) for raw in raws)}
        items.append(
            GenreReviewItem(
                source_name=row.source_name,
                raw_names=raws,
                film_count=sum(counts.get(key, 0) for key in keys),
                suggested_code=row.code,
                suggested_name=canon.display_name(row.code) if canon.known_code(row.code) and row.code else None,
                confidence=row.confidence,
                reason=row.reason,
                origin=row.origin,
            )
        )
    items.sort(key=lambda item: (-item.film_count, item.source_name))
    return GenreReviewListResponse(items=items, total=len(items))


async def _keep_group(repo: RepoDep, source_name: str, keep_as: str | None) -> str:
    """保留组的规范名: 没指定自成一组; 指定的必须是已有的组 (内置种子或库里别的保留行)."""
    if keep_as is None or genre_key(keep_as) == genre_key(source_name):
        return source_name
    known = {row.keep_name for row in load_seed() if row.action is GenreMappingAction.KEEP and row.keep_name}
    known.update(
        row.keep_name for row in await repo.list_genre_mappings(actions=[GenreMappingAction.KEEP]) if row.keep_name
    )
    match = next((name for name in known if genre_key(name) == genre_key(keep_as)), None)
    if match is None:
        raise HTTPException(status_code=400, detail="保留组不存在 (只能并入已有的保留组)")
    return match


@router.delete("/mappings")
async def delete_genre_mapping(
    repo: RepoDep, config: ConfigDep, source_name: Annotated[str, Query(min_length=1)], request: Request
) -> GenreMappingDeleteResponse:
    """撤销一个标签写法的人工判定: 删掉它 (及 ``PUT`` 时一并写上的原文) 的手动行, 再灌一次内置种子, 让种子 / 规则重新生效.

    只删手动行, 种子、规则、大模型写的行不动; 没有手动行返回 404. 库里影片因这条判定换过的标签随之还原
    (``handlers/genre_revert.py``).

    (fork) 只给程序 / 脚本用, 界面没有入口.
    """
    source = source_name.strip()
    existing = (await repo.get_genre_mappings([genre_key(source)])).get(genre_key(source))
    names = [source, *(existing.raw_names if existing is not None else [])]
    revert = await prepare_revert(repo, config.hot, [genre_key(name) for name in names])  # (fork)
    removed = await repo.delete_manual_genre_mappings(names)
    if not removed:
        raise HTTPException(status_code=404, detail="这个写法没有人工判定")
    await repo.seed_genre_mappings(load_seed())
    after = await repo.get_genre_mappings([row.match_key for row in removed])
    for row in removed:  # (fork)
        now = after.get(row.match_key)
        await repo.record_genre_change(
            LOG_MAPPING, request_actor(request), row.source_name, mapping_row(row), mapping_row(now) if now else None
        )
    await _restore_films(repo, config, revert)  # (fork)
    # 删前的值全记进日志: 测试模式下映射写入不进还原账本, 光看日志也能恢复.
    logger.info(
        "manual genre mapping deleted",
        source_name=source,
        removed=[
            {"source_name": row.source_name, "action": str(row.action), "code": row.code, "keep_name": row.keep_name}
            for row in removed
        ],
    )
    current = (await repo.get_genre_mappings([genre_key(source)])).get(genre_key(source))
    return GenreMappingDeleteResponse(
        removed=[
            GenreMappingDeleted(source_name=row.source_name, action=row.action, code=row.code, keep_name=row.keep_name)
            for row in removed
        ],
        current_action=current.action if current is not None else None,
        current_code=current.code if current is not None else None,
        current_origin=current.origin if current is not None else None,
    )


@router.put("/mappings", status_code=204)
async def set_genre_mapping(req: GenreMappingRequest, repo: RepoDep, config: ConfigDep, request: Request) -> None:
    """人工判定一个标签写法 (写成手动行, 之后自动写入不再覆盖). 对库里已有影片的生效由 ``genre_canonicalize`` 任务按标签重算;
    (fork) 改判已有的映射时, 按旧映射换过标签的影片在这里直接改成新判定 (任务只看现有标签, 算不回来).

    待审行记的是翻译后的名字: 同一判定也写到它的原文上 (影片上可能还是原文, 没有译名时下次刮削也照办).
    """
    if req.action is GenreMappingAction.REVIEW:
        raise HTTPException(status_code=400, detail="不能把标签判回待审")
    code: str | None = None
    if req.action is GenreMappingAction.MAP:
        if req.code is None:
            raise HTTPException(status_code=400, detail="映射到类别需要给出类别代码")
        genre = await _genre(repo, req.code)
        if genre.kind is GenreKind.ATTR:
            raise HTTPException(status_code=400, detail="属性类不是分类, 请选「属性丢弃」")
        code = genre.code
    source = req.source_name.strip()
    keep_name = await _keep_group(repo, source, req.keep_as) if req.action is GenreMappingAction.KEEP else None
    names = [source]
    existing = (await repo.get_genre_mappings([genre_key(source)])).get(genre_key(source))
    if existing is not None:
        names.extend(existing.raw_names)
    keys = [genre_key(name) for name in names]
    before = await repo.get_genre_mappings(keys)  # (fork)
    decided = [key for key, row in before.items() if row.action is not GenreMappingAction.REVIEW]  # (fork)
    revert = await prepare_revert(repo, config.hot, keys) if decided else None
    for name in dict.fromkeys(names):
        await repo.set_genre_mapping(
            name,
            req.action,
            GenreMappingOrigin.MANUAL,
            code=code,
            keep_name=keep_name,
            reason="人工判定",
        )
    after = await repo.get_genre_mappings(keys)  # (fork)
    for key, row in after.items():
        old = before.get(key)
        await repo.record_genre_change(
            LOG_MAPPING, request_actor(request), row.source_name, mapping_row(old) if old else None, mapping_row(row)
        )
    if revert is not None:  # (fork)
        await _restore_films(repo, config, revert)


async def _restore_films(repo: RepoDep, config: ConfigDep, revert: MappingRevert) -> None:
    """(fork) 映射撤销之后把受影响影片的标签还原, NFO 按设置跟上."""
    applied = await restore_film_tags(repo, revert)
    for renames, ids in revert_renames(applied):
        change = FacetChange(renames=renames, changes=[c for c in applied if c.metadata_id in ids])
        await submit_change_sync(repo, config, FacetKind.TAG, change)


def _change_item(row: FacetRuleChange) -> GenreChangeItem:
    before, after = row.before_evidence or {}, row.after_evidence or {}
    assert row.id is not None
    return GenreChangeItem(
        id=row.id,
        log=before["log"],
        actor=before["actor"],
        source_name=row.source_name,
        change=row.change,
        before=before.get("row"),
        after=after.get("row"),
        created_at=row.created_at,
    )


@router.get("/changes")
async def list_genre_changes(repo: RepoDep, limit: Annotated[int, Query(ge=1, le=1000)] = 200) -> list[GenreChangeItem]:
    """(fork) 修改记录, 新的在前."""
    return [_change_item(row) for row in await repo.list_genre_changes(limit)]


@router.post("/changes/{change_id}/revert", status_code=204)
async def revert_genre_change(change_id: int, repo: RepoDep, config: ConfigDep, request: Request) -> None:
    """(fork) 按记录写回改动前的值 (撤销本身也记一条). 撤销映射时影片标签由程序按撤销后的判定还原.

    现值已经不是那次改动之后的值时回 409, 不盖掉后来的修改."""
    row = await repo.get_genre_change(change_id)
    if row is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    item = _change_item(row)
    actor = request_actor(request)
    if item.log == LOG_NAME:
        now = (await repo.list_genre_name_overrides()).get(item.source_name)
        after = item.after or {}
        expect = (after.get("zh_cn"), after.get("zh_tw"))
        if (now or (None, None)) != expect:
            raise _conflict("这个类别的显示名之后又被改过, 没有撤回")
        old = item.before or {}
        await _rename(repo, config, item.source_name, old.get("zh_cn"), old.get("zh_tw"), actor, expect)
        return
    if item.log == LOG_TRANSLATION:
        if item.before is None or item.after is None:
            raise _conflict("这条记录不全, 撤不了")
        try:
            restored = await repo.restore_tag_translation(
                item.before["id"], item.before["translated"], item.before["manual"], expect=item.after["translated"]
            )
        except UndoConflictError as exc:
            raise _conflict(str(exc)) from exc
        if restored is not None and restored.facet is not None:  # (fork) 撤销改名后 NFO 跟着改回
            await submit_change_sync(repo, config, FacetKind.TAG, restored.facet)
        await repo.record_genre_change(LOG_TRANSLATION, actor, item.source_name, item.after, item.before)
        return
    image = item.before or item.after
    if image is None:
        raise _conflict("这条记录不全, 撤不了")
    current = (await repo.get_genre_mappings([image["match_key"]])).get(image["match_key"])
    raw_names = [*(current.raw_names if current is not None else ()), *(image.get("raw_names") or ())]
    revert = await prepare_revert(repo, config.hot, [image["match_key"], *(genre_key(n) for n in raw_names)])
    try:
        previous = await repo.restore_genre_mapping(image["match_key"], item.before, expect=item.after)
    except UndoConflictError as exc:
        raise _conflict(str(exc)) from exc
    await repo.record_genre_change(LOG_MAPPING, actor, item.source_name, previous, item.before)
    await _restore_films(repo, config, revert)
