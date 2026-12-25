"""(fork) 演员名字解析的两处补充: 署名括号里的别的写法帮共用别名定人; 合并过的写法在同一部片里仍归给合并成的演员."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.models import Actor, ActorAlias, FacetDedupSource, FacetDedupStatus, FacetKind, Metadata, MetadataActor
from amane.db.repo_types import FacetGroupDraft, MergeRecord, MetadataFacetChange
from amane.db.repos.actor_merge_memory import merged_actor_names, merged_names_of

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _actor(repo: Repository, name: str, aliases: Sequence[str] = ()) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=name)
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add_all(ActorAlias(actor_id=actor.id, name=alias) for alias in aliases)
        await session.commit()
        return actor.id


async def _actor_names(repo: Repository) -> set[str]:
    async with repo._session() as session:
        return set((await session.exec(select(col(Actor.name)))).all())


async def _film(repo: Repository, number: str) -> tuple[list[str], list[str]]:
    """(名单, 关联行的演员展示名)."""
    async with repo._session() as session:
        meta = (await session.exec(select(Metadata).where(col(Metadata.number) == number))).one()
        linked = await session.exec(
            select(col(Actor.name))
            .join(MetadataActor, col(MetadataActor.actor_id) == col(Actor.id))
            .where(col(MetadataActor.metadata_id) == meta.id)
            .order_by(col(MetadataActor.position))
        )
        return list(meta.actors or []), list(linked.all())


@pytest.mark.parametrize(
    ("credit", "expected"),
    [
        pytest.param("くるみ（未来）", "未来", id="括号里是其中一位的展示名"),
        pytest.param("くるみ（KURUMI-M）", "未来", id="括号里是其中一位的别名"),
        pytest.param("くるみ（別人）", "くるみ", id="括号写法谁都没有: 不猜, 新建"),
        pytest.param("くるみ", "くるみ", id="没有括号: 不猜, 新建"),
        pytest.param("くるみ（河音くるみ、未来）", "くるみ", id="括号写法对上两位: 仍歧义, 新建"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bracket_spellings_settle_a_shared_alias(repo: Repository, credit: str, expected: str) -> None:
    await _actor(repo, "未来", aliases=["くるみ", "KURUMI-M"])
    await _actor(repo, "河音くるみ", aliases=["くるみ"])
    await repo.upsert_metadata("SHKD-310", actors=[credit])
    actors, linked = await _film(repo, "SHKD-310")
    assert actors == [expected] and linked == [expected]


@pytest.mark.parametrize(
    ("credit", "same_name_aliases", "expected"),
    [
        pytest.param("くるみ（未来）", [], "未来", id="同名条目没有括号写法: 归同时有两个写法的那位"),
        pytest.param("くるみ（未来）", ["未来"], "くるみ", id="同名条目也有括号写法: 展示名优先"),
        pytest.param("くるみ（別人）", [], "くるみ", id="括号写法谁都没有: 展示名优先"),
        pytest.param("くるみ", [], "くるみ", id="没有括号: 展示名优先"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bracket_spellings_prefer_the_actor_holding_both(
    repo: Repository, credit: str, same_name_aliases: list[str], expected: str
) -> None:
    """同名的泛称条目 (只叫 くるみ) 已经存在时, 署名「くるみ（未来）」仍归同时有 くるみ 与 未来 两个写法的演员."""
    await _actor(repo, "くるみ", aliases=same_name_aliases)
    await _actor(repo, "未来", aliases=["くるみ"])
    await repo.upsert_metadata("SHKD-310", actors=[credit])
    actors, linked = await _film(repo, "SHKD-310")
    assert actors == [expected] and linked == [expected]


@pytest.mark.parametrize(
    ("generic", "other_holder", "credit", "expected"),
    [
        pytest.param(True, None, "くるみ（未来）", "未来", id="泛称条目与别名拥有者都没有括号写法: 归括号指向的那位"),
        pytest.param(True, "未来", "くるみ（未来）", "くるみ", id="括号写法指向两位: 仍按展示名"),
        pytest.param(False, None, "くるみ（未来）", "くるみ", id="名字只有这一条在用 (不是泛称): 展示名优先"),
        pytest.param(True, None, "くるみ", "くるみ", id="没有括号: 展示名优先"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bracket_spelling_settles_a_generic_name(
    repo: Repository, generic: bool, other_holder: str | None, credit: str, expected: str
) -> None:
    """SHKD-310 的形状: 「くるみ」是几位演员共用的泛称, 署名「くるみ（未来）」里的 未来 才说明是谁; 未来 自己没有 くるみ 这个别名."""
    await _actor(repo, "くるみ")
    await _actor(repo, "未来")
    if generic:
        await _actor(repo, "河音くるみ", aliases=["くるみ"])
    if other_holder is not None:
        await _actor(repo, "別の人", aliases=[other_holder])
    await repo.upsert_metadata("SHKD-310", actors=[credit])
    actors, linked = await _film(repo, "SHKD-310")
    assert actors == [expected] and linked == [expected]


@pytest.mark.asyncio(loop_scope="function")
async def test_bracket_spelling_settles_a_shared_alias_nobody_holds_together(repo: Repository) -> None:
    """没有叫「くるみ」的条目, 两位演员的别名都是 くるみ 却都没有 未来: 署名「くるみ（未来）」归 未来."""
    await _actor(repo, "未来")
    await _actor(repo, "河音くるみ", aliases=["くるみ"])
    await _actor(repo, "桜井くるみ", aliases=["くるみ"])
    await repo.upsert_metadata("SHKD-310", actors=["くるみ（未来）"])
    assert await _film(repo, "SHKD-310") == (["未来"], ["未来"])


async def _aliases(repo: Repository, name: str) -> set[str]:
    async with repo._session() as session:
        actor = (await session.exec(select(Actor).where(col(Actor.name) == name))).one()
        return set((await session.exec(select(col(ActorAlias.name)).where(col(ActorAlias.actor_id) == actor.id))).all())


@pytest.mark.parametrize(
    ("sharers", "own_alias", "credit", "expected"),
    [
        pytest.param(2, True, "くるみ（未来）", "未来", id="泛称实体自己也挂着括号写法: 仍归展示名是它的那一位"),
        pytest.param(2, False, "くるみ（未来）", "未来", id="泛称实体没有括号写法"),
        pytest.param(1, True, "くるみ（未来）", "くるみ", id="只有一位别人共用: 不算泛称, 实体自己有括号写法就归它"),
        pytest.param(2, True, "くるみ（ゆう）", "くるみ", id="括号写法不是谁的展示名: 不动"),
        pytest.param(2, True, "くるみ", "くるみ", id="没有括号: 不动"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_generic_name_follows_the_actor_named_in_brackets(
    repo: Repository, sharers: int, own_alias: bool, credit: str, expected: str
) -> None:
    """以前的署名「くるみ（未来）」把 未来 并成了泛称实体「くるみ」的别名, 实体自己就像同时有两个写法; 泛称 (至少两位别的演员当别名用)
    说明不了是谁, 括号写法恰是另一位演员的展示名时归她, 括号外的名字一并进她的别名."""
    await _actor(repo, "くるみ", aliases=["未来", "ゆう"] if own_alias else ["ゆう"])
    await _actor(repo, "未来")
    for index in range(sharers):
        await _actor(repo, f"くるみ{index}号", aliases=["くるみ"])
    await repo.upsert_metadata("SHKD-310", actors=[credit])
    assert await _film(repo, "SHKD-310") == ([expected], [expected])
    if expected == "未来":
        assert "くるみ" in await _aliases(repo, "未来")


@pytest.mark.parametrize(
    ("generic_entity", "sharers", "others", "expected"),
    [
        pytest.param(True, 2, {"javbus": {"actors": ["紗々原ゆり"]}}, "紗々原ゆり", id="别的站写了全名: 归她"),
        pytest.param(
            False, 2, {"javbus": {"actors": ["紗々原ゆり"]}}, "紗々原ゆり", id="库里没有泛称实体: 也归她, 不新建"
        ),
        pytest.param(True, 2, {"javbus": {"actors": ["SARAYURI"]}}, "紗々原ゆり", id="别的站写的是她的别名"),
        pytest.param(True, 2, {"local_nfo": {"actors": ["紗々原ゆり"]}}, "ゆり", id="只有旧 NFO 写了全名: 不算"),
        pytest.param(
            True, 2, {"javbus": {"actors": ["紗々原ゆり"], "_stale": {"reason": "x"}}}, "ゆり", id="过期快照不算"
        ),
        pytest.param(
            True,
            0,
            {"javbus": {"actors": ["紗々原ゆり"]}},
            "紗々原ゆり",
            id="写法是一条的展示名、另一位当别名: 别的站写了另一位, 归她",
        ),
        pytest.param(
            False, 0, {"javbus": {"actors": ["誰か"]}}, "紗々原ゆり", id="只有她一位当别名: 别名唯一命中, 照旧归她"
        ),
        pytest.param(
            True,
            2,
            {"javbus": {"actors": ["紗々原ゆり", "桜木ゆり0号"]}},
            "ゆり",
            id="别的站名单里两位都把它当别名: 不猜",
        ),
        pytest.param(True, 2, {"javbus": {"actors": ["誰か"]}}, "ゆり", id="别的站的名字谁都不把它当别名: 不动"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_generic_credit_follows_the_full_name_from_other_sites(
    repo: Repository, generic_entity: bool, sharers: int, others: dict[str, dict[str, object]], expected: str
) -> None:
    """SGA 一类: 官方站只写名「ゆり」, 别的站同一部片写全名「紗々原ゆり」(她的别名里有 ゆり); ゆり 是几位演员共用的写法, 按全名认人."""
    if generic_entity:
        await _actor(repo, "ゆり")
    await _actor(repo, "紗々原ゆり", aliases=["ゆり", "SARAYURI"])
    for index in range(sharers):
        await _actor(repo, f"桜木ゆり{index}号", aliases=["ゆり"])
    await repo.upsert_metadata("SGA-073", actors=["ゆり"], raw={"prestige": {"actors": ["ゆり"]}, **others})
    assert await _film(repo, "SGA-073") == ([expected], [expected])


@pytest.mark.parametrize(
    ("others", "expected"),
    [
        pytest.param({"dmm": ["Alice（鈴木ありす）"]}, "鈴木ありす", id="别的站给同一个写法加了括号: 归括号里的人"),
        pytest.param(
            {"dmm": ["Alice（鈴木ありす）"], "javbus": ["Arisu（鈴木ありす）"], "waap": ["鈴木ありす"]},
            "鈴木ありす",
            id="几个站都指向同一人, 括号外的写法另有人当别名: 仍归括号里的人",
        ),
        pytest.param({"javbus": ["Arisu（鈴木ありす）"]}, "Alice", id="一个署名里两个写法指向不同的人: 不算佐证"),
        pytest.param({"dmm": ["Alice（鈴木ありす）", "Alice（月乃ルナ）"]}, "Alice", id="括号指向两个人: 不猜"),
        pytest.param({"dmm": ["Alice（仮）"]}, "Alice", id="括号里是注记: 不算写法"),
        pytest.param({"local_nfo": ["Alice（鈴木ありす）"]}, "Alice", id="只有旧 NFO 写了括号: 不算"),
        pytest.param({"javbus": ["Arisu"]}, "月乃ルナ", id="只有另一位的别名: 照旧归她"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bracketed_credit_from_other_sites_settles_a_shared_name(
    repo: Repository, others: dict[str, list[str]], expected: str
) -> None:
    """名单只写共用的写法「Alice」(重复建档的展示名, 另有两位当别名); 别的站的署名带括号时, 括号内外是同一个人."""
    await _actor(repo, "Alice", aliases=["鈴木ありす"])
    await _actor(repo, "鈴木ありす", aliases=["Alice"])
    await _actor(repo, "月乃ルナ", aliases=["Alice", "Arisu"])
    raw: dict[str, dict[str, object]] = {"waap": {"actors": ["Alice"]}}
    raw |= {site: {"actors": [*names]} for site, names in others.items()}
    await repo.upsert_metadata("QBD-011", actors=["Alice"], raw=raw)
    assert await _film(repo, "QBD-011") == ([expected], [expected])


@pytest.mark.asyncio(loop_scope="function")
async def test_shared_credit_ignores_a_witness_already_credited_in_the_film(repo: Repository) -> None:
    """名单里另有她的署名 (展示名): 别的站写的她的别名不能再把共用的写法也拉到她身上, 两个人照旧是两个人."""
    await _actor(repo, "ゆり")
    await _actor(repo, "紗々原ゆり", aliases=["ゆり", "SARAYURI"])
    cast = ["ゆり", "紗々原ゆり"]
    await repo.upsert_metadata(
        "SGA-074", actors=cast, raw={"prestige": {"actors": cast}, "javbus": {"actors": ["SARAYURI"]}}
    )
    assert await _film(repo, "SGA-074") == (cast, cast)


@pytest.mark.asyncio(loop_scope="function")
async def test_shared_credit_witness_that_the_display_entity_also_holds_does_not_settle(repo: Repository) -> None:
    """STSK-143 的形状: 「菜月れな」是一位演员的展示名、另一位的别名; 别的站写的「香月みお」两位都有, 说明不了是谁 —— 照旧归展示名那一位."""
    await _actor(repo, "菜月れな", aliases=["香月みお"])
    await _actor(repo, "栗畑なずな", aliases=["香月みお", "菜月れな"])
    await repo.upsert_metadata(
        "STSK-143", actors=["菜月れな"], raw={"avbase": {"actors": ["菜月れな"]}, "javdb": {"actors": ["香月みお"]}}
    )
    assert await _film(repo, "STSK-143") == (["菜月れな"], ["菜月れな"])


@pytest.mark.parametrize(
    ("other", "aliases", "credit", "witness"),
    [
        pytest.param("ＡＳＵＫＡ", ["ASUKA"], "ASUKA", "ＡＳＵＫＡ", id="别的站只是全角写法: 说的还是这个写法"),
        pytest.param("竹内紗里奈", ["Risa", "RISA"], "RISA", "Risa", id="别的站只是大小写不同"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_shared_credit_witness_with_the_same_key_does_not_settle(
    repo: Repository, other: str, aliases: list[str], credit: str, witness: str
) -> None:
    """PGD-619 / CLUB-508 的形状: 写法是一位演员的展示名, 另有几位当别名; 别的站写的只是同一个写法的全角 / 大小写变体 (恰是其中一位共用者
    的展示名或别名), 不能拿来认成别人."""
    await _actor(repo, credit)
    await _actor(repo, other, aliases=aliases)
    await _actor(repo, "別人乙", aliases=[credit])
    await repo.upsert_metadata(
        "PGD-619", actors=[credit], raw={"dmm": {"actors": [credit]}, "official": {"actors": [witness]}}
    )
    assert await _film(repo, "PGD-619") == ([credit], [credit])


@pytest.mark.parametrize(
    ("credit", "expected", "note_alias"),
    [
        pytest.param("るり（仮）", "紺野るり", False, id="括号里是「仮」: 不当写法, 照样按别的站的全名认人"),
        pytest.param("るり（20歳）", "紺野るり", False, id="括号里是年龄: 同上"),
        pytest.param("るり（瑠璃）", "るり", True, id="括号里是另一个写法: 照旧按括号写法定人 (谁都没有就新建)"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bracket_note_is_not_a_spelling(repo: Repository, credit: str, expected: str, note_alias: bool) -> None:
    """MGOLD-020 的形状: 官网写「るり（仮）」, るり 是几位演员共用的写法, DMM 同一部片写全名 紺野るり."""
    await _actor(repo, "るり")
    await _actor(repo, "紺野るり", aliases=["るり"])
    for index in range(2):
        await _actor(repo, f"桜木るり{index}号", aliases=["るり"])
    await repo.upsert_metadata(
        "MGOLD-020", actors=[credit], raw={"faleno": {"actors": [credit]}, "dmm": {"actors": ["紺野るり"]}}
    )
    assert await _film(repo, "MGOLD-020") == ([expected], [expected])
    bracket = credit.split("（")[1].rstrip("）")
    assert (bracket in await _aliases(repo, expected)) is note_alias


@pytest.mark.parametrize(
    ("existing", "credit", "expected"),
    [
        pytest.param("ASUKA", "ＡＳＵＫＡ", "ASUKA", id="全角写法归到半角的那一位"),
        pytest.param("ＡＳＵＫＡ", "ASUKA", "ＡＳＵＫＡ", id="反过来也一样"),
        pytest.param("AIKA", "Aika", "Aika", id="大小写不同: 不认, 新建"),
        pytest.param("ＡＩＫＡ", "Aika", "Aika", id="全角加大小写不同: 不认, 新建"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_latin_name_matches_across_widths_only(
    repo: Repository, existing: str, credit: str, expected: str
) -> None:
    await _actor(repo, existing)
    await repo.upsert_metadata("ABC-001", actors=[credit])
    assert await _film(repo, "ABC-001") == ([expected], [expected])


@pytest.mark.asyncio(loop_scope="function")
async def test_latin_width_twins_that_are_ambiguous_are_not_guessed(repo: Repository) -> None:
    """两位演员都只差全角半角 (一位展示名、一位别名): 不猜, 新建; 小写的不算 (大小写照算)."""
    await _actor(repo, "ASUKA")
    await _actor(repo, "飛鳥", aliases=["ASUKA"])
    await _actor(repo, "明日香", aliases=["ａｓｕｋａ"])
    await repo.upsert_metadata("ABC-001", actors=["ＡＳＵＫＡ"])
    assert await _film(repo, "ABC-001") == (["ＡＳＵＫＡ"], ["ＡＳＵＫＡ"])


async def _merge(repo: Repository, names: list[str], canonical: str) -> int:
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR, names=names, suggested_canonical=canonical, reason="r", source=FacetDedupSource.SITE_ID
    )
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, names, canonical, review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None
    return merged.review.id


@pytest.mark.asyncio(loop_scope="function")
async def test_merged_spelling_stays_with_the_merge_target_on_rescrape(repo: Repository) -> None:
    """合并 ERIKA -> モカ 后重刮, 来源仍写 ERIKA (而 ERIKA 也是 水野美香 的别名): 这部片仍挂 モカ, 不再新建 ERIKA;
    合并没改写过的新片照常解析 (共用别名歧义, 新建); 撤销合并后不再起作用."""
    await _actor(repo, "ERIKA")
    await _actor(repo, "モカ")
    await _actor(repo, "水野美香", aliases=["ERIKA"])
    await repo.upsert_metadata("SHKD-353", actors=["ERIKA"])
    review_id = await _merge(repo, ["ERIKA", "モカ"], "モカ")
    assert "ERIKA" not in await _actor_names(repo)

    await repo.upsert_metadata("SHKD-353", actors=["ERIKA"])  # 重刮: 来源原写法
    assert await _film(repo, "SHKD-353") == (["モカ"], ["モカ"])
    assert "ERIKA" not in await _actor_names(repo)

    await repo.upsert_metadata("NEW-001", actors=["ERIKA"])  # 合并没改写过的片: 别名歧义, 照常新建
    assert await _film(repo, "NEW-001") == (["ERIKA"], ["ERIKA"])

    await repo.undo_facet_group(review_id)
    await repo.upsert_metadata("SHKD-353", actors=["ERIKA"])
    assert await _film(repo, "SHKD-353") == (["ERIKA"], ["ERIKA"])


async def _merged_names(repo: Repository, number: str) -> dict[str, str]:
    async with repo._session() as session:
        meta_id = (await session.exec(select(col(Metadata.id)).where(col(Metadata.number) == number))).one()
        return await merged_actor_names(session, meta_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_reversed_merge_does_not_come_back_when_the_old_name_exists_again(repo: Repository) -> None:
    """甲 并进 乙, 后来 乙 又并回 甲: 只留最后的方向. 以后又有了叫 乙 的演员 (拆分建出来的), 署名 甲 的片仍归 甲."""
    await _actor(repo, "甲")
    await _actor(repo, "乙")
    await repo.upsert_metadata("ABC-001", actors=["甲"])
    await _merge(repo, ["甲", "乙"], "乙")
    await _actor(repo, "甲")
    await _merge(repo, ["乙", "甲"], "甲")
    assert await _merged_names(repo, "ABC-001") == {"乙": "甲"}

    await _actor(repo, "乙")
    await repo.upsert_metadata("ABC-001", actors=["甲"])
    assert await _film(repo, "ABC-001") == (["甲"], ["甲"])


@pytest.mark.parametrize("in_film", [True, False], ids=["第二次合并也改写了这部片", "第二次合并没有改写这部片"])
@pytest.mark.asyncio(loop_scope="function")
async def test_merge_chain_leads_to_the_last_actor(repo: Repository, in_film: bool) -> None:
    """甲 并进 乙, 乙 再并进 丙: 甲 归 丙. 第二次没改写这部片 (那时名单里已不是 乙) 也一样."""
    for name in ("甲", "乙", "丙"):
        await _actor(repo, name)
    await repo.upsert_metadata("ABC-001", actors=["甲"])
    await _merge(repo, ["甲", "乙"], "乙")
    if not in_film:
        await repo.upsert_metadata("ABC-001", actors=["丁"])
    second = await _merge(repo, ["乙", "丙"], "丙")
    expected = {"甲": "丙", "乙": "丙"} if in_film else {"甲": "丙"}
    assert await _merged_names(repo, "ABC-001") == expected
    await repo.undo_facet_group(second)
    assert await _merged_names(repo, "ABC-001") == {"甲": "乙"}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        pytest.param(
            [MetadataFacetChange(metadata_id=1, before=["甲", "丙"], after=["乙", "丙"])],
            {"甲": "乙"},
            id="这部片被并掉的写法",
        ),
        pytest.param([MetadataFacetChange(metadata_id=2, before=["甲"], after=["乙"])], {}, id="别的片不算"),
        pytest.param(
            [MetadataFacetChange(metadata_id=1, before=["丙"], after=["丙"])], {}, id="这部片没有被并掉的写法"
        ),
        pytest.param([], {}, id="没有改写记录"),
    ],
)
def test_merged_names_of_reads_only_this_film(changes: list[MetadataFacetChange], expected: dict[str, str]) -> None:
    record = MergeRecord(canonical="乙", sources=["甲"], changes=changes)
    assert merged_names_of(record, 1) == expected


@pytest.mark.parametrize(
    ("release", "listed", "expected"),
    [
        pytest.param("2010-01-01", False, "桃々", id="比她所有页面早得多, 页面也不列: 不归她"),
        pytest.param("2010-01-01", True, "山田桃香", id="她的页面列着这部片"),
        pytest.param("2021-06-01", False, "山田桃香", id="在她页面的年代里"),
        pytest.param(None, False, "山田桃香", id="没有发行日, 比不出来"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_weak_alias_credit_needs_support_from_her_pages(
    repo: Repository, release: str | None, listed: bool, expected: str
) -> None:
    actor_id = await _actor(repo, "山田桃香", aliases=["桃々"])
    async with repo._write_session() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        numbers = ["WEAK-001"] if listed else ["ZZZ-001"]
        actor.raw = {"sougouwiki": {"name": "山田桃香", "film_numbers": numbers, "films_oldest": "2021-01-01"}}
        session.add(actor)
        await session.commit()
    raw: dict[str, dict[str, object]] = {"dmm": {"actors": [{"name": "桃々"}]}}
    preview = await repo.preview_facet_names("WEAK-001", None, {"actors": ["桃々"], "release": release}, raw=raw)
    assert preview["actors"] == [expected]
    await repo.upsert_metadata(number="WEAK-001", actors=["桃々"], raw=raw, release=release)
    assert await _film(repo, "WEAK-001") == ([expected], [expected])


@pytest.mark.parametrize(
    ("display", "alias", "credit", "sites", "locked", "expected"),
    [
        pytest.param("ＡＩＫＡ", None, "AIKA", [], False, "ＡＩＫＡ", id="署名与展示名只差全半角"),
        pytest.param("山田桃香", "桃々", "桃々", [], True, "山田桃香", id="用户锁了别名"),
        pytest.param("山田桃香", "桃々", "桃々", ["桃々（佐藤うみ）"], False, "桃々", id="别的站写明是另一位"),
        pytest.param("山田桃香", "桃々", "桃々", ["桃々（山田桃香）"], False, "山田桃香", id="别的站写明就是她"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_weak_alias_rule_only_splits_real_aliases(
    repo: Repository, display: str, alias: str | None, credit: str, sites: list[str], locked: bool, expected: str
) -> None:
    """(审查第 3 轮) 影片比她所有页面早得多、页面也不列时, 哪些署名拆、哪些不拆."""
    actor_id = await _actor(repo, display, aliases=[alias] if alias else [])
    async with repo._write_session() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        actor.raw = {"sougouwiki": {"name": display, "film_numbers": ["ZZZ-001"], "films_oldest": "2021-01-01"}}
        actor.locked_fields = ["aliases"] if locked else []
        session.add(actor)
        await session.commit()
    raw: dict[str, dict[str, object]] = {"dmm": {"actors": [{"name": credit}]}}
    raw |= {"javdb": {"actors": [{"name": n} for n in sites]}} if sites else {}
    preview = await repo.preview_facet_names("WEAK-001", None, {"actors": [credit], "release": "2010-01-01"}, raw=raw)
    assert preview["actors"] == [expected]
    await repo.upsert_metadata(number="WEAK-001", actors=[credit], raw=raw, release="2010-01-01")
    assert await _film(repo, "WEAK-001") == ([expected], [expected])
