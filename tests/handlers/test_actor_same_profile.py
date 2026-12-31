"""(fork) 认领页资料与演员逐项吻合: 生日不能单独认人."""

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.db.models import Actor
from amane.handlers.actor_scrape import _same_profile


@pytest.mark.parametrize(
    ("page_height", "actor_height", "matched"),
    [(160, 160, True), (None, 160, False), (160, None, False), (150, 160, False)],
)
def test_birthday_alone_is_not_a_match(page_height: int | None, actor_height: int | None, matched: bool) -> None:
    page = ActorMetadata(name="甲野花子", birthday="1990-05-01", height=page_height)
    actor = Actor(name="甲野花子", birthday="1990-05-01", height=actor_height)
    assert _same_profile(page, actor, []) is matched
