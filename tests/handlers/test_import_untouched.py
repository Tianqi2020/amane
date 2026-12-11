"""``import_untouched``: 手动标记、导入自己做的改写 (标签收敛、打码还原) 不算手改、真手改仍保持锁定."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import pytest

from amane.config import NfoConfig
from amane.db.models import Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.db.repo_types import MANUAL_FIELD_SOURCE, WriteMode
from amane.enums import Language, MetadataField
from amane.handlers.genre_canon import GenreCanonService
from amane.handlers.legacy_nfo import UntouchedContext, import_untouched
from amane.handlers.untouched_context import build_untouched_context, plan_lock_release

if TYPE_CHECKING:
    from amane.db.repository import Repository

F = MetadataField
NFO = "local_nfo"


def _row(
    field: MetadataField,
    nfo: str | int | list[str] | None,
    online: str | int | list[str] | None,
    choice: NfoReviewChoice | None = None,
) -> NfoFieldReview:
    status = NfoReviewStatus.PENDING if choice is None else NfoReviewStatus.LLM
    return NfoFieldReview(metadata_id=1, field=field, status=status, choice=choice, nfo_value=nfo, online_value=online)


NFO_TAGS = ["単体作品", "巨乳", "中出し"]
STORED_TAGS = ["巨乳", "中出"]


def test_tag_rewrite_by_import_is_not_a_hand_edit() -> None:
    meta = Metadata(number="A-1", tags=STORED_TAGS, field_sources={"tags": NFO})
    row = _row(F.TAGS, NFO_TAGS, ["巨乳"])
    assert import_untouched(meta, row) is False  # 不认收敛: 当作动过 (旧行为)
    canon = frozenset(STORED_TAGS)
    ctx = UntouchedContext(tag_sets={tuple(NFO_TAGS): canon, tuple(STORED_TAGS): canon})
    assert import_untouched(meta, row, ctx) is True
    # 用户在收敛结果之外另加了标签: 集合不同, 动过.
    edited = Metadata(number="A-1", tags=[*STORED_TAGS, "自加"], field_sources={"tags": NFO})
    ctx_edited = UntouchedContext(tag_sets={**ctx.tag_sets, tuple(edited.tags): frozenset(edited.tags)})
    assert import_untouched(edited, row, ctx_edited) is False


def test_masked_word_restoration_is_not_a_hand_edit() -> None:
    row = _row(F.TITLE, "強制魔に襲われた", "別の書き方", NfoReviewChoice.NFO)
    meta = Metadata(number="A-1", title="強姦魔に襲われた", field_sources={"title": NFO})
    assert import_untouched(meta, row) is False
    ctx = UntouchedContext(restored={F.TITLE: ("強制魔に襲われた", "強姦魔に襲われた")})
    assert import_untouched(meta, row, ctx) is True
    # 还原记录对不上现在的值 (用户另改了): 动过.
    other = Metadata(number="A-1", title="手改的标题", field_sources={"title": NFO})
    assert import_untouched(other, row, ctx) is False


def test_manual_marker_always_means_touched() -> None:
    row = _row(F.TITLE, "标题", "别的", NfoReviewChoice.NFO)
    meta = Metadata(number="A-1", title="标题", field_sources={"title": MANUAL_FIELD_SOURCE})
    assert import_untouched(meta, row) is False
    assert import_untouched(Metadata(number="A-1", title="标题", field_sources={"title": NFO}), row) is True


@pytest.mark.parametrize(
    ("choice", "source", "current", "untouched"),
    [
        # 导入沿用旧 NFO 加锁, 判定后来改选网上的值也写不进锁住的字段: 值与来源都还是旧 NFO 的, 没动过.
        (NfoReviewChoice.ONLINE, NFO, "MOODYZ", True),
        (NfoReviewChoice.UNION, NFO, "MOODYZ", True),
        (NfoReviewChoice.CUSTOM, NFO, "MOODYZ", True),
        # 旧数据里人手把值改回旧 NFO 原值: 手动写入不改来源, 来源仍是网上的站点, 算动过.
        (NfoReviewChoice.ONLINE, "dmm", "MOODYZ", False),
        # 选网上的值且库里就是网上的值: 没动过.
        (NfoReviewChoice.ONLINE, "dmm", "MOODYZ DIVA", True),
        # 来源是旧 NFO 但值两边都不是: 动过.
        (NfoReviewChoice.ONLINE, NFO, "用户改的", False),
    ],
)
def test_nfo_value_kept_under_lock_counts_as_untouched_whatever_the_choice(
    choice: NfoReviewChoice, source: str, current: str, untouched: bool
) -> None:
    row = _row(F.PUBLISHER, "MOODYZ", "MOODYZ DIVA", choice)
    meta = Metadata(number="A-1", publisher=current, field_sources={"publisher": source})
    assert import_untouched(meta, row) is untouched


def test_legacy_data_without_marker_compares_normalized_values() -> None:
    row = _row(F.STUDIO, "ＳＯＤ　クリエイト", "SOD", NfoReviewChoice.NFO)
    assert import_untouched(Metadata(number="A-1", studio="SODクリエイト", field_sources={"studio": NFO}), row) is True
    assert import_untouched(Metadata(number="A-1", studio="用户改的", field_sources={"studio": NFO}), row) is False


@pytest.mark.asyncio
async def test_manual_write_records_marker_and_auto_write_replaces_it(repo: Repository) -> None:
    meta = await repo.upsert_metadata("ABC-123", title="旧", field_sources={"title": NFO})
    assert meta.id is not None
    edited = await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title="手改")
    assert edited is not None and edited.field_sources["title"] == MANUAL_FIELD_SOURCE
    # 手动写入的字段自动写入碰不到 (已锁), 标记保留.
    again = await repo.upsert_metadata("ABC-123", title="自动", field_sources={"title": "dmm"})
    assert again.title == "手改" and again.field_sources["title"] == MANUAL_FIELD_SOURCE
    # 解锁后自动写入取回来源.
    await repo.set_metadata_locks(meta.id, set())
    final = await repo.upsert_metadata("ABC-123", title="自动", field_sources={"title": "dmm"})
    assert final.title == "自动" and final.field_sources["title"] == "dmm"


@pytest.mark.asyncio
async def test_upsert_does_not_release_a_lock_changed_since_planning(repo: Repository) -> None:
    meta = await repo.upsert_metadata("ABC-123", title="导入值", field_sources={"title": NFO})
    assert meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TITLE})
    plan = {F.TITLE: ("导入值", NFO)}
    # 规划之后用户手改了值.
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title="手改")

    after = await repo.upsert_metadata("ABC-123", title="规则值", release_locks=plan)

    assert after.title == "手改" and "title" in after.locked_fields


@pytest.mark.asyncio
async def test_real_tag_canonicalization_matches_stored_tags(repo: Repository) -> None:
    """用真实的标签收敛管线: 库里存收敛后的写法, 判定行存旧 NFO 原写法, 规划解锁时认作同一份."""
    rules = [NfoConfig().tags]
    stored = (await GenreCanonService(repo, Language.ZH_CN, rules, record_unknown=False).canonicalize(NFO_TAGS)).tags
    meta = await repo.upsert_metadata("ABC-123", tags=stored, field_sources={"tags": NFO})
    assert meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TAGS})
    review = _row(F.TAGS, NFO_TAGS, ["巨乳"])
    review.metadata_id = meta.id
    meta_id = meta.id
    meta = await repo.get_metadata(meta_id)
    assert meta is not None

    ctx = await build_untouched_context(repo, meta, [review], rules, Language.ZH_CN)
    released, kept = plan_lock_release(meta, [review], {F.TAGS}, ctx)

    assert set(released) == {F.TAGS} and not kept

    # 用户在收敛结果上手改: 不解锁.
    await repo.update_metadata(meta_id, mode=WriteMode.MANUAL, tags=[*stored, "自加标签"])
    edited = await repo.get_metadata(meta_id)
    assert edited is not None
    ctx2 = await build_untouched_context(repo, edited, [review], rules, Language.ZH_CN)
    released2, kept2 = plan_lock_release(edited, [review], {F.TAGS}, ctx2)
    assert not released2 and kept2 == {F.TAGS}


class _TableTranslator:
    """翻译器替身: 按字典翻, 记下调用."""

    def __init__(self, table: dict[str, str]) -> None:
        self.table = table
        self.calls: list[str] = []

    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str:
        self.calls.append(text)
        return self.table[text]


@pytest.mark.asyncio
async def test_tags_translated_through_the_table_match_stored_tags(repo: Repository) -> None:
    """刮削时含假名的标签经翻译器译成中文落库并记进译名表; 复算不问翻译器但要查表, 否则译过的标签都被当成手改."""
    rules = [NfoConfig().tags]
    raw = ["ひみつの写法", "巨乳"]
    translator = _TableTranslator({"ひみつの写法": "秘密写法"})
    scraping = GenreCanonService(repo, Language.ZH_CN, rules, translator=translator, record_unknown=False)
    stored = (await scraping.canonicalize(raw)).tags
    assert "秘密写法" in stored and translator.calls == ["ひみつの写法"]
    created = await repo.upsert_metadata("ABC-123", tags=stored, field_sources={"tags": "dmm"})
    assert created.id is not None
    meta_id = created.id
    await repo.set_metadata_locks(meta_id, {F.TAGS})
    meta = await repo.get_metadata(meta_id)
    assert meta is not None
    review = _row(F.TAGS, ["巨乳"], raw, NfoReviewChoice.ONLINE)
    review.metadata_id = meta_id
    mappings_before = len(await repo.list_genre_mappings())

    ctx = await build_untouched_context(repo, meta, [review], rules, Language.ZH_CN)
    released, kept = plan_lock_release(meta, [review], {F.TAGS}, ctx)

    assert set(released) == {F.TAGS} and not kept
    assert translator.calls == ["ひみつの写法"]  # 复算没有再问翻译器
    assert len(await repo.list_genre_mappings()) == mappings_before  # 也不记未识别标签


class _CachedOutputs:
    """只认几条译文的翻译器替身 (实现 ``TranslationOutputs``)."""

    def __init__(self, outputs: set[tuple[str, MetadataField]]) -> None:
        self.outputs = outputs

    async def translate(self, text, target, field, *, use_cache=True, glossary=()):
        return None

    async def is_cached_output(self, text: str, field: MetadataField) -> bool:
        return (text, field) in self.outputs


@pytest.mark.asyncio
async def test_cached_translation_of_plot_is_not_a_hand_edit(repo: Repository) -> None:
    """判定行存翻译前的值, 库里是缓存里的译文: 来源是站点或旧 NFO 的算没动过."""
    row = _row(F.PLOT, "日本語のあらすじ", "別のあらすじ", NfoReviewChoice.NFO)
    translator = _CachedOutputs({("中文简介", F.PLOT)})
    for source in (NFO, "dmm"):
        meta = Metadata(number="A-1", plot="中文简介", field_sources={"plot": source})
        meta.id = 1
        ctx = await build_untouched_context(repo, meta, [row], [], Language.ZH_CN, translator)
        assert F.PLOT in ctx.translated
        assert import_untouched(meta, row, ctx) is True


@pytest.mark.asyncio
async def test_chinese_text_outside_the_cache_is_a_hand_edit(repo: Repository) -> None:
    row = _row(F.PLOT, "日本語のあらすじ", "別のあらすじ", NfoReviewChoice.NFO)
    meta = Metadata(number="A-1", plot="用户写的简介", field_sources={"plot": NFO})
    meta.id = 1
    ctx = await build_untouched_context(repo, meta, [row], [], Language.ZH_CN, _CachedOutputs({("中文简介", F.PLOT)}))
    assert ctx.translated == frozenset()
    assert import_untouched(meta, row, ctx) is False


@pytest.mark.asyncio
async def test_manual_marker_beats_the_translation_cache(repo: Repository) -> None:
    row = _row(F.PLOT, "日本語のあらすじ", "別のあらすじ", NfoReviewChoice.NFO)
    meta = Metadata(number="A-1", plot="中文简介", field_sources={"plot": MANUAL_FIELD_SOURCE})
    meta.id = 1
    ctx = await build_untouched_context(repo, meta, [row], [], Language.ZH_CN, _CachedOutputs({("中文简介", F.PLOT)}))
    assert ctx.translated == frozenset()
    assert import_untouched(meta, row, ctx) is False


@pytest.mark.asyncio
async def test_without_a_translation_cache_the_value_counts_as_edited(repo: Repository) -> None:
    row = _row(F.PLOT, "日本語のあらすじ", "別のあらすじ", NfoReviewChoice.NFO)
    meta = Metadata(number="A-1", plot="中文简介", field_sources={"plot": NFO})
    meta.id = 1
    ctx = await build_untouched_context(repo, meta, [row], [], Language.ZH_CN, None)
    assert import_untouched(meta, row, ctx) is False


@pytest.mark.asyncio
async def test_merge_selection_is_recorded_as_manual(repo: Repository) -> None:
    from amane.aggregate import compute_merge_updates

    meta = await repo.upsert_metadata(
        "ABC-123",
        title="javdb",
        tags=["a"],
        field_sources={"title": "javdb"},
        raw={"javdb": {"title": "javdb", "tags": ["a"]}, "dmm": {"title": "dmm", "tags": ["b"]}},
    )
    assert meta.id is not None
    updates = compute_merge_updates(meta.raw, meta.field_sources, {"title": "dmm", "tags": "dmm"})
    merged = await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, **updates)  # type: ignore[arg-type]
    assert merged is not None
    assert merged.title == "dmm"
    assert merged.field_sources["title"] == MANUAL_FIELD_SOURCE
    assert merged.field_sources["tags"] == MANUAL_FIELD_SOURCE
