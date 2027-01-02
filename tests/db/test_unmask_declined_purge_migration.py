"""清掉还原记录里以前记下的没作答与 minor 标记 (当前行和历史行都算); 不相干的处一个字节不变."""

import json
from pathlib import Path
from typing import Any

from alembic import command
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_BEFORE = "c623b4d8a1f7"


def _span(status: str, **extra: Any) -> dict[str, Any]:
    return {"start": 0, "end": 1, "masked": "●", "context": "x", "status": status, "options": ["中", "校"]} | extra


_SCORED = {
    "scores": {"中": 0.0, "校": 0.0},
    "asked_context": "女子●生",
    "model": "m",
    "confidence": None,
}
_UNRELATED = _span(
    "applied", fill="校", method="llm", model_reason="是女子校生", scores={"校": 0.9}, reason="大模型裁决"
)
_MARKED = _span("review", model_unanswered=True, reason="来源之间写法不一", model_reason="", scores={})
_MINOR_REASON = _span("review", reason="词表里不止一个词能填; 涉及未成年的词「中学生」, 按设置留给人定")
_ONLY_MINOR_REASON = _span("review", reason="涉及未成年的词「JK」, 按设置留给人定")
_DECLINED = _span("review", model_reason="我不能协助", reason="词表里不止一个词能填", **_SCORED)
_DECLINED_KEPT = _span(
    "kept",
    method="llm",
    reason="大模型判定不是审查打码",
    model_reason="这里会是未成年人的性内容",
    scores={"中": 0.0, "校": 0.0, "保留原样": 1.0},
    asked_context="a",
    model="m",
    confidence=1.0,
)


def test_upgrade_clears_declined_answers_and_minor_marks(tmp_path: Path) -> None:
    config = alembic_config(tmp_path / "migrate.db")
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    command.upgrade(config, _BEFORE)
    engine = create_engine(url)
    rows = {
        1: ([_UNRELATED, _MARKED, _MINOR_REASON, _ONLY_MINOR_REASON], None, 3),
        2: ([_DECLINED, _DECLINED_KEPT], "2027-01-01 00:00:00", 1),
        3: ([_UNRELATED], None, 0),
    }
    with engine.begin() as conn:
        for row_id, (spans, superseded, pending) in rows.items():
            conn.execute(
                text(
                    "INSERT INTO unmask_records (id, metadata_id, field, original, original_hash, restored, spans,"
                    " pending, lexicon_version, code_version, created_at, superseded_at) VALUES (:id, :id, 'TITLE',"
                    " 'o', '', 'r', :spans, :pending, '', '', '2026-01-01 00:00:00', :superseded)"
                ),
                {"id": row_id, "spans": json.dumps(spans), "pending": pending, "superseded": superseded},
            )

    command.upgrade(config, "head")

    with engine.connect() as conn:
        after = {
            r.id: (r.spans, r.pending, r.restored)
            for r in conn.execute(text("SELECT id, spans, pending, restored FROM unmask_records"))
        }
    engine.dispose()
    marked = {k: v for k, v in _MARKED.items() if k != "model_unanswered"}
    first = [
        _UNRELATED,
        marked,
        _MINOR_REASON | {"reason": "词表里不止一个词能填"},
        _ONLY_MINOR_REASON | {"reason": ""},
    ]
    assert after[1] == (json.dumps(first), 3, "r")
    cleared = {"scores": {}, "model_reason": "", "asked_context": "", "model": "", "confidence": None}
    second = [
        _DECLINED | cleared,
        _DECLINED_KEPT | cleared | {"status": "review", "method": None, "reason": ""},
    ]
    assert after[2] == (json.dumps(second), 2, "r")
    assert after[3] == (json.dumps([_UNRELATED]), 0, "r")
