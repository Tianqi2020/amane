"""(fork, Q531 / Q600) 简介写明的生日改正、只填空来源的身高分歧、头像来源记号."""

import asyncio
from types import SimpleNamespace
from typing import cast

import pytest

from amane.aggregate.actor_identity import Resolution, SiteStatus
from amane.config.manager import ActorScrapingConfig
from amane.db.models import Actor
from amane.db.repos.actor_field_reviews import AUTO_MAJORITY
from amane.db.repository import Repository
from amane.handlers.actor_scrape import _stated_dissent
from amane.handlers.rule_targets import _q600_labels
from amane.parsing.bio_text import corrected_birthday


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "2024年3月、生年月日を(それまでの2001年8月7日生まれから)1999年8月7日生まれに訂正することを発表した",
            "1999-08-07",
        ),
        ("2024年SNS修正出生日期为1999年8月7日（此前登记为2001年8月7日）", "1999-08-07"),
        ("2020年改名（更正生日1997/2/8、身高168cm）", "1997-02-08"),
        ("1999年8月7日生まれの女優。内容を訂正した。", None),
        (None, None),
    ],
)
def test_corrected_birthday(text, expected):
    assert corrected_birthday(text) == expected


def test_stated_dissent_drafts():
    resolution = SimpleNamespace(votes={}, status={"wikipedia": SiteStatus.ACCEPTED, "stashdb": SiteStatus.ACCEPTED})
    actor = SimpleNamespace(
        birthday="2001-08-07",
        height=163,
        raw={
            "wikipedia": {"overview": "生年月日を1999年8月7日生まれに訂正した", "height": 163},
            "stashdb": {"height": 173},
        },
    )
    settings = SimpleNamespace(height_review_gap_cm=10)
    drafts = _stated_dissent(
        cast(Actor, actor), cast(Resolution, resolution), set(), cast(ActorScrapingConfig, settings)
    )
    by_field = {d.field: d for d in drafts}
    assert by_field["birthday"].resolution is None  # 待审
    assert by_field["birthday"].candidates == {"1999-08-07": ["wikipedia"]}
    assert by_field["height"].resolution == AUTO_MAJORITY
    assert by_field["height"].candidates["173"] == ["stashdb"]


def test_q600_labels_picks_only_orphaned_label():
    def actor(i, origin, images, page_images):
        raw = {origin: {"name": "a", "image_urls": page_images}}
        return SimpleNamespace(id=i, field_sources={"image_urls": origin}, image_urls=images, raw=raw)

    class Repo:
        async def get_actors(self, ids):
            return [actor(1, "gfriends", ["x"], ["y"]), actor(2, "avbase", ["x"], ["x"]), actor(3, "manual", ["x"], [])]

    assert asyncio.run(_q600_labels(cast(Repository, Repo()), [1, 2, 3])) == {1}
