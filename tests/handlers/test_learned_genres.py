"""学到的 JavLibrary 隐藏类别 (Q102) 与判定命中来源计数 (Q104)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import Metadata, MetadataTag, Tag
from amane.enums import GenreMappingAction, GenreMappingOrigin, Language, MetadataField
from amane.handlers import GenreCanonicalizeHandler, GenreCanonicalizePayload
from amane.handlers.genre_canon import GenreCanonService
from amane.parsing.genre_canon import GenreKind, genre_key, learned_kind, load_genres

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

HIDDEN = ("zzqq", "测试隐藏类别")


def _service(repo: Repository, *, record: bool = True) -> GenreCanonService:
    return GenreCanonService(repo, Language.ZH_CN, [], record_unknown=record)


async def test_learned_on_scrape_then_next_film_recognized_without_codes(repo: Repository) -> None:
    first = await _service(repo).canonicalize(["测试隐藏类别"], "T-001", [HIDDEN])
    assert first.tags == ["测试隐藏类别"]
    rows = await repo.list_learned_genres()
    assert [(r.code, r.name, r.kind, r.source, r.first_number) for r in rows] == [
        ("zzqq", "测试隐藏类别", "content", "javlibrary", "T-001")
    ]
    assert not await repo.list_genre_mappings()  # 没进待审

    # 第二部片没有 genre_codes: 靠库里学到的类别直接认出, 仍不进待审、不送大模型.
    service = _service(repo)
    second = await service.canonicalize(["测试隐藏类别"], "T-002")
    assert second.tags == ["测试隐藏类别"]
    decision = await service.decision("测试隐藏类别")
    assert decision.code == "zzqq"
    assert not await repo.list_genre_mappings()
    assert service.pending_judge({"测试隐藏类别": 1}) == {}


async def test_learn_is_idempotent_and_keeps_first_number(repo: Repository) -> None:
    for number in ("T-001", "T-002", "T-003"):
        await _service(repo).canonicalize(["测试隐藏类别"], number, [HIDDEN])
    rows = await repo.list_learned_genres()
    assert len(rows) == 1 and rows[0].first_number == "T-001"


async def test_unlearned_name_is_unknown_without_codes(repo: Repository) -> None:
    """老数据没有 genre_codes: 行为与以前一致, 未知名字进待审."""
    service = _service(repo)
    await service.canonicalize(["测试隐藏类别"], "T-009")
    assert await repo.list_learned_genres() == []
    assert len(await repo.list_genre_mappings()) == 1


async def test_code_already_in_table_is_not_learned(repo: Repository) -> None:
    genre = next(g for g in load_genres() if g.kind is GenreKind.CONTENT)
    service = _service(repo)
    out = await service.canonicalize(["作品页另一种写法"], "T-010", [(genre.code, "作品页另一种写法")])
    assert await repo.list_learned_genres() == []
    decision = await service.decision("作品页另一种写法")
    assert decision.code == genre.code
    assert out.tags == [(await service.canonicalizer()).display_name(genre.code)]


async def test_attr_like_names_are_learned_as_attr(repo: Repository) -> None:
    service = _service(repo)
    out = await service.canonicalize(["8K 超清", "测试隐藏类别"], "T-011", [("zzaa", "8K 超清"), HIDDEN])
    assert out.tags == ["测试隐藏类别"]
    kinds = {r.code: r.kind for r in await repo.list_learned_genres()}
    assert kinds == {"zzaa": "attr", "zzqq": "content"}
    assert learned_kind("AI生成作品") is GenreKind.ATTR
    assert learned_kind("Blu-ray") is GenreKind.ATTR
    assert learned_kind("R-18") is GenreKind.ATTR
    assert learned_kind("巨乳") is GenreKind.CONTENT


async def test_existing_manual_mapping_wins_over_learned(repo: Repository) -> None:
    code = next(g.code for g in load_genres() if g.kind is GenreKind.CONTENT)
    await repo.set_genre_mapping("测试隐藏类别", GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)
    service = _service(repo)
    await service.canonicalize(["测试隐藏类别"], "T-012", [HIDDEN])
    assert (await service.decision("测试隐藏类别")).code == code


async def test_traditional_display_name_converted(repo: Repository) -> None:
    await repo.add_learned_genres([("zzqq", "后宫内容", "content")], "T-1")
    service = GenreCanonService(repo, Language.ZH_TW, [], record_unknown=False)
    decision = await service.decision("后宫内容")
    assert decision.name == "後宮內容"


async def _seed_film(repo: Repository, number: str, tags: list[str], raw: dict[str, dict] | None = None) -> None:
    async with repo._write_session() as session:
        tags_by_name: dict[str, Tag] = {}
        meta = Metadata(number=number, tags=list(tags), raw=raw or {})
        session.add(meta)
        await session.flush()
        assert meta.id is not None
        for position, name in enumerate(tags):
            tag = tags_by_name.setdefault(name, Tag(name=name))
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=position))
        await session.commit()


def _handler(repo: Repository) -> GenreCanonicalizeHandler:
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}
    return GenreCanonicalizeHandler(repo, hot, translator=None, judge=None)


async def test_handler_learns_from_raw_and_reports_hit_counts(repo: Repository) -> None:
    await _seed_film(repo, "T-001", ["测试隐藏类别", "巨乳"], {"javlibrary": {"genre_codes": [list(HIDDEN)]}})
    await _seed_film(repo, "T-002", ["没人认识的写法"])  # 老数据: 无 genre_codes
    result = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert result.success and result.result is not None
    r = result.result
    assert [row.code for row in await repo.list_learned_genres()] == ["zzqq"]
    assert r.hit_learned == 1
    assert r.hit_table + r.hit_seed >= 1  # 巨乳
    assert r.pending == r.pending_review == 1
    assert r.new_llm == 0
    assert r.miss_rate == pytest.approx(1 / 3, abs=1e-3)
    assert genre_key("没人认识的写法") in {m.match_key for m in await repo.list_genre_mappings()}

    again = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert again.result is not None and again.result.hit_learned == 1
    assert len(await repo.list_learned_genres()) == 1


async def test_hit_counts_manual_and_llm_rows(repo: Repository) -> None:
    code = next(g.code for g in load_genres() if g.kind is GenreKind.CONTENT)
    await repo.set_genre_mapping("人工写法", GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)
    await repo.set_genre_mapping("模型写法", GenreMappingAction.MAP, GenreMappingOrigin.LLM, code=code, confidence=0.9)
    service = _service(repo, record=False)
    await service.resolve(["人工写法", "模型写法", "全新写法"])
    counts = service.hit_counts(["人工写法", "模型写法", "全新写法"])
    assert counts["manual"] == 1 and counts["llm"] == 1 and counts["pending"] == 1
