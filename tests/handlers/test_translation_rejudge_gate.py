"""(fork, Q453) 开着大模型、没开简介翻译时启动过, 之后开了简介翻译, 存量不合格的影片简介仍重判排队."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.handlers.translation_rejudge import LANGUAGE_ID, REJUDGE_ID, RELINK_ID, rejudge_translations
from amane.lineage.rule_reruns import rerun_rule_ids

from .test_actor_overview_translate import _hot
from .test_translation_quality_flow import _film, store  # noqa: F401  (fixture)

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.lineage.store import LineageStore


@pytest.mark.asyncio
async def test_enabling_plot_translation_later_still_rejudges_stored_films(
    repo: Repository,
    store: LineageStore,  # noqa: F811
) -> None:
    await _film(repo, "AAA-002", "65岁的新人职员。下班顺路去了前辈家。")
    off = _hot()
    off.llm.translate_fields = []
    await rejudge_translations(repo, store, off)
    done = await rerun_rule_ids(store)
    assert RELINK_ID in done and not {REJUDGE_ID, LANGUAGE_ID} & done
    assert await repo.list_tasks(task_types=[TaskType.SCRAPE]) == []
    await rejudge_translations(repo, store, _hot())
    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert [t.payload["number"] for t in tasks] == ["AAA-002"]
