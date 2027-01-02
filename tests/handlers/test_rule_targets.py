"""(fork) 只影响一部分存量的规则登记 (``RuleChange.affected_only``): 自动重跑只算受影响的影片 / 演员. 名字全是编的."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.birthday_precision import PlaceholderEntry
from amane.aggregate.unmask import (
    ORPHAN_REASON,
    UNRECOGNIZED_GENERIC,
    UNRECOGNIZED_PENDING,
    UNRECOGNIZED_UNKNOWN,
    UNSEEN_REASON,
    FieldUnmask,
    UnmaskMethod,
    UnmaskOptions,
    UnmaskSpan,
    UnmaskStatus,
    unmask_text,
)
from amane.aggregate.unmask_llm import UNMASK_REASK_REASON
from amane.config import HotSettings
from amane.db.models import (
    Actor,
    ActorIdentityRecord,
    CostarRecord,
    CostarStatus,
    Metadata,
    MetadataActor,
    Resource,
    TaskType,
)
from amane.db.repo_types import WriteMode
from amane.db.repos import ActorIdentityDraft
from amane.enums import MetadataField
from amane.handlers import rule_targets
from amane.handlers.facet_rule_rerun import ACTOR_RERUN_SOURCE, REFETCH_SOURCE, FacetRuleRerun, _ActorStep
from amane.handlers.rule_rerun import queue_rule_rerun
from amane.handlers.rule_targets import ACTOR_TARGETS, MOVIE_TARGETS, OLD_FILM_LIST_CAP, actor_targets, movie_targets
from amane.lineage import append_only as ao
from amane.lineage import recompute as store_api
from amane.lineage.rows import value_row
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange, processed_before_latest_rule, rule_change_statuses
from amane.lineage.rule_changes_movie import MOVIE_RULES_AFFECTED_ONLY
from amane.lineage.rule_reruns import mark_rerun, rerun_rule_ids
from amane.lineage.store import TRANSLATIONS, VALUES
from amane.media.duga_cover import DIFFERENT_PICTURE_NOTE, USED_NOTE
from amane.sources.pages import RawPageStore
from amane.sources.store import SourcesStore

from .test_facet_rule_rerun import _run_actors
from .test_recompute import _first_scrape, layers

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.lineage.store import LineageStore
    from amane.media import ResourceStore

__all__ = ["layers"]

_AT = datetime(2026, 12, 25, tzinfo=UTC)


def _movie_rule(rule_id: str, *, affected_only: bool = True) -> RuleChange:
    return RuleChange(
        id=rule_id,
        title="t",
        effective_at=_AT,
        commit="",
        subject="movie",
        rerun_task=TaskType.SCRAPE,
        affected_only=affected_only,
    )


def _actor_rule(rule_id: str, *, affected_only: bool = True) -> RuleChange:
    return RuleChange(
        id=rule_id,
        title="t",
        effective_at=_AT,
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=affected_only,
    )


def _cast(*names: str) -> dict[str, object]:
    return {"number": "ZZT", "actors": [{"name": n, "gender": "female"} for n in names]}


async def _actors(repo: Repository, *raws: dict[str, Any]) -> list[int]:
    names = [f"虚构{i}" for i in range(len(raws))]
    await repo.upsert_metadata(number="ZZT-900", actors=names)
    found = {a.name: a.id for a in await repo.get_actors_by_names(names)}
    ids = [i for name in names if (i := found[name]) is not None]
    for actor_id, raw in zip(ids, raws, strict=True):
        await repo.update_actor(actor_id, raw=raw)
    return ids


def test_every_narrowed_rule_says_which_objects_it_touches() -> None:
    """标了 ``affected_only`` 而没写怎么挑, 自动重跑会卡住; 写了却没标, 会白算整库."""
    marked = {
        subject: {c.id for c in RULE_CHANGES if c.affected_only and c.subject == subject}
        for subject in ("movie", "actor")
    }
    assert marked == {"movie": set(MOVIE_TARGETS), "actor": set(ACTOR_TARGETS)}
    assert not [c.id for c in RULE_CHANGES if c.affected_only and c.subject == "facet"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("whole", "scope"), [(False, "metadata_ids"), (True, "all")])
async def test_recompute_covers_the_library_only_when_some_rule_needs_it(
    repo: Repository, layers: tuple[LineageStore, SourcesStore], whole: bool, scope: str
) -> None:
    lineage, _ = layers
    await repo.upsert_metadata(number="ZZT-001")
    changes = [_movie_rule("weak-cast"), *([_movie_rule("W1", affected_only=False)] if whole else [])]
    task_id = await queue_rule_rerun(repo, lineage, changes)
    assert task_id is not None
    task = await repo.get_task(task_id)
    assert task is not None and task.payload["scope"] == scope
    assert task.payload["rule_change_ids"] == [c.id for c in changes]


@pytest.mark.asyncio
async def test_records_pointing_at_missing_snapshots_are_the_ones_recomputed(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """来源记录: 快照都对得上的不算; 有一条现行取值的快照在来源库里找不到就算这部."""
    lineage, sources = layers
    metadata_id = await _first_scrape(repo, resource_store)
    changes = (_movie_rule("lineage-sources"),)
    conn = await lineage.connection()
    await conn.execute("UPDATE field_values SET origin = 'site' WHERE field = 'poster_urls' AND origin = 'unsourced'")
    await conn.commit()
    assert await movie_targets(["lineage-sources"], repo, lineage, sources) == set()

    await conn.execute(
        "UPDATE field_values SET payload_sha256 = 'gone' WHERE id = "
        "(SELECT MAX(id) FROM field_values WHERE superseded_by IS NULL AND payload_sha256 IS NOT NULL)"
    )
    await conn.commit()
    with pytest.raises(RuntimeError, match="来源库未就绪"):  # 不能当成一部都没有而记完成
        await queue_rule_rerun(repo, lineage, changes)
    task_id = await queue_rule_rerun(repo, lineage, changes, sources=sources)
    assert task_id is not None
    task = await repo.get_task(task_id)
    assert task is not None and task.payload["metadata_ids"] == [metadata_id]


@pytest.mark.asyncio
async def test_weakly_backed_casts_with_a_full_list_are_recomputed_offline(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """已经存着完整演员表来源的离线重算就用得上; 没存的由联网补问处理, 不在这里."""
    lineage, sources = layers
    weak = {"javdb": _cast("甲"), "javbus": _cast("甲", "乙")}
    asked = await repo.upsert_metadata(number="ZZT-011", actors=["甲", "乙"], raw={**weak, "avbase": _cast("甲", "乙")})
    await repo.upsert_metadata(number="ZZT-012", actors=["甲", "乙"], raw=weak)
    fine = {"javdb": _cast("甲", "乙"), "javbus": _cast("甲", "乙"), "avbase": _cast("甲", "乙")}
    await repo.upsert_metadata(number="ZZT-013", actors=["甲", "乙"], raw=fine)
    assert await movie_targets(["weak-cast"], repo, lineage, sources) == {asked.id}
    with pytest.raises(ValueError, match="NOPE"):
        await movie_targets(["NOPE"], repo, lineage, sources)


@pytest.mark.asyncio
async def test_only_films_whose_duga_comparison_could_change_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """换上过 DUGA 图或判过不是同一张的现行记录才算; 没比过的、别的结论、已被取代的旧记录不算."""
    lineage, sources = layers
    conn = await lineage.connection()

    async def film(number: str, *steps: str, superseded: bool = False) -> int:
        meta = await repo.upsert_metadata(number=number)
        assert meta.id is not None
        row = value_row("thumb_urls", 0, "", "http://x/t.jpg", origin="site", steps=json.dumps(list(steps)))
        await ao.append_rows(
            conn,
            VALUES,
            [{**row, "judgment_id": 1, "metadata_id": meta.id, "number": number, "variant": ""}],
            key_columns=("number", "variant"),
            source="test",
            decided_by="system",
        )
        if superseded:
            await conn.execute(f"UPDATE {VALUES} SET superseded_by = id WHERE number = ?", (number,))
            await conn.commit()
        return meta.id

    used = await film("ZZT-021", f"{USED_NOTE}:800x538")
    different = await film("ZZT-022", f"{DIFFERENT_PICTURE_NOTE}:800x538")
    await film("ZZT-023")
    await film("ZZT-024", "duga_cover:rejected:not_larger:100x100")
    await film("ZZT-025", USED_NOTE, superseded=True)
    assert await movie_targets(["duga-compare"], repo, lineage, sources) == {used, different}


@pytest.mark.asyncio
async def test_only_films_with_an_official_cover_of_another_edition_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    special = {"title": "【MGSだけのおまけ映像付き】作品", "thumb_urls": ["http://x/mgs.jpg"]}
    plain = {"title": "作品", "thumb_urls": ["http://x/maker.jpg"]}

    async def film(number: str, tags: list[str], **raw: dict[str, object]) -> int:
        snapshots = {key: {"number": number, **data} for key, data in raw.items()}
        meta = await repo.upsert_metadata(number=number, tags=tags, raw=snapshots)
        assert meta.id is not None
        return meta.id

    found = await film("ZZT-041", ["特典版"], mgstage=special, prestige=plain)
    await film("ZZT-042", ["特典版"], mgstage=special)
    await film("ZZT-043", ["特典版"], mgstage=special, prestige={**plain, "_identity": {"state": "excluded"}})
    await film("ZZT-044", [], prestige=plain, dmm=plain)  # 只有一种版次
    await film("ZZT-045", [], mgstage=special, prestige=plain)  # 文件是普通版: 官网封面本来就在候选里
    assert await movie_targets(["edition-cover"], repo, lineage, sources) == {found}


@pytest.mark.asyncio
async def test_only_films_with_bare_host_images_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    bare = "https://bare.invalid/"
    found = await repo.upsert_metadata(number="ZZT-801", extrafanart_urls={"javdb": [bare]})
    poster = await repo.upsert_metadata(number="ZZT-802", poster_urls=["https://img.invalid/a.jpg", bare])
    await repo.upsert_metadata(number="ZZT-803", thumb_urls=[bare + "?u=x"])
    discarded = await repo.upsert_metadata(number="ZZT-804", thumb_urls=[bare])
    assert discarded.id is not None
    async with repo._write_session() as session:
        row = await session.get(Metadata, discarded.id)
        assert row is not None
        row.discarded_at = _AT
        session.add(row)
        await session.commit()

    assert await movie_targets(["bare-host-images"], repo, lineage, sources) == {found.id, poster.id}


@pytest.mark.asyncio
async def test_only_films_with_neither_jacket_nor_poster_but_a_listed_cover_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    raw: dict[str, dict[str, object]] = {"javtrailers": {"thumb_urls": ["https://img.invalid/a.jpg"]}}
    found = await repo.upsert_metadata(number="ZZT-811", raw=raw)
    await repo.upsert_metadata(number="ZZT-812", raw=raw, poster_urls=["https://img.invalid/a.jpg"])
    await repo.upsert_metadata(number="ZZT-813", raw=raw, thumb_urls=["https://img.invalid/a.jpg"])
    await repo.upsert_metadata(number="ZZT-814", raw={"javtrailers": {"thumb_urls": []}})

    assert await movie_targets(["portrait-cover-rescue"], repo, lineage, sources) == {found.id}


@pytest.mark.asyncio
async def test_only_films_with_mgstage_pages_are_recomputed_for_the_mgstage_version(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    live = await repo.upsert_metadata(number="ZZT-851", raw={"mgstage": {"number": "ZZT-851"}})
    archived = await repo.upsert_metadata(number="ZZT-852", raw={"wayback_mgstage": {"number": "ZZT-852"}})
    await repo.upsert_metadata(number="ZZT-853", raw={"dmm": {"number": "ZZT-853"}})
    assert await movie_targets(["mgstage-version-a08"], repo, lineage, sources) == {live.id, archived.id}


@pytest.mark.asyncio
async def test_only_reissue_pages_dropped_as_rescue_conflict_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    title = "架空の風俗紀行 VOL.5"

    def films(number: str, **page: object) -> dict[str, Any]:
        main = {"number": number, "title": title, "release": "2019-07-05", "runtime": 249, "studio": "甲社"}
        mark = {"state": "excluded", "reason": "rescue_conflict", "site": "javdb"}
        reissue = {**main, "title": f"【期間限定販売】{title}", "release": "2021-04-09", "studio": "乙社"}
        return {"dmm": main, "javbus": dict(main), "javdb": {**reissue, **page, "_identity": mark}}

    found = await repo.upsert_metadata(number="ZZT-861", raw=films("ZZT-861"))
    await repo.upsert_metadata(number="ZZT-862", raw=films("ZZT-862", runtime=120))  # 另一部片: 照旧排除
    assert await movie_targets(["rescue-reissue-page"], repo, lineage, sources) == {found.id}


@pytest.mark.asyncio
async def test_only_films_with_marks_lacking_a_reason_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers

    async def film(number: str, **mark: object) -> int:
        snapshot: dict[str, object] = {"number": number}
        if mark:
            snapshot["_identity"] = mark
        meta = await repo.upsert_metadata(number=number, raw={"avbase": snapshot})
        assert meta.id is not None
        return meta.id

    excluded = await film("ZZT-031", state="excluded", dimensions=["date"])
    held = await film("ZZT-032", state="held")
    await film("ZZT-033", state="excluded", reason="rescue_conflict")
    await film("ZZT-034", state="excluded", basis="user_witness")
    await film("ZZT-035", state="disputed")
    await film("ZZT-036")
    assert await movie_targets(["legacy-identity-marks"], repo, lineage, sources) == {excluded, held}


@pytest.mark.asyncio
async def test_only_rows_stuck_on_identity_marks_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    cases: tuple[tuple[str, store_api.Status, str], ...] = (
        ("ZZT-041", "differs", "采用后快照身份标记仍没改: avbase"),
        ("ZZT-042", "differs", "采用后仍是原值: title"),
        ("ZZT-043", "same", "采用后快照身份标记仍没改: avbase"),
    )
    ids: list[int] = []
    for number, status, note in cases:
        meta = await repo.upsert_metadata(number=number)
        assert meta.id is not None
        ids.append(meta.id)
        row = store_api.result_row(run_id="r", metadata_id=meta.id, number=number, variant="", status=status)
        await store_api.save_results(lineage, [row], note=note)
    assert await movie_targets(["identity-marks-cleared"], repo, lineage, sources) == {ids[0]}


@pytest.mark.asyncio
async def test_an_empty_target_set_still_moves_the_chain_on(
    repo: Repository, layers: tuple[LineageStore, SourcesStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """一部受影响的都没有: 重算任务照排、照做完, 登记照记, 不会每次启动再排."""
    lineage, sources = layers
    await lineage.connection()  # 正式库里第二层早就建好了; 没建时不记重跑
    await repo.upsert_metadata(number="ZZT-001")
    changes = (_movie_rule("lineage-sources"),)
    rerun = FacetRuleRerun(repo, lambda: lineage, changes, get_sources=lambda: sources)
    await rerun.queue()
    [task] = await repo.find_tasks(task_types=[TaskType.RECOMPUTE])
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == task.id and claimed.id is not None
    await repo.complete_task(claimed.id, {"total": 0})
    await rerun.on_groups([])
    assert await rerun_rule_ids(lineage) == {"lineage-sources"}
    assert await repo.count_tasks(task_types=[TaskType.RECOMPUTE]) == 1


@pytest.mark.asyncio
async def test_only_affected_actors_are_queued(repo: Repository, layers: tuple[LineageStore, SourcesStore]) -> None:
    """作品表被截断的、编号与别人相同的才排; 混着一条影响全体的登记时照旧全排."""
    lineage, _ = layers
    capped = {"name": "甲", "film_numbers": [f"AAA-{i:03d}" for i in range(OLD_FILM_LIST_CAP)], "films_complete": False}
    ids = await _actors(
        repo,
        {"minnano": {"name": "甲"}, "sougouwiki": capped},
        # 「错号（正号）」存的时候拆成两个番号, 被截断的会多于旧上限
        {"minnano": {"name": "乙"}, "avwiki_perfect": {**capped, "film_numbers": [*capped["film_numbers"], "B-1"]}},
        {"minnano": {"name": "丙", "provider_ids": {"minnano": "901"}}},
        {"minnano": {"name": "丁", "provider_ids": {"minnano": "901"}}},
        {"minnano": {"name": "戊", "provider_ids": {"minnano": "902"}}},
    )
    films, shared = _actor_rule("actor-films-cap"), _actor_rule("PR429-actor-shared-id")

    async def queued(*changes: RuleChange) -> list[int]:
        rerun = FacetRuleRerun(repo, lambda: lineage, changes)
        picked: list[int] = []

        async def note(rule_ids: object, actor_ids: list[int]) -> _ActorStep:
            picked.extend(actor_ids)
            return _ActorStep(blocks=True, group_id=1)

        rerun._queue_actors = note  # type: ignore[method-assign, assignment]
        await rerun._advance_actors(lineage, changes)
        return sorted(picked)

    assert await queued(films) == sorted(ids[:2])
    assert await queued(shared) == sorted(ids[2:4])
    assert await queued(films, shared) == sorted(ids[:4])
    assert await queued(films, _actor_rule("A9", affected_only=False)) == sorted(ids)
    assert await repo.rerun_active([ACTOR_RERUN_SOURCE]) is False


@pytest.mark.asyncio
async def test_only_actors_whose_tagline_is_not_an_introduction_are_picked(repo: Repository) -> None:
    ids = await _actors(repo, {}, {}, {}, {})
    for actor_id, tagline in zip(ids, ["RIMA", "2014", "日本のAV女優"], strict=False):
        await repo.update_actor(actor_id, tagline=tagline)
    await repo.update_actor(ids[3], mode=WriteMode.MANUAL, tagline="MEW")  # 手填的锁着, 不挑

    assert await actor_targets(["actor-name-tagline"], repo, ids) == ids[:2]


@pytest.mark.asyncio
async def test_failed_actors_are_retried_even_after_their_list_was_reparsed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """重新解析先落库、随后刮削失败的: 她已不算被截断, 下次启动仍要重试, 不能当成做完."""
    lineage, _ = layers
    await lineage.connection()
    films = [f"AAA-{i:03d}" for i in range(OLD_FILM_LIST_CAP)]

    def raw(complete: bool) -> dict[str, Any]:
        return {"minnano": {"name": "甲"}, "sougouwiki": {"film_numbers": films, "films_complete": complete}}

    ids = await _actors(repo, *(raw(False) for _ in range(12)))
    changes = (_actor_rule("actor-films-cap"),)
    first = await FacetRuleRerun(repo, lambda: lineage, changes).queue()
    assert first is not None
    await _run_actors(repo, first, set(ids[2:]))
    for actor_id in ids:
        await repo.update_actor(actor_id, raw=raw(True))
    again = await FacetRuleRerun(repo, lambda: lineage, changes).queue()  # 下次启动
    assert again is not None and again != first
    assert sorted(int(t.payload["actor_id"]) for t in await repo.find_tasks(group_id=again)) == sorted(ids[2:])
    assert await rerun_rule_ids(lineage) == set()


@pytest.mark.asyncio
async def test_a_recorded_narrowed_rule_leaves_nothing_waiting(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """不受影响的片没有重算过: 记完以后不能还数成「没按它重跑」, 也不当作按旧规则处理过."""
    lineage, _ = layers
    await repo.upsert_metadata(number="ZZT-001")
    rule = _movie_rule("lineage-sources")
    (before,) = await rule_change_statuses(repo, lineage, (rule,))
    assert before.pending == 1
    await mark_rerun(lineage, [rule.id], run_id="r", task_id=None)
    (after,) = await rule_change_statuses(repo, lineage, (rule,))
    assert (after.total, after.pending) == (1, 0)
    assert processed_before_latest_rule("actor", None, (_actor_rule("actor-films-cap"),)) is False


@pytest.mark.asyncio
async def test_refetch_waits_without_scanning_while_the_previous_one_runs(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    rerun = FacetRuleRerun(repo, lambda: None)
    scan = AsyncMock(return_value=[])
    monkeypatch.setattr(rerun, "_films_weakly_cast", scan)
    monkeypatch.setattr(repo, "rerun_active", AsyncMock(return_value=True))
    assert await rerun._queue_refetch({"weak-cast"}) is False
    scan.assert_not_awaited()


@pytest.mark.asyncio
async def test_forced_refetch_does_not_force_the_sites_asked_for_a_weak_cast(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一部片既要强制重取一站、又要补问名单: 只有前一站作废旧答复."""
    from amane.parsing import ContentType

    film = ("ZZT-001", ContentType.CENSORED, "")
    rerun = FacetRuleRerun(repo, lambda: None)
    monkeypatch.setattr(rerun, "_films_weakly_cast", AsyncMock(return_value=[film]))
    monkeypatch.setattr(repo, "films_waiting_for_cast_list", AsyncMock(return_value=[film]))
    assert await rerun._queue_refetch({"weak-cast", "PR425-cast2"})
    [task] = await repo.rerun_tasks(REFETCH_SOURCE)
    assert task.payload["fresh_sites"] == ["sougouwiki_film"]
    assert set(task.payload["only_sites"]) > {"sougouwiki_film"}


@pytest.mark.asyncio
async def test_rerun_gaps_takes_merged_wiki_pages_and_unadopted_differences(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """两页原页的素人百科快照与还是「有差异」的片; 只差打码裁决的不在内 (由模型补算处理)."""
    lineage, sources = layers
    rows_ = [await repo.upsert_metadata(number=f"ZZT-10{i}") for i in range(5)]
    two, one, differs, needs_model, same = [m.id for m in rows_ if m.id is not None]
    conn = await sources.connection()
    for film, urls in ((two, ("a", "b")), (one, ("a",))):
        cursor = await conn.execute(
            "INSERT INTO snapshots (subject_kind, subject_key, metadata_id, site_key, payload_sha256, payload, "
            "fetched_at, created_at, code_version) VALUES ('movie', ?, ?, 'sougouwiki_film', 'h', x'00', 't', 't', 'v')",
            (f"K{film}", film),
        )
        for url in urls:
            await conn.execute(
                "INSERT INTO page_fetches (snapshot_id, url, fetched_at, created_at, code_version) "
                "VALUES (?, ?, 't', 't', 'v')",
                (cursor.lastrowid, url),
            )
    await conn.commit()
    cases: list[tuple[int, store_api.Status]] = [(differs, "differs"), (needs_model, "needs_model"), (same, "same")]
    rows = [
        store_api.result_row(run_id="r", metadata_id=film, number="X", variant="", status=status)
        for film, status in cases
    ]
    rows[1]["needs_model"] = '["adjudicate:unmask"]'
    await store_api.save_results(lineage, rows)

    assert await movie_targets(["rerun-gaps"], repo, lineage, sources) == {two, differs}
    await _discard(repo, differs)
    assert await movie_targets(["rerun-gaps"], repo, lineage, sources) == {two}  # 弃置的片重算不碰, 不再挑
    with pytest.raises(RuntimeError, match="来源库未就绪"):
        await movie_targets(["rerun-gaps"], repo, lineage, None)
    assert await store_api.translation_pending_movie_ids(lineage) == {needs_model}


@pytest.mark.asyncio
async def test_unread_costar_pages_are_the_ones_the_cast_rules_use(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """演员页列了库里的片、她不在名单里或只凭资料页补进去, 而快照没解析过共演者: 才补取; 影片范围是她列的那些片."""
    lineage, sources = layers
    films = [await repo.upsert_metadata(number=f"ZZT-20{i}") for i in range(6)]
    ids = [m.id for m in films if m.id is not None]

    def page(i: int, **extra: Any) -> dict[str, Any]:
        return {"sougouwiki": {"name": "x", "film_numbers": [f"ZZT-20{i}"], **extra}}

    raws = [
        page(0),  # 不在名单里
        page(1),  # 只凭资料页补进去的
        page(2),  # 名单本来就有她
        page(3, film_costars_read=True),  # 解析过, 页面没写
        page(4, film_costars={"ZZT-204": ["别人"]}),
        page(5),  # 身份没采用
    ]
    actors = await _actors(repo, *raws)
    async with repo._write_session() as session:
        for i, actor_id in enumerate(actors):
            status = "foreign" if i == 5 else "accepted"
            session.add(ActorIdentityRecord(actor_id=actor_id, site="sougouwiki", evidence="confirmed", status=status))
        for i in (1, 2):
            session.add(MetadataActor(metadata_id=ids[i], actor_id=actors[i]))
        name = "虚构1"
        session.add(CostarRecord(metadata_id=ids[1], name=name, status=CostarStatus.ADOPTED, reason="actor_pages"))
        await session.commit()

    assert set(await actor_targets(["actor-page-costars"], repo, actors)) == set(actors[:2])
    assert await movie_targets(["rerun-gaps"], repo, lineage, sources) == {ids[0], ids[1], ids[3], ids[4]}


@pytest.mark.asyncio
async def test_actors_with_namesake_pages_or_lookalike_credits_are_picked(repo: Repository) -> None:
    hers = {"name": "虚構0", "birthday": "1990-08-19"}
    other = {"name": "虚偽叶", "birthday": "1988-12-24"}
    listed = {**other, "aliases": ["虚構1"]}
    ids = await _actors(
        repo,
        {"minnano": hers, "wikipedia": hers, "javstash": other},
        {"minnano": {**hers, "name": "虚構1"}, "wikipedia": {**hers, "name": "虚構1"}, "javstash": listed},
        {"minnano": {"name": "虚構2"}},
    )
    for actor_id in ids[:2]:
        await repo.replace_actor_identity_records(
            actor_id,
            [
                ActorIdentityDraft(site, evidence, "accepted", 0, 0, "", {}, None)
                for site, evidence in (("minnano", "confirmed"), ("wikipedia", "confirmed"), ("javstash", "none"))
            ],
        )
    raw = {"avbase": _cast("虚那りく写"), "avwiki": _cast("虚那りく写")}
    await repo.upsert_metadata(number="ZZT-040", actors=["虚那りく子"], raw=raw)
    await repo.upsert_metadata(number="ZZT-041", actors=["虚那りく写"])
    [lookalike] = await repo.get_actors_by_names(["虚那りく子"])
    assert lookalike.id is not None
    pick = ACTOR_TARGETS["actor-namesake-body"]
    assert await pick(repo, [*ids, lookalike.id]) == {ids[0], lookalike.id}


@pytest.mark.asyncio
async def test_only_actors_whose_birthday_evidence_changes_are_rerun(repo: Repository) -> None:
    """(fork) 占位只被 wikipedia 认出: 别的站写着这一天的都要重算 (单独一页、同月日不同年份的也受影响)."""
    day = "1990-01-01"
    ids = [
        await _actor_with_pages(repo, name, pages)
        for name, pages in (
            ("虚那甲", {"minnano": day, "javstash": day}),
            ("虚那乙", {"minnano": day, "javstash": "1990-03-05"}),
            ("虚那丙", {"wikipedia": day, "minnano": day}),
            ("虚那丁", {"javstash": day}),
        )
    ]
    await repo.replace_birthday_placeholders([PlaceholderEntry("wikipedia", "month_day", "01-01", 28, 1900, 5.2)])
    pick = ACTOR_TARGETS["actor-shared-placeholder-birthday"]
    # 只要有一页写着只被别站认出的占位日期就算; wikidata 那类本站认出的不算
    assert await pick(repo, ids) == set(ids)


@pytest.mark.asyncio
async def test_only_films_whose_mention_verdict_changes_are_rerun(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    films = [
        await repo.upsert_metadata(number="ZZT-050", actors=["白石花"]),
        await repo.upsert_metadata(number="ZZT-051", actors=["白石花"]),
    ]
    page = {"film_numbers": [], "film_costars": {"ZZT-050": ["大白石花子"], "ZZT-051": ["白石花"]}}
    async with repo._write_session() as session:
        session.add(Actor(name="页主", raw={"sougouwiki": page}))
        await session.commit()

    assert await movie_targets(["cast-mention-whole-name"], repo, lineage, sources) == {films[0].id}


@pytest.mark.asyncio
async def test_actors_using_someone_elses_page_through_its_id_are_picked(repo: Repository) -> None:
    hers = {"name": "虚構0", "birthday": "1986-12-11"}
    page = {"name": "虚偽叶", "birthday": "1995-06-15"}
    same = {"name": "虚構1", "birthday": "1986-12-11"}
    ids = await _actors(
        repo,
        {"minnano": hers, "javstash": hers, "tmdb": page},
        {"minnano": same, "javstash": same, "tmdb": {**page, "birthday": "1986-12-11"}},
        {"tmdb": page},
    )
    for actor_id, claims in ((ids[0], [ids[2]]), (ids[1], [])):
        await repo.replace_actor_identity_records(
            actor_id,
            [
                ActorIdentityDraft(site, "confirmed", "accepted", 0, 0, "", detail, None)
                for site, detail in (
                    ("minnano", {}),
                    ("javstash", {}),
                    ("tmdb", {"chain": "page_id", "page_claims": claims}),
                )
            ],
        )
    assert await ACTOR_TARGETS["actor-page-id-owner"](repo, ids) == {ids[0]}


@pytest.mark.asyncio
async def test_films_still_waiting_for_an_image_redo(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    for number, note in (("ZZT-031", "采用后等重做图片: thumb_urls"), ("ZZT-032", "采用后仍是原值: title")):
        meta = await repo.upsert_metadata(number=number)
        assert meta.id is not None
        row = store_api.result_row(
            run_id="r",
            metadata_id=meta.id,
            number=number,
            variant="",
            status="differs",
            comparison=store_api.Comparison(status="differs"),
        )
        await store_api.save_results(lineage, [row], note=note)
    waiting = await repo.get_metadata_by_number("ZZT-031")
    assert waiting is not None
    assert await movie_targets(["image-redo-wait"], repo, lineage, sources) == {waiting.id}


@pytest.mark.asyncio
async def test_films_translated_from_a_voided_restore(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    conn = await lineage.connection()
    old, now = "改正前の集合地点は駅前です。", "■集合地点は駅前です。"

    async def film(number: str, translated_from: str) -> int:
        meta = await repo.upsert_metadata(number=number, plot="库里的译文")
        assert meta.id is not None
        for restored in (old, now):
            record = FieldUnmask(field=MetadataField.PLOT, original=now, restored=restored, spans=[])
            await repo.record_unmask(meta.id, [record])
        row = {
            "judgment_id": 1,
            "metadata_id": meta.id,
            "number": number,
            "variant": "",
            "field": "plot",
            "item_index": 0,
            "input_sha256": hashlib.sha256(translated_from.encode("utf-8")).hexdigest(),
            "output": "库里的译文",
        }
        await ao.append_rows(
            conn, TRANSLATIONS, [row], key_columns=("number", "variant", "field"), source="test", decided_by="system"
        )
        return meta.id

    stale = await film("ZZT-041", old)
    await film("ZZT-042", now)
    assert await movie_targets(["plot-voided-restore"], repo, lineage, sources) == {stale}


@pytest.mark.asyncio
async def test_actors_whose_wiki_overview_carries_a_template_error_are_picked(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    notice = "参数所指定的目标页面不存在，建议更正。\n\n正文。"
    actors = await _actors(repo, {"wikipedia": {"overview": notice}}, {"wikipedia": {"overview": "正文。"}})
    assert await actor_targets(["actor-alias-page-fill"], repo, actors) == [actors[0]]


@pytest.mark.asyncio
async def test_narrowed_actor_rules_ignore_when_she_was_last_processed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """受影响的演员刚被别的任务碰过 (只补一个站) 仍要排; 排过并做完的不重排, 记完成."""
    lineage, _ = layers
    await lineage.connection()
    films = [f"AAA-{i:03d}" for i in range(OLD_FILM_LIST_CAP)]
    capped = {"name": "甲", "film_numbers": films, "films_complete": False}
    ids = await _actors(
        repo,
        {"minnano": {"name": "甲"}, "sougouwiki": capped},
        {"minnano": {"name": "乙"}, "avwiki_perfect": capped},
        # 现行上限 (1000) 截断的长表不归这条登记
        {"minnano": {"name": "丙"}, "sougouwiki": {**capped, "film_numbers": [f"BBB-{i:04d}" for i in range(1000)]}},
    )
    async with repo._write_session() as session:  # 装上新版以后刚被别的任务处理过
        for actor_id in ids:
            actor = await session.get(Actor, actor_id)
            assert actor is not None
            actor.last_scraped_at = datetime(2030, 1, 1, tzinfo=UTC)
            session.add(actor)
        await session.commit()
    changes = (_actor_rule("actor-films-cap-rest"),)

    group = await FacetRuleRerun(repo, lambda: lineage, changes).queue()

    assert group is not None
    assert [int(t.payload["actor_id"]) for t in await repo.find_tasks(group_id=group)] == ids[:1]  # 只管素人百科
    await _run_actors(repo, group, set())
    assert await FacetRuleRerun(repo, lambda: lineage, changes).queue() is None  # 条数还是 200, 不再排
    assert await rerun_rule_ids(lineage) == {"actor-films-cap-rest"}


@pytest.mark.asyncio
async def test_films_whose_masks_the_new_unmask_rules_judge_differently(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """旧的「没有能填的词」保留项、单一候选的「全库没见过」待审项、切开打码段、新词、跨段填词能对上的片; 别的片不挑."""
    lineage, sources = layers

    def span(reason: str, options: Sequence[str] = ()) -> UnmaskSpan:
        status = UnmaskStatus.REVIEW if options else UnmaskStatus.KEPT
        return UnmaskSpan(start=0, end=1, masked="●", context="●", status=status, reason=reason, options=list(options))

    cases = [
        ("取れ●い", span(UNRECOGNIZED_UNKNOWN)),
        ("ル●ン", span(UNSEEN_REASON, ["イ"])),
        ("章 凌●×", span("x")),
        ("W Ma○ko Device", span("x")),
        ("人●売●の", span("x")),
        ("欲情して●い", span("").model_copy(update={"fill": "幼", "method": "lexicon"})),
        ("痴●電車", span("x")),
        ("お●い顔", span("").model_copy(update={"fill": "幼", "method": "source"})),
        ("人妻×ギャル", span("x")),
        ("ル●ン", span(UNSEEN_REASON, ["イ", "ウ"])),
    ]
    ids: list[int] = []
    for i, (original, item) in enumerate(cases):
        meta = await repo.upsert_metadata(number=f"ZZT-30{i}")
        assert meta.id is not None
        record = FieldUnmask(field=MetadataField.TITLE, original=original, restored=original, spans=[item])
        await repo.record_unmask(meta.id, [record])
        ids.append(meta.id)

    assert await movie_targets(["unmask-review"], repo, lineage, sources) == set(ids[:6])
    # 只挑有要问模型的待审处的片.
    assert await movie_targets(["unmask-option-scores"], repo, lineage, sources) == {ids[9]}


@pytest.mark.asyncio
async def test_films_with_masks_that_have_no_usable_candidate(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(Q568) 没有任何候选、词表只给出盖不住紧挨汉字的一个候选、模型已把候选都否掉的待审处: 现在问模型是不是审查打码; 别的不挑."""
    lineage, sources = layers
    review = UnmaskStatus.REVIEW

    def span(status: UnmaskStatus, reason: str, options: Sequence[str] = (), **extra: Any) -> UnmaskSpan:
        return UnmaskSpan(
            start=1, end=2, masked="●", context="", status=status, reason=reason, options=list(options), **extra
        )

    cases = [
        ("菅●穂", span(review, UNRECOGNIZED_PENDING)),
        ("業●ス", span(review, ORPHAN_REASON, ["犯"])),
        ("石●さ", span(review, "词表里不止一个词能填", ["幼", "犯"], scores={"幼": 0.02, "犯": 0.0})),
        ("女●生", span(review, "词表里不止一个词能填", ["中", "校"])),
        ("女●生", span(review, "词表里不止一个词能填", ["中", "校"], scores={"中": 0.3, "校": 0.1})),
        ("取●い", span(UnmaskStatus.KEPT, UNRECOGNIZED_GENERIC)),
        ("菅●穂", span(review, UNRECOGNIZED_PENDING, sources={"dmm": "美"})),
    ]
    ids: list[int] = []
    for i, (original, item) in enumerate(cases):
        meta = await repo.upsert_metadata(number=f"ZZK-56{i}")
        assert meta.id is not None
        record = FieldUnmask(field=MetadataField.PLOT, original=original, restored=original, spans=[item])
        await repo.record_unmask(meta.id, [record])
        ids.append(meta.id)

    assert await movie_targets(["unmask-keep-exit"], repo, lineage, sources) == set(ids[:3])


@pytest.mark.asyncio
async def test_films_whose_masked_series_has_unequal_plain_text(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(Q524) 当泛指占位保留的 ●●, 同片别的来源在这处写了字数不同的明文: 非官方站给的进审核, 官方站 (prestige、mgstage) 给的直接
    取用, 各归一条登记; 没有别的来源、来源写法对不上的都不挑."""
    lineage, sources = layers
    masked = "●●は、僕達の性処理ペット。"
    plain = "女子マネージャーは、僕達の性処理ペット。"
    raws: list[dict[str, dict[str, object]]] = [
        {"dmm": {"series": masked}, "javbus": {"series": plain}},
        {"dmm": {"series": masked}},
        {"dmm": {"series": masked}, "prestige": {"series": "別のシリーズ"}},
        {"dmm": {"series": masked}, "mgstage": {"series": plain}},
        {"dmm": {"series": masked, "series_id": "212426"}},
    ]
    ids: list[int] = []
    for i, raw in enumerate(raws):
        meta = await repo.upsert_metadata(number=f"ZZK-52{i}", series=masked, raw=raw, field_sources={"series": "dmm"})
        assert meta.id is not None
        restored, spans = unmask_text(masked, {}, UnmaskOptions())
        assert spans[0].reason == UNRECOGNIZED_GENERIC
        record = FieldUnmask(field=MetadataField.SERIES, original=masked, restored=restored, spans=spans)
        await repo.record_unmask(meta.id, [record])
        ids.append(meta.id)

    assert await movie_targets(["unmask-unequal-source"], repo, lineage, sources) == {ids[0]}
    assert await movie_targets(["unmask-official-series"], repo, lineage, sources) == {ids[3]}

    # 同一 DMM 系列号的系列目录记了 mgstage 系列名: 同片没有明文的也挑 (A-32, 用户 12-31)
    series = (await repo.list_series_without_catalog())[0]
    catalog = await repo.link_series_catalog(series.id, "212426", masked)
    assert catalog.id is not None
    await repo.set_series_catalog_mgstage(catalog.id, f"{plain}_0")
    assert await repo.series_catalog_mgstage_name("212426") == plain
    assert await movie_targets(["unmask-official-series"], repo, lineage, sources) == {ids[3], ids[4]}


@pytest.mark.asyncio
async def test_films_with_never_asked_pending_masks(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """(Q406 追加) 待审、没有候选、没有来源写法、模型没打过分的「判不出」处: 挑; 模型打过分或有候选的不挑."""
    lineage, sources = layers

    def span(status: UnmaskStatus, reason: str, options: Sequence[str] = (), **extra: Any) -> UnmaskSpan:
        return UnmaskSpan(
            start=1, end=2, masked="●", context="", status=status, reason=reason, options=list(options), **extra
        )

    spans = [
        span(UnmaskStatus.REVIEW, UNRECOGNIZED_PENDING),
        span(UnmaskStatus.REVIEW, UNRECOGNIZED_PENDING, scores={"保留原样": 0.1}),
        span(UnmaskStatus.REVIEW, UNRECOGNIZED_PENDING, ["子"]),
        span(UnmaskStatus.KEPT, UNRECOGNIZED_GENERIC),
    ]
    ids: list[int] = []
    for i, item in enumerate(spans):
        meta = await repo.upsert_metadata(number=f"ZZK-40{i}", title="女●生")
        assert meta.id is not None
        record = FieldUnmask(field=MetadataField.TITLE, original="女●生", restored="女●生", spans=[item])
        await repo.record_unmask(meta.id, [record])
        ids.append(meta.id)

    assert await movie_targets(["unmask-pending-reask"], repo, lineage, sources) == {ids[0]}


async def _discard(repo: Repository, metadata_id: int) -> None:
    async with repo._write_session() as session:
        film = await session.get(Metadata, metadata_id)
        assert film is not None
        film.discarded_at = datetime.now(UTC)
        session.add(film)
        await session.commit()


async def _actor_with_pages(repo: Repository, name: str, birthdays: dict[str, str]) -> int:
    async with repo._write_session() as session:
        row = Actor(name=name, raw={site: {"name": name, "birthday": day} for site, day in birthdays.items()})
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


@pytest.mark.asyncio
async def test_early_day_and_pieced_measurement_targets(repo: Repository) -> None:
    async def add(name: str, birthday: str, triple: tuple[int, int, int], pages: dict[str, Any]) -> int:
        async with repo._write_session() as session:
            row = Actor(name=name, raw=pages, birthday=birthday, bust=triple[0], waist=triple[1], hip=triple[2])
            session.add(row)
            await session.commit()
            await session.refresh(row)
            assert row.id is not None
            return row.id

    size = {"bust": 90, "waist": 60, "hip": 85}
    early = await add(
        "虚那甲",
        "1990-01-18",
        (90, 60, 85),
        {"javdatabase": {"birthday": "1990-01-18", **size}, "minnano": {"birthday": "1990-01-19"}},
    )
    pieced = await add(
        "虚那乙",
        "1990-01-18",
        (92, 60, 85),
        {"minnano": {"birthday": "1990-01-18", **size}, "javdatabase": {"bust": 92, "waist": 58, "hip": 88}},
    )
    assert await ACTOR_TARGETS["actor-early-day-birthday"](repo, [early, pieced]) == {early}
    assert await ACTOR_TARGETS["actor-whole-measurement-set"](repo, [early, pieced]) == {pieced}


@pytest.mark.asyncio
async def test_actors_shown_under_a_label_alias_are_picked(repo: Repository) -> None:
    def basis(name: str) -> dict[str, object]:
        text = f"avbase 署名「{name}」只出现在 ZZL 一个厂牌的番号上, 可能是厂牌给的化名"
        return {"avbase": {"name": "架空本名", "current_name_basis": text}}

    # ``_actors`` 按序取名 ``虚构0``…: 第二位的化名不是展示名
    ids = await _actors(repo, basis("虚构0"), basis("架空化名"), {})
    assert await ACTOR_TARGETS["actor-namesake-merge"](repo, ids) == {ids[0]}


@pytest.mark.asyncio
async def test_actors_whose_avbase_page_has_another_name_are_picked(repo: Repository) -> None:
    def raw(*names: str) -> dict[str, object]:
        return {"avbase": {"name": names[0], "credited_names": dict.fromkeys(names, "")}}

    # ``_actors`` 按序取名 ``虚构0``…: 第二位只有自己的名字; 第三位是没有署名表的旧快照
    old = {"avbase": {"name": "虚构2", "aliases": ["架空新"]}}
    ids = await _actors(repo, raw("虚构0", "架空新"), raw("虚构1"), old, {})
    assert await ACTOR_TARGETS["actor-original-credit"](repo, ids) == {ids[0], ids[2]}


@pytest.mark.asyncio
async def test_generic_names_chained_to_another_person_are_picked(repo: Repository) -> None:
    names = ["かな", "架空全名"]
    await repo.upsert_metadata(number="ZZT-900", actors=names)
    found = {a.name: a.id for a in await repo.get_actors_by_names(names)}
    ids = [i for name in names if (i := found[name]) is not None]
    for actor_id, name in zip(ids, names, strict=True):
        other = {"name": "架空他人", "aliases": [name]}
        # javdb 是经链认下的页面: 它写着同一个主名也不替 avbase 页作证
        await repo.update_actor(actor_id, raw={"minnano": {"name": name}, "avbase": other, "javdb": other})
    for actor_id in ids:  # 第二位是全名, 不算
        await repo.replace_actor_identity_records(
            actor_id,
            [
                ActorIdentityDraft("minnano", "confirmed", "accepted", 0, 0, "", {}, None),
                ActorIdentityDraft("javdb", "confirmed", "accepted", 3, 30, "", {"chain": "films"}, None),
                ActorIdentityDraft(
                    "avbase", "confirmed", "accepted", 3, 30, "", {"chain": "films", "zero_overlap": True}, None
                ),
            ],
        )
    assert await ACTOR_TARGETS["actor-generic-chain"](repo, ids) == {ids[0]}


@pytest.mark.asyncio
async def test_links_with_no_recorded_origin_are_recomputed(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """来源记录重记: 链接 / 站内编号来源不明的算, 快照找不到的也算, 都对得上的不算."""
    lineage, sources = layers
    metadata_id = await _first_scrape(repo, resource_store)
    conn = await lineage.connection()
    await conn.execute("UPDATE field_values SET origin = 'site' WHERE origin = 'unsourced'")
    await conn.commit()
    assert await movie_targets(["lineage-resync"], repo, lineage, sources) == set()

    await conn.execute(  # 样本片没有详情页链接: 把一行现行取值改成来源不明的链接
        "UPDATE field_values SET field = 'source_urls', item_group = 'wayback_official', origin = 'unsourced', "
        "payload_sha256 = NULL WHERE id = (SELECT MAX(id) FROM field_values WHERE superseded_by IS NULL)"
    )
    await conn.commit()
    assert await movie_targets(["lineage-resync"], repo, lineage, sources) == {metadata_id}


@pytest.mark.asyncio
async def test_actors_confirmed_by_film_side_evidence_are_picked(repo: Repository) -> None:
    """(fork) 采用着的记录里有 ``cast_name`` 的重跑; 作品重合认下的与没采用的不算."""
    ids = await _actors(repo, {}, {}, {})
    cast: dict[str, object] = {"cast_name": "架空旧名"}
    for actor_id, status, detail in zip(
        ids,
        ("accepted", "accepted", "foreign"),
        (cast, dict[str, object](matched_numbers=["zzt900"]), cast),
        strict=True,
    ):
        await repo.replace_actor_identity_records(
            actor_id, [ActorIdentityDraft("minnano", "confirmed", status, 1, 0, "", detail, None)]
        )
    assert await ACTOR_TARGETS["actor-cast-evidence"](repo, ids) == {ids[0]}


@pytest.mark.asyncio
async def test_only_actors_with_a_held_page_that_lists_works_are_rerun_for_the_sole_source_rule(
    repo: Repository,
) -> None:
    """(fork) 单一来源口径改了的只会改到还在待审、且页面列了作品的那些."""
    ids = [await _actor_with_pages(repo, name, {}) for name in ("虚那甲", "虚那乙", "虚那丙")]
    for actor_id, status, listed in zip(ids, ("held", "held", "accepted"), (3, 0, 3), strict=True):
        await repo.replace_actor_identity_records(
            actor_id, [ActorIdentityDraft("minnano", "none", status, 0, listed, "", {}, None)]
        )
    assert await ACTOR_TARGETS["actor-sole-source-profile"](repo, ids) == {ids[0]}


@pytest.mark.asyncio
async def test_nfo_sourced_tags_are_the_only_ones_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    old = await repo.upsert_metadata(number="ZZT-001", tags=["剧情"], field_sources={"tags": "local_nfo"})
    await repo.upsert_metadata(number="ZZT-002", tags=["剧情"], field_sources={"tags": "r18dev:jp"})
    await repo.upsert_metadata(number="ZZT-003", plot="旧", field_sources={"plot": "local_nfo"})
    assert await movie_targets(["nfo-tags-unused"], repo, lineage, sources) == {old.id}


@pytest.mark.asyncio
async def test_sourced_from_matches_any_item_of_a_multi_source_value(repo: Repository) -> None:
    """``field_sources`` 的值可以是逗号分隔的多来源 ("a,b"): 任一项是这个站 (含带语言后缀) 就算."""
    ids: dict[str, int] = {}
    for number, source in (
        ("ZZT-951", "local_nfo"),
        ("ZZT-952", "local_nfo:ja"),
        ("ZZT-953", "avbase,local_nfo"),
        ("ZZT-954", "local_nfo:ja,avbase"),
        ("ZZT-955", "avbase,local_nfo:zh"),
        ("ZZT-956", "avbase"),
        ("ZZT-957", "localxnfo,xlocal_nfo"),
    ):
        meta = await repo.upsert_metadata(number=number, field_sources={"actors": source})
        assert meta.id is not None
        ids[number] = meta.id

    found = await repo.metadata_ids_sourced_from("local_nfo")
    assert found == {ids[f"ZZT-95{i}"] for i in range(1, 6)}
    assert await repo.metadata_ids_sourced_from("local_nfo", "tags") == set()


@pytest.mark.asyncio
async def test_hd_cover_films_are_split_by_whether_a_candidate_is_already_cached(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """高清候选都下过的归一组; 还有没下过的归另一组; 现用已是高清图、别的高清候选没下过的两组都不进 (下了也换不掉)."""
    lineage, sources = layers
    pics = "https://pics.dmm.co.jp/mono/movie/zzt/zztpl.jpg"
    aws = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/{}/pl.jpg"
    other = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/{}/pl.jpg"

    async def film(number: str, *urls: str, cached: Sequence[str] = ()) -> int:
        meta = await repo.upsert_metadata(number=number, thumb_urls=list(urls))
        assert meta.id is not None
        async with repo._write_session() as session:
            session.add_all(Resource(url=url, file_path=f"{number}/{i}.jpg") for i, url in enumerate(cached))
            await session.commit()
        return meta.id

    cached = await film("ZZT-851", pics, aws.format("a"), cached=[aws.format("a")])
    missing = await film("ZZT-852", pics, aws.format("b"))
    revert = await film("ZZT-853", aws.format("c"), pics, cached=[aws.format("c")])
    await film("ZZT-854", aws.format("d"), pics, other.format("d"), cached=[aws.format("d")])
    await film("ZZT-855", pics)  # 没有高清候选
    await film("ZZT-856", aws.format("e"))  # 没有 DMM 普通图
    partly = await film("ZZT-857", pics, aws.format("f"), other.format("f"), cached=[aws.format("f")])

    assert await movie_targets(["cover-hd-first"], repo, lineage, sources) == {cached, revert}
    assert await movie_targets(["cover-hd-first-download"], repo, lineage, sources) == {missing, partly}


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["sources.db", "raw-pages.db"])
@pytest.mark.parametrize("rule", ["lineage-sources", "rerun-gaps"])
async def test_film_rules_are_not_picked_when_a_source_database_is_unopenable(
    repo: Repository, layers: tuple[LineageStore, SourcesStore], tmp_path: Path, broken: str, rule: str
) -> None:
    lineage, _ = layers
    folder = tmp_path / "broken"
    folder.mkdir()
    (folder / broken).write_bytes(b"not a database " * 100)
    pages = RawPageStore(folder / "raw-pages.db")
    store = SourcesStore(folder / "sources.db", pages)
    try:
        with pytest.raises(RuntimeError, match=broken):  # 抛出 = 登记不记完成
            await movie_targets([rule], repo, lineage, store)
    finally:
        await store.close()
        await pages.close()


@pytest.mark.asyncio
async def test_only_given_credits_with_two_full_lists_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    short = {"dmm": _cast("ほのか")}
    two = {"avbase": _cast("辻井ほのか"), "sougouwiki_film": _cast("辻井ほのか")}
    hit = await repo.upsert_metadata(number="ZZT-950", actors=["ほのか"], raw={**short, **two})
    await repo.upsert_metadata(number="ZZT-951", actors=["ほのか"], raw={**short, "avbase": _cast("辻井ほのか")})
    await repo.upsert_metadata(number="ZZT-952", actors=["ほのか"], raw={"dmm": _cast("辻井ほのか"), **two})
    await repo.upsert_metadata(number="ZZT-953", actors=["辻井ほのか"], raw={**short, **two})
    assert await movie_targets(["costar-given-full"], repo, lineage, sources) == {hit.id}


@pytest.mark.asyncio
async def test_pending_rows_with_group_notes_are_recomputed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    lineage, sources = layers
    noted = await repo.upsert_metadata(number="ZZT-960")
    clean = await repo.upsert_metadata(number="ZZT-961")
    assert noted.id is not None and clean.id is not None
    entry = {"status": "pending", "reason": "single_source", "sources": ["sougouwiki"], "groups": [], "written": {}}
    await repo.replace_costar_records(noted.id, [{**entry, "name": "ほか計2組8名"}])
    await repo.replace_costar_records(clean.id, [{**entry, "name": "名取美和子"}])
    assert await movie_targets(["costar-group-notes"], repo, lineage, sources) == {noted.id}


@pytest.mark.asyncio
async def test_catalog_cover_rule_waits_for_an_unreadable_source_store(
    repo: Repository, layers: tuple[LineageStore, SourcesStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """原文库打不开时不挑片、不记完成 (和同类的 DVD 编号规则一样)."""
    lineage, sources = layers

    async def broken(_: SourcesStore) -> str:
        return "raw-pages.db 打不开"

    monkeypatch.setattr("amane.handlers.actor_work_index.store_problem", broken)
    with pytest.raises(RuntimeError, match="来源库未就绪"):
        await movie_targets(["dmm-catalog-cover-cid"], repo, lineage, sources)


@pytest.mark.asyncio
async def test_echoed_translations_are_the_ones_redone(
    repo: Repository, layers: tuple[LineageStore, SourcesStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q480: 简介是原样吐回的原文、或有原样译文记录的片才重做; 不译标题的库里与原文相同的标题不算."""
    lineage, sources = layers
    hot = HotSettings()
    hot.llm.enabled = True
    monkeypatch.setattr(rule_targets, "llm_settings", lambda: hot.llm)
    text = "隣に住む人妻。"
    raw: dict[str, Any] = {"dmm": {"number": "ZZT-901", "title": text, "plot": text}}
    echoed = await repo.upsert_metadata(number="ZZT-901", title=text, plot="隣に住む人妻", raw=raw)
    await repo.upsert_metadata(number="ZZT-902", title=text, plot="住在隔壁的人妻。", raw=raw)
    recorded = await repo.upsert_metadata(number="ZZT-903", title=text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    row = {"metadata_id": recorded.id, "input_sha256": digest, "output": text, "output_sha256": digest}
    await lineage.record_translations("ZZT-903", "", "title", [row], source="test")

    assert await movie_targets(["translate-echo"], repo, lineage, sources) == {echoed.id, recorded.id}
    # (fork) 简介不翻译 (翻译关着或不在翻译字段里) 时不按简介挑; 有原样标题记录的照挑
    hot.llm.enabled = False
    assert await movie_targets(["translate-echo"], repo, lineage, sources) == {recorded.id}


@pytest.mark.asyncio
async def test_films_to_rerun_after_the_held_words_rule_was_dropped(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """留给人定的做法撤掉后要重算的片: 没拿到分数的待审处、清掉没作答记录后等重问的处, 以及规则填着字、现行规则在那处
    已经不给字的处 (改走「只露出一个假名」); 现行规则仍给字的不挑."""
    lineage, sources = layers
    weak, named = "お●な", "盗●映像"
    [now_weak] = unmask_text(weak, {}, UnmaskOptions())[1]
    [still] = unmask_text(named, {}, UnmaskOptions())[1]
    [many] = unmask_text("女子●生", {}, UnmaskOptions())[1]
    assert now_weak.method is None and still.method is not None and many.method is None
    scored = {"status": UnmaskStatus.REVIEW, "reason": ""}
    filled = {"status": UnmaskStatus.APPLIED, "method": UnmaskMethod.LEXICON, "fill": "x", "reason": ""}
    model_filled = {"status": UnmaskStatus.APPLIED, "method": UnmaskMethod.LLM, "fill": "撮"}
    cases = [
        (named, still, {"status": UnmaskStatus.REVIEW}),
        (named, still, {"status": UnmaskStatus.APPLIED, "method": UnmaskMethod.LLM, "reason": UNMASK_REASK_REASON}),
        (weak, now_weak, filled),
        (named, still, filled),
        (named, still, {"status": UnmaskStatus.REVIEW, "reason": "", "scores": {"中": 0.5}}),
        (named, still, {"status": UnmaskStatus.APPLIED, "method": UnmaskMethod.LLM, "reason": "大模型裁决: x"}),
        (named, still, {"status": UnmaskStatus.KEPT, "reason": ""}),
        # 从不问模型的待审处 (来源写法不一): 不挑
        (named, still, {"status": UnmaskStatus.REVIEW, "reason": "来源之间写法不一", "sources": {"dmm": "撮"}}),
        # 词表后来加了词、现在是多个候选: 不是这次撤掉的做法改的, 不挑
        ("女子●生", many, filled),
        # 旧记录里记下了分数、现行规则算作答的 (有唯一赢家): 挑
        (named, still, scored | {"model_reason": "我不能协助", "scores": {"撮": 0.9}}),
        # 只在门槛下才算没作答的 (分数低): 迁移不清、运行时不沿用, 要重问, 挑
        (named, still, scored | {"model_reason": "我不能协助", "scores": {"撮": 0.1}}),
        # 模型填着字、记下的答复按现行门槛算没作答的: 旧格式 (只有 reason / confidence) 与新格式都挑
        (named, still, model_filled | {"reason": "大模型裁决: 我不能协助", "confidence": 0.5}),
        (named, still, model_filled | {"reason": "大模型裁决: 按内容政策的考虑", "confidence": 0.1}),
        (named, still, model_filled | {"model_reason": "我不能协助", "scores": {"撮": 0.5}, "confidence": 0.5}),
        # 模型填着字、有把握的答复 (达到门槛): 不挑
        (named, still, model_filled | {"reason": "大模型裁决: 我不能协助", "confidence": 0.9}),
        (named, still, model_filled | {"reason": "大模型裁决: 按内容政策的考虑", "confidence": 0.3}),
    ]
    ids: list[int] = []
    for i, (value, span, update) in enumerate(cases):
        meta = await repo.upsert_metadata(number=f"ZZK-50{i}", title=value)
        assert meta.id is not None
        stored = span.model_copy(update={"scores": {}, **update})
        record = FieldUnmask(field=MetadataField.TITLE, original=value, restored=value, spans=[stored])
        await repo.record_unmask(meta.id, [record])
        ids.append(meta.id)

    assert "unmask-same-rules" in MOVIE_RULES_AFFECTED_ONLY
    assert await movie_targets(["unmask-same-rules"], repo, lineage, sources) == {*ids[:3], *ids[9:14]}


def test_a_filled_spot_the_weak_kana_exception_now_sends_through_same_film_evidence_is_picked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧「只露一个假名」的例外处以前直接给字, 现在改走同片证据 (EVIDENCE): 依据变了, 挑; 本来就走证据的不挑."""
    [base] = unmask_text("盗●映像", {}, UnmaskOptions())[1]
    lexicon_filled = base.model_copy(
        update={"method": UnmaskMethod.LEXICON, "status": UnmaskStatus.APPLIED, "fill": "撮"}
    )
    evidence_filled = lexicon_filled.model_copy(update={"method": UnmaskMethod.EVIDENCE})
    now = base.model_copy(update={"method": UnmaskMethod.EVIDENCE, "status": UnmaskStatus.REVIEW})
    monkeypatch.setattr(rule_targets, "unmask_value", lambda *_a, **_k: ("盗●映像", [now]))

    def film(span: Any) -> tuple[int, dict[str, Any], str | None, FieldUnmask]:
        record = FieldUnmask(field=MetadataField.TITLE, original="盗●映像", restored="盗●映像", spans=[span])
        return 1 if span is lexicon_filled else 2, {}, None, record

    found = rule_targets._no_longer_filled([film(lexicon_filled), film(evidence_filled)], UnmaskOptions())
    assert found == {1}
