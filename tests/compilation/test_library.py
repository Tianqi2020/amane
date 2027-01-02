"""合集结果落库、标签、用户修改与任务 (真实 SQLite)."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from amane import failures
from amane.aggregate.models import AggregatedMetadata
from amane.app.alerts import AlertBoard
from amane.compilation.auto import CompilationAuto
from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.kinds import (
    CompilationKind,
    FilmForm,
    LinkLevel,
    OverlapPresence,
    OverlapRelation,
    SourcePresence,
)
from amane.compilation.models import Judgment, SoundResult
from amane.compilation.numbers import number_key
from amane.compilation.service import apply_compilation_tag, edit_link, load_library, recompute
from amane.compilation.sound.match import Heard
from amane.compilation.sound.store import SOUND_DB_NAME, SoundStore
from amane.compilation.store import COMPILATION_DB_NAME, CompilationStore
from amane.config import HotSettings
from amane.crawlers.models import SeriesWork
from amane.crawlers.sites.avbase import AvbaseCrawler
from amane.db.models import MediaFileStatus, Metadata, Resource, SeriesKindSource, SeriesWorkKind
from amane.db.repo_types import WriteMode
from amane.db.repos.compilations import detach_compilation
from amane.db.repos.series_catalogs import WorkKindUpdate
from amane.db.repository import Repository
from amane.enums import SiteName, TaskType
from amane.handlers.compilation_sync import LAST_FULL, RERUN, CompilationSyncHandler, CompilationSyncPayload
from amane.media.resource_store import ResourceStore
from amane.net.errors import FailureReason, SourceError
from amane.parsing import ContentType
from tests.helpers import LOAD_TOLERANT_TIMEOUT

from .fakes import FakeClient, page

pytestmark = pytest.mark.asyncio(loop_scope="function")


DUGA = "https://pic.duga.jp/unsecure/maker/0001/noauth/jacket.jpg"


def merged(number: str, *children: str) -> AvbaseWork:
    return AvbaseWork(number, "", children=tuple(WorkRef(child) for child in children), fetched_at="2026-01-01")


async def add(repo: Repository, number: str, **values: Any) -> int:
    await repo.upsert_metadata(number, **values)
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None and meta.id is not None
    return meta.id


async def tags_of(repo: Repository, metadata_id: int) -> list[str]:
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    return meta.tags


async def run(repo: Repository, *works: AvbaseWork):
    return await recompute(repo, await load_library(repo), works)


async def test_library_reads_original_text_and_ignores_legacy_nfo(repo: Repository) -> None:
    await add(
        repo,
        "AAA-001",
        title="译名",
        raw={"dmm": {"title": "原題", "plot": "紹介"}, "local_nfo": {"plot": "旧"}, "javbus": {"plot": 3}},
        field_sources={"title": "dmm"},
    )
    await add(repo, "AAA-002", title="译名")
    first, second = (await load_library(repo)).films
    assert (first.title, first.plots) == ("原題", ("紹介",))
    assert (second.title, second.plots) == ("译名", ())


async def test_tags_follow_the_result_without_touching_others(repo: Repository) -> None:
    clips = await add(repo, "BAZX-268", tags=["人妻"])
    locked = await add(repo, "BAZX-269")
    await repo.update_metadata(locked, mode=WriteMode.MANUAL, tags=["人妻"])
    stats = await run(repo, merged("BAZX-268", "ETQR-1", "ETQR-2"), merged("BAZX-269", "ETQR-3", "ETQR-4"))
    assert stats.locked_skipped == 1  # (fork, Q584) 锁住的记进「锁住未改」, 不悄悄跳过
    assert await tags_of(repo, clips) == ["人妻", "短片合并"]
    assert await tags_of(repo, locked) == ["人妻"]
    await run(repo)
    assert await tags_of(repo, clips) == ["人妻"], "结论没了, 只去掉自己加的"


async def test_inferred_result_writes_no_tag(repo: Repository) -> None:
    shared: dict[str, Any] = {"studio": "片商", "series": "系列"}
    await add(repo, "GVH-1", actors=["甲"], release="2020-01-01", runtime=120, **shared)
    await add(repo, "GVH-2", actors=["乙"], release="2020-02-01", runtime=120, **shared)
    selection = await add(repo, "RVG-1", actors=["甲", "乙"], release="2021-01-01", runtime=240, **shared)
    await run(repo)
    view = await repo.compilation_view(selection)
    assert view.film is not None
    assert (view.film.level, view.film.presence) == (LinkLevel.INFERRED, SourcePresence.ALL)
    assert await tags_of(repo, selection) == []


async def test_edits_apply_at_once_and_survive_recompute(repo: Repository) -> None:
    clips = await add(repo, "BAZX-268")
    source = await add(repo, "SSIS-001")
    works = merged("BAZX-268", "ETQR-1", "ETQR-2")
    await run(repo, works)
    assert await repo.edit_compilation(clips, "ETQR-1", False)
    assert await repo.edit_compilation(clips, "ssis1", True)
    for _ in range(2):
        view = await repo.compilation_view(clips)
        assert view.film is not None
        assert (view.film.total, view.film.in_library, view.film.level) == (2, 1, LinkLevel.CONFIRMED)
        assert [(link.source_number, link.removed) for link in view.sources] == [
            ("ETQR-1", True),
            ("ETQR-2", False),
            ("SSIS-001", False),
        ]
        assert [link.compilation_number for link in (await repo.compilation_view(source)).containers] == ["BAZX-268"]
        await run(repo, works)
    await repo.edit_compilation(clips, "ETQR-1", None)
    await repo.edit_compilation(clips, "SSIS-001", False)
    view = await repo.compilation_view(clips)
    assert [(link.source_number, link.removed) for link in view.sources] == [("ETQR-1", False), ("ETQR-2", False)]
    assert await repo.compilation_edits() == []


async def test_refusing_everything_drops_the_film_and_can_be_undone(repo: Repository) -> None:
    clips = await add(repo, "BAZX-268")
    await run(repo, merged("BAZX-268", "ETQR-1", "ETQR-2"))
    for number in ("ETQR-1", "ETQR-2"):
        await repo.edit_compilation(clips, number, False)
    assert (await repo.compilation_view(clips)).film is None
    await repo.edit_compilation(clips, "ETQR-1", None)
    film = (await repo.compilation_view(clips)).film
    assert film is not None and (film.kind, film.total) == (CompilationKind.CLIPS, 1)


@pytest.mark.parametrize("source", ["", "  ", "BAZX-268", "bazx268"])
async def test_invalid_additions(repo: Repository, source: str) -> None:
    clips = await add(repo, "BAZX-268")
    with pytest.raises(ValueError, match=r"番号不能为空|影片不能收录自己"):
        await repo.edit_compilation(clips, source, True)
    assert await repo.compilation_edits() == []


async def test_edit_of_a_missing_film(repo: Repository) -> None:
    assert await repo.edit_compilation(999, "AAA-1", True) is False


async def test_deleting_a_film_keeps_the_other_side(repo: Repository) -> None:
    selection = await add(repo, "ONEX-077")
    source = await add(repo, "MDTM-729")
    await run(repo, merged("ONEX-077", "MDTM-729", "MDTM-734"))
    await repo.delete_metadata(source)
    view = await repo.compilation_view(selection)
    assert [(link.source_number, link.source_id) for link in view.sources] == [("MDTM-729", None), ("MDTM-734", None)]
    await repo.delete_metadata(selection)
    await run(repo, merged("ONEX-077", "MDTM-729", "MDTM-734"))
    assert await repo.all_movie_compilations() == []


class Factory:
    """只有 avbase 可用; 没给页面时该来源不可用."""

    def __init__(self, client: FakeClient | None = None) -> None:
        self.client = client

    async def get(self, name: str) -> AvbaseCrawler | None:
        assert name == SiteName.AVBASE
        return AvbaseCrawler(self.client) if self.client is not None else None  # type: ignore[arg-type]


def handler(
    repo: Repository, data_dir: Path | None, client: FakeClient | None = None, resources: Any = None, **config: Any
) -> CompilationSyncHandler:
    hot = HotSettings.model_validate({"compilation": config})
    return CompilationSyncHandler(repo, hot, Factory(client), data_dir=data_dir, resource_store=resources)  # type: ignore[arg-type]


async def test_handler_recomputes_even_when_the_site_is_unavailable(repo: Repository, tmp_path: Path) -> None:
    clips = await add(repo, "BAZX-268", release="2021-01-15")
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    dated = [AvbaseWork(number, "", release="2020-12-18", fetched_at="2026-01-01") for number in ("ETQR-1", "ETQR-2")]
    await store.put_works([merged("BAZX-268", "ETQR-1", "ETQR-2"), *dated])
    await store.close()
    outcome = await handler(repo, tmp_path).handle(CompilationSyncPayload())
    assert outcome.success and outcome.result is not None
    assert (outcome.result.kinds, outcome.result.links, outcome.result.tags_changed) == ({"clips": 1}, 2, 1)
    assert outcome.result.stopped == "avbase 来源不可用"
    assert await tags_of(repo, clips) == ["短片合并"]


async def test_handler_warns_in_chinese_when_the_lookup_stops(repo: Repository, tmp_path: Path) -> None:
    """(Q609) 补查回 500: 任务照常完成, 但带一条警告, 原因是中文."""
    await add(repo, "SSIS-001")
    client = FakeClient({"SSIS-001": SourceError(FailureReason.SERVER_ERROR, http_status=500)})
    outcome = await handler(repo, tmp_path, client).handle(CompilationSyncPayload())
    assert outcome.success and outcome.result is not None
    assert len(outcome.warnings) == 1
    assert outcome.warnings[0].reason == outcome.result.stopped == "站点服务器出错: SSIS-001"


async def test_handler_when_disabled_or_without_data_dir(repo: Repository, tmp_path: Path) -> None:
    disabled = await handler(repo, tmp_path, enabled=False).handle(CompilationSyncPayload())
    assert disabled.success and disabled.result is not None and disabled.result.skipped
    assert not (tmp_path / COMPILATION_DB_NAME).exists()
    assert not (await handler(repo, None).handle(CompilationSyncPayload())).success


async def test_handler_looks_up_the_library_then_its_containers(repo: Repository, tmp_path: Path) -> None:
    await add(repo, "SSIS-001")
    client = FakeClient({"SSIS-001": page("SSIS-1", parents=["OFJE-300"]), "OFJE-300": page("OFJE-300")})
    for _ in range(2):
        outcome = await handler(repo, tmp_path, client).handle(CompilationSyncPayload())
        assert outcome.result is not None
        assert (client.asked, outcome.result.pending) == (["SSIS-001", "OFJE-300"], 0)


async def test_direction_is_settled_by_the_dates_of_the_listed_films(repo: Repository, tmp_path: Path) -> None:
    """名单里的片都查到发售日之后才贴标签; 后来剪出来的不算收录."""
    dvd, original = await add(repo, "BAZX-268"), await add(repo, "VDD-107")
    dates = {"old": "Fri Dec 18 2020 09:00:00 GMT+0900", "new": "Fri Oct 04 2024 09:00:00 GMT+0900"}
    client = FakeClient(
        {
            "BAZX-268": page("BAZX-268", children=["ETQR-1", "ETQR-2"], released="Fri Jan 15 2021 09:00:00 GMT+0900"),
            "VDD-107": page("VDD-107", children=["CLO-2", "CLO-51"], released="Fri Jul 31 2015 09:00:00 GMT+0900"),
            **{number: page(number, released=dates["old"]) for number in ("ETQR-1", "ETQR-2")},
            **{number: page(number, released=dates["new"]) for number in ("CLO-2", "CLO-51")},
        }
    )
    await run(repo, merged("VDD-107", "CLO-2", "CLO-51"))
    assert await tags_of(repo, original) == ["短片合并"], "只照名单算会贴错"
    await handler(repo, tmp_path, client, lookup_requests=2).handle(CompilationSyncPayload())
    assert len(client.asked) == 2
    assert (await tags_of(repo, dvd), await tags_of(repo, original)) == ([], []), "短片的发售日还没查到"
    outcome = await handler(repo, tmp_path, client).handle(CompilationSyncPayload())
    assert outcome.result is not None
    assert (outcome.result.requests, outcome.result.pending) == (4, 0)
    assert await tags_of(repo, dvd) == ["短片合并"]
    assert await tags_of(repo, original) == []


@pytest.mark.parametrize(
    ("lookup", "online", "limit", "requests"),
    [(True, True, 300, 2), (True, True, 1, 1), (False, True, 300, 0), (True, False, 300, 0)],
)
async def test_lookup_settings(
    repo: Repository, tmp_path: Path, lookup: bool, online: bool, limit: int, requests: int
) -> None:
    await add(repo, "SSIS-001")
    await add(repo, "SSIS-002")
    client = FakeClient({})
    subject = handler(repo, tmp_path, client, lookup=lookup, lookup_requests=limit)
    outcome = await subject.handle(CompilationSyncPayload(online=online))
    assert outcome.result is not None
    assert len(client.asked) == outcome.result.requests == requests


async def test_new_sounds_do_not_wait_for_a_long_lookup(repo: Repository, tmp_path: Path) -> None:
    best = await add(repo, "BEST-001")
    for number in range(14):
        await add(repo, f"A{chr(65 + number)}B-001")
    sounds = SoundStore(tmp_path / SOUND_DB_NAME)
    await sounds.put_pair(number_key("BEST-001"), number_key("AAB-001"), Heard(((0, 4000, 0),)))
    seen: list[bool] = []

    class Watching(FakeClient):
        async def get_html(self, url: str) -> str:
            seen.append(bool((await repo.compilation_view(best)).sources))
            return await super().get_html(url)

    assert (await handler(repo, tmp_path, Watching({})).handle(CompilationSyncPayload())).success
    assert not seen[0] and seen[-1], "补查途中就算进去"
    assert await sounds.unjudged() is None
    await sounds.close()


async def test_small_covers_get_one_image_redo_once_a_duga_cover_is_known(repo: Repository, tmp_path: Path) -> None:
    resources = ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")
    widths = {"AAA-001": 800, "BBB-001": 1500, "CCC-001": 800}
    for number, width in widths.items():
        url = f"https://example.com/{number}.jpg"
        values = {"user_locked_fields": ["thumb_urls"]} if number == "CCC-001" else {}
        await add(repo, number, thumb_urls=[url], **values)
        row = Resource(url=url, file_path=f"aa/{number}.jpg")
        resources.full_path(row).parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (width, width * 2 // 3)).save(resources.full_path(row))
        async with repo._session() as session:
            session.add(row)
            await session.commit()
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    await store.put_works([AvbaseWork(number, "", fetched_at="2026-01-01") for number in widths])
    await store.close()
    client = FakeClient({number: page(number, covers=[DUGA]) for number in widths})
    first = await handler(repo, tmp_path, client, resources).handle(CompilationSyncPayload())
    assert client.asked == ["AAA-001"], "封面够大、锁定的都不查"
    assert [(task.payload["number"], task.payload["parts"]) for task in first.followups] == [("AAA-001", ["images"])]
    assert first.result is not None and first.result.covers == 1
    again = await handler(repo, tmp_path, client, resources).handle(CompilationSyncPayload())
    assert (again.followups, client.asked) == ([], ["AAA-001"])


async def test_without_lookup_the_list_is_taken_as_it_is(repo: Repository, tmp_path: Path) -> None:
    film = await add(repo, "BAZX-268")
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    await store.put_works([merged("BAZX-268", "ETQR-1", "ETQR-2")])
    await store.close()
    for lookup, tags in ((True, []), (False, ["短片合并"])):
        await handler(repo, tmp_path, lookup=lookup).handle(CompilationSyncPayload(online=False))
        assert await tags_of(repo, film) == tags


async def test_edit_updates_the_tag(repo: Repository) -> None:
    film = await add(repo, "SSIS-001")
    assert await edit_link(repo, film, "SSIS-002", True)
    assert await tags_of(repo, film) == ["合集"]
    assert await edit_link(repo, film, "SSIS-002", False)
    assert await tags_of(repo, film) == []
    assert await edit_link(repo, 999, "SSIS-002", True) is False


async def test_an_edit_made_during_the_recompute_is_kept(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    clips = await add(repo, "BAZX-268")
    works = merged("BAZX-268", "ETQR-1", "ETQR-2")
    await run(repo, works)
    replace = repo.replace_compilations
    calls = 0

    async def edited_meanwhile(judgment: Judgment) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await repo.edit_compilation(clips, "ETQR-1", False)
        await replace(judgment)

    monkeypatch.setattr(repo, "replace_compilations", edited_meanwhile)
    await run(repo, works)
    assert calls == 2
    assert [link.removed for link in (await repo.compilation_view(clips)).sources] == [True, False]


async def test_scrape_result_keeps_the_tag(repo: Repository) -> None:
    clips = await add(repo, "BAZX-268")
    await add(repo, "SSIS-001")
    await run(repo, merged("BAZX-268", "ETQR-1", "ETQR-2"))
    for number, before, after in (
        ("BAZX-268", ["人妻"], ["人妻", "短片合并"]),
        ("BAZX-268", ["短片合并"], ["短片合并"]),
        ("SSIS-001", ["人妻"], ["人妻"]),
    ):
        scraped = AggregatedMetadata(number=number, tags=before)
        await apply_compilation_tag(repo, scraped, await repo.get_metadata_by_number(number))
        assert scraped.tags == after
    fresh = AggregatedMetadata(number="NEW-1", tags=[])
    await apply_compilation_tag(repo, fresh, None)
    assert fresh.tags == []
    assert clips


async def test_offline_recompute_does_not_put_off_the_lookup(repo: Repository, tmp_path: Path) -> None:
    """声纹有结果就重算一次, 但它没有补查 avbase, 后台循环该补查时仍要补查."""
    await add(repo, "BAZX-268")
    auto = CompilationAuto(repo, SimpleNamespace(hot=HotSettings()), tmp_path)  # type: ignore[arg-type]
    assert (await handler(repo, tmp_path).handle(CompilationSyncPayload(online=False))).success
    assert await auto.tick() is not None
    task = await repo.claim_next_task()
    assert task is not None
    await repo.complete_task(task.id or 0, {})
    assert (await handler(repo, tmp_path, FakeClient({})).handle(CompilationSyncPayload())).success
    assert await auto.tick() is None


@pytest.mark.parametrize(("version", "queued"), [(None, False), ("next", True)], ids=["规则没变", "规则变了"])
async def test_new_rules_recompute_without_waiting_a_day(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str | None, queued: bool
) -> None:
    await add(repo, "BAZX-268")
    assert (await handler(repo, tmp_path, FakeClient({})).handle(CompilationSyncPayload())).success
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    await store.set_state(LAST_FULL, (datetime.now(UTC) - timedelta(hours=2)).isoformat())
    await store.close()
    if version is not None:
        monkeypatch.setattr("amane.compilation.judge.RULES_VERSION", version)
    auto = CompilationAuto(repo, SimpleNamespace(hot=HotSettings()), tmp_path)  # type: ignore[arg-type]
    assert (await auto.tick() is not None) is queued


async def test_auto_queues_once_and_only_when_enabled(repo: Repository, tmp_path: Path) -> None:
    config = SimpleNamespace(hot=HotSettings())
    auto = CompilationAuto(repo, config, tmp_path)  # type: ignore[arg-type]
    config.hot.compilation.enabled = False
    assert await auto.tick() is None
    config.hot.compilation.enabled = True
    task_id = await auto.tick()
    assert task_id is not None
    assert await auto.tick() is None, "已有同类任务在排队"
    task = await repo.get_task(task_id)
    assert task is not None and task.type == TaskType.COMPILATION_SYNC


async def test_tags_held_by_a_user_lock_are_counted(repo: Repository) -> None:
    """(fork, A-18) 只有别的用户证据 (来源记 manual) 的锁由 ``set_film_tags`` 挡下, 计入结果."""
    clips = await add(repo, "BAZX-268", tags=["人妻"])
    async with repo._write_session() as session:
        meta = await session.get(Metadata, clips)
        assert meta is not None
        meta.locked_fields = ["tags"]
        meta.field_sources = {**meta.field_sources, "tags": "manual"}
        session.add(meta)
        await session.commit()
    stats = await recompute(repo, await load_library(repo), [merged("BAZX-268", "ETQR-1", "ETQR-2")])
    assert (stats.tags_changed, stats.locked_skipped) == (0, 1)
    assert await tags_of(repo, clips) == ["人妻"]


async def test_auto_check_that_keeps_failing_reaches_the_alert_board(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q422) 定时检查连着出错: 告警栏要看得到."""
    board = AlertBoard()
    failures.bind(board)
    monkeypatch.setattr("amane.compilation.auto.FIRST_DELAY", 0.0)
    monkeypatch.setattr("amane.compilation.auto.CHECK_INTERVAL", 0.01)
    auto = CompilationAuto(repo, SimpleNamespace(hot=HotSettings()), tmp_path)  # type: ignore[arg-type]

    async def broken() -> int | None:
        raise OSError("disk")

    monkeypatch.setattr(auto, "tick", broken)
    loop = asyncio.create_task(auto.run_forever())
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while not board.items():
                await asyncio.sleep(0.01)
        assert [a.key for a in board.items()] == ["background_failure:compilation_auto"]
    finally:
        loop.cancel()
        await asyncio.wait({loop})
        failures.bind(None)


async def recut_pair(repo: Repository) -> tuple[int, int]:
    """CLO-292 是 VDD-157 的重新剪辑 (网站写明), 两部都有实测时长."""
    library = await repo.create_library("片库", "/films")
    ids: list[int] = []
    for number, seconds, release in (("CLO-292", 1800, "2021-01-01"), ("VDD-157", 7200, "2020-01-01")):
        metadata_id = await add(repo, number, release=release, runtime=seconds // 60, content_type=ContentType.CENSORED)
        await repo.create_media_file(
            library.id or 0, path=f"/films/{number}.mp4", number=number, metadata_id=metadata_id, duration=seconds
        )
        ids.append(metadata_id)
    return ids[0], ids[1]


RECUT_WORK = AvbaseWork("CLO-292", "", parents=(WorkRef("VDD-157"),), fetched_at="2026-01-01")


async def test_overlaps_and_forms_replaced_with_judgment(repo: Repository) -> None:
    short, original = await recut_pair(repo)
    lone = await add(repo, "AAA-001", content_type=ContentType.CENSORED)
    await repo.create_media_file(1, path="/films/AAA-001.mp4", number="AAA-001", metadata_id=lone, duration=600)
    assert await repo.film_file_seconds() == {short: 1800, original: 7200, lone: 600}
    for _ in range(2):
        await run(repo, RECUT_WORK)
        [row] = (await repo.content_overlaps_of(short)).marked
        assert (row.other_id, row.presence, row.relation) == (
            original,
            OverlapPresence.POSSIBLE,
            OverlapRelation.RECUT_OF,
        )
        [covered] = (await repo.content_overlaps_of(original)).covering
        assert (covered.metadata_id, covered.other_number) == (short, "CLO-292")
        assert await repo.movie_form(lone) is FilmForm.DIGITAL_SHORT
        assert await repo.movie_form(short) is None, "重新剪辑不算配信短片"
    await repo.replace_compilations(Judgment())
    assert (await repo.content_overlaps_of(short)).marked == ()
    assert await repo.movie_form(lone) is None


async def heard_run(repo: Repository) -> None:
    """声纹听出 CLO-292 整部都在 VDD-157 里."""
    key = (number_key("CLO-292"), number_key("VDD-157"))
    sounds = [SoundResult(*key, spans=((0, 1800, 100),), matched=True)]
    await recompute(repo, await load_library(repo), [RECUT_WORK], sounds)


async def marked(repo: Repository) -> tuple[int, int]:
    short, original = await recut_pair(repo)
    await heard_run(repo)
    return short, original


@pytest.mark.parametrize("which", [0, 1])
async def test_discarded_either_side_is_hidden_when_read(repo: Repository, which: int) -> None:
    short, original = await marked(repo)
    assert await repo.discard_candidates()
    async with repo._write_session() as session:
        film = await session.get(Metadata, (short, original)[which])
        assert film is not None
        film.discarded_at = datetime.now(UTC)
        session.add(film)
        await session.commit()
    assert await repo.discard_candidates() == {}
    assert (await repo.content_overlaps_of(short)).marked == ()
    assert (await repo.content_overlaps_of(original)).covering == ()


async def test_discard_candidates_only_candidates(repo: Repository) -> None:
    short, original = await recut_pair(repo)
    await run(repo, RECUT_WORK)
    assert await repo.discard_candidates() == {}, "网站写明的只是可能"
    await repo.edit_compilation(short, "VDD-157", True)
    await run(repo, RECUT_WORK)
    assert await repo.discard_candidates() == {}, "用户确认过但没比过声纹的也只是可能"
    await heard_run(repo)
    found = await repo.discard_candidates()
    assert list(found) == [short]
    assert [row.other_id for row in found[short]] == [original]
    assert await repo.discard_candidates([original]) == {}


@pytest.mark.parametrize("which", [0, 1])
async def test_detach_removes_overlaps_both_ways(repo: Repository, which: int) -> None:
    short, original = await marked(repo)
    async with repo._write_session() as session:
        await detach_compilation(session, (short, original)[which])
        await session.commit()
    assert (await repo.content_overlaps_of(short)).marked == ()


async def test_sync_aligns_series_kinds_of_changed_numbers(repo: Repository, tmp_path: Path) -> None:
    await add(repo, "BAZX-268", series="系列甲")
    ref = next(r for r in await repo.list_series_without_catalog() if r.name == "系列甲")
    catalog = await repo.link_series_catalog(ref.id, "100", "系列甲")
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, [SeriesWork(number="BAZX-268", title="題", release="2020-01-01")])
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    await store.put_works([merged("BAZX-268", "ETQR-1", "ETQR-2")])
    await store.close()
    subject = handler(repo, tmp_path, lookup=False)
    assert (await subject.handle(CompilationSyncPayload(online=False))).success
    [row] = await repo.list_series_catalog_works(catalog.id)
    assert (row.kind, row.kind_source, row.kind_reason) == (
        SeriesWorkKind.COMPILATION,
        SeriesKindSource.COMPILATION,
        "合集识别: 短片合并",
    )


async def _state(data_dir: Path, value: str | None = None) -> str | None:
    store = CompilationStore(data_dir / COMPILATION_DB_NAME)
    try:
        if value is not None:
            await store.set_state(RERUN, value)
        return await store.get_state(RERUN)
    finally:
        await store.close()


async def test_a_change_during_the_task_queues_one_more_offline_recompute(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add(repo, "BAZX-268")
    await _state(tmp_path, "1")
    quiet = await handler(repo, tmp_path).handle(CompilationSyncPayload(online=False))
    assert quiet.followups == [], "开始前记下的, 这一次自己就读到了"
    replace = repo.replace_compilations

    async def edited_meanwhile(judgment: Judgment) -> None:
        await replace(judgment)
        await _state(tmp_path, "1")

    monkeypatch.setattr(repo, "replace_compilations", edited_meanwhile)
    outcome = await handler(repo, tmp_path).handle(CompilationSyncPayload(online=False))
    [followup] = outcome.followups or []
    assert (followup.task_type, followup.payload["online"]) == (TaskType.COMPILATION_SYNC, False)


async def test_auto_picks_up_a_rerun_nobody_queued(repo: Repository, tmp_path: Path) -> None:
    await add(repo, "BAZX-268")
    assert (await handler(repo, tmp_path, FakeClient({})).handle(CompilationSyncPayload())).success
    auto = CompilationAuto(repo, SimpleNamespace(hot=HotSettings()), tmp_path)  # type: ignore[arg-type]
    assert await auto.tick() is None
    await _state(tmp_path, "1")
    task_id = await auto.tick()
    assert task_id is not None
    task = await repo.get_task(task_id)
    assert task is not None and task.payload["online"] is False


async def test_signature_follows_files_and_series_catalogs(repo: Repository) -> None:
    metadata_id = await add(repo, "AAA-001")
    library = await repo.create_library("片库", "/films")
    seen = [await repo.compilation_signature()]
    media = await repo.create_media_file(
        library.id or 0, path="/films/AAA-001.mp4", number="AAA-001", metadata_id=metadata_id
    )
    seen.append(await repo.compilation_signature())
    assert media.id is not None
    await repo.update_media_file(media.id, duration=1800)
    seen.append(await repo.compilation_signature())
    await repo.upsert_metadata("SEED-1", series="系列甲")
    ref = next(r for r in await repo.list_series_without_catalog() if r.name == "系列甲")
    catalog = await repo.link_series_catalog(ref.id, "100", "系列甲")
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, [SeriesWork(number="SPL-001", title="作品")])
    before = await repo.compilation_signature()
    [work] = await repo.list_series_catalog_works(catalog.id)
    assert work.id is not None
    update = WorkKindUpdate(work.id, SeriesWorkKind.SPLIT, SeriesKindSource.RULE, "r", None, 1)
    await repo.apply_series_work_kinds([update])
    seen += [before, await repo.compilation_signature()]
    await repo.upsert_metadata("AAA-001", release_physical="2020-01-01")
    seen.append(await repo.compilation_signature())
    assert len(set(seen)) == len(seen)
    # 判定用不到的改动不算变化
    await repo.update_media_file(
        media.id, status=MediaFileStatus.SKIP, has_external_subtitle=True, path="/films/x/AAA-001.mp4"
    )
    assert await repo.compilation_signature() == seen[-1]
    await repo.update_media_file(media.id, size=2)
    assert await repo.compilation_signature() != seen[-1]


async def test_signature_sees_another_source_for_a_javdb_only_physical_date(repo: Repository) -> None:
    javdb: dict[str, object] = {"release_physical": "2020-01-01"}
    await add(repo, "AAA-001", release_physical="2020-01-01", raw={"javdb": javdb, "dmm": {"title": "t"}})
    before = await repo.compilation_signature()
    ignored: list[dict[str, object]] = [
        {"release_physical": ""},
        {**javdb, "_stale": {}},
        {**javdb, "_identity": {"state": "excluded"}},
    ]
    for snapshot in ignored:
        await repo.upsert_metadata("AAA-001", raw={"javdb": javdb, "dmm": snapshot, "javdb:zh": javdb})
        assert await repo.compilation_signature() == before
    await repo.upsert_metadata("AAA-001", raw={"javdb": javdb, "dmm:ja": javdb})
    assert await repo.compilation_signature() != before


async def test_signature_sees_a_physical_date_the_merged_column_lacks(repo: Repository) -> None:
    """(fork, A-16) 判定只看快照里的实体发售日, 库里的合并值为空时别家补上也要重算."""
    await add(repo, "AAA-001", raw={"javdb": {"release_physical": "2020-01-01"}})
    before = await repo.compilation_signature()
    await repo.upsert_metadata(
        "AAA-001", raw={"javdb": {"release_physical": "2020-01-01"}, "dmm": {"release_physical": "2020-01-01"}}
    )
    assert await repo.compilation_signature() != before


@pytest.mark.parametrize(
    ("raw", "confirmed"),
    [
        pytest.param({"javdb": True}, False, id="只有javdb"),
        pytest.param({"javdb:zh": True, "local_nfo": True}, False, id="语言节点与旧NFO"),
        pytest.param({"local_nfo": True}, False, id="只有旧NFO"),
        pytest.param({"javdb": True, "dmm": True}, True, id="还有别家"),
        pytest.param({"dmm:ja": True}, True, id="别家语言节点"),
        pytest.param({"javdb": True, "dmm": {"_stale": {}}}, False, id="别家过期"),
        pytest.param({"javdb": True, "dmm": {"_identity": {"state": "excluded"}}}, False, id="别家被排除"),
        pytest.param({"javdb": True, "dmm": {"_identity": {"state": "demoted"}}}, True, id="demoted照常算"),
        pytest.param({"javdb": True, "dmm": {"release_physical": " "}}, False, id="别家空串"),
        pytest.param({}, False, id="没有快照库里有值"),
    ],
)
async def test_physical_release_needs_a_source_other_than_javdb_and_old_nfo(
    repo: Repository, raw: dict[str, Any], confirmed: bool
) -> None:
    """(fork, A-16) 有没有实体版只看快照: 只有 javdb 一家是单一来源, 旧 NFO 与库里的合并值 (可能只来自旧 NFO) 不作证据."""
    day = {"release_physical": "2020-01-01"}
    snapshots = {site: day if extra is True else day | extra for site, extra in raw.items()}
    await add(repo, "AAA-001", release_physical="2020-01-01", raw=snapshots)
    [film] = (await load_library(repo)).films
    assert film.physical_confirmed is confirmed


async def test_failed_series_alignment_is_reported(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[str] = []
    monkeypatch.setattr("amane.task_issues.warn", lambda step, subject, reason: warned.append(step))

    async def broken(numbers: object) -> list[int]:
        raise OSError("disk")

    monkeypatch.setattr(repo, "series_catalog_ids_for_numbers", broken)
    await handler(repo, tmp_path)._align_series(["AAA-001"])
    assert warned == ["系列清单跟随合集识别结果"]
