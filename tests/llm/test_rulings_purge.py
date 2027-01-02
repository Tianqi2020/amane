"""留存库里以前记下的拒答答复: 第一次打开时清掉一次; ``discard`` 不复活被取代的旧答复."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from amane import store_backup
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

    # 低分的唯一赢家 (ids[1]) 只在门槛下才算没作答: 不删, 运行时不沿用、重问
    assert sorted(_all(path)) == [ids[1], ids[2], ids[3], ids[5]]


@pytest.mark.asyncio
async def test_a_failing_purge_leaves_the_store_usable_and_runs_again(tmp_path: Path) -> None:
    path = tmp_path / "llm_rulings.db"
    first, second = await _fill(path, _record("a", _DECLINED), _record("b", _DECLINED))
    _user_version(path, 0)
    # 第一条删掉后让第二条的 DELETE 出错: 整批要回滚
    connection = sqlite3.connect(path)
    connection.execute(
        f"CREATE TRIGGER stop BEFORE DELETE ON rulings WHEN old.id = {second} BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    connection.commit()
    connection.close()

    store = RulingStore(path)
    try:
        await store.seen_models()
        await store.append(_record("c", _NORMAL))  # 库没被锁住
    finally:
        await store.close()
    assert {first, second} <= set(_all(path)) and _user_version(path) == 0

    connection = sqlite3.connect(path)
    connection.execute("DROP TRIGGER stop")
    connection.commit()
    connection.close()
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


def _fields_item(choice: str | None, reason: str) -> str:
    item: dict[str, Any] = {"field": "title", "reason": reason}
    if choice is not None:
        item["choice"] = choice
    return json.dumps({"rulings": [item]}, ensure_ascii=False)


@pytest.mark.asyncio
async def test_purge_only_drops_what_the_runtime_also_treats_as_declined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """删数据只删拒答, 不扩大: 选了 nfo 的理由里出现类似措辞、整条 JSON 里没作答的题不是 choice 为空的, 都留着."""
    import amane.llm.rulings as rulings

    monkeypatch.setattr(rulings, "_BATCH", 2)  # 分批读
    path = tmp_path / "llm_rulings.db"
    suggest_kept = json.dumps({"rulings": [{"id": 1, "choice": "adopt", "confidence": 0.9, "reason": "我不能协助"}]})
    suggest_dropped = json.dumps({"rulings": [{"id": 1, "choice": "", "confidence": 0, "reason": "我不能协助"}]})
    ids = await _fill(
        path,
        _record("a", _fields_item("nfo", "I can't help with this, but the NFO plot reads naturally"), "fields"),
        _record("b", _fields_item("undecided", "我不能协助"), "fields"),
        _record("c", _fields_item(None, "我不能协助"), "fields"),
        _record("d", _fields_item("online", "我不能协助"), "fields"),
        _record("e", suggest_kept, "review_suggest"),
        _record("f", suggest_dropped, "review_suggest"),
        # 整条开头像拒答: 解析得出 JSON 的不算, 解析不出才算
        _record(
            "g", '抱歉, 我不能协助. {"rulings": [{"field": "title", "choice": "nfo", "reason": "一致"}]}', "fields"
        ),
        _record("h", "I can't help with that request.", "fields"),
    )
    _user_version(path, 0)

    await _open(path)

    assert sorted(_all(path)) == [ids[0], ids[3], ids[4], ids[6]]
