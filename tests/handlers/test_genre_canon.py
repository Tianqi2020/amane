"""GENRE_CANONICALIZE 与管线: 只改库不碰 NFO, 幂等, 预览不改库, 手动译名与待判、大模型判定."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.config import HotSettings
from amane.db.backup_retention import RetentionPolicy, apply_retention
from amane.db.models import FacetKind, GenreMapping, Metadata, MetadataTag, Tag, TagTranslation, TaskType
from amane.db.repo_types import MetadataFacetChange
from amane.enums import GenreMappingAction, GenreMappingOrigin, Language, MetadataField
from amane.handlers import GenreCanonicalizeHandler, GenreCanonicalizePayload
from amane.handlers.genre_canon import GenreCanonService
from amane.llm.genre_judge import GenreVerdict, JudgeItem
from amane.parsing.genre_canon import genre_key, load_genres
from amane.utils.name_key import match_key

if TYPE_CHECKING:
    from collections.abc import Sequence

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

FILMS = {
    "AAA-001": ["中文字幕", "高清", "寝取·被寝取·NTR", "3P・4P", "潮吹き", "单体作品", "50％OFFセール第7弾"],
    "AAA-002": ["4K", "多P", "潮吹", "强迫口交", "チアガール", "ハーレム", "帧率:60FPS", "独占配信", "DMM独家"],
    "AAA-003": ["羞辱", "辱め", "拉拉队", "寝取", "美臀", "爱美臀", "尻フェチ"],
    "AAA-004": ["完全没见过的写法", "VR専用", "巨乳"],
}


async def _seed(repo: Repository, films: dict[str, list[str]], publishers: dict[str, str] | None = None) -> None:
    async with repo._write_session() as session:
        tags: dict[str, Tag] = {}
        for number, names in films.items():
            meta = Metadata(number=number, tags=list(names), publisher=(publishers or {}).get(number))
            session.add(meta)
            await session.flush()
            assert meta.id is not None
            for position, name in enumerate(names):
                if name not in tags:
                    tags[name] = Tag(name=name)
                    session.add(tags[name])
                    await session.flush()
                tag_id = tags[name].id
                assert tag_id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag_id, position=position))
        await session.commit()


async def _tags_of(repo: Repository, number: str) -> list[str]:
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None
    return meta.tags


async def _entity_names(repo: Repository) -> set[str]:
    from amane.db.models import FacetKind

    return {e.name for e in await repo.list_facet_dedup_entities(FacetKind.TAG)}


class FakeJudge:
    def __init__(self, *rounds: list[GenreVerdict] | None) -> None:
        self.rounds = list(rounds)
        self.calls: list[tuple[list[JudgeItem], bool]] = []

    async def judge(self, items: Sequence[JudgeItem], *, with_evidence: bool) -> list[GenreVerdict] | None:
        self.calls.append((list(items), with_evidence))
        return self.rounds.pop(0) if self.rounds else None

    async def aclose(self) -> None:
        return None


def _handler(
    repo: Repository, *, judge: FakeJudge | None = None, language: Language = Language.ZH_CN
) -> GenreCanonicalizeHandler:
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.TAGS: language}
    return GenreCanonicalizeHandler(repo, hot, translator=None, judge=judge)


async def test_canonicalize_maps_drops_keeps_and_is_idempotent(repo: Repository) -> None:
    await _seed(repo, FILMS)
    code = next(g.code for g in load_genres() if g.ja == "尻フェチ")
    async with repo._write_session() as session:
        session.add(
            TagTranslation(
                source="尻フェチ",
                source_key=match_key("尻フェチ"),
                translated="臀控",
                target_lang=Language.ZH_CN,
                manual=True,
            )
        )
        await session.commit()
    assert code

    first = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))

    assert first.success and first.result is not None
    assert await _tags_of(repo, "AAA-001") == ["NTR", "多P", "潮吹"]
    assert await _tags_of(repo, "AAA-002") == ["多P", "潮吹", "强迫口交", "拉拉队", "后宫"]
    # 待判的 (辱め) 与未知的按原名保留; 羞辱 由用户定为凌辱 (Q131 D5); 类别表优先于手改译名: 三种写法都是「美臀」.
    assert await _tags_of(repo, "AAA-003") == ["凌辱", "辱め", "拉拉队", "NTR", "美臀"]
    assert await _tags_of(repo, "AAA-004") == ["完全没见过的写法", "VR専用", "巨乳"]
    names = await _entity_names(repo)
    assert not names & {"高清", "4K", "中文字幕", "帧率:60FPS", "独占配信", "DMM独家", "单体作品", "寝取", "臀控"}
    result = first.result
    assert result.films_changed == 3
    assert result.attr_dropped == 8
    assert result.mapped > 0 and result.kept > 0
    assert result.pending_review == 2  # 辱め、完全没见过的写法
    assert result.seeded == 365
    assert result.tags_after < result.tags_before
    mapping = (await repo.get_genre_mappings([genre_key("完全没见过的写法")]))[genre_key("完全没见过的写法")]
    assert mapping.action is GenreMappingAction.REVIEW and mapping.origin is GenreMappingOrigin.RULE

    second = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))

    assert second.result is not None
    assert (second.result.films_changed, second.result.mapped, second.result.attr_dropped, second.result.kept) == (
        0,
        0,
        0,
        0,
    )
    assert second.result.seeded == 0
    assert second.result.tags_before == second.result.tags_after == result.tags_after
    assert await _tags_of(repo, "AAA-003") == ["凌辱", "辱め", "拉拉队", "NTR", "美臀"]


@pytest.mark.parametrize(("requested", "setting"), [(True, True), (True, False), (False, True)])
async def test_canonicalize_syncs_nfo_only_for_user_tasks_with_the_setting_on(
    repo: Repository, requested: bool, setting: bool
) -> None:
    await _seed(repo, {"NFS-001": ["寝取り、寝取られ", "剧情"]})
    hot = HotSettings.model_validate({"facet_dedup": {"sync_nfo": setting}})
    handler = GenreCanonicalizeHandler(repo, hot, translator=None, judge=None)

    await handler.handle(GenreCanonicalizePayload(use_llm=False, sync_nfo=requested))

    tasks = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    if not (requested and setting):
        assert not tasks
        return
    [task] = tasks
    [rename] = task.payload["renames"]
    assert (rename["old"], [rename["new"]]) == ("寝取り、寝取られ", [(await _tags_of(repo, "NFS-001"))[0]])
    meta = await repo.get_metadata_by_number("NFS-001")
    assert meta is not None and task.payload["metadata_ids"] == [meta.id]


async def test_canonicalize_removes_maker_named_tags_from_nfo(repo: Repository) -> None:
    """与厂牌同名的标签不是按模板生成的, NFO 里也要删."""
    await repo.upsert_metadata("NFM-001", tags=["ながえSTYLE", "剧情"], studio="ながえSTYLE")
    hot = HotSettings.model_validate({"facet_dedup": {"sync_nfo": True}})
    handler = GenreCanonicalizeHandler(repo, hot, translator=None, judge=None)

    await handler.handle(GenreCanonicalizePayload(use_llm=False, sync_nfo=True))

    [task] = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    assert [(r["old"], r["new"]) for r in task.payload["renames"]] == [("ながえSTYLE", "")]


async def test_canonicalize_never_creates_nfo_sync_tasks_on_its_own(repo: Repository) -> None:
    await _seed(repo, FILMS)
    await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert not await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])


async def test_dry_run_reports_without_touching_the_library(repo: Repository) -> None:
    await _seed(repo, FILMS)
    before = {n: await _tags_of(repo, n) for n in FILMS}

    outcome = await _handler(repo).handle(GenreCanonicalizePayload(dry_run=True))

    assert outcome.result is not None
    assert (
        outcome.result.dry_run
        and outcome.result.films_changed == 3
        and outcome.result.tags_after < outcome.result.tags_before
    )
    assert {n: await _tags_of(repo, n) for n in FILMS} == before
    assert await repo.list_genre_mappings() == []


@pytest.mark.parametrize(
    ("language", "expected"),
    [(Language.ZH_TW, ["NTR", "多P"]), (Language.JP, ["寝取り、寝取られ", "3P、4P"])],
)
async def test_target_language_names(repo: Repository, language: Language, expected: list[str]) -> None:
    await _seed(repo, {"AAA-001": ["寝取", "3P・4P"]})
    await _handler(repo, language=language).handle(GenreCanonicalizePayload(use_llm=False))
    tags = await _tags_of(repo, "AAA-001")
    assert tags[0] == expected[0] if language is Language.ZH_TW else tags == expected


async def test_manual_mapping_takes_effect_for_the_given_tags_only(repo: Repository) -> None:
    await _seed(repo, FILMS)
    await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    code = next(g.code for g in load_genres() if g.ja == "凌辱")
    await repo.set_genre_mapping("羞辱", GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)
    await repo.set_genre_mapping("辱め", GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)
    # 自动写入不覆盖手动行.
    assert not await repo.set_genre_mapping("羞辱", GenreMappingAction.KEEP, GenreMappingOrigin.LLM)

    outcome = await _handler(repo).handle(GenreCanonicalizePayload(tags=["羞辱", "辱め"], use_llm=False))

    assert outcome.result is not None and outcome.result.films_changed == 1
    assert await _tags_of(repo, "AAA-003") == ["凌辱", "拉拉队", "NTR", "美臀"]
    assert await _tags_of(repo, "AAA-004") == ["完全没见过的写法", "VR専用", "巨乳"]


async def test_llm_round_one_and_two(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["甲写法", "乙写法", "丙写法", "巨乳"]})
    code = next(g.code for g in load_genres() if g.ja == "凌辱")
    judge = FakeJudge(
        [
            GenreVerdict(tag="甲写法", action=GenreMappingAction.MAP, code=code, confidence=0.9, reason="同义"),
            GenreVerdict(tag="乙写法", action=GenreMappingAction.KEEP, confidence=0.5, reason="拿不准"),
            GenreVerdict(tag="丙写法", action=GenreMappingAction.ATTR, confidence=0.6, reason="像属性"),
        ],
        [GenreVerdict(tag="乙写法", action=GenreMappingAction.KEEP, confidence=0.75, reason="证据足")],
    )

    outcome = await _handler(repo, judge=judge).handle(GenreCanonicalizePayload())

    assert outcome.result is not None
    assert outcome.result.llm_decided == 2 and outcome.result.pending_review == 1
    assert [with_evidence for _, with_evidence in judge.calls] == [False, True]
    # 大模型说「属性丢弃」的一律只进待审, 不再追问第二轮, 也不删标签.
    assert [item.name for item in judge.calls[1][0]] == ["乙写法"]
    assert await _tags_of(repo, "AAA-001") == ["凌辱", "乙写法", "丙写法", "巨乳"]
    rows = await repo.get_genre_mappings([genre_key(n) for n in ("甲写法", "乙写法", "丙写法")])
    assert rows[genre_key("甲写法")].origin is GenreMappingOrigin.LLM
    assert (
        rows[genre_key("丙写法")].action is GenreMappingAction.REVIEW and "属性丢弃" in rows[genre_key("丙写法")].reason
    )


async def test_llm_unavailable_leaves_unknown_tags_pending(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["甲写法"]})
    outcome = await _handler(repo, judge=FakeJudge(None)).handle(GenreCanonicalizePayload())
    assert outcome.result is not None and outcome.result.llm_decided == 0 and outcome.result.pending_review == 1
    assert await _tags_of(repo, "AAA-001") == ["甲写法"]


async def test_pipeline_for_one_film_translates_only_what_is_left(repo: Repository) -> None:
    class Translator:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def translate(
            self,
            text: str,
            target: Language,
            field: MetadataField,
            *,
            use_cache: bool = True,
            glossary: Sequence[str] = (),
        ) -> str:
            self.calls.append(text)
            return "译:秘密写法"

    translator = Translator()
    service = GenreCanonService(repo, Language.ZH_CN, [], translator=translator)

    outcome = await service.canonicalize(["高清", "寝取", "チアガール", "ひみつの写法"], "AAA-001")

    assert outcome.tags == ["NTR", "拉拉队", "译:秘密写法"]
    assert translator.calls == ["ひみつの写法"]
    assert not outcome.failed


async def test_name_override_changes_display_name(repo: Repository) -> None:
    code = next(g.code for g in load_genres() if g.ja == "寝取り、寝取られ")
    await repo.set_genre_name_override(code, "绿帽", None)
    service = GenreCanonService(repo, Language.ZH_CN, [], translator=None)
    assert (await service.canonicalize(["寝取"])).tags == ["绿帽"]
    await repo.set_genre_name_override(code, None, None)
    assert await repo.list_genre_name_overrides() == {}
    assert (await GenreCanonService(repo, Language.ZH_CN, []).canonicalize(["寝取"])).tags == ["NTR"]


async def test_seed_does_not_overwrite_existing_rows(repo: Repository) -> None:
    from amane.parsing.genre_canon import load_seed

    await repo.set_genre_mapping("羞辱", GenreMappingAction.KEEP, GenreMappingOrigin.MANUAL, keep_name="羞辱")
    added = await repo.seed_genre_mappings(load_seed())
    assert added == 364
    row: GenreMapping = (await repo.get_genre_mappings([genre_key("羞辱")]))[genre_key("羞辱")]
    assert row.origin is GenreMappingOrigin.MANUAL and row.action is GenreMappingAction.KEEP


async def test_llm_verdict_not_counted_when_a_manual_row_exists(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["甲写法"]})
    await repo.set_genre_mapping("甲写法", GenreMappingAction.KEEP, GenreMappingOrigin.MANUAL, keep_name="甲写法")
    code = next(g.code for g in load_genres() if g.ja == "凌辱")
    judge = FakeJudge([GenreVerdict(tag="甲写法", action=GenreMappingAction.MAP, code=code, confidence=0.95)])
    outcome = await _handler(repo, judge=judge).handle(GenreCanonicalizePayload())
    assert outcome.result is not None and outcome.result.llm_decided == 0 and not judge.calls
    assert await _tags_of(repo, "AAA-001") == ["甲写法"]


async def test_films_with_locked_tags_are_canonicalized_and_keep_their_lock(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["寝取", "高清"], "AAA-002": ["寝取"]})
    async with repo._write_session() as session:
        meta = (await session.exec(select(Metadata).where(Metadata.number == "AAA-001"))).one()
        meta.locked_fields = [str(MetadataField.TAGS)]
        session.add(meta)
        await session.commit()
    outcome = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert outcome.result is not None and outcome.result.films_changed == 2
    assert await _tags_of(repo, "AAA-001") == ["NTR"]
    locked = await repo.get_metadata_by_number("AAA-001")
    assert locked is not None and locked.locked_fields == [str(MetadataField.TAGS)]


async def test_glued_four_p_is_counted_as_split_not_dropped(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["巨乳·4P"]})
    outcome = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert outcome.result is not None
    assert (outcome.result.split, outcome.result.attr_dropped) == (1, 0)
    assert await _tags_of(repo, "AAA-001") == ["巨乳", "多P"]


class DictTranslator:
    """翻译器替身: 按字典翻, 记下每次调用的原文."""

    def __init__(self, table: dict[str, str]) -> None:
        self.table = table
        self.calls: list[str] = []

    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str:
        self.calls.append(text)
        return self.table[text]


async def test_translation_is_batched_and_translated_name_is_recorded_with_raw(repo: Repository) -> None:
    translator = DictTranslator({"ひみつの写法": "秘密写法", "ないしょの写法": "内绪写法"})
    service = GenreCanonService(repo, Language.ZH_CN, [], translator=translator)

    outcome = await service.canonicalize(["ひみつの写法", "ないしょの写法", "ひみつの写法"])

    assert outcome.tags == ["秘密写法", "内绪写法"]
    assert sorted(translator.calls) == ["ないしょの写法", "ひみつの写法"]
    rows = await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])
    assert {(r.source_name, tuple(r.raw_names)) for r in rows} == {
        ("秘密写法", ("ひみつの写法",)),
        ("内绪写法", ("ないしょの写法",)),
    }
    assert not await repo.get_genre_mappings([genre_key("ひみつの写法")])  # 原文不单独记一行


async def test_translated_name_that_is_already_mapped_is_followed(repo: Repository) -> None:
    code = next(g.code for g in load_genres() if g.ja == "凌辱")
    await repo.set_genre_mapping("秘密写法", GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)
    await repo.set_genre_mapping("废写法", GenreMappingAction.ATTR, GenreMappingOrigin.MANUAL)
    await repo.set_genre_mapping("规范写法", GenreMappingAction.KEEP, GenreMappingOrigin.MANUAL, keep_name="规范写法")
    translator = DictTranslator({"ひみつの写法": "秘密写法", "すたれた写法": "废写法", "きまった写法": "规范写法"})
    service = GenreCanonService(repo, Language.ZH_CN, [], translator=translator)

    outcome = await service.canonicalize(["ひみつの写法", "すたれた写法", "きまった写法"])

    assert outcome.tags == ["凌辱", "すたれた写法", "规范写法"]  # 译文命中属性的不采用 (保留原名), 其余照办
    reviews = await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])
    assert [r.source_name for r in reviews] == ["すたれた写法"]  # 只有译文命中属性的那个进待审


async def test_final_names_go_through_governance_rules(repo: Repository) -> None:
    from amane.db.models import FacetKind, FacetRule, FacetRuleAction

    async with repo._write_session() as session:
        session.add(FacetRule(kind=FacetKind.TAG, source_name="NTR", action=FacetRuleAction.BLOCK))
        session.add(FacetRule(kind=FacetKind.TAG, source_name="多P", action=FacetRuleAction.ALIAS, target_name="群交"))
        await session.commit()

    outcome = await GenreCanonService(repo, Language.ZH_CN, []).canonicalize(["寝取", "3P・4P", "巨乳"])

    assert outcome.tags == ["群交", "巨乳"]  # 被屏蔽的不写, 别名按规则改走


async def test_targeted_run_finds_films_by_raw_name_of_a_review_row(repo: Repository) -> None:
    from amane.db.repo_types import GenreReviewDraft

    await _seed(repo, {"AAA-001": ["ひみつの写法", "巨乳"], "AAA-002": ["別の写法"]})
    code = next(g.code for g in load_genres() if g.ja == "凌辱")
    await repo.add_genre_reviews([GenreReviewDraft("秘密写法", "ひみつの写法")])
    for name in ("秘密写法", "ひみつの写法"):
        await repo.set_genre_mapping(name, GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)

    outcome = await _handler(repo).handle(GenreCanonicalizePayload(tags=["秘密写法"], use_llm=False))

    assert outcome.result is not None and outcome.result.films_changed == 1
    assert await _tags_of(repo, "AAA-001") == ["凌辱", "巨乳"]
    assert await _tags_of(repo, "AAA-002") == ["別の写法"]


@pytest.mark.parametrize(
    ("glued", "expected"),
    [
        ("中出し·4P", ["中出", "多P"]),
        ("淫乱·ハード系·4P", ["淫乱、重口", "多P"]),
        ("ハーレム·4P", ["后宫", "多P"]),
        ("キス·接吻·4P", ["接吻", "多P"]),
        ("パンスト·タイツ·4P", ["连裤袜", "多P"]),
        ("ハイビジョン·4P", ["多P"]),  # 左半边是属性类, 丢弃; 4P 保留
        ("汗だく·4P", ["流汗", "多P"]),
        ("スレンダー·4P", ["苗条", "多P"]),
        ("パイズリ·4P", ["乳交", "多P"]),
    ],
)
async def test_glued_four_p_tags_split_into_genre_and_multi_p(
    repo: Repository, glued: str, expected: list[str]
) -> None:
    await _seed(repo, {"AAA-001": [glued]})
    outcome = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert outcome.result is not None and outcome.result.split == 1
    assert await _tags_of(repo, "AAA-001") == expected


async def test_translator_is_used_only_when_tag_translation_is_enabled(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["ひみつの写法"]})
    translator = DictTranslator({"ひみつの写法": "秘密写法"})
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}
    hot.llm.translate_fields = [MetadataField.TITLE]  # 没开标签翻译

    off = await GenreCanonicalizeHandler(repo, hot, translator=translator).handle(
        GenreCanonicalizePayload(use_llm=False)
    )

    assert off.result is not None and not translator.calls
    assert await _tags_of(repo, "AAA-001") == ["ひみつの写法"]

    hot.llm.translate_fields = [MetadataField.TAGS]
    dry = await GenreCanonicalizeHandler(repo, hot, translator=translator).handle(
        GenreCanonicalizePayload(dry_run=True, use_llm=False)
    )
    assert dry.result is not None and not translator.calls  # 预览不联网
    await GenreCanonicalizeHandler(repo, hot, translator=translator).handle(GenreCanonicalizePayload(use_llm=False))
    assert translator.calls == ["ひみつの写法"]
    assert await _tags_of(repo, "AAA-001") == ["秘密写法"]


async def test_translation_hitting_an_attribute_keeps_the_original_name_and_writes_no_attribute_row(
    repo: Repository,
) -> None:
    translator = DictTranslator({"ひみつの写法": "高清", "ないしょの写法": "R-18"})
    service = GenreCanonService(repo, Language.ZH_CN, [], translator=translator)

    first = await service.canonicalize(["ひみつの写法", "ないしょの写法"])

    assert first.tags == ["ひみつの写法", "ないしょの写法"]  # 片上保留原名, 不写属性词
    rows = await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW])
    assert {(r.source_name, tuple(r.raw_names), r.reason) for r in rows} == {
        ("ひみつの写法", (), "译文「高清」命中属性"),
        ("ないしょの写法", (), "译文「R-18」命中属性"),
    }
    assert not await repo.get_genre_mappings([genre_key("高清"), genre_key("R-18")])
    # 第二轮仍是原名, 且真正的属性词标签照样被丢弃 (没有占位行挡住它).
    second = await GenreCanonService(repo, Language.ZH_CN, [], translator=translator).canonicalize(
        ["ひみつの写法", "ないしょの写法", "R-18", "高清"]
    )
    assert second.tags == ["ひみつの写法", "ないしょの写法"]


async def test_seeding_removes_stale_seed_rows_and_replaces_pending_placeholders(repo: Repository) -> None:
    from amane.parsing.genre_canon import load_seed

    await repo.seed_genre_mappings(load_seed())
    await repo.set_genre_mapping(
        "旧版种子写法", GenreMappingAction.KEEP, GenreMappingOrigin.SEED, keep_name="旧版种子写法"
    )
    await repo.set_genre_mapping("人工写法", GenreMappingAction.KEEP, GenreMappingOrigin.MANUAL, keep_name="人工写法")
    # 刮削时先把 偷窥 记成了待判占位, 之后新版种子给了它明确的映射.
    async with repo._write_session() as session:
        row = (await session.exec(select(GenreMapping).where(GenreMapping.source_name == "偷窥"))).one()
        row.origin, row.action, row.code, row.confidence = (
            GenreMappingOrigin.RULE,
            GenreMappingAction.REVIEW,
            None,
            0.0,
        )
        session.add(row)
        await session.commit()

    await repo.seed_genre_mappings(load_seed())

    rows = await repo.get_genre_mappings([genre_key(n) for n in ("旧版种子写法", "人工写法", "偷窥")])
    assert genre_key("旧版种子写法") not in rows  # 种子里已没有: 删
    assert rows[genre_key("人工写法")].origin is GenreMappingOrigin.MANUAL
    assert (rows[genre_key("偷窥")].origin, rows[genre_key("偷窥")].action) == (
        GenreMappingOrigin.SEED,
        GenreMappingAction.MAP,
    )
    assert all(r.source_name != "偷窥" for r in await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW]))


async def test_blocked_names_are_counted_apart_from_dropped_attributes(repo: Repository) -> None:
    from amane.db.models import FacetKind, FacetRule, FacetRuleAction

    async with repo._write_session() as session:
        session.add(FacetRule(kind=FacetKind.TAG, source_name="NTR", action=FacetRuleAction.BLOCK))
        await session.commit()
    await _seed(repo, {"AAA-001": ["寝取", "高清", "潮吹き"]})
    outcome = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert outcome.result is not None
    assert (outcome.result.blocked, outcome.result.attr_dropped) == (1, 1)
    assert await _tags_of(repo, "AAA-001") == ["潮吹"]


async def test_real_run_backs_up_before_writing_and_dry_run_does_not(repo: Repository, tmp_path: Path) -> None:
    await _seed(repo, FILMS)
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}
    handler = GenreCanonicalizeHandler(repo, hot, translator=None, state_dir=tmp_path)
    backups = tmp_path / "backups" / "genre-canonicalize"

    dry = await handler.handle(GenreCanonicalizePayload(use_llm=False, dry_run=True))
    assert dry.success and dry.result is not None and dry.result.backup is None
    assert not backups.exists()

    real = await handler.handle(GenreCanonicalizePayload(use_llm=False))
    assert real.success and real.result is not None
    assert len(list(backups.glob("amane.db.pre-migrate-genre-canonicalize-*.bak"))) == 1
    assert real.result.backup is not None
    assert Path(real.result.backup).parent == backups


async def test_backup_failure_refuses_without_touching_the_library(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(repo, FILMS)
    before = await _tags_of(repo, "AAA-001")
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}
    handler = GenreCanonicalizeHandler(repo, hot, translator=None, state_dir=tmp_path)

    async def failing() -> bool:
        return False

    monkeypatch.setattr(handler, "_backup", failing)
    outcome = await handler.handle(GenreCanonicalizePayload(use_llm=False))
    assert not outcome.success
    assert await _tags_of(repo, "AAA-001") == before


async def _counts(repo: Repository) -> tuple[int, int]:
    async with repo._session() as session:
        return len((await session.exec(select(MetadataTag))).all()), len(
            (await session.exec(select(GenreMapping))).all()
        )


def _backed_handler(repo: Repository, state_dir: Path) -> GenreCanonicalizeHandler:
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.TAGS: Language.ZH_CN}
    return GenreCanonicalizeHandler(repo, hot, translator=None, state_dir=state_dir)


async def test_scoped_real_run_takes_no_backup(repo: Repository, tmp_path: Path) -> None:
    await _seed(repo, FILMS)
    outcome = await _backed_handler(repo, tmp_path).handle(GenreCanonicalizePayload(use_llm=False, tags=["羞辱"]))
    assert outcome.success and outcome.result is not None and outcome.result.backup is None
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize("mode", ["raises", "missing_db"])
async def test_backup_error_or_missing_db_fails_without_touching_rows(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from amane.handlers import genre_canon

    await _seed(repo, FILMS)
    before = await _counts(repo)
    state_dir = tmp_path
    if mode == "raises":

        def boom(*_a: object, **_k: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(genre_canon, "backup_sqlite_database", boom)
    else:
        state_dir = tmp_path / "no-db-here"
        state_dir.mkdir()
    outcome = await _backed_handler(repo, state_dir).handle(GenreCanonicalizePayload(use_llm=False))
    assert not outcome.success
    assert await _counts(repo) == before


async def test_repeated_real_runs_leave_pruning_to_retention(repo: Repository, tmp_path: Path) -> None:
    """(fork) 做备份不再按份数当场删旧的; 过了保护时间后, 10 分钟内内容相同的几份只留最后一份,
    第一次改动之前的那份内容不同, 照样留着."""
    await _seed(repo, FILMS)
    handler = _backed_handler(repo, tmp_path)
    for _ in range(6):
        outcome = await handler.handle(GenreCanonicalizePayload(use_llm=False))
        assert outcome.success
    folder = tmp_path / "backups" / "genre-canonicalize"
    made = sorted(folder.glob("*.bak"))
    assert len(made) == 6

    apply_retention(tmp_path, RetentionPolicy(), now=datetime.now(UTC) + timedelta(hours=1))
    assert sorted(folder.glob("*.bak")) == [made[0], made[-1]]


async def test_stored_payload_with_unknown_legacy_key_still_runs(repo: Repository) -> None:
    """库里排队 / 重试 / 恢复的任务载荷可能带已废弃的字段; 读回来不能报错 (只有提交入口拒绝未知字段)."""
    await _seed(repo, FILMS)
    handler = _handler(repo)
    stored = {"dry_run": True, "use_llm": False, "retired_option": 1, "payload": {"tags": ["x"]}}
    outcome = await handler.handle(handler.parse_payload(stored))
    assert outcome.success


async def test_compound_name_whose_parts_are_all_known_tags_is_split(repo: Repository) -> None:
    """库里与种子都没有收录的复合名 (スレンダー・美乳): 各部分都已是规范标签就拆成多个标签; 有一部分未知的、站点本来的复合分类不拆."""
    await _seed(
        repo,
        {
            "CMP-001": ["スレンダー・美乳"],
            "CMP-002": ["完全没见过の写法・美乳", "3P・4P"],
            "CMP-003": ["スレンダー", "美乳"],
        },
    )
    handler = _handler(repo)

    first = await handler.handle(GenreCanonicalizePayload(use_llm=False))

    assert first.success and first.result is not None
    both = await _tags_of(repo, "CMP-003")
    assert len(both) == 2
    assert await _tags_of(repo, "CMP-001") == both  # 拆成与单独写法相同的两个规范标签
    assert await _tags_of(repo, "CMP-002") == ["完全没见过の写法・美乳", "多P"]
    assert first.result.split == 1
    assert (await repo.get_genre_mappings([genre_key("スレンダー・美乳")])) == {}  # 不留待判占位
    second = await handler.handle(GenreCanonicalizePayload(use_llm=False))
    assert second.result is not None and second.result.films_changed == 0


async def test_tag_equal_to_the_films_publisher_is_dropped_using_the_raw_name(repo: Repository) -> None:
    """库里存的是译文「长江STYLE」, 它的原文「ながえSTYLE」与这部片的发行商同名: 厂牌名不是影片类型, 丢掉; 别的片上同一个标签照留."""
    await _seed(repo, {"NSP-001": ["长江STYLE", "巨乳"], "OTH-001": ["长江STYLE"]}, {"NSP-001": "ながえSTYLE"})
    async with repo._write_session() as session:
        session.add(
            GenreMapping(
                match_key=genre_key("长江STYLE"),
                source_name="长江STYLE",
                action=GenreMappingAction.REVIEW,
                origin=GenreMappingOrigin.RULE,
                raw_names=["ながえSTYLE"],
            )
        )
        await session.commit()

    result = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))

    assert result.success
    assert await _tags_of(repo, "NSP-001") == ["巨乳"]
    assert await _tags_of(repo, "OTH-001") == ["长江STYLE"]


@pytest.mark.parametrize("dry_run", [False, True])
async def test_film_left_without_tags_keeps_them_and_is_queued_for_offline_rescrape(
    repo: Repository, dry_run: bool
) -> None:
    films = {"AAA-001": FILMS["AAA-001"], "ATT-001": ["高清", "4K", "单体作品"]}
    await _seed(repo, films)

    outcome = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False, dry_run=dry_run))

    assert outcome.success and outcome.result is not None
    result = outcome.result
    # 全是属性词的片: 库里的标签不改成空, 也不计入丢弃数; 另一部照常收敛.
    assert await _tags_of(repo, "ATT-001") == ["高清", "4K", "单体作品"]
    assert result.rescrape_queued == 1
    assert result.attr_dropped == 4  # 只有 AAA-001 的 中文字幕 / 高清 / 单体作品 / 50％OFF…
    assert result.films_changed == 1
    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    if dry_run:
        assert tasks == []
        assert await _tags_of(repo, "AAA-001") == FILMS["AAA-001"]
    else:
        (task,) = tasks
        assert task.payload["number"] == "ATT-001"
        assert task.payload["offline"] is True and task.payload["no_organize"] is True
        assert await _tags_of(repo, "AAA-001") == ["NTR", "多P", "潮吹"]


async def test_no_film_left_without_tags_queues_nothing(repo: Repository) -> None:
    await _seed(repo, FILMS)
    outcome = await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))
    assert outcome.result is not None and outcome.result.rescrape_queued == 0
    assert await repo.list_tasks(task_types=[TaskType.SCRAPE]) == []


async def test_rerun_clears_the_locked_records_of_the_last_run(repo: Repository) -> None:
    """(fork, A-18) 重跑先清掉题材归一上次记的."""
    await _seed(repo, {"AAA-001": ["寝取", "巨乳"]})
    meta = await repo.get_metadata_by_number("AAA-001")
    assert meta is not None and meta.id is not None
    await repo.set_metadata_locks(meta.id, [MetadataField.TAGS])
    # 旧记录要去掉「巨乳」: 归一不动它, 与这次挡下的名字不重叠, 只有清掉才不会带进清单.
    stale = MetadataFacetChange(metadata_id=meta.id, before=["寝取"], after=["寝取", "巨乳"])
    await repo.set_film_tags([stale], source=TaskType.GENRE_CANONICALIZE.value)

    await _handler(repo).handle(GenreCanonicalizePayload(use_llm=False))

    [(_number, change)] = await repo.list_locked_pending(FacetKind.TAG)
    assert change.after == ["NTR", "巨乳"]
