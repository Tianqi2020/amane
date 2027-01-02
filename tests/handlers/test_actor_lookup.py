"""(fork, Q560) 按名字查资料页是不是真人女演员 (假站)."""

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.enums import ActorGender
from amane.handlers.actor_lookup import lookup_names
from amane.net.errors import FailureReason, SourceError

pytestmark = pytest.mark.asyncio


class _Site:
    def __init__(self, pages: dict[str, ActorMetadata], fail: bool = False) -> None:
        self.pages = pages
        self.fail = fail

    async def fetch(self, name: str) -> ActorMetadata | None:
        if self.fail:
            raise SourceError(FailureReason.EMPTY_RESPONSE)
        return self.pages.get(name)


async def test_q560_lookup_tells_a_real_actress_from_a_miss_a_man_and_a_failure() -> None:
    pages = {
        "有馬ひかり": ActorMetadata(name="有馬ひかり", birthday="1995-01-02"),
        "男優太郎": ActorMetadata(name="男優太郎", gender=ActorGender.MALE, birthday="1980-01-01"),
        "別名の人": ActorMetadata(name="全くの別人", birthday="1990-01-01"),
    }
    found = await lookup_names({"minnano": _Site(pages)}, ["有馬ひかり", "男優太郎", "別名の人", "辻さき"])
    assert [item.verdict for item in found] == ["female_actress", "male", "not_found", "not_found"]
    [failed] = await lookup_names({"minnano": _Site({}, fail=True)}, ["辻さき"])
    assert failed.verdict == "lookup_failed" and failed.errors
