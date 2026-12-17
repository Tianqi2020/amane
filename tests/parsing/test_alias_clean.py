"""同名区分年份的别名不会被第 6 条 (作品标题 / 伏字 / 留言) 删掉."""

import pytest

from amane.parsing.alias_clean import clean_actor_alias


@pytest.mark.parametrize("alias", ["橋本ありな(2013)", "橋本ありな（2013）", "高瀬りな2020"])
def test_year_namesake_aliases_survive_title_marks_rule(alias: str) -> None:
    """合并 cast-sources-b9 的第 6 条后, 同名区分年份的别名 (半角 / 全角括号、结尾年份) 仍然保留."""
    assert clean_actor_alias(alias) == alias
