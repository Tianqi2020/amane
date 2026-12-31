"""(fork) follow-1231 审核建议: 清洗拆出的标签写法参与撤销判定; 旧 NFO 的标题与标签不参与男演员筛除."""

from amane.db.repo_types import TagFilmRaw
from amane.handlers import genre_revert
from amane.parsing.genre_canon import genre_key


def test_revert_judges_spellings_split_out_by_cleaning() -> None:
    film = TagFilmRaw(1, [], online_raw_tags=["淫乱·4P"])

    assert genre_revert._spellings([film], frozenset({genre_key("淫乱")}), ()) == {"淫乱"}
