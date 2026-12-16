"""只读核查: 找出库里所有占位名 / 垃圾别名 / 占位字段值 (演员表、演员别名、导演、系列、片商、发行商).

用法 (只读打开, 不写库)::

    uv run python scripts/audit_placeholder_values.py "file:E:/Claude/NAS-Emby/amane-dev/data/amane.db?mode=ro"

判定与入库前的过滤同一套 (``amane.parsing.placeholder`` / ``amane.parsing.alias_clean``). 存量的清理不在这里做、也不写删库迁移:
重新合并 / 重跑演员刮削 (走缓存) 后, 占位演员没有影片引用成为孤儿, 由现有的孤儿清理带备份删除; 别名行在演员刮削保存时重新校验.
"""

import json
import sqlite3
import sys

from amane.parsing.alias_clean import clean_actor_alias
from amane.parsing.placeholder import is_placeholder, is_placeholder_label


def audit(con: sqlite3.Connection) -> dict[str, list[tuple[int | str, str]]]:
    """各类问题 -> [(id 或番号, 原值)]."""
    found: dict[str, list[tuple[int | str, str]]] = {}
    for actor_id, name in con.execute("select id, name from actors"):
        if is_placeholder(name):
            found.setdefault("演员名是占位符", []).append((actor_id, name))
    for actor_id, name in con.execute("select actor_id, name from actor_aliases"):
        cleaned = clean_actor_alias(name)
        if cleaned != name:
            found.setdefault("别名需清洗" if cleaned else "别名是垃圾", []).append((actor_id, name))
    for number, directors, series, studio, publisher in con.execute(
        "select number, directors, series, studio, publisher from metadata"
    ):
        for value in json.loads(directors or "[]"):
            if isinstance(value, str) and is_placeholder_label(value):
                found.setdefault("导演是占位值", []).append((number, value))
        for key, value in (("系列", series), ("片商", studio), ("发行商", publisher)):
            if value and is_placeholder_label(value):
                found.setdefault(f"{key}是占位值", []).append((number, value))
    return found


def main() -> None:
    uri = sys.argv[1] if len(sys.argv) > 1 else "file:amane.db?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        for kind, rows in audit(con).items():
            sys.stdout.write(f"{kind}: {len(rows)}\n")
            for ref, value in rows[:20]:
                sys.stdout.write(f"  {ref}\t{value!r}\n")
    finally:
        con.close()


if __name__ == "__main__":
    main()
