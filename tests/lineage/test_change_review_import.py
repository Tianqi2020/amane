"""(fork, Q336) 线程审核清单导入: 三种固定格式, 认不出的跳过并写原因, 只取演员表有关的条目."""

from __future__ import annotations

import json
from pathlib import Path

from amane.lineage.cast_changes import ReviewVerdict
from amane.lineage.cast_review_import import read_review_dir


def test_known_formats_are_read_and_others_are_listed(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text(
        json.dumps(
            {
                "branch": "integ/x",
                "approval": {"quote": "同意"},
                "rows": [
                    {
                        "target": "ABC-001 (影片 12)",
                        "field": "actors",
                        "before": '["甲"]',
                        "after": '["乙"]',
                        "reason": "改名",
                    },
                    {
                        "target": "ABC-002 共演记录 丙子",
                        "field": "costar_records",
                        "before": "a",
                        "after": "b",
                        "reason": "查不出原值一定错",
                    },
                    {"target": "ABC-003", "field": "title", "before": "a", "after": "b", "reason": "r"},
                    {"target": "1003 甲子", "field": "name", "before": "a", "after": "b", "reason": "r"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / "b.txt").write_text(
        "# 说明\n"
        "rule-x | ABC-004 | 待审共演 | 改前: 甲 | 改后: 撤掉 | 原来错在: 一个角色标签\n"
        "(拦住) ABC-005 | 演员 | integ: a | 本分支: b\n",
        encoding="utf-8",
    )
    (tmp_path / "c.txt").write_text(
        "26ID-036（影片 id 6847）\n  改前: 甲\n  改后: 甲、乙\n  + 乙: 某站列了她\n", encoding="utf-8"
    )
    (tmp_path / "d.txt").write_text("随便写的说明\n", encoding="utf-8")
    (tmp_path / "e.tsv").write_text("x\ty\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()

    found = read_review_dir(tmp_path)

    by_number = {r.number: r for r in found.reviews}
    assert set(by_number) == {"ABC-001", "ABC-002", "ABC-004", "26ID-036"}
    assert by_number["ABC-001"].verdict is ReviewVerdict.CHANGE_OK and by_number["ABC-001"].metadata_id == 12
    assert by_number["ABC-002"].verdict is ReviewVerdict.UNSURE and by_number["ABC-002"].person == "丙子"
    assert by_number["ABC-004"].rule_change_id == "rule-x"
    block = by_number["26ID-036"]
    assert (block.person, block.verdict, block.metadata_id) == ("乙", ReviewVerdict.UNSURE, 6847)
    assert found.read == ["a.json", "b.txt", "c.txt"]
    assert [s.split(":")[0] for s in found.skipped] == ["d.txt", "e.tsv", "sub"]


def test_missing_directory_is_reported(tmp_path: Path) -> None:
    assert read_review_dir(tmp_path / "nope").skipped
