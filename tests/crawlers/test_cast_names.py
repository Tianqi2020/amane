"""(fork) wiki 出演者栏的名字清洗 (台账 Q213)."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.crawlers.actor.sites.sougouwiki import parse_page
from amane.crawlers.cast_names import cast_roster_scope, clean_cast_names, has_cast_note
from amane.db.models import FacetKind
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.utils.name_key import match_key

if TYPE_CHECKING:
    from amane.db.repository import Repository
from amane.crawlers.sites.sougouwiki_film import parse_table_page


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("波多野結衣", ["波多野結衣"]),
        ("(3人目)", []),
        ("(6人目茶髪)", []),
        ("2人目", []),
        ("([[]])", []),
        ("(同僚)", []),
        ("宮野ゆかなほか計9名", ["宮野ゆかな"]),
        ("平清香(黄9番)ほか", ["平清香"]),
        ("はるのるみ(青8番)", ["はるのるみ"]),
        ("日高結愛・西尾れむ", ["日高結愛", "西尾れむ"]),  # 两段都在名单里
        ("あん・みお", ["あん・みお"]),  # 名单里没有这两个人: 不拆
        ("ミア・カリファ", ["ミア・カリファ"]),
        ("葵つかさ（葵司）", ["葵つかさ（葵司）"]),
        ("ほか", []),
        ("12", []),
        ("", []),
        ("日高結愛・", ["日高結愛"]),
        ("田中他", ["田中他"]),  # 结尾单独一个「他」不删
        ("田中他3名", ["田中"]),
        ("田中他多数", ["田中"]),
    ],
)
def test_clean_cast_names(raw: str, expected: list[str]) -> None:
    known = ["日高結愛", "西尾れむ", "波多野結衣"]  # 同一片名单里的别的名字
    assert clean_cast_names(raw, known=known) == expected
    assert has_cast_note(raw, known=known) == (expected != [raw.strip()])


@pytest.mark.parametrize(
    ("raw", "known", "roster", "expected"),
    [
        ("日高結愛・西尾れむ", [], [], ["日高結愛・西尾れむ"]),  # 没有名单: 不拆
        ("日高結愛・西尾れむ", ["日高結愛"], [], ["日高結愛・西尾れむ"]),  # 只对上一段: 不拆
        (
            "日高結愛・西尾れむ",
            ["日高結愛"],
            ["西尾れむ"],
            ["日高結愛", "西尾れむ"],
        ),  # 一段在片名单、一段是库里已有演员
        ("日高結愛・西尾れむ", [], ["日高結愛", "西尾れむ"], ["日高結愛", "西尾れむ"]),  # 都是库里已有演员
        ("日高 結愛・西尾れむ", [], ["日高結愛", "西尾れむ"], ["日高 結愛", "西尾れむ"]),  # 比对键忽略空白
        ("ミア・カリファ", [], ["ミア"], ["ミア・カリファ"]),  # 外国人名: 只对上一段不拆
        ("ミア・カリファ", [], ["ミア", "カリファ"], ["ミア", "カリファ"]),  # 两段都是已有演员才拆
    ],
)
def test_dot_split_needs_every_part_to_be_a_known_actor_or_in_the_film_cast(
    raw: str, known: list[str], roster: list[str], expected: list[str]
) -> None:
    with cast_roster_scope(match_key(n) for n in roster):
        assert clean_cast_names(raw, known=known) == expected


def test_actor_page_cast_line_is_cleaned() -> None:
    page = (
        '<div class="user-area"><h3>試験花子</h3><div class="wiki-section-body">'
        "2024/05/01 TST-001<br>タイトル<br>出演者：試験花子／日高結愛・西尾れむ／(3人目)／宮野ゆかなほか計9名<br></div></div>"
    )
    with cast_roster_scope([match_key("日高結愛"), match_key("西尾れむ")]):  # 库里已有这两个演员
        (work,) = parse_page(page).works
    assert work.cast == ["試験花子", "日高結愛", "西尾れむ", "宮野ゆかな"]
    (unknown,) = parse_page(page).works  # 库里没有: 连写不拆
    assert unknown.cast == ["試験花子", "日高結愛・西尾れむ", "宮野ゆかな"]


def test_film_table_cast_cell_is_cleaned() -> None:
    page = (
        "<table><tr><th>NO</th><th>TITLE</th><th>ACTRESS</th></tr>"
        "<tr><td>TST-001</td><td>題</td><td><a>試験花子</a> <a>2人目</a> <a>はるのるみ(青8番)</a> <a>日高結愛・西尾れむ</a></td></tr></table>"
    )
    with cast_roster_scope([match_key("日高結愛"), match_key("西尾れむ")]):
        assert parse_table_page(page).rows[0].cast == ("試験花子", "はるのるみ", "日高結愛", "西尾れむ")
    assert parse_table_page(page).rows[0].cast == ("試験花子", "はるのるみ", "日高結愛・西尾れむ")
    # 同一格名单里另有这两个名字单列: 也算对得上
    listed = page.replace("<a>日高結愛・西尾れむ</a>", "<a>日高結愛・西尾れむ</a> <a>日高結愛</a> <a>西尾れむ</a>")
    assert parse_table_page(listed).rows[0].cast == ("試験花子", "はるのるみ", "日高結愛", "西尾れむ")


@pytest.mark.asyncio(loop_scope="function")
async def test_handlers_bind_the_roster_of_existing_actors(repo: Repository, tmp_path: Path) -> None:
    """库里已有的演员 (名字与别名) 成为连写的拆分依据; 演员刮削处理器在抓取期间绑定它."""
    await repo.upsert_metadata(number="TST-001", actors=["日高結愛", "西尾れむ", "試験花子"])
    assert {match_key("日高結愛"), match_key("西尾れむ")} <= await repo.actor_match_keys()

    seen: list[list[str]] = []

    class _Crawler:
        async def fetch(self, name: str) -> ActorMetadata | None:
            seen.append(clean_cast_names("日高結愛・西尾れむ"))
            seen.append(clean_cast_names("日高結愛・庭野まい"))  # 庭野まい 库里没有
            return ActorMetadata(name=name)

    class _Factory:
        async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
            return {n: _Crawler() for n in names}  # type: ignore[misc]

    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "試験花子")
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False)
    )
    handler = ActorScrapeHandler(repo, _Factory(), AsyncMock(), hot)
    await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert seen[0] == ["日高結愛", "西尾れむ"]
    assert seen[1] == ["日高結愛・庭野まい"]
    assert clean_cast_names("日高結愛・西尾れむ") == ["日高結愛・西尾れむ"]  # 处理器之外没有绑定
