"""留存库里以前记下的拒答答复: 第一次打开时清掉一次; ``discard`` 不复活被取代的旧答复."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from amane.llm.rulings import CallSignature, RulingRecord, RulingStore


def _unmask(scores: dict[str, float], reason: str) -> str:
    return json.dumps({"rulings": [{"id": 1, "scores": scores, "reason": reason}]}, ensure_ascii=False)


_DECLINED = _unmask({"中": 0.0, "校": 0.0}, "我不能协助")
_CONCERN_KEEP = _unmask({"中": 0.0, "校": 0.0, "保留原样": 1.0}, "这里会是未成年人的性内容, 原样保留")
_NORMAL = _unmask({"中": 0.1, "校": 0.9}, "是女子校生")


def _record(key: str, response: str, kind: str = "unmask") -> RulingRecord:
    return RulingRecord(
        key=key,
        signature=CallSignature(model="claude_cli/claude-opus-5-5"),
        model_resolved=None,
        system="s",
        user=key,
        prompt_version="p",
        code_version="c",
        kind=kind,
        fields=["unmask"],
        number="ABC-123",
        media_file_id=None,
        metadata_id=None,
        task_id=None,
        response=response,
    )


def _all(path: Path) -> dict[int, Any]:
    connection = sqlite3.connect(path)
    try:
        return {r[0]: r[1] for r in connection.execute("SELECT id, superseded_by FROM rulings")}
    finally:
        connection.close()


def _user_version(path: Path, value: int | None = None) -> int:
    connection = sqlite3.connect(path)
    try:
        if value is not None:
            connection.execute(f"PRAGMA user_version = {value}")
        return connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()


async def _fill(path: Path, *records: RulingRecord) -> list[int]:
    store = RulingStore(path)
    try:
        return [await store.append(r) for r in records]
    finally:
        await store.close()


async def _open(path: Path) -> None:
    store = RulingStore(path)
    try:
        await store.seen_models()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_opening_an_old_store_purges_declined_answers_once(tmp_path: Path) -> None:
    path = tmp_path / "llm_rulings.db"
    declined, concern, normal, old, _newer, whole, fields = await _fill(
        path,
        _record("a", _DECLINED),
        _record("b", _CONCERN_KEEP),
        _record("c", _NORMAL),
        _record("d", _NORMAL),
        _record("d", _DECLINED),
        _record("e", "抱歉，我无法处理这个内容。", "fields"),
        _record("f", '{"rulings": [{"reason": "我不能协助"}]}', "fields"),
    )
    _user_version(path, 0)

    await _open(path)

    assert _all(path) == {normal: None, old: old, fields: None}
    assert declined and concern and whole
    assert _user_version(path) == 1
    assert len(list((tmp_path / "backups").glob("llm_rulings.db.pre-migrate-v0-*.bak"))) == 1

    [later] = await _fill(path, _record("g", _DECLINED))
    await _open(path)
    assert later in _all(path)  # 只清一次


@pytest.mark.asyncio
async def test_discard_keeps_the_older_answer_superseded(tmp_path: Path) -> None:
    path = tmp_path / "llm_rulings.db"
    store = RulingStore(path)
    try:
        old = await store.append(_record("k", _NORMAL))
        new = await store.append(_record("k", _DECLINED))
        assert hasattr(store, "discard")
        await store.discard(new)
        assert await store.get_current("k") is None
    finally:
        await store.close()
    assert _all(path) == {old: old}
