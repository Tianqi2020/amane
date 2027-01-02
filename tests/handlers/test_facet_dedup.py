"""FACET_DEDUP: 比对键相同的自动合并; 相近的写法交大模型 (假实现) 分组, 把握高的自动合并, 其余进审核."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal

import pytest
from sqlalchemy import text

from amane.config import FacetDedupConfig, HotSettings
from amane.db.models import Actor, FacetDedupSource, FacetDedupStatus, FacetKind, Metadata, TaskType
from amane.db.repo_types import FacetDedupEntity, FacetGroupDraft
from amane.enums import Language
from amane.handlers import FacetDedupHandler, FacetDedupPayload, NfoFieldSyncPayload, rule_candidates
from amane.handlers.models import FacetDedupKind
from amane.llm.facet_dedup import DedupItem, FacetGroup

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.handlers.models import FacetDedupKind


class FakeGrouper:
    def __init__(self, answers: list[list[FacetGroup] | None]) -> None:
        self._answers = answers
        self.calls: list[tuple[list[str], list[list[str]]]] = []

    async def group(
        self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]
    ) -> list[FacetGroup] | None:
        self.calls.append(([item.name for item in items], [list(h) for h in hints]))
        return self._answers.pop(0) if self._answers else []


def _hot(config: FacetDedupConfig | None = None) -> HotSettings:
    hot = HotSettings()
    hot.facet_dedup = config or FacetDedupConfig()
    return hot


async def _studios(repo: Repository, spec: dict[str, int]) -> None:
    """直接造片商实体与影片 (绕过写库期归一)."""
    from amane.db.models import Studio

    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            session.add(Studio(name=name))
            for _ in range(films):
                serial += 1
                session.add(Metadata(number=f"T-{serial}", studio=name))
        await session.commit()


async def _sync_payloads(repo: Repository) -> list[NfoFieldSyncPayload]:
    tasks = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    return [NfoFieldSyncPayload.model_validate(t.payload) for t in tasks]


def _group(names: list[str], *, canonical: str | None = None, confidence: float = 0.95) -> FacetGroup:
    return FacetGroup(names=names, canonical=canonical, confidence=confidence, reason="理由")


async def _entity_names(repo: Repository, kind: FacetKind = FacetKind.STUDIO) -> list[str]:
    return sorted(e.name for e in await repo.list_facet_dedup_entities(kind))


@pytest.mark.asyncio
async def test_same_key_groups_merge_without_llm(repo: Repository) -> None:
    await _studios(repo, {"SWITCH（SWITCH）": 1, "SWITCH(SWITCH)": 3, "Other": 1})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.STUDIO, sync_nfo=True))

    assert result.success and result.result is not None
    assert (result.result.auto_merged, result.result.pending, result.result.skipped) == (1, 0, 0)
    assert await _entity_names(repo) == ["Other", "SWITCH(SWITCH)"]
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [(r.status, r.source, r.decided_canonical) for r in rows] == [
        (FacetDedupStatus.AUTO_MERGED, FacetDedupSource.KEY, "SWITCH(SWITCH)")
    ]
    assert result.followups == []
    [sync] = await _sync_payloads(repo)
    assert [(r.old, r.new) for r in sync.renames] == [("SWITCH（SWITCH）", "SWITCH(SWITCH)")] and len(
        sync.metadata_ids
    ) == 1


@pytest.mark.asyncio
async def test_same_key_groups_go_pending_when_auto_merge_is_off(repo: Repository) -> None:
    await _studios(repo, {"SWITCH（SWITCH）": 1, "SWITCH(SWITCH)": 3, "Other": 1})

    result = await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=False))).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO)
    )

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    assert await _entity_names(repo) == ["Other", "SWITCH(SWITCH)", "SWITCH（SWITCH）"]
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.PENDING and row.source is FacetDedupSource.KEY
    assert sorted(row.names) == ["SWITCH(SWITCH)", "SWITCH（SWITCH）"] and row.suggested_canonical == "SWITCH(SWITCH)"
    assert await _sync_payloads(repo) == []


@pytest.mark.asyncio
async def test_actor_same_key_groups_go_pending_when_auto_merge_is_off(repo: Repository) -> None:
    from amane.db.models import Actor

    async with repo._write_session() as session:
        session.add_all([Actor(name="AIKA"), Actor(name="Aika"), Actor(name="三上悠亜"), Actor(name="三上 悠亜")])
        await session.commit()

    result = await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=False))).handle(
        FacetDedupPayload(kind=FacetKind.ACTOR)
    )

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 2)
    assert len(await _entity_names(repo, FacetKind.ACTOR)) == 4
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    reasons = {tuple(sorted(r.names)): r.reason for r in rows}
    assert "拉丁字母" in reasons[("AIKA", "Aika")]
    assert "拉丁字母" not in reasons[("三上 悠亜", "三上悠亜")]


@pytest.mark.asyncio
async def test_sync_nfo_off_queues_nothing(repo: Repository) -> None:
    await _studios(repo, {"Foo Bar": 1, "FooBar": 2})

    result = await FacetDedupHandler(repo, _hot(FacetDedupConfig(sync_nfo=False))).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO, sync_nfo=True)
    )

    assert result.result is not None and result.result.auto_merged == 1 and await _sync_payloads(repo) == []


@pytest.mark.asyncio
async def test_without_llm_rule_candidates_go_pending_and_flag_llm_unconfigured(repo: Repository) -> None:
    await _studios(repo, {"Moodyz": 5, "Moodyz Diva": 2, "Unrelated": 1})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert result.result is not None
    assert (result.result.auto_merged, result.result.pending, result.result.llm_used) == (0, 1, False)
    assert result.result.llm_unconfigured and not result.result.llm_failed
    [row], total = await repo.list_facet_dedup_reviews()
    assert total == 1 and row.status is FacetDedupStatus.PENDING and row.source is FacetDedupSource.RULE
    assert row.names == ["Moodyz", "Moodyz Diva"] and row.suggested_canonical == "Moodyz"
    assert row.counts == {"Moodyz": 5, "Moodyz Diva": 2} and row.confidence is None


@pytest.mark.asyncio
async def test_rerun_replaces_pending_rows(repo: Repository) -> None:
    await _studios(repo, {"Moodyz": 5, "Moodyz Diva": 2})
    handler = FacetDedupHandler(repo, _hot())
    for _ in range(2):
        await handler.handle(FacetDedupPayload(kind=FacetKind.STUDIO))
    assert (await repo.list_facet_dedup_reviews())[1] == 1


@pytest.mark.parametrize(
    ("config", "confidence", "status"),
    [
        pytest.param(FacetDedupConfig(), 0.9, FacetDedupStatus.PENDING, id="够把握也不自动合并 (进建议批量确认)"),
        pytest.param(FacetDedupConfig(), 0.5, FacetDedupStatus.PENDING, id="把握低进审核"),
        pytest.param(FacetDedupConfig(auto_merge=False), 0.99, FacetDedupStatus.PENDING, id="关掉自动合并"),
        pytest.param(FacetDedupConfig(min_confidence=0.95), 0.9, FacetDedupStatus.PENDING, id="门槛调高"),
    ],
)
@pytest.mark.asyncio
async def test_llm_group_follows_confidence_and_switch(
    repo: Repository, config: FacetDedupConfig, confidence: float, status: FacetDedupStatus
) -> None:
    await _studios(repo, {"エスワン": 4, "S1 NO.1 STYLE": 9, "Other": 1})
    grouper = FakeGrouper([[_group(["エスワン", "S1 NO.1 STYLE"], canonical="エスワン", confidence=confidence)]])

    result = await FacetDedupHandler(repo, _hot(config), grouper=grouper).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO)
    )

    assert (
        result.result is not None
        and result.result.llm_used
        and not (result.result.llm_unconfigured or result.result.llm_failed)
    )
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is status and row.source is FacetDedupSource.LLM and row.confidence == confidence
    # 影片多的是标准名, 不管大模型建议哪个.
    assert row.suggested_canonical == "S1 NO.1 STYLE"
    if status is FacetDedupStatus.AUTO_MERGED:
        assert await _entity_names(repo) == ["Other", "S1 NO.1 STYLE"]
        assert (result.result.auto_merged, result.result.pending) == (1, 0)
    else:
        assert await _entity_names(repo) == ["Other", "S1 NO.1 STYLE", "エスワン"]
        assert (result.result.auto_merged, result.result.pending) == (0, 1)


def test_batch_hold_flags_the_guards_of_the_old_auto_merge() -> None:
    """大模型成组的待审行入库时带上原自动合并护栏的标记 (剔过成员 / 写法变体 / 系列片商冲突 / 系列编号冲突 / 与判过不同的组重叠)."""
    run = _series_run_state()
    names = ["甲系列", "乙系列"]
    hold = FacetDedupHandler._batch_hold
    assert hold(run, names, [], pruned=False) == ""
    assert hold(run, names, [], pruned=True) == "pruned"
    assert hold(run, names, [frozenset(names)], pruned=False) == "declined"
    run.series_studios = {"甲系列": frozenset({"A社"}), "乙系列": frozenset({"B社"})}
    assert hold(run, names, [], pruned=False) == "studio"
    run.series_studios = {}
    run.series_ids = {"甲系列": {"1"}, "乙系列": {"2"}}
    assert hold(run, names, [], pruned=False) == "id"
    run.series_ids = {}
    run.variants = [frozenset(names)]
    assert hold(run, names, [], pruned=False) == "variant"
    # (fork) 读音没取到: 含汉字名的组不进批量确认, 全是假名 / 英文的照旧
    run.variants = {}
    run.readings_failed = True
    assert hold(run, names, [], pruned=False) == "readings"
    assert hold(run, ["アタッカーズ", "Attackers"], [], pruned=False) == ""


@pytest.mark.asyncio
async def test_tie_prefers_the_llm_canonical(repo: Repository) -> None:
    await _studios(repo, {"甲社": 2, "乙社": 2})
    grouper = FakeGrouper([[_group(["甲社", "乙社"], canonical="乙社", confidence=0.4)]])

    await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.suggested_canonical == "乙社" and row.names == ["乙社", "甲社"]


@pytest.mark.parametrize(
    ("groups", "pending"),
    [
        pytest.param(None, 1, id="整批作废时规则候选交人工"),
        pytest.param([], 0, id="大模型说没有重名就不再提"),
        pytest.param([_group(["Moodyz", "编造的名字"])], 0, id="含不存在的名字只剩一个, 跳过, 算大模型已判过"),
    ],
)
@pytest.mark.asyncio
async def test_llm_failure_and_empty_answers(repo: Repository, groups: list[FacetGroup] | None, pending: int) -> None:
    await _studios(repo, {"Moodyz": 5, "Moodyz Diva": 2})

    result = await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([groups])).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO)
    )

    assert result.result is not None
    assert (await repo.list_facet_dedup_reviews())[1] == pending
    assert result.result.llm_used is (groups is not None)
    assert result.result.llm_failed is (groups is None) and not result.result.llm_unconfigured


@pytest.mark.asyncio
async def test_rejected_groups_are_not_proposed_again(repo: Repository) -> None:
    await _studios(repo, {"Moodyz": 5, "Moodyz Diva": 2, "SOD": 3, "SOD Create": 3})
    handler = FacetDedupHandler(repo, _hot())
    await handler.handle(FacetDedupPayload(kind=FacetKind.STUDIO))
    rows, _ = await repo.list_facet_dedup_reviews()
    moodyz = next(r for r in rows if "Moodyz" in r.names)
    assert moodyz.id is not None
    await repo.reject_facet_dedup(moodyz.id)

    again = await handler.handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert again.result is not None and again.result.pending == 1
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [r.names for r in rows] == [["SOD", "SOD Create"]]


@pytest.mark.parametrize("how", ["驳回", "撤销"])
@pytest.mark.asyncio
async def test_superset_of_declined_pair_never_auto_merges(repo: Repository, how: str) -> None:
    """判过「不是同一个」的两个名字，后来被拉进更大的一组时也不自动合并; 进待审的只有拆开后没定过的部分, 批准它不会把那一对合并."""
    await _studios(repo, {"Moodyz": 5, "Moodyz Diva": 2, "Moodyz Extra": 1})
    first = FakeGrouper([[_group(["Moodyz", "Moodyz Diva"], confidence=0.5)]])
    await FacetDedupHandler(repo, _hot(), grouper=first).handle(FacetDedupPayload(kind=FacetKind.STUDIO))
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert row.id is not None
    if how == "驳回":
        await repo.reject_facet_dedup(row.id)
    else:
        await repo.merge_facet_group(FacetKind.STUDIO, row.names, "Moodyz", review=row.id)
        await repo.undo_facet_group(row.id)

    grouper = FakeGrouper([[_group(["Moodyz", "Moodyz Diva", "Moodyz Extra"], confidence=0.9)]])
    result = await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert result.result is not None
    assert (result.result.auto_merged, result.result.pending) == (0, 1)
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [sorted(r.names) for r in rows] == [["Moodyz", "Moodyz Extra"]]
    assert "你驳回过" in rows[0].reason and "Moodyz Diva" in rows[0].reason


@pytest.mark.asyncio
async def test_same_key_group_overlapping_a_rejected_pair_goes_pending(repo: Repository) -> None:
    await _studios(repo, {"Foo Bar": 1, "FooBar": 2, "Foo-Bar": 3})
    async with repo._write_session() as session:
        from amane.db.models import FacetDedupReview

        session.add(
            FacetDedupReview(
                kind=FacetKind.STUDIO,
                names=["Foo Bar", "FooBar"],
                counts={},
                source=FacetDedupSource.RULE,
                status=FacetDedupStatus.REJECTED,
            )
        )
        await session.commit()

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    assert await _entity_names(repo) == ["Foo Bar", "Foo-Bar", "FooBar"]
    [pending], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(pending.names) == ["Foo-Bar", "FooBar"]


@pytest.mark.asyncio
async def test_llm_hints_carry_rule_candidates_and_batches_are_capped(repo: Repository) -> None:
    await _studios(repo, {"Moodyz": 5, "Moodyz Diva": 2, **{f"Studio {i:04d}x": 0 for i in range(310)}})
    grouper = FakeGrouper([[], []])

    await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert [len(names) for names, _ in grouper.calls] == [300, 12]
    assert sum(1 for _, hints in grouper.calls for hint in hints if "Moodyz" in hint) == 1


@pytest.mark.asyncio
async def test_actor_same_key_merge_never_asks_the_llm(repo: Repository) -> None:
    from amane.db.models import Actor

    async with repo._write_session() as session:
        session.add_all([Actor(name="三上悠亜"), Actor(name="三上 悠亜"), Actor(name="別人")])
        await session.commit()
    grouper = FakeGrouper([])

    result = await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.ACTOR))

    assert result.result is not None and result.result.auto_merged == 1 and grouper.calls == []
    assert await _entity_names(repo, FacetKind.ACTOR) == ["三上悠亜", "別人"]


def _entity(entity_id: int, name: str, key: str, count: int = 1) -> FacetDedupEntity:
    return FacetDedupEntity(id=entity_id, name=name, match_key=key, count=count)


@pytest.mark.parametrize(
    ("entities", "expected"),
    [
        pytest.param([_entity(1, "A", "a"), _entity(2, "B", "b")], [], id="互不相关"),
        pytest.param(
            [_entity(1, "ワンズ(Ones)", "ワンズ(ones)"), _entity(2, "Ones", "ones")],
            [{"ワンズ(Ones)", "Ones"}],
            id="括号拆分",
        ),
        pytest.param(
            [_entity(1, "Moodyz", "moodyz"), _entity(2, "Moodyz Diva", "moodyzdiva")],
            [{"Moodyz", "Moodyz Diva"}],
            id="前缀",
        ),
        pytest.param(
            [_entity(1, "Diva", "diva"), _entity(2, "Moodyz Diva", "moodyzdiva")], [{"Diva", "Moodyz Diva"}], id="后缀"
        ),
        pytest.param([_entity(1, "AB", "ab"), _entity(2, "ABC Studio", "abcstudio")], [], id="短键不足三个字符"),
    ],
)
def test_rule_candidates(entities: list[FacetDedupEntity], expected: list[set[str]]) -> None:
    assert [set(g) for g in rule_candidates(entities)] == expected


@pytest.mark.asyncio
async def test_completed_merges_queue_sync_even_if_the_run_fails_later(repo: Repository) -> None:
    await _studios(repo, {"Foo Bar": 1, "FooBar": 2, "Moodyz": 5, "Moodyz Diva": 2})

    class Exploding:
        async def group(self, *_args: object) -> list[FacetGroup] | None:
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await FacetDedupHandler(repo, _hot(), grouper=Exploding()).handle(  # type: ignore[arg-type]
            FacetDedupPayload(kind=FacetKind.STUDIO, sync_nfo=True)
        )

    [sync] = await _sync_payloads(repo)
    assert [(r.old, r.new) for r in sync.renames] == [("Foo Bar", "FooBar")]
    assert await _entity_names(repo) == ["FooBar", "Moodyz", "Moodyz Diva"]


@pytest.mark.asyncio
async def test_latin_only_actor_key_groups_go_pending(repo: Repository) -> None:
    from amane.db.models import Actor

    async with repo._write_session() as session:
        session.add_all([Actor(name="AIKA"), Actor(name="Aika"), Actor(name="三上悠亜"), Actor(name="三上 悠亜")])
        await session.commit()

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.ACTOR))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (1, 1)
    assert await _entity_names(repo, FacetKind.ACTOR) == ["AIKA", "Aika", "三上悠亜"]
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(row.names) == ["AIKA", "Aika"] and row.source is FacetDedupSource.KEY


@pytest.mark.parametrize(
    ("names", "auto_only", "merged"),
    [
        pytest.param(["ASUKA", "ＡＳＵＫＡ"], False, True, id="只差全角半角: 是同一个写法, 合并"),
        pytest.param(["ASUKA", "ＡＳＵＫＡ"], True, True, id="批量刮削后的自动查重同样合并"),
        pytest.param(["ASUKA", "ＡＳＵＫＡ", "Asuka"], False, False, id="组里还有大小写不同的: 整组进待审"),
        pytest.param(["ＡＩＫＡ", "Aika"], True, False, id="全角加大小写不同: 进待审"),
    ],
)
@pytest.mark.asyncio
async def test_latin_actor_names_differing_only_in_width_merge(
    repo: Repository, names: list[str], auto_only: bool, merged: bool
) -> None:
    async with repo._write_session() as session:
        session.add_all([Actor(name=name) for name in names])
        await session.commit()

    result = await FacetDedupHandler(repo, _hot()).handle(
        FacetDedupPayload(kind=FacetKind.ACTOR, name_check=False, auto_only_key=auto_only)
    )

    assert result.result is not None and result.result.auto_merged == int(merged)
    assert len(await _entity_names(repo, FacetKind.ACTOR)) == (1 if merged else len(names))


@pytest.mark.asyncio
async def test_auto_scan_withdraws_pending_rows_whose_names_are_gone(repo: Repository) -> None:
    """以前按「只含拉丁字母」进待审的 ＡＳＵＫＡ / ASUKA: 自动查重合并之后, 旧待审行记撤回 (留行写明原因); 名字都还在的待审照旧."""
    async with repo._write_session() as session:
        session.add_all([Actor(name="ASUKA"), Actor(name="ＡＳＵＫＡ"), Actor(name="AIKA"), Actor(name="Aika")])
        await session.commit()
    stale = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["ASUKA", "ＡＳＵＫＡ"],
            suggested_canonical="ASUKA",
            reason="名字只含拉丁字母, 可能是不同的人, 需要人工确认",
            source=FacetDedupSource.KEY,
        )
    )
    assert stale is not None

    await FacetDedupHandler(repo, _hot()).handle(
        FacetDedupPayload(kind=FacetKind.ACTOR, name_check=False, auto_only_key=True)
    )

    rows = {tuple(sorted(row.names)): row for row in (await repo.list_facet_dedup_reviews())[0]}
    old = next(row for row in rows.values() if row.id == stale.id)
    assert old.status is FacetDedupStatus.WITHDRAWN and "已不存在" in old.reason
    assert rows[("AIKA", "Aika")].status is FacetDedupStatus.PENDING


async def _tags(repo: Repository, spec: dict[str, int]) -> None:
    """直接造标签实体与影片 (绕过写库期归一); 影片数 = 关联行数."""
    from amane.db.models import MetadataTag, Tag

    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            tag = Tag(name=name)
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for _ in range(films):
                serial += 1
                meta = Metadata(number=f"G-{serial}", tags=[name])
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=0))
        await session.commit()


@pytest.mark.asyncio
async def test_tag_key_groups_merge_and_sync_nfo(repo: Repository) -> None:
    await _tags(repo, {"3P・4P": 3, "3P、4P": 1, "3P,4P": 1, "4时间以上作品": 2, "4時間以上作品": 1, "剧情": 1})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.TAG, sync_nfo=True))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (2, 0)
    assert await _entity_names(repo, FacetKind.TAG) == ["3P・4P", "4时间以上作品", "剧情"]
    syncs = await _sync_payloads(repo)
    assert sorted((r.kind, r.old, r.new) for p in syncs for r in p.renames) == sorted(
        [
            (FacetKind.TAG, "3P、4P", "3P・4P"),
            (FacetKind.TAG, "3P,4P", "3P・4P"),
            (FacetKind.TAG, "4時間以上作品", "4时间以上作品"),
        ]
    )


@pytest.mark.asyncio
async def test_tag_vr_spelling_is_always_the_canonical_name(repo: Repository) -> None:
    """VR 判定要求标签整体等于固定词表: 同一组里有它的写法时, 标准名必须取它, 不管影片数."""
    await _tags(repo, {"ＶＲ": 5, "VR": 1, "高清VR": 9, "VR専用": 1})
    grouper = FakeGrouper([[_group(["高清VR", "VR専用"], canonical="高清VR", confidence=0.95)]])

    result = await FacetDedupHandler(
        repo, _hot(FacetDedupConfig(llm_auto_merge_kinds=["tag"])), grouper=grouper
    ).handle(FacetDedupPayload(kind=FacetKind.TAG))

    assert result.result is not None and result.result.auto_merged == 1  # 只有比对键相同的那一组自动合并
    assert await _entity_names(repo, FacetKind.TAG) == ["VR", "VR専用", "高清VR"]
    rows, _ = await repo.list_facet_dedup_reviews()
    by_source = {r.source.value: r for r in rows}
    assert by_source["key"].decided_canonical == "VR"
    assert by_source["llm"].status is FacetDedupStatus.PENDING and by_source["llm"].suggested_canonical == "VR専用"


async def _series(repo: Repository, spec: dict[str, int]) -> None:
    from amane.db.models import Series

    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            session.add(Series(name=name))
            for _ in range(films):
                serial += 1
                session.add(Metadata(number=f"S-{serial}", series=name))
        await session.commit()


@pytest.mark.parametrize(
    ("kind", "kinds", "status"),
    [
        pytest.param(
            FacetKind.STUDIO, None, FacetDedupStatus.PENDING, id="片商默认也进审核 (用户 12-19: 大模型不再自动合并)"
        ),
        pytest.param(FacetKind.SERIES, None, FacetDedupStatus.PENDING, id="系列默认也进审核"),
        pytest.param(FacetKind.TAG, None, FacetDedupStatus.PENDING, id="标签默认进审核"),
        pytest.param(
            FacetKind.SERIES,
            ["series", "studio"],
            FacetDedupStatus.PENDING,
            id="配置里写着系列也不自动合并 (设置已停用)",
        ),
        pytest.param(FacetKind.STUDIO, [], FacetDedupStatus.PENDING, id="清空后全部进审核"),
    ],
)
@pytest.mark.asyncio
async def test_llm_groups_never_auto_merge_whatever_kinds_are_configured(
    repo: Repository, kind: FacetDedupKind, kinds: list[str] | None, status: FacetDedupStatus
) -> None:
    if kind == FacetKind.STUDIO:
        await _studios(repo, {"エスワン": 4, "S1 NO.1 STYLE": 9})
    elif kind == FacetKind.SERIES:
        await _series(repo, {"エスワン": 4, "S1 NO.1 STYLE": 9})
    else:
        await _tags(repo, {"エスワン": 4, "S1 NO.1 STYLE": 9})
    config = FacetDedupConfig() if kinds is None else FacetDedupConfig(llm_auto_merge_kinds=kinds)  # type: ignore[arg-type]
    grouper = FakeGrouper([[_group(["エスワン", "S1 NO.1 STYLE"], confidence=0.99)]])

    await FacetDedupHandler(repo, _hot(config), grouper=grouper).handle(FacetDedupPayload(kind=kind))

    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is status


def _zh_hot(target: Language = Language.ZH_CN, **dedup: object) -> HotSettings:
    hot = HotSettings.model_validate(
        {
            "llm": {"enabled": True, "api_key": "k", "translate_fields": ["tags"]},
            "scraping": {"field_language": {"tags": target}},
            "facet_dedup": dedup,
        }
    )
    assert hot.tag_glyph_target() is target
    return hot


async def _tag_rules(repo: Repository) -> list[tuple[str, str, str | None]]:
    return sorted((r.source_name, str(r.action), r.target_name) for r in await repo.list_facet_rules(FacetKind.TAG))


@pytest.mark.parametrize(
    ("tags", "canonical", "left", "film_tags"),
    [
        pytest.param({"不倫": 5, "不伦": 1}, "不伦", ["不伦"], ["不伦"], id="影片多的是日文字形也取中文字形"),
        pytest.param(
            {"時間停止": 3, "時间停止": 1},
            "时间停止",
            ["时间停止"],
            ["时间停止"],
            id="都不是目标字形: 改名成转换后的写法",
        ),
        pytest.param({"時間停止": 3, "时间停止": 3}, "时间停止", ["时间停止"], ["时间停止"], id="打平取目标字形"),
    ],
)
@pytest.mark.asyncio
async def test_chinese_target_picks_target_glyph_as_canonical_and_never_aliases_to_japanese(
    repo: Repository, tags: dict[str, int], canonical: str, left: list[str], film_tags: list[str]
) -> None:
    await _tags(repo, tags)

    result = await FacetDedupHandler(repo, _zh_hot()).handle(FacetDedupPayload(kind=FacetKind.TAG, sync_nfo=True))

    assert result.result is not None and result.result.auto_merged == 1
    assert await _entity_names(repo, FacetKind.TAG) == left
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.decided_canonical == canonical and row.suggested_canonical == canonical
    for _source, action, target in await _tag_rules(repo):
        # 合并写下的别名只能是「日文字形 → 中文字形」, 不能反过来.
        assert action == "alias" and target == canonical
    assert {t for p in await _sync_payloads(repo) for r in p.renames for t in [r.new]} == {canonical}
    films = [f for f in (await repo.list_metadata())[0] if f.tags]
    assert all(f.tags == film_tags for f in films)


@pytest.mark.asyncio
async def test_without_tag_translation_the_most_used_spelling_stays_canonical(repo: Repository) -> None:
    await _tags(repo, {"不倫": 5, "不伦": 1})
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.TAG))
    assert await _entity_names(repo, FacetKind.TAG) == ["不倫"]


@pytest.mark.asyncio
async def test_chinese_target_keeps_vr_spelling_first(repo: Repository) -> None:
    await _tags(repo, {"ＶＲ": 1, "VR": 1, "ｖｒ": 9})
    await FacetDedupHandler(repo, _zh_hot()).handle(FacetDedupPayload(kind=FacetKind.TAG))
    assert await _entity_names(repo, FacetKind.TAG) == ["VR"]


@pytest.mark.asyncio
async def test_merge_makes_the_translation_table_follow_and_undo_restores_it(repo: Repository) -> None:
    await _tags(repo, {"不倫": 5, "不伦": 1})
    await repo.add_tag_translation("浮気", "不倫", Language.ZH_CN)

    await FacetDedupHandler(repo, _zh_hot()).handle(FacetDedupPayload(kind=FacetKind.TAG))

    rows, _ = await repo.list_tag_translations(search=None, offset=0, limit=10)
    assert [(r.source, r.translated, r.manual) for r in rows] == [("浮気", "不伦", False)]
    [review], _ = await repo.list_facet_dedup_reviews()
    assert review.id is not None
    assert [r["translated"] for r in review.affected["translation_rows"]] == ["不倫"]

    await repo.undo_facet_group(review.id)

    rows, _ = await repo.list_tag_translations(search=None, offset=0, limit=10)
    assert [(r.translated, r.manual) for r in rows] == [("不倫", False)]


@pytest.mark.asyncio
async def test_tags_mapped_to_different_genres_are_not_proposed_as_duplicates(repo: Repository) -> None:
    await _tags(repo, {"美少女": 2, "美少女电影": 1, "绿帽x": 1, "绿帽x系列": 1})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.TAG))

    assert result.result is not None
    rows, _ = await repo.list_facet_dedup_reviews()
    groups = [r.names for r in rows]
    assert ["美少女", "美少女电影"] not in groups  # 类别表里是两个类别
    assert any("绿帽x" in names for names in groups)  # 与类别表无关的相近写法照旧提出


async def _directors(repo: Repository, spec: dict[str, int]) -> None:
    """直接造导演实体与影片 (绕过写库期归一); 影片数 = 关联行数."""
    from amane.db.models import Director, MetadataDirector

    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            director = Director(name=name)
            session.add(director)
            await session.flush()
            assert director.id is not None
            for _ in range(films):
                serial += 1
                meta = Metadata(number=f"D-{serial}", directors=[name])
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataDirector(metadata_id=meta.id, director_id=director.id, position=0))
        await session.commit()


@pytest.mark.asyncio
async def test_director_same_key_groups_merge_films_follow_and_no_nfo_sync(repo: Repository) -> None:
    await _directors(repo, {"タナカ·ベーコン": 3, "タナカ・ベーコン": 1, "TODO": 2})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.DIRECTOR))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (1, 0)
    assert await _entity_names(repo, FacetKind.DIRECTOR) == ["TODO", "タナカ·ベーコン"]
    films = [await repo.get_metadata_by_number(f"D-{i}") for i in range(1, 7)]
    assert sorted(tuple(m.directors) for m in films if m is not None) == [
        ("TODO",),
        ("TODO",),
        ("タナカ·ベーコン",),
        ("タナカ·ベーコン",),
        ("タナカ·ベーコン",),
        ("タナカ·ベーコン",),
    ]
    [row], _ = await repo.list_facet_dedup_reviews()
    assert (row.kind, row.status, row.source) == (
        FacetKind.DIRECTOR,
        FacetDedupStatus.AUTO_MERGED,
        FacetDedupSource.KEY,
    )
    # NFO 里没有导演名的同步写法: 合并不提交 NFO 同步.
    assert await _sync_payloads(repo) == []


@pytest.mark.asyncio
async def test_director_llm_groups_go_pending_when_kind_not_auto(repo: Repository) -> None:
    await _directors(repo, {"宝瀬博教": 19, "宮瀬博教": 1, "TODO": 2})
    grouper = FakeGrouper([[_group(["宝瀬博教", "宮瀬博教"], confidence=0.99)]])

    hot = _hot(FacetDedupConfig(llm_auto_merge_kinds=["studio", "publisher", "actor"]))
    result = await FacetDedupHandler(repo, hot, grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.DIRECTOR))

    # 导演不在自动合并分类里 (默认已加入, 这里模拟用户去掉): 再高的把握也进审核页.
    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert row.source is FacetDedupSource.LLM and row.suggested_canonical == "宝瀬博教"
    assert len(await _entity_names(repo, FacetKind.DIRECTOR)) == 3


@pytest.mark.asyncio
async def test_director_llm_groups_go_pending_by_default(repo: Repository) -> None:
    await _directors(repo, {"宝瀬博教": 19, "宮瀬博教": 1, "TODO": 2})
    grouper = FakeGrouper([[_group(["宝瀬博教", "宮瀬博教"], confidence=0.99)]])

    result = await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.DIRECTOR))

    # 大模型分出的组不再自动合并 (用户 12-19): 进待审, 够把握的进「建议批量确认」, 由用户一键确认
    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)


@pytest.mark.asyncio
async def test_director_rule_candidates_go_pending_without_llm(repo: Repository) -> None:
    await _directors(repo, {"カンナナ・ダイナナ": 4, "ダイナナ": 1, "TODO": 2})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.DIRECTOR))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert row.source is FacetDedupSource.RULE and sorted(row.names) == ["カンナナ・ダイナナ", "ダイナナ"]


async def _actors(repo: Repository, names: list[str]) -> None:
    from amane.db.models import Actor

    async with repo._write_session() as session:
        session.add_all([Actor(name=name) for name in names])
        await session.commit()


@pytest.mark.parametrize(
    ("kind", "names"),
    [
        pytest.param(FacetKind.STUDIO, {"あいかプロ": 2, "アイカプロ": 1, "Other": 1}, id="studio"),
        pytest.param(FacetKind.PUBLISHER, {"えすわん": 2, "エスワン": 1, "Other": 1}, id="publisher"),
        pytest.param(FacetKind.SERIES, {"さとう ひみつ": 2, "Satou Himitsu": 1, "Other": 1}, id="series"),
    ],
)
@pytest.mark.asyncio
async def test_variant_spellings_go_pending_with_reason_and_never_auto_merge(
    repo: Repository, kind: FacetDedupKind, names: dict[str, int]
) -> None:
    if kind == FacetKind.STUDIO:
        await _studios(repo, names)
    elif kind == FacetKind.SERIES:
        await _series(repo, names)
    else:
        from amane.db.models import Publisher

        async with repo._write_session() as session:
            for number, (name, films) in enumerate(names.items()):
                session.add(Publisher(name=name))
                for index in range(films):
                    session.add(Metadata(number=f"P-{number}-{index}", publisher=name))
            await session.commit()
    # 大模型自动合并全开、把握度最高: 写法变体组也只进审核页.
    config = FacetDedupConfig(llm_auto_merge_kinds=["studio", "publisher", "series", "actor", "tag", "director"])
    group = [name for name in names if name != "Other"]
    grouper = FakeGrouper([[_group(group, confidence=1.0)]])

    result = await FacetDedupHandler(repo, _hot(config), grouper=grouper).handle(FacetDedupPayload(kind=kind))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(row.names) == sorted(group)
    assert len(await _entity_names(repo, kind)) == 3


@pytest.mark.asyncio
async def test_variant_group_without_llm_carries_evidence_in_reason(repo: Repository) -> None:
    await _tags(repo, {"ぱーてぃー": 2, "パーティー": 1, "Pati": 1, "剧情": 3})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.TAG))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(row.names) == ["Pati", "ぱーてぃー", "パーティー"]
    assert "平假名/片假名写法不同" in row.reason and "罗马字与假名对应" in row.reason
    assert row.source is FacetDedupSource.RULE and row.confidence == 0.8  # 取最弱的一环


@pytest.mark.asyncio
async def test_actor_variant_spellings_are_pending_without_llm_and_unrelated_names_are_not(repo: Repository) -> None:
    await _actors(repo, ["さとう はるき", "Sato Haruki", "Haruki Satou", "あいか", "アイカ", "Aiko", "Aika Lee"])

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.ACTOR))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 2)
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(tuple(sorted(r.names)) for r in rows) == [
        ("Haruki Satou", "Sato Haruki", "さとう はるき"),
        ("あいか", "アイカ"),
    ]
    assert len(await _entity_names(repo, FacetKind.ACTOR)) == 7


@pytest.mark.asyncio
async def test_director_reading_source_links_kanji_to_kana(repo: Repository) -> None:
    from collections.abc import Collection, Mapping

    from amane.utils.name_variants import Reading

    class Fake:
        async def readings(self, names: Collection[str], *, kind: str | None = None) -> Mapping[str, Sequence[Reading]]:
            assert kind == "director"
            return {"前田文豪": [Reading("前田文豪", "r18dev", kana="まえだぶんごう")]} if "前田文豪" in names else {}

    await _directors(repo, {"前田文豪": 5, "マエダ ブンゴウ": 1, "TODO": 2})

    result = await FacetDedupHandler(repo, _hot(), reading_source=Fake()).handle(
        FacetDedupPayload(kind=FacetKind.DIRECTOR)
    )

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(row.names) == ["マエダ ブンゴウ", "前田文豪"] and "读音对应（来源 r18dev）" in row.reason


_ALL_AUTO = FacetDedupConfig(llm_auto_merge_kinds=["studio", "publisher", "series", "actor", "tag", "director"])


@pytest.mark.asyncio
async def test_variant_group_survives_when_llm_saw_it_and_declined_to_group(repo: Repository) -> None:
    await _studios(repo, {"あいか": 2, "アイカ": 1, "Other": 1})

    result = await FacetDedupHandler(repo, _hot(_ALL_AUTO), grouper=FakeGrouper([[]])).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO)
    )

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(row.names) == ["あいか", "アイカ"] and "平假名/片假名写法不同" in row.reason


@pytest.mark.asyncio
async def test_remaining_variant_members_stay_pending_when_llm_takes_one_member_away(repo: Repository) -> None:
    await _studios(repo, {"あいか": 3, "アイカ": 2, "Aika": 1, "Unrelated Corp": 4})
    # 大模型把其中一个成员与不相干的名字分成一组, 且把握度高: 大模型分出的组不再自动合并 (用户 12-19), 进审核 (够把握的进「建议批量确认」);
    # 变体组 (这时 Aika 还没被拿走) 照样进审核.
    grouper = FakeGrouper([[_group(["Aika", "Unrelated Corp"], confidence=0.99)]])

    result = await FacetDedupHandler(repo, _hot(_ALL_AUTO), grouper=grouper).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO)
    )

    assert result.result is not None and result.result.auto_merged == 0
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(sorted(r.names) for r in rows) == [["Aika", "Unrelated Corp"], ["Aika", "あいか", "アイカ"]]


@pytest.mark.asyncio
async def test_oversized_variant_family_never_auto_merges_through_the_llm(repo: Repository) -> None:
    family = ["Satou", "Sato", "Satoh", "Satō", "Satoo", "Satô", "さとう", "サトウ", "さとお"]
    await _studios(repo, dict.fromkeys(family, 1))
    grouper = FakeGrouper([[_group(["Satou", "Sato"], confidence=1.0)]])

    result = await FacetDedupHandler(repo, _hot(_ALL_AUTO), grouper=grouper).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO)
    )

    assert result.result is not None and result.result.auto_merged == 0
    assert len(await _entity_names(repo, FacetKind.STUDIO)) == len(family)
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert any({"Satou", "Sato"} <= set(r.names) for r in rows)


@pytest.mark.asyncio
async def test_actor_reading_pairs_are_pairs_not_supersets_and_rejecting_one_keeps_the_kana_group(
    repo: Repository,
) -> None:
    await _actors(repo, ["Ai", "あい", "アイ", "愛", "藍", "真奈", "Mana"])
    table = {"愛": ["あい"], "藍": ["あい"], "真奈": ["まな", "あい"]}

    class Source:
        async def readings(self, names, *, kind=None):  # type: ignore[no-untyped-def]
            from amane.utils.name_variants import Reading

            return {n: [Reading(n, "r18dev", kana=k) for k in ks] for n, ks in table.items() if n in names}

    handler = FacetDedupHandler(repo, _hot(), reading_source=Source())
    await handler.handle(FacetDedupPayload(kind=FacetKind.ACTOR))
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    groups = sorted(tuple(sorted(r.names)) for r in rows)
    kana = tuple(sorted(["Ai", "あい", "アイ"]))
    # 同一组假名只出现一次; 汉字名字各自与一个代表名成对; 真奈 的两个读法不把无关的 Mana 捆进来
    assert groups.count(kana) == 1
    assert sorted(set(groups)) == sorted({kana, ("あい", "愛"), ("あい", "藍"), ("あい", "真奈")})

    pair = next(r for r in rows if sorted(r.names) == ["あい", "愛"])
    assert pair.id is not None
    await repo.reject_facet_dedup(pair.id)
    await handler.handle(FacetDedupPayload(kind=FacetKind.ACTOR))
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    again = sorted(tuple(sorted(r.names)) for r in rows)
    assert kana in again and ("あい", "愛") not in again
    assert again.count(kana) == 1


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        pytest.param(["痴●白書", "痴漢白書"], [({"痴●白書"}, {"痴漢白書"}, True)], id="词表唯一还原成库里那个写法"),
        pytest.param(
            ["近親●姦シリーズ", "近親相姦シリーズ", "近親妊姦シリーズ"],
            [({"近親●姦シリーズ"}, {"近親相姦シリーズ", "近親妊姦シリーズ"}, False)],
            id="对上几个完整写法进审核",
        ),
        pytest.param(["痴●電車", "痴女電車"], [({"痴●電車"}, {"痴女電車"}, False)], id="词表还原的不是库里那个"),
        pytest.param(
            ["FALENO学●強化合宿", "FALENO学園強化合宿"],
            [({"FALENO学●強化合宿"}, {"FALENO学園強化合宿"}, True)],
            id="词表定不了但和谐打码只对上一个完整写法自动合并",
        ),
        pytest.param(
            ["24人の○○", "24人の悲鳴"],
            [({"24人の○○"}, {"24人の悲鳴"}, False)],
            id="打码在末尾的占位只在有同系列或片商佐证时才提 (quiet)",
        ),
        pytest.param(["美脚×競泳水着", "美脚と競泳水着"], [], id="只有分隔符不提"),
        pytest.param(["痴●白書", "痴漢白書X"], [], id="不等长不提"),
    ],
)
def test_mask_candidates(names: list[str], expected: list[tuple[set[str], set[str], bool]]) -> None:
    from amane.aggregate.unmask import UnmaskOptions
    from amane.handlers.facet_dedup import mask_candidates
    from amane.utils.name_key import match_key

    entities = [_entity(i, name, match_key(name)) for i, name in enumerate(names, start=1)]
    found = mask_candidates(entities, UnmaskOptions())
    assert [(set(m.masked), set(m.full), m.auto) for m in found] == expected


def _unmask_hot(*, enabled: bool = True, auto_merge: bool = True) -> HotSettings:
    hot = _hot(FacetDedupConfig(auto_merge=auto_merge))
    hot.unmask = hot.unmask.model_copy(update={"enabled": enabled})
    return hot


@pytest.mark.asyncio
async def test_masked_series_merges_into_the_full_spelling(repo: Repository) -> None:
    """词表能唯一还原成库里的完整写法: 自动合并, 标准名取完整写法 (即使打码写法的影片更多)."""
    await _series(repo, {"私の奴●になりなさい": 3, "私の奴隷になりなさい": 1, "痴●電車": 1, "痴女電車": 1})

    result = await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert result.result is not None
    assert (result.result.auto_merged, result.result.pending) == (1, 1)
    assert await _entity_names(repo, FacetKind.SERIES) == sorted(["私の奴隷になりなさい", "痴女電車", "痴●電車"])
    rows, _ = await repo.list_facet_dedup_reviews()
    by_status = {r.status: r for r in rows}
    merged = by_status[FacetDedupStatus.AUTO_MERGED]
    assert (merged.source, merged.decided_canonical) == (FacetDedupSource.UNMASK, "私の奴隷になりなさい")
    pending = by_status[FacetDedupStatus.PENDING]
    assert (pending.source, pending.suggested_canonical, set(pending.names)) == (
        FacetDedupSource.UNMASK,
        "痴女電車",
        {"痴女電車", "痴●電車"},
    )
    assert "痴漢電車" in (pending.reason or "")


@pytest.mark.parametrize(
    ("enabled", "auto_merge", "rows"),
    [
        pytest.param(True, False, [FacetDedupStatus.PENDING], id="关闭自动合并时进审核"),
        pytest.param(False, True, [], id="关闭打码还原时不做"),
    ],
)
@pytest.mark.asyncio
async def test_masked_series_switches(
    repo: Repository, enabled: bool, auto_merge: bool, rows: list[FacetDedupStatus]
) -> None:
    await _series(repo, {"私の奴●になりなさい": 3, "私の奴隷になりなさい": 1})

    await FacetDedupHandler(repo, _unmask_hot(enabled=enabled, auto_merge=auto_merge)).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )

    found, _ = await repo.list_facet_dedup_reviews()
    assert [r.status for r in found] == rows
    assert all(r.source is FacetDedupSource.UNMASK for r in found)


@pytest.mark.asyncio
async def test_rejected_masked_pair_is_not_proposed_again(repo: Repository) -> None:
    await _series(repo, {"痴●電車": 1, "痴女電車": 1})
    handler = FacetDedupHandler(repo, _unmask_hot())
    await handler.handle(FacetDedupPayload(kind=FacetKind.SERIES))
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.id is not None
    await repo.reject_facet_dedup(row.id)

    result = await handler.handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert result.result is not None and result.result.pending == 0


@pytest.mark.asyncio
async def test_auto_only_key_merges_same_key_but_never_calls_llm_and_keeps_other_pending(repo: Repository) -> None:
    """批量刮削后的自动查重 (auto_only_key): 只合并比对键相同的; 不调大模型, 高把握的组也不自动合并; 既有待审行不被冲掉."""
    await _studios(
        repo,
        {"SWITCH（SWITCH）": 1, "SWITCH(SWITCH)": 3, "エスワン": 4, "S1 NO.1 STYLE": 9, "Moodyz": 5, "Moodyz Diva": 2},
    )
    # 先手动跑一次 (带大模型): 大模型的高把握组自动合并、规则候选进待审.
    grouper = FakeGrouper([[_group(["エスワン", "S1 NO.1 STYLE"], canonical="エスワン", confidence=0.99)]])
    await FacetDedupHandler(repo, _hot(FacetDedupConfig(llm_auto_merge_kinds=[])), grouper=grouper).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO)
    )
    before = {
        tuple(sorted(r.names)) for r in (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[0]
    }
    assert ("S1 NO.1 STYLE", "エスワン") in before

    from amane.db.models import Studio

    async with repo._write_session() as session:
        for i, name in enumerate(["Alpha（X）", "Alpha(X)", "Alpha(X)"]):
            if i < 2:
                session.add(Studio(name=name))
            session.add(Metadata(number=f"ALPHA-{i}", studio=name))
        await session.commit()
    auto = FakeGrouper([[_group(["Moodyz", "Moodyz Diva"], confidence=0.99)]])
    result = await FacetDedupHandler(repo, _hot(), grouper=auto).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO, auto_only_key=True)
    )

    assert auto.calls == []  # 不调大模型
    assert result.result is not None and result.result.auto_merged == 1  # 只有同键的并了
    assert await _entity_names(repo) == [
        "Alpha(X)",
        "Moodyz",
        "Moodyz Diva",
        "S1 NO.1 STYLE",
        "SWITCH(SWITCH)",
        "エスワン",
    ]
    pending = {
        tuple(sorted(r.names)) for r in (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[0]
    }
    assert before <= pending  # 手动那次的待审行还在
    assert ("Moodyz", "Moodyz Diva") in pending  # 规则候选进待审


@pytest.mark.asyncio
async def test_auto_only_key_keeps_glyph_variant_director_names_pending(repo: Repository) -> None:
    """自动查重: 比对键带繁简转换, 葉山/叶山 这类字形不同的导演名交人工, 只差全半角的照常自动合并."""
    await _directors(repo, {"葉山": 3, "叶山": 1, "K.C.武田": 4, "KC武田": 1})

    result = await FacetDedupHandler(repo, _hot()).handle(
        FacetDedupPayload(kind=FacetKind.DIRECTOR, auto_only_key=True)
    )

    assert result.result is not None and result.result.auto_merged == 1
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [sorted(r.names) for r in pending] == [["叶山", "葉山"]]
    assert "字形" in (pending[0].reason or "")


async def _series_films(repo: Repository, films: Sequence[tuple[str, str, str, str | None]]) -> None:
    """``(番号, 系列名, 片名, DMM 系列编号)``: 造系列实体与影片, 有编号的把 dmm 快照写成同名同编号."""
    from amane.db.models import Series

    async with repo._write_session() as session:
        for name in dict.fromkeys(series for _n, series, _t, _i in films):
            session.add(Series(name=name))
        for number, series, title, series_id in films:
            raw = {"dmm": {"series": series, "series_id": series_id}} if series_id else {}
            session.add(Metadata(number=number, series=series, title=title, raw=raw))
        await session.commit()


async def _series_run(repo: Repository, **dedup: object) -> None:
    config = FacetDedupConfig(**dedup)  # type: ignore[arg-type]
    await FacetDedupHandler(repo, _hot(config)).handle(FacetDedupPayload(kind=FacetKind.SERIES))


@pytest.mark.asyncio
async def test_same_dmm_series_id_merges_different_spellings(repo: Repository) -> None:
    await _series_films(
        repo,
        [
            ("A-1", "ソープ嬢の誘惑", "t", "100"),
            ("A-2", "ソープ嬢の誘惑", "t", "100"),
            ("A-3", "ソープ嬢の誘惑★", "t", "100"),
            ("B-1", "全然違う系列名です", "t", "200"),
        ],
    )
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.AUTO_MERGED
    assert "DMM 系列编号 100" in row.reason
    assert sorted(row.names) == sorted(["ソープ嬢の誘惑", "ソープ嬢の誘惑★"])
    assert row.decided_canonical == "ソープ嬢の誘惑"
    assert await _entity_names(repo, FacetKind.SERIES) == sorted(["全然違う系列名です", "ソープ嬢の誘惑"])


@pytest.mark.asyncio
async def test_different_dmm_series_ids_never_merge_even_if_glyphs_match(repo: Repository) -> None:
    await _series_films(
        repo,
        [("A-1", "気持ち学園物語", "t", "100"), ("A-2", "氣持ち學園物語", "t", "200")],
    )
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert all(r.status is not FacetDedupStatus.AUTO_MERGED for r in rows)
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2


@pytest.mark.asyncio
async def test_old_and_new_glyphs_merge_without_ids(repo: Repository) -> None:
    await _series_films(repo, [("A-1", "気持ち学園物語", "t", None), ("A-2", "氣持ち學園物語", "t", None)])
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.AUTO_MERGED
    assert "字体" in row.reason


@pytest.mark.asyncio
async def test_ambiguous_glyph_only_goes_pending(repo: Repository) -> None:
    await _series_films(repo, [("A-1", "芸能界の秘密", "t", None), ("A-2", "藝能界の秘密", "t", None)])
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.PENDING
    assert "芸 / 藝" in row.reason
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2


@pytest.mark.asyncio
async def test_misused_quote_between_letters_merges(repo: Repository) -> None:
    await _series_films(repo, [("A-1", "OFFICE K」S", "t", None), ("A-2", "OFFICE K’S", "t", None)])
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.AUTO_MERGED


@pytest.mark.asyncio
async def test_actor_glyph_variants_only_go_pending(repo: Repository) -> None:
    from amane.db.models import Actor

    async with repo._write_session() as session:
        session.add(Actor(name="広瀬ゆり"))
        session.add(Actor(name="廣瀬ゆり"))
        await session.commit()
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.ACTOR))
    rows, _ = await repo.list_facet_dedup_reviews()
    assert all(r.status is not FacetDedupStatus.AUTO_MERGED for r in rows)


@pytest.mark.parametrize(
    ("first", "second", "wanted"),
    [
        ("スーパーモデル学園", "スパーモデル学園", "长音"),
        ("ブラック企業物語", "ブラツク企業物語", "小假名"),
        ("駅前痴漢電車大全集1", "駅前痴漢電車大全集2", "末尾数字"),
        ("宝瀬博教物語", "宮瀬博教物語", "一个汉字"),
    ],
)
@pytest.mark.asyncio
async def test_near_spellings_go_pending_with_the_difference(
    repo: Repository, first: str, second: str, wanted: str
) -> None:
    await _series_films(repo, [("A-1", first, "t", None), ("A-2", first, "t", None), ("A-3", second, "t", None)])
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    near = [r for r in rows if len(r.names) == 2]
    assert len(near) == 1
    assert near[0].status is FacetDedupStatus.PENDING
    assert wanted in near[0].reason
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2


@pytest.mark.asyncio
async def test_near_spellings_with_different_dmm_ids_are_not_proposed(repo: Repository) -> None:
    await _series_films(repo, [("A-1", "駅前痴漢電車大全集1", "t", "1"), ("A-2", "駅前痴漢電車大全集2", "t", "2")])
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert not [r for r in rows if len(r.names) == 2]


@pytest.mark.asyncio
async def test_series_that_are_a_title_or_too_short_go_pending_as_single_names(repo: Repository) -> None:
    await _series_films(
        repo,
        [
            ("PRED-765", "大学に入り直した妻の寝取られ話。", "大学に入り直した妻の寝取られ話。", None),
            ("NHDTB-702", "B", "何かの片名です", None),
            ("SSIS-001", "SSIS-001", "なにか", None),
            ("U-1", "実在する本物の系列", "実在する本物の系列 第一話", None),
            ("U-2", "実在する本物の系列", "実在する本物の系列 第二話", None),
        ],
    )
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    flagged = {r.names[0]: r for r in rows if len(r.names) == 1}
    assert set(flagged) == {"大学に入り直した妻の寝取られ話。", "B", "SSIS-001"}
    assert all(r.status is FacetDedupStatus.PENDING for r in flagged.values())
    assert "片名" in flagged["大学に入り直した妻の寝取られ話。"].reason
    assert "过短" in flagged["B"].reason
    assert "番号" in flagged["SSIS-001"].reason
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 4


@pytest.mark.asyncio
async def test_rejected_single_series_flag_is_not_proposed_again(repo: Repository) -> None:
    await _series_films(repo, [("NHDTB-702", "B", "何かの片名です", None)])
    await _series_run(repo)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.id is not None
    await repo.reject_facet_dedup(row.id)
    await _series_run(repo)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.status for r in rows] == [FacetDedupStatus.REJECTED]


@pytest.mark.asyncio
@pytest.mark.parametrize("films", [1, 2])
@pytest.mark.parametrize(
    ("site", "name", "asked"),
    [
        ("mgstage", "尻。", False),
        ("official", "尻。", False),
        ("javdb", "尻。", True),
        ("local_nfo", "尻。", True),
        ("official", "ABC-001", True),
    ],
)
async def test_short_series_name_given_by_an_official_site_is_not_flagged(
    repo: Repository, films: int, site: str, name: str, asked: bool
) -> None:
    await _series_rows(repo, [(f"A-{i}", name, "S", {site: {"series": name}}) for i in range(films)])
    await _series_run(repo)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.names for r in rows] == ([[name]] if asked else [])


async def _series_rows(
    repo: Repository, rows: Sequence[tuple[str, str, str | None, dict[str, dict[str, Any]]]]
) -> None:
    """``(番号, 系列名, 片商, raw)``: 直接造系列实体与影片, raw 原样写入 (用来放各站快照)."""
    from amane.db.models import Series

    async with repo._write_session() as session:
        for name in dict.fromkeys(series for _n, series, _s, _r in rows):
            session.add(Series(name=name))
        for number, series, studio, raw in rows:
            session.add(Metadata(number=number, series=series, studio=studio, title="t", raw=raw))
        await session.commit()


def _snap(site: str, name: str, series_id: str) -> dict[str, dict[str, Any]]:
    return {site: {"series": name, "series_id": series_id}}


@pytest.mark.asyncio
async def test_glyph_variants_with_disjoint_studios_go_pending(repo: Repository) -> None:
    await _series_rows(
        repo,
        [("A-1", "気持ち学園物語", "SOD", {}), ("A-2", "氣持ち學園物語", "MOODYZ", {})],
    )
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.PENDING
    assert "片商不同" in (row.reason or "")
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2


@pytest.mark.asyncio
async def test_glyph_variants_with_shared_studio_still_merge(repo: Repository) -> None:
    await _series_rows(
        repo,
        [
            ("A-1", "気持ち学園物語", "SOD", {}),
            ("A-2", "氣持ち學園物語", "SOD", {}),
            ("A-3", "氣持ち學園物語", None, {}),
        ],
    )
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.AUTO_MERGED


@pytest.mark.asyncio
async def test_auto_only_key_keeps_series_id_and_glyph_merges_pending(repo: Repository) -> None:
    await _series_films(
        repo,
        [
            ("A-1", "ソープ嬢の誘惑", "t", "100"),
            ("A-2", "ソープ嬢の誘惑★", "t", "100"),
            ("G-1", "気持ち学園物語", "t", None),
            ("G-2", "氣持ち學園物語", "t", None),
        ],
    )
    await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=True))).handle(
        FacetDedupPayload(kind=FacetKind.SERIES, auto_only_key=True)
    )
    rows, _ = await repo.list_facet_dedup_reviews()
    assert all(r.status is FacetDedupStatus.PENDING for r in rows)
    assert {tuple(sorted(r.names)) for r in rows if len(r.names) == 2} == {
        tuple(sorted(["ソープ嬢の誘惑", "ソープ嬢の誘惑★"])),
        tuple(sorted(["気持ち学園物語", "氣持ち學園物語"])),
    }
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 4


@pytest.mark.asyncio
async def test_snapshot_name_that_does_not_match_the_library_is_not_trusted(repo: Repository) -> None:
    await _series_rows(
        repo,
        [
            ("A-1", "ソープ嬢の誘惑", None, _snap("dmm", "まったく別の系列", "100")),
            ("A-2", "ソープ嬢の誘惑★", None, _snap("dmm", "さらに別の系列", "100")),
        ],
    )
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert all("DMM 系列编号" not in (r.reason or "") for r in rows)
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2


@pytest.mark.asyncio
async def test_a_name_with_two_ids_is_not_merged_by_id(repo: Repository) -> None:
    await _series_rows(
        repo,
        [
            ("A-1", "ソープ嬢の誘惑", None, _snap("dmm", "ソープ嬢の誘惑", "100")),
            ("A-2", "ソープ嬢の誘惑", None, _snap("dmm", "ソープ嬢の誘惑", "200")),
            ("A-3", "ソープ嬢の誘惑★", None, _snap("dmm", "ソープ嬢の誘惑★", "100")),
        ],
    )
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert all(r.status is not FacetDedupStatus.AUTO_MERGED for r in rows)
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2


@pytest.mark.asyncio
async def test_r18dev_only_ids_merge_and_dmm_spelling_is_the_canonical_name(repo: Repository) -> None:
    await _series_rows(
        repo,
        [
            ("A-1", "ソープ嬢の誘惑", None, _snap("r18dev:jp", "ソープ嬢の誘惑", "100")),
            ("A-2", "ソープ嬢の誘惑", None, _snap("r18dev:jp", "ソープ嬢の誘惑", "100")),
            ("A-3", "ソープ嬢乃誘惑", None, _snap("r18dev:jp", "ソープ嬢乃誘惑", "100")),
        ],
    )
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.AUTO_MERGED
    assert row.decided_canonical == "ソープ嬢の誘惑"  # 没有 DMM 快照: 按影片数

    await _series_rows(
        repo,
        [
            ("B-1", "別名の系列です", None, _snap("r18dev:jp", "別名の系列です", "300")),
            ("B-2", "別名の系列です", None, _snap("r18dev:jp", "別名の系列です", "300")),
            ("B-3", "別名乃系列です", None, _snap("dmm", "別名乃系列です", "300")),
        ],
    )
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    merged = [r for r in rows if "別名" in r.names[0]]
    assert [r.decided_canonical for r in merged] == ["別名乃系列です"]  # DMM 当前的写法, 不按影片数


@pytest.mark.asyncio
async def test_known_dmm_series_is_not_flagged_as_a_title(repo: Repository) -> None:
    await _series_rows(
        repo,
        [
            (
                "PRED-765",
                "大学に入り直した妻の寝取られ話。",
                None,
                _snap("dmm", "大学に入り直した妻の寝取られ話。", "9"),
            ),
        ],
    )
    await _series_run(repo)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert rows == []


@pytest.mark.asyncio
async def test_director_glyph_variants_go_pending_in_manual_runs(repo: Repository) -> None:
    await _directors(repo, {"広瀬博教": 3, "廣瀬博教": 1})
    await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=True))).handle(
        FacetDedupPayload(kind=FacetKind.DIRECTOR)
    )
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.status for r in rows] == [FacetDedupStatus.PENDING]


@pytest.mark.asyncio
async def test_tag_glyph_variants_do_not_use_the_old_new_glyph_step(repo: Repository) -> None:
    from amane.db.models import Tag

    async with repo._write_session() as session:
        session.add(Tag(name="気持ち学園"))
        session.add(Tag(name="氣持ち學園"))
        await session.commit()
    result = await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=True))).handle(
        FacetDedupPayload(kind=FacetKind.TAG, auto_only_key=True)
    )
    assert result.result is not None and result.result.auto_merged == 0


@pytest.mark.asyncio
async def test_rejecting_a_pair_does_not_hide_a_single_name_hint_and_pair_is_not_linked_again(
    repo: Repository,
) -> None:
    await _series_films(
        repo,
        [
            ("A-1", "スーパーモデル学園", "スーパーモデル学園", None),
            ("A-2", "スパーモデル学園", "t", None),
        ],
    )
    await _series_run(repo)
    pair = [r for r in (await repo.list_facet_dedup_reviews())[0] if len(r.names) == 2]
    assert len(pair) == 1 and pair[0].id is not None
    await repo.reject_facet_dedup(pair[0].id)
    await _series_run(repo)
    rows, _ = await repo.list_facet_dedup_reviews()
    pending = [r for r in rows if r.status is FacetDedupStatus.PENDING]
    assert [r.names for r in pending] == [["スーパーモデル学園"]]  # 单名提示仍在; 这一对不再提


@pytest.mark.asyncio
async def test_oversized_near_group_is_counted(repo: Repository) -> None:
    names = [f"ああいうえお{c}かきくけこ" for c in "さしすせそたちつてとな"]
    await _series_films(repo, [(f"A-{i}", name, "t", None) for i, name in enumerate(names)])
    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert result.result is not None and result.result.near_oversized >= 1


@pytest.mark.asyncio
async def test_auto_only_key_single_name_hint_survives_a_rejected_pair(repo: Repository) -> None:
    await _series_films(
        repo,
        [("A-1", "スーパーモデル学園", "スーパーモデル学園", None), ("A-2", "スパーモデル学園", "t", None)],
    )
    await _series_run(repo)
    [pair] = [r for r in (await repo.list_facet_dedup_reviews())[0] if len(r.names) == 2]
    assert pair.id is not None
    await repo.reject_facet_dedup(pair.id)
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES, auto_only_key=True))
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [r.names for r in pending] == [["スーパーモデル学園"]]


@pytest.mark.asyncio
async def test_same_dmm_id_with_a_masked_spelling_goes_pending(repo: Repository) -> None:
    await _series_rows(
        repo,
        [
            ("A-1", "ぜーんぶ初体験セックス開発 3本番", None, _snap("dmm", "ぜーんぶ初体験セックス開発 3本番", "7")),
            ("A-2", "ぜーんぶ初体験セックス開発 ●本番", None, _snap("dmm", "ぜーんぶ初体験セックス開発 ●本番", "7")),
        ],
    )
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.status for r in rows] == [FacetDedupStatus.PENDING]
    assert "打码" in (rows[0].reason or "")


def test_paren_note_pairs_pair_only_with_the_base_name() -> None:
    """``A（B）`` 只与括号前的 ``A`` 成对, 括号里的上级厂牌 ``B`` 不拉进来."""
    from amane.handlers.facet_dedup import paren_note_pairs

    entities = [
        _entity(1, "ゴールドバグ", "ゴールドバグ"),
        _entity(2, "ゴールドバグ（バミューダ/妄想族）", "ゴールドバグ(バミューダ妄想族)"),
        _entity(3, "バミューダ/妄想族", "バミューダ妄想族"),
    ]
    assert [set(g) for g in paren_note_pairs(entities)] == [{"ゴールドバグ", "ゴールドバグ（バミューダ/妄想族）"}]


def test_similar_pairs_catch_inserted_middle_text_with_shared_studio() -> None:
    from amane.handlers.facet_dedup import similar_pairs
    from amane.utils.name_key import match_key

    names = [
        "絶頂後にぶっちぎりの追撃弾丸ピストン",
        "絶頂後にぶっちぎりの追撃弾丸中出しピストン",
        "乳首をず〜っとこねくりっ放し性交",
        "乳首こねくり性交",
        "スカート巾着 固定媚薬バイブ痴漢",
        "固定媚薬バイブ中出し痴漢",
        "復讐スイートルーム",
        "脅迫スイートルーム",
    ]
    entities = [_entity(i, n, match_key(n)) for i, n in enumerate(names, start=1)]
    studios = {n: {"S"} for n in names}
    found = {frozenset(g) for g in similar_pairs(entities, studios)}
    assert frozenset(names[0:2]) in found and frozenset(names[2:4]) in found and frozenset(names[4:6]) in found
    assert frozenset(names[6:8]) not in found  # 两边各换一段: 并列的不同系列
    # 片商没有交集时, 只有「短的整体是长的子序列且公共块够长」才提
    assert {frozenset(g) for g in similar_pairs(entities, {})} == {frozenset(names[0:2])}


@pytest.mark.asyncio
async def test_custom_marker_is_stripped_by_rename_or_merge(repo: Repository) -> None:
    await _series(repo, {"(自定义)制服美少女": 2, "(自定义)優等生調教": 1, "優等生調教": 3})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert result.result is not None and result.result.auto_merged == 2
    assert await _entity_names(repo, FacetKind.SERIES) == ["優等生調教", "制服美少女"]
    rows, _ = await repo.list_facet_dedup_reviews()
    assert {r.decided_canonical for r in rows} == {"制服美少女", "優等生調教"}
    assert all(r.status is FacetDedupStatus.AUTO_MERGED for r in rows)
    async with repo._session() as session:
        from sqlmodel import select

        assert {m.series for m in (await session.exec(select(Metadata))).all()} == {"制服美少女", "優等生調教"}


@pytest.mark.asyncio
async def test_trailing_period_series_merge_and_id_conflict_goes_pending(repo: Repository) -> None:
    await _series_films(repo, [("A-1", "ヲタサーの姫。", "t", None), ("A-2", "ヲタサーの姫", "t", None)])
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.AUTO_MERGED and "句末标点" in row.reason

    # 两个系列在 DMM 上编号不同: 仍提出, 但进审核
    await _series_films(repo, [("B-1", "別の姫。", "t", "1"), ("B-2", "別の姫", "t", "2")])
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [sorted(r.names) for r in rows] == [["別の姫", "別の姫。"]]
    assert "编号不同" in rows[0].reason


class _DecliningGrouper:
    async def group(self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]):
        return []


@pytest.mark.asyncio
async def test_paren_note_publisher_pair_stays_pending_when_llm_declines(repo: Repository) -> None:
    await _studios(repo, {"ゴールドバグ": 3, "ゴールドバグ（バミューダ/妄想族）": 1, "バミューダ/妄想族": 2})
    hot = _hot()
    handler = FacetDedupHandler(repo, hot, grouper=_DecliningGrouper())

    await handler.handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    # 「妄想族」挂在两个牌子 (ゴールドバグ / バミューダ) 之后, 取值层能确认它是一家片商: 括号复合名按片商取上级「妄想族」, 不等于「ゴールドバグ」,
    # 不再与它配对 (旧口径配对并进品牌名是错的); 库里没有「妄想族」实体、复合名还有影片, 提成单名待审
    assert [r for r in rows if len(r.names) == 2] == []
    assert sorted(r.names[0] for r in rows if len(r.names) == 1) == [
        "ゴールドバグ（バミューダ/妄想族）",
        "バミューダ/妄想族",
    ]


@pytest.mark.asyncio
async def test_wildcard_series_with_several_full_names_gets_no_suggestion(repo: Repository) -> None:
    await _series(repo, {"デカ尻○○の当てゲーム": 3, "デカ尻CAの当てゲーム": 3, "デカ尻人妻の当てゲーム": 7})

    await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    unmask = [r for r in rows if r.source is FacetDedupSource.UNMASK]
    assert sorted(sorted(r.names) for r in unmask) == [
        ["デカ尻CAの当てゲーム", "デカ尻○○の当てゲーム"],
        ["デカ尻○○の当てゲーム", "デカ尻人妻の当てゲーム"],
    ]
    assert all(r.suggested_canonical is None for r in unmask)
    assert not any(
        set(r.names) >= {"デカ尻CAの当てゲーム", "デカ尻人妻の当てゲーム", "デカ尻○○の当てゲーム"} for r in rows
    )


async def _titled_films(
    repo: Repository, films: Sequence[tuple[str, str, str, dict[str, str]]], *, series_id: str = "9", dmm_name: str
) -> None:
    """``(番号, 库里系列名, 发售日, {来源: 片名})``: 每部片的 dmm 快照系列写成 ``dmm_name``、编号 ``series_id``, 并带各来源的片名."""
    from amane.db.models import Series

    async with repo._write_session() as session:
        for name in dict.fromkeys(series for _n, series, _r, _t in films):
            session.add(Series(name=name))
        for number, series, release, titles in films:
            raw: dict[str, dict[str, Any]] = {site: {"title": title} for site, title in titles.items()}
            raw["dmm"] = {**raw.get("dmm", {}), "series": dmm_name, "series_id": series_id}
            session.add(Metadata(number=number, series=series, studio="t", title="t", release=release, raw=raw))
        await session.commit()


async def _wildcard_pair(
    repo: Repository, full_source: str, full: str = "町内キャンプNTR", masked: str = "○○キャンプNTR"
) -> None:
    """打码写法 (DMM 快照也是它, 2023 年, 片名带打码) 与唯一的完整写法 (2021 年, 片名里的完整字写在 ``full_source`` 站) 在同一个 DMM 编号下: 规则 b 的数据."""
    films = [(f"A-{i}", masked, f"2023-01-0{i + 1}", {"dmm": f"{masked}の夏 {i}"}) for i in range(2)]
    films += [(f"B-{i}", full, f"2021-01-0{i + 1}", {full_source: f"{full}の夏 {i}"}) for i in range(2)]
    await _titled_films(repo, films, dmm_name=masked)


async def _assert_unmask_goes_pending(repo: Repository, hot: HotSettings, full: str, masked: str, why: str) -> None:
    """不能还原成完整写法时 (用户 12-17 定): 同一个 DMM 编号下照样自动合并, 取 DMM 写法 (打码原样保留), 不进待审."""
    await FacetDedupHandler(repo, hot).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert await _entity_names(repo, FacetKind.SERIES) == [masked]
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert pending == []
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert row.decided_canonical == masked and sorted(row.names) == sorted([full, masked])
    assert why in (row.reason or "")


@pytest.mark.asyncio
async def test_dmm_series_merge_carries_the_catalog_link_to_the_target(repo: Repository) -> None:
    """C1 的合并走 ``merge_scalar_facets``: 来源 (打码写法) 的清单关联跟到合并后的名字上 (PR 271 的 ``carry_links_on_merge``)."""
    from sqlmodel import select

    from amane.db.models import Series, SeriesCatalog, SeriesCatalogLink

    await _wildcard_pair(repo, "official")
    async with repo._write_session() as session:
        catalog = SeriesCatalog(dmm_series_id="9", name="○○キャンプNTR")
        session.add(catalog)
        await session.flush()
        masked = (await session.exec(select(Series).where(Series.name == "○○キャンプNTR"))).one()
        assert masked.id is not None and catalog.id is not None
        session.add(SeriesCatalogLink(series_id=masked.id, catalog_id=catalog.id))
        await session.commit()

    await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert await _entity_names(repo, FacetKind.SERIES) == ["町内キャンプNTR"]
    async with repo._session() as session:
        target = (await session.exec(select(Series).where(Series.name == "町内キャンプNTR"))).one()
        link = await session.get(SeriesCatalogLink, target.id)
        assert link is not None and link.catalog_id is not None


@pytest.mark.asyncio
async def test_same_dmm_id_mask_and_full_name_merge_even_when_the_mask_rule_is_off(repo: Repository) -> None:
    """同一个 DMM 编号下有两种 DMM 写法 (一打码一完整), 还原开关关着、对不上打码规则: 也自动合并 (取 DMM 写法), 不进待审."""
    masked, full = "愛を確かめて○○を3時間", "愛を確かめて同僚を3時間"
    await _series_rows(
        repo,
        [(f"F{i}", full, "J", _snap("dmm", full, "77")) for i in range(2)]
        + [(f"M{i}", masked, "J", _snap("dmm", masked, "77")) for i in range(2)],
    )
    await FacetDedupHandler(repo, _unmask_hot(enabled=False)).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert await _entity_names(repo, FacetKind.SERIES) == [masked]  # 规则 c: 没有网上片名证据, 取打码的 DMM 写法
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert "规则 c" in (row.reason or "")
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert pending == []


@pytest.mark.asyncio
async def test_dmm_series_restore_needs_a_source_other_than_the_old_nfo(repo: Repository) -> None:
    """完整写法只有旧 NFO (local_nfo) 写过: 不当依据, 规则 c 取 DMM 写法 (不进待审)."""
    await _wildcard_pair(repo, "local_nfo")
    await _assert_unmask_goes_pending(repo, _unmask_hot(), "町内キャンプNTR", "○○キャンプNTR", "规则 c")


@pytest.mark.asyncio
async def test_dmm_series_restore_respects_the_unmask_switch(repo: Repository) -> None:
    await _wildcard_pair(repo, "official")
    await _assert_unmask_goes_pending(repo, _unmask_hot(enabled=False), "町内キャンプNTR", "○○キャンプNTR", "开关关着")


@pytest.mark.asyncio
async def test_dmm_series_restore_respects_the_minor_words_switch(repo: Repository) -> None:
    await _wildcard_pair(repo, "official", "インターンシップ女子校生", "インターンシップ女子○生")
    hot = _unmask_hot()
    hot.unmask = hot.unmask.model_copy(update={"minor_words": False})
    await _assert_unmask_goes_pending(
        repo, hot, "インターンシップ女子校生", "インターンシップ女子○生", "涉及未成年的词"
    )


@pytest.mark.asyncio
async def test_dmm_series_restore_of_a_minor_word_goes_ahead_when_the_switch_is_on(repo: Repository) -> None:
    await _wildcard_pair(repo, "official", "インターンシップ女子校生", "インターンシップ女子○生")
    await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert await _entity_names(repo, FacetKind.SERIES) == ["インターンシップ女子校生"]


@pytest.mark.asyncio
async def test_wildcard_series_with_same_dmm_id_pairs_with_the_only_full_name(repo: Repository) -> None:
    await _wildcard_pair(repo, "official")

    await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    # 同一个 DMM 系列编号: 自动合并成唯一还原出的完整写法, 不再转人工
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert pending == []
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert sorted(row.names) == ["○○キャンプNTR", "町内キャンプNTR"]
    assert row.decided_canonical == "町内キャンプNTR" and row.source is FacetDedupSource.KEY
    assert await _entity_names(repo, FacetKind.SERIES) == ["町内キャンプNTR"]


@pytest.mark.asyncio
async def test_sub_series_sharing_a_wildcard_dmm_id_are_not_auto_merged(repo: Repository) -> None:
    """库里没有 ○○ 实体: CA / 人妻 两个子系列的 DMM 快照名都是「デカ尻○○…」、编号相同, 只靠通配得来的编号不是同一系列的铁证."""
    wildcard = _snap("dmm", "デカ尻○○の当てゲーム", "4029631")
    await _series_rows(
        repo,
        [
            ("A-1", "デカ尻CAの当てゲーム", "H", wildcard),
            ("A-2", "デカ尻CAの当てゲーム", "H", wildcard),
            ("B-1", "デカ尻人妻の当てゲーム", "H", wildcard),
        ],
    )
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert all(r.status is not FacetDedupStatus.AUTO_MERGED for r in rows)
    assert await _entity_names(repo, FacetKind.SERIES) == ["デカ尻CAの当てゲーム", "デカ尻人妻の当てゲーム"]


def test_similar_pairs_skip_names_from_different_studios() -> None:
    from amane.handlers.facet_dedup import similar_pairs
    from amane.utils.name_key import match_key

    short, long = "奴隷オークション", "最高級奴隷オークション"
    entities = [_entity(1, short, match_key(short)), _entity(2, long, match_key(long))]
    assert similar_pairs(entities, {short: {"Attackers"}, long: {"MOODYZ"}}) == []
    assert similar_pairs(entities, {short: {"Attackers"}, long: {"Attackers"}}) != []
    assert similar_pairs(entities, {}) != []  # 没有片商资料时仍提 (长名里有整段短名)


class _OneGroupGrouper:
    def __init__(self, names: list[str]) -> None:
        self._names = names

    async def group(self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]):
        return [FacetGroup(names=self._names, canonical=None, confidence=0.95, reason="像是同一个")]


@pytest.mark.asyncio
async def test_llm_series_group_with_disjoint_studios_goes_pending(repo: Repository) -> None:
    await _series_rows(
        repo, [("A-1", "奴隷オークション", "Attackers", {}), ("B-1", "最高級奴隷オークション", "MOODYZ", {})]
    )
    config = FacetDedupConfig(auto_merge=True, llm_auto_merge_kinds=["series"])
    grouper = _OneGroupGrouper(["奴隷オークション", "最高級奴隷オークション"])
    await FacetDedupHandler(repo, _hot(config), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.status for r in rows] == [FacetDedupStatus.PENDING]
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2


@pytest.mark.asyncio
async def test_custom_marker_rename_respects_switch_and_undo(repo: Repository) -> None:
    await _series(repo, {"(自定义)制服美少女": 2})
    await _series_run(repo, auto_merge=False)
    assert await _entity_names(repo, FacetKind.SERIES) == ["(自定义)制服美少女"]  # 自动合并关着: 不改名

    await _series_run(repo, auto_merge=True)
    assert await _entity_names(repo, FacetKind.SERIES) == ["制服美少女"]
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.id is not None
    assert await repo.undo_facet_group(row.id) is not None
    assert await _entity_names(repo, FacetKind.SERIES) == ["(自定义)制服美少女"]

    await _series_run(repo, auto_merge=True)  # 撤销过: 不再改回去
    assert await _entity_names(repo, FacetKind.SERIES) == ["(自定义)制服美少女"]


@pytest.mark.asyncio
async def test_short_studio_names_differing_by_trailing_punctuation_go_pending(repo: Repository) -> None:
    await _studios(repo, {"MAD。": 2, "MAD": 3})
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.status for r in rows] == [FacetDedupStatus.PENDING] and "很短" in rows[0].reason


@pytest.mark.asyncio
async def test_harmonized_mask_with_single_full_name_is_auto_merged_with_reason(repo: Repository) -> None:
    """和谐打码 (●) 只对上一个完整写法: 自动合并到完整写法, 依据写进合并记录 (可撤销)."""
    await _series(repo, {"彼女の●●さんは巨乳と中出しOKで僕を誘惑": 2, "彼女のお姉さんは巨乳と中出しOKで僕を誘惑": 8})

    result = await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert result.result is not None and result.result.auto_merged == 1
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert [r.suggested_canonical for r in rows] == ["彼女のお姉さんは巨乳と中出しOKで僕を誘惑"]
    assert "和谐打码" in rows[0].reason


@pytest.mark.asyncio
async def test_leading_or_trailing_placeholder_without_evidence_is_not_proposed(repo: Repository) -> None:
    await _series(repo, {"24人の○○": 1, "24人の悲鳴": 3})

    await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert not [r for r in rows if r.source is FacetDedupSource.UNMASK]


@pytest.mark.asyncio
async def test_same_dmm_id_harmonized_pair_decided_like_mask_path(repo: Repository) -> None:
    """同 DMM 编号、和谐打码 (●) 对唯一完整写法: 与打码查重同一判定 (自动合并), 不再因走「同编号」路径一律待审."""
    await _series_films(
        repo,
        [
            ("A-1", "彼女のお姉さんは巨乳", "t", "100"),
            ("A-2", "彼女のお姉さんは巨乳", "t", "100"),
            ("B-1", "彼女の●●さんは巨乳", "t", "100"),
        ],
    )
    await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert pending == []
    assert await _entity_names(repo, FacetKind.SERIES) == ["彼女のお姉さんは巨乳"]


@pytest.mark.asyncio
async def test_same_dmm_id_placeholder_needs_titles_to_carry_the_full_text(repo: Repository) -> None:
    """占位符 (○○): 同编号 (DMM 写法与系列名逐字一致) 且每部片名都含对应字才自动合并, 片名对不上的待审."""
    good = [
        ("A-1", "町内キャンプNTR", "t", "9"),
        ("B-1", "○○キャンプNTR", "町内キャンプNTR 夏の巻", "9"),
    ]
    await _series_films(repo, good)
    await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert pending == []
    assert await _entity_names(repo, FacetKind.SERIES) == ["町内キャンプNTR"]


@pytest.mark.asyncio
async def test_same_dmm_id_placeholder_with_other_title_stays_pending(repo: Repository) -> None:
    await _series_films(
        repo,
        [
            ("A-1", "町内キャンプNTR", "t", "9"),
            ("B-1", "○○キャンプNTR", "同窓会キャンプNTR", "9"),
        ],
    )
    await FacetDedupHandler(repo, _unmask_hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [sorted(r.names) for r in pending] == [["○○キャンプNTR", "町内キャンプNTR"]]
    assert sorted(await _entity_names(repo, FacetKind.SERIES)) == ["○○キャンプNTR", "町内キャンプNTR"]


async def _makers(repo: Repository, kind: FacetKind, spec: dict[str, int]) -> None:
    """片商 / 发行商实体与影片 (绕过写库期归一; 番号前缀按名字区分, 两类共用时不撞号)."""
    from amane.db.models import Publisher, Studio

    entity, column = (Studio, "studio") if kind is FacetKind.STUDIO else (Publisher, "publisher")
    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            session.add(entity(name=name))
            for _ in range(films):
                serial += 1
                number = f"{column[:3].upper()}-{serial}"
                session.add(
                    Metadata(number=number, studio=name)
                    if kind is FacetKind.STUDIO
                    else Metadata(number=number, publisher=name)
                )
        await session.commit()


HUB_COMPOSITES = {"甲社 Co/妄想族": 2, "乙社 Co/妄想族": 2}  # 库里 妄想族 挂在两个以上牌子之后: 确认它是一家片商


@pytest.mark.asyncio
async def test_composite_publisher_merges_into_the_split_brand_without_llm(repo: Repository) -> None:
    """发行商「パコパコ団とゆかいな仲間たち/妄想族」(0 片) 取品牌段正好等于库里的「パコパコ団とゆかいな仲間たち」: 复合名并进去, 不走大模型."""
    brand = "パコパコ団とゆかいな仲間たち"
    await _makers(repo, FacetKind.PUBLISHER, {brand: 96, f"{brand}/妄想族": 0, **HUB_COMPOSITES})

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(
        FacetDedupPayload(kind=FacetKind.PUBLISHER)
    )

    rows, _ = await repo.list_facet_dedup_reviews()
    merged = [r for r in rows if brand in r.names]
    assert [(r.status, sorted(r.names), r.decided_canonical) for r in merged] == [
        (FacetDedupStatus.AUTO_MERGED, sorted([brand, f"{brand}/妄想族"]), brand)
    ]
    assert "取品牌" in merged[0].reason
    assert f"{brand}/妄想族" not in await _entity_names(repo, FacetKind.PUBLISHER)
    pending, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert not [r for r in pending if brand in r.names]


@pytest.mark.asyncio
async def test_composite_studio_merges_into_the_unified_parent_not_into_the_brand(repo: Repository) -> None:
    """片商「Bermuda/Mousouzoku」(0 片) 取上级 Mousouzoku, 并进 Mousouzoku; 不并进 Bermuda (21 片), 也不给大模型把它们配对."""
    await _makers(
        repo,
        FacetKind.STUDIO,
        {"Bermuda": 21, "Bermuda/Mousouzoku": 0, "Mousouzoku": 30, "Gold/Mousouzoku": 2, "Cupid/Mousouzoku": 2},
    )

    class _Pairing:
        async def group(self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]):
            return [_group(["Bermuda", "Bermuda/Mousouzoku"], canonical="Bermuda", confidence=0.7)]

    await FacetDedupHandler(repo, _hot(), grouper=_Pairing()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    names = await _entity_names(repo)
    assert "Bermuda" in names and "Bermuda/Mousouzoku" not in names
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert not [r for r in rows if "Bermuda" in r.names]
    merged, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert [(sorted(r.names), r.decided_canonical) for r in merged if "Bermuda/Mousouzoku" in r.names] == [
        (["Bermuda/Mousouzoku", "Mousouzoku"], "Mousouzoku")
    ]


@pytest.mark.asyncio
async def test_zero_film_composites_are_not_flagged_but_real_unsure_ones_are(repo: Repository) -> None:
    """Daydreamers 这类 0 片的复合名不再生成「没能确认」待审; Daydream Fantasy Lovers (25 片, 库里只有一个牌子挂着) 仍待审."""
    await _makers(
        repo,
        FacetKind.STUDIO,
        {
            "Aaa Co/Daydreamers": 0,
            "Bbb Co/Daydreamers": 0,
            "Zeta Union/Daydream Fantasy Lovers": 25,
            "Mousouzoku": 5,
        },
    )

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    flagged = [r.names for r in rows if r.source is FacetDedupSource.RULE]
    assert flagged == [["Zeta Union/Daydream Fantasy Lovers"]]


async def _rules_add(
    repo: Repository, kind: FacetKind, rows: Sequence[tuple[str, str]], *, manual: bool = False
) -> None:
    from amane.db.models import FacetRule, FacetRuleAction, FacetRuleOrigin

    async with repo._write_session() as session:
        for source, target in rows:
            session.add(
                FacetRule(
                    kind=kind,
                    source_name=source,
                    action=FacetRuleAction.ALIAS,
                    target_name=target,
                    origin=FacetRuleOrigin.MANUAL if manual else FacetRuleOrigin.R18DEV,
                )
            )
        await session.commit()


async def _rule_targets(repo: Repository, kind: FacetKind) -> dict[str, str | None]:
    from sqlmodel import col, select

    from amane.db.models import FacetRule

    async with repo._session() as session:
        rows = (await session.exec(select(FacetRule).where(col(FacetRule.kind) == kind))).all()
    return {r.source_name: r.target_name for r in rows}


# 日文上级「エマニエル」在规则里 5 条指向 Emmanuelle (达到统一写法的门槛: 至少 3 条): 取值层按原值把它统一成 Emmanuelle
EMMANUELLE_RULES = [(f"局{i}/エマニエル", f"Bu{i} Co/Emmanuelle") for i in range(5)]


@pytest.mark.asyncio
async def test_composite_with_same_named_standalone_is_not_merged_into_it_by_its_mapped_name(repo: Repository) -> None:
    """库里有一家叫 HERO 的片商时, 「Aquamall/Hero」(规则 アクアモール/エマニエル → Aquamall/Hero 的目标) 按原值上级是 Emmanuelle: 并进 Emmanuelle,
    不能并进 HERO (同名不同家), 指向它的规则也不能被改指 HERO."""
    await _makers(
        repo,
        FacetKind.STUDIO,
        {"HERO": 3, "Emmanuelle": 8, "Aquamall/Hero": 0},
    )
    await _rules_add(repo, FacetKind.STUDIO, [("アクアモール/エマニエル", "Aquamall/Hero"), *EMMANUELLE_RULES])

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    names = await _entity_names(repo)
    assert "HERO" in names and "Aquamall/Hero" not in names
    targets = await _rule_targets(repo, FacetKind.STUDIO)
    assert targets["アクアモール/エマニエル"] == "Emmanuelle"
    merged, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert [(sorted(r.names), r.decided_canonical) for r in merged] == [(["Aquamall/Hero", "Emmanuelle"], "Emmanuelle")]
    assert "原值" in merged[0].reason and "composite_parent" in merged[0].reason


@pytest.mark.asyncio
async def test_composite_whose_raw_parent_has_no_entity_is_left_alone(repo: Repository) -> None:
    """原值上级统一成 Emmanuelle, 但库里没有 Emmanuelle 实体、只有同名不同家的 HERO: 不并 (并进 HERO 会改写规则, 取值会变成 HERO)."""
    await _makers(repo, FacetKind.STUDIO, {"HERO": 3, "Aquamall/Hero": 0})
    await _rules_add(repo, FacetKind.STUDIO, [("アクアモール/エマニエル", "Aquamall/Hero"), *EMMANUELLE_RULES])

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert "Aquamall/Hero" in await _entity_names(repo)
    assert (await _rule_targets(repo, FacetKind.STUDIO))["アクアモール/エマニエル"] == "Aquamall/Hero"


@pytest.mark.asyncio
async def test_declined_single_composite_is_not_auto_merged(repo: Repository) -> None:
    """用户驳回过「AC/DC」单名待审 (确认它本来就带斜杠): 即使库里有「DC」, 也不自动并."""
    from amane.db.models import FacetDedupReview

    await _makers(repo, FacetKind.STUDIO, {"DC": 4, "AC/DC": 2, "Xx Co/DC": 1, "Yy Co/DC": 1})
    async with repo._write_session() as session:
        session.add(
            FacetDedupReview(
                kind=FacetKind.STUDIO,
                names=["AC/DC"],
                counts={},
                reason="r",
                source=FacetDedupSource.RULE,
                status=FacetDedupStatus.REJECTED,
            )
        )
        await session.commit()

    result = await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO)
    )

    assert "AC/DC" in await _entity_names(repo)
    assert result.result is not None and result.result.skipped >= 1


@pytest.mark.asyncio
async def test_paren_note_pair_still_goes_pending_when_llm_declines(repo: Repository) -> None:
    """大模型没分组时, 括号注记写法 VIVID（ドリームチケット） 与 VIVID 仍作为强候选进待审 (没有斜杠, 不走复合名拆分)."""
    await _makers(repo, FacetKind.PUBLISHER, {"VIVID": 5, "VIVID（ドリームチケット）": 2})

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(
        FacetDedupPayload(kind=FacetKind.PUBLISHER)
    )

    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [(sorted(r.names), r.suggested_canonical, r.source) for r in rows] == [
        (sorted(["VIVID", "VIVID（ドリームチケット）"]), "VIVID", FacetDedupSource.RULE)
    ]


@pytest.mark.asyncio
async def test_confirmed_composite_with_films_gets_its_own_reason(repo: Repository) -> None:
    """能拆、拆完应为什么、库里还没有拆好的实体、影片还是复合写法: 理由写「用缓存重新合并后会拆开」, 不再写「没能确认」."""
    await _makers(repo, FacetKind.PUBLISHER, {"全日本カメコ協同組合/妄想族": 3, **HUB_COMPOSITES})

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(
        FacetDedupPayload(kind=FacetKind.PUBLISHER)
    )

    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    mine = [r for r in rows if r.names == ["全日本カメコ協同組合/妄想族"]]
    assert len(mine) == 1 and "全日本カメコ協同組合」" in mine[0].reason and "重新合并" in mine[0].reason
    assert "没能确认" not in mine[0].reason


@pytest.mark.asyncio
async def test_merging_a_composite_retargets_inbound_rules_even_with_a_manual_back_rule(repo: Repository) -> None:
    """手动规则「品牌 → 品牌/妄想族」存在时, 复合名并进品牌: r18dev 规则「All-Japan → 品牌/妄想族」改指品牌 (回指的手动规则不动)."""
    brand = "全日本カメコ協同組合"
    await _makers(repo, FacetKind.PUBLISHER, {brand: 2, f"{brand}/妄想族": 0, **HUB_COMPOSITES})
    await _rules_add(repo, FacetKind.PUBLISHER, [(brand, f"{brand}/妄想族")], manual=True)
    await _rules_add(repo, FacetKind.PUBLISHER, [("All-Japan Amateur Photographers Union", f"{brand}/妄想族")])

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(
        FacetDedupPayload(kind=FacetKind.PUBLISHER)
    )

    targets = await _rule_targets(repo, FacetKind.PUBLISHER)
    assert targets.get("All-Japan Amateur Photographers Union") == brand


MOUSOUZOKU_RULES = [(f"局{i}/妄想族", f"Bu{i} Co/Mousouzoku") for i in range(3)]  # 妄想族 统一成 Mousouzoku


@pytest.mark.asyncio
async def test_composite_without_dmm_snapshot_counts_its_own_name_as_an_origin(repo: Repository) -> None:
    """RAKI/HERO 的片只有 r18dev 快照 (没有 DMM 原值): 复合名自己也是原值. 规则 RAKI/妄想族 → RAKI/HERO 给出 Mousouzoku, 自己给出 HERO: 对不上, 不并、规则不动."""
    await _makers(repo, FacetKind.STUDIO, {"RAKI/HERO": 1, "HERO": 3, "Mousouzoku": 5})
    await _rules_add(repo, FacetKind.STUDIO, [("RAKI/妄想族", "RAKI/HERO"), *MOUSOUZOKU_RULES])

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert "RAKI/HERO" in await _entity_names(repo)
    assert (await _rule_targets(repo, FacetKind.STUDIO))["RAKI/妄想族"] == "RAKI/HERO"
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    mine = [r for r in rows if r.names == ["RAKI/HERO"]]
    assert len(mine) == 1 and "对不上" in mine[0].reason


@pytest.mark.asyncio
async def test_composite_origin_without_unified_parent_is_not_decided_by_the_english_parent(repo: Repository) -> None:
    """原值 熟女バンク/熟女卍 能确认上级, 但 熟女卍 没有统一写法、也和复合名自己的上级 Emmanuelle 不同键: 不能退回英文上级并进 Emmanuelle."""
    await _makers(repo, FacetKind.STUDIO, {"Jukujo Bank/Emmanuelle": 0, "Emmanuelle": 5, "熟女卍": 2})
    await _rules_add(repo, FacetKind.STUDIO, [("熟女バンク/熟女卍", "Jukujo Bank/Emmanuelle")])

    await FacetDedupHandler(repo, _hot(), grouper=_DecliningGrouper()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert "Jukujo Bank/Emmanuelle" in await _entity_names(repo)
    assert (await _rule_targets(repo, FacetKind.STUDIO))["熟女バンク/熟女卍"] == "Jukujo Bank/Emmanuelle"


# ---- 系列「名字相近」: DMM 系列编号互不相同 -> 程序判不同 / 候选组完整送大模型 ----


async def _rows(repo: Repository, *statuses: FacetDedupStatus) -> list[Any]:
    rows, _ = await repo.list_facet_dedup_reviews(statuses=list(statuses) or None)
    return rows


async def _set_series_id(repo: Repository, number: str, series_id: str) -> None:
    async with repo._write_session() as session:
        from sqlmodel import col, select

        row = (await session.exec(select(Metadata).where(col(Metadata.number) == number))).one()
        raw = dict(row.raw or {})
        dmm = dict(raw["dmm"])
        dmm["series_id"] = series_id
        raw["dmm"] = dmm
        row.raw = raw
        session.add(row)
        await session.commit()


@pytest.mark.asyncio
async def test_similar_series_with_different_exact_dmm_ids_are_recorded_as_distinct_not_pending(
    repo: Repository,
) -> None:
    await _series_films(
        repo,
        [
            ("AAA-1", "円女交際", "t", "219918"),
            ("BBB-1", "素人円女交際", "t", "4306717"),
            ("BBB-2", "素人円女交際", "t", "4306717"),
        ],
    )

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert result.result is not None and result.result.pending == 0 and result.result.auto_distinct == 1
    assert await _rows(repo, FacetDedupStatus.PENDING) == []
    [row] = await _rows(repo, FacetDedupStatus.REJECTED)
    assert row.source is FacetDedupSource.AUTO_DISTINCT
    assert sorted(row.names) == ["円女交際", "素人円女交際"]
    assert "219918" in row.reason and "4306717" in row.reason and "逐字一致" in row.reason
    assert (await repo.list_facet_dedup_declined(FacetKind.SERIES)) == []  # 不算用户驳回
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2

    again = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert again.result is not None and again.result.auto_distinct == 0 and again.result.distinct_withdrawn == 0
    assert len(await _rows(repo, FacetDedupStatus.REJECTED)) == 1  # 依据还成立: 沿用, 不重复记


@pytest.mark.asyncio
async def test_distinct_record_is_withdrawn_when_the_evidence_goes_away(repo: Repository) -> None:
    await _series_films(repo, [("AAA-1", "円女交際", "t", "219918"), ("BBB-1", "素人円女交際", "t", "4306717")])
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert len(await _rows(repo, FacetDedupStatus.REJECTED)) == 1

    async with repo._write_session() as session:  # 刮削把 DMM 编号清掉了
        from sqlmodel import col, select

        for meta in (await session.exec(select(Metadata).where(col(Metadata.number).in_(["AAA-1", "BBB-1"])))).all():
            meta.raw = {}
            session.add(meta)
        await session.commit()
    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert result.result is not None and result.result.distinct_withdrawn == 1
    assert await _rows(repo, FacetDedupStatus.REJECTED) == []
    [withdrawn] = await _rows(repo, FacetDedupStatus.WITHDRAWN)
    assert "依据不再成立" in withdrawn.reason
    [pending] = await _rows(repo, FacetDedupStatus.PENDING)  # 没编号了: 照旧待审
    assert sorted(pending.names) == ["円女交際", "素人円女交際"] and pending.source is FacetDedupSource.RULE


@pytest.mark.asyncio
async def test_similar_series_without_ids_stay_pending_and_wildcard_ids_do_not_count(repo: Repository) -> None:
    await _series_films(repo, [("A-1", "円女交際", "t", None), ("A-2", "素人円女交際", "t", None)])
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert len(await _rows(repo, FacetDedupStatus.PENDING)) == 1
    assert await _rows(repo, FacetDedupStatus.REJECTED) == []


@pytest.mark.asyncio
async def test_punctuation_variants_with_different_ids_are_left_to_the_key_path(repo: Repository) -> None:
    """987 形状: 写法只差句末标点、DMM 编号不同: 有意留待审 (DMM 有时给同一系列重新登记编号), 不在这里判不同."""
    await _series_films(repo, [("A-1", "ヲタサーの姫。", "t", "208948"), ("A-2", "ヲタサーの姫", "t", "218282")])
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert await _rows(repo, FacetDedupStatus.REJECTED) == []
    assert len(await _rows(repo, FacetDedupStatus.PENDING)) == 1


@pytest.mark.asyncio
async def test_user_declined_is_unchanged_by_the_auto_distinct_records(repo: Repository) -> None:
    await _series_films(repo, [("AAA-1", "円女交際", "t", "1"), ("BBB-1", "素人円女交際", "t", "2")])
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    await _series_films(repo, [("B-1", "ねこ屋敷の秘密", "t", None), ("B-2", "新ねこ屋敷の秘密", "t", None)])
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    [pending] = await _rows(repo, FacetDedupStatus.PENDING)
    assert pending.id is not None
    await repo.reject_facet_dedup(pending.id)  # 用户驳回

    assert await repo.list_facet_dedup_declined(FacetKind.SERIES) == [frozenset(pending.names)]


@pytest.mark.asyncio
async def test_similar_group_spread_over_batches_is_still_sent_to_the_llm(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    from amane.handlers import facet_dedup as module

    monkeypatch.setattr(module, "_BATCH", 3)
    await _series(repo, {"円女交際": 2, "宇系列": 1, "家系列": 1, "尾系列": 1, "江系列": 1, "素人円女交際": 2})
    grouper = FakeGrouper([])

    await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert any(hints == [sorted(["円女交際", "素人円女交際"])] for _items, hints in grouper.calls)
    pair_call = next(c for c in grouper.calls if c[1] == [sorted(["円女交際", "素人円女交際"])])
    assert sorted(pair_call[0]) == sorted(["円女交際", "素人円女交際"])


@pytest.mark.asyncio
async def test_llm_same_answer_for_unsent_group_auto_merges_and_different_answer_is_recorded(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    from amane.handlers import facet_dedup as module

    monkeypatch.setattr(module, "_BATCH", 3)
    names = ["夏祭りの記憶", "冬の旅館", "海辺の喫茶", "新夏祭りの記憶", "新冬の旅館"]
    await _series(repo, dict.fromkeys(names, 1))
    same = _group(["冬の旅館", "新冬の旅館"], canonical="冬の旅館", confidence=0.95)
    diff = FacetGroup(
        names=["夏祭りの記憶", "新夏祭りの記憶"], confidence=0.9, reason="多出整段字, 不同系列", different=True
    )

    class Scripted:
        def __init__(self) -> None:
            self.hints: list[list[list[str]]] = []

        async def group(
            self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]
        ) -> list[FacetGroup] | None:
            self.hints.append([list(h) for h in hints])
            sent = {tuple(h) for h in hints}
            out = []
            if tuple(sorted(["冬の旅館", "新冬の旅館"])) in sent:
                out.append(same)
            if tuple(sorted(["夏祭りの記憶", "新夏祭りの記憶"])) in sent:
                out.append(diff)
            return out

    grouper = Scripted()
    config = FacetDedupConfig(llm_auto_merge_kinds=["series"])
    await FacetDedupHandler(repo, _hot(config), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert "新冬の旅館" in await _entity_names(
        repo, FacetKind.SERIES
    )  # 判同一个也不自动合并 (用户 12-19): 进待审, 够把握的进建议批量确认
    [distinct] = await _rows(repo, FacetDedupStatus.REJECTED)
    assert distinct.source is FacetDedupSource.AUTO_DISTINCT and "大模型判定不同" in distinct.reason
    [same_row] = await _rows(repo, FacetDedupStatus.PENDING)
    assert sorted(same_row.names) == sorted(["冬の旅館", "新冬の旅館"]) and same_row.source is FacetDedupSource.LLM

    pair = sorted(["夏祭りの記憶", "新夏祭りの記憶"])
    asked_before = sum(pair in hints for hints in grouper.hints)
    assert asked_before >= 1
    await FacetDedupHandler(repo, _hot(config), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert len(await _rows(repo, FacetDedupStatus.REJECTED)) == 1  # 记录沿用, 不重复记
    assert sum(pair in hints for hints in grouper.hints) == asked_before  # 判不同的组第二轮不再送大模型
    assert len(await _rows(repo, FacetDedupStatus.PENDING)) == 1  # 待审行沿用, 不重复记


@pytest.mark.asyncio
async def test_llm_unsure_or_low_confidence_different_stays_pending_and_never_overrides_shared_ids(
    repo: Repository,
) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    weak = FacetGroup(names=["夏祭りの記憶", "新夏祭りの記憶"], confidence=0.3, reason="不确定", different=True)

    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[weak]])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )

    assert await _rows(repo, FacetDedupStatus.REJECTED) == []
    assert len(await _rows(repo, FacetDedupStatus.PENDING)) == 1


def test_parse_groups_reads_the_different_list() -> None:
    from amane.llm.facet_dedup import parse_groups

    text = (
        '{"groups": [{"names": ["甲", "乙"], "canonical": "甲", "confidence": 0.9, "reason": "r"}],'
        ' "different": [{"names": ["乙", "丙"], "confidence": 0.8, "reason": "d"}, {"names": ["乙", "编造"]}]}'
    )
    groups = parse_groups(text, ["甲", "乙", "丙"])
    assert groups is not None
    assert [(g.names, g.different) for g in groups] == [(["甲", "乙"], False), (["乙", "丙"], True)]


def _ent(i: int, name: str) -> FacetDedupEntity:
    from amane.utils.name_key import match_key

    return FacetDedupEntity(id=i, name=name, match_key=match_key(name), count=1, prefixes=[])


def _distinct_answer(names: list[str], confidence: float = 0.9) -> FacetGroup:
    return FacetGroup(names=names, confidence=confidence, reason="模型理由", different=True)


def _take(
    handler: FacetDedupHandler, run: Any, names: list[str], *, consumed: set[str] | None = None, hinted: bool = True
) -> None:
    by_name = {n: _ent(i, n) for i, n in enumerate(names)}
    hints = [frozenset(names)] if hinted else []
    handler._take_llm_distinct(run, _distinct_answer(names), by_name, hints, consumed or set())


def _series_run_state() -> Any:
    from amane.handlers.facet_dedup import _Run

    return _Run(FacetKind.SERIES)


@pytest.mark.asyncio
async def test_llm_different_is_not_recorded_when_dmm_ids_are_shared(repo: Repository) -> None:
    run = _series_run_state()
    run.series_ids = {"甲の物語": {"7"}, "新甲の物語": {"7", "8"}}
    _take(FacetDedupHandler(repo, _hot()), run, ["甲の物語", "新甲の物語"])
    assert run.llm_distinct == {}


@pytest.mark.asyncio
async def test_llm_different_skips_paren_note_pairs_variants_and_groups_already_judged_the_same(
    repo: Repository,
) -> None:
    handler = FacetDedupHandler(repo, _hot())
    names = ["甲の物語", "新甲の物語"]
    run = _series_run_state()
    run.paren_pairs = {frozenset(names)}
    _take(handler, run, names)
    assert run.llm_distinct == {}

    run = _series_run_state()
    run.variants = {frozenset(names): []}
    _take(handler, run, names)
    assert run.llm_distinct == {}

    run = _series_run_state()
    _take(handler, run, names, consumed={"新甲の物語"})  # 同一份答复里已判成同一个
    assert run.llm_distinct == {}

    run = _series_run_state()
    _take(handler, run, names)
    assert list(run.llm_distinct) == [frozenset(names)]


@pytest.mark.asyncio
async def test_llm_different_goes_pending_with_the_model_reason_when_auto_merge_is_off(repo: Repository) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    diff = FacetGroup(names=["夏祭りの記憶", "新夏祭りの記憶"], confidence=0.95, reason="模型说不同", different=True)

    await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=False)), grouper=FakeGrouper([[diff]])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )

    assert await _rows(repo, FacetDedupStatus.REJECTED) == []
    [pending] = await _rows(repo, FacetDedupStatus.PENDING)
    assert "模型说不同" in pending.reason


@pytest.mark.asyncio
async def test_series_group_silent_in_main_batch_is_asked_again_and_goes_pending_when_same(repo: Repository) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    pair = sorted(["夏祭りの記憶", "新夏祭りの記憶"])
    same = _group(pair, canonical="夏祭りの記憶", confidence=0.95)
    grouper = FakeGrouper([[], [same]])  # 主批没回答, 补送这一轮答同一个

    await FacetDedupHandler(repo, _hot(FacetDedupConfig(llm_auto_merge_kinds=["series"])), grouper=grouper).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )

    assert len(grouper.calls) == 2 and grouper.calls[1][1] == [pair]
    assert "新夏祭りの記憶" in await _entity_names(
        repo, FacetKind.SERIES
    )  # 补送这轮判同一个: 也不自动合并, 进待审 (用户 12-19)
    [row] = await _rows(repo, FacetDedupStatus.PENDING)
    assert sorted(row.names) == pair and row.source is FacetDedupSource.LLM


@pytest.mark.asyncio
async def test_series_group_silent_twice_goes_pending_with_its_own_reason(repo: Repository) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})

    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[], []])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )

    [pending] = await _rows(repo, FacetDedupStatus.PENDING)
    assert "两次都没给结论" in pending.reason


@pytest.mark.asyncio
async def test_series_group_reasons_distinguish_not_sent_failed_and_silent(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))  # 没配大模型
    [pending] = await _rows(repo, FacetDedupStatus.PENDING)
    assert "没有送大模型" in pending.reason

    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[], None])).handle(  # 主批没回答, 补送请求失败
        FacetDedupPayload(kind=FacetKind.SERIES)
    )
    [pending] = await _rows(repo, FacetDedupStatus.PENDING)
    assert "请求失败" in pending.reason

    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([None])).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    [pending] = await _rows(repo, FacetDedupStatus.PENDING)  # 主批请求失败 (不重送)
    assert "请求失败" in pending.reason


@pytest.mark.asyncio
async def test_non_series_group_silent_in_the_llm_answer_is_still_not_proposed(repo: Repository) -> None:
    await _studios(repo, {"Moodyz": 5, "Moodyz Diva": 2})
    grouper = FakeGrouper([[]])

    await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert len(grouper.calls) == 1 and (await repo.list_facet_dedup_reviews())[1] == 0


@pytest.mark.asyncio
async def test_guard_a_titles_containing_the_longer_series_name_are_not_judged_different_by_id(
    repo: Repository,
) -> None:
    """神アプリ形状: 短名系列下的片名都含长名 (连号被 DMM 另登了编号): 不凭编号判不同."""
    short, long = "神アプリで知り合ったエロカワ現役女子大生", "神アプリで知り合ったエロカワ現役女子大生に生中出し"
    await _series_films(
        repo,
        [("AAA-1", short, f"{long} 03", "100"), ("AAA-2", short, f"{long} 04", "100"), ("BBB-1", long, long, "200")],
    )
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    assert await _rows(repo, FacetDedupStatus.REJECTED) == []
    assert len(await _rows(repo, FacetDedupStatus.PENDING)) == 1


@pytest.mark.asyncio
async def test_series_on_the_same_number_line_with_different_ids_are_still_judged_different(repo: Repository) -> None:
    """OTIN 形状: 同片商、同番号线的两个系列, DMM 编号互不相同: 按口径照样判不同 (同厂牌改名重新登记编号是已知代价)."""
    await _series_films(
        repo,
        [
            ("OTIN-1", "指輪をつけた女神のイチャラブ不倫", "t", "4479960"),
            ("OTIN-2", "イチャラブ不倫", "t", "4591213"),
        ],
    )
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    [row] = await _rows(repo, FacetDedupStatus.REJECTED)
    assert row.source is FacetDedupSource.AUTO_DISTINCT
    assert await _rows(repo, FacetDedupStatus.PENDING) == []


@pytest.mark.asyncio
async def test_stale_llm_distinct_record_is_withdrawn_and_rejudged_in_the_same_run(repo: Repository) -> None:
    from amane.db.models import Series

    async with repo._write_session() as session:  # 两个系列各一部片
        for name, studio, number in (("夏祭りの記憶", "SOD", "AAA-1"), ("新夏祭りの記憶", "MOODYZ", "BBB-1")):
            session.add(Series(name=name))
            session.add(Metadata(number=number, series=name, studio=studio))
        await session.commit()
    diff = _distinct_answer(["夏祭りの記憶", "新夏祭りの記憶"])
    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[diff]])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )
    assert len(await _rows(repo, FacetDedupStatus.REJECTED)) == 1

    async with repo._write_session() as session:  # 两边后来拿到了同一个 DMM 编号 (依据不成立)
        from sqlmodel import col, select

        for meta in (await session.exec(select(Metadata).where(col(Metadata.series).is_not(None)))).all():
            meta.raw = {"dmm": {"series": meta.series, "series_id": "9"}}
            session.add(meta)
        await session.commit()
    grouper = FakeGrouper([[], []])
    result = await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert result.result is not None and result.result.distinct_withdrawn == 1
    assert await _rows(repo, FacetDedupStatus.REJECTED) == []
    [withdrawn] = await _rows(repo, FacetDedupStatus.WITHDRAWN)
    assert "依据不再成立" in withdrawn.reason
    [merged] = await _rows(repo, FacetDedupStatus.AUTO_MERGED)  # 编号变成相同: 旧记录不再拦, 当轮按编号合并
    assert "编号 9 相同" in merged.reason


@pytest.mark.asyncio
async def test_llm_distinct_records_stop_filtering_candidates_when_auto_merge_is_off(repo: Repository) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    diff = _distinct_answer(["夏祭りの記憶", "新夏祭りの記憶"])
    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[diff]])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )
    assert len(await _rows(repo, FacetDedupStatus.REJECTED)) == 1

    await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=False))).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )

    assert len(await _rows(repo, FacetDedupStatus.REJECTED)) == 1  # 记录不撤回, 只是不再用来过滤
    assert len(await _rows(repo, FacetDedupStatus.PENDING)) == 1


@pytest.mark.asyncio
async def test_undecided_groups_use_their_own_source_and_failed_ones_do_not(repo: Repository) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[], []])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )
    [row] = await _rows(repo, FacetDedupStatus.PENDING)
    assert row.source is FacetDedupSource.LLM_UNDECIDED and "两次都没给结论" in row.reason

    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([None])).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    [row] = await _rows(repo, FacetDedupStatus.PENDING)
    assert row.source is FacetDedupSource.RULE  # 送出失败: 照旧挡片

    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    [row] = await _rows(repo, FacetDedupStatus.PENDING)
    assert row.source is FacetDedupSource.RULE  # 没送大模型: 照旧挡片


@pytest.mark.asyncio
async def test_low_confidence_different_gets_its_own_reason_and_is_undecided(repo: Repository) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    weak = FacetGroup(names=["夏祭りの記憶", "新夏祭りの記憶"], confidence=0.3, reason="不太确定", different=True)
    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[weak]])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )
    [row] = await _rows(repo, FacetDedupStatus.PENDING)
    assert row.source is FacetDedupSource.LLM_UNDECIDED
    assert "把握不足" in row.reason and "0.30" in row.reason and "不太确定" in row.reason
    assert "请求失败" not in row.reason


@pytest.mark.asyncio
async def test_different_answer_with_shared_dmm_ids_gets_its_own_reason_and_still_blocks(repo: Repository) -> None:
    run = _series_run_state()
    run.series_ids = {"甲の物語": {"7"}, "新甲の物語": {"7"}}
    handler = FacetDedupHandler(repo, _hot())
    _take(handler, run, ["甲の物語", "新甲の物語"])
    note = run.group_note[frozenset(["甲の物語", "新甲の物語"])]
    assert note[0] == "shared" and "7" in note[1][0]


@pytest.mark.asyncio
async def test_supplement_round_attaches_titles_to_each_name(repo: Repository) -> None:
    await _series_films(repo, [("AAA-1", "夏祭りの記憶", "片名一", None), ("BBB-1", "新夏祭りの記憶", "片名二", None)])
    seen: list[list[DedupItem]] = []

    class Spy:
        async def group(
            self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]
        ) -> list[FacetGroup]:
            seen.append(list(items))
            return []

    await FacetDedupHandler(repo, _hot(), grouper=Spy()).handle(FacetDedupPayload(kind=FacetKind.SERIES))

    assert len(seen) == 2 and not any(i.titles for i in seen[0])  # 补送那一轮才附片名
    assert {i.name: i.titles for i in seen[1]} == {"夏祭りの記憶": ("片名一",), "新夏祭りの記憶": ("片名二",)}


def test_parse_groups_tolerates_null_and_bad_different_items() -> None:
    from amane.llm.facet_dedup import parse_groups

    assert parse_groups('{"groups": [], "different": null}', ["甲", "乙"]) == []
    got = parse_groups(
        '{"groups": [], "different": [{"names": "甲"}, {"names": ["甲", "乙"], "confidence": 0.9}]}', ["甲", "乙"]
    )
    assert got is not None and [(g.names, g.different) for g in got] == [(["甲", "乙"], True)]


@pytest.mark.asyncio
async def test_group_with_a_shared_dmm_id_stays_blocking_when_the_llm_is_silent(repo: Repository) -> None:
    """两边各有多个编号、有一个共同编号, 大模型不回答: 不能当「没结论」放行, 仍用规则来源挡片."""
    from amane.db.models import Series

    async with repo._write_session() as session:
        for name in ("夏祭りの記憶", "新夏祭りの記憶"):
            session.add(Series(name=name))
        rows = [
            ("AAA-1", "夏祭りの記憶", "SOD", "1"),
            ("AAA-2", "夏祭りの記憶", "SOD", "2"),
            ("BBB-1", "新夏祭りの記憶", "MOODYZ", "2"),
            ("BBB-2", "新夏祭りの記憶", "MOODYZ", "3"),
        ]
        for number, series, studio, sid in rows:
            session.add(
                Metadata(number=number, series=series, studio=studio, raw={"dmm": {"series": series, "series_id": sid}})
            )
        await session.commit()

    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[], []])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )

    pending = await _rows(repo, FacetDedupStatus.PENDING)
    mine = [r for r in pending if sorted(r.names) == sorted(["夏祭りの記憶", "新夏祭りの記憶"])]
    assert mine and all(r.source is not FacetDedupSource.LLM_UNDECIDED for r in mine)
    # 真实理由 (``_add_unresolved`` 那一支): 写明仍挡落盘, 没有「不挡落盘」的标注.
    assert all("仍挡落盘" in r.reason and not r.reason.endswith("(不挡落盘)") for r in mine)


@pytest.mark.asyncio
async def test_undecided_reasons_end_with_not_blocking_note(repo: Repository) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[], []])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )
    [row] = await _rows(repo, FacetDedupStatus.PENDING)
    assert row.reason.endswith("(不挡落盘)")


def test_supplement_batches_are_cut_by_characters() -> None:
    groups = [frozenset({f"甲{i}", f"乙{i}"}) for i in range(4)]
    batches = FacetDedupHandler._group_batches(groups, lambda _n: 7000)
    assert [len(b) for b in batches] == [1, 1, 1, 1]  # 每组 1.4 万字: 单组一批 (一组不拆)
    small = FacetDedupHandler._group_batches(groups, lambda _n: 100)
    assert [len(b) for b in small] == [4]


_DEKA = "デカ尻○○の固定ディルド当てゲーム"


async def _dmm_series(repo: Repository, spec: dict[str, tuple[str, str, int]], dmm_name: str) -> None:
    """``{库里系列名: (DMM 系列编号, 片商, 片数)}``: 每部片的 dmm 快照都写成同一个 DMM 写法."""
    rows = []
    for series, (series_id, studio, films) in spec.items():
        rows += [
            (f"S{len(rows) + i}-{series_id}", series, studio, _snap("dmm", dmm_name, series_id)) for i in range(films)
        ]
    await _series_rows(repo, rows)


@pytest.mark.asyncio
async def test_same_dmm_id_several_full_names_merge_into_the_dmm_masked_spelling(repo: Repository) -> None:
    """○○ 对 CA / 人妻 两种写法 (多种意思): 用 DMM 的「○○」写法, 不转人工; 来源可追溯."""
    await _dmm_series(
        repo,
        {
            "デカ尻CAの固定ディルド当てゲーム": ("4029631", "H", 3),
            "デカ尻人妻の固定ディルド当てゲーム": ("4029631", "H", 7),
            _DEKA: ("4029631", "H", 3),
        },
        _DEKA,
    )
    await _series_run(repo, auto_merge=True)
    [row], _ = await repo.list_facet_dedup_reviews()
    assert row.status is FacetDedupStatus.AUTO_MERGED and row.source is FacetDedupSource.KEY
    assert row.decided_canonical == _DEKA and "4029631" in row.reason
    assert await _entity_names(repo, FacetKind.SERIES) == [_DEKA]


@pytest.mark.asyncio
async def test_same_dmm_id_unique_full_name_wins_over_the_mask(repo: Repository) -> None:
    """规则 b: 打码处填的字一致、用完整写法的片更早、网上片名里出现过完整的字 -> 老的完整写法."""
    masked, full = "愛を確かめたくて妻と絶倫の○○を3時間", "愛を確かめたくて妻と絶倫の同僚を3時間"
    await _wildcard_pair(repo, "javbus", full, masked)
    await _series_run(repo, auto_merge=True)
    assert await _entity_names(repo, FacetKind.SERIES) == [full]
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert "规则 b" in (row.reason or "")


@pytest.mark.asyncio
async def test_same_dmm_id_generic_mask_keeps_the_masked_spelling(repo: Repository) -> None:
    """规则 a: 打码处在各片片名里填的字各不相同 (みおん / りょう / あい), ○○ 是泛指 -> 用 DMM 的打码写法."""
    masked, full = "僕と○○の異世界性活", "僕とみおの異世界性活"
    films = [
        ("G-1", masked, "2023-01-01", {"dmm": "僕とりおの異世界性活 1"}),
        ("G-2", masked, "2023-02-01", {"dmm": "僕とあいの異世界性活 2"}),
        ("G-3", masked, "2023-03-01", {"dmm": "僕とゆきの異世界性活 3"}),
        ("G-4", full, "2022-01-01", {"javbus": "僕とみおの異世界性活"}),
    ]
    await _titled_films(repo, films, dmm_name=masked)
    await _series_run(repo, auto_merge=True)
    assert await _entity_names(repo, FacetKind.SERIES) == [masked]
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert "规则 a" in (row.reason or "") and "りお" in (row.reason or "")


@pytest.mark.asyncio
async def test_same_dmm_id_later_masked_series_keeps_the_old_full_spelling(repo: Repository) -> None:
    """规则 b (インターンシップ女子校生): 老片网上片名写「女子校生」、2023 年起的新片才打码 -> 老的完整写法."""
    full, masked = (
        "インターンシップ女子校生 セクハラ上司と相部屋出張",
        "インターンシップ女子○生 セクハラ上司と相部屋出張",
    )
    films = [
        ("MUDR-100", full, "2020-03-13", {"dmm": "インターンシップ女子校生 セクハラ上司と相部屋出張 月乃さくら"}),
        ("MUDR-212", masked, "2023-01-17", {"dmm": "インターンシップ女子○生 セクハラ上司と相部屋出張 日向ゆら"}),
        (
            "MUDR-254",
            masked,
            "2024-03-19",
            {"dmm": "インターンシップ女子〇生 セクハラ上司と1泊2日の相部屋出張 響乃うた"},
        ),
    ]
    await _titled_films(repo, films, series_id="4265942", dmm_name=masked)
    await _series_run(repo, auto_merge=True)
    assert await _entity_names(repo, FacetKind.SERIES) == [full]


@pytest.mark.asyncio
async def test_same_dmm_id_undecidable_mask_takes_the_dmm_spelling(repo: Repository) -> None:
    """规则 c (真实数据): 网上片名一律写打码, 完整写法只来自旧 NFO -> DMM 写法, 不进待审."""
    full, masked = (
        "インターンシップ女子校生 セクハラ上司と相部屋出張",
        "インターンシップ女子○生 セクハラ上司と相部屋出張",
    )
    films = [
        ("MUDR-212", full, "2023-01-17", {"dmm": f"{masked} 日向ゆら", "local_nfo": f"{full} 日向ゆら"}),
        ("MUDR-141", masked, "2021-03-13", {"dmm": f"{masked} 月乃さくら"}),
        (
            "MUDR-254",
            masked,
            "2024-03-19",
            {"dmm": "インターンシップ女子〇生 セクハラ上司と1泊2日の相部屋出張 響乃うた"},
        ),
    ]
    await _titled_films(repo, films, series_id="4265942", dmm_name=masked)
    await _series_run(repo, auto_merge=True)
    assert await _entity_names(repo, FacetKind.SERIES) == [masked]
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert "规则 c" in (row.reason or "")


@pytest.mark.asyncio
async def test_same_dmm_id_name_extension_merges_into_the_dmm_spelling(repo: Repository) -> None:
    """DMM 写「BDSM」, 库里另有「BDSM 緊縛×拘束具×人体固定」(影片快照名都是 BDSM): 同编号, 名字是前缀关系, 合并成 DMM 写法."""
    await _dmm_series(repo, {"BDSM": ("72108", "MIDE", 3), "BDSM 緊縛×拘束具×人体固定": ("72108", "MIDE", 2)}, "BDSM")
    await _series_run(repo, auto_merge=True)
    assert await _entity_names(repo, FacetKind.SERIES) == ["BDSM"]


@pytest.mark.asyncio
async def test_same_dmm_id_needs_related_names_and_an_exact_anchor(repo: Repository) -> None:
    # 名字毫无关系 (只凭少数联动片的编号): 不并
    await _dmm_series(repo, {"モニタリングAV": ("9", "S", 3), "MM便": ("9", "S", 1)}, "モニタリングAV")
    # 库里没有 ○○ 实体, 两个子系列都只靠通配拿到编号: 没有锚, 不并
    await _dmm_series(
        repo,
        {
            "デカ尻CAの固定ディルド当てゲーム": ("4029631", "H", 3),
            "デカ尻人妻の固定ディルド当てゲーム": ("4029631", "H", 7),
        },
        _DEKA,
    )
    await _series_run(repo, auto_merge=True)
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 4


@pytest.mark.asyncio
async def test_same_dmm_id_merge_needs_auto_merge_on(repo: Repository) -> None:
    await _dmm_series(repo, {"BDSM": ("72108", "MIDE", 3), "BDSM 緊縛×拘束具×人体固定": ("72108", "MIDE", 2)}, "BDSM")
    await _series_run(repo, auto_merge=False)
    assert len(await _entity_names(repo, FacetKind.SERIES)) == 2


@pytest.mark.asyncio
async def test_llm_group_drops_pairs_already_judged_different_by_dmm_id(repo: Repository) -> None:
    """按编号判成不同的一对, 大模型又把它们成了组: 剔掉后只剩一个名字, 不建待审 (不挡落盘)."""
    a, b = "絶頂後にぶっちぎりの追撃弾丸ピストン", "絶頂後にぶっちぎりの追撃弾丸中出しピストン"
    await _series_rows(
        repo,
        [
            ("IPX-1", a, "IP", _snap("dmm", a, "219829")),
            ("IPX-2", b, "IP", _snap("dmm", b, "222049")),
        ],
    )
    answer = [_group([a, b], confidence=0.95)]
    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([answer, answer])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )
    assert await _rows(repo, FacetDedupStatus.PENDING) == []
    [distinct] = await _rows(repo, FacetDedupStatus.REJECTED)
    assert distinct.source is FacetDedupSource.AUTO_DISTINCT


@pytest.mark.asyncio
async def test_llm_group_keeps_the_rest_after_dropping_a_distinct_pair(repo: Repository) -> None:
    a, b, c = (
        "絶頂後にぶっちぎりの追撃弾丸ピストン",
        "絶頂後にぶっちぎりの追撃弾丸中出しピストン",
        "絶頂後にぶっちぎりの追撃弾丸ピストン!",
    )
    run = _series_run_state()
    run.series_ids = {a: {"1"}, b: {"2"}, c: {"1"}}
    by_name = {n: _ent(i, n) for i, n in enumerate([a, b, c])}
    by_name[a] = by_name[a].model_copy(update={"count": 5})
    assert FacetDedupHandler._without_distinct_pairs(run, [a, b, c], by_name) == [a, c]


async def _publishers(repo: Repository, spec: dict[str, int]) -> None:
    from amane.db.models import Publisher

    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            session.add(Publisher(name=name))
            for _ in range(films):
                serial += 1
                session.add(Metadata(number=f"P-{serial}", publisher=name))
        await session.commit()


@pytest.mark.asyncio
async def test_names_differing_only_by_a_trailing_year_merge_into_the_bare_name(repo: Repository) -> None:
    """AV OPEN 2014 ... 2018 (含「年」「-」「全角空格」写法) 并成「AV OPEN」, 库里已有的不带年份的同名实体并进同一组."""
    await _publishers(
        repo,
        {
            "AV OPEN 2014": 1,
            "AV OPEN 2015": 2,
            "AV OPEN　2016年": 1,
            "AV OPEN-2017": 1,
            "AV OPEN2018": 1,
            "AV OPEN": 1,
            "别家 2015": 1,
        },
    )
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.PUBLISHER))
    assert await _entity_names(repo, FacetKind.PUBLISHER) == ["AV OPEN", "别家 2015"]
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    [row] = [r for r in rows if r.decided_canonical == "AV OPEN"]
    assert row.source is FacetDedupSource.RULE and len(row.names) == 6


@pytest.mark.asyncio
async def test_year_suffix_group_needs_two_years_and_a_real_base(repo: Repository) -> None:
    """不是年份的数字 (vol.2、20連発、1234)、年份范围外、去掉年份后为空或太短、只有一个年份的不合并."""
    await _studios(
        repo,
        {
            "春夏 vol.2": 1,
            "春夏 vol.3": 1,
            "ベスト 20連発": 1,
            "ベスト 30連発": 1,
            "素材 1234": 1,
            "素材 1235": 1,
            "2014": 1,
            "2015": 1,
            "A 2014": 1,
            "A 2015": 1,
            "唯一 2016": 1,
        },
    )
    await _series_run_kind(repo, FacetKind.STUDIO)
    names = await _entity_names(repo, FacetKind.STUDIO)
    assert "唯一 2016" in names and "春夏 vol.2" in names and "ベスト 20連発" in names
    assert "素材 1234" in names and "2014" in names and "A 2014" in names and "A" not in names


@pytest.mark.asyncio
async def test_year_suffix_merge_respects_declined_groups_and_series_studios(repo: Repository) -> None:
    await _series_rows(
        repo,
        [("Y-1", "夏祭り 2015", "SOD", {}), ("Y-2", "夏祭り 2016", "MOODYZ", {})],
    )
    await _series_run(repo, auto_merge=True)
    assert await _entity_names(repo, FacetKind.SERIES) == ["夏祭り 2015", "夏祭り 2016"]  # 片商没有交集: 不自动


def test_split_year_suffix_rules() -> None:
    from amane.handlers.facet_dedup import split_year_suffix

    assert split_year_suffix("AV OPEN 2014") == ("AV OPEN", 2014)
    assert split_year_suffix("AV OPEN2015年") == ("AV OPEN", 2015)
    assert split_year_suffix("FC2 2018") is None  # base 末尾是数字不算
    assert split_year_suffix("XY 2030", now_year=2029) == ("XY", 2030)  # 当年 +1
    assert split_year_suffix("XY 2031", now_year=2029) is None
    assert split_year_suffix("XY 1979") is None
    assert (
        split_year_suffix("vol.2") is None
        and split_year_suffix("2014") is None
        and split_year_suffix("A 20連発") is None
    )


async def _series_run_kind(repo: Repository, kind: Literal[FacetKind.STUDIO]) -> None:
    await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=True))).handle(FacetDedupPayload(kind=kind))


def test_mask_fill_ignores_text_before_a_leading_mask() -> None:
    """打码在名字开头时, 前面的空白 / 括号后的字不算填的字."""
    from amane.handlers.series_mask_naming import _fill, _fill_pattern

    pattern = _fill_pattern("○○キャンプNTR")
    assert pattern is not None
    assert _fill(pattern, "【新作】 町内キャンプNTR 夏") == "町内"
    assert _fill(pattern, "町内 キャンプNTR") == "町内"


@pytest.mark.asyncio
async def test_single_film_series_given_by_an_official_source_is_not_flagged(repo: Repository) -> None:
    """ATID-361: 系列名取自官方来源 (r18dev / DMM 镜像), 按真系列; STSK-040: 只有 javdb 推断, 照旧提待审."""
    from amane.db.models import Series

    films = [
        (
            "ATID-361",
            "夫の目の前で犯され続けた私",
            "official-ish",
            {"r18dev:jp": {"series": "夫の目の前で犯され続けた私"}},
        ),
        ("STSK-040", "隣の人妻と過ごした夏休み", "third-party", {"javdb": {"series": "隣の人妻と過ごした夏休み"}}),
    ]
    async with repo._write_session() as session:
        for _n, series, _t, _r in films:
            session.add(Series(name=series))
        for number, series, _t, raw in films:
            session.add(Metadata(number=number, series=series, title=f"{series} 山田", actors=["山田"], raw=raw))
        await session.commit()
    await _series_run(repo, auto_merge=True)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.names for r in rows if len(r.names) == 1] == [["隣の人妻と過ごした夏休み"]]


async def _single_series_films(
    repo: Repository, films: Sequence[tuple[str, str, str, dict[str, dict[str, Any]], str]]
) -> None:
    """``(番号, 系列名, 片名, raw, 片商)``."""
    from amane.db.models import Series

    async with repo._write_session() as session:
        for name in dict.fromkeys(series for _n, series, _t, _r, _s in films):
            session.add(Series(name=name))
        for number, series, title, raw, studio in films:
            session.add(Metadata(number=number, series=series, title=title, raw=raw, studio=studio))
        await session.commit()


@pytest.mark.asyncio
async def test_official_gap_filled_by_a_third_party_in_the_same_maker_is_kept(repo: Repository) -> None:
    """官方有「夫の目の前で犯され続けた私」(其它片), 第一部官方漏收、javdb 给了字形不同的同名系列, 同片商: 不提待审."""
    await _single_series_films(
        repo,
        [
            (
                "ATID-362",
                "夫の目の前で犯され続けた私",
                "夫の目の前で犯され続けた私 2",
                {"r18dev:jp": {"series": "夫の目の前で犯され続けた私"}},
                "アタッカーズ",
            ),
            (
                "ATID-361",
                "夫の目の前で犯され続けた私。",
                "夫の目の前で犯され続けた私",
                {"javdb": {"series": "夫の目の前で犯され続けた私。"}},
                "アタッカーズ",
            ),
        ],
    )
    handler = FacetDedupHandler(repo, _hot(FacetDedupConfig()))
    from types import SimpleNamespace

    run: Any = SimpleNamespace(kind=FacetKind.SERIES)
    assert (
        await handler._official_supplement(run, "夫の目の前で犯され続けた私。") is True
    )  # 官方漏收, 第三方补上, 同片商
    assert await handler._official_supplement(run, "夫の目の前で犯され続けた私") is True  # 官方自己给的
    await _series_run(repo, auto_merge=False)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert not [r for r in rows if len(r.names) == 1]


@pytest.mark.asyncio
async def test_third_party_series_that_conflicts_with_official_is_flagged_with_the_conflict(repo: Repository) -> None:
    """官方这部片给的是别的系列, 第三方的系列名又像片名: 提待审并写明与官方冲突."""
    await _single_series_films(
        repo,
        [
            (
                "STSK-040",
                "隣の人妻と過ごした夏休み",
                "隣の人妻と過ごした夏休み 山田",
                {"javdb": {"series": "隣の人妻と過ごした夏休み"}, "r18dev:jp": {"series": "別の正規シリーズ"}},
                "S1",
            )
        ],
    )
    await _series_run(repo)
    rows, _ = await repo.list_facet_dedup_reviews()
    [row] = [r for r in rows if len(r.names) == 1]
    assert "与官方来源冲突" in (row.reason or "")


@pytest.mark.asyncio
async def test_director_profile_carries_collaborating_studios_and_years(repo: Repository) -> None:
    async with repo._write_session() as session:
        for i, (name, studio, release) in enumerate(
            [
                ("宝瀬博教", "SODクリエイト", "2018-05-01"),
                ("宝瀬博教", "SODクリエイト", "2020-01-02"),
                ("宮瀬博教", "MOODYZ", "2019-03-04"),
            ]
        ):
            session.add(Metadata(number=f"P-{i}", studio=studio, release=release, directors=[name]))
        await session.commit()

    profiles = await repo.list_facet_profiles(FacetKind.DIRECTOR)

    assert profiles["宝瀬博教"].studios == [("SODクリエイト", 2)]
    assert (profiles["宝瀬博教"].year_min, profiles["宝瀬博教"].year_max) == (2018, 2020)
    assert (
        "片商 SODクリエイト(2)" in profiles["宝瀬博教"].render() and "年份 2018-2020" in profiles["宝瀬博教"].render()
    )


@pytest.mark.asyncio
async def test_llm_undecided_goes_pending_with_model_reason(repo: Repository) -> None:
    await _series(repo, {"夏祭りの記憶": 1, "新夏祭りの記憶": 1})
    unsure = FacetGroup(
        names=["夏祭りの記憶", "新夏祭りの記憶"], confidence=0.3, reason="缺少系列编号证据", undecided=True
    )
    await FacetDedupHandler(repo, _hot(), grouper=FakeGrouper([[unsure]])).handle(
        FacetDedupPayload(kind=FacetKind.SERIES)
    )
    [row] = await _rows(repo, FacetDedupStatus.PENDING)
    assert row.source is FacetDedupSource.LLM_UNDECIDED
    assert "拿不准" in row.reason and "缺少系列编号证据" in row.reason


@pytest.mark.asyncio
async def test_actor_site_ids_are_recorded_and_feed_dup_inputs(repo: Repository) -> None:
    from amane.db.models import Actor

    async with repo._write_session() as session:
        session.add(Actor(name="葵つかさ"))
        session.add(Actor(name="蒼つかさ"))
        await session.commit()

    assert (
        await repo.record_actor_site_ids(
            [("葵つかさ", "dmm", "1006229"), ("蒼つかさ", "dmm", "55"), ("不存在", "dmm", "1")]
        )
        == 2
    )
    assert await repo.record_actor_site_ids([("葵つかさ", "dmm", "1006229")]) == 0  # 重复只累加影片数
    inputs = {i.name: i for i in await repo.list_actor_dup_inputs()}
    assert (
        inputs["葵つかさ"].site_ids["dmm"] == {"dmm": "1006229"} and inputs["葵つかさ"].page_names["dmm"] == "葵つかさ"
    )
    assert inputs["蒼つかさ"].site_ids["dmm"] == {"dmm": "55"}

    await repo.record_actor_site_ids([("葵つかさ", "dmm", "777")])  # 同站第二个编号 = 实体里混了人: 不计票
    assert "dmm" not in {i.name: i for i in await repo.list_actor_dup_inputs()}["葵つかさ"].site_ids


@pytest.mark.asyncio
async def test_get_actor_site_ids_is_per_actor(repo: Repository) -> None:
    from amane.db.models import Actor

    async with repo._write_session() as session:
        a, b = Actor(name="葵つかさ"), Actor(name="蒼つかさ")
        session.add(a)
        session.add(b)
        await session.commit()
        assert a.id is not None and b.id is not None
        a_id, b_id = a.id, b.id
    await repo.record_actor_site_ids([("葵つかさ", "dmm", "1006229"), ("蒼つかさ", "dmm", "55")])
    assert await repo.get_actor_site_ids(a_id) == {"dmm": {"1006229"}}
    assert await repo.get_actor_site_ids(b_id) == {"dmm": {"55"}}
    assert await repo.get_actor_site_ids(999999) == {}


@pytest.mark.asyncio
async def test_tag_year_in_the_middle_and_trailing_serial_merge(repo: Repository) -> None:
    """标签: 年份夹在中间 (AV OPEN 2016 硬核部门) 与末尾序号 (StaffPicks03 / 06) 去掉后一致的合并; 只有一个期号的不动."""
    await _tags(
        repo,
        {
            "AV OPEN 2016 硬核部门": 1,
            "AV OPEN 2017 硬核部门": 1,
            "AV OPEN 2014 中级": 1,
            "StaffPicks03": 1,
            "StaffPicks06": 2,
            "Top10": 1,
        },
    )
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.TAG))
    assert await _entity_names(repo, FacetKind.TAG) == ["AV OPEN 2014 中级", "AV OPEN 硬核部门", "StaffPicks", "Top10"]


@pytest.mark.asyncio
async def test_director_names_differing_only_by_decor_symbols_merge(repo: Repository) -> None:
    """导演只差装饰符号 (☆ ★) 直接合并, 不进待审; 打码用字不当装饰."""
    await _directors(repo, {"サマンサ☆田畑": 2, "サマンサ★田畑": 1, "山田○郎": 1, "山田●郎": 1})
    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.DIRECTOR))
    assert result.result is not None and result.result.auto_merged >= 1
    names = await _entity_names(repo, FacetKind.DIRECTOR)
    assert "サマンサ☆田畑" in names and "サマンサ★田畑" not in names
    assert "山田○郎" in names and "山田●郎" in names  # 打码写法归打码还原那一步, 不当装饰符号
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert any("装饰符号" in r.reason for r in rows)


@pytest.mark.asyncio
async def test_director_kana_reading_note_merges_into_the_base_name(repo: Repository) -> None:
    await _directors(repo, {"X": 3, "X（エックス）": 1, "小松（セブンティーン）": 1, "小松": 2})
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.DIRECTOR))
    assert await _entity_names(repo, FacetKind.DIRECTOR) == ["X", "小松"]


@pytest.mark.parametrize(
    ("kinds", "min_conf", "merged"),
    [
        pytest.param(None, None, True, id="默认导演自动合并"),
        pytest.param([], None, False, id="清空后进待审"),
        pytest.param(None, 0.95, False, id="罗马字依据 0.8 低于门槛进待审"),
    ],
)
@pytest.mark.asyncio
async def test_director_variants_merge_only_for_configured_kinds(
    repo: Repository, kinds: list[str] | None, min_conf: float | None, merged: bool
) -> None:
    await _directors(repo, {"さもあり": 2, "SamoAri": 1})
    options: dict[str, object] = {}
    if kinds is not None:
        options["variant_auto_merge_kinds"] = kinds
    if min_conf is not None:
        options["variant_auto_min_confidence"] = min_conf
    await FacetDedupHandler(repo, _hot(FacetDedupConfig(**options))).handle(  # type: ignore[arg-type]
        FacetDedupPayload(kind=FacetKind.DIRECTOR)
    )
    names = await _entity_names(repo, FacetKind.DIRECTOR)
    assert (names == ["さもあり"]) is merged
    if not merged:
        rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
        assert [sorted(r.names) for r in rows] == [["SamoAri", "さもあり"]]


def test_split_serial_tag_needs_a_leading_zero_and_respects_the_exclusion_list() -> None:
    from amane.handlers.facet_dedup import split_event_token, split_serial_tag

    assert split_serial_tag("StaffPicks03") == ("StaffPicks", 3)
    assert split_serial_tag("StaffPicks06") == ("StaffPicks", 6)
    assert split_serial_tag("Over30") is None and split_serial_tag("Over40") is None  # 年龄不是期号
    assert split_serial_tag("Top05", exclude=["top"]) is None  # 排除表忽略大小写
    assert split_serial_tag("AB03") is None  # 英文部分不足 3 个字母
    assert split_serial_tag("StaffPicks12") is None and split_serial_tag("StaffPicks12", plain=True) == (
        "StaffPicks",
        12,
    )
    assert split_serial_tag("Top12", exclude=["top"], plain=True) is None
    assert split_event_token("Over30", kind=FacetKind.TAG) is None
    assert split_event_token("StaffPicks03", kind=FacetKind.STUDIO) is None  # 只有标签认序号
    assert split_event_token("AV OPEN 2014", kind=FacetKind.TAG, serial_exclude=["AV OPEN"]) == ("AV OPEN", 2014)


@pytest.mark.asyncio
async def test_serial_tags_merge_only_zero_padded_issue_numbers_and_respect_exclusions(repo: Repository) -> None:
    await _tags(
        repo,
        {
            "StaffPicks03": 2,
            "StaffPicks06": 1,
            "Over30": 1,
            "Over40": 1,
            "Top05": 1,
            "Top06": 1,
            "Solo02": 1,
        },
    )
    await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=True))).handle(FacetDedupPayload(kind=FacetKind.TAG))
    names = await _entity_names(repo, FacetKind.TAG)
    assert "StaffPicks" in names and "StaffPicks03" not in names and "StaffPicks06" not in names
    assert {"Over30", "Over40", "Top05", "Top06", "Solo02"} <= set(names)  # 年龄 / 排除表 / 只有一个期号: 都不并


@pytest.mark.asyncio
async def test_serial_tags_without_leading_zero_join_the_group_only_when_a_zero_padded_one_exists(
    repo: Repository,
) -> None:
    await _tags(repo, {"StaffPicks03": 1, "StaffPicks06": 1, "StaffPicks12": 1, "Over30": 1, "Over40": 1, "Rank10": 1})
    await FacetDedupHandler(repo, _hot(FacetDedupConfig(auto_merge=True))).handle(FacetDedupPayload(kind=FacetKind.TAG))
    names = set(await _entity_names(repo, FacetKind.TAG))
    assert "StaffPicks" in names and not {"StaffPicks03", "StaffPicks06", "StaffPicks12"} & names
    assert {"Over30", "Over40", "Rank10"} <= names  # 没有带前导 0 的同前缀期号 / 排除表: 不并


@pytest.mark.asyncio
async def test_serial_tag_exclusion_list_and_min_variants_are_configurable(repo: Repository) -> None:
    await _tags(repo, {"Top05": 1, "Top06": 1, "StaffPicks03": 1, "StaffPicks06": 1})
    config = FacetDedupConfig(auto_merge=True, serial_tag_exclude=[], serial_tag_min_variants=3)
    await FacetDedupHandler(repo, _hot(config)).handle(FacetDedupPayload(kind=FacetKind.TAG))
    assert set(await _entity_names(repo, FacetKind.TAG)) == {
        "Top05",
        "Top06",
        "StaffPicks03",
        "StaffPicks06",
    }  # 只有 2 期, 不到 3
    config = FacetDedupConfig(auto_merge=True, serial_tag_exclude=[], serial_tag_min_variants=2)
    await FacetDedupHandler(repo, _hot(config)).handle(FacetDedupPayload(kind=FacetKind.TAG))
    assert set(await _entity_names(repo, FacetKind.TAG)) == {"Top", "StaffPicks"}  # 排除表清空后 Top 也并


@pytest.mark.asyncio
async def test_same_key_actors_with_clearly_different_profiles_go_to_review(repo: Repository) -> None:
    """用户 12-20: 查重在名字之外比对内容. 写法只差空格的两条实体, 身高相差很大 / 生日不兼容就不自动合并, 依据里写出差别."""
    async with repo._write_session() as session:
        session.add_all(
            [
                Actor(name="三上悠亜", height=150, birthday="1990-05-05"),
                Actor(name="三上 悠亜", height=168, birthday="1990-05-05"),
            ]
        )
        await session.commit()

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.ACTOR, name_check=False))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (0, 1)
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert (
        "资料字段差别很大" in row.reason
        and ("身高 168/150" in row.reason or "身高 150/168" in row.reason)
        and "生日 1990-05-05" in row.reason
    )


@pytest.mark.asyncio
async def test_same_key_actors_with_matching_profiles_merge_and_record_the_content_evidence(repo: Repository) -> None:
    async with repo._write_session() as session:
        session.add_all(
            [
                Actor(name="三上悠亜", height=160, bust=85, birthday="1990-05-05"),
                Actor(name="三上 悠亜", height=161, bust=85, birthday="1990-05-05"),
            ]
        )
        await session.commit()

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.ACTOR, name_check=False))

    assert result.result is not None and result.result.auto_merged == 1
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert "资料字段一致" in row.reason and ("身高 161/160" in row.reason or "身高 160/161" in row.reason)


@pytest.mark.parametrize(
    ("kind", "spec", "pending"),
    [
        # 0 部的条目: 名字过短的单名待审不出
        pytest.param(FacetKind.SERIES, {"B": 0}, [], id="空系列名过短不出卡"),
        # 有影片的照常出
        pytest.param(FacetKind.SERIES, {"B": 1}, [["B"]], id="有片的系列名过短出卡"),
        # 一对写法里有一个 0 部: 整组不出
        pytest.param(FacetKind.STUDIO, {"Moodyz": 5, "Moodyz Diva": 0}, [], id="一对里有空条目不出卡"),
        pytest.param(FacetKind.STUDIO, {"Moodyz": 5, "Moodyz Diva": 2}, [["Moodyz", "Moodyz Diva"]], id="都有片照常"),
    ],
)
@pytest.mark.asyncio
async def test_names_without_films_get_no_pending_rows(
    repo: Repository, kind: FacetDedupKind, spec: dict[str, int], pending: list[list[str]]
) -> None:
    """(fork) 空条目没有可合并、可判的: 不出待审卡, 交空条目清理删掉 (出了卡反倒挡着清理)."""
    await (_series if kind == FacetKind.SERIES else _studios)(repo, spec)

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=kind))

    assert result.result is not None and result.result.pending == len(pending)
    rows, _total = await repo.list_facet_dedup_reviews()
    assert sorted(row.names for row in rows if row.status is FacetDedupStatus.PENDING) == pending


@pytest.mark.asyncio
async def test_deterministic_only_merges_same_dmm_series_without_llm_and_keeps_pending(repo: Repository) -> None:
    """(12-21 分类页审计) 批量刮削后系列的自动查重 (``deterministic_only``): 同 DMM 系列编号的打码 / 完整写法照常自动合并 (用户 12-17 定),
    不调大模型、不找相近写法 (没有大模型时会冒出一堆「没送大模型」的待审); 手动那次的待审行不被冲掉."""
    await _series_rows(repo, [("S-1", "鬼畜集団に狙われた痴漢囮捜査官", "J", {}), ("S-2", "痴漢囮捜査官", "J", {})])
    await FacetDedupHandler(repo, _unmask_hot(enabled=False)).handle(FacetDedupPayload(kind=FacetKind.SERIES))
    before = {
        tuple(sorted(r.names)) for r in (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[0]
    }
    assert ("痴漢囮捜査官", "鬼畜集団に狙われた痴漢囮捜査官") in before

    masked, full = (
        "インターンシップ女子○生 セクハラ上司と相部屋出張",
        "インターンシップ女子高生 セクハラ上司と相部屋出張",
    )
    await _series_rows(
        repo,
        [
            ("M-1", masked, "K", _snap("dmm", masked, "4265942")),
            ("M-2", masked, "K", _snap("dmm", masked, "4265942")),
            ("F-1", full, "K", _snap("dmm", masked, "4265942")),
            ("N-1", "乳首をず〜っとこねくりっ放し性交", "L", {}),
            ("N-2", "乳首こねくり性交", "L", {}),
        ],
    )
    grouper = FakeGrouper([[_group(["乳首をず〜っとこねくりっ放し性交", "乳首こねくり性交"], confidence=0.99)]])
    result = await FacetDedupHandler(repo, _unmask_hot(enabled=False), grouper=grouper).handle(
        FacetDedupPayload(kind=FacetKind.SERIES, deterministic_only=True)
    )

    assert grouper.calls == []  # 不调大模型
    assert result.result is not None and result.result.auto_merged == 1
    names = await _entity_names(repo, FacetKind.SERIES)
    assert masked in names and full not in names  # 规则 c: 填字判不出, 取 DMM 写法
    pending = {
        tuple(sorted(r.names)) for r in (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[0]
    }
    assert pending == before  # 手动那次的待审还在; 新来的相近写法不找 (留给手动查重)


@pytest.mark.asyncio
async def test_deterministic_only_still_merges_same_key_studios(repo: Repository) -> None:
    await _studios(repo, {"SWITCH（SWITCH）": 1, "SWITCH(SWITCH)": 3, "Moodyz": 5, "Moodyz Diva": 2})
    grouper = FakeGrouper([[_group(["Moodyz", "Moodyz Diva"], confidence=0.99)]])
    result = await FacetDedupHandler(repo, _hot(), grouper=grouper).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO, deterministic_only=True)
    )
    assert grouper.calls == []
    assert result.result is not None and result.result.auto_merged == 1
    assert await _entity_names(repo) == ["Moodyz", "Moodyz Diva", "SWITCH(SWITCH)"]
    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[0] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "actor", "deterministic_only": True},
        {"kind": "director", "deterministic_only": True},
        {"kind": "series", "deterministic_only": True, "auto_only_key": True},
    ],
)
def test_deterministic_only_is_only_for_non_person_kinds(payload: dict[str, object]) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        FacetDedupPayload.model_validate(payload)


@pytest.mark.parametrize(
    ("first", "second"), [("令嬢倶楽部", "令娘倶楽部"), ("制服工房", "製服工房"), ("乾企画室", "幹企画室")]
)
@pytest.mark.asyncio
async def test_different_japanese_kanji_that_only_simplification_equates_go_pending(
    repo: Repository, first: str, second: str
) -> None:
    """(fork) 嬢 / 娘、制 / 製、乾 / 幹 是不同的字: 只提待审; 同一轮里真正的新旧字形照旧自动合并."""
    await _studios(repo, {first: 5, second: 2, "広田映像社": 3, "廣田映像社": 1})

    result = await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=FacetKind.STUDIO))

    assert result.result is not None and (result.result.auto_merged, result.result.pending) == (1, 1)
    assert {first, second} <= set(await _entity_names(repo))
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(row.names) == sorted([first, second]) and "不同的日文汉字" in row.reason


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("kind", [FacetKind.STUDIO, FacetKind.SERIES, FacetKind.TAG])
@pytest.mark.parametrize(("first", "second"), [("仲介", "中介"), ("反覆", "反復"), ("慇懃", "殷勤")])
async def test_words_alike_only_after_phrase_conversion_are_not_auto_merged(
    repo: Repository, kind: FacetDedupKind, first: str, second: str
) -> None:
    make = {FacetKind.STUDIO: _studios, FacetKind.SERIES: _series, FacetKind.TAG: _tags}[kind]
    await make(repo, {first: 2, second: 1})
    await FacetDedupHandler(repo, _hot()).handle(FacetDedupPayload(kind=kind))
    assert await _entity_names(repo, kind) == sorted([first, second])


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("field", ["series", "studio", "publisher"])
@pytest.mark.parametrize(
    ("have", "incoming", "stored"),
    [
        pytest.param("仲介", "中介", "中介", id="按词组才相同: 不归并"),
        pytest.param("条件", "條件", "条件", id="同一个字的简繁写法: 归到库里已有的"),
    ],
)
async def test_scrape_write_aligns_names_only_when_each_character_matches(
    repo: Repository, field: str, have: str, incoming: str, stored: str
) -> None:
    for number, name in (("AIAV-1", have), ("AIAV-2", incoming)):
        values: dict[str, Any] = {field: name}
        await repo.upsert_metadata(number, **values)
    meta = await repo.get_metadata_by_number("AIAV-2")
    assert meta is not None
    assert getattr(meta, field) == stored


@pytest.mark.asyncio
async def test_rows_stored_with_an_old_match_key_are_refreshed_before_merging(repo: Repository) -> None:
    """(fork, Q534) 归一规则补认 U+2500 之后, 库里还存着旧键的行先补算, 再按比对键合并 (新刮削也按存着的键查实体)."""
    await _series(repo, {"再会─偶然": 2, "再会―偶然": 1})
    async with repo._write_session() as session:
        await session.execute(text("UPDATE series SET match_key = '再会─偶然' WHERE name = '再会─偶然'"))
        await session.commit()

    result = await FacetDedupHandler(repo, _hot()).handle(
        FacetDedupPayload(kind=FacetKind.SERIES, deterministic_only=True)
    )

    assert result.success and result.result is not None
    [entity] = await repo.list_facet_dedup_entities(FacetKind.SERIES)
    assert (entity.name, entity.match_key, entity.count) == ("再会─偶然", "再会偶然", 3)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.reason for r in rows] == ["写法只差空格、全半角、大小写或标点"]


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False], ids=["site-series-page-lists-more", "only-this-film"])
async def test_a_series_whose_site_page_lists_more_works_is_not_flagged_as_a_title(
    repo: Repository, listed: bool
) -> None:
    """(fork, Q331) 库里只有一部、系列名又是片名的一段: 来源站系列页另列了同系列的别的作品 (清单 A-21) 就是真系列."""
    name = "架空の夏休み出張記録"
    works = [["ZZA-001", f"{name} 甲"], ["ZZA-002", f"{name} 乙"]] if listed else [["ZZA-001", f"{name} 甲"]]
    from amane.db.models import Series

    async with repo._write_session() as session:
        session.add(Series(name=name))
        raw = {"javdb": {"series": name, "series_works": works}}
        session.add(Metadata(number="ZZA-001", series=name, title=f"{name} 甲", raw=raw))
        await session.commit()
    await _series_run(repo)
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.names for r in rows] == ([] if listed else [[name]])


@pytest.mark.asyncio
async def test_short_studio_names_differing_only_by_decor_symbols_merge(repo: Repository) -> None:
    """(fork, Q584 / 清单 C-02) 片商名很短 (3 个字以内) 也一样直接合并, 没有这条例外."""
    await _series_rows(repo, [("A-1", "系列甲", "架空☆", {}), ("A-2", "系列甲", "架空★", {})])
    from amane.db.models import Studio

    async with repo._write_session() as session:
        session.add_all([Studio(name="架空☆"), Studio(name="架空★")])
        await session.commit()
    await _series_run_kind(repo, FacetKind.STUDIO)
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED])
    assert [sorted(r.names) for r in rows] == [["架空★", "架空☆"]]
