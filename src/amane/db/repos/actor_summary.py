"""(fork) 没有简介的演员的整理说明 (``db/actor_summary.py``): 读取作品、片商与身份判定."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence

from sqlmodel import col, select

from ..actor_overview import normalize_source
from ..actor_summary import LibraryWorks, compose_summary, first_listed_work
from ..models import Actor, ActorIdentityRecord, Metadata, MetadataActor, metadata_not_discarded
from .base import RepositoryMixinBase, chunks


class ActorSummaryRepoMixin(RepositoryMixinBase):
    async def actor_summaries(
        self, actors: Sequence[Actor], aliases: Mapping[int, Sequence[str]] | None = None
    ) -> dict[int, str]:
        """没有简介的演员各一段整理出的说明; 有简介的、没有作品资料的不出现; 弃置的影片不算 (与演员页的作品数一致). 不给 ``aliases`` 时不写其他艺名."""
        missing = {a.id: a for a in actors if a.id is not None and not normalize_source(a.overview)}
        if not missing:
            return {}
        dates: dict[int, list[str]] = {}
        studios: dict[int, Counter[str]] = {}
        counts: Counter[int] = Counter()
        accepted: dict[int, set[str]] = {}
        async with self._session() as session:
            for part in chunks(list(missing)):
                works = await session.exec(
                    select(MetadataActor.actor_id, Metadata.release, Metadata.studio)
                    .join(Metadata, col(Metadata.id) == col(MetadataActor.metadata_id))
                    .where(col(MetadataActor.actor_id).in_(part), metadata_not_discarded())
                    .order_by(col(Metadata.id))
                )
                for actor_id, release, studio in works:
                    counts[actor_id] += 1
                    if release:
                        dates.setdefault(actor_id, []).append(release[:10])
                    if studio:
                        studios.setdefault(actor_id, Counter())[studio] += 1
                records = await session.exec(
                    select(ActorIdentityRecord.actor_id, ActorIdentityRecord.site).where(
                        col(ActorIdentityRecord.actor_id).in_(part), col(ActorIdentityRecord.status) == "accepted"
                    )
                )
                for actor_id, site in records:
                    accepted.setdefault(actor_id, set()).add(site)
        out: dict[int, str] = {}
        for actor_id, actor in missing.items():
            released = dates.get(actor_id, [])
            text = compose_summary(
                actor,
                works=LibraryWorks(
                    count=counts[actor_id],
                    first=min(released, default=None),
                    last=max(released, default=None),
                    studios=tuple(name for name, _ in studios.get(actor_id, Counter()).most_common()),
                ),
                first_listed=first_listed_work(actor.raw, accepted.get(actor_id, set())),
                aliases=(aliases or {}).get(actor_id, ()),
            )
            if text:
                out[actor_id] = text
        return out
