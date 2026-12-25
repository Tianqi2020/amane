"""(fork) 定最新艺名在同一次任务里算到不动为止. 名字全是编的."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.aggregate import latest_stage_name
from amane.aggregate.latest_stage_name import MAX_SETTLE_ROUNDS, CurrentName, settle_current_name
from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import Actor
from amane.handlers import actor_stage_name
from amane.handlers.actor_stage_name import StageNameUpdater

if TYPE_CHECKING:
    from amane.db.repository import Repository

# 展示名「甲野一」: 两站主名「乙川二」(别名「丙山三」), sougouwiki 跳转「丙山三」. 第一遍取跳转名, 第二遍它成了两站的别名, 才取主名.
_SNAPSHOTS = {site: ActorMetadata(name="乙川二", aliases=["丙山三"]) for site in ("minnano", "javstash")}
_WIKI = ActorMetadata(name="乙川二", aliases=["丙山三"], current_name="丙山三")


def test_one_call_reaches_the_name_that_stays() -> None:
    decided = settle_current_name(_SNAPSHOTS, _WIKI, "甲野一")
    assert decided is not None and decided.name == "乙川二"
    again = settle_current_name(_SNAPSHOTS, _WIKI, decided.name)
    assert again is not None and again.name == decided.name


def test_a_name_still_changing_at_the_limit_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def never_stable(*args: object) -> CurrentName:
        calls.append(str(args[2]))
        return CurrentName(f"名{len(calls)}", "编的")

    monkeypatch.setattr(latest_stage_name, "decide_current_name", never_stable)

    assert settle_current_name({}, None, "甲野一") is None
    assert len(calls) == MAX_SETTLE_ROUNDS


@pytest.mark.asyncio
async def test_updater_takes_the_settled_name(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(actor_stage_name, "trusted_snapshots", lambda raw, statuses: dict(_SNAPSHOTS))
    monkeypatch.setattr(repo, "list_actor_identity_records", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "get_actor_official_views", AsyncMock(return_value=(None, None, [])))
    monkeypatch.setattr(repo, "get_actor_name_credits", AsyncMock(return_value=[]))

    decided = await StageNameUpdater(repo, HotSettings()).latest_name(Actor(id=1, name="甲野一"), _WIKI)

    assert decided is not None and decided.name == "乙川二"
