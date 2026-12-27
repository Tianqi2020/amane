"""(fork) 演员刮削只在需要时下 xslist 头像, 下到更大的排最前. 假来源、假下载, 名字与网址虚构."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.enums import SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_known_misses import _NAME, _actor, _Crawler, _Factory

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

OTHER = "https://img.example.test/a.jpg"
XSLIST = "https://xslist.org/kojav/model2/0/1.jpg"


class _Web:
    def __init__(self, sizes: dict[str, tuple[int, int]]) -> None:
        self.sizes = sizes
        self.asked: list[str] = []

    async def head_info(self, url: str, **_kw: object) -> None:
        return None

    async def download(self, url: str, dest: Path, **_kw: Any) -> bool:
        self.asked.append(url)
        if url not in self.sizes:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.effect_noise(self.sizes[url], 64).save(dest, "JPEG")
        return True


@pytest.mark.parametrize(
    ("sizes", "asked", "saved"),
    [
        # 别的站够大: 不取, 网址也不留
        ({OTHER: (400, 400), XSLIST: (500, 500)}, [OTHER], [OTHER]),
        # 别的站太小, xslist 更大: 取, 排最前
        ({OTHER: (200, 200), XSLIST: (500, 500)}, [OTHER, XSLIST], [XSLIST, OTHER]),
        # 别的站太小但仍比 xslist 大: 取, 排后面
        ({OTHER: (300, 300), XSLIST: (125, 125)}, [OTHER, XSLIST], [OTHER, XSLIST]),
        # 别的站一张都没下到: 取
        ({XSLIST: (250, 374)}, [OTHER, XSLIST], [XSLIST, OTHER]),
    ],
)
@pytest.mark.asyncio
async def test_scrape_fetches_xslist_only_when_needed(
    repo: Repository,
    resource_store: ResourceStore,
    sizes: dict[str, tuple[int, int]],
    asked: list[str],
    saved: list[str],
) -> None:
    actor_id = await _actor(repo)
    # xslist 网址在聚合结果里排在前面, 下载仍要放到最后
    factory = _Factory(
        {
            "minnano": _Crawler(ActorMetadata(name=_NAME, image_urls=[XSLIST, OTHER])),
        }
    )
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=True)
    )
    web = _Web(sizes)
    handler = ActorScrapeHandler(repo, factory, resource_store, hot, web_client=web)  # type: ignore[arg-type]

    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success

    actor = await repo.get_actor(actor_id)
    assert actor is not None
    assert web.asked == asked
    assert actor.image_urls == saved
