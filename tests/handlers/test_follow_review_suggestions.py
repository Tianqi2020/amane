"""(fork) follow-1231 审核建议: 清洗拆出的标签写法参与撤销判定; 旧 NFO 的标题与标签不参与男演员筛除."""

import pytest

from amane.db.repo_types import TagFilmRaw
from amane.handlers import actor_online, genre_revert
from amane.parsing.genre_canon import genre_key


def test_revert_judges_spellings_split_out_by_cleaning() -> None:
    film = TagFilmRaw(1, [], online_raw_tags=["淫乱·4P"])

    assert genre_revert._spellings([film], frozenset({genre_key("淫乱")}), ()) == {"淫乱"}


def test_male_screen_ignores_legacy_nfo_text(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def spy(texts: list[str]) -> bool:
        seen.extend(texts)
        return False

    monkeypatch.setattr(actor_online, "is_trans_film", spy)
    actor_online._screened_males({"local_nfo": {"tags": ["旧"], "title": "旧标题"}, "javbus": {"title": "新"}}, {})

    assert seen == ["新"]
