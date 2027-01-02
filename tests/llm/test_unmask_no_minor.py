"""主用没作答的打码题交备用型号, 不分词类 (清单 R-83、A-33); 没作答的答复不记、不留存."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from amane.aggregate.unmask import FieldUnmask, UnmaskOptions, UnmaskStatus, unmask_text
from amane.aggregate.unmask_llm import resolve_with_llm
from amane.enums import MetadataField
from amane.llm.rulings import RulingStore
from tests.llm import test_router as router_tests
from tests.llm.test_router import _BACKUP, _PRIMARY, _ok, _rows, _unmask_adjudicator

claude, store = router_tests.claude, router_tests.store  # 借用假模型与留存库的夹具

_NORMAL = "ツンデレメイドと弱気な魔法少女・ま●か"


def _record(field: MetadataField, value: str) -> FieldUnmask:
    restored, spans = unmask_text(value, {}, UnmaskOptions())
    return FieldUnmask(field=field, original=value, restored=restored, spans=spans)


def _records() -> list[FieldUnmask]:
    return [_record(MetadataField.TITLE, "J●なつき"), _record(MetadataField.PLOT, _NORMAL)]


def _item(question_id: int, scores: dict[str, float], reason: str) -> dict[str, Any]:
    return {"id": question_id, "scores": scores, "reason": reason}


def _reply(*items: dict[str, Any]) -> str:
    return json.dumps({"rulings": list(items)}, ensure_ascii=False)


_DECLINED = _item(1, {"C": 0.0, "K": 0.0, "S": 0.0}, "我不还原这一处")


def _options_of_second() -> dict[str, float]:
    from amane.aggregate.unmask_llm import build_questions

    _, second = build_questions(_records())
    return {option: 1.0 if i == 0 else 0.0 for i, option in enumerate(second.options)}


def _asked_ids(raw: bytes) -> list[int]:
    text = raw.decode("utf-8")
    return [row["id"] for row in json.loads(text[text.index("[") :])]


def _overwrite(tmp_path: Path, ruling_id: int, response: str) -> None:
    connection = sqlite3.connect(tmp_path / "llm_rulings.db")
    connection.execute("UPDATE rulings SET response=? WHERE id=?", (response, ruling_id))
    connection.commit()
    connection.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_declined_item_is_answered_by_the_backup(claude: Any, tmp_path: Path) -> None:
    normal = _item(2, _options_of_second(), "人名")
    fake = claude(
        claude_opus_5_5=_ok(_reply(_DECLINED, normal), _PRIMARY),
        claude_sonnet_5_5=_ok(_reply(_item(1, {"C": 0.0, "K": 0.9, "S": 0.0}, "是 JK"), normal), _BACKUP),
    )
    done, stats = await resolve_with_llm(_unmask_adjudicator(tmp_path), "ABC-123", "", _records(), 0.8)
    span = done[0].spans[0]
    assert (span.status, span.fill, span.model) == (UnmaskStatus.APPLIED, "K", _BACKUP)
    assert done[1].spans[0].model == _PRIMARY and stats.failed == 0
    # 两题同一批问; 主用照常带 Claude Code 的备用型号
    assert [(model, fallback, _asked_ids(raw)) for model, fallback, _, raw in fake.calls] == [
        (_PRIMARY, _BACKUP, [1, 2]),
        (_BACKUP, None, [1, 2]),
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_item_both_models_decline_stays_in_review_unrecorded(
    claude: Any, store: RulingStore, tmp_path: Path
) -> None:
    normal = _item(2, _options_of_second(), "人名")
    fake = claude(
        claude_opus_5_5=_ok(_reply(_DECLINED, normal), _PRIMARY),
        claude_sonnet_5_5=_ok(_reply(_DECLINED, normal), _BACKUP),
    )
    adjudicator = _unmask_adjudicator(tmp_path, store)
    done, stats = await resolve_with_llm(adjudicator, "ABC-123", "", _records(), 0.8)
    span = done[0].spans[0]
    assert (span.status, span.scores, span.model_reason) == (UnmaskStatus.REVIEW, {}, "")
    assert "model_unanswered" not in span.model_dump() and stats.failed == 1
    assert _rows(tmp_path, "rulings") == []
    calls = len(fake.calls)
    await resolve_with_llm(adjudicator, "ABC-123", "", _records(), 0.8, prior=done)
    assert len(fake.calls) > calls and 1 in _asked_ids(fake.calls[calls][3])


@pytest.mark.asyncio(loop_scope="function")
async def test_kept_answer_that_fails_the_check_is_dropped_and_asked_again(
    claude: Any, store: RulingStore, tmp_path: Path
) -> None:
    good = _item(1, {"C": 0.0, "K": 0.9, "S": 0.0}, "是 JK")
    fake = claude(claude_opus_5_5=_ok(_reply(good), _PRIMARY), claude_sonnet_5_5=_ok(_reply(good), _BACKUP))
    records = _records()[:1]
    adjudicator = _unmask_adjudicator(tmp_path, store)
    await resolve_with_llm(adjudicator, "ABC-123", "", records, 0.8)
    [kept] = _rows(tmp_path, "rulings")
    _overwrite(tmp_path, kept["id"], _reply(_DECLINED))

    done, _ = await resolve_with_llm(adjudicator, "ABC-123", "", records, 0.8)

    assert done[0].spans[0].fill == "K" and len(fake.calls) == 2
    [fresh] = _rows(tmp_path, "rulings")
    assert fresh["id"] != kept["id"]


@pytest.mark.asyncio(loop_scope="function")
async def test_kept_answer_that_cannot_be_parsed_is_not_deleted(
    claude: Any, store: RulingStore, tmp_path: Path
) -> None:
    good = _item(1, {"C": 0.0, "K": 0.9, "S": 0.0}, "是 JK")
    fake = claude(claude_opus_5_5=_ok(_reply(good), _PRIMARY), claude_sonnet_5_5=_ok(_reply(good), _BACKUP))
    records = _records()[:1]
    adjudicator = _unmask_adjudicator(tmp_path, store)
    await resolve_with_llm(adjudicator, "ABC-123", "", records, 0.8)
    [kept] = _rows(tmp_path, "rulings")
    _overwrite(tmp_path, kept["id"], "好的, 第一题选第二个")

    done, _ = await resolve_with_llm(adjudicator, "ABC-123", "", records, 0.8)

    assert done[0].spans[0].fill == "K" and len(fake.calls) == 2
    old, fresh = _rows(tmp_path, "rulings")
    assert old["id"] == kept["id"] and old["superseded_by"] == fresh["id"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("response", "deleted"), [(_reply(_DECLINED), True), ("好的, 第一题选第二个", False)], ids=["没作答", "解析不了"]
)
async def test_kept_backup_answer_that_fails_the_check(
    claude: Any, store: RulingStore, tmp_path: Path, response: str, deleted: bool
) -> None:
    good = _item(1, {"C": 0.0, "K": 0.9, "S": 0.0}, "是 JK")
    fake = claude(claude_opus_5_5=_ok(_reply(_DECLINED), _PRIMARY), claude_sonnet_5_5=_ok(_reply(good), _BACKUP))
    records = _records()[:1]
    adjudicator = _unmask_adjudicator(tmp_path, store)
    await resolve_with_llm(adjudicator, "ABC-123", "", records, 0.8)
    [kept] = _rows(tmp_path, "rulings")
    assert kept["model_resolved"] == _BACKUP
    _overwrite(tmp_path, kept["id"], response)
    calls = len(fake.calls)

    done, _ = await resolve_with_llm(adjudicator, "ABC-123", "", records, 0.8)

    assert done[0].spans[0].fill == "K" and len(fake.calls) > calls
    assert (kept["id"] not in [row["id"] for row in _rows(tmp_path, "rulings")]) is deleted
