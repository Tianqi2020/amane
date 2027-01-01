from __future__ import annotations

from typing import TYPE_CHECKING

from ...live_setting import live

if TYPE_CHECKING:
    from .base import ActorCrawler


class ActorCrawlerRegistry:
    def __init__(self) -> None:
        self._classes: dict[str, type[ActorCrawler]] = {}

    def register(self, cls: type[ActorCrawler]) -> None:
        name = str(cls.profile().name)
        self._classes[name] = cls

    def get(self, name: str) -> type[ActorCrawler] | None:
        return self._classes.get(str(name))

    def classes(self) -> tuple[type[ActorCrawler], ...]:
        return tuple(self._classes.values())

    def sites(self) -> list[str]:
        return sorted(self._classes)

    def running_task_limits(self) -> dict[str, int]:
        """(fork) 声明了 ``max_running_actor_tasks`` 的来源 -> 上限."""
        limits = {name: cls.profile().max_running_actor_tasks for name, cls in self._classes.items()}
        if limits.get("xslist") is not None:  # (fork, Q576) 按设置
            limits["xslist"] = live("actor_scraping.xslist_concurrent_actors", limits["xslist"])
        return {name: limit for name, limit in limits.items() if limit is not None}


actor_registry = ActorCrawlerRegistry()
