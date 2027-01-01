"""存量重判: 名字表只预处理一次、比对不在事件循环上、分批记进度、等规则重跑做完. 名字与番号都是编的."""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

import pytest
import pytest_asyncio

from amane.config import HotSettings
from amane.db.actor_overview import source_hash
from amane.db.models import (
    ActorOverviewTranslation,
    ActorTaglineTranslation,
    Metadata,
    OverviewTranslationStatus,
    TaskType,
)
from amane.enums import Language, MetadataField
from amane.handlers import ActorOverviewTranslatePayload, rule_targets, translate_terms, translation_rejudge
from amane.handlers.translate_terms import KnownNames, actor_terms, known_names_in
from amane.handlers.translation_rejudge import (
    ENTITY_REPAIR_ID,
    LANGUAGE_ID,
    NAME_COUNT_ID,
    REJUDGE_ID,
    rejudge_translations,
)
from amane.lineage.guard import lineage_write
from amane.lineage.rule_reruns import rerun_rule_ids
from amane.lineage.store import LINEAGE_DB_NAME, LineageStore

from .test_actor_overview_translate import JA, FakeTranslator, _actor, _hot, _row
from .test_translation_quality_flow import _film, _run

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository

BIO = "{}は佐藤春子と共演した女優。"


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[LineageStore]:
    lineage = LineageStore(tmp_path / LINEAGE_DB_NAME)
    yield lineage
    await lineage.close()


def _counting(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = translate_terms.usable_term

    def usable(name: str, *, own: bool = False) -> bool:
        seen.append(name)
        return real(name, own=own)

    monkeypatch.setattr(translate_terms, "usable_term", usable)
    return seen


def test_library_names_are_prepared_once(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _counting(monkeypatch)
    known = KnownNames.of((["佐藤春子", "鈴木 夏美", "ひまり"], ["テスト映像"], []))
    for _ in range(3):
        required = actor_terms("山田花子", [], "佐藤春子と鈴木夏美。テスト映像の作品。", known)[0]
        assert {"佐藤春子", "鈴木 夏美"} <= set(required)
    assert seen.count("佐藤春子") == 1


def test_index_keeps_order_boundaries_and_spacing() -> None:
    names = ["鈴木 夏美", "佐藤春子", "はるか", "春子"]
    text = "佐藤春子と鈴木夏美ははるかに遠い。"
    assert known_names_in(text, names) == ["鈴木 夏美", "佐藤春子", "春子"]


async def _translated_actors(repo: Repository, names: tuple[str, ...]) -> list[int]:
    ids = [await _actor(repo, name, BIO.format(name)) for name in names]
    await _run(repo, FakeTranslator({BIO.format(n): "一位女演员。" for n in names}), actor_ids=ids)
    return ids


async def _queued(repo: Repository) -> list[int]:
    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_OVERVIEW_TRANSLATE])
    payloads = [ActorOverviewTranslatePayload.model_validate(t.payload) for t in tasks]
    return sorted(i for p in payloads for i in p.actor_ids or [])


@pytest.mark.asyncio
async def test_rejudge_resumes_without_queueing_twice(
    repo: Repository, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _translated_actors(repo, ("山田花子", "鈴木夏美"))
    await repo.upsert_metadata(number="AAA-009", actors=["佐藤春子"])
    monkeypatch.setattr(translation_rejudge, "_BATCH", 1)
    real = translation_rejudge._mark

    async def stop_after_first_batch(lineage: LineageStore, step: str) -> None:
        await real(lineage, step)
        if step == f"{REJUDGE_ID}/actors/{ids[0]}":
            raise RuntimeError("restart")

    monkeypatch.setattr(translation_rejudge, "_mark", stop_after_first_batch)
    seen = _counting(monkeypatch)
    threads: list[int] = []
    compare = translation_rejudge._bad_actors

    def compared(*args):
        threads.append(threading.get_ident())
        return compare(*args)

    monkeypatch.setattr(translation_rejudge, "_bad_actors", compared)
    await rejudge_translations(repo, store, _hot())
    assert REJUDGE_ID not in await rerun_rule_ids(store)
    assert await _queued(repo) == ids[:1]
    monkeypatch.setattr(translation_rejudge, "_mark", real)
    seen.clear()
    await rejudge_translations(repo, store, _hot())
    assert await _queued(repo) == ids
    assert seen.count("佐藤春子") == 1
    assert threads and threading.get_ident() not in threads
    assert REJUDGE_ID in await rerun_rule_ids(store)


@pytest.mark.asyncio
async def test_rejudge_waits_for_rule_reruns(
    repo: Repository, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _film(repo, "AAA-002", "65岁的新人职员。下班顺路去了前辈家。")
    monkeypatch.setattr(translation_rejudge, "_WAIT_SECONDS", 0)
    seen: list[int] = []

    async def ready() -> bool:
        seen.append(len(await repo.list_tasks(task_types=[TaskType.SCRAPE])))
        return len(seen) > 2

    await rejudge_translations(repo, store, _hot(), ready)
    assert seen == [0, 0, 0]
    assert len(await repo.list_tasks(task_types=[TaskType.SCRAPE])) == 1
    assert MetadataField.PLOT in _hot().llm.translate_fields


@pytest.mark.asyncio(loop_scope="function")
async def test_plot_entities_are_decoded_in_place_without_a_model(repo: Repository, tmp_path: Path) -> None:
    """现行简介里的实体残留直接解码, 翻译没启用也做; 锁定的简介不动; 只跑一次."""
    store = LineageStore(tmp_path / "lineage.db")
    try:
        plain = await repo.upsert_metadata(number="ABC-001", title="t")
        locked = await repo.upsert_metadata(number="ABC-002", title="t")
        # 绕过写库归一, 造出存量残留
        async with repo._write_session() as session:
            for meta_id, locks in ((plain.id, []), (locked.id, ["plot"])):
                row = await session.get(Metadata, meta_id)
                assert row is not None
                async with lineage_write("test"):
                    row.plot, row.locked_fields = "好天气＆#9825;", locks
                    session.add(row)
                    await session.commit()
        await rejudge_translations(repo, store, HotSettings())
        first = await repo.get_metadata_by_number("ABC-001")
        second = await repo.get_metadata_by_number("ABC-002")
        assert first is not None and first.plot == "好天气♡"
        assert second is not None and second.plot == "好天气＆#9825;"
        assert ENTITY_REPAIR_ID in await rerun_rule_ids(store)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_entity_repair_keeps_a_plot_written_meanwhile(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """读到旧简介之后、写回之前别处换了新简介: 不用旧的盖掉; 没被改的照常解码."""
    # 写入时会解一层实体, 库里还留一层
    ids = [(await repo.upsert_metadata(number, plot="旧的&amp;amp;简介")).id for number in ("ABC-001", "ABC-002")]
    assert all(i is not None for i in ids)
    real = translation_rejudge.lineage_write
    raced: list[int] = []

    @asynccontextmanager
    async def racing(*args: str, **kwargs: str) -> AsyncIterator[None]:
        if not raced:
            raced.append(1)
            async with real("manual", note="t"):
                await repo.update_metadata(cast("int", ids[0]), plot="别处刚写的新简介")
        async with real(*args, **kwargs):
            yield

    monkeypatch.setattr(translation_rejudge, "lineage_write", racing)
    assert await translation_rejudge.repair_plot_entities(repo) == 1
    metas = [await repo.get_metadata(cast("int", i)) for i in ids]
    assert [m.plot for m in metas if m is not None] == ["别处刚写的新简介", "旧的&简介"]


@pytest.mark.asyncio
async def test_misjudged_overviews_are_requeued_once(repo: Repository, store: LineageStore) -> None:
    """整库重判做过的库: 只挑现判为英文 / 中文而记下的不是的、记成中文不用译而现判日文的, 和被判「答的不是译文」的; ok 的不动."""
    ok, mixed, failed = await _translated_actors(repo, ("山田花子", "鈴木夏美", "佐藤春子"))
    english = await _actor(repo, "Ena", "Ena (惠奈) is a Japanese adult video actress from Chiba.", url=None)
    for actor_id, status, lang, error in (
        (english, OverviewTranslationStatus.SKIPPED, None, None),
        (mixed, OverviewTranslationStatus.SKIPPED, "zh", None),  # (fork) 现判 ja: 页面上是没译的日文, 重排
        (failed, OverviewTranslationStatus.FAILED, "ja", "invalid_output"),
    ):
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        overview = actor.overview or ""
        record = ActorOverviewTranslation(
            actor_id=actor_id,
            source_hash=source_hash(overview),
            status=status,
            source_lang=lang,
            error_kind=error,
            target_lang=Language.ZH_CN,
        )
        assert await repo.save_overview_translation(actor_id, expected_overview=overview, record=record)
    await translation_rejudge._mark(store, REJUDGE_ID)

    await rejudge_translations(repo, store, _hot())

    assert await _queued(repo) == sorted([english, mixed, failed])
    assert ok not in await _queued(repo)
    assert LANGUAGE_ID in await rerun_rule_ids(store)
    await rejudge_translations(repo, store, _hot())
    assert await _queued(repo) == sorted([english, mixed, failed])


@pytest.mark.asyncio
async def test_misjudged_rerun_keeps_the_translated_tagline(repo: Repository, store: LineageStore) -> None:
    """改判语言后重排的简介重译, 不重译已经译好的一句话介绍."""
    english = await _actor(repo, "Ena", "Ena (惠奈) is a Japanese adult video actress from Chiba.", url=None)
    actor = await repo.get_actor(english)
    assert actor is not None
    actor.tagline = "Japanese model"
    await repo.save_actor(actor)
    await repo.save_tagline_translation(
        ActorTaglineTranslation(
            source_hash=source_hash("Japanese model"),
            source_text="Japanese model",
            status=OverviewTranslationStatus.OK,
            target_lang=Language.ZH_CN,
            translated_text="日本模特",
            attempts=1,
        )
    )
    overview = actor.overview or ""
    record = ActorOverviewTranslation(
        actor_id=english,
        source_hash=source_hash(overview),
        status=OverviewTranslationStatus.SKIPPED,
        target_lang=Language.ZH_CN,
    )
    assert await repo.save_overview_translation(english, expected_overview=overview, record=record)
    await translation_rejudge._mark(store, REJUDGE_ID)

    await rejudge_translations(repo, store, _hot())

    [task] = await repo.find_tasks(task_types=[TaskType.ACTOR_OVERVIEW_TRANSLATE])
    payload = ActorOverviewTranslatePayload.model_validate(task.payload)
    assert payload.actor_ids == [english] and payload.force and payload.keep_taglines
    translator = FakeTranslator()
    await _run(repo, translator, actor_ids=[english], force=True, keep_taglines=True)
    assert "Japanese model" not in [text for text, _ in translator.calls]
    row = (await repo.tagline_translations(["Japanese model"]))["Japanese model"]
    assert row.translated_text == "日本模特"


@pytest.mark.asyncio
async def test_failed_taglines_are_judged_again_once(repo: Repository, store: LineageStore) -> None:
    """停在失败上、次数用完的一句话介绍: 只是名字的记 skipped 不问模型, 真介绍重译; 已译好的简介不动."""
    named = await _actor(repo, "山田花子", None)
    bio = await _actor(repo, "鈴木夏美", JA)
    await _run(repo, FakeTranslator(), actor_ids=[bio])
    before = await _row(repo, bio)
    assert before is not None and before.status is OverviewTranslationStatus.OK
    for actor_id, tagline in ((named, "MEW"), (bio, "Japanese model")):
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.tagline = tagline
        await repo.save_actor(actor)
        record = ActorTaglineTranslation(
            source_hash=source_hash(tagline),
            source_text=tagline,
            status=OverviewTranslationStatus.FAILED,
            target_lang=Language.ZH_CN,
            error_kind="invalid_output",
            attempts=4,
        )
        await repo.save_tagline_translation(record)
    await translation_rejudge._mark(store, REJUDGE_ID)

    await rejudge_translations(repo, store, _hot())

    assert await _queued(repo) == sorted([named, bio])
    translator = FakeTranslator({"Japanese model": "日本模特"})
    await _run(repo, translator, actor_ids=[named, bio])
    assert [text for text, _ in translator.calls] == ["Japanese model"]
    records = await repo.tagline_translations(["MEW", "Japanese model"])
    assert records["MEW"].status is OverviewTranslationStatus.SKIPPED
    assert records["Japanese model"].translated_text == "日本模特"
    await rejudge_translations(repo, store, _hot())
    assert await _queued(repo) == sorted([named, bio])


@pytest.mark.asyncio
async def test_rejudge_picks_up_cast_alias_and_signature(repo: Repository, store: LineageStore) -> None:
    """(fork) Q518: 重判与刮削同一口径, 本片演员的别名写在原文里而译文里没了的要排队."""
    actor_id = await _actor(repo, "架空ありさ", None)
    await repo.update_actor(actor_id, aliases=["サリー"])
    meta = await _film(repo, "AAA-002", "调查官萨利回国了。")
    await repo.update_metadata(
        meta, raw={"dmm": {"plot": "捜査官サリーが帰国した。"}}, field_sources={"plot": "dmm"}, actors=["架空ありさ"]
    )
    await rejudge_translations(repo, store, _hot())
    assert [t.payload["number"] for t in await repo.list_tasks(task_types=[TaskType.SCRAPE])] == ["AAA-002"]


@pytest.mark.asyncio
async def test_skipped_bio_now_judged_japanese_is_queued(repo: Repository, store: LineageStore) -> None:
    """(fork) Q528: 记成中文不用译、现在判为日文的, 语言改判后也要重排."""
    bio = "仔细一看真可爱！ \U0001fa75 本ﾘﾌﾟは気まぐれ来た人とお仕事のみ返信"
    actor_id = await _actor(repo, "架空つむぎ", bio)
    await repo.save_overview_translation(
        actor_id,
        expected_overview=bio,
        record=ActorOverviewTranslation(
            actor_id=actor_id,
            source_hash=source_hash(bio),
            status=OverviewTranslationStatus.SKIPPED,
            source_lang="zh",
            target_lang=Language.ZH_CN,
            attempts=0,
        ),
    )
    await translation_rejudge._mark(store, REJUDGE_ID)
    await translation_rejudge._mark(store, ENTITY_REPAIR_ID)
    await rejudge_translations(repo, store, _hot())
    assert await _queued(repo) == [actor_id]


@pytest.mark.asyncio
async def test_films_missing_an_angle_word_are_selected(repo: Repository, store: LineageStore) -> None:
    """(fork) Q528: 译文记录里有、库里简介缺了的尖括号词."""
    lost = await _film(repo, "AAA-001", "专属合作作品。")
    kept = await _film(repo, "AAA-002", "<Das>专属合作作品。")
    rows = [
        {"metadata_id": i, "output": "<Das>专属合作作品。", "input_sha256": str(i), "output_sha256": str(i)}
        for i in (lost, kept)
    ]
    for number, row in zip(("AAA-001", "AAA-002"), rows, strict=True):
        await store.record_translation_batch([(number, "", str(MetadataField.PLOT), [row], "t")], source="test")
    assert await rule_targets.MOVIE_TARGETS["angle-word-restore"](repo, store, None) == {lost}


@pytest.mark.asyncio
async def test_judged_library_queues_only_rewritten_names_once(repo: Repository, store: LineageStore) -> None:
    """(Q602) 整库重判做过的库只补挑「名别处保住、这处被改写」的片; 别的毛病不重排."""
    rows = (
        ("AAA-001", "涼子は来た。俺は涼子を呼ぶ。", "涼子来了。我呼唤凉子。"),
        ("AAA-002", "涼子は65歳。俺は涼子を呼ぶ。", "涼子上了年纪。我呼唤涼子。"),
    )
    for number, source, shown in rows:
        meta = await _film(repo, number, shown)
        await repo.update_metadata(
            meta, raw={"dmm": {"plot": source}}, field_sources={"plot": "dmm"}, actors=["架空涼子"]
        )
    await repo.update_actor(await _actor(repo, "架空涼子", None), aliases=["涼子"])
    await translation_rejudge._mark(store, REJUDGE_ID)
    await translation_rejudge._mark(store, LANGUAGE_ID)

    for _ in range(2):
        await rejudge_translations(repo, store, _hot())
        tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
        assert [t.payload["number"] for t in tasks] == ["AAA-001"]
    assert NAME_COUNT_ID in await rerun_rule_ids(store)
