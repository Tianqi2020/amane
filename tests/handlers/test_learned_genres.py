"""学到的 JavLibrary 隐藏类别 (Q102) 与判定命中来源计数 (Q104)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

from amane.aggregate import AggregatedMetadata
from amane.config import HotSettings
from amane.db.models import Metadata, MetadataTag, Tag
from amane.db.repo_types import GenreReviewDraft
from amane.enums import GenreMappingAction, GenreMappingOrigin, Language, MetadataField
from amane.handlers import GenreCanonicalizeHandler, GenreCanonicalizePayload
from amane.handlers.genre_canon import GenreCanonService
from amane.handlers.scrape import ScrapeHandler
from amane.llm.genre_judge import GenreVerdict, JudgeItem
from amane.parsing.genre_canon import GenreKind, Outcome, genre_key, learned_kind, load_genres
from tests.helpers import alembic_config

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
    rows = await repo.list_genre_mappings()  # 没进待审: 只有一条规则写的 map 行
    assert [(r.action, r.origin, r.code) for r in rows] == [(GenreMappingAction.MAP, GenreMappingOrigin.RULE, "zzqq")]
    assert not await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])

    # 第二部片没有 genre_codes: 靠库里学到的类别直接认出, 仍不进待审、不送大模型.
    service = _service(repo)
    second = await service.canonicalize(["测试隐藏类别"], "T-002")
    assert second.tags == ["测试隐藏类别"]
    decision = await service.decision("测试隐藏类别")
    assert decision.code == "zzqq"
    assert not await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])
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


async def test_learned_kind_content_unless_same_as_builtin_attr() -> None:
    builtin_attr = next(g for g in load_genres() if g.kind is GenreKind.ATTR)
    assert learned_kind(builtin_attr.zh_cn_name) is GenreKind.ATTR
    for name in ("AI女友", "3D动画", "VR作品", "巨乳"):
        assert learned_kind(name) is GenreKind.CONTENT


async def test_vr_spellings_are_never_learned_or_dropped(repo: Repository) -> None:
    await _seed_film(repo, "V-001", ["VR作品", "ＶＲ専用"])
    before = await repo.get_metadata_by_number("V-001")
    assert before is not None and before.vr
    service = _service(repo)
    out = await service.canonicalize(
        ["VR作品", "ＶＲ専用", "AI女友", "3D动画"],
        "V-001",
        [("zzv1", "VR作品"), ("zzv2", "ＶＲ専用"), ("zzai", "AI女友"), ("zz3d", "3D动画")],
    )
    assert out.tags == ["VR作品", "ＶＲ専用", "AI女友", "3D动画"]
    kinds = {r.code: r.kind for r in await repo.list_learned_genres()}
    assert kinds == {"zzai": "content", "zz3d": "content"}
    # 即便已登记成学到的类别, 判定时 VR 写法仍原样保留.
    await repo.add_learned_genres([("zzv1", "VR作品", "content")], "V-001")
    again = _service(repo)
    assert (await again.decision("VR作品")).outcome is Outcome.PLAIN
    result = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert result.success
    after = await repo.get_metadata_by_number("V-001")
    assert after is not None and after.vr and after.tags == ["VR作品", "ＶＲ専用"]


async def test_already_decided_name_is_alias_only_not_registered(repo: Repository) -> None:
    service = _service(repo)
    await service.canonicalize(["巨乳"], "T-020", [("zzbb", "巨乳")])
    assert await repo.list_learned_genres() == []


async def test_review_rows_do_not_block_learned_genre(repo: Repository) -> None:
    """已有的待审行 (规则占位与大模型待审) 不挡学到的类别: 判成该类别, 不送大模型, 待审行不再列."""
    await repo.add_genre_reviews([GenreReviewDraft("测试隐藏类别", "测试隐藏类别", None, "")])
    await repo.set_genre_mapping("另一个隐藏", GenreMappingAction.REVIEW, GenreMappingOrigin.LLM, confidence=0.3)
    await _seed_film(
        repo,
        "T-030",
        ["测试隐藏类别", "另一个隐藏"],
        {"javlibrary": {"genre_codes": [list(HIDDEN), ["zzq2", "另一个隐藏"]]}},
    )
    judge = _Judge()
    result = await _handler(repo, judge=judge).handle(GenreCanonicalizePayload(use_llm=True))
    assert result.result is not None
    assert result.result.hit_learned == 2 and result.result.pending == 0
    assert judge.calls == 0
    reviews = {r.source_name for r in await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])}
    assert not reviews & {"测试隐藏类别", "另一个隐藏"}
    # 没有走 learn 的路径 (例如审核页) 靠 decide 兜底: 待审行不挡 by_name 里的学到类别.
    await repo.set_genre_mapping("测试隐藏类别", GenreMappingAction.REVIEW, GenreMappingOrigin.RULE, confidence=0.0)
    probe = _service(repo, record=False)
    assert (await probe.decision("测试隐藏类别")).outcome is Outcome.MAPPED


class _Judge:
    def __init__(self, rounds: list[list[GenreVerdict] | None] | None = None) -> None:
        self.calls = 0
        self.rounds = list(rounds or [])

    async def judge(self, items: Sequence[JudgeItem], *, with_evidence: bool) -> list[GenreVerdict] | None:
        self.calls += 1
        return self.rounds.pop(0) if self.rounds else None

    async def aclose(self) -> None:
        return None


async def test_non_chinese_targets_fall_back_to_original_with_translation(repo: Repository) -> None:
    await repo.add_learned_genres([("zzqq", "测试隐藏类别", "content")], "T-1")
    for language in (Language.JP, Language.EN):
        service = GenreCanonService(repo, language, [], record_unknown=False)
        decision = await service.decision("测试隐藏类别")
        assert decision.code == "zzqq" and decision.translate and decision.name == "测试隐藏类别"
        out = await service.canonicalize(["测试隐藏类别"])
        assert out.tags == ["测试隐藏类别"]  # 没有翻译器: 留原标签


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


def _handler(repo: Repository, *, judge: _Judge | None = None) -> GenreCanonicalizeHandler:
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}
    return GenreCanonicalizeHandler(repo, hot, translator=None, judge=judge)


async def test_handler_learns_from_raw_and_reports_hit_counts(repo: Repository) -> None:
    await _seed_film(repo, "T-001", ["测试隐藏类别", "巨乳"], {"javlibrary": {"genre_codes": [list(HIDDEN)]}})
    await _seed_film(repo, "T-002", ["没人认识的写法"])  # 老数据: 无 genre_codes
    result = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert result.success and result.result is not None
    r = result.result
    assert [row.code for row in await repo.list_learned_genres()] == ["zzqq"]
    assert r.hit_learned == 1
    assert (r.hit_table, r.hit_seed, r.hit_manual, r.hit_llm, r.plain) == (0, 1, 0, 0, 0)  # 巨乳
    parts = (r.hit_table, r.hit_seed, r.hit_manual, r.hit_llm, r.hit_learned, r.new_llm, r.pending, r.plain)
    assert sum(p or 0 for p in parts) == 3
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


async def test_hit_counts_sum_to_total_with_new_llm(repo: Repository) -> None:
    await _seed_film(
        repo,
        "T-040",
        ["测试隐藏类别", "巨乳", "VR作品", "模型会判的写法", "没人认识的写法"],
        {"javlibrary": {"genre_codes": [list(HIDDEN)]}},
    )
    code = next(g.code for g in load_genres() if g.kind is GenreKind.CONTENT)
    verdict = GenreVerdict(tag="模型会判的写法", action=GenreMappingAction.MAP, code=code, confidence=0.95, reason="t")
    judge = _Judge([[verdict], None])
    result = (await _handler(repo, judge=judge).handle(GenreCanonicalizePayload(use_llm=True))).result
    assert result is not None
    parts = (
        result.hit_table,
        result.hit_seed,
        result.hit_manual,
        result.hit_llm,
        result.hit_learned,
        result.new_llm,
        result.pending,
        result.plain,
    )
    assert parts == (0, 1, 0, 0, 1, 1, 1, 1)
    assert sum(p or 0 for p in parts) == 5
    assert result.miss_rate == pytest.approx(2 / 5)


async def test_scrape_path_end_to_end_uses_raw_genre_codes(repo: Repository) -> None:
    handler = object.__new__(ScrapeHandler)
    handler._repo = repo
    metadata = AggregatedMetadata(number="T-050")
    metadata.tags = ["测试隐藏类别"]
    raw = {"javlibrary": {"genre_codes": [list(HIDDEN), ["bad code", "x"], "junk"]}}
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}
    failed = await handler._canonicalize_tags(metadata, hot, None, True, raw)
    assert failed is False and metadata.tags == ["测试隐藏类别"]
    assert [r.code for r in await repo.list_learned_genres()] == ["zzqq"]
    assert not await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])


async def test_tags_scoped_task_path_reads_genre_codes(repo: Repository) -> None:
    await _seed_film(repo, "T-060", ["测试隐藏类别"], {"javlibrary": {"genre_codes": [list(HIDDEN)]}})
    films = await repo.list_tag_films_by_keys({genre_key("测试隐藏类别")})
    assert [f.genre_codes for f in films] == [[HIDDEN]]
    result = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False, tags=["测试隐藏类别"]))
    assert result.result is not None and result.result.hit_learned == 1
    assert [r.code for r in await repo.list_learned_genres()] == ["zzqq"]


async def test_save_failure_only_warns_and_still_decides(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: object, **_k: object) -> int:
        raise RuntimeError("db locked")

    monkeypatch.setattr(repo, "add_learned_genres", boom)
    service = _service(repo)
    out = await service.canonicalize(["测试隐藏类别"], "T-070", [HIDDEN])
    assert out.tags == ["测试隐藏类别"] and not out.failed
    assert (await service.decision("测试隐藏类别")).code == "zzqq"
    assert await repo.list_learned_genres() == []


async def test_alias_of_builtin_code_gets_rule_mapping_row(repo: Repository) -> None:
    genre = next(g for g in load_genres() if g.kind is GenreKind.CONTENT)
    await _service(repo).canonicalize(["作品页另一种写法"], "T-080", [(genre.code, "作品页另一种写法")])
    row = (await repo.get_genre_mappings([genre_key("作品页另一种写法")]))[genre_key("作品页另一种写法")]
    assert (row.action, row.origin, row.code) == (GenreMappingAction.MAP, GenreMappingOrigin.RULE, genre.code)
    # 第二个服务 (没有 genre_codes) 与第一次结果一致.
    again = _service(repo)
    assert (await again.decision("作品页另一种写法")).code == genre.code


def test_learned_genres_migration_up_and_down(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, "88252ef6b046")
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.connect() as conn:
        assert "learned_genres" not in inspect(conn).get_table_names()
    command.upgrade(cfg, "d7a3e9b1c4f6")
    with engine.begin() as conn:
        columns = {c["name"] for c in inspect(conn).get_columns("learned_genres")}
        assert columns == {"code", "name", "kind", "source", "first_number", "created_at"}
        conn.execute(text("INSERT INTO learned_genres (code, name, created_at) VALUES ('a', 'b', CURRENT_TIMESTAMP)"))
        assert conn.execute(text("SELECT kind, source, first_number FROM learned_genres")).one() == (
            "content",
            "javlibrary",
            "",
        )
    command.downgrade(cfg, "88252ef6b046")
    with engine.connect() as conn:
        assert "learned_genres" not in inspect(conn).get_table_names()


class _FakeTranslator:
    """把「测试隐藏类别」译成日文; 记调用次数."""

    def __init__(self) -> None:
        self.calls = 0

    async def translate(self, text: str, target: Language, field: object = None, *, use_cache: bool = True) -> str:
        self.calls += 1
        return {"测试隐藏类别": "テスト隠しカテゴリ"}.get(text, text)

    async def aclose(self) -> None:
        return None


async def test_japanese_target_translated_learned_genre_does_not_reach_review(repo: Repository) -> None:
    translator = _FakeTranslator()
    first = GenreCanonService(repo, Language.JP, [], translator=translator)  # type: ignore[arg-type]
    out = await first.canonicalize(["测试隐藏类别"], "T-090", [HIDDEN])
    assert out.tags == ["テスト隠しカテゴリ"] and not out.failed
    # 第二次收敛 (库里已是日文写法): 不进待审、不再翻译、不记翻译失败.
    second = GenreCanonService(repo, Language.JP, [], translator=translator)  # type: ignore[arg-type]
    calls = translator.calls
    again = await second.canonicalize(["テスト隠しカテゴリ"], "T-091")
    assert again.tags == ["テスト隠しカテゴリ"] and not again.failed
    assert translator.calls == calls and not second.failed
    assert second.pending_judge({"テスト隠しカテゴリ": 1}) == {}
    reviews = {r.source_name for r in await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])}
    assert "テスト隠しカテゴリ" not in reviews and "测试隐藏类别" not in reviews


async def test_learned_and_mapping_rows_are_one_transaction(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    original = type(repo)._write_learned_mapping

    async def boom(self: object, session: object, name: str, code: str) -> bool:
        raise RuntimeError("mapping write failed")

    monkeypatch.setattr(type(repo), "_write_learned_mapping", boom)
    with pytest.raises(RuntimeError):
        await repo.add_learned_genres([("zzqq", "测试隐藏类别", "content")], "T-1")
    monkeypatch.setattr(type(repo), "_write_learned_mapping", original)
    assert await repo.list_learned_genres() == []
    assert not await repo.get_genre_mappings([genre_key("测试隐藏类别")])


async def test_learned_mapping_rows_count_as_table_hits(repo: Repository) -> None:
    genre = next(g for g in load_genres() if g.kind is GenreKind.CONTENT)
    await _service(repo).canonicalize(["作品页另一种写法"], "T-095", [(genre.code, "作品页另一种写法")])
    service = _service(repo, record=False)
    await service.resolve(["作品页另一种写法"])
    assert service.hit_counts(["作品页另一种写法"])["table"] == 1
