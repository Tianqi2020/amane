"""(fork, Q362) RC1 代码审查 G-02a 的几处低级逻辑问题."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.reconcile import FieldComparison, Verdict
from amane.config import HotSettings
from amane.enums import ActorGender, MetadataField
from amane.handlers import actor_costar_recheck, backfill_run, discard_leftovers
from amane.handlers.actor_online import online_only_decision
from amane.handlers.conflict_rules import RuleContext

if TYPE_CHECKING:
    from collections.abc import Collection

    from amane.config.manager import DiscardConfig
    from amane.db.models import DiscardPack
    from amane.db.repository import Repository


def _same_person(*names: str) -> RuleContext:
    async def identity(pieces: Collection[str]) -> dict[str, ActorEntity]:
        entity = ActorEntity(ids=frozenset({1}), gender=ActorGender.FEMALE, candidates=frozenset({1}))
        return {p: entity for p in pieces if p in names}

    return RuleContext(actor_identity=identity)


async def _decide(online: str, lists: dict[str, list[str]], ctx: RuleContext) -> list[str]:
    comparison = FieldComparison(MetadataField.ACTORS, Verdict.CONFLICT, nfo=["旧档名"], online=[online])
    decision = await online_only_decision(comparison, ctx, lists)
    assert decision is not None
    return decision.online


@pytest.mark.asyncio
async def test_canonical_name_no_site_writes_is_kept() -> None:
    """演员库已换成规范名 (现艺名), 各站都没这样写过, 也没有谁把它写在括号里: 不改回站点写法."""
    ctx = _same_person("新名花子", "旧写花子")
    lists = {"javbus": ["旧写花子"], "dmm": ["旧写花子"]}
    assert await _decide("新名花子", lists, ctx) == ["新名花子"]


@pytest.mark.asyncio
async def test_old_name_is_replaced_by_current_writing() -> None:
    """当前写法在别处写在括号里 (旧名): 换成现名 (ATAD-043 一类, 行为不变)."""
    ctx = _same_person("新名花子", "旧写花子")
    lists = {"javbus": ["新名花子（旧写花子）"]}
    assert await _decide("旧写花子", lists, ctx) == ["新名花子"]


@pytest.mark.asyncio
async def test_writing_outvoted_inside_its_site_group_still_follows_majority() -> None:
    """站点这样写过、只是组内没轮到它计票: 照旧取多数 (行为不变)."""
    ctx = _same_person("新名花子", "旧写花子")
    lists = {"dmm": ["旧写花子"], "r18dev": ["新名花子"], "javbus": ["旧写花子"]}
    assert await _decide("新名花子", lists, ctx) == ["旧写花子"]


def _fail(*_a: object, **_k: object) -> None:
    raise PermissionError("denied")


@pytest.fixture
def run_state(tmp_path: Path):
    backfill_run.configure(tmp_path)
    yield tmp_path
    backfill_run.configure(None)


def test_backfill_start_write_failure_leaves_memory_as_before(run_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "replace", _fail)
    with pytest.raises(PermissionError):
        backfill_run.start(5)
    assert backfill_run.load() is None


def test_backfill_stop_delete_failure_keeps_running(run_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """删不掉文件时内存不能先停: 否则重启后读回文件, 补问又恢复成进行中, 与停止时看到的不一致."""
    backfill_run.start(5)
    monkeypatch.setattr(Path, "unlink", _fail)
    with pytest.raises(PermissionError):
        backfill_run.stop()
    assert backfill_run.load() == backfill_run.BackfillRun(5)


@pytest.mark.asyncio
async def test_costar_recheck_reads_every_page(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """待审行超过一页时, 后面页里挂着本演员名字的行也要重判."""
    for number, name in (("PG-1", "甲"), ("PG-2", "乙")):
        meta = await repo.upsert_metadata(number, actors=["丙"])
        assert meta.id is not None
        await repo.upsert_metadata(f"{number}-X", actors=[name])
        await repo.replace_costar_records(
            meta.id,
            [
                {
                    "name": name,
                    "status": "pending",
                    "reason": "single_source",
                    "sources": ["javbus"],
                    "groups": ["javbus"],
                }
            ],
        )
    [actor] = await repo.get_actors_by_names(["乙"])
    assert actor.id is not None
    judged: list[str] = []

    async def judge(_self: object, rows: list) -> list:
        judged.extend(r.name for r in rows)
        return []

    monkeypatch.setattr(actor_costar_recheck, "_PAGE", 1)
    monkeypatch.setattr("amane.reviews.rejudge.costar.CostarRejudger.judge_rows", judge)
    await actor_costar_recheck.recheck_costars_for_actor(repo, HotSettings(), actor.id)
    assert judged == ["乙"]


@pytest.mark.asyncio
async def test_leftover_check_reads_library_files_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """弃置残留核对读 NAS 上文件的元数据不能卡住事件循环."""
    member = tmp_path / "a.mp4"
    member.write_bytes(b"123")
    loop_thread = threading.get_ident()
    on_loop: list[str] = []
    real_stat = Path.stat

    def stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == member and threading.get_ident() == loop_thread:
            on_loop.append(self.name)
        return real_stat(self)

    async def yes(*_a: object, **_k: object) -> bool:
        return True

    async def sums(*_a: object, **_k: object) -> dict:
        return {}

    monkeypatch.setattr(discard_leftovers, "matches_current_key", yes)
    monkeypatch.setattr(discard_leftovers, "check_pack", yes)
    monkeypatch.setattr(discard_leftovers, "pack_sums", sums)
    monkeypatch.setattr(Path, "stat", stat)
    row = cast("DiscardPack", SimpleNamespace(key_id=None, password_id=None))
    config = cast("DiscardConfig", None)
    assert await discard_leftovers._same_content(config, row, tmp_path / "a.rar", [member]) is False
    assert on_loop == []
