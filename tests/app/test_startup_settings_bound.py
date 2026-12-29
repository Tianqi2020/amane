"""(fork) 启动时排规则重跑 (会现挑受影响的片与演员) 之前, 判定要读的设置已经接好."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate import tunables
from amane.config import ActorScrapingConfig, HotSettings
from amane.handlers.facet_rule_rerun import FacetRuleRerun
from tests.api import conftest as api_conftest

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_settings_are_bound_before_rule_reruns_are_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[int | None, int | None, int | None, int]] = []

    async def queue(self: Any) -> None:
        repo = self._repo
        rules = repo._actor_rules
        seen.append(
            (
                repo.repost_gap_days(),
                repo.period_gap_days(),
                None if rules is None else rules().identity_name_link_min,
                tunables.actor_settings().recut_prefix_min_samples,
            )
        )

    monkeypatch.setattr(FacetRuleRerun, "queue", queue)
    tunables.bind(None)
    settings = HotSettings(
        actor_scraping=ActorScrapingConfig(
            repost_gap_days=201, name_period_gap_days=366, identity_name_link_min=3, recut_prefix_min_samples=7
        )
    )
    app = api_conftest.make_app(settings, tmp_path / "data", tmp_path / "logs", tmp_path / "files")
    try:
        async with app.router.lifespan_context(app):
            assert seen == [(201, 366, 3, 7)]
    finally:
        tunables.bind(None)
