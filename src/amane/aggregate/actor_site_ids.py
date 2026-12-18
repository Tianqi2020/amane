"""影片来源快照里署名带的女优站点编号 -> ``(展示名, 站, 编号)``; 纯函数, 不联网、不碰库.

只取 DMM (``dmm``) 与 r18dev (``r18dev:jp`` / ``r18dev:en``, 站记为 ``r18dev``) 的快照; 只记最终名单里有的名字 (署名名字与最终名字一致才记,
改过名的署名不猜). 同一部片里同一个名字在同一站给了两个不同编号时, 这一站这个名字不记 (来源自己矛盾).
"""

from collections.abc import Mapping, Sequence

__all__ = ["actor_site_id_entries"]

_SITE_OF = {"dmm": "dmm", "r18dev": "r18dev"}


def actor_site_id_entries(raw: Mapping[str, object], names: Sequence[str]) -> list[tuple[str, str, str]]:
    wanted = set(names)
    seen: dict[tuple[str, str], set[str]] = {}
    for key, snapshot in raw.items():
        site = _SITE_OF.get(key.split(":", 1)[0])
        if site is None or not isinstance(snapshot, Mapping):
            continue
        actors = snapshot.get("actors")
        if not isinstance(actors, list):
            continue
        for item in actors:
            if not isinstance(item, Mapping):
                continue
            name, pid = item.get("name"), item.get("source_person_id")
            if isinstance(name, str) and name in wanted and pid not in (None, ""):
                seen.setdefault((name, site), set()).add(str(pid))
    return sorted((name, site, next(iter(ids))) for (name, site), ids in seen.items() if len(ids) == 1)
