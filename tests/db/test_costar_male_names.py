"""共演候选的男优判定 (``costar_male_names``): 别的影片里分得出性别的来源明确标男、只有不分性别的来源标过女 -> 男优."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _film(repo: Repository, number: str, raw: dict[str, dict[str, object]]) -> None:
    await repo.upsert_metadata(number, raw=raw)


async def test_male_by_other_films_even_when_a_gender_blind_site_wrote_female(repo: Repository) -> None:
    for i in range(2):
        await _film(
            repo,
            f"M-{i}",
            {"javdb": {"actors": [{"name": "女優A", "gender": "female"}, {"name": "大沢真司", "gender": "male"}]}},
        )
    await _film(repo, "ADN-013", {"wayback_dmm": {"actors": [{"name": "大沢真司（中沢真）", "gender": "female"}]}})
    assert await repo.costar_male_names(["大沢真司（中沢真）"]) == {"大沢真司（中沢真）"}


async def test_not_male_when_a_gender_aware_site_says_female_or_there_is_no_male_label(repo: Repository) -> None:
    await _film(
        repo, "F-1", {"javdb": {"actors": [{"name": "女優B", "gender": "female"}, {"name": "甲子", "gender": "male"}]}}
    )
    await _film(repo, "F-2", {"javdb": {"actors": [{"name": "甲子", "gender": "female"}]}})
    await _film(repo, "F-3", {"wayback_dmm": {"actors": [{"name": "乙子", "gender": "female"}]}})
    assert await repo.costar_male_names(["甲子", "乙子"]) == set()
