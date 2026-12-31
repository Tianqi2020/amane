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
        ('op.drop_table("t")', True),
        ('op.drop_column("t", "c")', True),
        ('with op.batch_alter_table("t") as batch:\n        batch.drop_column("c")', True),
        ('op.execute("DROP TABLE t")', True),
        ('op.execute("ALTER TABLE t DROP COLUMN c")', True),
        ('op.execute("WITH x AS (SELECT 1) UPDATE t SET c = 1")', True),
        ('op.execute("WITH x AS (SELECT 1) SELECT replace(c, 1, 2) FROM x")', False),
        ('op.execute("-- 旧行\\n/* 说明 */\\nUPDATE t SET c = 1")', True),
        ('op.create_table("n"); op.execute("INSERT INTO n (c) VALUES (1)")', False),
        ('op.create_table("n"); op.execute("INSERT INTO n SELECT c FROM t")', False),
        ('n = op.create_table("n"); op.bulk_insert(n, rows)', False),
        ('op.create_table("n"); op.bulk_insert(sa.table("n"), rows)', False),
        ('op.create_table("n"); op.bulk_insert(sa.table("t"), rows)', True),
        ('op.create_table("n"); op.execute("UPDATE t SET c = 1")', True),
        ('op.drop_table("t"); op.create_table("t")', True),
        ('op.add_column("a", sa.Column("c", sa.String())); op.execute("UPDATE b SET c = 1")', True),
        (
            'with op.batch_alter_table("t") as batch:\n        batch.add_column(sa.Column("c", sa.String()))\n'
            '    op.execute("UPDATE t SET c = 1")',
            False,
        ),
    ],
)
def test_migration_data_statements(body: str, changes: bool) -> None:
    assert check.changes_data(_migration(body)) is changes


@pytest.mark.parametrize(
    ("source", "changes"),
    [
        ('def upgrade():\n    pass\n\ndef downgrade():\n    op.execute("DELETE FROM t")\n', False),
        ('SQL = "DELETE FROM t"\ndef upgrade():\n    pass\ndef downgrade():\n    op.execute(SQL)\n', False),
        (
            'def _fix():\n    op.execute("DELETE FROM t")\ndef upgrade():\n    _fix()\ndef downgrade():\n    _fix()\n',
            True,
        ),
    ],
)
def test_only_upgrade_counts(source: str, changes: bool) -> None:
    assert check.changes_data(source) is changes


def test_modified_registrations() -> None:
    movie = 'MOVIE_RULES = (("A", "t", "c", "标题"),)\n'
    facet = 'FACET_RULES = (("F", "", "", "", ()),)\n'
    old = {registration.REGISTRY: movie, registration.FACET_REGISTRY: facet}
    new = {
        registration.REGISTRY: movie.replace("标题", "改过"),
        registration.FACET_REGISTRY: facet.replace("()", '("dedup",)'),
    }
    actor = 'RULE_CHANGES = (RuleChange(id="PR1", subject="actor", commit="a"),)\n'
    why = check.new_registrations(registration, old, new, "", (actor, actor.replace('commit="a"', 'commit="b"')))
    assert why == ["MOVIE_RULES 修改登记 A", "FACET_RULES 修改登记 F", f"{registration.ACTOR_REGISTRY} 修改登记 PR1"]
    assert check.new_registrations(registration, old, old, "", (actor, actor)) == []


def test_rule_paths_are_read_from_the_head_commit(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True)

    target = tmp_path / registration.REGISTRY
    target.parent.mkdir(parents=True)
    target.write_text('MOVIE_RULE_PATHS = ("a",)\n', encoding="utf-8")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "c")
    target.write_text('MOVIE_RULE_PATHS = ("b",)\n', encoding="utf-8")

    assert check.rule_paths(tmp_path, "HEAD", registration.REGISTRY, "MOVIE") == (("a",), ())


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


def test_modified_migrations_are_checked_when_their_code_changes(tmp_path: Path) -> None:
    def run(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True)

    def migration(body: str, doc: str = "旧", down: str = "a") -> str:
        head = f'from alembic import op\n\nrevision = "r"\ndown_revision: str | None = "{down}"\n'
        return f'"""{doc}"""\n{head}\n\ndef upgrade() -> None:\n    {body}\n'

    folder = tmp_path / check.MIGRATIONS
    folder.mkdir(parents=True)
    update = 'op.execute("UPDATE actors SET name = 1")'
    (folder / "edited.py").write_text(migration("pass"), encoding="utf-8")
    (folder / "reworded.py").write_text(migration(update), encoding="utf-8")
    (folder / "rebased.py").write_text(migration(update), encoding="utf-8")
    run("init", "-q")
    run("add", "-A")
    run("commit", "-qm", "base")
    (folder / "edited.py").write_text(migration(update), encoding="utf-8")
    (folder / "reworded.py").write_text(migration(update + "  # 注释", doc="新"), encoding="utf-8")
    (folder / "rebased.py").write_text(migration(update, down="b"), encoding="utf-8")
    run("commit", "-qam", "change")
    changes = [("M", f"{check.MIGRATIONS}{name}.py") for name in ("edited", "reworded", "rebased")]
    why = check.migration_changes(tmp_path, "HEAD~1", "HEAD", changes)
    assert why == ["迁移 edited.py 有改数据的语句 (改了已有的迁移)"]
