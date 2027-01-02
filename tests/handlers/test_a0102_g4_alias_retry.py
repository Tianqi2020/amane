"""(fork, Q315) 这次学到新别名后, 查过答「没有」的来源带着新名字再问一次."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.db.models import ActorIdentityRecord, TaskType
from amane.db.repository import Repository
from amane.enums import ActorGender
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload

from .test_actor_defer import _actor, _Factory, _Fake, _hot, _run


class _Named(_Fake):
    """只认 ``knows`` 里的名字."""

    def __init__(self, meta: ActorMetadata | None, knows: str):
        super().__init__(meta)
        self.knows = knows
        self.asked: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.asked.append(name)
        return self._meta if name == self.knows else None


@pytest.mark.asyncio(loop_scope="function")
async def test_q315_sites_that_missed_are_asked_again_with_a_newly_learned_alias(
    repo: Repository, tmp_path: Path
) -> None:
    actor_id = await _actor(repo, "Alice")
    minnano = _Named(
        ActorMetadata(name="Alice", aliases=["ありす"], gender=ActorGender.FEMALE, birthday="2000-03-01"), "Alice"
    )
    javdb = _Named(ActorMetadata(name="ありす", aliases=["Alice"], gender=ActorGender.FEMALE), "ありす")
    gfriends = _Named(None, "nobody")
    hot = _hot(defer_slow_sites=False, cache_max_age_days=30)
    handler = ActorScrapeHandler(
        repo, _Factory({"minnano": minnano, "javdb": javdb, "gfriends": gfriends}), AsyncMock(), hot
    )

    first = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert first.success
    assert "ありす" in await repo.get_actor_aliases(actor_id)
    follow = [f for f in first.followups if f.task_type is TaskType.ACTOR_SCRAPE]
    assert len(follow) == 1
    payload = ActorScrapePayload.model_validate(follow[0].payload)
    assert "javdb" in payload.only_sites
    assert "minnano" not in payload.only_sites

    again = await _run(handler, payload, hot, tmp_path)
    assert again.success
    assert "ありす" in javdb.asked
    # 名字没再增加: 不再排
    assert not [f for f in again.followups if f.task_type is TaskType.ACTOR_SCRAPE]


class _ByName(_Fake):
    """不同的查找名命中不同的页面."""

    def __init__(self, pages: dict[str, ActorMetadata]):
        super().__init__(None)
        self.pages = pages
        self.asked: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.asked.append(name)
        return self.pages.get(name)


@pytest.mark.asyncio(loop_scope="function")
async def test_q315_a_rejected_page_makes_the_same_site_try_the_next_name(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor_id = await _actor(repo, "Alice")
    wrong = ActorMetadata(name="Alice", source_url="https://javdb.example/actors/wrong")
    right = ActorMetadata(name="ありす", source_url="https://javdb.example/actors/right")
    minnano = _Named(
        ActorMetadata(name="Alice", aliases=["ありす"], gender=ActorGender.FEMALE, birthday="2000-03-01"), "Alice"
    )
    javdb = _ByName({"Alice": wrong, "ありす": right})
    hot = _hot(defer_slow_sites=False, cache_max_age_days=30)
    handler = ActorScrapeHandler(
        repo, _Factory({"minnano": minnano, "javdb": javdb, "gfriends": _Fake(None)}), AsyncMock(), hot
    )
    listed = repo.list_actor_identity_records

    async def judged(actor: int | None = None) -> list[ActorIdentityRecord]:
        """身份核对把 ``wrong`` 页判成另一个人."""
        rows = [r for r in await listed(actor) if r.site != "javdb"]
        saved = await repo.get_actor(actor_id)
        page = ((saved.raw if saved else None) or {}).get("javdb") or {}
        status = "foreign" if page.get("source_url") == wrong.source_url else "accepted"
        return [*rows, ActorIdentityRecord(actor_id=actor_id, site="javdb", evidence=status, status=status)]

    monkeypatch.setattr(repo, "list_actor_identity_records", judged)

    first = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    follow = [f for f in first.followups if f.task_type is TaskType.ACTOR_SCRAPE]
    assert len(follow) == 1
    payload = ActorScrapePayload.model_validate(follow[0].payload)
    assert "javdb" in payload.only_sites

    javdb.asked.clear()
    again = await _run(handler, payload, hot, tmp_path)
    assert again.success
    assert "ありす" in javdb.asked
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert (saved.raw or {})["javdb"]["source_url"] == right.source_url
    assert not [f for f in again.followups if f.task_type is TaskType.ACTOR_SCRAPE]
