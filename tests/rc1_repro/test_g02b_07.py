"""G02b-07: 开着大模型、没开简介翻译时启动过一次, 之后开了简介翻译, 存量不合格的影片简介仍应重判排队.

前提: 库里有以前译坏的影片简介 (曾开过简介翻译, 后来从翻译字段里去掉; 或别处带来的), 用户大模型开着 (翻别的字段),
升级到带重判的版本启动一次, 之后把「简介」加回翻译字段再启动."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.handlers.translation_rejudge import rejudge_translations

from ..handlers.test_actor_overview_translate import _hot
from ..handlers.test_translation_quality_flow import _film, store  # noqa: F401  (fixture)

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
    await rejudge_translations(repo, store, _hot())
    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert [t.payload["number"] for t in tasks] == ["AAA-002"]
