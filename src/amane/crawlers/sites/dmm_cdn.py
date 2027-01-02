"""DMM 图片 CDN 的域名与路径规则, 由 DMM 详情页与 r18 dump 两个来源共用.

两个 CDN 存放同一份文件, 差别只在路径: pics 的 mono 地址在 cid 前多一层被忽略的分类目录
(adult / amateur / japanese), aws 只接受省去该层的规范路径; 其余分类 (e-book 等) 没有副本.
"""

import re

PICS_CDN = "https://pics.dmm.co.jp"
HIGH_RES_CDN = "https://awsimgsrc.dmm.co.jp/pics_dig"

_THUMB_SUFFIX = "pl.jpg"
_POSTER_SUFFIX = "ps.jpg"
# aws 有副本的路径前缀; mono 单独处理, 因为它需要改写路径.
_DIGITAL_HIGH_RES_PREFIXES = ("digital/video/", "digital/amateur/")
_MONO_MOVIE_PREFIX = "mono/movie/"


def _strip_transform(url: str) -> str:
    """去掉图床的缩放查询串; 非 DMM 图床的地址原样返回.

    高清图床按查询串返回缩放后的缩略图, 标准图床忽略查询串, 两处一律去掉.
    """
    if not url.startswith((f"{PICS_CDN}/", f"{HIGH_RES_CDN}/")):
        return url
    return url.split("?", 1)[0].split("#", 1)[0]


def _canonical_path(rel_path: str) -> str:
    """省去 mono 路径在 cid 前多出的分类目录."""
    segments = rel_path[len(_MONO_MOVIE_PREFIX) :].split("/")
    return f"{_MONO_MOVIE_PREFIX}{'/'.join(segments[-2:])}" if len(segments) > 2 else rel_path


def high_res_url(pics_url: str) -> str | None:
    """pics 绝对地址 → aws 绝对地址; 非 pics 域名或该分类无 aws 副本时返回 None."""
    if not pics_url.startswith(f"{PICS_CDN}/"):
        return None
    rel_path = pics_url[len(PICS_CDN) + 1 :]
    if rel_path.startswith(_MONO_MOVIE_PREFIX):
        return f"{HIGH_RES_CDN}/{_canonical_path(rel_path)}"
    if rel_path.startswith(_DIGITAL_HIGH_RES_PREFIXES):
        return f"{HIGH_RES_CDN}/{rel_path}"
    return None


def image_candidates(image_url: str) -> list[str]:
    """图片地址 → 高清候选在前、标准地址兜底的候选列表.

    已是高清地址时不重复推导. aws 通常分辨率更高, 但老片与标准地址同尺寸、少量条目反而更小,
    因此标准地址必须保留; aws 缺图返回 404, pics 缺图返回 302 到 now_printing 占位图,
    两者都由下载期按序回退.
    """
    url = _strip_transform(image_url)
    if url.startswith(f"{HIGH_RES_CDN}/"):
        return [url]
    high_res = high_res_url(url)
    return [high_res, url] if high_res else [url]


def is_pics_preview_thumb(url: str) -> bool:
    """标准图床 (pics) 上的 ``ps.jpg``: 搜索 / 排行页用的 147x200 作品预览小图 (约 3~22 KB), 不是海报. (fork)

    开发库实测: pics 的 ps 6563 张全是 147x200; 高清图床 (aws) 的 ps 有两种, 新作是 1032x1468 的真海报 (2189 张),
    老作与 pics 同为 147x200 小图 (6800 张). 因此只丢 pics 的 ps, aws 的保留 (下载后量尺寸, 偏矮则从封面裁切).
    """
    return url.startswith(f"{PICS_CDN}/") and url.endswith(_POSTER_SUFFIX)


_is_preview_thumb = (
    is_pics_preview_thumb  # (fork) 公用判定 ``media/poster_pick.py`` 也用它在管线入口丢旧快照里的 pics ps
)


def poster_image_candidates(poster_url: str) -> list[str]:
    """海报地址 → 候选 (``image_candidates`` 去掉 pics 的 ps 小预览图); 没有 aws 副本的 ps 返回空, 由调用方从封面裁切. (fork)"""
    return [url for url in image_candidates(poster_url) if not _is_preview_thumb(url)]


def poster_candidates(cover_url: str) -> list[str]:
    # (fork)
    """封面地址 (pl 形态) → 竖版海报候选; 不是 pl 形态时返回空. 只给高清图床的 ps, 不给 pics 的小预览图 (见 ``_is_preview_thumb``)."""
    url = _strip_transform(cover_url)
    if not url.endswith(_THUMB_SUFFIX):
        return []
    return poster_image_candidates(f"{url.removesuffix(_THUMB_SUFFIX)}{_POSTER_SUFFIX}")


def same_image_key(url: str) -> str | None:
    """DMM 两个图床上同一张图的共同键 (高清与标准地址推出同一个键); 不是 DMM 图床的地址返回 None. (fork)

    封面挑选里高清图被判不合格 (不是封套扫描图 / 宽高比不符) 时, 同一张图的标准地址只会得出同样的结论, 不必再下一遍.
    """
    url = _strip_transform(url)
    if url.startswith(f"{HIGH_RES_CDN}/"):
        return url[len(HIGH_RES_CDN) + 1 :]
    if url.startswith(f"{PICS_CDN}/"):
        rel_path = url[len(PICS_CDN) + 1 :]
        if rel_path.startswith(_MONO_MOVIE_PREFIX):
            return _canonical_path(rel_path)
        return rel_path
    return None


_DETAIL_URL_CID = re.compile(r"/(mono/dvd|digital/video[a-z]*)/.*?cid=([a-z0-9_]+)", re.IGNORECASE)


def cid_from_detail_url(url: str | None) -> tuple[str, str] | None:
    """DMM 详情页网址 (含存档里的原网址) → (分类 ``mono`` / ``digital``, cid); 认不出时 None."""
    found = _DETAIL_URL_CID.search(url or "")
    if found is None:
        return None
    return ("mono" if found.group(1).lower().startswith("mono") else "digital"), found.group(2).lower()


def cid_image_candidates(kind: str, cid: str) -> tuple[list[str], list[str]]:
    """按图床规则从 cid 拼封面 (横版 ``pl``) 与海报 (竖版 ``ps``) 的候选地址 (高清在前、标准在后): 返回 (封面候选, 海报候选).

    mono 是 ``pics.dmm.co.jp/mono/movie/adult/<cid>/<cid>pl.jpg``; digital 是 ``/digital/video/<cid>/<cid>pl.jpg``.
    只拼地址、不发请求: 详情页已 404 但图床常还留着, 调用方必须先确认身份再拼, 并探测是否存在, 不能光凭番号猜 cid.
    """
    base = f"{PICS_CDN}/mono/movie/adult/{cid}" if kind == "mono" else f"{PICS_CDN}/digital/video/{cid}"
    thumb = f"{base}/{cid}{_THUMB_SUFFIX}"
    return image_candidates(thumb), poster_candidates(thumb)
