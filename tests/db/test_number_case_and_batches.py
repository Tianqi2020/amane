"""(fork) 番号忽略大小写、按 casefold 搜索、读改写先取写锁、大批 id 分批绑定."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date
from typing import TYPE_CHECKING, Any, cast

import pytest
from sqlalchemy import event

from amane.db.cloud115_models import Cloud115File, Cloud115Original
from amane.db.models import FacetKind
from amane.db.repos import facet_helpers, facets
from amane.db.repos.cloud115 import FileQuery
from amane.db.repos.cloud115_originals import OriginalQuery
from amane.db.repos.facet_locks import user_locked_facets

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

#: 超过 SQLite 单条语句的绑定变量上限 (32766)
_MANY = list(range(1, 40_001))


async def _add(repo: Repository, *rows: Any) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


async def test_number_lookups_ignore_case(repo: Repository) -> None:
    meta = await repo.upsert_metadata(
        "ABC-123",
        actors=["甲"],
        release="2020-01-02",
        title="片名",
        studio="片商甲",
        raw={"r18dev:jp": {"placeholder_values": {"actor_years": ["甲(2013)"]}}},
    )
    assert meta.id is not None
    actors, _ = await repo.list_facets(FacetKind.ACTOR, search="甲")
    actor_id = actors[0].id

    # 本片不能当「别的影片」的佐证
    assert await repo.actor_year_form_evidence(actor_id, ["甲(2013)"], "abc-123") is False
    assert await repo.get_actor_work_spans([actor_id], number="abc-123") == {}
    assert await repo.forum_release_dates(["abc-123"]) == {"ABC-123": date(2020, 1, 2)}
    assert set(await repo.download_library_info(["abc-123"])) == {"ABC-123"}
    found = await repo.film_scalar_values(FacetKind.STUDIO, [("abc-123", "")])
    assert found == {("abc-123", ""): (meta.id, "片商甲")}


@pytest.mark.parametrize("written", ["ABC-123", "abc123", "Abc 123"])
async def test_release_context_reads_page_spellings(repo: Repository, written: str) -> None:
    await repo.upsert_metadata("ABC-123", release="2020-01-02")
    await repo.upsert_metadata("XYZ-001", release="2021-03-04")
    record: Any = type("Record", (), {"status": "accepted", "site": "minnano"})()
    raws = {1: {"minnano": {"film_numbers": [written]}}}
    release, library = await repo._costar_release_context("xyz-001", None, [1], raws, {1: [record]})
    assert release == "2021-03-04"
    assert library == {(1, "minnano"): ["2020-01-02"]}


@pytest.mark.parametrize(
    ("stored", "written", "found"),
    [
        ("T28-569", "T-28569", True),  # 短横线位置不同
        ("QBD-093", "QBD093", True),
        ("24ID-17", "24id 17", True),
        ("010115_001", "010115-001", False),  # 下划线不当短横线, 是两部片
    ],
)
async def test_release_context_matches_like_fold_number(
    repo: Repository, stored: str, written: str, found: bool
) -> None:
    await repo.upsert_metadata(stored, release="2019-08-23")
    await repo.upsert_metadata("XYZ-001", release="2021-03-04")
    record: Any = type("Record", (), {"status": "accepted", "site": "javdb"})()
    raws = {1: {"javdb": {"film_numbers": [written]}}}
    _, library = await repo._costar_release_context("XYZ-001", None, [1], raws, {1: [record]})
    assert library == {(1, "javdb"): ["2019-08-23"] if found else []}


async def test_search_folds_fullwidth_letters(repo: Repository) -> None:
    await _add(
        repo,
        Cloud115File(id="1", parent_id="0", is_dir=False, name="ＡＢＣ-123.mp4", path="/ＡＢＣ-123.mp4"),
        Cloud115File(id="2", parent_id="0", is_dir=False, name="ABC-456.mp4", path="/ABC-456.mp4"),
        Cloud115Original(
            source_id="s1",
            number="ＡＢＣ-123",
            version="v",
            version_folder="f",
            origin="/o",
            path="/p/ＡＢＣ.iso",
            packing="plain",
            pack_name="ＰＡＣＫ",
        ),
        Cloud115Original(source_id="s2", version="v", version_folder="f", origin="/o2", path="/p2", packing="plain"),
    )
    for text, expected in (("ＡＢＣ", ["1"]), ("ａｂｃ", ["1"]), ("abc", ["2"])):
        rows, total = await repo.cloud115_query(FileQuery(text=text), offset=0, limit=10)
        assert (total, [row.id for row in rows]) == (len(expected), expected)
    originals, total = await repo.cloud115_query_originals(OriginalQuery(text="ＡＢＣ"), offset=0, limit=10)
    assert total == 1 and originals[0].source_id == "s1"
    other, _ = await repo.cloud115_query_originals(OriginalQuery(text="p2"), offset=0, limit=10)
    holder = await repo.cloud115_claim_pack_name(other[0].id or 0, "ｐａｃｋ")
    assert holder is not None and holder.source_id == "s1"


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda repo: repo.relink_films_of_withdrawn_aliases(1, ["甲"]), id="撤别名后重认"),
        pytest.param(lambda repo: repo.set_actor_alias_scopes(1, {}), id="别名适用范围"),
        pytest.param(lambda repo: repo.switch_discard_pack(1, "/old", cast("Any", None)), id="换弃置包"),
        pytest.param(lambda repo: repo.replace_actor_snapshot(1, "minnano", {}, {}), id="换演员快照"),
        pytest.param(lambda repo: repo.undo_scrape_submission([1], {}), id="撤销刮削提交"),
    ],
)
async def test_read_modify_write_takes_the_write_lock_first(
    repo: Repository, call: Callable[[Repository], Awaitable[object]]
) -> None:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    event.listen(repo._engine.sync_engine, "before_cursor_execute", record)
    try:
        await call(repo)
    finally:
        event.remove(repo._engine.sync_engine, "before_cursor_execute", record)
    before = statements[: statements.index("BEGIN IMMEDIATE")]
    assert not [s for s in before if s.lstrip().upper().startswith("SELECT")]


async def test_more_ids_than_sqlite_can_bind(repo: Repository) -> None:
    async with repo._session() as session:
        assert await user_locked_facets(session, _MANY) == {}
    assert await repo.list_overview_translate_candidates(actor_ids=_MANY) == []
    assert await repo.overview_statuses(_MANY) == {}


async def test_film_rules_move_siblings_of_every_film(repo: Repository) -> None:
    first = await repo.upsert_metadata("AAA-001")
    second = await repo.upsert_metadata("AAA-002")
    assert first.id is not None and second.id is not None
    await repo.upsert_film_rules(
        FacetKind.STUDIO, [(first.id, "旧", "中"), (second.id, "旧", "中"), (second.id, "新", "别的")], task_id=None
    )
    changed = await repo.upsert_film_rules(
        FacetKind.STUDIO, [(second.id, "中", "新"), (first.id, "中", "新")], task_id=None
    )
    rows, _ = await repo.list_film_rules(FacetKind.STUDIO, limit=20)
    assert changed >= 4
    assert {(r.metadata_id, r.source_name, r.target_name) for r, *_ in rows} == {
        (film, source, "新") for film in (first.id, second.id) for source in ("旧", "中")
    }


async def test_film_snapshots_stream_past_the_pattern_limit(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(facets, "_EVIDENCE_FETCH_SIZE", 2)
    for index in range(5):
        await repo.upsert_metadata(f"BBB-{index:03d}", raw={"r18dev:jp": {"actors": [{"name": f"人{index}"}]}})
    few = [number async for number, _ in repo._films_mentioning(["人3"])]
    every = [number async for number, _ in repo._films_mentioning([f"查无{i}" for i in range(200)])]
    assert few == ["BBB-003"]
    assert sorted(every) == [f"BBB-{index:03d}" for index in range(5)]


def test_category_labels_agree() -> None:
    specs = {**facet_helpers.LINK_FACETS, **facet_helpers.SCALAR_FACETS}
    assert {kind: spec.label for kind, spec in specs.items()} == facets._FACET_LABELS
