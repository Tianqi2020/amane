"""MOON 系列同号撞片的合成数据 (开发库只读核对 + 任务日志的标题): YONAKA 的单体片 vs LUNATICS 的总集编.

开发库里 MOON-003 的 javlibrary / javbus / javdb 快照已被删, 这里按日志 (维度 runtime / actors / title) 与旧 NFO 的值合成.
"""

from amane.crawlers.models import FileDuration, MediaMetadata
from amane.enums import ActorGender  # noqa: F401  (保持与其它数据模块同样的导入习惯)

NUMBER = "MOON-003"
YONAKA_TITLE = "最終接吻電車 ずっと好きだった幼なじみとの最後の夜"
LUNATICS_TITLE = "LUNATICS 総集編 枢木あおいベスト 厳選タイトルを一挙収録した特別編"


def yonaka(**kw: object) -> MediaMetadata:
    """单体片: 147 分, 松本いちか."""
    base = {
        "number": NUMBER,
        "title": YONAKA_TITLE,
        "release": "2021-12-10",
        "runtime": 147,
        "actors": ["松本いちか"],
    }
    return MediaMetadata.model_validate({**base, **kw})


def lunatics(**kw: object) -> MediaMetadata:
    """总集编: 2317 分, 枢木あおい 等, 2023-07-14."""
    base = {
        "number": NUMBER,
        "title": LUNATICS_TITLE,
        "release": "2023-07-14",
        "release_digital": "2023-07-14",
        "runtime": 2317,
        "actors": ["枢木あおい", "白石茉莉奈", "花狩まい"],
    }
    return MediaMetadata.model_validate({**base, **kw})


def with_extras(meta: MediaMetadata, site: str) -> MediaMetadata:
    return meta.model_copy(
        update={
            "score": 8.0,
            "score_max": 10.0,
            "source_url": f"http://{site}/x",
            "external_id": f"id-{site}",
            "extrafanart": [f"http://{site}/e1.jpg"],
            "poster_urls": [f"http://{site}/p.jpg"],
            "thumb_urls": [f"http://{site}/t.jpg"],
        }
    )


def file_duration(minutes: float = 147) -> FileDuration:
    return FileDuration(minutes * 60, 15.0, 10.0)
