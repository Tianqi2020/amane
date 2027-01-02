"""(fork) 语言文件: U-10 英文时长选项曾把键名当成文案."""

import json
from pathlib import Path

_LOCALES = Path(__file__).resolve().parents[1] / "web" / "src" / "i18n" / "locales"


def test_english_unattended_hours_show_the_number() -> None:
    hours = json.loads((_LOCALES / "en" / "common.json").read_text(encoding="utf-8"))["unattended"]
    assert (hours["hours_one"], hours["hours_other"]) == ("{{count}} hour", "{{count}} hours")
