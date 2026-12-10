"""重算打码还原词表的 ``attested`` (各打码样式在 r18dev 全库标题里出现的部数), 写回 ``data/unmask_lexicon.json``.

词表增删词后跑一次: 新词的打码样式要在全库里出现够 ``MIN_ATTESTED`` 部才会被自动填 (见 ``aggregate/unmask.py``).
只读 r18dev 库 (``derived_video.title_ja``), 不碰 amane 的库.

用法::

    uv run python scripts/unmask_attest.py postgresql://r18dev_readonly:<密码>@127.0.0.1:5432/r18dev
"""

import asyncio
import json
import sys
from importlib.resources import files
from pathlib import Path

import asyncpg

from amane.aggregate.unmask import LEXICON_FILE, count_attested, load_lexicon


async def fetch_titles(dsn: str) -> list[str]:
    # 只读角色默认带语句超时, 全库一次取完要关掉; 用游标分批取.
    conn = await asyncpg.connect(dsn, server_settings={"statement_timeout": "0"})
    try:
        async with conn.transaction(readonly=True):
            query = "SELECT title_ja FROM derived_video WHERE title_ja IS NOT NULL"
            titles: list[str] = [row["title_ja"] async for row in conn.cursor(query, prefetch=5000)]
    finally:
        await conn.close()
    return titles


def write_attested(path: Path, attested: dict[str, int]) -> None:
    """词表文件保持「每个键一行」的写法, 只替换 ``attested``."""
    data = json.loads(path.read_text(encoding="utf-8"))
    data["attested"] = attested
    lines = [
        f" {json.dumps(key, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)}"
        for key, value in data.items()
    ]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    titles = asyncio.run(fetch_titles(sys.argv[1]))
    attested = count_attested(titles, load_lexicon())
    path = Path(str(files("amane.data").joinpath(LEXICON_FILE)))
    write_attested(path, attested)
    sys.stdout.write(f"标题 {len(titles)} 部, 出现过的打码样式 {len(attested)} 个, 已写入 {path}\n")


if __name__ == "__main__":
    main()
