"""(fork) 存量改判: 官网空模板页 (台账 Q216) 此前记成「没有可用数据」(``no_usable_metadata``) 的旧数据标记, 按新规则改成 ``not_found``.

新代码里グローリークエスト / DEEPS 对「站内没有的番号」抛 ``SourceError(NOT_FOUND)``, 旧标记 ``_stale.reason = no_usable_metadata`` 还留在
``metadata.raw`` 的该站快照里, 会继续被当站点缺口. 本脚本只改这两个站快照里 ``_stale.reason``, 并把原值记在 ``_stale.reclassified_from``
(``--revert`` 据此还原); 不联网、不动别的字段. 默认只读预演, ``--apply`` 写库, ``--revert`` 还原. 请先备份数据库或只在副本上跑.

用法::

    uv run python scripts/reclassify_not_found_snapshots.py --db <amane.db> [--apply | --revert]
"""

import argparse
import json
import sqlite3
import sys

SITES = ("gloryquest", "deeps")
OLD, NEW = "no_usable_metadata", "not_found"


def targets(con: sqlite3.Connection, reverse: bool) -> list[tuple[int, str, dict[str, object]]]:
    """``(metadata_id, 快照键, raw)``: 站名 (去语言后缀) 在 SITES 里且标记原因为旧值 (还原时为带 ``reclassified_from`` 的新值)."""
    found: list[tuple[int, str, dict[str, object]]] = []
    for metadata_id, text in con.execute("SELECT id, raw FROM metadata WHERE raw IS NOT NULL"):
        raw = json.loads(text)
        for key, snap in raw.items():
            mark = snap.get("_stale") if isinstance(snap, dict) else None
            if key.split(":", 1)[0] not in SITES or not isinstance(mark, dict):
                continue
            if (reverse and mark.get("reclassified_from") == OLD and mark.get("reason") == NEW) or (
                not reverse and mark.get("reason") == OLD
            ):
                found.append((metadata_id, key, raw))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--revert", action="store_true")
    args = parser.parse_args()
    con = sqlite3.connect(f"file:{args.db}?mode={'ro' if not (args.apply or args.revert) else 'rw'}", uri=True)
    rows = targets(con, args.revert)
    print(f"{'待还原' if args.revert else '待改判'}快照标记: {len(rows)} 条 (影片 {len({r[0] for r in rows})} 部)")  # noqa: T201
    if not (args.apply or args.revert):
        return 0
    for metadata_id, key, raw in rows:
        mark = raw[key]["_stale"]  # type: ignore[index]
        if args.revert:
            mark["reason"] = mark.pop("reclassified_from")
        else:
            mark["reclassified_from"], mark["reason"] = OLD, NEW
        con.execute("UPDATE metadata SET raw = ? WHERE id = ?", (json.dumps(raw, ensure_ascii=False), metadata_id))
    con.commit()
    print("完成")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
