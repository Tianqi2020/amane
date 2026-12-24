"""(fork) 设置改动的前后值记进修改记录, 可改回改之前的那一版.

留的是遮蔽过的设置 (密钥是占位), 改回时密钥沿用现在的值; 改回走与保存设置同一条校验与重建路径.
"""

import json
from typing import Any

from ...config import HotSettings
from ...config.secrets import SECRET_PLACEHOLDER, redact_secrets, redact_urls_fallback
from ...db import Repository
from ...undo import HANDLERS, RestoreBlocked, read_archive, undo_dir

KIND = "config_change"
_TITLE_LIMIT = 200
_MISSING = object()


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


def changes(before: Any, after: Any, shown_before: Any, shown_after: Any, path: str = "") -> list[str]:
    """逐项的改动说明; 遮蔽后看不出差别的 (密钥) 只写「已改」."""
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):

        def part(value: Any, key: str) -> Any:
            return value.get(key, _MISSING) if isinstance(value, dict) else _MISSING

        return [
            line
            for key in {**before, **after}
            for line in changes(
                before.get(key, _MISSING),
                after.get(key, _MISSING),
                part(shown_before, key),
                part(shown_after, key),
                f"{path}.{key}" if path else key,
            )
        ]
    old, new = _short(shown_before), _short(shown_after)
    if old == new or SECRET_PLACEHOLDER in old + new:
        return [f"{path} 已改"]
    return [f"{path} {old} → {new}"]


def keep_secrets(old: Any, current: Any) -> Any:
    """改回用的旧值: 凡是带密钥占位或遮蔽标记的地方照现在的值交回去 (= 不改)."""
    if isinstance(old, dict) and isinstance(current, dict):
        return {key: keep_secrets(value, current[key]) if key in current else value for key, value in old.items()}
    if isinstance(old, list) and isinstance(current, list) and len(old) == len(current):
        return [keep_secrets(a, b) for a, b in zip(old, current, strict=True)]
    for value in (old, current):
        if isinstance(value, str) and (value == SECRET_PLACEHOLDER or "***" in value):
            return current
    return old


async def record_config_change(repo: Repository, before: dict[str, Any], after: dict[str, Any]) -> None:
    sections = [key for key in after if before.get(key) != after.get(key)]
    if not sections:
        return
    shown_before, shown_after = redacted(before), redacted(after)
    lines = changes(before, after, shown_before, shown_after)
    title = "改设置: " + "; ".join(lines)
    if len(title) > _TITLE_LIMIT:
        title = f"{title[:_TITLE_LIMIT]}… 共 {len(lines)} 项"
    await repo.record_kept(
        kind=KIND,
        title=title,
        action="update",
        batch=None,
        payload={"before": {key: shown_before[key] for key in sections}},
    )


async def previous_sections(repo: Repository, record_id: int) -> dict[str, Any] | None:
    """这条记录改之前的那些段; 不是设置记录、改回过了或留档不在返回 None."""
    async with repo._session() as session:
        found = await repo.get_undo_record(record_id)
        if found is None:
            return None
        record = found[0]
        if record.kind != KIND or record.restored_at is not None:
            return None
        try:
            body = read_archive(undo_dir(session), record.file)
        except FileNotFoundError:
            return None
    return body["payload"]["before"]
