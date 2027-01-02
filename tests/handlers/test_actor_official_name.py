"""展示名统一成官方现名: 用户撤销 / 驳回过的名字组不再改回去."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.film_name_credits import NameCredit
from amane.aggregate.official_cast import OfficialName
from amane.config import HotSettings
from amane.db.models import Actor, FacetKind
from amane.enums import ActorField
from amane.handlers import actor_official_name
from amane.handlers.actor_official_name import unify_official_name

pytestmark = pytest.mark.asyncio

DECISION = OfficialName(name="新名字", person_id="1", films=("AAA-001", "AAA-002"), basis="官方出演者栏")


class _Repo:
    def __init__(self, declined: list[frozenset[str]]) -> None:
        self.declined = declined
        self.renamed: list[str] = []
        self.credits: list[NameCredit] = []

    async def get_actor(self, actor_id: int) -> Any:
        return Actor(id=actor_id, name="旧名字", raw={})

    async def get_actor_official_views(self, actor_id: int) -> tuple[str, list[str], list[Any]]:
        return "旧名字", [], []

    async def get_actor_dmm_ids(self, actor_id: int) -> frozenset[str]:
        return frozenset()

    async def get_actor_name_credits(self, actor_id: int) -> list[NameCredit]:
        return self.credits

    async def get_library_works(self) -> list[tuple[str, str | None, str | None, str | None]]:
        return [("AAA-001", "2013-05-01", "作品", None), ("AAA-002", "2013-06-01", "作品", None)]

    def period_gap_days(self) -> int | None:
        return None

    def repost_gap_days(self) -> int | None:
        return None

    async def get_catalog_releases(self) -> list[tuple[str, str, str]]:
        return []

    async def get_film_entry_releases(self) -> list[tuple[str, str, str]]:
        return []

    async def list_actor_identity_records(self, actor_id: int) -> list[Any]:
        return []

    async def get_actor_site_ids(self, actor_id: int) -> dict[str, set[str]]:
        return {}

    async def facet_name_pinned(self, kind: FacetKind, name: str) -> bool:
        return False

    async def list_facet_dedup_declined(self, kind: FacetKind) -> list[frozenset[str]]:
        assert kind is FacetKind.ACTOR
        return self.declined

    async def rename_actor_with_review(self, actor_id: int, new: str, draft: Any) -> Any:
        self.renamed.append(new)
        return SimpleNamespace(id=actor_id, change="change")

    async def add_pending_facet_dedup(self, draft: Any) -> None:  # pragma: no cover - 不应走到
        raise AssertionError("unexpected")


@pytest.fixture(autouse=True)
def _decide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(actor_official_name, "follow_nfo", AsyncMock())
    monkeypatch.setattr(actor_official_name, "decide_official_name", lambda *a, **k: DECISION)
    monkeypatch.setattr(actor_official_name, "locked_fields_of", lambda actor: set[ActorField]())


async def test_renames_when_nothing_declined() -> None:
    repo = _Repo([])
    assert await unify_official_name(cast("Any", repo), 1) == DECISION
    assert repo.renamed == ["新名字"]


@pytest.mark.parametrize("sync_nfo", [True, False])
async def test_auto_rename_follows_nfo(monkeypatch: pytest.MonkeyPatch, sync_nfo: bool) -> None:
    """(fork) 改名后按任务是否用户发起: 排 NFO 同步或标「需要重写」."""
    follow = AsyncMock()
    monkeypatch.setattr(actor_official_name, "follow_nfo", follow)
    repo = cast("Any", _Repo([]))
    await unify_official_name(repo, 1, sync_nfo=sync_nfo, enabled=True)
    follow.assert_awaited_once_with(repo, "change", sync_nfo=sync_nfo, enabled=True)


async def test_official_name_older_than_a_later_credit_is_not_used() -> None:
    """官方署名只在它就是最近一部的署名时才生效 (清单 B-07): 2013 年的官方署名改不回更早的名字."""
    repo = _Repo([])
    repo.credits = [NameCredit("BBB-001", date(2022, 4, 1), "旧名字", solo=True)]
    assert await unify_official_name(cast("Any", repo), 1) is None
    assert repo.renamed == []


async def test_q289_official_name_the_stage_name_rule_would_revert_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q289) 改成官方署名后定现名规则马上改回的, 一开始就不改: 同一次刮削里不能先改名又改回."""
    pages = {
        "avbase": {"name": "旧名字", "current_name": "旧名字", "current_name_basis": "原创单体最新一部 ZZA-001"},
        "minnano": {"name": "旧名字", "aliases": ["新名字"]},
    }
    repo = _Repo([])

    async def get_actor(actor_id: int) -> Actor:
        return Actor(id=actor_id, name="旧名字", raw=pages)

    async def records(actor_id: int) -> list[Any]:
        return [SimpleNamespace(site=site, status="accepted", detail={}) for site in pages]

    monkeypatch.setattr(repo, "get_actor", get_actor)
    monkeypatch.setattr(repo, "list_actor_identity_records", records)
    assert await unify_official_name(cast("Any", repo), 1) is None
    assert repo.renamed == []


async def test_undone_rename_is_not_redone_on_next_scrape() -> None:
    repo = _Repo([frozenset({"旧名字", "新名字"}), frozenset({"别人", "别名"})])
    assert await unify_official_name(cast("Any", repo), 1) is None
    assert repo.renamed == []


async def test_declined_superset_group_also_blocks() -> None:
    repo = _Repo([frozenset({"旧名字", "新名字", "第三个名字"})])
    assert await unify_official_name(cast("Any", repo), 1) is None
    assert repo.renamed == []


async def _actor_with_pages(repo, display: str, pages: dict[str, dict[str, object]]) -> int:  # type: ignore[no-untyped-def]
    from amane.db.models import Actor, ActorIdentityRecord

    async with repo._write_session() as session:
        actor = Actor(name=display, raw=pages)
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
        assert actor.id is not None
        actor_id = actor.id
        session.add_all(
            [
                ActorIdentityRecord(actor_id=actor_id, site=site, evidence="confirmed", status="accepted")
                for site in pages
            ]
        )
        await session.commit()
    return actor_id


async def test_latest_name_guards_display_must_be_an_alias_in_a_real_library(repo) -> None:
    """展示名是旧艺名、minnano 与 avbase 主名一致且别名里有展示名时才按主名改 (展示名不在任一页别名里: 可能是两个人, 不改)."""
    from amane.handlers.actor_stage_name import StageNameUpdater

    basis = "avbase 作品表第 1 页没有原创单体作品"
    pages = {
        "minnano": {"name": "新艺名", "aliases": ["別名"]},
        "avbase": {"name": "新艺名", "aliases": ["旧艺名"], "current_name_basis": basis},
    }
    updater = StageNameUpdater(repo, HotSettings())
    actor_id = await _actor_with_pages(repo, "旧艺名", pages)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    decided = await updater.latest_name(actor, None)
    assert decided is not None and decided.name == "新艺名"

    other_id = await _actor_with_pages(repo, "无关的名字", pages)
    other = await repo.get_actor(other_id)
    assert other is not None
    assert await updater.latest_name(other, None) is None


async def test_latest_name_without_credit_basis_is_left_to_the_rescrape(repo) -> None:
    """avbase 快照缺 ``current_name_basis`` (旧格式) 时不按主名改: 要等 avbase 重刮补齐."""
    from amane.handlers.actor_stage_name import StageNameUpdater

    pages = {
        "minnano": {"name": "新艺名", "aliases": []},
        "avbase": {"name": "新艺名", "aliases": ["旧艺名"]},
    }
    actor_id = await _actor_with_pages(repo, "旧艺名", pages)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    assert await StageNameUpdater(repo, HotSettings()).latest_name(actor, None) is None
