"""scripts/list_plaintext_secret_files.py: 只读清点, 输出里不得出现任何密钥值."""

import json
from pathlib import Path

import pytest

from scripts import list_plaintext_secret_files as tool

VALUE = "SUPER-SECRET-VALUE-123"


def _make(tmp_path: Path) -> Path:
    d = tmp_path / "tasks" / "task-1"
    d.mkdir(parents=True)
    (d / ".secrets.hot.json").write_text(
        json.dumps(
            {
                "llm": {"api_key": VALUE, "model": "m", "enabled": True},
                "scraping": {"site_config": {"javlibrary": {"cookie": {"session": VALUE}, "use_proxy": True}}},
                "discard": {"previous_passwords": [VALUE]},
                "agent": {"api_key": None},
            }
        ),
        encoding="utf-8",
    )
    (d / "config.hot.json").write_text(json.dumps({"llm": {"api_key": "***"}}), encoding="utf-8")
    (d / ".secrets.bad.json").write_text("{not json " + VALUE, encoding="utf-8")
    return tmp_path


def test_lists_only_secret_files_without_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    root = _make(tmp_path)
    before = sorted(p.name for p in root.rglob("*"))
    assert tool.main([str(root), str(tmp_path / "missing")]) == 1  # 目录不存在 -> 退出码 1
    out = capsys.readouterr().out
    assert VALUE not in out
    assert ".secrets.hot.json" in out and ".secrets.bad.json" in out
    assert "config.hot.json" not in out
    assert "llm.api_key" in out and "scraping.site_config.javlibrary.cookie.session" in out
    assert "discard.previous_passwords[]" in out
    assert "use_proxy" not in out and "agent.api_key" not in out  # 布尔 / 空值不列
    assert "[2 份]" in out and "[不存在]" in out
    assert sorted(p.name for p in root.rglob("*")) == before  # 只读


def test_json_summary_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    root = _make(tmp_path)
    assert tool.main([str(root), "--json", "--summary-only"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["count"] == 2 and data[0]["files"] == []
