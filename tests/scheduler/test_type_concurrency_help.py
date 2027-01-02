"""(fork, Q578) ``worker.type_concurrency`` 的设置说明列全内置限为 1 的任务类型."""

import json
from pathlib import Path

import pytest

from amane.scheduler.worker import DEFAULT_TYPE_CONCURRENCY

_LOCALES = Path(__file__).resolve().parents[2] / "web/src/i18n/locales"


@pytest.mark.parametrize("lang", ["zh-CN", "en"])
def test_help_lists_every_builtin_single_type(lang: str) -> None:
    fields = json.loads((_LOCALES / lang / "settings.json").read_text(encoding="utf-8"))["fields"]["worker"]
    field = fields["type_concurrency"]
    missing = [
        t.value
        for t, n in DEFAULT_TYPE_CONCURRENCY.items()
        if n == 1 and field["options"][t.value] not in field["description"]
    ]
    assert not missing
