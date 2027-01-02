"""(fork, Q546) 按归档清单退回来源库的「补归属」(Q499). 不带 ``--apply`` 只报会清几行.

先停掉 amane; 用法: ``uv run python scripts/revert_snapshot_owners.py <sources.db> <归档目录> [--apply]``.
"""

import argparse
import asyncio
import sys
from pathlib import Path

from amane.sources import SourcesStore
from amane.sources.owner_fill import revert_owner_fill


async def _run(db: Path, archive: Path, apply: bool) -> int:
    store = SourcesStore(db)
    try:
        return len(await revert_owner_fill(store, archive, apply=apply))
    finally:
        await store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.db.is_file() or not args.archive.is_dir():
        parser.error("找不到来源库或归档目录")
    count = asyncio.run(_run(args.db, args.archive, args.apply))
    sys.stdout.write(f"{'cleared' if args.apply else 'would clear'}: {count} rows\n")


if __name__ == "__main__":
    main()
