"""(fork) 备份清理的持久状态: 钉住的备份、主表历史最大行数、用户确认过的表.

``pins.json`` 读不懂或丢了时从清理记录里的钉住 / 确认事件重建; 连记录也读不了就报 ``lost``, 这一轮不删.
"""

from __future__ import annotations

import ast
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from .backup_judge import High, Pin, merge_pin

_SQL_REMOVAL = re.compile(
    r"(?:DROP TABLE(?: IF EXISTS)?|ALTER TABLE)\s+[\"'`]?(\w+)[\"'`]?(\s+RENAME TO)?", re.IGNORECASE
)


@dataclass
class State:
    pins: dict[str, Pin] = field(default_factory=dict)
    highs: dict[str, dict[str, High]] = field(default_factory=dict)
    """``{库名: {表: 历史最大}}``."""
    reported: list[str] = field(default_factory=list)
    """已经记过「损坏」事件的备份."""
    lost: bool = False
    """状态丢了且推不回来; 用户确认前不清."""
    unreadable: bool = False
    """``pins.json`` 这一刻读不了: 不覆盖它."""


def _time(value: Any) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def pin_data(pin: Pin) -> dict[str, Any]:
    data: dict[str, Any] = {"at": pin.at.isoformat(), "tables": {k: list(v) for k, v in pin.tables.items()}}
    if pin.items:
        data["items"] = list(pin.items)
    if pin.quiet:
        data["quiet"] = True
    return data


def state_data(state: State) -> dict[str, Any]:
    return {
        "pins": {rel: pin_data(pin) for rel, pin in state.pins.items()},
        "highs": {
            db: {t: {"count": h.count, "name": h.name, "when": h.when.isoformat()} for t, h in tables.items()}
            for db, tables in state.highs.items()
        },
        "reported": state.reported,
    } | ({"lost": True} if state.lost else {})


def _parse_pin(raw: Any) -> Pin:
    tables = {str(k): (int(v[0]), int(v[1])) for k, v in raw["tables"].items()}
    return Pin(_time(raw["at"]), tables, tuple(map(str, raw.get("items", ()))), bool(raw.get("quiet", False)))


def _parse(data: Any) -> State:
    """结构不对抛异常."""
    return State(
        pins={str(rel): _parse_pin(raw) for rel, raw in data["pins"].items()},
        highs={
            str(db): {str(t): High(int(h["count"]), str(h["name"]), _time(h["when"])) for t, h in tables.items()}
            for db, tables in data["highs"].items()
        },
        reported=[str(name) for name in data["reported"]],
        lost=bool(data.get("lost", False)),
    )


def _from_log(lines: list[str]) -> tuple[dict[str, Pin], bool]:
    """按清理记录重放钉住与确认; 返回 ``(钉子, 记录里有没有过钉住)``."""
    pins: dict[str, Pin] = {}
    any_pin = False
    for line in lines:
        try:
            raw = json.loads(line)
            event = raw.get("event")
            if event == "pinned":
                any_pin = True
                name = str(raw["file"])
                pins[name] = merge_pin(pins.get(name), _parse_pin(raw))
            elif event == "confirmed":
                name = str(raw["file"])
                if name in pins:
                    tables = {t: v for t, v in pins[name].tables.items() if t not in raw["tables"]}
                    pins[name] = replace(pins[name], tables=tables)
        except ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError:
            continue
    return {name: pin for name, pin in pins.items() if pin.tables}, any_pin


def load_state(path: Path, log: Path, witness: Path) -> State:
    """``pins.json`` 与清理记录里的钉住 / 确认事件取并集; 推不回来记 ``lost``, 一直到用户确认.

    ``witness``: 清理过一次才有的文件; 它在而 ``pins.json`` 和记录都没了, 也算丢了.
    """
    saved: State | None = None
    exists = os.path.lexists(path)
    unreadable = False
    if exists:
        try:
            saved = _parse(json.loads(path.read_text(encoding="utf-8")))
        except OSError:
            unreadable = True
        except ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError, RecursionError:
            pass
    pins: dict[str, Pin] = {}
    any_pin = log_bad = log_missing = False
    try:
        pins, any_pin = _from_log(log.read_text(encoding="utf-8", errors="replace").splitlines())
    except FileNotFoundError:
        log_missing = True
    except OSError:
        log_bad = True
    if saved is not None:
        for rel, pin in pins.items():
            saved.pins[rel] = merge_pin(pin, saved.pins[rel]) if rel in saved.pins else pin
        return saved
    lost = log_bad or not any_pin if exists else log_bad or (log_missing and os.path.lexists(witness))
    return State(pins=pins, lost=lost, unreadable=unreadable)


def load_ignores(path: Path) -> dict[str, dict[str, set[str]]]:
    """``confirmed.json``: ``{库名: {表: 不再拿来比的备份}}``; 读不懂的部分当没有 (结果是重新钉住)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            str(db): {str(t): {str(n) for n in names} for t, names in tables.items()} for db, tables in data.items()
        }
    except OSError, ValueError, TypeError, AttributeError, RecursionError:
        return {}


def ignores_data(ignores: Mapping[str, Mapping[str, set[str]]]) -> dict[str, Any]:
    return {db: {t: sorted(names) for t, names in tables.items()} for db, tables in ignores.items()}


@lru_cache(maxsize=1)
def declared_removals(versions: Path) -> frozenset[str]:
    """迁移脚本 ``upgrade`` 里写明删掉或改名的表."""
    removed: set[str] = set()
    for script in versions.glob("*.py"):
        try:
            tree = ast.parse(script.read_text(encoding="utf-8"))
        except OSError, ValueError, SyntaxError:
            continue
        for function in tree.body:
            if not isinstance(function, ast.FunctionDef) or function.name != "upgrade":
                continue
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("drop_table", "rename_table")
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                ):
                    removed.add(str(node.args[0].value))
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    removed.update(
                        m[1] for m in _SQL_REMOVAL.finditer(node.value) if m[2] or m[0].upper().startswith("DROP")
                    )
    return frozenset(removed)
