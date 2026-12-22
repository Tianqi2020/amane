"""浏览器测试用的 115 数据: 盘点过的几份原档, 其中一份有问题、一份认不出番号. 由 ``scripts/e2e/seed.py`` 调用.

没有登录 115, 后台重新打包不会开始; 核实表由程序按索引生成, 与 ``CLOUD115`` 同源.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlmodel.ext.asyncio.session import AsyncSession

from amane.cloud115.classify import Cloud115Category, match_key
from amane.cloud115.repack.table import refresh_originals
from amane.config.manager import Cloud115Config
from amane.db.cloud115_models import (
    Cloud115File,
    Cloud115OriginalProblem,
    Cloud115OriginalStatus,
    Cloud115Scan,
)
from amane.db.repos.cloud115_originals import OriginalQuery

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from amane.db.repository import Repository

_FOLDER = "/DMM"  # 文件夹名认得出来源, 才会列进核实表
#: 核实表里的几份: 待处理、有问题 (时长对不上)、认不出番号的文件名. 番号都不在合成影片里.
CLOUD115: dict[str, str] = {"pending": "ABC-301", "problem": "ABC-302", "unnamed": "看不出番号的文件"}


def cloud115_config() -> Cloud115Config:
    return Cloud115Config(include_paths=[_FOLDER], trusted_paths=[_FOLDER])


async def add_originals(engine: AsyncEngine, repo: Repository) -> None:
    now = datetime.now(UTC)
    async with AsyncSession(engine) as session:
        session.add(Cloud115Scan(finished_at=now, dirs_listed=1, entries_seen=len(CLOUD115)))
        session.add(Cloud115File(id="e2e-0", parent_id="0", is_dir=True, name=_FOLDER[1:], path=_FOLDER))
        for index, (kind, name) in enumerate(CLOUD115.items(), start=1):
            number = None if kind == "unnamed" else name
            session.add(
                Cloud115File(
                    id=f"e2e-{index}",
                    parent_id="e2e-0",
                    is_dir=False,
                    name=f"{name}.rar",
                    path=f"{_FOLDER}/{name}.rar",
                    size=index * 10**9,
                    sha1=f"{index:040X}",
                    category=Cloud115Category.ARCHIVE.value,
                    number=number,
                    match_key=match_key(number) if number is not None else None,
                )
            )
        await session.commit()
    await repo.initialize_processing_holds()
    await refresh_originals(repo, cloud115_config())
    [row], _ = await repo.cloud115_query_originals(OriginalQuery(text=CLOUD115["problem"]), offset=0, limit=1)
    assert row.id is not None
    await repo.cloud115_change_original(
        row.id,
        status=Cloud115OriginalStatus.PROBLEM,
        problem=Cloud115OriginalProblem.DURATION_MISMATCH,
        detail="包里 58 分钟, 片库 121 分钟",
    )
