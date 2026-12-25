"""重算与筛选 (真实 SQLite + 名单来源库): 判定落库、全量重算一致、片库筛选、不提示的标记不进响应."""

from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from amane.db.repository import Repository
from amane.performer_flag import service
from amane.performer_flag.filters import FlagFilterLevel, PerformerFlagFilter
from amane.performer_flag.kinds import CategoryBasis, ListSource, PerformerCategory, SourceActor, SourceWork
from amane.performer_flag.service import recompute
from amane.performer_flag.store import ListStore
from tests.loop_heartbeat import heartbeat

C = PerformerCategory

pytestmark = pytest.mark.asyncio(loop_scope="function")


def snap(*actors: str, tags: list[str] | None = None) -> dict[str, Any]:
    return {"actors": list(actors), "tags": tags or []}


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    s = ListStore(tmp_path / "performer-lists.db")
    await s.upsert_actors(
        [
            SourceActor(
                ListSource.NHPEDIA,
                "那々未",
                "那々未",
                ("那々未",),
                "https://seesaawiki.jp/nhpedia/d/x",
                categories=(C.NEWHALF,),
                bases=(CategoryBasis("nhpedia", "定义句", C.NEWHALF),),
            ),
            SourceActor(ListSource.AV_SOMURIE, "7", "ひな", ("ひな",), "https://main.av-somurie.xyz/category/hina/"),
        ]
    )
    await s.replace_works(
        ListSource.NHPEDIA,
        [SourceWork(ListSource.NHPEDIA, "那々未", "REAL-100", "real:100", "REAL-100", "u")],
        scope_actors=["那々未"],
    )
    yield s
    await s.close()


async def ids_of(repo: Repository, number: str) -> int:
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None and meta.id is not None
    return meta.id


async def seed(repo: Repository) -> None:
    await repo.upsert_metadata("REAL-100", actors=["那々未"], raw={"javbus": snap("那々未")})
    await repo.upsert_metadata("OTHR-001", actors=["那々未"], raw={"javbus": snap("那々未")})
    await repo.upsert_metadata("OLD-001", actors=["那々未"], raw={"local_nfo": snap("那々未")})
    await repo.upsert_metadata("DMM-001", raw={"dmm": snap(tags=["ニューハーフ"])})
    await repo.upsert_metadata("PLAIN-001", actors=["普通の人"], raw={"javbus": snap("普通の人")})
    await repo.upsert_metadata("HINA-001", actors=["ひな"], raw={"javbus": snap("ひな")})


async def test_recompute_writes_levels_and_respects_nfo_rule(repo: Repository, store: ListStore) -> None:
    await seed(repo)
    stats = await recompute(repo, store)
    flags = await repo.movie_performer_flags(
        [await ids_of(repo, n) for n in ("REAL-100", "OTHR-001", "OLD-001", "DMM-001", "PLAIN-001", "HINA-001")]
    )
    by_number = {
        n: flags.get(await ids_of(repo, n))
        for n in ("REAL-100", "OTHR-001", "OLD-001", "DMM-001", "PLAIN-001", "HINA-001")
    }
    assert by_number["REAL-100"] is not None and by_number["REAL-100"].level == "confirmed"
    assert by_number["OTHR-001"] is not None and by_number["OTHR-001"].level == "suspected"
    assert by_number["OLD-001"] is None  # 署名只来自旧 NFO
    assert by_number["DMM-001"] is not None and by_number["DMM-001"].level == "confirmed"
    assert by_number["DMM-001"].categories == ["newhalf"]
    assert by_number["PLAIN-001"] is None
    hina = by_number["HINA-001"]
    assert hina is not None and hina.level == "name_only" and not hina.prompted  # 单名只同名不提示
    assert stats.films_judged == 6


async def test_filter_by_level_and_category(repo: Repository, store: ListStore) -> None:
    await seed(repo)
    await recompute(repo, store)

    async def numbers(flag: PerformerFlagFilter) -> set[str]:
        items, _ = await repo.list_metadata(performer_flag=flag, limit=50)
        return {m.number for m in items}

    assert await numbers(PerformerFlagFilter(FlagFilterLevel.CONFIRMED)) == {"REAL-100", "DMM-001"}
    assert await numbers(PerformerFlagFilter(FlagFilterLevel.SUSPECTED)) == {"OTHR-001"}
    assert await numbers(PerformerFlagFilter(FlagFilterLevel.ANY)) == {"REAL-100", "DMM-001", "OTHR-001"}
    assert await numbers(PerformerFlagFilter(FlagFilterLevel.NAME_ONLY)) == {"HINA-001"}
    assert await numbers(PerformerFlagFilter(None, (C.NEWHALF,))) == {"REAL-100", "DMM-001", "OTHR-001"}
    assert await numbers(PerformerFlagFilter(None, (C.OTOKONOKO,))) == set()
    # 只选类别不选等级时只要会提示的: 单名只同名 (HINA-001) 不进
    assert await numbers(PerformerFlagFilter(None, (C.UNKNOWN,))) == set()
    assert await numbers(PerformerFlagFilter(FlagFilterLevel.CONFIRMED, (C.NEWHALF,))) == {"REAL-100", "DMM-001"}


async def test_crossdress_any_filter_includes_specific_crossdress_categories(
    repo: Repository, store: ListStore
) -> None:
    await repo.upsert_metadata("KO-001", raw={"dmm": snap(tags=["女装・男の娘"])})
    await recompute(repo, store)
    items, _ = await repo.list_metadata(performer_flag=PerformerFlagFilter(None, (C.CROSSDRESS_ANY,)), limit=10)
    assert [m.number for m in items] == ["KO-001"]
    # 具体类别筛选不命中「之一」
    items, _ = await repo.list_metadata(performer_flag=PerformerFlagFilter(None, (C.OTOKONOKO,)), limit=10)
    assert items == []


async def test_recompute_is_always_full_and_stable(repo: Repository, store: ListStore) -> None:
    """演员的判定用到她所有的出演作品, 包括只在快照里、没挂到她名下的片; 重复重算结果一致, 不来回跳."""
    await seed(repo)
    await repo.upsert_metadata("NEW-001", actors=["别の人"], raw={"javbus": snap("那々未")})  # 署名有她, 但没挂到她名下
    first = await recompute(repo, store)
    second = await recompute(repo, store)
    assert first.films == second.films and first.actors == second.actors
    new_id = await ids_of(repo, "NEW-001")
    assert (await repo.movie_performer_flags([new_id]))[new_id].level == "suspected"


async def test_recompute_replaces_stale_rows(repo: Repository, store: ListStore) -> None:
    await seed(repo)
    await recompute(repo, store)
    await store.replace_works(ListSource.NHPEDIA, [], scope_actors=["那々未"])  # 来源不再给出作品
    await recompute(repo, store)
    real = await ids_of(repo, "REAL-100")
    flag = (await repo.movie_performer_flags([real])).get(real)
    # 没有共同作品后演员降为只同名, 影片也不再「确认」
    assert flag is None or flag.level != "confirmed"


async def test_flags_cascade_with_the_film(repo: Repository, store: ListStore) -> None:
    await seed(repo)
    await recompute(repo, store)
    real = await ids_of(repo, "REAL-100")
    await repo.delete_metadata(real)
    assert real not in await repo.movie_performer_flags([real])


async def test_name_only_filter_still_finds_silent_flags(repo: Repository, store: ListStore) -> None:
    await seed(repo)
    await recompute(repo, store)
    items, _ = await repo.list_metadata(performer_flag=PerformerFlagFilter(FlagFilterLevel.NAME_ONLY), limit=10)
    flags = await repo.movie_performer_flags([m.id for m in items if m.id is not None])
    assert [m.number for m in items] == ["HINA-001"]
    assert all(not f.prompted for f in flags.values())


async def test_recompute_skips_when_inputs_did_not_change(repo: Repository, store: ListStore) -> None:
    """输入 (名单、影片与演员、阈值) 与上次一样: 不判定、不动标记表; 影片或名单变了才重算."""
    await seed(repo)
    first = await recompute(repo, store)
    assert first.digest and not first.unchanged
    again = await recompute(repo, store, last_digest=first.digest)
    assert again.unchanged and again.digest == first.digest and again.films_judged == first.films_judged
    # 只是同一部片重新写了一遍 (快照与演员没变): 输入没变
    await repo.upsert_metadata("REAL-100", actors=["那々未"], raw={"javbus": snap("那々未")})
    assert (await recompute(repo, store, last_digest=first.digest)).unchanged
    # 影片署名变了: 重算
    await repo.upsert_metadata("NEW-002", actors=["别の人"], raw={"javbus": snap("那々未")})
    changed = await recompute(repo, store, last_digest=first.digest)
    assert not changed.unchanged and changed.digest != first.digest


async def test_loop_keeps_running_while_digest_and_names_are_computed(
    repo: Repository, store: ListStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 输入摘要与名字比对不在事件循环上算; 摘要和结果不变."""
    await seed(repo)
    before = await recompute(repo, store)
    async with heartbeat() as monitor:
        monkeypatch.setattr(service, "inputs_digest", monitor.guard(service.inputs_digest))
        monkeypatch.setattr(service, "candidate_names", monitor.guard(service.candidate_names))
        after = await recompute(repo, store)
    assert monitor.alive == {"inputs_digest": True, "candidate_names": True}
    assert (after.digest, after.films, after.actors) == (before.digest, before.films, before.actors)
