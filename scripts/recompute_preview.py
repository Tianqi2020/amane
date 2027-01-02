"""(fork) 合入前预演: 这个分支合入后, 规则自动重跑会把库里哪些已有内容改掉. 生成 ``data-change`` 清单.

    python scripts/recompute_preview.py --data-dir <在用数据目录> --work-dir <放副本的目录> --base origin/main

只比「同一份快照关 / 开新规则」会漏掉处理器里的重判保险、基线上积压的差异和图片重做, 所以这里在库副本上跑真实路径
(``RECOMPUTE`` 任务带 ``adopt_differs``, 参数同规则重跑): 基线代码一遍、本分支代码一遍, 各自与库里现值比, 再套自动采用过滤.
在用数据目录只读 (库用 sqlite backup 拷出; 设置文件只被副本进程读取, 不拷贝、不回写). 不联网、不调大模型.
``--compilations`` (或两边合集判定规则版本不同) 时另比合集识别的结果与各文件的整理去向.
用法与输出见 ``docs/dev/recompute.md`` 的「合入前预演」.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import traceback
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

import psutil
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine

# 本文件里对 ``amane`` 的函数内导入是有意的 (AGENTS.md「禁止内部导入」的例外): 子进程按 job 里的 ``src`` 加载被比的那份
# 代码 (基线可能还没有这些模块, 要在用到时才导入并先核对版本), 父进程不带起应用; 直接导入 media 会循环导入.
REPO_ROOT = Path(__file__).resolve().parents[1]

# 重算会打开的库与小文件; 其余 (备份、缓存目录、令牌、会话) 不拷. 原页库大, 只有要重新解析时才拷.
DATABASES = (
    "amane.db",
    "lineage.db",
    "sources.db",
    "translations.db",
    "llm_rulings.db",
    "outputs.db",
    "compilations.db",
    "community-cast.db",
    "performer-lists.db",
)
RAW_PAGES = "raw-pages.db"
SMALL_FILES = (
    "image_rejections.json",
    "fingerprints.json",
    "upstream_placeholders.json",
    "placeholder_review.json",
    "dmm_dvd_cover.json",
    "r18_seen.json",
    "retry_counts.json",
)
SMALL_DIRS = ("plugins", "av_league")

SERIES_COLUMNS = ("kind", "kind_of", "official_release", "release", "actors", "runtime_mins")
"""系列清单里算「内容」的列; 只改了来源 / 理由 / 规则版本号的不进清单, 只计数."""
SERIES_BOOKKEEPING = ("kind_source", "kind_reason", "kind_version")

SOUND_DB = "sound_prints.db"
SOUND_TABLES = ("pairs", "state")
"""声纹库里重算合集要用的两张; 声纹本身太大, 重算也用不到, 不拷."""
COMPILATION_TAG_NAMES = ("合集", "短片合并", "重新剪辑")

IMAGE_FIELD_NAMES = ("thumb_urls", "poster_urls", "trailer_urls", "extrafanart_urls")

ONLY_PR = "only_pr"
BOTH_SAME = "both_same"
BOTH_DIFFER = "both_differ"
ONLY_BASE = "only_base"
AFTER_MODEL = "after_model"
CATEGORY_TEXT = {
    AFTER_MODEL: "模型答完才采用 (这部片现在等模型, 答完重算会一起改; 打码字段本身不列)",
    ONLY_PR: "仅本分支的代码会改",
    BOTH_SAME: "基线代码重算也会改成同样的值 (积压差异, 本次重跑会一起改)",
    BOTH_DIFFER: "基线代码重算也会改, 但值不同",
    ONLY_BASE: "只有基线代码会改, 本分支不改",
}


# --- 纯函数 (比对与清单) ---


def as_text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def image_kind(candidate: Any, *, bare: bool, recompare: bool, listed: bool = False) -> str:
    """``listed``: 库里现值仍在新候选里."""
    if bare:
        return "库里是只有图床根地址的网址"
    if recompare and candidate is not None:
        return "重比 DUGA / 版次官网封面"
    if listed:
        return "现值仍在候选里, 高清图 / DVD 封套还没和它取舍过 (剧照: 现用那组仍在候选里, 只是不排第一)"
    return "现值不在新候选里, 换首张"


def covers_uncompared(image_drift: Any, stored: str | None, candidate: Any, materialized: Any) -> bool:
    """DUGA / 版次官网封面是否算没比过 (同 ``image_drift.image_drift``; 基线代码没有旧规则版本的判断时照它的算法)."""
    extra = [*getattr(candidate, "edition_covers", ()), *getattr(candidate, "duga_covers", ())]
    if not extra or not candidate.thumb_urls or stored is None:
        return False
    compared = materialized.covers if materialized is not None else None
    if compared is None and stored in extra and not getattr(candidate, "edition_covers", ()):
        return False
    if compared == image_drift.covers_digest(candidate):
        return False
    older = getattr(image_drift, "_made_under_older_rules", None)
    if older is None or compared is None or getattr(materialized, "covers_rule_sensitive", True):
        return True
    return not older(compared, candidate)


def film_changes(film: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """一部片一侧的结果 -> 采用时会改的项 ``{字段: {before, after, note}}``. 不是「有差异」的没有."""
    if film.get("status") != "differs":
        return {}
    detail: Mapping[str, Any] = film.get("detail") or {}
    extra: Mapping[str, Any] = film.get("extra") or {}
    images: Mapping[str, str] = film.get("images") or {}
    old_sources: Mapping[str, str] = film.get("sources_before") or {}
    new_sources: Mapping[str, str] = film.get("sources_after") or {}
    out: dict[str, dict[str, Any]] = {}
    for name in film.get("changed") or ():
        diff = detail.get(name) or {}
        item = {"before": as_text(diff.get("stored")), "after": as_text(diff.get("candidate")), "note": []}
        if name in IMAGE_FIELD_NAMES:
            item["image"] = images.get(name) or "图片现值不在新候选里"
        elif name in new_sources and old_sources.get(name) != new_sources[name]:
            item["note"].append(f"取值来源 {old_sources.get(name) or '无'} -> {new_sources[name]}")
        elif name in new_sources:
            item["note"].append(f"取值来源 {new_sources[name]}")
        for key, label in (("gate_rejected", "规则闸门拒绝"), ("reparsed_out", "重新解析后来源不再给")):
            if diff.get(key):
                item["note"].append(f"{label}: {diff[key]}")
        if diff.get("nfo_dropped"):
            item["note"].append("原值取自旧 NFO, 撤下")
        if diff.get("spelling_only"):
            item["note"].append("只有写法不同")
        out[name] = item

    def add(field: str, before: Any, after: Any, note: str) -> None:
        out[field] = {"before": as_text(before), "after": as_text(after), "note": [note]}

    for name, diff in (extra.get("source_changes") or {}).items():
        add(f"field_sources.{name}", diff.get("stored"), diff.get("candidate"), "值不变, 只改记来源")
    if marks := extra.get("identity_marks"):
        add("raw._identity", "", "按本次判定改写: " + ", ".join(marks), "快照上的身份标记改写")
    if costars := extra.get("costar_changes"):
        add("costars", "", costars, "待审共演整组替换")
    if stale := extra.get("stale_costars"):
        add("costars.stale", stale, "", "旧规则拆出的括号残段")
    if records := extra.get("unmask_missing"):
        add("unmask_records", "", records, "补记打码还原记录")
    if reviews := extra.get("legacy_reviews"):
        add("nfo_reviews", reviews, "结案", "旧 NFO 判定行结案")
    if reviews := extra.get("edition_reviews"):
        add("nfo_reviews.版次待定", "", reviews, "新增版次待审行")
    return out


def pending_changes(film: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """等模型的片 (``needs_model``) 里打码字段以外的差异: 模型答完的重算会自动采用它们 (``scheduler/auto_model_rerun.py``)."""
    if film.get("status") != "needs_model" or not (found := film.get("after_model")):
        return {}
    return film_changes({**film, "images": {}, **found, "status": "differs"})


def unblocked_changes(result: Any, full: Any, skip: Collection[str]) -> dict[str, Any]:
    """``full``: 同一部片不按「等模型」挡字段再比一次; 返回挡着时 (``result``) 没列、又不在 ``skip`` (打码字段) 里的差异, 全没有是空."""
    changed = [n for n in full.changed if n not in result.changed and n not in skip]
    extra: dict[str, Any] = {
        "source_changes": {k: v for k, v in full.source_changes.items() if k not in skip},
        "unmask_missing": {k: v for k, v in full.unmask_missing.items() if k not in skip},
        "costar_changes": full.costar_changes,
    }
    extra["unmask_records"] = sorted(extra["unmask_missing"])
    for name in ("identity_marks", "stale_costars", "legacy_reviews", "edition_reviews", "costar_changes"):
        # 基线代码的比对结果可能还没有某一项
        extra[name] = [v for v in getattr(full, name, ()) if v not in getattr(result, name, ())]
    extra = {k: v for k, v in extra.items() if v}
    if not changed and not extra:
        return {}
    return {"changed": changed, "detail": {n: full.detail.get(n) for n in changed}, "extra": extra}


def classify(
    base: Mapping[str, Mapping[str, Any]], pr: Mapping[str, Mapping[str, Any]]
) -> list[tuple[str, str, Mapping[str, Any], Mapping[str, Any] | None]]:
    """两侧的改动 (键 -> ``{before, after, note}``) 归类: ``[(类别, 键, 采用的那份, 基线那份)]``."""
    out: list[tuple[str, str, Mapping[str, Any], Mapping[str, Any] | None]] = []
    for key, item in pr.items():
        other = base.get(key)
        if other is None:
            out.append((ONLY_PR, key, item, None))
        else:
            out.append((BOTH_SAME if other["after"] == item["after"] else BOTH_DIFFER, key, item, other))
    out += [(ONLY_BASE, key, item, item) for key, item in base.items() if key not in pr]
    return out


def film_rows(
    base: Mapping[str, Mapping[str, Any]], pr: Mapping[str, Mapping[str, Any]], picked_by: Mapping[str, Sequence[str]]
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    """``base`` / ``pr``: 影片 id (字符串) -> 子进程给的结果. 返回 (清单行, 图片行, 只有基线会改的).

    只有本分支「自动采用」的片进清单 (扣下的另列); 基线那侧同样只算它会自动采用的."""
    rows: list[dict[str, str]] = []
    images: list[dict[str, str]] = []
    only_base: list[dict[str, str]] = []
    for film_id in sorted({*base, *pr}, key=int):
        mine, theirs = pr.get(film_id) or {}, base.get(film_id) or {}
        film = mine or theirs
        target = f"{film.get('number', film_id)}" + (f" [{film['variant']}]" if film.get("variant") else "")
        after_pr = film_changes(mine) if mine.get("adopted") else {}
        after_base = film_changes(theirs) if theirs.get("adopted") else {}
        later = pending_changes(mine)
        rules = "、".join(picked_by.get(film_id, ()))
        found = classify(after_base, after_pr)
        found = [f for f in found if not (f[0] == ONLY_BASE and f[1] in later)]
        found += [(AFTER_MODEL, key, item, after_base.get(key)) for key, item in later.items()]
        for category, field, item, other in found:
            notes = [CATEGORY_TEXT[category], *item.get("note", ())]
            if category in (BOTH_DIFFER, AFTER_MODEL) and other is not None:
                notes.append(f"基线会改成 {other['after'][:200]}")
            if rules:
                notes.append(f"挑片规则 {rules}")
            row = {"target": target, "field": field, "before": item["before"], "after": item["after"]}
            if kind := item.get("image"):
                row["after"] = f"(联网重做图片后才知道; 现算候选: {item['after']})"
                notes.insert(0, kind)
            row |= {"reason": "; ".join(notes), "category": category}
            if category == ONLY_BASE:
                only_base.append(row)
                continue
            rows.append(row)
            if item.get("image"):
                images.append({**row, "kind": item["image"]})
    return rows, images, only_base


def series_changes(
    before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]]
) -> tuple[dict[str, dict[str, Any]], int]:
    """系列清单作品一侧的改动 (键 ``清单id|番号|列``) 与只改了记录列的部数."""
    out: dict[str, dict[str, Any]] = {}
    bookkeeping = 0
    for work_id, old in before.items():
        new = after.get(work_id)
        if new is None:
            continue
        changed = [c for c in SERIES_COLUMNS if old[c] != new[c]]
        for column in changed:
            key = f"{old['catalog_id']}|{old['number']}|{column}"
            out[key] = {"before": as_text(old[column]), "after": as_text(new[column]), "note": []}
            if column in ("kind", "kind_of") and new.get("kind_reason"):
                out[key]["note"].append(f"判定理由: {new['kind_reason']}")
        if not changed and any(old[c] != new[c] for c in SERIES_BOOKKEEPING):
            bookkeeping += 1
    return out, bookkeeping


def series_rows(
    base: Mapping[str, Mapping[str, Any]], pr: Mapping[str, Mapping[str, Any]]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    rows: list[dict[str, str]] = []
    only_base: list[dict[str, str]] = []
    for category, key, item, other in classify(base, pr):
        catalog, number, column = key.split("|", 2)
        notes = [CATEGORY_TEXT[category], *item.get("note", ())]
        if category == BOTH_DIFFER and other is not None:
            notes.append(f"基线会改成 {other['after'][:200]}")
        row = {
            "target": f"系列清单 {catalog} {number}",
            "field": column,
            "before": item["before"],
            "after": item["after"],
            "reason": "; ".join(notes),
            "category": category,
        }
        (only_base if category == ONLY_BASE else rows).append(row)
    return rows, only_base


def compilation_rows(base: Mapping[str, str], pr: Mapping[str, str]) -> list[dict[str, str]]:
    """``read_compilations`` 两边的结果里不一样的项."""
    rows: list[dict[str, str]] = []
    for key in sorted({*base, *pr}):
        before, after = base.get(key, ""), pr.get(key, "")
        if before == after:
            continue
        target, field = key.split("|", 1)
        row = {"target": target, "field": field, "before": before, "after": after}
        rows.append(row | {"reason": "合集识别重算", "category": ONLY_PR})
    return rows


def placement_rows(base: Mapping[str, Mapping[str, str]], pr: Mapping[str, Mapping[str, str]]) -> list[dict[str, str]]:
    """两边 (媒体文件 id -> 番号、所在库、去向) 去向不一样的文件."""
    rows: list[dict[str, str]] = []
    for key in sorted({*base, *pr}, key=int):
        mine, theirs = pr.get(key) or {}, base.get(key) or {}
        before, after = theirs.get("dest", ""), mine.get("dest", "")
        if before == after:
            continue
        film = mine or theirs
        row = {"target": f"{film['number']} (文件 {key})", "field": "整理去向", "before": before, "after": after}
        rows.append(row | {"reason": f"所在库 {film['library']}", "category": ONLY_PR})
    return rows


def series_by_catalog(rows: Iterable[Mapping[str, str]]) -> dict[str, int]:
    """系列清单的清单行 -> 清单 id -> 变了几部."""
    found: dict[str, set[str]] = {}
    for row in rows:
        head, _, rest = row["target"].partition(" ")
        if head == "系列清单":
            catalog, _, number = rest.partition(" ")
            found.setdefault(catalog, set()).add(number)
    return {catalog: len(numbers) for catalog, numbers in sorted(found.items(), key=lambda item: int(item[0]))}


def rules_version(src: Path) -> str | None:
    """这份代码的合集判定规则版本; 没有这个模块为空."""
    path = src / "amane" / "compilation" / "judge.py"
    if not path.is_file():
        return None
    found = re.search(r'^RULES_VERSION = "([^"]*)"', path.read_text(encoding="utf-8"), re.MULTILINE)
    return found[1] if found else None


# --- 分片 ---


def default_shards() -> int:
    return min(4, max(1, (os.cpu_count() or 1) // 5))


def split_ids(ids: Sequence[int], shards: int) -> list[list[int]]:
    """均分成至多 ``shards`` 份 (隔位取, 新旧片摊匀); 片比份数少时不留空份."""
    count = min(shards, len(ids))
    return [list(ids[i::count]) for i in range(count)]


def merge_films(parts: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """各分片的 ``movies`` 输出 (影片 id -> 结果) 并成一份, 按 id 排序 (同不分片时的结果表顺序)."""
    merged: dict[str, Any] = {}
    for part in parts:
        if both := merged.keys() & part.keys():
            raise ValueError(f"分片之间有重复的影片: {sorted(both)[:10]}")
        merged.update(part)
    return {key: merged[key] for key in sorted(merged, key=int)}


# --- 副本 ---


def backup_db(src: Path, dst: Path) -> None:
    with (
        closing(sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(dst)) as target,
    ):
        source.backup(target)


def copy_data(source: Path, target: Path, *, raw_pages: bool = False, only_main: bool = False) -> None:
    target.mkdir(parents=True)
    names = ("amane.db",) if only_main else (*DATABASES, *((RAW_PAGES,) if raw_pages else ()))
    for name in names:
        if (source / name).is_file():
            print(f"  copy {name} ({(source / name).stat().st_size >> 20} MB)", flush=True)  # noqa: T201
            backup_db(source / name, target / name)
    for name in SMALL_FILES:
        if (source / name).is_file():
            shutil.copy2(source / name, target / name)
    for name in SMALL_DIRS:
        if (source / name).is_dir():
            shutil.copytree(source / name, target / name)


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def copy_sound_pairs(src: Path, dst: Path) -> None:
    """声纹库里只拷比过的结果与「还没算进合集」的记号; ``src`` 只读打开, 没有就什么也不做."""
    if not src.is_file():
        return
    with closing(_read_only(src)) as source, closing(sqlite3.connect(dst)) as target, target:
        for table in SOUND_TABLES:
            found = source.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if found is None:
                continue
            target.execute(found[0])
            cursor = source.execute(f"SELECT * FROM {table}")
            marks = ",".join("?" * len(cursor.description))
            target.executemany(f"INSERT INTO {table} VALUES ({marks})", cursor)


def read_compilations(data_dir: Path) -> dict[str, str]:
    """合集识别写进主库的内容: ``番号|项`` -> 值. 基线没有的表当成空."""
    out: dict[str, str] = {}
    with closing(_read_only(data_dir / "amane.db")) as conn:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        films = {
            i: f"{number} [{variant}]" if variant else number
            for i, number, variant in conn.execute("SELECT id, number, variant FROM metadata")
        }
        if "movie_compilations" in tables:
            for i, kind, level in conn.execute("SELECT metadata_id, kind, level FROM movie_compilations"):
                out[f"{films.get(i, i)}|合集种类"] = f"{kind} {level or '-'}"
        if "compilation_links" in tables:
            query = (
                "SELECT compilation_id, compilation_number, source_number, source_key, level, bases, removed "
                "FROM compilation_links"
            )
            for i, number, source, key, level, bases, removed in conn.execute(query):
                value = level + (" 声纹" if "sound" in json.loads(bases) else "") + (" 去掉" if removed else "")
                out[f"{films.get(i, number)}|收录 {source or key}"] = value
        if "content_overlaps" in tables:
            query = "SELECT metadata_id, other_number, presence, relation, basis FROM content_overlaps"
            for i, other, presence, relation, basis in conn.execute(query):
                out[f"{films.get(i, i)}|内容在库 {other}"] = f"{presence} {relation} {basis}"
        if "movie_forms" in tables:
            for i, form in conn.execute("SELECT metadata_id, form FROM movie_forms"):
                out[f"{films.get(i, i)}|形态"] = form
        marks = ",".join("?" * len(COMPILATION_TAG_NAMES))
        query = (
            "SELECT m.metadata_id, t.name FROM metadata_tags m JOIN tags t ON t.id = m.tag_id "
            f"WHERE t.name IN ({marks}) ORDER BY m.metadata_id, t.name"
        )
        tags: dict[int, list[str]] = {}
        for i, name in conn.execute(query, COMPILATION_TAG_NAMES):
            tags.setdefault(i, []).append(name)
        out.update({f"{films.get(i, i)}|合集标签": "、".join(names) for i, names in tags.items()})
    return out


def overlap_stats(found: Mapping[str, str]) -> dict[str, int]:
    """``read_compilations`` 结果里各种标记与配信短片各有多少部."""
    films: dict[str, set[str]] = {}
    for key, value in found.items():
        target, field = key.split("|", 1)
        if field.startswith("内容在库 "):
            films.setdefault(value.split(" ", 1)[0], set()).add(target)
        elif field == "形态":
            films.setdefault(value, set()).add(target)
    return {name: len(targets) for name, targets in sorted(films.items())}


def sound_films(data_dir: Path) -> set[str]:
    """已经取过声纹的影片 (番号键)."""
    path = data_dir / SOUND_DB
    if not path.is_file():
        return set()
    with closing(_read_only(path)) as conn:
        return {film for (film,) in conn.execute("SELECT DISTINCT film FROM prints")}


def read_series(data_dir: Path) -> dict[str, dict[str, Any]]:
    columns = ("id", "catalog_id", "number", *SERIES_COLUMNS, *SERIES_BOOKKEEPING)
    with closing(sqlite3.connect(f"{(data_dir / 'amane.db').resolve().as_uri()}?mode=ro", uri=True)) as conn:
        found = conn.execute(f"SELECT {', '.join(columns)} FROM series_catalog_works").fetchall()
    return {str(row[0]): dict(zip(columns, row, strict=True)) for row in found}


def db_newer_than(data_dir: Path, src: Path) -> bool:
    """库的迁移版本是否比 ``src`` 这份代码高 (有它不认识的 revision)."""
    from amane.db.sqlite_migrate import needs_upgrade

    try:
        needs_upgrade(data_dir / "amane.db", script_location=src / "amane" / "db" / "migrations")
    except RuntimeError:
        return True
    return False


def guard_source(source: Path) -> None:
    """本进程从此不许写 ``source`` (在用数据目录) 里的任何东西: 写开文件、改名、删、建目录、非只读开库一律抛 ``PermissionError``.
    审计钩子装上就撤不掉, 只在子进程里用."""
    root = os.path.normcase(source.resolve()) + os.sep
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    changes = {"os.remove", "os.rmdir", "os.mkdir", "os.rename", "os.link", "os.symlink", "os.chmod"}
    changes |= {"os.truncate", "os.utime", "shutil.rmtree"}

    def inside(path: Any) -> bool:
        if not isinstance(path, (str, bytes, os.PathLike)):
            return False
        return (os.path.normcase(Path(os.fsdecode(path)).resolve()) + os.sep).startswith(root)

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event == "open":
            refused = bool((args[2] or 0) & write_flags) and inside(args[0])
        elif event in changes:
            refused = any(inside(a) for a in args[:2])
        elif event == "sqlite3.connect":
            name = os.fsdecode(args[0])
            if name.startswith("file:"):
                refused = "mode=ro" not in name and inside(url2pathname(urlsplit(name).path))
            else:
                refused = inside(name)
        else:
            return
        if refused:
            raise PermissionError(f"预演不许写在用数据目录: {event}")

    sys.addaudithook(hook)


def use_source_images(source: Path) -> None:
    """副本里没有的图片缓存文件改读在用数据目录的那份 (不复制, 只读): 离线重算要看缓存里下到过什么图.
    新写出的文件仍在副本里 (路径由副本目录算出), ``guard_source`` 兜底拦住任何对在用目录的写."""
    from amane.app import recompute_worker  # noqa: F401  先走一遍子进程平常的导入顺序 (直接导入 media 会循环导入)
    from amane.media import ResourceStore

    guard_source(source)
    original = ResourceStore.full_path

    def full_path(self: Any, resource: Any) -> Path:
        path = original(self, resource)
        if path.exists() or not path.is_relative_to(self.data_dir):
            return path
        other = source / path.relative_to(self.data_dir)
        return other if other.is_file() else path

    ResourceStore.full_path = full_path


def upgrade_copy(data_dir: Path, src: Path) -> None:
    """被比的代码带新迁移时, 副本先升到这份代码的版本 (只改副本, 不备份). 已是最新的不动;
    库比代码新的不升, 照旧在新库上跑 (输出里注明)."""
    from amane.db.sqlite_migrate import upgrade_sqlite_database

    if not db_newer_than(data_dir, src):
        upgrade_sqlite_database(data_dir / "amane.db", backup=False)


# --- 子进程: 用某一份代码在副本上跑 ---


def _prepare_child(job: Mapping[str, Any]) -> None:
    """核对跑的是指定的那份代码; 设置从 ``config`` 只读加载、从不回写."""
    import amane
    from amane.config import manager
    from amane.observability import setup_logging

    if not Path(amane.__file__).resolve().is_relative_to(Path(job["src"]).resolve()):
        raise RuntimeError(f"导入的不是指定的代码: {amane.__file__}")
    config = Path(job["config"])
    manager.ColdSettings.config_path = property(lambda self: config)  # ty: ignore[invalid-assignment]
    manager.ConfigManager._write_toml = staticmethod(lambda path, data: None)  # ty: ignore[invalid-assignment]
    manager.ConfigManager._persist = lambda self, hot: None  # type: ignore[method-assign]
    # 回滚只改内存: 原实现按原字节写回 (或删掉) 配置文件
    manager.ConfigManager.restore = lambda self, snapshot: self._set_hot(snapshot.hot)  # type: ignore[method-assign]
    me = psutil.Process()
    me.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
    setup_logging("ERROR")
    if job.get("compilation_settings"):
        _override_compilation(job["compilation_settings"])
    if source := job.get("source_data"):
        use_source_images(Path(source))


def _override_compilation(overrides: Mapping[str, Any]) -> None:
    """只在内存里改合集识别的设置; 只用这份代码认得的键."""
    from amane.config import manager

    original = manager.ConfigManager.with_cold

    def with_cold(*args: Any, **kwargs: Any) -> Any:
        config = original(*args, **kwargs)
        current = config.hot.compilation
        kept = {k: v for k, v in overrides.items() if k in type(current).model_fields}
        changed = type(current).model_validate(current.model_dump() | kept)
        config._set_hot(config.hot.model_copy(update={"compilation": changed}))
        return config

    manager.ConfigManager.with_cold = with_cold  # ty: ignore[invalid-assignment]


def _rules() -> list[dict[str, Any]]:
    from amane.lineage.rule_changes import RULE_CHANGES

    return [
        {
            "id": c.id,
            "subject": c.subject,
            "affected_only": c.affected_only,
            "plans": list(getattr(c, "plans", ()) or ()),
            "refetch": list(getattr(c, "refetch", ()) or ()),
            "reparse": list(getattr(c, "reparse", ()) or ()),
        }
        for c in RULE_CHANGES
    ]


async def _child(job: Mapping[str, Any]) -> Any:
    op = job["op"]
    if op == "rules":
        return _rules()

    from amane.app import recompute_worker
    from amane.db.engine import BUSY_TIMEOUT_MS
    from amane.lineage import runtime as lineage_runtime
    from amane.lineage.store import LineageStore

    handlers: dict[Any, Any] = {}
    build = recompute_worker.build_handlers

    def keep_handlers(*args: Any, **kwargs: Any) -> Any:
        handlers.update(build(*args, **kwargs))
        return handlers

    def writable_engine(db_path: Path) -> Any:  # 只会指到副本 (父进程核对过)
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)

        @event.listens_for(engine.sync_engine, "connect")
        def _pragma(dbapi_conn: Any, record: Any) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return engine

    recompute_worker.build_handlers = keep_handlers  # ty: ignore[invalid-assignment]
    recompute_worker._read_only_engine = writable_engine  # ty: ignore[invalid-assignment]
    recompute_worker.LineageStore = lambda path, read_only=False: LineageStore(path)  # ty: ignore[invalid-assignment]
    upgrade_copy(Path(job["data_dir"]), Path(job["src"]))
    async with recompute_worker.worker_runtime(Path(job["data_dir"])) as runtime:
        lineage = lineage_runtime.get_store()
        assert lineage is not None
        if op == "pick":
            return await _pick(job, runtime, lineage)
        if op == "reparse":
            await runtime.handler._reparse(job["reparse"], job["ids"], runtime.sources, lineage, "preview")
            return None
        if op == "movies":
            return await _movies(job, runtime, lineage)
        if op == "series":
            return await _series(handlers)
        if op == "compilations":
            return await _compilations(handlers, runtime)
        if op == "placement":
            return await _placement(runtime)
        raise ValueError(f"unknown op: {op}")


async def _pick(job: Mapping[str, Any], runtime: Any, lineage: Any) -> dict[str, Any]:
    from amane.aggregate.edition_decision import EditionTolerance
    from amane.config import ConfigManager
    from amane.handlers.facet_rule_rerun import FacetRuleRerun
    from amane.handlers.rule_targets import movie_targets
    from amane.lineage.rule_changes import RULE_CHANGES
    from amane.lineage.rule_reruns import rerun_rule_ids

    repo, sources = runtime.repo, runtime.sources
    rules = job["rules"]
    changes = [c for c in RULE_CHANGES if c.id in rules and c.subject == "movie"]
    picked_by: dict[int, list[str]] = {}
    hot = ConfigManager.with_cold().hot
    tolerance = EditionTolerance.from_settings(hot.video_info)
    for change in changes:
        if change.affected_only:
            for i in await movie_targets([change.id], repo, lineage, sources, edition_tolerance=tolerance):
                picked_by.setdefault(i, []).append(change.id)
    live = sorted(await repo.live_metadata_ids())
    if job.get("numbers"):
        wanted = {n.upper() for n in job["numbers"]}
        numbers = await repo.get_metadata_numbers(live)
        ids = [i for i in live if numbers.get(i, "").upper() in wanted]
    elif job.get("all") or any(not c.affected_only for c in changes):
        ids = live
    else:
        ids = sorted(picked_by)

    # 联网补取: 走规则重跑自己挑片的那段, 只把建任务换成记下来
    refetch: list[dict[str, Any]] = []

    async def no_groups(*args: Any, **kwargs: Any) -> list[Any]:
        return []

    async def idle(*args: Any, **kwargs: Any) -> bool:
        return False

    async def capture(source: str, rule_ids: Any, tasks: Any, **kwargs: Any) -> int:
        refetch.extend(payload for _, payload in tasks)
        return 1

    repo.rerun_groups, repo.rerun_active, repo.create_rerun_group = no_groups, idle, capture
    rerun = FacetRuleRerun(repo, lambda: lineage, RULE_CHANGES, get_sources=lambda: sources, get_hot=lambda: hot)
    if not await rerun._queue_refetch([c.id for c in changes]):
        raise RuntimeError("补取挑片没跑成")
    done = await rerun_rule_ids(lineage)
    pending = [c.id for c in RULE_CHANGES if c.subject == "movie" and c.id not in done and c.id not in rules]
    return {
        "ids": ids,
        "picked_by": {str(k): v for k, v in picked_by.items()},
        "refetch": [{"number": p["number"], "sites": p["only_sites"]} for p in refetch],
        "pending_elsewhere": pending,
    }


async def _movies(job: Mapping[str, Any], runtime: Any, lineage: Any) -> dict[str, Any]:
    from amane.handlers.models import RecomputePayload
    from amane.lineage import append_only as ao
    from amane.lineage import image_drift
    from amane.lineage import recompute as store_api

    seen: dict[int, dict[str, Any]] = {}
    compare = store_api.compare

    def watch(stored: Any, outcome: Any, *args: Any, **kwargs: Any) -> Any:
        """结果行里没有的东西 (取值来源、重判保险、图片为什么算差异) 在比对这一步记下."""
        result = compare(stored, outcome, *args, **kwargs)
        candidate = outcome.metadata
        extra_covers = [*getattr(candidate, "edition_covers", ()), *getattr(candidate, "duga_covers", ())]
        images = {}
        for name in IMAGE_FIELD_NAMES:
            if name in result.changed:
                diff = result.detail.get(name) or {}
                current = str(diff["stored"]) if diff.get("stored") else None
                bare = current is not None and image_drift.is_bare_host(current)
                thumbs = name == "thumb_urls"
                recompare = thumbs and covers_uncompared(image_drift, current, candidate, kwargs.get("materialized"))
                listed = thumbs and current in [*(candidate.thumb_urls or []), *extra_covers]
                if name == "extrafanart_urls":  # (fork, Q326) 现用那组还在任何一个候选组里就不算「现值不在新候选里」
                    listed = any(current in group for group in (candidate.extrafanart_urls or {}).values())
                images[name] = image_kind(diff.get("candidate"), bare=bare, recompare=recompare, listed=listed)
        later: dict[str, Any] = {}
        if result.status == "needs_model":
            unblocked: dict[str, Any] = {**kwargs, "labels": ()}
            full = compare(stored, outcome, *args, **unblocked)
            skip = store_api.UNMASK_FIELDS if "adjudicate:unmask" in result.labels else ()
            later = unblocked_changes(result, full, skip)
        seen[stored.id] = {
            "after_model": later,
            "compared": True,
            "sources_before": {k: str(v) for k, v in (stored.field_sources or {}).items()},
            "sources_after": {k: str(v) for k, v in (outcome.field_sources or {}).items()},
            "rejudge_conflict": list(outcome.rejudge_conflict),
            "images": images,
        }
        return result

    store_api.compare = watch  # ty: ignore[invalid-assignment]
    ids = job["ids"]
    payload = RecomputePayload(
        scope="metadata_ids" if job["narrowed"] else "all",
        metadata_ids=ids if job["narrowed"] else [],
        adopt_differs=True,
        rule_change_ids=job["rules"],
        reparse_sites=job["reparse"],
        processes=1,
        reuse_cache=False,  # 沿用上次结果的片不会再比对, 等模型后才采用的差异就列不出来
    )
    outcome = await runtime.handler.handle(payload)
    if not outcome.success or outcome.result is None:
        raise RuntimeError(f"重算没跑成: {outcome.error}")
    result = outcome.result
    adopted = {int(f.key.split(":", 1)[1]) for f in outcome.followups if f.key and f.key.startswith("adopt:")}
    held = set(result.auto_held)
    conn = await lineage.connection()
    films: dict[str, dict[str, Any]] = {}
    for row in await ao.current_rows(conn, store_api.RESULTS, {"run_id": result.run_id}):
        metadata_id = int(row["metadata_id"])
        unpacked = store_api.unpack_detail(row.get("detail"))
        films[str(metadata_id)] = {
            "number": row["number"],
            "variant": row["variant"],
            "status": row["status"],
            "labels": json.loads(row.get("needs_model") or "[]"),
            "error": row.get("error"),
            "changed": json.loads(row.get("changed_fields") or "[]"),
            "detail": unpacked.get("fields", {}),
            "extra": {k: v for k, v in unpacked.items() if k not in ("fields", "sites")},
            "adopted": metadata_id in adopted,
            "held": metadata_id in held,
            **seen.get(metadata_id, {}),
        }
    return films


async def _series(handlers: Mapping[Any, Any]) -> dict[str, Any]:
    from amane.db.models import TaskType
    from amane.handlers.models import SeriesRefreshPayload

    outcome = await handlers[TaskType.SERIES_REFRESH].handle(SeriesRefreshPayload(reclassify=True, use_llm=False))
    if not outcome.success or outcome.result is None:
        raise RuntimeError(f"系列清单重新分类没跑成: {outcome.error}")
    return outcome.result.model_dump(mode="json")


async def _compilations(handlers: Mapping[Any, Any], runtime: Any) -> dict[str, Any]:
    """离线重算一次合集; 另给出声纹计划要读哪些片."""
    from amane.compilation.numbers import number_key
    from amane.compilation.service import load_library
    from amane.compilation.sound.plan import candidates_for
    from amane.db.models import TaskType
    from amane.handlers.models import CompilationSyncPayload

    outcome = await handlers[TaskType.COMPILATION_SYNC].handle(CompilationSyncPayload(online=False))
    if not outcome.success or outcome.result is None:
        raise RuntimeError(f"合集识别没跑成: {outcome.error}")
    repo = runtime.repo
    films = (await load_library(repo)).films
    args: list[Any] = [films, await repo.all_movie_compilations(), await repo.all_compilation_links()]
    twins: list[tuple[int, int]] = []
    if "twins" in inspect.signature(candidates_for).parameters:
        by_key = {number_key(film.number): film.id for film in films}
        reissues = (await repo.series_work_facts()).reissues
        pairs = [(by_key.get(number_key(later)), by_key.get(number_key(earlier))) for later, earlier in reissues]
        twins = [(later, earlier) for later, earlier in pairs if later is not None and earlier is not None]
        planned = candidates_for(*args, twins=twins)
    else:
        planned = candidates_for(*args)
    wanted = {number_key(film.number) for entry in planned if entry.to_take for film in (entry.film, *entry.to_take)}
    return {"skipped": outcome.result.skipped, "planned": sorted(wanted), "twins": len(twins)}


def _keep_placement_in_memory() -> None:
    """整理去向只算不做: 还不是媒体库的文件夹只在内存里当一个库 (id 取负数), 不建目录, 也不要求它存在."""
    from amane.compilation import placement
    from amane.db.repos import libraries
    from amane.db.repository import Repository
    from amane.utils.path import path_key

    made: dict[str, Any] = {}

    async def library_at(repo: Any, base: Any, *, name: str, path: str, layout: Any) -> Any:
        key = path_key(path)
        for library in await repo.list_libraries():
            if path_key(library.path) == key:
                return library
        if key not in made:
            made[key] = libraries._target_library_for(base, name=name, path=path, layout=layout)
            made[key].id = -len(made)
        return made[key]

    async def present(path: Any) -> bool:
        return True

    async def make_nothing(paths: Any) -> None:
        return None

    Repository.library_at = library_at  # ty: ignore[invalid-assignment]
    placement.path_is_dir = present  # ty: ignore[invalid-assignment]
    libraries._make_target_dirs = make_nothing  # ty: ignore[invalid-assignment]


async def _placement(runtime: Any) -> dict[str, Any]:
    """每个「移动」库的每个文件, 下次整理会放到哪个库 (同 ``OrganizeHandler`` 挑去向的次序)."""
    from amane.compilation import placement
    from amane.config import ConfigManager
    from amane.enums import MoveMode
    from amane.organize.misfit import is_misfit

    _keep_placement_in_memory()
    repo = runtime.repo
    config = ConfigManager.with_cold().hot.compilation
    accepts_file = "media_file_id" in inspect.signature(placement.ApartLibraries.library_for).parameters
    files: dict[str, dict[str, str]] = {}
    errors: list[str] = []
    for library in await repo.list_libraries():
        if library.move_mode is not MoveMode.MOVE:
            continue
        apart = await placement.apart_libraries(repo, config, library, None)
        if isinstance(apart, str):
            errors.append(f"{library.name}: {apart}")
            continue
        organize, misfit = [
            await repo.get_library(target_id) if target_id is not None else None
            for target_id in (library.organize_target_id, library.misfit_target_id)
        ]
        media = await repo.list_media_files(library_id=library.id, limit=None)
        ids = [item.metadata_id for item in media if item.metadata_id is not None]
        films = {film.id: film for film in await repo.get_metadata_by_ids(ids)}
        for item in media:
            if (film := films.get(item.metadata_id)) is None:
                continue
            active = await repo.series_active(film.series)
            extra = {"media_file_id": item.id} if accepts_file else {}
            aside = await apart.library_for(repo, film, series_active=active, **extra)
            misplaced = (
                misfit is not None and aside is None and is_misfit(library.series_kind, film.series, active=active)
            )
            dest = aside or (misfit if misplaced else organize) or library
            files[str(item.id)] = {"number": film.number, "library": library.name, "dest": dest.path}
    discard: dict[str, Any] = {}
    overview_of = getattr(placement, "discard_overview", None)  # 基线代码没有
    if overview_of is not None and (overview := await overview_of(repo, config)) is not None:
        discard = discard_counts(overview)
    return {"files": files, "errors": errors, "discard": discard}


def discard_counts(overview: Any) -> dict[str, Any]:
    """待弃置概览的部数; 有问题时记下原因, 免得和「没有要移的片」分不清."""
    counts: dict[str, Any] = {
        "entering": len(overview.entering),
        "leaving": len(overview.leaving),
        "leaving_without_home": sum(move.home is None for move in overview.leaving),
    }
    if problem := getattr(overview, "problem", None):  # 基线代码可能没有
        counts["problem"] = str(problem)
        counts["problem_libraries"] = list(overview.problem_libraries)
    return counts


def child_main(job_path: Path) -> int:
    job = json.loads(job_path.read_text(encoding="utf-8"))
    try:
        _prepare_child(job)
        result = asyncio.run(_child(job))
    except Exception as exc:
        # 只打调用位置与异常类型: 设置校验的异常文字里会带设置值
        frames = "".join(traceback.format_tb(exc.__traceback__))
        detail = str(exc) if isinstance(exc, (RuntimeError, sqlite3.Error)) else ""
        print(f"{frames}{type(exc).__name__}: {detail}", file=sys.stderr)  # noqa: T201
        return 1
    Path(job["out"]).write_text(json.dumps(result, ensure_ascii=False, default=str), encoding="utf-8")
    return 0


# --- 父进程 ---


@dataclass
class Call:
    """一次子进程调用; ``label`` 是进度里区分分片的记号 (如 ``2/4``)."""

    side: str
    src: Path
    data_dir: Path
    op: str
    args: dict[str, Any] = dataclass_field(default_factory=dict)
    label: str = ""


@dataclass
class Running:
    stem: str
    title: str
    out: Path
    began: datetime
    process: subprocess.Popen[bytes]

    def wait(self) -> int:
        code = self.process.wait()
        seconds = (datetime.now().astimezone() - self.began).total_seconds()
        outcome = "done" if code == 0 else f"failed (exit {code})"
        print(f"{self.title} {outcome} in {seconds:.0f}s", flush=True)  # noqa: T201
        return code


class Runner:
    def __init__(self, run_dir: Path, config: Path, source: Path | None = None) -> None:
        self.compilation_settings: dict[str, Any] | None = None
        """只对合集识别与整理去向两步在内存里盖上去."""
        self.run_dir = run_dir
        self.config = config
        self.source = source
        """在用数据目录; 子进程只读地用它的图片缓存."""
        self._count = 0

    def __call__(self, side: str, src: Path, data_dir: Path, op: str, **args: Any) -> Any:
        return self.together([Call(side, src, data_dir, op, args)])[0]

    def together(self, calls: Sequence[Call]) -> list[Any]:
        """同时起这几个子进程, 全部等完, 按 ``calls`` 的顺序返回结果; 任一失败整体报错退出."""
        running: list[Running] = []
        try:
            running.extend(self._spawn(call, parallel=len(calls) > 1) for call in calls)
            with ThreadPoolExecutor(max_workers=max(1, len(running))) as waiters:
                codes = list(waiters.map(Running.wait, running))
        finally:
            for item in running:  # 中途出错或被打断: 只结束自己起的子进程
                if item.process.poll() is None:
                    item.process.kill()
        if failed := [f"{item.stem} (退出码 {code})" for item, code in zip(running, codes, strict=True) if code]:
            raise SystemExit(f"子进程失败: {', '.join(failed)}")
        return [json.loads(item.out.read_text(encoding="utf-8")) for item in running]

    def _spawn(self, call: Call, *, parallel: bool) -> Running:
        self._count += 1
        stem = f"{self._count:02d}-{call.side}-{call.op}"
        if call.label:
            stem += f"-{call.label.replace('/', 'of')}"
        out = self.run_dir / f"{stem}.out.json"
        job = self.run_dir / f"{stem}.job.json"
        body = {
            "op": call.op,
            "src": str(call.src),
            "data_dir": str(call.data_dir),
            "config": str(self.config),
            "out": str(out),
            "source_data": str(self.source) if self.source else None,
        }
        if call.op in ("compilations", "placement") and self.compilation_settings:
            body["compilation_settings"] = self.compilation_settings
        job.write_text(json.dumps(body | call.args, ensure_ascii=False), encoding="utf-8")
        env = os.environ | {
            "PYTHONPATH": str(call.src),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "AMANE_DATA_DIR": str(call.data_dir),
            # 同时在跑的几个进程各写各的日志目录: 日志轮转时不抢同一个文件
            "AMANE_LOG_DIR": str(self.run_dir / "logs" / stem if parallel else self.run_dir / "logs"),
        }
        title = f"[{call.side}{f' {call.label}' if call.label else ''}] {call.op}"
        print(f"{title} ...", flush=True)  # noqa: T201
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--child", str(job)],
            cwd=self.run_dir,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return Running(stem, title, out, datetime.now().astimezone(), process)


def run_movies(
    child: Runner,
    srcs: Mapping[str, Path],
    data: Path,
    ids: Sequence[int],
    *,
    rules: Sequence[str],
    reparse: Sequence[str],
    narrowed: bool,
    shards: int,
) -> dict[str, dict[str, Any]]:
    """两侧同时重算: 每侧分 ``shards`` 片, 每片用自己的一份库副本 (本分支第一片就用 ``data``)."""
    parts = split_ids(ids, shards)
    if not parts:
        return {"base": {}, "pr": {}}
    total = len(parts)
    dirs = {side: [child.run_dir / f"movies-{side}-{n}" for n in range(1, total + 1)] for side in ("base", "pr")}
    dirs["pr"][0] = data
    # 调用方没有先拷好时, 动手之前拷基线的第一份, 保证内容同挑片时
    if not dirs["base"][0].exists():
        copy_data(data, dirs["base"][0], raw_pages=bool(reparse))
    if reparse and total > 1:
        # 整批先重新解析再分片: 同步进主库的内容 (raw、女优编号) 会被别的片算到, 每份副本都要有全量的.
        # 之后 movies 里的重新解析会跳过同一代码版本查过的快照.
        args = {"reparse": list(reparse), "ids": list(ids)}
        child.together([Call(side, srcs[side], dirs[side][0], "reparse", args) for side in ("base", "pr")])
    for side in ("base", "pr"):
        for target in dirs[side][1:]:
            copy_data(dirs[side][0], target, raw_pages=bool(reparse))
    calls = [
        Call(
            side,
            srcs[side],
            dirs[side][n],
            "movies",
            # 分了片就只能按 id 给范围: 整库 (``scope=all``) 不看给的 id
            {"rules": list(rules), "reparse": list(reparse), "ids": part, "narrowed": narrowed or total > 1},
            f"{n + 1}/{total}" if total > 1 else "",
        )
        for side in ("base", "pr")
        for n, part in enumerate(parts)
    ]
    outputs = child.together(calls)
    return {"base": merge_films(outputs[:total]), "pr": merge_films(outputs[total:])}


def git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args], capture_output=True, check=True, encoding="utf-8"
    ).stdout.strip()


def export_source(ref: str, target: Path) -> Path:
    """基线代码: 把 ``ref`` 的 ``src`` 导出到 ``target``, 不建 worktree."""
    target.mkdir(parents=True)
    archive = target / "src.tar"
    git("archive", "--format=tar", "-o", str(archive), ref, "src")
    with tarfile.open(archive) as tar:
        tar.extractall(target, filter="data")
    archive.unlink()
    return target / "src"


def migrations(src: Path) -> set[str]:
    return {p.name for p in (src / "amane" / "db" / "migrations" / "versions").glob("*.py")}


def summarize(report: Mapping[str, Any]) -> str:
    rows = report["rows"]
    lines = [
        f"分支 {report['branch']} 对基线 {report['base']} 的合入前预演",
        f"新登记: {', '.join(report['new_rules']) or '无'}",
        f"重算影片 {report['films']} 部; 清单 {len(rows)} 行 (自动采用时会改的已有内容)",
    ]
    for category in (ONLY_PR, BOTH_SAME, BOTH_DIFFER, AFTER_MODEL):
        part = [r for r in rows if r["category"] == category]
        by_field = Counter(r["field"] for r in part)
        lines.append(f"  {CATEGORY_TEXT[category]}: {len(part)} 行 {dict(by_field.most_common())}")
    lines.append(f"  {CATEGORY_TEXT[ONLY_BASE]} (不进清单): {len(report['only_base'])} 行")
    if stats := report.get("compilation_stats"):
        rows_c, rows_p = report["compilations"], report["placement"]
        lines.append(f"合集识别变化 {len(rows_c)} 行, 整理去向变化 {len(rows_p)} 个文件")
        lines.append(f"  本分支各种标记与配信短片的部数: {stats['marks']}")
        lines.append(f"  重发对 {stats['twins']} 对, 要多取声纹 {stats['extra_sound']} 部")
        if stats["discard"]:
            lines.append(f"  待弃置 (进 / 移回 / 移回但找不到原来的库): {stats['discard']}")
            if problem := stats["discard"].get("problem"):
                lines.append(f"  注意: 待弃置概览有问题 ({problem}), 上面的部数不能当「没有要移的片」看")
    if catalogs := series_by_catalog(rows):
        lines.append(f"系列清单变化: {len(catalogs)} 个系列, {sum(catalogs.values())} 部")
        lines += [f"  清单 {catalog}: {count} 部" for catalog, count in catalogs.items()]
    for side, label in (("pr", "本分支"), ("base", "基线")):
        statuses = report["status"].get(side, {})
        lines.append(f"{label}重算状态: {statuses}")
    if images := report["images"]:
        films = len({r["target"] for r in images})
        kinds = dict(Counter(r["kind"] for r in images))
        lines.append(f"采用后联网重做图片 {films} 部, 结果要联网才知道: {kinds}")
    for label, key in (("扣下不自动采用 (留在离线重算里)", "held"), ("重判保险退回旧身份标记", "rejudge_conflict")):
        if items := report[key]:
            lines.append(f"{label}: {len(items)} 部")
            lines += [f"  {i['target']}: {i['status']} {i['why']}" for i in items]
    for site, numbers in sorted(report["refetch"].items()):
        lines.append(
            f"将向 {site} 补取 {len(numbers)} 部: {', '.join(numbers[:40])}" + (" ..." if len(numbers) > 40 else "")
        )
    if series := report["series"]:
        lines.append(f"系列清单只改了判定来源 / 理由 / 规则版本的作品 (不进清单): {series}")
    if report["failed"]:
        lines.append(f"重算失败: {report['failed']}")
    lines += [f"注意: {note}" for note in report["notes"]]
    return "\n".join(lines) + "\n"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="合入前预演规则重跑, 生成 data-change 清单")
    parser.add_argument("--data-dir", type=Path, required=True, help="在用数据目录 (只读)")
    parser.add_argument("--work-dir", type=Path, required=True, help="副本与结果放哪 (每次新建一个时间子目录)")
    parser.add_argument("--base", default="origin/main", help="基线提交")
    parser.add_argument("--config", type=Path, help="设置文件 (只读), 缺省为数据目录里的那份")
    parser.add_argument("--rules", help="按这几条登记挑片 (逗号分隔); 缺省为本分支比基线新增的")
    parser.add_argument("--numbers", type=Path, help="只算清单文件里的番号 (每行一个)")
    parser.add_argument("--all", action="store_true", help="整库重算")
    parser.add_argument(
        "--shards",
        type=int,
        default=default_shards(),
        help="两侧各分几片同时重算 (缺省 %(default)s = 逻辑核数的五分之一, 1 到 4); "
        "共 2N 个子进程 (各约 1 GB 内存) 和 2N 份库副本 (各约 4.7 GB)",
    )
    parser.add_argument(
        "--compilations",
        action="store_true",
        help="另比合集识别与整理去向 (两边判定规则版本不同时自动打开)",
    )
    parser.add_argument(
        "--compilation-settings", type=Path, help="JSON 文件: 合集识别与整理去向两步按这些设置算 (只在内存里)"
    )
    return parser.parse_args(argv)


@dataclass
class _Plan:
    """这次预演要比什么: 两边的代码与新登记."""

    srcs: dict[str, Path]
    base_commit: str
    wanted: set[str]
    movie: list[dict[str, Any]]
    reparse: list[str]
    series: bool
    numbers: list[str] | None
    films_wanted: bool
    notes: list[str]
    compilations: bool = False


def _run_paths(args: argparse.Namespace) -> tuple[Path, Path, Path]:
    """(在用数据目录, 这次的副本目录, 设置文件)."""
    if args.shards < 1:
        raise SystemExit("--shards 至少为 1")
    source = args.data_dir.resolve()
    run_dir = args.work_dir.resolve() / datetime.now().astimezone().strftime("%m%d-%H%M%S")
    if run_dir.is_relative_to(source) or source.is_relative_to(run_dir) or run_dir.is_relative_to(REPO_ROOT):
        raise SystemExit("--work-dir 不能放在数据目录或源码仓库里")
    config = (args.config or source / "config.toml").resolve()
    if not config.is_file():
        raise SystemExit("找不到设置文件 (--config)")
    return source, run_dir, config


def _plan_run(args: argparse.Namespace, child: Runner, run_dir: Path) -> _Plan:
    base_commit = git("rev-parse", "--short", args.base)
    srcs = {"base": export_source(args.base, run_dir / "base-code"), "pr": REPO_ROOT / "src"}
    registry = {side: child(side, src, run_dir, "rules") for side, src in srcs.items()}
    known = {c["id"] for c in registry["base"]}
    if args.rules:
        wanted = set(args.rules.split(","))
        if unknown := wanted - {c["id"] for c in registry["pr"]}:
            raise SystemExit(f"没有这些登记: {', '.join(sorted(unknown))}")
    else:
        wanted = {c["id"] for c in registry["pr"]} - known
    new = [c for c in registry["pr"] if c["id"] in wanted]
    movie = [c for c in new if c["subject"] == "movie"]
    reparse = list(dict.fromkeys(site for c in movie for site in c["reparse"]))
    series = any("series_reclassify" in c["plans"] for c in new)
    notes: list[str] = []
    if skipped := [c["id"] for c in new if c["subject"] == "actor"]:
        notes.append(f"演员登记没有预演: {', '.join(skipped)}")
    if skipped := [f"{c['id']}:{p}" for c in new for p in c["plans"] if p != "series_reclassify"]:
        notes.append(f"这些分类重跑离线算不了, 没有预演: {', '.join(skipped)}")
    if migrations(srcs["pr"]) != migrations(srcs["base"]):
        notes.append("两边的数据库迁移不同: 各自的库副本只升到自己代码的版本, 迁移自己改的数据不单列在清单里")

    numbers = None
    if args.numbers:
        numbers = [line.strip() for line in args.numbers.read_text(encoding="utf-8").splitlines() if line.strip()]
    films_wanted = bool(movie or numbers or args.all)
    versions = [rules_version(srcs[side]) for side in ("base", "pr")]
    compilations = args.compilations or (None not in versions and versions[0] != versions[1])
    return _Plan(srcs, base_commit, wanted, movie, reparse, series, numbers, films_wanted, notes, compilations)


def _copy_library(source: Path, run_dir: Path, plan: _Plan) -> dict[str, Any]:
    """拷副本; 返回动手之前的系列分类."""
    srcs, series, reparse, films_wanted, notes = plan.srcs, plan.series, plan.reparse, plan.films_wanted, plan.notes
    data = run_dir / "data"
    print(f"副本目录 {run_dir}", flush=True)  # noqa: T201
    copy_data(source, data, raw_pages=bool(reparse))
    for side, label in (("base", "基线"), ("pr", "本分支")):
        if db_newer_than(data, srcs[side]):
            notes.append(f"在用库的迁移版本比{label}代码高: {label}的副本没有升级, 照旧在新库上跑")
    # 挑片子进程会把 data 升到本分支的版本: 基线的第一份要在那之前拷, 基线代码打不开版本更高的库
    if films_wanted:
        copy_data(data, run_dir / "movies-base-1", raw_pages=bool(reparse))
    series_before: dict[str, Any] = read_series(data) if series or plan.compilations else {}
    if plan.compilations:  # 基线那侧的合集识别、整理去向、系列分类都在这一份上跑
        copy_sound_pairs(source / SOUND_DB, data / SOUND_DB)
        copy_data(data, run_dir / "compilations-base")
        copy_sound_pairs(data / SOUND_DB, run_dir / "compilations-base" / SOUND_DB)
    elif series:  # 基线那侧的系列分类要一份动手之前的主库
        copy_data(data, run_dir / "series-base", only_main=True)
    return series_before


def _rerun_films(
    args: argparse.Namespace, child: Runner, data: Path, plan: _Plan
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """挑片并两边重算; 返回 (挑片结果, 各边各片的结果)."""
    srcs, movie, reparse, numbers, notes = plan.srcs, plan.movie, plan.reparse, plan.numbers, plan.notes
    movie_ids = [c["id"] for c in movie]
    results: dict[str, dict[str, Any]] = {"base": {}, "pr": {}}
    picked: dict[str, Any] = {"ids": [], "picked_by": {}, "refetch": [], "pending_elsewhere": []}
    if plan.films_wanted:
        picked = child("pr", srcs["pr"], data, "pick", rules=movie_ids, numbers=numbers, all=args.all or not movie_ids)
        if picked["pending_elsewhere"]:
            notes.append(f"在用库里还有别的没重跑的影片登记 (本次没算在内): {', '.join(picked['pending_elsewhere'])}")
        narrowed = not args.all and (bool(numbers) or all(c["affected_only"] for c in movie))
        print(f"picked films={len(picked['ids'])} narrowed={narrowed}", flush=True)  # noqa: T201
        results = run_movies(
            child,
            srcs,
            data,
            picked["ids"],
            rules=movie_ids,
            reparse=reparse,
            narrowed=narrowed,
            shards=args.shards,
        )
    return picked, results


def _rerun_series(
    child: Runner, plan: _Plan, run_dir: Path, before: dict[str, Any]
) -> tuple[list[Any], list[Any], int]:
    """两边重分系列; 返回 (进清单的行, 只有基线会改的行, 只改了记账列的条数)."""
    bookkeeping = 0
    sides: dict[str, dict[str, Any]] = {}
    base_dir = run_dir / ("compilations-base" if plan.compilations else "series-base")
    for side, data_dir in (("base", base_dir), ("pr", run_dir / "data")):
        if plan.series:  # 只开合集识别时, 清单的改动由它那一步带出来
            child(side, plan.srcs[side], data_dir, "series")
        sides[side], count = series_changes(before, read_series(data_dir))
        if side == "pr":
            bookkeeping = count
    rows, dropped = series_rows(sides["base"], sides["pr"])
    return rows, dropped, bookkeeping


def _rerun_compilations(
    child: Runner, plan: _Plan, run_dir: Path, source: Path
) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, Any]]:
    """两边重算合集再算整理去向; 返回 (合集识别的行, 整理去向的行, 计数)."""
    dirs = {"base": run_dir / "compilations-base", "pr": run_dir / "data"}
    judged = dict(
        zip(dirs, child.together([Call(s, plan.srcs[s], d, "compilations") for s, d in dirs.items()]), strict=True)
    )
    placed = dict(
        zip(dirs, child.together([Call(s, plan.srcs[s], d, "placement") for s, d in dirs.items()]), strict=True)
    )
    for side, label in (("base", "基线"), ("pr", "本分支")):
        if skipped := judged[side]["skipped"]:
            plan.notes.append(f"{label}的合集识别跳过: {skipped}")
        plan.notes.extend(f"{label}的整理去向没算: {error}" for error in placed[side]["errors"])
    after = read_compilations(dirs["pr"])
    rows = compilation_rows(read_compilations(dirs["base"]), after)
    moved = placement_rows(placed["base"]["files"], placed["pr"]["files"])
    extra = set(judged["pr"]["planned"]) - set(judged["base"]["planned"]) - sound_films(source)
    stats = {
        "marks": overlap_stats(after),
        "twins": judged["pr"]["twins"],
        "extra_sound": len(extra),
        "discard": placed["pr"]["discard"],
    }
    return rows, moved, stats


def _outcomes(
    films: Mapping[str, Any], refetch_items: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, list[str]]]:
    """(扣下的, 重判保险退回的, 失败的, 要联网补取的)."""
    held, conflicts, failed = [], [], []
    for film in films.values():
        target = film["number"] + (f" [{film['variant']}]" if film["variant"] else "")
        if film["held"]:
            held.append({"target": target, "status": film["status"], "why": ",".join(film["changed"])})
        if film.get("rejudge_conflict"):
            why = "; ".join(film["rejudge_conflict"])
            conflicts.append({"target": target, "status": film["status"], "why": why})
        if film["status"] == "failed":
            failed.append(f"{target}: {film['error']}")
    refetch: dict[str, list[str]] = {}
    for item in refetch_items:
        for site in item["sites"]:
            refetch.setdefault(site, []).append(item["number"])
    return held, conflicts, failed, refetch


def run(args: argparse.Namespace) -> Path:
    source, run_dir, config = _run_paths(args)
    stamp = config.stat().st_mtime_ns
    run_dir.mkdir(parents=True)
    child = Runner(run_dir, config, source)
    if args.compilation_settings:
        child.compilation_settings = json.loads(args.compilation_settings.read_text(encoding="utf-8"))
    plan = _plan_run(args, child, run_dir)
    series_before = _copy_library(source, run_dir, plan)
    picked, results = _rerun_films(args, child, run_dir / "data", plan)
    rows, images, only_base = film_rows(results["base"], results["pr"], picked["picked_by"])
    bookkeeping = 0
    judged: list[dict[str, str]] = []
    moved: list[dict[str, str]] = []
    stats: dict[str, Any] = {}
    if plan.compilations:
        judged, moved, stats = _rerun_compilations(child, plan, run_dir, source)
    if plan.series or plan.compilations:
        more, dropped, bookkeeping = _rerun_series(child, plan, run_dir, series_before)
        rows += more
        only_base += dropped
    held, conflicts, failed, refetch = _outcomes(results["pr"], picked["refetch"])
    base_commit, wanted, notes = plan.base_commit, plan.wanted, plan.notes
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    head = git("rev-parse", "--short", "HEAD") + ("+dirty" if git("status", "--porcelain", "src") else "")
    report = {
        "branch": branch,
        "how": (
            f"scripts/recompute_preview.py: {datetime.now().astimezone():%Y-%m-%d %H:%M} 用 sqlite backup 拷在用库到副本, "
            f"基线 {base_commit} 与本分支 {head} 各跑一遍离线重算 (adopt_differs, 不调模型), 只列本分支会自动采用的; "
            "reason 是脚本按重算明细拼的, 原值错在哪要人逐条核对"
        ),
        "rows": rows,
        "compilations": judged,
        "placement": moved,
        "compilation_stats": stats,
        "base": base_commit,
        "new_rules": sorted(wanted),
        "films": len(picked["ids"]),
        "status": {side: dict(Counter(f["status"] for f in found.values())) for side, found in results.items()},
        "images": images,
        "only_base": only_base,
        "held": held,
        "rejudge_conflict": conflicts,
        "refetch": refetch,
        "series": bookkeeping,
        "failed": failed,
        "notes": notes,
    }
    if config.stat().st_mtime_ns != stamp:
        report["notes"].append("预演期间在用的设置文件变过 (本脚本不写它)")
    out = run_dir / "data-change.json"
    body = json.dumps(report, ensure_ascii=False, indent=1).encode("utf-8")
    out.write_bytes(body)
    summary = summarize(report)
    (run_dir / "summary.txt").write_text(summary, encoding="utf-8")
    print(summary)  # noqa: T201
    total = len(rows) + len(judged) + len(moved)
    print(f"rows={total} sha256={hashlib.sha256(body).hexdigest()}\n{out}")  # noqa: T201
    print("用完要清掉的库副本: " + ", ".join(str(p) for p in _copies(run_dir)))  # noqa: T201
    return out


def _copies(run_dir: Path) -> Iterable[Path]:
    names = [
        run_dir / "data",
        run_dir / "series-base",
        run_dir / "compilations-base",
        *sorted(run_dir.glob("movies-*")),
    ]
    return [p for p in names if p.is_dir()]


def main(argv: Sequence[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["--child"]:
        return child_main(Path(argv[1]))
    run(parse_args(argv))
    return 0


if __name__ == "__main__":
    sys.exit(main())
