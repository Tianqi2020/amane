"""(fork) 追踪项的搜索结果代号在页面上都要有中英文说明."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from amane.forum import executor, plan

_LOCALES = Path(__file__).parents[2] / "web" / "src" / "i18n" / "locales"


@pytest.mark.parametrize("locale", ["zh-CN", "en"])
def test_every_search_result_has_a_label(locale: str) -> None:
    forum = json.loads((_LOCALES / locale / "forum.json").read_text(encoding="utf-8"))
    codes = {value for module in (plan, executor) for name, value in vars(module).items() if name.startswith("RESULT_")}
    assert {"found", "no_links", "below_target", "in_library"} <= codes

    assert sorted(codes - set(forum["links"]["tracking"]["result"])) == []
