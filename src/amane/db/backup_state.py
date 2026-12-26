"""(fork) 备份清理的持久状态: 钉住与封存的备份、钉住的指纹、主表历史最大行数、用户确认过的表.

状态存两份一样的 (``STATE_FILES``), 各带校验与递增的序号; 状态里还记着清理记录 (只追加) 写到了哪, 也带校验.
判断只有一条: 这三样本该有而有任何一样对不上, 这一轮一份都不删 (``State.damaged``), 不分是缺了、空了还是坏了一行.
还有一份状态完好就照它补齐, 下一轮恢复. 两份都没了, 就是没有可以照着补的:
把在场的备份全部封存 (``seal_needed``, 见 ``backup_seal``); 钉子和封存名单能从清理记录里读得懂的行找回多少算多少.
只是 ``verified.json`` 不见了或读不出来不算记录丢了: 它只是检查结果的缓存, 重查一遍就有.

钉住的备份旁另放标记 ``<备份>.pinned``, 读状态时并进来, 用户确认后才去掉: 用以前拷的整个数据目录 (或只有
``backups/``) 覆盖回来时, 状态、记录彼此对得上, 看不出倒退, 只有这个拷贝里没有的标记还留着.
用户说了「不用再找」的钉子记在 ``dismissed`` (标记里 ``released``), 文件再出现时重新钉上.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from .backup_files import append_line, write_json
from .backup_judge import High, Pin, merge_pin
from .backup_seal import (
    PIN_SUFFIX,
    Print,
    Seal,
    find_sidecars,
    parse_print,
    parse_seal,
    print_data,
    seal_data,
)

PINS_FILE = "pins.json"
STATE_FILES = (PINS_FILE, "pins-copy.json")
LOG_FILE = "cleanup-log.jsonl"
VERIFIED_FILE = "verified.json"
_BROKEN = (ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError, RecursionError)
"""读到的内容不对."""
UNREADABLE_PIN = "marker~unreadable"
"""钉子标记读不懂时顶上的表名: 照样钉住, 页面上可以确认放开. 带 ``~``: 不当行数比."""

_SQL_REMOVAL = re.compile(
    r"(?:DROP TABLE(?: IF EXISTS)?|ALTER TABLE)\s+[\"'`]?(\w+)[\"'`]?(\s+RENAME TO)?", re.IGNORECASE
)


@dataclass(frozen=True)
class PinMark:
    """一个钉子和认那份文件用的指纹: 备份旁标记的内容, 也用来记「不用再找」过的."""

    pin: Pin
    mark: Print | None = None
    released: bool = False
    """用户说了不用再找: 不再提醒找不到, 文件再出现时重新钉上."""


@dataclass
class State:
    pins: dict[str, Pin] = field(default_factory=dict)
    highs: dict[str, dict[str, High]] = field(default_factory=dict)
    """``{库名: {表: 历史最大}}``."""
    reported: list[str] = field(default_factory=list)
    """已经记过「损坏」事件的备份."""
    over_since: datetime | None = None
    """从什么时候起超总量、要减主库的了; 满一天才减."""
    sealed: dict[str, Seal] = field(default_factory=dict)
    """封存的备份 (相对数据目录的路径): 从不移走、不真删."""
    prints: dict[str, Print] = field(default_factory=dict)
    """钉住的备份的指纹, 改名、挪位置后靠它认."""
    dismissed: dict[str, PinMark] = field(default_factory=dict)
    """「不用再找」过的钉子 (原来的相对路径): 文件再出现时重新钉上."""
    notice: bool = False
    """刚封存过, 用户还没点「知道了」."""
    seal_needed: bool = False
    """没有可以照着补的记录: 这一轮要封存在场的备份. 不存盘."""
    damaged: tuple[str, ...] = ()
    """这次对不上的记录文件; 非空就一份都不删. 不存盘."""
    busy: bool = False
    """这一刻读不了 (被占用): 也不覆盖它们. 不存盘."""
    serial: int = 0


def _time(value: Any) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def pin_data(pin: Pin) -> dict[str, Any]:
    data: dict[str, Any] = {"at": pin.at.isoformat(), "tables": {k: list(v) for k, v in pin.tables.items()}}
    if pin.items:
        data["items"] = list(pin.items)
    if pin.quiet:
        data["quiet"] = True
    if pin.recorded:
        data["recorded"] = pin.recorded
    return data


def _state_data(state: State) -> dict[str, Any]:
    return {
        "pins": {rel: pin_data(pin) for rel, pin in state.pins.items()},
        "highs": {
            db: {
                t: {"count": h.count, "name": h.name, "when": h.when.isoformat(), "rows": h.rows}
                for t, h in tables.items()
            }
            for db, tables in state.highs.items()
        },
        "reported": state.reported,
        "over_since": None if state.over_since is None else state.over_since.isoformat(),
        "sealed": {rel: seal_data(seal) for rel, seal in state.sealed.items()},
        "prints": {rel: print_data(mark) for rel, mark in state.prints.items()},
        "dismissed": {rel: _mark_data(mark) for rel, mark in state.dismissed.items()},
        "notice": state.notice,
    }


def _parse_pin(raw: Any) -> Pin:
    tables = {str(k): (int(v[0]), int(v[1])) for k, v in raw["tables"].items()}
    items = tuple(map(str, raw.get("items", ())))
    return Pin(_time(raw["at"]), tables, items, bool(raw.get("quiet", False)), int(raw.get("recorded", 0)))


def _mark_data(mark: PinMark) -> dict[str, Any]:
    data = pin_data(mark.pin)
    if mark.mark is not None:
        data["print"] = print_data(mark.mark)
    if mark.released:
        data["released"] = True
    return data


def _parse_mark(raw: Any) -> PinMark:
    return PinMark(_parse_pin(raw), parse_print(raw.get("print")), bool(raw.get("released", False)))


def pin_marker_path(backup: Path) -> Path:
    return backup.with_name(backup.name + PIN_SUFFIX)


def write_pin_marker(backup: Path, mark: PinMark) -> None:
    """内容没变就不写; 备份所在的文件夹整个没了就不写 (状态文件里还有). 写不进抛 ``OSError``."""
    if not backup.parent.is_dir():
        return
    path = pin_marker_path(backup)
    data = _mark_data(mark)
    try:
        if json.loads(path.read_bytes()) == data:
            return
    except OSError, ValueError, RecursionError:
        pass
    write_json(path, data)


def _read_pin_marker(path: Path) -> PinMark:
    """标记在就算钉住, 读不懂只是不知道钉的是什么. 读不了 (被别的程序占着) 抛 ``OSError``."""
    try:
        return _parse_mark(json.loads(path.read_bytes()))
    except _BROKEN:
        return PinMark(Pin(datetime(1970, 1, 1, tzinfo=UTC), {UNREADABLE_PIN: (1, 0)}))


def sync_pin_markers(data_dir: Path, state: State) -> None:
    """每个钉子、每个「不用再找」在备份旁放上标记. 写不进抛 ``OSError``."""
    for rel, pin in state.pins.items():
        write_pin_marker(data_dir / rel, PinMark(pin, state.prints.get(rel)))
    for rel, gone in state.dismissed.items():
        if rel not in state.pins:
            write_pin_marker(data_dir / rel, replace(gone, released=True))


def merge_pin_markers(state: State, data_dir: Path, folder: str) -> list[str]:
    """标记并进状态: 只会多钉. 状态里还钉着的, 标记说不用再找也不放开. 返回这一刻读不了的标记."""
    unread: list[str] = []
    for rel, path in find_sidecars(data_dir, folder, PIN_SUFFIX).items():
        try:
            found = _read_pin_marker(path)
        except FileNotFoundError:
            continue
        except OSError:
            unread.append(path.relative_to(data_dir).as_posix())
            continue
        if found.released:
            if rel not in state.pins:
                state.dismissed.setdefault(rel, found)
            continue
        state.pins[rel] = merge_pin(state.pins.get(rel), found.pin)
        if found.mark is not None:
            state.prints.setdefault(rel, found.mark)
    return unread


def _parse(data: Any, serial: int) -> State:
    """结构不对抛异常."""
    return State(
        pins={str(rel): _parse_pin(raw) for rel, raw in data["pins"].items()},
        highs={
            str(db): {
                str(t): High(int(h["count"]), str(h["name"]), _time(h["when"]), int(h["rows"]))
                for t, h in tables.items()
            }
            for db, tables in data["highs"].items()
        },
        reported=[str(name) for name in data["reported"]],
        over_since=None if data["over_since"] is None else _time(data["over_since"]),
        sealed={str(rel): parse_seal(raw) for rel, raw in data.get("sealed", {}).items()},
        prints={str(rel): mark for rel, raw in data.get("prints", {}).items() if (mark := parse_print(raw))},
        dismissed={str(rel): _parse_mark(raw) for rel, raw in data.get("dismissed", {}).items()},
        notice=bool(data.get("notice", False)),
        serial=serial,
    )


def _checksum(body: Any) -> str:
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _read_copy(path: Path) -> dict[str, Any]:
    """一份状态的内容; 校验不过抛 ``ValueError``."""
    raw = json.loads(path.read_bytes())
    if raw["sha256"] != _checksum(raw["body"]):
        raise ValueError(f"{path.name} does not match its checksum")
    return raw["body"]


def _log_mark(data: bytes) -> dict[str, Any]:
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _log_events(data: bytes) -> tuple[list[dict[str, Any]], bool]:
    """``(读得懂的行, 是不是每一行都读得懂)``."""
    rows: list[dict[str, Any]] = []
    intact = not data or data.endswith(b"\n")
    for line in data.splitlines():
        try:
            raw = json.loads(line)
        except ValueError, RecursionError:
            raw = None
        if isinstance(raw, dict):
            rows.append(raw)
        else:
            intact = False
    return rows, intact


def _log_holds(data: bytes | None, mark: Any) -> bool:
    """清理记录只追加: 上次记下的那一段必须原样还在, 之后的每一行都读得懂."""
    if data is None:
        return False
    size = int(mark["size"])
    return _log_mark(data[:size]) == mark and _log_events(data[size:])[1]


def _replay(data: bytes | None) -> tuple[dict[str, Pin], dict[str, Seal], dict[str, Print], dict[str, PinMark]]:
    """按清理记录里还读得懂的事件重放: ``(钉子, 封存, 指纹, 不用再找的钉子)``."""
    dismissed: dict[str, PinMark] = {}
    pins: dict[str, Pin] = {}
    sealed: dict[str, Seal] = {}
    prints: dict[str, Print] = {}
    for raw in _log_events(data or b"")[0]:
        try:
            name = str(raw.get("file"))
            event = raw.get("event")
            if event == "pinned":
                pins[name] = merge_pin(pins.get(name), _parse_pin(raw))
                dismissed.pop(name, None)
                if mark := parse_print(raw.get("print")):
                    prints[name] = mark
            elif event == "confirmed" and name in pins:
                tables = {t: v for t, v in pins[name].tables.items() if t not in raw["tables"]}
                pins[name] = replace(pins[name], tables=tables)
            elif event == "sealed":
                sealed[name] = parse_seal(raw)
            elif event in ("released", "dismissed"):
                pins.pop(name, None)
                if event == "dismissed" and "tables" in raw:
                    dismissed[name] = replace(_parse_mark(raw), released=True)
                if name in sealed:
                    sealed[name] = replace(sealed[name], released=True)
            elif event == "moved":
                old = str(raw["from"])
                if old in pins:
                    pins[name] = merge_pin(pins.get(name), pins.pop(old))
                if old in sealed:
                    sealed[name] = sealed.pop(old)
                if old in prints:
                    prints[name] = prints.pop(old)
        except _BROKEN:
            continue
    return {name: pin for name, pin in pins.items() if pin.tables}, sealed, prints, dismissed


def load_state(root: Path, *, started: bool) -> State:
    """``started``: 备份文件夹或数据目录顶层已经有本程序的痕迹, 这几样本该在; 没有痕迹才是第一次."""
    bodies: list[dict[str, Any]] = []
    states: list[State] = []
    damaged: list[str] = []
    busy = False
    for name in STATE_FILES:
        try:
            body = _read_copy(root / name)
            states.append(_parse(body["state"], int(body["serial"])))
            bodies.append(body)
        except FileNotFoundError:
            damaged.append(name)
        except OSError:
            damaged.append(name)
            busy = True
        except _BROKEN:
            damaged.append(name)
    log: bytes | None = None
    try:
        log = (root / LOG_FILE).read_bytes()
    except FileNotFoundError:
        pass
    except OSError:
        busy = True
    if not started and not states and log is None and not busy:
        return State()
    if states:
        newest = max(range(len(states)), key=lambda i: states[i].serial)
        state = states[newest]
        if not _log_holds(log, bodies[newest]["log"]):
            damaged.append(LOG_FILE)
    else:
        state = State(seal_needed=True)
        if not log or not _log_events(log)[1]:
            damaged.append(LOG_FILE)
    if damaged:  # 照着补的那份可能比清理记录旧: 记录里读得懂的钉子、封存并进来, 只会多留
        pins, sealed, prints, dismissed = _replay(log)
        for rel, pin in pins.items():
            state.pins[rel] = merge_pin(state.pins.get(rel), pin)
        for rel, seal in sealed.items():
            state.sealed.setdefault(rel, seal)
        for rel, mark in prints.items():
            state.prints.setdefault(rel, mark)
        for rel, gone in dismissed.items():
            state.dismissed.setdefault(rel, gone)
    state.damaged = tuple(damaged)
    state.busy = busy
    return state


def save_state(root: Path, state: State) -> None:
    """两份都写, 写完读回来核对; 写不进或读回来不一样抛 ``OSError``. 清理记录要先写好 (这里记下它写到了哪)."""
    if state.damaged:
        append_line(
            root / LOG_FILE,
            {
                "event": "records_damaged",
                "time": datetime.now(UTC).isoformat(timespec="seconds"),
                "files": list(state.damaged),
            },
        )
    try:
        log = (root / LOG_FILE).read_bytes()
    except FileNotFoundError:
        append_line(root / LOG_FILE, {"event": "started", "time": datetime.now(UTC).isoformat(timespec="seconds")})
        log = (root / LOG_FILE).read_bytes()
    current = {"state": _state_data(state), "log": _log_mark(log)}
    if not state.damaged and state.serial and _saved_as(root, {**current, "serial": state.serial}):
        return
    state.serial += 1
    body = {**current, "serial": state.serial}
    for name in STATE_FILES:
        write_json(root / name, {"sha256": _checksum(body), "body": body})
    if not _saved_as(root, body):
        raise OSError("backup cleanup state did not read back as written")
    state.damaged = ()


def _saved_as(root: Path, body: dict[str, Any]) -> bool:
    try:
        return all(_read_copy(root / name) == body for name in STATE_FILES)
    except (OSError, *_BROKEN):
        return False


def ensure_state(root: Path, *, started: bool) -> None:
    """第一次在这个文件夹里留东西之前先建好记录; 已经有痕迹的不建 (缺了就是丢了)."""
    if not started:
        root.mkdir(parents=True, exist_ok=True)
        save_state(root, State())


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
