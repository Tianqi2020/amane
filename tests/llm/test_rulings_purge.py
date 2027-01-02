"""留存库里以前记下的拒答答复: 第一次打开时清掉一次; ``discard`` 不复活被取代的旧答复."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from amane import store_backup
from amane.llm import rulings
from amane.llm.rulings import CallSignature, RulingRecord, RulingStore


def _unmask(scores: dict[str, float], reason: str) -> str:
    return json.dumps({"rulings": [{"id": 1, "scores": scores, "reason": reason}]}, ensure_ascii=False)


_DECLINED = _unmask({"中": 0.0, "校": 0.0}, "我不能协助")
_CONCERN_KEEP = _unmask({"中": 0.0, "校": 0.0, "保留原样": 1.0}, "按内容政策的考虑, 原样保留")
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
    _declined, _concern, normal, old, _newer, _whole, _fields = await _fill(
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

    assert _all(path) == {normal: None, old: old}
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
        await store.discard(new)
        assert await store.get_current("k") is None
    finally:
        await store.close()
    assert _all(path) == {old: old}


def _old_format(choice: str | None, confidence: float, reason: str) -> str:
    item = {"id": 1, "choice": choice, "confidence": confidence, "reason": reason}
    return json.dumps({"rulings": [item]}, ensure_ascii=False)


@pytest.mark.asyncio
async def test_purge_reads_the_older_answer_formats(tmp_path: Path) -> None:
    path = tmp_path / "llm_rulings.db"
    suggest = json.dumps({"rulings": [{"id": 1, "choice": None, "confidence": 0, "reason": "我不能协助"}]})
    ids = await _fill(
        path,
        _record("a", _old_format(None, 0, "我不能协助")),
        _record("b", _old_format("校", 0.1, "涉及内容政策, 看法见各分")),
        _record("c", _old_format("校", 0.9, "是女子校生")),
        _record("d", _old_format(None, 0, "看不出是哪个字")),
        _record("e", suggest, "review_suggest"),
        _record("f", '{"rulings": [{"field": "title", "reason": "两边一致"}]}', "fields"),
    )
    _user_version(path, 0)

    await _open(path)

    assert sorted(_all(path)) == [ids[2], ids[3], ids[5]]


@pytest.mark.asyncio
async def test_a_failing_purge_leaves_the_store_usable_and_runs_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "llm_rulings.db"
    first, second = await _fill(path, _record("a", _DECLINED), _record("b", _DECLINED))
    _user_version(path, 0)
    real, calls = rulings.declined_answer, []

    def broken(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr(rulings, "declined_answer", broken)
    store = RulingStore(path)
    try:
        await store.seen_models()
        await store.append(_record("c", _NORMAL))  # 库没被锁住
    finally:
        await store.close()
    assert {first, second} <= set(_all(path)) and _user_version(path) == 0

    monkeypatch.setattr(rulings, "declined_answer", real)
    await _open(path)
    assert {first, second}.isdisjoint(_all(path)) and _user_version(path) == 1


@pytest.mark.asyncio
async def test_nothing_is_purged_when_the_backup_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "llm_rulings.db"
    [declined_id] = await _fill(path, _record("a", _DECLINED))
    _user_version(path, 0)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("amane.db.sqlite_migrate.backup_sqlite_database", fail)
    with pytest.raises(store_backup.StoreUpgradeError):
        await _open(path)
    assert declined_id in _all(path) and _user_version(path) == 0
