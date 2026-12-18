# ruff: noqa: T201
"""只读统计: 按「生日占位日期降精度」新规则, 数出一个库里会被改的演员人数 (不写库, 不联网).

用法 (数据库按只读方式打开)::

    uv run python scripts/report_birthday_precision.py <amane.db 路径> [--md-factor 5 --day-factor 2.5 --min-sample 200 --min-count 8]

做法: 取每个演员 ``raw`` 里各站的快照生日 -> 按全库统计识别各站占位写法 (``aggregate/birthday_precision``) ->
对每个演员用与刮削同一套降精度与表决 (``actor_identity``) 重新定生日 -> 与库里现值比较. 库里已锁定生日的演员不计 (锁定值不动).
库内值 (多源核对或人工审定采用的) 与刮削时一样作为一票参与.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from amane.aggregate.actor_identity import (
    Evidence,
    Resolution,
    _demote_birthdays,  # pyright: ignore[reportPrivateUsage]
    library_values,
    vote_fields,
)
from amane.aggregate.birthday_precision import (
    PlaceholderConfig,
    PlaceholderTable,
    detect_placeholders,
    table_from_entries,
)
from amane.config.manager import DEFAULT_BIRTHDAY_TIERS
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.actor.profile_order import default_profile_sites
from amane.crawlers.site_roles import ACTOR_PROFILE_SITES
from amane.utils.dates import date_precision


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("db")
    ap.add_argument("--md-factor", type=float, default=PlaceholderConfig.md_factor)
    ap.add_argument("--day-factor", type=float, default=PlaceholderConfig.day_factor)
    ap.add_argument("--min-sample", type=int, default=PlaceholderConfig.min_sample)
    ap.add_argument("--min-count", type=int, default=PlaceholderConfig.min_count)
    args = ap.parse_args()
    conn = sqlite3.connect(f"file:{Path(args.db).as_posix()}?mode=ro", uri=True)
    rows = conn.execute("select id, name, birthday, raw, field_sources, locked_fields from actors").fetchall()

    samples: dict[str, list[str]] = {}
    parsed: list[tuple[int, str, str | None, dict[str, str], dict[str, str], list[str]]] = []
    for actor_id, name, birthday, raw, sources, locked in rows:
        data = json.loads(raw) if raw else {}
        per_site = {
            site: snap["birthday"]
            for site, snap in data.items()
            if isinstance(snap, dict) and isinstance(snap.get("birthday"), str) and snap["birthday"]
        }
        for site, value in per_site.items():
            samples.setdefault(site, []).append(value)
        parsed.append(
            (
                actor_id,
                name,
                birthday,
                per_site,
                json.loads(sources) if sources else {},
                json.loads(locked) if locked else [],
            )
        )

    entries = detect_placeholders(
        samples, PlaceholderConfig(args.md_factor, args.day_factor, args.min_sample, args.min_count)
    )
    table = table_from_entries(entries)
    print("== 各站判出的占位写法 ==")
    for e in entries:
        print(f"  {e.site:14s} {e.kind:9s} {e.value:6s} 出现 {e.count} / 样本 {e.sample} (期望 {e.expected:.1f})")

    order = [str(s) for s in default_profile_sites(ACTOR_PROFILE_SITES)]
    empty = table_from_entries(())

    def decide(
        name: str, birthday: str | None, per_site: dict[str, str], field_sources: dict[str, str], tbl: PlaceholderTable
    ) -> str | None:
        results = {site: ActorMetadata.model_validate({"name": name, "birthday": v}) for site, v in per_site.items()}
        lib = library_values({"birthday": birthday}, field_sources, fields=["birthday"])
        voting, library = _demote_birthdays(results, lib or None, Resolution(), tbl)
        sites = [s for s in order if s in voting] + [s for s in voting if s not in order]
        vote = vote_fields(
            voting,
            dict.fromkeys(voting, Evidence.NONE),
            order=sites,
            fields=["birthday"],
            tiebreak_fields=("birthday",),
            library=library,
            tiers=DEFAULT_BIRTHDAY_TIERS,
        ).get("birthday")
        if vote is None or vote.conflict or vote.winner is None:
            return None
        return birthday if vote.winner_site == "库内" else str(vote.winner)

    kinds: Counter[str] = Counter()
    examples: dict[str, list[str]] = {}
    dropped = 0
    for _actor_id, name, birthday, per_site, field_sources, locked in parsed:
        if "birthday" in locked or not per_site:
            continue
        old = decide(name, birthday, per_site, field_sources, empty)
        new = decide(name, birthday, per_site, field_sources, table)
        if new == old:
            continue
        old_prec, new_prec = date_precision(old), date_precision(new)
        if new_prec in ("year", "month") and old_prec == "day":
            kind = f"旧规则是完整日期、新规则降为{'年份' if new_prec == 'year' else '年月'}"
        elif new is None:
            kind = "新规则下没有结果 (冲突)"
        elif old is None:
            kind = "旧规则冲突、新规则有结果"
        elif new_prec == "day" and old_prec == "day" and new[:4] == old[:4]:
            kind = "同年, 改用非占位来源的确切日期"
        elif new_prec == "day" and old_prec == "day":
            kind = "完整日期改了年份 (占位值退出年份表决)"
        else:
            kind = "其它"
        kinds[kind] += 1
        examples.setdefault(kind, []).append(f"{name}: 旧 {old} -> 新 {new}  ({per_site})")
        # 与库里现值比: 现值是完整日期、新结果精度更低
        if date_precision(birthday) == "day" and new_prec in ("year", "month"):
            dropped += 1
    print("\n== 新旧规则结果不同的演员 (不含生日已锁定的; 旧 = 同一套表决不做占位降精度) ==")
    for kind, n in kinds.most_common():
        print(f"  {kind}: {n}")
    for kind, items in examples.items():
        print(f"\n-- {kind} 样例 --")
        for line in items[:5]:
            print("  " + line)
    print(
        f"\n新旧规则不同的演员合计: {sum(kinds.values())}; 其中库里现值是完整日期、新结果降为年份 / 年月的: {dropped} (演员总数 {len(parsed)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
