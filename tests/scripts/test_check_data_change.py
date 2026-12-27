"""scripts/check_data_change.py: 会改动已有内容的 PR 要在正文写明条数和清单哈希."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts import check_data_change as check
from scripts import check_rule_registration as registration

SHA = "a" * 64
LISTED = f"Summary\r\n\r\ndata-change: 12 {SHA}\r\n"


@pytest.mark.parametrize(
    ("why", "unregistered", "body", "ok"),
    [
        ([], [], "", True),
        (["MOVIE_RULES 新增登记 PR1"], ["影片"], "", False),
        (["MOVIE_RULES 新增登记 PR1"], ["影片"], "data-change: none 不改", False),  # 要列清单, none 不接受
        (["MOVIE_RULES 新增登记 PR1"], [], LISTED, True),
        (["迁移"], [], "data-change: 12 abc", False),  # 哈希不完整
        ([], ["影片"], "rule-change: none 只改日志", False),
        ([], ["影片"], "data-change: none 只改日志", True),
        ([], ["影片"], "data-change: none", False),  # 没写理由
        ([], ["影片"], "说明里提到 data-change: none 不算", False),  # 要独占一行
    ],
)
def test_body_requirement(why: list[str], unregistered: list[str], body: str, ok: bool) -> None:
    result = check.judge(why, unregistered, body)
    assert (result.ok, result.needs) == (ok, bool(why))


def test_listed_count_and_hash_are_reported() -> None:
    result = check.judge(["x"], [], LISTED)
    assert (result.count, result.sha) == (12, SHA)


def _migration(body: str) -> str:
    return f'"""update 旧行"""\nimport sqlalchemy as sa\nfrom alembic import op\n\ndef upgrade():\n    {body}\n'


@pytest.mark.parametrize(
    ("body", "changes"),
    [
        ('op.add_column("t", sa.Column("c", sa.String(), server_default="x"))', False),
        ('op.create_table("t", sa.Column("c", sa.String()))', False),
        ('op.execute("CREATE INDEX i ON t (c)")', False),
        ('op.add_column("t", sa.Column("c", sa.String())); op.execute("UPDATE t SET c = \'x\'")', False),
        ('op.add_column("t", sa.Column("c", sa.String())); op.execute("UPDATE t SET c = name")', True),
        ('op.execute(sa.text("UPDATE t SET c = 1"))', True),
        ('op.execute("DELETE FROM t")', True),
        ('op.execute(f"insert into {name} values (1)")', True),
        ("op.bulk_insert(table, rows)", True),
        ("op.execute(table.update().values(c=1))", True),
        ("op.execute(sa.delete(table))", True),
        ("seen = {}; seen.update(other); items.insert(0, 1)", False),
    ],
)
def test_migration_data_statements(body: str, changes: bool) -> None:
    assert check.changes_data(_migration(body)) is changes


def test_new_registrations() -> None:
    movie = 'MOVIE_RULES = (("A", "", "", ""),)\nMOVIE_RULES_REFETCH = {"A": ("x",)}\n'
    facet = 'FACET_RULES = (("F", "", "", "", ()),)\n'
    old = {registration.REGISTRY: movie, registration.FACET_REGISTRY: facet}
    new = {
        registration.REGISTRY: 'MOVIE_RULES = (("A", "", "", ""), ("B", "", "", ""))\n'
        'MOVIE_RULES_REFETCH = {"A": ("x", "y")}\nMOVIE_RULES_REPARSE = {"B": ("z",)}\n',
        registration.FACET_REGISTRY: facet,
    }
    why = check.new_registrations(registration, old, new, '+        subject="actor",\n subject="movie",\n')
    assert len(why) == 4
    assert check.new_registrations(registration, old, old, "") == []


def test_json_output_for_this_repository(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(check.__file__).resolve().parent.parent
    monkeypatch.chdir(root)
    monkeypatch.delenv("PR_BODY", raising=False)
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True, cwd=root)

    assert check.main(["check_data_change.py", "--json", head.stdout.strip()]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result == {"needs": False, "why": [], "ok": True, "message": "不改已有内容", "count": None, "sha": None}


def test_main_rejects_wrong_arguments() -> None:
    assert check.main(["check_data_change.py"]) == 2
