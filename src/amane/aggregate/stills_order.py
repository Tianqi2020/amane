"""(fork) 剧照各来源组的先后: 下载按这个顺序逐组试, 第一组下到图的就用它 (``ResourceStore.acquire_extrafanart``).

- 照字段链的站点顺序, 整组都是 DMM 小样图 (长边约 120 像素) 的排到有大图地址的组之后: 小样图一般都下得到, 排在前面就轮不到大图;
- 版次与文件不同的站 (``edition.demoted``) 排最后, 不去掉: 其余组可能全是下架换成的占位图, 从地址看不出来 (VDD-080);
- 另一件商品的站 (``demoted``) 去掉, 一组都不剩时才保留.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from ..utils.dmm_images import is_dmm_sample

__all__ = ["order_stills"]


def order_stills(
    groups: Mapping[str, Sequence[str]], *, other_product: Collection[str], other_edition: Collection[str]
) -> dict[str, list[str]]:
    """``groups`` 是站 -> 剧照地址, 已按字段链排好; 空组不进结果."""
    filled = {key: list(urls) for key, urls in groups.items() if urls}
    kept = {key: urls for key, urls in filled.items() if key not in other_product} or filled

    def rank(key: str) -> tuple[bool, bool]:
        return key in other_edition, all(is_dmm_sample(url) for url in kept[key])

    return {key: kept[key] for key in sorted(kept, key=rank)}
