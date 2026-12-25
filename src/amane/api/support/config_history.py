"""(fork) 设置改动的前后值记进修改记录, 可改回改之前的那一版.

留的是遮蔽过的设置 (密钥是占位), 改回时密钥沿用现在的值; 改回走与保存设置同一条校验与重建路径.
"""

import asyncio
import copy
import json
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakKeyDictionary

import structlog

from ... import failures
from ...config import HotSettings
from ...config.secrets import SECRET_PLACEHOLDER, redact_secrets, redact_urls_fallback
from ...db import Repository
from ...undo import HANDLERS, RestoreBlocked, read_archive, undo_dir

logger = structlog.get_logger(__name__)

KIND = "config_change"
_TITLE_LIMIT = 200
_MISSING = object()


_LOCKS: WeakKeyDictionary[object, asyncio.Lock] = WeakKeyDictionary()


def config_lock(config: object) -> asyncio.Lock:
    """同一份设置的「读现值再写回」排队: 保存、改回、暂停 / 放行."""
    return _LOCKS.setdefault(config, asyncio.Lock())


def keep_holds(patch: dict[str, Any], started: list[Any], now: list[Any]) -> None:
    """紧挨着写入之前调用: 保存途中别处加上的暂停类型不被这次的整段冲掉."""
    worker = patch.get("worker")
    if isinstance(worker, dict) and isinstance(held := worker.get("held_types"), list):
        worker["held_types"] = [*held, *[t for t in now if t not in started and t not in held]]


async def _refuse(*_args: Any) -> None:
    raise RestoreBlocked("设置的改回走「改回设置」接口")


HANDLERS[KIND] = _refuse


def redacted(dump: dict[str, Any]) -> dict[str, Any]:
    out = redact_urls_fallback(redact_secrets(HotSettings, dump))
    assert isinstance(out, dict)
    return out


def _short(value: Any) -> str:
    if value is _MISSING:
        return "无"
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= 40 else text[:40] + "…"


def changes(
    before: Any, after: Any, shown_before: Any, shown_after: Any, path: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """这次变了的每一项: 字典逐键往下分, 别的整个算一项. 留遮蔽过的值; 某一侧没有这个键时不写那一侧."""
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):

        def part(value: Any, key: str) -> Any:
            return value.get(key, _MISSING) if isinstance(value, dict) else _MISSING

        return [
            item
            for key in {**before, **after}
            for item in changes(
                before.get(key, _MISSING),
                after.get(key, _MISSING),
                part(shown_before, key),
                part(shown_after, key),
                (*path, key),
            )
        ]
    item: dict[str, Any] = {"path": list(path)}
    if shown_before is not _MISSING:
        item["before"] = shown_before
    if shown_after is not _MISSING:
        item["after"] = shown_after
    return [item]


def _secret(value: Any) -> bool:
    text = "" if value is _MISSING else json.dumps(value, ensure_ascii=False, default=str)
    return SECRET_PLACEHOLDER in text or "***" in text


def _line(item: dict[str, Any]) -> str:
    path = ".".join(item["path"])
    old, new = item.get("before", _MISSING), item.get("after", _MISSING)
    if _secret(old) or _secret(new):
        return f"{path} 已改"
    return f"{path} {_short(old)} → {_short(new)}"


@dataclass
class Revert:
    patch: dict[str, Any]
    """要交给保存设置的整段: 现在的值, 只换掉能改回的那几项."""
    reverted: int
    skipped: list[str]
    applied: list[tuple[list[str], Any]] = field(default_factory=list)


def unapplied(plan: Revert, current: dict[str, Any]) -> None:
    """保存之后核对每一项: 按键合并的设置删不掉新增的键, 没变回去的挪进 ``skipped``."""
    for path, old in plan.applied:
        value: Any = current
        for part in path:
            value = value.get(part, _MISSING) if isinstance(value, dict) else _MISSING
        if value != old:
            plan.reverted -= 1
            plan.skipped.append(f"{'.'.join(path)}: 改不回 (保存时按键合并, 删不掉新增的项), 请到设置里处理")


def plan_revert(items: list[dict[str, Any]], current: dict[str, Any]) -> Revert:
    """只改回这次变了的项. 现在的值已不是当时改成的值、或是密钥的跳过并列出; 「暂停整理」任何改回都不去掉."""
    wanted: dict[str, Any] = {}
    reverted, skipped = 0, []
    applied: list[tuple[list[str], Any]] = []
    for item in items:
        path = item["path"]
        name = ".".join(path)
        old, new = item.get("before", _MISSING), item.get("after", _MISSING)
        section = wanted.get(path[0], copy.deepcopy(current.get(path[0])))
        holder: dict[str, Any] | None = {path[0]: section}
        key = path[0]
        for part in path[1:]:
            inner = holder.get(key) if holder is not None else None
            holder, key = inner if isinstance(inner, dict) else None, part
        if holder is None:  # 上一层整段都不在了, 写回去也落不下来
            skipped.append(f"{name}: 之后又改过, 保持现在的")
            continue
        now = holder.get(key, _MISSING)
        if _secret(old) or _secret(new) or _secret(now):
            skipped.append(f"{name}: 密钥不留旧值, 保持现在的")
            continue
        if now == old:
            continue
        if now != new:
            skipped.append(f"{name}: 之后又改过, 保持现在的")
            continue
        if (
            path == ["worker", "held_types"]
            and isinstance(old, list)
            and isinstance(now, list)
            and "organize" in now
            and "organize" not in old
        ):
            old = [*old, "organize"]
            skipped.append(f"{name}: 整理仍保持暂停, 要放开请在设置里改")
            if old == now:
                continue
        if len(path) == 1:
            section = old
        elif old is _MISSING:
            holder.pop(key, None)
        else:
            holder[key] = old
        wanted[path[0]] = section
        reverted += 1
        applied.append((path, old))
    worker, now_worker = wanted.get("worker"), current.get("worker")
    if isinstance(worker, dict) and isinstance(now_worker, dict) and "organize" in now_worker.get("held_types", []):
        held = worker.get("held_types")  # 整段改回也一样: 整理的暂停不能去掉
        if not isinstance(held, list) or "organize" not in held:
            worker["held_types"] = [*(held if isinstance(held, list) else now_worker["held_types"]), "organize"]
            worker["held_types"] = list(dict.fromkeys(worker["held_types"]))
    return Revert(wanted, reverted, skipped, applied)


async def record_config_change(repo: Repository, before: dict[str, Any], after: dict[str, Any]) -> None:
    """记不下来只告警: 设置此时已经生效, 不能让请求报失败、后面的步骤也不跑."""
    try:
        items = changes(before, after, redacted(before), redacted(after))
        if not items:
            return
        title = "改设置: " + "; ".join(_line(item) for item in items)
        if len(title) > _TITLE_LIMIT:
            title = f"{title[:_TITLE_LIMIT]}… 共 {len(items)} 项"
        await repo.record_kept(kind=KIND, title=title, action="update", batch=None, payload={"changes": items})
    except Exception as exc:
        logger.warning("config change not recorded", error=str(exc))
        failures.note("config_history", "设置已保存, 但修改记录没写进去, 这次改动不能一键改回", exc, threshold=1)


async def recorded_changes(repo: Repository, record_id: int) -> list[dict[str, Any]] | None:
    """这条记录改过的项; 不是设置记录、改回过了或留档不在返回 None."""
    async with repo._session() as session:
        found = await repo.get_undo_record(record_id)
        if found is None:
            return None
        record = found[0]
        if record.kind != KIND or record.restored_at is not None:
            return None
        try:
            body = read_archive(undo_dir(session), record.file)
        except OSError:
            return None
    return body["payload"]["changes"]
