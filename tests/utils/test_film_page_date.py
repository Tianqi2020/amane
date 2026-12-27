"""(fork) 资料页条目与本片的比对 (``utils/film_page_date``). 片名全是编的."""

from amane.utils.film_page_date import entry_head, other_film, same_entry


def test_tags_in_titles_are_ignored_and_a_dated_matching_entry_proves_the_film() -> None:
    entry = "2024-03-29 架空の物語 その三の長い題名"
    assert same_entry(entry, "2024-04-02", "【配信限定】架空の物語 その三の長い題名")
    assert not same_entry(entry, "2024-06-30", "架空の物語 その三の長い題名")
    assert not same_entry(entry, "2024-03-29", "まったく無関係な別作品のタイトルです")
    # 去掉标记后太短: 不用 30 天判据
    assert not other_film("2024-01-01 【とても長い限定版の宣伝文】短い", "2024-03-29", "【別の長い宣伝文】別物")
    assert entry_head("【限定】架空の物語") == "架空の物語"
