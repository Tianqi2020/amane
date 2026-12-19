# ruff: noqa: T201
"""只读: 数出官方名单里只有「查不到」的名字、而别的来源列了够格的女演员 (``actor_merge._role_name_lists``) 的片.

用法: ``uv run python scripts/role_name_scan.py <数据目录>`` (以 ``mode=ro`` 打开 amane.db). 演员库实体按库里的演员行重建: 命中展示名或别名,
性别经资料站证实 = ``field_sources.gender`` 有值且不是影片名单 / 旧 NFO (与 ``actor_gender_confirmed_names`` 同口径).
"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import cast

from amane.aggregate.actor_merge import ROLE_NAME_WARNING, ActorEntity, merge_actor_lists
from amane.aggregate.stale import current_sources
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender

_UNCONFIRMED = {"film_cast", "local_nfo", "legacy_nfo", ""}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--max-names", type=int, default=40)
    args = parser.parse_args()
    cast("io.TextIOWrapper", sys.stdout).reconfigure(encoding="utf-8")
    db = sqlite3.connect(f"file:{Path(args.data_dir).as_posix()}/amane.db?mode=ro", uri=True)
    hits: dict[str, list[tuple[int, bool]]] = {}
    for actor_id, name, field_sources in db.execute("select id, name, field_sources from actors"):
        source = str((json.loads(field_sources or "{}")).get("gender") or "")
        hits.setdefault(name, []).append((actor_id, source not in _UNCONFIRMED))
    for alias, actor_id, field_sources in db.execute(
        "select al.name, a.id, a.field_sources from actor_aliases al join actors a on a.id = al.actor_id"
    ):
        source = str((json.loads(field_sources or "{}")).get("gender") or "")
        hits.setdefault(alias, []).append((actor_id, source not in _UNCONFIRMED))

    def entity(name: str) -> ActorEntity:
        found = hits.get(name, [])
        ids = frozenset(i for i, _ in found)
        return ActorEntity(
            ids=ids if len(ids) == 1 else frozenset(),
            ambiguous=len(ids) > 1,
            gender=ActorGender.UNKNOWN,
            gender_confirmed=len(ids) == 1 and found[0][1],
        )

    restored: list[str] = []
    slow: list[str] = []
    skipped: list[str] = []
    total = 0
    for number, variant, raw_text, actors_now in db.execute(
        "select number, variant, raw, actors from metadata where discarded_at is null order by id"
        + (f" limit {args.limit}" if args.limit else "")
    ):
        sources: list[tuple[str, list[FilmActor]]] = []
        for key, snap in current_sources(json.loads(raw_text or "{}")).items():
            if not isinstance(snap, dict) or not snap.get("actors"):
                continue
            names = [a for a in snap["actors"] if isinstance(a, dict) and a.get("name")]
            if names:
                sources.append((key, [FilmActor(name=a["name"]) for a in names]))
        if len(sources) < 2:
            continue
        total += 1
        pieces = {a.name for _, actors in sources for a in actors}
        if len(pieces) > args.max_names:  # 合集片 (几十上百个名字) 合并要几分钟: 跳过, 末尾报个数
            skipped.append(number)
            continue
        started = time.monotonic()
        merged = merge_actor_lists(sources, {name: entity(name) for name in pieces})
        if time.monotonic() - started > 5:
            slow.append(f"{number}: {time.monotonic() - started:.0f}s")
        if any(w.startswith(ROLE_NAME_WARNING) for w in merged.warnings):
            label = number + (f"[{variant}]" if variant else "")
            restored.append(
                f"{label}(现:{'、'.join(json.loads(actors_now or '[]'))} -> {'、'.join(a.name for a in merged.actors)})"
            )
    if skipped:
        print(f"名字多于 {args.max_names} 个的片 (合集) 跳过: {len(skipped)} 部")
    if slow:
        print("合并很慢的片:", slow)
    print(f"检查 {total} 部 (至少两个来源有演员)")
    print(f"官方名单被判为「查不到的名字」、改用别的来源的女演员: {len(restored)} 部")
    for line in restored:
        print("  ", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
