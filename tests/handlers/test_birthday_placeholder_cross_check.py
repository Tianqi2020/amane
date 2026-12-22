"""占位日期统计的交叉检验开关 (设置 ``birthday_placeholder_cross_check``)."""

from __future__ import annotations

import pytest

from amane.config import ActorScrapingConfig
from amane.handlers.birthday_placeholders import recompute_placeholders

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Repo:
    """只有统计要读写的几个方法的替身: 站点 minnano 的 07-07 扎堆 (候选占位), 但官方档来源 (r18dev 取自 DMM 女优档案) 也给同一天 (真生日; 只有聚合站一致不够, 见 ``test_placeholder_copy_groups``)."""

    def __init__(self) -> None:
        self.saved: list[tuple[str, str]] = []

    async def collect_site_birthdays(self) -> dict[str, list[str]]:
        sample = [f"{1980 + i % 30}-{1 + i % 12:02d}-{1 + i % 25:02d}" for i in range(300)]
        return {"minnano": [*sample, *(f"{1990 + i % 9}-07-07" for i in range(20))]}

    async def collect_actor_site_birthdays(self) -> dict[int, dict[str, str]]:
        return {i: {"minnano": f"{1990 + i % 9}-07-07", "r18dev": f"{1990 + i % 9}-07-07"} for i in range(20)}

    async def list_birthday_placeholders(self) -> tuple[list[object], None]:
        return [], None  # 第一次统计: 没有上一份, 不排重算

    async def replace_birthday_placeholders(self, entries: object, **_tasks: object) -> None:
        self.saved = [(e.site, e.value) for e in entries]  # type: ignore[attr-defined]


async def test_cross_check_switch_controls_which_candidates_are_stored() -> None:
    off = _Repo()
    await recompute_placeholders(off, ActorScrapingConfig(birthday_placeholder_cross_check=False))  # type: ignore[arg-type]
    assert ("minnano", "07-07") in off.saved
    on = _Repo()
    await recompute_placeholders(on, ActorScrapingConfig(birthday_placeholder_cross_check=True))  # type: ignore[arg-type]
    assert ("minnano", "07-07") not in on.saved
