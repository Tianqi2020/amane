"""一个番号的链接按论坛设置排先后 (纯函数): 链接清单与交给 115 云下载用同一个次序."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..enums import ForumPostOrder, ForumQuality, ForumSource
from .plan import select_links

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from ..db.repos import LinkRow


def order_links(
    items: Sequence[LinkRow],
    with_subtitle: Collection[str],
    priority: Sequence[ForumSource],
    *,
    first_only: bool,
    post_order: ForumPostOrder,
    quality_rank: Mapping[str, int],
) -> list[LinkRow]:
    """先排帖子, 帖子内再按 ``source_priority``.

    - 帖子顺序 (``forum.post_order``): ``subtitle_first`` = (有外挂字幕, 清晰度名次) (用户 12-16: 有外挂字幕的版本优先); ``quality_first`` = (清晰度名次, 有外挂字幕).
      ``quality_rank`` 是帖子 id -> 清晰度名次 (越小越靠前, 缺省按同名次); 两项都相同时, 帖子里非字幕链接的来源名次高的在前 (``source_priority``), 再相同按入库顺序 (稳定排序).
    - ``first_only``: 字幕文件一律保留 (它是文件, 不是备选的「源」), 按帖子顺序排在前面; 其余来源只取排在最前、且有非字幕链接的那个帖子里
      按优先级第一个有结果的源 (排第一的帖子没有别的来源就顺延下一个帖子).
    """
    subtitle = ForumSource.SUBTITLE.value
    ranked = [ForumSource.SUBTITLE, *(source for source in priority if source is not ForumSource.SUBTITLE)]
    posts: dict[str, list[LinkRow]] = {}
    for link in items:
        posts.setdefault(link.resource_id, []).append(link)

    source_rank = {source.value: index for index, source in enumerate(ranked)}

    def best_source(resource_id: str) -> int:
        """帖子里非字幕链接的最高来源名次 (越小越靠前); 没有非字幕链接排在最后."""
        return min(
            (source_rank.get(link.source, len(ranked)) for link in posts[resource_id] if link.source != subtitle),
            default=len(ranked),
        )

    def key(resource_id: str) -> tuple[int, int, int]:
        no_subtitle = resource_id not in with_subtitle
        rank = quality_rank.get(resource_id, len(ForumQuality))
        first, second = (no_subtitle, rank) if post_order is ForumPostOrder.SUBTITLE_FIRST else (rank, no_subtitle)
        return first, second, best_source(resource_id)  # 同分时来源好的帖子在前, 再按入库顺序 (稳定排序)

    ordered_posts = [posts[resource_id] for resource_id in sorted(posts, key=key)]
    if not first_only:
        return [link for post in ordered_posts for link in select_links(post, lambda link: link.source, ranked)]
    files = [link for post in ordered_posts for link in post if link.source == subtitle]
    for post in ordered_posts:
        pool = [link for link in post if link.source != subtitle]
        if pool:
            return [*files, *select_links(pool, lambda link: link.source, ranked, first_only=True)]
    return files
