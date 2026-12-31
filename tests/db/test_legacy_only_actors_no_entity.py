"""只出现在旧 NFO 里、网上来源的名单里没有的演员名: 不新建演员实体 (台账 Q185), 名字仍留在影片的演员名单里."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete as sqla_delete
from sqlmodel import col

from amane.aggregate.actor_merge import legacy_only_names
from amane.db.models import Actor, FacetKind, MetadataActor, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.db.repo_types import WriteMode
from amane.enums import MetadataField

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

F = "female"


def _snap(*names: str) -> dict[str, object]:
    return {"actors": [{"name": n, "gender": F} for n in names]}


def _raw(web: list[str] | None, nfo: list[str], **extra: dict[str, object]) -> dict[str, dict[str, object]]:
    raw: dict[str, dict[str, object]] = {"local_nfo": _snap(*nfo)}
    if web is not None:
        raw["javdb"] = _snap(*web)
    raw.update(extra)
    return raw


async def _names(repo: Repository, *names: str) -> set[str]:
    return {a.name for a in await repo.get_actors_by_names(list(names))}


async def test_legacy_only_name_gets_no_entity_but_stays_in_the_cast(repo: Repository) -> None:
    await repo.upsert_metadata("F-1", actors=["甲", "旧NFO人"], raw=_raw(["甲"], ["甲", "旧NFO人"]))
    meta = await repo.get_metadata_by_number("F-1")
    assert meta is not None
    assert meta.actors == ["甲", "旧NFO人"]  # 名单不丢信息 (NFO 照写)
    assert await _names(repo, "甲", "旧NFO人") == {"甲"}  # 只为网上有的人建实体
    assert await repo.get_actor_film_numbers((await repo.get_actors_by_names(["甲"]))[0].id or 0) == ["F-1"]


async def test_existing_film_upsert_also_skips_legacy_only_names(repo: Repository) -> None:
    """同一部片第二次写入 (走已有影片的 upsert 分支) 也不为旧 NFO 独有的名字建实体."""
    await repo.upsert_metadata("F-12", actors=["甲"], raw=_raw(["甲"], ["甲"]))
    await repo.upsert_metadata("F-12", actors=["甲", "旧NFO人"], raw=_raw(["甲"], ["甲", "旧NFO人"]))
    assert await _names(repo, "旧NFO人") == set()
    meta = await repo.get_metadata_by_number("F-12")
    assert meta is not None and meta.actors == ["甲", "旧NFO人"]


async def test_locked_cast_lifts_the_exemption_when_links_are_rebuilt(repo: Repository) -> None:
    """演员名单被用户锁定 (手动写入): 名单是用户定的, 之后重建关联行 (合并别的演员) 时名单里的人照常建实体."""
    film = await repo.upsert_metadata(
        "F-13", actors=["甲", "乙", "旧NFO人"], raw=_raw(["甲", "乙"], ["甲", "乙", "旧NFO人"])
    )
    assert film.id is not None
    assert await _names(repo, "旧NFO人") == set()
    await repo.update_metadata(film.id, mode=WriteMode.MANUAL, actors=["甲", "乙", "旧NFO人"])  # 锁定名单
    [ghost] = await repo.get_actors_by_names(["旧NFO人"])
    assert ghost.id is not None
    async with repo._write_session() as session:  # 把用户建出来的实体删掉, 模拟「库里没有这个人」
        await session.exec(sqla_delete(MetadataActor).where(col(MetadataActor.actor_id) == ghost.id))
        await session.exec(sqla_delete(Actor).where(col(Actor.id) == ghost.id))
        await session.commit()
    assert await _names(repo, "旧NFO人") == set()
    [a] = await repo.get_actors_by_names(["甲"])
    [b] = await repo.get_actors_by_names(["乙"])
    assert a.id and b.id
    assert await repo.merge_facets(FacetKind.ACTOR, a.id, [b.id]) is not None
    assert await _names(repo, "旧NFO人") == {"旧NFO人"}  # 名单锁着: 不当作旧 NFO 独有, 建了实体


async def test_no_web_list_keeps_creating_entities(repo: Repository) -> None:
    """所有来源都没有名单 (旧 NFO 是唯一依据): 照常建."""
    await repo.upsert_metadata("F-2", actors=["乙"], raw=_raw(None, ["乙"]))
    assert await _names(repo, "乙") == {"乙"}
    await repo.upsert_metadata("F-3", actors=["丙"], raw={"local_nfo": _snap("丙"), "javdb": {"title": "x"}})
    assert await _names(repo, "丙") == {"丙"}  # 来源没有演员名单也算「没有名单」


async def test_existing_entity_is_linked_as_before(repo: Repository) -> None:
    await repo.upsert_metadata("F-4", actors=["旧NFO人"])  # 没有来源快照: 建出实体
    await repo.upsert_metadata("F-5", actors=["甲", "旧NFO人"], raw=_raw(["甲"], ["甲", "旧NFO人"]))
    [actor] = await repo.get_actors_by_names(["旧NFO人"])
    assert sorted(await repo.get_actor_film_numbers(actor.id or 0)) == ["F-4", "F-5"]


async def test_name_listed_by_a_web_source_creates_the_entity(repo: Repository) -> None:
    await repo.upsert_metadata("F-6", actors=["甲", "丁"], raw=_raw(["甲"], ["甲", "丁"]))
    assert await _names(repo, "丁") == set()
    await repo.upsert_metadata("F-6", actors=["甲", "丁"], raw=_raw(["甲", "丁"], ["甲", "丁"]))
    assert await _names(repo, "丁") == {"丁"}


async def test_stale_or_unreleased_snapshots_do_not_count_as_web(repo: Repository) -> None:
    raw = _raw(
        ["甲"],
        ["甲", "戊"],
        dmm={**_snap("戊"), "_stale": {"since": "x"}},
        avbase={**_snap("戊"), "_identity": {"state": "held"}},
    )
    await repo.upsert_metadata("F-7", actors=["甲", "戊"], raw=raw)
    assert await _names(repo, "戊") == set()


async def test_rebuilds_do_not_create_the_entity_later(repo: Repository) -> None:
    """合并两个别的演员会重写这部片的关联行: 只在旧 NFO 里的名字仍不建实体."""
    await repo.upsert_metadata("F-8", actors=["甲", "乙", "旧NFO人"], raw=_raw(["甲", "乙"], ["甲", "乙", "旧NFO人"]))
    [a] = await repo.get_actors_by_names(["甲"])
    [b] = await repo.get_actors_by_names(["乙"])
    assert a.id and b.id
    assert await repo.merge_facets(FacetKind.ACTOR, a.id, [b.id]) is not None
    assert await _names(repo, "旧NFO人") == set()
    meta = await repo.get_metadata_by_number("F-8")
    assert meta is not None and meta.actors == ["甲", "旧NFO人"]


async def test_order_of_unlinked_names_is_kept(repo: Repository) -> None:
    """不建实体的名字留在原来的位置, 不被挪到名单末尾."""
    await repo.upsert_metadata("F-9", actors=["旧NFO人", "甲", "乙"], raw=_raw(["甲", "乙"], ["旧NFO人", "甲", "乙"]))
    meta = await repo.get_metadata_by_number("F-9")
    assert meta is not None and meta.actors == ["旧NFO人", "甲", "乙"]
    assert await _names(repo, "旧NFO人") == set()


async def test_manual_write_creates_entities_for_the_names_the_user_adds(repo: Repository) -> None:
    """手动加的名字照常建实体 (哪怕它只在旧 NFO 的名单里); 只改别的字段则保持现状, 不顺手把没建实体的人建出来."""
    film = await repo.upsert_metadata("F-10", actors=["甲", "旧NFO人"], raw=_raw(["甲"], ["甲", "旧NFO人"]))
    assert film.id is not None
    assert await _names(repo, "旧NFO人") == set()
    await repo.update_metadata(film.id, mode=WriteMode.MANUAL, title="新标题")
    assert await _names(repo, "旧NFO人") == set()
    await repo.update_metadata(film.id, mode=WriteMode.MANUAL, actors=["甲", "旧NFO人", "手动加的"])
    assert await _names(repo, "旧NFO人", "手动加的") == {"旧NFO人", "手动加的"}
    [actor] = await repo.get_actors_by_names(["旧NFO人"])
    assert await repo.get_actor_film_numbers(actor.id or 0) == ["F-10"]


async def test_q178_keep_nfo_choice_creates_the_entity(repo: Repository) -> None:
    """Q178 字段审核里用户选「保留 NFO」的人: 照常建实体."""
    film = await repo.upsert_metadata("F-11", actors=["甲"], raw=_raw(["甲"], ["甲", "旧NFO人"]))
    assert film.id is not None
    async with repo._write_session() as session:
        review = NfoFieldReview(
            metadata_id=film.id,
            field=MetadataField.ACTORS,
            status=NfoReviewStatus.PENDING,
            nfo_value=["甲", "旧NFO人"],
            online_value=["甲"],
        )
        session.add(review)
        await session.commit()
        await session.refresh(review)
        review_id = review.id
    assert review_id is not None
    assert await repo.resolve_nfo_review(review_id, NfoReviewChoice.NFO, {"actors": ["甲", "旧NFO人"]}) is not None
    assert await _names(repo, "旧NFO人") == {"旧NFO人"}
    # 名单被锁 (用户定的): 之后重建关联行 (如合并别的演员) 也不再当成「旧 NFO 独有」
    [a] = await repo.get_actors_by_names(["甲"])
    [b] = await repo.get_actors_by_names(["旧NFO人"])
    assert a.id and b.id
    assert sorted(await repo.get_actor_film_numbers(b.id)) == ["F-11"]


async def test_pure_helper() -> None:
    raw = _raw(["甲", "乙"], ["甲", "丙", "ＡＢ"])
    assert legacy_only_names(raw, ["甲", "乙", "丙", "ＡＢ", "不在NFO"]) == {"丙", "ＡＢ"}
    assert legacy_only_names(raw, ["AB"]) == {"AB"}  # 全角半角同一个比对键
    assert legacy_only_names(None, ["甲"]) == set()
    assert legacy_only_names(_raw(None, ["甲"]), ["甲"]) == set()
    # 全半角、空格写法差异不算不同
    assert legacy_only_names(_raw(["成瀬心美"], ["成瀬 心美"]), ["成瀬 心美"]) == set()


def test_q535_joined_names_on_a_web_list_are_not_legacy_only() -> None:
    """(fork, Q535) sougouwiki 快照里「・」连写的共演名要拆开比, 拆出来的人不算只在旧 NFO."""
    raw = {
        "local_nfo": {"actors": [{"name": "青空一花"}, {"name": "海野二葉"}]},
        "sougouwiki_film": {"actors": [{"name": "青空一花・海野二葉"}]},
    }
    assert legacy_only_names(raw, ["青空一花", "海野二葉"]) == set()
