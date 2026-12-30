"""(fork) 影片规则登记的自动重跑: 启动时排全库离线重算、跑完的运行里有差异的排离线采用 (有字段变空的留给人审); 登记表本身的约束."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.db.models import (
    Actor,
    ActorIdentityRecord,
    CostarRecord,
    CostarStatus,
    Metadata,
    MetadataActor,
    TaskStatus,
    TaskType,
)
from amane.enums import ActorGender
from amane.handlers.facet_rule_rerun import FacetRuleRerun
from amane.handlers.rule_rerun import (
    ADOPT_PRIORITY,
    adopt_followups,
    lost_fields,
    queue_rule_rerun,
    superseded_costars,
)
from amane.lineage import recompute as store_api
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange
from amane.lineage.rule_changes_movie import MOVIE_RULES
from amane.lineage.rule_reruns import mark_rerun, rerun_rule_ids
from amane.lineage.store import LineageStore

if TYPE_CHECKING:
    from amane.db.repository import Repository

_AT = datetime(2026, 12, 20, tzinfo=UTC)


def _change(rule_id: str, subject: str = "movie") -> RuleChange:
    return RuleChange(
        id=rule_id,
        title="t",
        effective_at=_AT,
        commit="",
        subject="movie" if subject == "movie" else "actor",
        rerun_task=TaskType.SCRAPE if subject == "movie" else TaskType.ACTOR_SCRAPE,
    )


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    yield store
    await store.close()


async def _movie(repo: Repository, number: str) -> int:
    async with repo._write_session() as session:
        row = Metadata(number=number)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


def test_movie_registrations_are_unique_in_time_order_and_belong_to_movies() -> None:
    ids = [c.id for c in RULE_CHANGES]
    assert len(ids) == len(set(ids))
    registered = {rule_id for rule_id, *_ in MOVIE_RULES}
    movie = [c for c in RULE_CHANGES if c.id in registered]
    assert len(movie) == len(MOVIE_RULES)
    assert [c.effective_at for c in movie] == sorted(c.effective_at for c in movie)
    assert all(c.subject == "movie" and c.effective_at.tzinfo is not None and c.title for c in movie)


@pytest.mark.parametrize(
    ("detail", "changed", "expected"),
    [
        ({"tags": {"stored": ["a"], "candidate": ["b"]}}, ["tags"], []),
        ({"series": {"stored": "S", "candidate": None}}, ["series"], ["series"]),
        ({"plot": {"stored": "あらすじ", "candidate": ""}}, ["plot"], ["plot"]),
        (
            {"tags": {"stored": ["a"], "candidate": []}, "label": {"stored": "L", "candidate": "M"}},
            ["tags", "label"],
            ["tags"],
        ),
        ({"external_ids": {"stored": {"dmm": "x"}, "candidate": {}}}, ["external_ids"], ["external_ids"]),
        ({"series": {"stored": None, "candidate": "S"}}, ["series"], []),  # 补上值不算
        ({"plot": {"stored": "旧", "candidate": None}}, ["tags"], []),  # 锁定字段 (不在会改的字段里) 采用不改
        ({"runtime": {"stored": 0, "candidate": None}}, ["runtime"], ["runtime"]),  # 0 是值
        # 规则闸门明确拒绝造成的变空照常采用; 没有拒绝理由 (来源没了 / 抓取失败) 的仍留给人审
        ({"series": {"stored": "旧", "candidate": None, "gate_rejected": "官方没给系列, 单站不取"}}, ["series"], []),
        ({"series": {"stored": "旧", "candidate": None}}, ["series"], ["series"]),
        # (fork) 重新解析后来源不再给的照常采用; 身份字段一起变了的仍留给人审
        ({"release_digital": {"stored": "旧", "candidate": None, "reparsed_out": "prestige"}}, ["release_digital"], []),
        (
            {
                "release_digital": {"stored": "旧", "candidate": None, "reparsed_out": "prestige"},
                "release": {"stored": 1, "candidate": 2},
            },
            ["release_digital", "release"],
            ["release_digital"],
        ),
        # (fork) 身份字段 (标题 / 片商 / 发行日 / 片长) 一起变了: 可能是换成了另一部片, 闸门拒绝也留给人审 (27ID-009)
        *(
            (
                {
                    "series": {"stored": "旧", "candidate": None, "gate_rejected": "理由"},
                    name: {"stored": 1, "candidate": 2},
                },
                ["series", name],
                ["series"],
            )
            for name in ("title", "studio", "release", "runtime")
        ),
        (
            {
                "series": {"stored": "旧", "candidate": None, "gate_rejected": "理由"},
                "title": {"stored": 1, "candidate": 2},
            },
            ["series"],  # 标题锁着, 采用不改它
            [],
        ),
        ({"tags": "broken"}, ["tags"], []),  # 明细坏了不当丢值
        ({}, ["tags"], []),
    ],
)
def test_lost_fields_only_counts_changed_fields_that_become_empty(
    detail: dict[str, Any], changed: list[str], expected: list[str]
) -> None:
    assert lost_fields(detail, changed) == expected


@pytest.mark.asyncio
async def test_queue_marks_without_a_task_on_an_empty_library_then_queues_one_full_recompute(
    repo: Repository, lineage: LineageStore
) -> None:
    changes = (_change("T1"), _change("A1", "actor"))
    assert await queue_rule_rerun(repo, lineage, changes) is None  # 新装: 第二层还没建, 不为记一笔去建库
    assert not Path(lineage.path).exists()
    await lineage.connection()
    assert await queue_rule_rerun(repo, lineage, changes) is None  # 库里没有影片: 直接记下, 不排任务
    assert await rerun_rule_ids(lineage) == {"T1"}  # 演员登记不归这里
    assert await repo.count_tasks(task_types=[TaskType.RECOMPUTE]) == 0
    assert await queue_rule_rerun(repo, lineage, changes) is None  # 都重跑过了

    await _movie(repo, "AAA-001")
    changes = (*changes, _change("T2"), _change("T3"))
    task_id = await queue_rule_rerun(repo, lineage, changes)
    assert task_id is not None
    task = await repo.get_task(task_id)
    assert task is not None and task.type is TaskType.RECOMPUTE and task.status is TaskStatus.QUEUED
    assert task.payload["scope"] == "all" and task.payload["adopt_differs"] is True
    assert task.payload["rule_change_ids"] == ["T2", "T3"] and task.payload["allow_model_calls"] is False
    groups_before = len(await repo.list_task_groups())

    assert await queue_rule_rerun(repo, lineage, changes) is None  # 已有离线重算在排队: 不再排, 也不留空组
    assert await repo.count_tasks(task_types=[TaskType.RECOMPUTE]) == 1
    assert len(await repo.list_task_groups()) == groups_before
    assert await rerun_rule_ids(lineage) == {"T1"}  # 跑完才记
    assert await queue_rule_rerun(repo, None, changes) is None  # 第二层不可用


@pytest.mark.asyncio
async def test_adopt_followups_take_this_runs_differs_and_hold_the_ones_that_lose_a_value(
    repo: Repository, lineage: LineageStore
) -> None:
    plain, emptied, same, locked, other_run = [await _movie(repo, f"AAA-00{i}") for i in range(1, 6)]

    def differs(run_id: str, metadata_id: int, changed: list[str], detail: dict[str, Any]) -> dict[str, Any]:
        row = store_api.result_row(run_id=run_id, metadata_id=metadata_id, number="X", variant="", status="differs")
        return {**row, "changed_fields": store_api._j(changed), "detail": store_api.pack_detail(detail)}

    await store_api.save_results(
        lineage,
        [
            differs("r1", plain, ["tags"], {"tags": {"stored": ["a"], "candidate": ["b"]}}),
            differs("r1", emptied, ["series"], {"series": {"stored": "S", "candidate": None}}),
            store_api.result_row(run_id="r1", metadata_id=same, number="X", variant="", status="same"),
            differs(
                "r1",
                locked,
                ["tags"],
                {"tags": {"stored": ["a"], "candidate": ["b"]}, "plot": {"stored": "旧", "candidate": ""}},
            ),
            differs("r0", other_run, ["tags"], {"tags": {"stored": ["a"], "candidate": ["b"]}}),
            differs("r1", 999, ["tags"], {"tags": {"stored": ["a"], "candidate": ["b"]}}),  # 片已不在
        ],
    )

    followups, held = await adopt_followups(repo, lineage, "r1")

    assert [f.key for f in followups] == [f"adopt:{plain}", f"adopt:{locked}"]
    assert held == [emptied]
    first = followups[0]
    assert first.task_type is TaskType.SCRAPE and first.priority == ADOPT_PRIORITY
    assert first.payload["offline"] is True and first.payload["no_organize"] is True
    assert first.payload["number"] == "AAA-001"
    assert first.payload["adopt_run_id"] == "r1"  # (fork, Q336)


@pytest.mark.asyncio
async def test_mark_rerun_keeps_one_current_row_per_registration(lineage: LineageStore) -> None:
    await mark_rerun(lineage, ["T1", "T2", "T1"], run_id="r1", task_id=5)
    await mark_rerun(lineage, ["T2"], run_id="r2", task_id=6)
    await mark_rerun(lineage, [], run_id="r3", task_id=7)
    assert await rerun_rule_ids(lineage) == {"T1", "T2"}
    rows = await lineage.rows("rule_change_reruns", current=True)
    assert sorted((r["rule_change_id"], r["run_id"]) for r in rows) == [("T1", "r1"), ("T2", "r2")]


@pytest.mark.parametrize(
    ("notes", "snapshots", "stored", "expected"),
    [
        # 被拒的就是库里这个值: 放行, 理由取这一条的
        (["gate_rejected:javdb:理由甲"], {"javdb": "系列甲"}, "系列甲", "理由甲"),
        # 第一条拒的是别的值, 第二条才是库里的值: 理由对应第二条, 不是第一条
        (
            ["gate_rejected:javbus:理由乙", "gate_rejected:javdb:理由甲"],
            {"javbus": "乙", "javdb": "甲"},
            "甲",
            "理由甲",
        ),
        # 来源键带语言: 键与理由要分得开
        (["gate_rejected:jav321:jp:理由甲"], {"jav321:jp": "甲"}, "甲", "理由甲"),
        # 只有写法不同 (全半角) 算同一个值
        (["gate_rejected:javdb:理由甲"], {"javdb": "ＡＢＣシリーズ"}, "ABCシリーズ", "理由甲"),
        # 库里存的是还原过打码字的写法: 与来源的打码写法是同一个值 (T28-595); 打码处以外不同的不是
        (
            ["gate_rejected:javdb:理由甲"],
            {"javdb": "びしょ濡れ女子●生の雨宿り"},
            "びしょ濡れ女子校生の雨宿り",
            "理由甲",
        ),
        (["gate_rejected:javdb:理由甲"], {"javdb": "びしょ濡れ女子●生の雨宿り"}, "びしょ濡れ女子校生の夏休み", None),
        # 被拒的是别的值: 库里这个值不是闸门拒掉的, 是来源没了, 留给人审
        (["gate_rejected:javdb:理由甲"], {"javdb": "另一个系列"}, "系列甲", None),
        # 官方站给过这个值而被拒: 留给人审 (别的站同时被拒也一样)
        (["gate_rejected:dmm:理由甲"], {"dmm": "系列甲"}, "系列甲", None),
        (["gate_rejected:r18dev:jp:理由甲"], {"r18dev:jp": "系列甲"}, "系列甲", None),
        (["gate_rejected:javdb:理由甲", "gate_rejected:dmm:理由丙"], {"javdb": "甲", "dmm": "甲"}, "甲", None),
        # 快照里查不到被拒的值: 核对不了, 留给人审
        (["gate_rejected:javdb:理由甲"], {}, "系列甲", None),
        (["edition_label:javdb"], {"javdb": "系列甲"}, "系列甲", None),
        ([], {"javdb": "系列甲"}, "系列甲", None),
    ],
)
def test_gate_rejection_only_covers_the_stored_value_refused_from_an_unofficial_site(
    notes: list[str], snapshots: dict[str, str], stored: str, expected: str | None
) -> None:
    from types import SimpleNamespace

    from amane.lineage.recompute import _gate_rejection

    outcome: Any = SimpleNamespace(
        field_notes={"series": notes}, written_raw={key: {"series": value} for key, value in snapshots.items()}
    )
    assert _gate_rejection(outcome, "series", stored, None) == ({"gate_rejected": expected} if expected else {})
    assert _gate_rejection(outcome, "series", stored, "别的值") == {}  # 没有变空


async def _film(repo: Repository, number: str, **fields: Any) -> int:
    async with repo._write_session() as session:
        row = Metadata(number=number, **fields)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


def _narrow(rule_id: str) -> RuleChange:
    return replace(_change(rule_id), affected_only=True)


@pytest.mark.asyncio
async def test_affected_only_registrations_recompute_just_the_films_the_actor_pages_touch(
    repo: Repository, lineage: LineageStore
) -> None:
    await lineage.connection()
    snapshot = await _film(repo, "AAA-001", raw={"sougouwiki_film": {}})
    costar = await _film(repo, "AAA-002")
    mentioned = await _film(repo, "300MIUM-1000")
    await _film(repo, "AAA-003")  # 都不沾
    await _film(repo, "BBB-002", raw={"r18dev": {}})
    await _film(repo, "AAA-004", raw={"sougouwiki_film": {}}, discarded_at=_AT)
    async with repo._write_session() as session:
        session.add(CostarRecord(metadata_id=costar, name="虚构甲", status=CostarStatus.PENDING))
        session.add(Actor(name="虚构乙", raw={"sougouwiki": {"film_costars": {"MIUM-1000": ["虚构甲"]}}}))
        session.add(Actor(name="虚构丙", raw={"sougouwiki": {"name": "虚构丙"}}))
        await session.commit()
    assert await repo.costar_affected_ids() == sorted([snapshot, costar, mentioned])

    task_id = await queue_rule_rerun(repo, lineage, (_narrow("PR425-cast2"),))
    assert task_id is not None
    task = await repo.get_task(task_id)
    assert task is not None and task.payload["scope"] == "metadata_ids"
    assert task.payload["metadata_ids"] == sorted([snapshot, costar, mentioned])


@pytest.mark.asyncio
async def test_films_listed_on_an_accepted_page_of_someone_missing_from_the_cast_are_affected(repo: Repository) -> None:
    # 演员重算把资料页判成「采用」后才补得进来的人: 没有共演记录, 番号也不在素人百科的共演线索里
    listed = await _film(repo, "CCC-001")
    already = await _film(repo, "CCC-002")
    await _film(repo, "CCC-003")  # 页面没采用
    await _film(repo, "CCC-004")  # 男演员
    await _film(repo, "CCC-005")  # 没有页面列它
    async with repo._write_session() as session:
        page = Actor(name="虚构甲", raw={"minnano": {"film_numbers": ["CCC-001", "CCC-002"]}})
        refused = Actor(name="虚构乙", raw={"minnano": {"film_numbers": ["CCC-003"]}})
        man = Actor(name="虚构丙", gender=ActorGender.MALE, raw={"minnano": {"film_numbers": ["CCC-004"]}})
        session.add_all([page, refused, man])
        await session.flush()
        assert page.id is not None and refused.id is not None and man.id is not None
        for actor_id, status in ((page.id, "accepted"), (refused.id, "rejected"), (man.id, "accepted")):
            session.add(ActorIdentityRecord(actor_id=actor_id, site="minnano", evidence="films", status=status))
        session.add(MetadataActor(metadata_id=already, actor_id=page.id))
        await session.commit()
    assert await repo.costar_affected_ids() == [listed]


@pytest.mark.asyncio
async def test_one_unmarked_registration_keeps_the_whole_library(repo: Repository, lineage: LineageStore) -> None:
    await lineage.connection()
    await _film(repo, "AAA-001")
    task_id = await queue_rule_rerun(repo, lineage, (_narrow("N1"), _change("T1")))
    assert task_id is not None
    task = await repo.get_task(task_id)
    assert task is not None and task.payload["scope"] == "all" and task.payload["metadata_ids"] == []


@pytest.mark.asyncio
async def test_an_empty_affected_range_still_refetches_and_gets_marked(repo: Repository, lineage: LineageStore) -> None:
    await lineage.connection()
    # 不在受影响范围里, 但补取要问它 (发售日取自 nagae)
    await _film(repo, "AAA-001", release_physical="2020-01-01", raw={"nagae": {"release_physical": "2020-01-01"}})
    changes = (replace(_narrow("PR425-cast2"), refetch=("nagae",), refetch_dated=True),)
    rerun = FacetRuleRerun(repo, lambda: lineage, changes)
    await rerun.queue()
    (task,) = await repo.find_tasks(task_types=[TaskType.RECOMPUTE])
    assert task.payload["scope"] == "metadata_ids" and task.payload["metadata_ids"] == []
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None and claimed.group_id is not None
    await repo.complete_task(claimed.id, {"run_id": "run1"})
    await rerun.on_groups([claimed.group_id])
    assert await rerun_rule_ids(lineage) == {"PR425-cast2"}
    (refetch,) = await repo.find_tasks(task_types=[TaskType.SCRAPE])
    assert refetch.payload["number"] == "AAA-001"


def test_the_second_cast_registration_is_affected_only() -> None:
    by_id = {c.id: c for c in RULE_CHANGES}
    assert by_id["PR425-cast2"].affected_only and by_id["PR425-cast2"].after == ("PR425-actor-costars",)


_OLD_DATE = "2023-05-10"


@pytest.mark.parametrize(
    ("reparsed", "after", "excluded", "expected"),
    [
        ({"prestige"}, {"prestige": None}, [], "prestige"),
        (set(), {"prestige": None}, [], None),  # 重新抓取后页面少了值
        ({"prestige"}, {"prestige": None}, ["prestige"], None),  # 来源被身份排除 / 搁置
        ({"prestige"}, {"prestige": _OLD_DATE}, [], None),  # 重新解析后还给着
        ({"prestige"}, {"prestige": None, "dmm": _OLD_DATE}, [], None),  # 别的来源还给着
        ({"dmm"}, {"prestige": None, "dmm": None}, [], None),  # 库里旧快照没给过这个值
    ],
)
def test_reparsed_out_needs_the_old_snapshot_to_have_given_the_value(
    reparsed: set[str], after: dict[str, str | None], excluded: list[str], expected: str | None
) -> None:
    from types import SimpleNamespace

    from amane.lineage.recompute import _reparsed_out

    stored: Any = SimpleNamespace(raw={"prestige": {"release_digital": _OLD_DATE}, "dmm": {}})
    outcome: Any = SimpleNamespace(
        written_raw={key: {"release_digital": value} for key, value in after.items()},
        excluded=[{"site": site} for site in excluded],
        held=[],
        not_aggregated={},
    )

    old = {key: [stored.raw.get(key, {})] for key in reparsed}

    found = _reparsed_out(outcome, "release_digital", _OLD_DATE, None, old)

    assert found == ({"reparsed_out": expected} if expected else {})
    assert _reparsed_out(outcome, "release_digital", _OLD_DATE, "2024-01-01", old) == {}  # 没有变空


@pytest.mark.parametrize(
    ("candidate", "agreed", "expected"),
    [
        (["架空花子"], [["架空花子"], ["架空花子"]], ["架空月子", "架空星子"]),
        (["架空花子"], [], []),  # 没有两份一致的名单
        (["架空花子"], [["架空花子", "架空雪子"], ["架空花子", "架空雪子"]], []),  # 算出的名单不含一致名单
        (["架空花子"], [["架空花子"], ["架空花子"], ["架空月子"]], ["架空星子"]),  # 名单里有的不撤
    ],
)
def test_single_source_people_are_expected_to_drop_only_when_two_full_lists_agree(
    candidate: list[str], agreed: list[list[str]], expected: list[str]
) -> None:
    detail = {"actors": {"stored": ["架空花子", "架空月子", "架空星子"], "candidate": candidate}}

    assert superseded_costars(detail, agreed, ["架空月子", "架空星子"]) == expected


@pytest.mark.asyncio
async def test_agreed_full_lists_let_single_source_additions_be_withdrawn(
    repo: Repository, lineage: LineageStore
) -> None:
    agreed, plain, kept = [await _movie(repo, f"AAA-00{i}") for i in range(1, 4)]
    async with repo._write_session() as session:
        for film in (agreed, plain, kept):
            session.add(
                CostarRecord(
                    metadata_id=film,
                    name="架空月子",
                    status=CostarStatus.ADOPTED,
                    reason="profile_backed",
                    # 两个站点组支持的人少了仍扣
                    groups=["javbus", "javdb"] if film == kept else ["javbus"],
                )
            )
        await session.commit()

    def row(metadata_id: int, extra: dict[str, Any]) -> dict[str, Any]:
        base = store_api.result_row(run_id="r1", metadata_id=metadata_id, number="X", variant="", status="differs")
        detail = {"actors": {"stored": ["架空花子", "架空月子"], "candidate": ["架空花子"]}}
        return {
            **base,
            "changed_fields": store_api._j(["actors"]),
            "detail": store_api.pack_detail(detail, extra=extra),
        }

    lists = {"agreed_cast": [["架空花子"], ["架空花子"]]}
    await store_api.save_results(lineage, [row(agreed, lists), row(plain, {}), row(kept, lists)])

    followups, held = await adopt_followups(repo, lineage, "r1", hold_fewer_actors=True)

    assert [f.key for f in followups] == [f"adopt:{agreed}"]
    assert held == sorted([plain, kept])
