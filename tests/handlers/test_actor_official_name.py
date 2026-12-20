"""展示名统一成官方现名: 用户撤销 / 驳回过的名字组不再改回去."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from amane.aggregate.official_cast import OfficialName
from amane.db.models import FacetKind
from amane.enums import ActorField
from amane.handlers import actor_official_name
from amane.handlers.actor_official_name import unify_official_name

pytestmark = pytest.mark.asyncio

DECISION = OfficialName(name="新名字", person_id="1", films=("AAA-001", "AAA-002"), basis="官方出演者栏")


class _Repo:
    def __init__(self, declined: list[frozenset[str]]) -> None:
        self.declined = declined
        self.renamed: list[str] = []

    async def get_actor(self, actor_id: int) -> Any:
        return SimpleNamespace(id=actor_id, name="旧名字", locked_fields=[])

    async def get_actor_official_views(self, actor_id: int) -> tuple[str, list[str], list[Any]]:
        return "旧名字", [], []

    async def get_actor_site_ids(self, actor_id: int) -> dict[str, set[str]]:
        return {}

    async def facet_name_pinned(self, kind: FacetKind, name: str) -> bool:
        return False

    async def list_facet_dedup_declined(self, kind: FacetKind) -> list[frozenset[str]]:
        assert kind is FacetKind.ACTOR
        return self.declined

    async def rename_actor_with_review(self, actor_id: int, new: str, draft: Any) -> Any:
        self.renamed.append(new)
        return SimpleNamespace(id=actor_id)

    async def add_pending_facet_dedup(self, draft: Any) -> None:  # pragma: no cover - 不应走到
        raise AssertionError("unexpected")


@pytest.fixture(autouse=True)
def _decide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(actor_official_name, "decide_official_name", lambda *a, **k: DECISION)
    monkeypatch.setattr(actor_official_name, "locked_fields_of", lambda actor: set[ActorField]())


async def test_renames_when_nothing_declined() -> None:
    repo = _Repo([])
    assert await unify_official_name(cast("Any", repo), 1) == DECISION
    assert repo.renamed == ["新名字"]


async def test_undone_rename_is_not_redone_on_next_scrape() -> None:
    repo = _Repo([frozenset({"旧名字", "新名字"}), frozenset({"别人", "别名"})])
    assert await unify_official_name(cast("Any", repo), 1) is None
    assert repo.renamed == []


async def test_declined_superset_group_also_blocks() -> None:
    repo = _Repo([frozenset({"旧名字", "新名字", "第三个名字"})])
    assert await unify_official_name(cast("Any", repo), 1) is None
    assert repo.renamed == []


async def test_unify_current_name_renames_a_stale_stage_name_in_a_real_library(repo) -> None:
    """用户 12-20 第 16 条: 展示名是旧艺名, minnano / avbase 页面都写着现名且身份核对通过 -> 改名并留别名与可撤销的审核行."""
    from amane.db.models import Actor, ActorIdentityRecord
    from amane.handlers.actor_official_name import unify_current_name

    raw = {
        "minnano": {"name": "新艺名", "aliases": ["別名"]},
        "avbase": {"name": "新艺名", "aliases": ["旧艺名"]},
        "sougouwiki": {"name": "旧艺名", "aliases": ["旧艺名", "新艺名"]},
    }
    async with repo._write_session() as session:
        actor = Actor(name="旧艺名", raw=raw)
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
        assert actor.id is not None
        actor_id = actor.id
        session.add_all(
            [
                ActorIdentityRecord(actor_id=actor_id, site=site, evidence="confirmed", status="accepted")
                for site in ("minnano", "avbase")
            ]
        )
        await session.commit()

    decision = await unify_current_name(repo, actor_id)

    assert decision is not None and decision.name == "新艺名"
    renamed = await repo.get_actor(actor_id)
    assert renamed is not None and renamed.name == "新艺名"
    reviews, _ = await repo.list_facet_dedup_reviews()
    assert [row.names for row in reviews] == [["旧艺名", "新艺名"]]
    assert await unify_current_name(repo, actor_id) is None  # 已是现名: 再跑不动
