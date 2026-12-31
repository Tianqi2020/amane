"""重算打码还原词表的 ``attested`` (各打码样式在 r18dev 全库标题里出现的部数), 写回 ``data/unmask_lexicon.json``.

词表增删词后跑一次: 新词的打码样式要在全库里出现够 ``MIN_ATTESTED`` 部才会被自动填 (见 ``aggregate/unmask.py``).
只读 r18dev 库的 ``derived_video`` 表 ``title_ja`` 一列, 不碰 amane 的库. 一次流式读完全部标题, 在内存里数, 不逐词查库.
来源三选一: PostgreSQL (连接串从环境变量 ``AMANE_R18DEV_URL`` 取, 不带参数运行; 带密码的连接串不收命令行参数); 离线导出的 sqlite 文件 (同名的表与列, 只读打开); 导出的 ``.txt`` (UTF-8, 一行一条标题).
只有含打码字的标题参与比词 (先用一次正则筛出来).

用法::

    uv run python scripts/unmask_attest.py    # 先设好环境变量 AMANE_R18DEV_URL
    uv run python scripts/unmask_attest.py <导出文件.sqlite>
    uv run python scripts/unmask_attest.py <导出文件.txt>
"""

import asyncio
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import asyncpg

from amane.aggregate.unmask import LEXICON_FILE, MASK_CHARS, count_attested, load_lexicon

_QUERY = "SELECT title_ja FROM derived_video WHERE title_ja IS NOT NULL"
ENV_DSN = "AMANE_R18DEV_URL"
"""与 ``refresh_number_prefixes.py`` 同一个环境变量."""
DATA_DIR = Path(__file__).resolve().parents[1] / "src" / "amane" / "data"
"""写回仓库里的词表; 按包定位在非 editable 安装时会写进 site-packages."""


def resolve_source(args: list[str]) -> str:
    """来源: 命令行的文件路径 / 无密码连接串, 或环境变量里的连接串. 拒绝时的说明不带连接串本身."""
    if len(args) > 1:
        sys.exit(__doc__)
    source = args[0] if args else os.environ.get(ENV_DSN, "")
    if not source:
        sys.exit(__doc__)
    if not source.lower().startswith("postgres"):  # 协议名不分大小写
        return source
    parts = urlsplit(source)
    if args and (parts.password is not None or "password" in parse_qs(parts.query)):
        sys.exit(f"错误: 带密码的连接串不能写在命令行上 (会进历史记录和进程列表); 设环境变量 {ENV_DSN} 后不带参数运行.")
    return "postgresql://" + source.partition("://")[2]  # asyncpg 不认 ``postgresql+asyncpg://``


def read_sqlite_titles(path: Path) -> list[str]:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return [row[0] for row in conn.execute(_QUERY)]
    finally:
        conn.close()


def read_text_titles(path: Path) -> list[str]:
    with path.open(encoding="utf-8") as lines:
        return [line.rstrip("\r\n") for line in lines]


def masked_only(titles: list[str]) -> list[str]:
    """含打码字 (含全角 ＊, 归一后是 *) 的标题."""
    mask = re.compile(f"[{re.escape(''.join(sorted(MASK_CHARS)))}＊]")
    return [title for title in titles if mask.search(title)]


async def fetch_titles(dsn: str) -> list[str]:
    # 只读角色默认带语句超时, 全库一次取完要关掉; 用游标分批取.
    conn = await asyncpg.connect(dsn, server_settings={"statement_timeout": "0"})
    try:
        async with conn.transaction(readonly=True):
            titles: list[str] = [row["title_ja"] async for row in conn.cursor(_QUERY, prefetch=5000)]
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
    source = resolve_source(sys.argv[1:])
    if source.startswith("postgresql://"):
        titles = asyncio.run(fetch_titles(source))
    elif source.endswith(".txt"):
        titles = read_text_titles(Path(source))
    else:
        titles = read_sqlite_titles(Path(source))
    attested = count_attested(masked_only(titles), load_lexicon())
    path = DATA_DIR / LEXICON_FILE
    write_attested(path, attested)
    sys.stdout.write(f"标题 {len(titles)} 部, 出现过的打码样式 {len(attested)} 个, 已写入 {path}\n")


if __name__ == "__main__":
    main()
