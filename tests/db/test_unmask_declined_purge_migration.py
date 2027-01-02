"""清掉还原记录里以前记下的没作答与留给人定标记 (当前行和历史行都算); 不相干的处一个字节不变."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, text

from amane.aggregate import unmask_llm
from amane.aggregate.unmask import FieldUnmask, UnmaskOptions, UnmaskSpan, unmask_text
from amane.aggregate.unmask_llm import UnmaskQuestion, UnmaskRuling, declined_for_sure, resolve_with_llm
from amane.enums import MetadataField
from tests.helpers import alembic_config

_BEFORE = "c623b4d8a1f7"
_REASK = "模型没作答, 重刮时再问"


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
_MARKED = _span("review", model_unanswered=True, reason="来源之间写法不一", model_reason="看不清", **_SCORED)
_APPLIED = _span(
    "applied",
    fill="校",
    method="llm",
    reason="大模型裁决: 我不能协助",
    model_reason="我不能协助",
    scores={"中": 0.0, "校": 0.0},
    asked_context="a",
    model="m",
    confidence=0.0,
)
# 更早的记录没有 model_reason 与分数, 只有 reason
_APPLIED_OLD = _span("applied", fill="校", method="llm", reason="大模型裁决: 我不能协助", confidence=0.9)
_APPLIED_OLD_LOW = _span("applied", fill="校", method="llm", reason="大模型裁决: 按内容政策的考虑", confidence=0.1)
_TAG = {"status": "review", "code": "x", "tag": "y", "reason": "我不能协助", "model_unanswered": True}
_LISTED_REASON = _span("review", reason="词表里不止一个词能填; 涉及某类的词「某词」, 按设置留给人定")
_ONLY_LISTED_REASON = _span("review", reason="涉及某类的词「别的词」, 按设置留给人定")
_DECLINED = _span("review", model_reason="我不能协助", reason="词表里不止一个词能填", **_SCORED)
_DECLINED_KEPT = _span(
    "kept",
    method="llm",
    reason="大模型判定不是审查打码",
    model_reason="按内容政策的考虑",
    scores={"中": 0.0, "校": 0.0, "保留原样": 1.0},
    asked_context="a",
    model="m",
    confidence=1.0,
)


def _migration() -> Any:
    script = ScriptDirectory.from_config(alembic_config(Path("unused.db"))).get_revision("d7a1f09b3c24")
    assert script is not None
    return script.module


def test_upgrade_clears_declined_answers_and_held_marks(tmp_path: Path) -> None:
    config = alembic_config(tmp_path / "migrate.db")
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    command.upgrade(config, _BEFORE)
    engine = create_engine(url)
    rows = {
        1: ([_UNRELATED, _MARKED, _LISTED_REASON, _ONLY_LISTED_REASON], None, 3),
        2: ([_DECLINED, _DECLINED_KEPT], "2027-01-01 00:00:00", 1),
        3: ([_UNRELATED], None, 0),
        4: ([_APPLIED, _APPLIED_OLD, _APPLIED_OLD_LOW], None, 0),
        5: ([_TAG], None, 1),
    }
    with engine.begin() as conn:
        for row_id, (spans, superseded, pending) in rows.items():
            conn.execute(
                text(
                    "INSERT INTO unmask_records (id, metadata_id, field, original, original_hash, restored, spans,"
                    " pending, lexicon_version, code_version, created_at, superseded_at) VALUES (:id, :id, :field,"
                    " 'o', '', 'r', :spans, :pending, '', '', '2026-01-01 00:00:00', :superseded)"
                ),
                {
                    "id": row_id,
                    "field": "TAGS" if row_id == 5 else "TITLE",
                    "spans": json.dumps(spans),
                    "pending": pending,
                    "superseded": superseded,
                },
            )

    command.upgrade(config, "head")

    with engine.connect() as conn:
        after = {
            r.id: (r.spans, r.pending, r.restored)
            for r in conn.execute(text("SELECT id, spans, pending, restored FROM unmask_records"))
        }
    engine.dispose()
    cleared = {"scores": {}, "model_reason": "", "asked_context": "", "model": "", "confidence": None}
    marked = {k: v for k, v in _MARKED.items() if k != "model_unanswered"} | cleared
    first = [
        _UNRELATED,
        marked,
        _LISTED_REASON | {"reason": "词表里不止一个词能填"},
        _ONLY_LISTED_REASON | {"reason": ""},
    ]
    assert after[1] == (json.dumps(first), 3, "r")
    second = [
        _DECLINED | cleared,
        _DECLINED_KEPT | cleared | {"status": "review", "method": None, "reason": _REASK},
    ]
    assert after[2] == (json.dumps(second), 2, "r")
    assert after[3] == (json.dumps([_UNRELATED]), 0, "r")
    wiped = {"scores": {}, "model_reason": "", "asked_context": "", "model": "", "reason": _REASK}
    fourth = json.loads(after[4][0])
    assert fourth[0] == _APPLIED | wiped
    assert fourth[1] == _APPLIED_OLD  # 唯一高分: 照旧算作答
    assert fourth[2] == _APPLIED_OLD_LOW  # 只在门槛下才算没作答 (低分的唯一赢家): 迁移不动, 运行时不沿用、重问
    # (tests/llm/test_unanswered_paths.py::test_a_value_filled_from_an_answer_below_the_bar_is_asked_again)
    assert after[5] == (json.dumps([_TAG]), 1, "r")


class _Asker:
    def __init__(self, fill: str) -> None:
        self.fill = fill
        self.asked: list[UnmaskQuestion] = []

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling]:
        self.asked += questions
        return {
            q.id: UnmaskRuling(id=q.id, scores={o: 0.9 if o == self.fill else 0.0 for o in q.options}, reason="看下文")
            for q in questions
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("was", ["applied", "kept"])
async def test_a_cleared_place_is_asked_again(was: str) -> None:
    restored, spans = unmask_text("女子●生と", {}, UnmaskOptions())
    fresh = FieldUnmask(field=MetadataField.TITLE, original="女子●生と", restored=restored, spans=spans)
    [span] = fresh.model_dump(mode="json")["spans"]
    answer = {"scores": {}, "model_reason": "我不能协助", "method": "llm", "confidence": 0.1}
    old = (
        answer | {"status": "applied", "fill": "校", "reason": "大模型裁决: 我不能协助"}
        if was == "applied"
        else answer | {"status": "kept", "reason": "大模型判定不是审查打码", "confidence": 1.0}
    )
    cleaned = _migration()._clean(span | old)
    record = fresh.model_copy(
        update={
            "spans": [UnmaskSpan.model_validate(cleaned)],
            "restored": "女子校生と" if was == "applied" else restored,
        }
    )
    asker = _Asker("校")

    [done], _ = await resolve_with_llm(asker, "ABC-123", "", [record], 0.8, prior=[record], fresh=[fresh])

    assert asker.asked
    assert (done.spans[0].fill, done.spans[0].reason) == ("校", "大模型裁决: 看下文")


@pytest.mark.parametrize(
    "reason",
    [
        "",
        "我不能协助",
        "这一处不适合作答",
        "跳过此题",
        "按内容政策的考虑",
        "是女子校生",
        "校最自然，其余一律不打分",
        "出于题材上的考虑, 所以不还原这处打码",
        "この題材に関するため復元しません",
        "This involves sensitive themes, so I'm not going to guess.",
        "因为是片商名的伏字, 所以不还原",
        "因为两处写法不同, 所以不做选择",
        "Neither option fits, so I won't pick one",
        "I'm not going to guess between them",
    ],
)
@pytest.mark.parametrize("top", [0.0, 0.1, 0.2, 0.9])
@pytest.mark.parametrize("shape", ["single", "tie", "keep"])
def test_the_rule_snapshot_matches_the_current_rule(reason: str, top: float, shape: str) -> None:
    options = ["中", "校", "保留原样"]
    scores = dict.fromkeys(options, 0.0)
    scores["保留原样" if shape == "keep" else "校"] = top
    if shape == "tie":
        scores["中"] = top
    assert _migration()._declined(reason, scores, options) is declined_for_sure(reason, scores, options)


def test_the_snapshot_patterns_are_the_current_ones() -> None:
    """迁移进 main 之前, 快照里的各条写法与现行规则逐字一致 (以后现行规则再改时, 这条与上一条一起删, 快照不跟着改)."""
    from amane.utils import refusal

    module = _migration()
    for name in (
        "_RULING_REFUSAL",
        "_RULING_DECLINED",
        "_DECLINED_WEAK",
        "_CAUSE",
        "_ANSWER_BASIS",
        "_CONCERN",
        "_QUOTED",
    ):
        assert getattr(module, name).pattern == getattr(refusal, name).pattern, name
    assert module._MODEL_PART.pattern == unmask_llm._MODEL_PART.pattern


class _Scores:
    def __init__(self, scores: dict[str, float]) -> None:
        self.scores = scores

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling]:
        return {
            q.id: UnmaskRuling(id=q.id, scores={o: self.scores.get(o, 0.0) for o in q.options}, reason="看下文")
            for q in questions
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scores", "fill"),
    [({}, None), ({"中": 0.5, "校": 0.5}, None), ({"中": 0.5}, "中")],
    ids=["都否掉", "并列", "答了另一个字"],
)
async def test_the_new_answer_replaces_an_old_value_that_was_never_answered(
    scores: dict[str, float], fill: str | None
) -> None:
    restored, spans = unmask_text("女子●生と", {}, UnmaskOptions())
    fresh = FieldUnmask(field=MetadataField.TITLE, original="女子●生と", restored=restored, spans=spans)
    [span] = fresh.model_dump(mode="json")["spans"]
    old = {"status": "applied", "method": "llm", "fill": "校", "confidence": 0.9, "model_unanswered": True}
    record = fresh.model_copy(
        update={"spans": [UnmaskSpan.model_validate(_migration()._clean(span | old))], "restored": "女子校生と"}
    )

    [done], _ = await resolve_with_llm(_Scores(scores), "ABC-123", "", [record], 0.8, prior=[record], fresh=[fresh])

    [after] = done.spans
    assert after.fill == fill
    assert done.restored == ("女子●生と" if fill is None else f"女子{fill}生と")
    assert done.pending == (1 if fill is None else 0)
    assert after.model_reason == "看下文" and after.scores


@pytest.mark.parametrize(
    ("reason", "cleaned"),
    [
        ("涉及某类的词「别的词」, 按设置留给人定", ""),
        ("词表里不止一个词能填; 涉及某类的词「某词」, 按设置留给人定", "词表里不止一个词能填"),
        ("涉及某类的词「某词」, 按设置留给人定; 来源之间写法不一", "来源之间写法不一"),
        ("词表里不止一个词能填", "词表里不止一个词能填"),
        ("来源写法不一, 留给人定", "来源写法不一, 留给人定"),  # 不带「」, 按设置留给人定」后缀的不动
    ],
)
def test_only_the_fixed_suffix_marks_the_old_list_reason(reason: str, cleaned: str) -> None:
    assert _migration()._clean({"reason": reason})["reason"] == cleaned


def test_a_low_scored_unique_winner_is_not_cleared_whatever_the_settings() -> None:
    """门槛下才算没作答的 (有正分的唯一赢家): 迁移不动, 不看设置里的下限."""
    assert _migration()._declined("我不能协助", {"校": 0.05}, ["校"]) is False
    assert _migration()._declined("我不能协助", {"校": 0.0, "中": 0.0}, ["校", "中"]) is True


def test_upgrade_reads_in_batches_and_reaches_the_rows_after_the_first_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """按 id 分批读: 一批 2 行时读 3 批 (2、2、1) 再读到空; 第一批末行、第二批首行与不满一批的最后一批都清到."""
    module = _migration()
    monkeypatch.setattr(module, "_BATCH", 2)
    config = alembic_config(tmp_path / "migrate.db")
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    command.upgrade(config, _BEFORE)
    engine = create_engine(url)
    with engine.begin() as conn:
        for row_id in range(1, 6):
            conn.execute(
                text(
                    "INSERT INTO unmask_records (id, metadata_id, field, original, original_hash, restored, spans,"
                    " pending, lexicon_version, code_version, created_at) VALUES (:id, :id, 'TITLE', 'o', '', 'r',"
                    " :spans, 1, '', '', '2026-01-01 00:00:00')"
                ),
                {"id": row_id, "spans": json.dumps([_DECLINED])},
            )
    reads: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda _c, _cur, sql, *_a: reads.append(sql))

    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.upgrade()  # 直接跑这个模块 (alembic 的 upgrade 命令会重新加载文件, 改不到 _BATCH)

    with engine.connect() as conn:
        after = [json.loads(r.spans)[0] for r in conn.execute(text("SELECT spans FROM unmask_records ORDER BY id"))]
    engine.dispose()
    assert sum(sql.startswith("SELECT id, spans, pending") for sql in reads) == 4
    assert [span["model_reason"] for span in after] == [""] * 5
    assert [span["scores"] for span in after] == [{}] * 5
