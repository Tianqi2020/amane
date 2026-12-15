"""写库期导演按比对键归一 (台账 Q210): 全半角、大小写、中点、空格不同的写法沿用库里已有的同键实体."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
import structlog
import structlog.testing
from sqlmodel import select

from amane.db.models import (
    Director,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    MetadataDirector,
)
from amane.db.repos.director_align import align_directors_to_existing, write_key

if TYPE_CHECKING:
    from amane.db.facet_rules import RulesBySource
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _seed(repo: Repository, names_with_films: dict[str, int]) -> None:
    """直接写实体与影片关联 (绕过写库期归一), 造出同键多实体的存量."""
    async with repo._write_session() as session:
        serial = 0
        for name, films in names_with_films.items():
            director = Director(name=name)
            session.add(director)
            await session.flush()
            for _ in range(films):
                serial += 1
                meta = Metadata.model_validate({"number": f"SEED-{serial}", "directors": [name]})
                session.add(meta)
                await session.flush()
                session.add(
                    MetadataDirector(metadata_id=cast(int, meta.id), director_id=cast(int, director.id), position=0)
                )
        await session.commit()


async def _names(repo: Repository) -> set[str]:
    async with repo._session() as session:
        return set((await session.exec(select(Director.name))).all())


@pytest.mark.parametrize(
    ("existing", "incoming", "stored"),
    [
        pytest.param({"タナカ・ベーコン": 1}, "タナカ·ベーコン", "タナカ・ベーコン", id="中点"),
        pytest.param({"雅 MIYABY": 1}, "雅MIYABY", "雅 MIYABY", id="空格"),
        pytest.param({"K.C.武田": 1}, "KC武田", "K.C.武田", id="句点"),
        pytest.param({"［Jo］Style监督": 1}, "[JO]STYLE监督", "［Jo］Style监督", id="全角括号与大小写"),
        pytest.param({"ｱｷﾅｶﾞ": 1}, "ｱｷﾅｶﾞ", "ｱｷﾅｶﾞ", id="同名原样"),
        pytest.param({}, "新人监督", "新人监督", id="没有同键实体"),
        pytest.param({"太郎 Foo": 1, "太郎Foo": 3}, "太郎-foo", "太郎Foo", id="多个同键取影片最多"),
        pytest.param({"太郎 Foo": 2, "太郎Foo": 2}, "太郎-foo", "太郎 Foo", id="打平取 id 最小"),
        pytest.param({"太郎FOO": 1, "太郎foo": 0}, "太郎foo", "太郎foo", id="已有同名优先于同键"),
        # 只有拉丁字母的名字写法差异可能是不同的人: 不归并
        pytest.param({"［Jo］Style": 1}, "[JO]STYLE", "[JO]STYLE", id="纯拉丁字母不并"),
        pytest.param({"Foo Bar": 1}, "foo-bar", "foo-bar", id="纯拉丁字母不并 2"),
        # 简繁不同写的可能是不同的人 (match_key 会转简体, 写入归并不转): 不并, 交给导演查重进待审
        pytest.param({"葉山": 1}, "叶山", "叶山", id="简繁不并 葉山"),
        pytest.param({"後藤": 1}, "后藤", "后藤", id="简繁不并 後藤"),
        pytest.param({"乾": 1}, "幹", "幹", id="简繁不并 乾幹"),
    ],
)
async def test_director_aligns_to_existing_entity(
    repo: Repository, existing: dict[str, int], incoming: str, stored: str
) -> None:
    await _seed(repo, existing)
    meta = await repo.upsert_metadata("KEY-1", directors=[incoming])
    assert meta.directors == [stored]
    assert await _names(repo) == set(existing) | {stored}


async def test_several_spellings_of_one_director_collapse(repo: Repository) -> None:
    await _seed(repo, {"雅 MIYABY": 2})
    meta = await repo.upsert_metadata("KEY-2", directors=["雅MIYABY", "雅-miyaby", "其他"])
    assert meta.directors == ["雅 MIYABY", "其他"]
    assert await _names(repo) == {"雅 MIYABY", "其他"}


async def test_write_key_does_not_convert_han_variants() -> None:
    assert write_key("葉山") != write_key("叶山")
    assert write_key("K.C.武田") == write_key("ｋｃ武田")


async def test_declined_group_is_not_merged(repo: Repository) -> None:
    await _seed(repo, {"雅 MIYABY": 1})
    async with repo._write_session() as session:
        session.add(
            FacetDedupReview(
                kind=FacetKind.DIRECTOR,
                names=["雅 MIYABY", "雅MIYABY"],
                source=FacetDedupSource.KEY,
                status=FacetDedupStatus.REJECTED,
            )
        )
        await session.commit()
    meta = await repo.upsert_metadata("KEY-3", directors=["雅MIYABY"])
    assert meta.directors == ["雅MIYABY"]


async def test_alias_rule_on_target_keeps_original_spelling(repo: Repository) -> None:
    """落点被分类规则改名: 不归过去 (保留原写法, 交给规则处理)."""
    await _seed(repo, {"雅 MIYABY": 1})
    rule = FacetRule(
        kind=FacetKind.DIRECTOR, source_name="雅 MIYABY", action=FacetRuleAction.ALIAS, target_name="别名监督"
    )
    async with repo._write_session() as session:
        meta = Metadata.model_validate({"number": "RULE-1", "directors": ["雅MIYABY"]})
        await align_directors_to_existing(session, meta, cast("RulesBySource", {"雅 MIYABY": rule}))
        assert meta.directors == ["雅MIYABY"]
        meta2 = Metadata.model_validate({"number": "RULE-2", "directors": ["雅MIYABY"]})
        await align_directors_to_existing(session, meta2, {})
        assert meta2.directors == ["雅 MIYABY"]


async def test_alignment_is_logged(repo: Repository) -> None:
    # capture_logs 不依赖全局 structlog 输出配置 (别的测试会改它, 用 capsys 在 xdist 下偶发抓不到).
    await _seed(repo, {"雅 MIYABY": 1})
    with structlog.testing.capture_logs() as logs:
        await repo.upsert_metadata("KEY-4", directors=["雅MIYABY"])
    assert any(e.get("event") == "director aligned to existing entity by name key" for e in logs)
