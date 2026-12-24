"""NFO 的简介里写收录的番号: 写哪些, 与过期检查用同一份副本."""

from typing import TYPE_CHECKING

import pytest

from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.contents import contents_line
from amane.compilation.models import SoundResult
from amane.compilation.numbers import number_key
from amane.compilation.service import load_library, recompute
from amane.config import HotSettings
from amane.localized_names.nfo import nfo_view

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_plot_lists_what_is_known(repo: Repository) -> None:
    line = {"studio": "甲", "series": "丙", "release": "2020-01-01", "runtime": 120}
    await repo.upsert_metadata("AAA-001", actors=["乙"], **line)
    await repo.upsert_metadata("AAA-002", actors=["丁"], **line)
    guessed = await repo.upsert_metadata(
        "BEST-001", plot="原來的簡介", actors=["乙", "丁"], **(line | {"runtime": 240, "release": "2021-01-01"})
    )
    listed = await repo.upsert_metadata("ONEX-077")
    works = [AvbaseWork("ONEX-077", "", children=(WorkRef("MDTM-1"), WorkRef("MDTM-2")))]
    await recompute(repo, await load_library(repo), works)
    names = HotSettings().name_zh

    assert await contents_line(repo, guessed) is None, "只有推断的不写"
    assert (await nfo_view(repo, names, guessed, None, list_sources=True)).metadata.plot == "原來的簡介"
    assert (await nfo_view(repo, names, listed, None, list_sources=True)).metadata.plot == "收录: MDTM-1, MDTM-2"
    assert (await nfo_view(repo, names, listed, None)).metadata is listed, "没开就照旧"

    heard = [SoundResult(number_key("BEST-001"), number_key("AAA-001"), ((0, 4000, 0),), matched=True)]
    await recompute(repo, await load_library(repo), works, heard)
    view = await nfo_view(repo, names, guessed, None, list_sources=True)
    assert view.metadata.plot == "原來的簡介\n\n收录: AAA-001"
    assert guessed.plot == "原來的簡介", "库里的不变"
