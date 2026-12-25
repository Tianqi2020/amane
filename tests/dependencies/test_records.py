"""(fork) 版本记录的写入: 文件被占用时短暂重试, 仍不行就报清楚的原因, 记录保持原样."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from amane.dependencies.base import DependencyError
from amane.dependencies.records import Choice, RecordBook


def _occupy(monkeypatch: pytest.MonkeyPatch, method: str, failures: int) -> list[int]:
    """让 ``Path.<method>`` 对版本记录的前 ``failures`` 次调用抛 ``PermissionError`` (Windows 上别处正开着时的表现)."""
    real = getattr(Path, method)
    seen: list[int] = []

    def busy(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name.startswith("versions."):
            seen.append(1)
            if len(seen) <= failures:
                raise PermissionError(13, "占用")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, busy)
    return seen


def test_a_briefly_occupied_record_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    book = RecordBook(tmp_path)
    book.choose("tool", Choice(version="1.2.0", previous="1.1.0"))
    seen = _occupy(monkeypatch, "replace", 2)

    book.choose("tool", Choice(version="1.1.0", skipped="1.2.0"))

    assert len(seen) == 3
    assert book.read().choice("tool").version == "1.1.0"


@pytest.mark.parametrize("method", ["replace", "read_bytes"])
def test_a_record_that_stays_occupied_is_left_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    book = RecordBook(tmp_path)
    book.choose("tool", Choice(version="1.2.0", previous="1.1.0"))
    book.choose("other", Choice(version="3.0"))
    _occupy(monkeypatch, method, 100)

    with pytest.raises(DependencyError, match="版本没有改动"):
        book.choose("tool", Choice(version="1.1.0"))

    monkeypatch.undo()
    assert book.read().choice("tool").version == "1.2.0"
    assert book.read().choice("other").version == "3.0"
    assert [path.name for path in (tmp_path / "tools").iterdir()] == ["versions.json"]
