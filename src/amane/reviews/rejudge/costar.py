"""共演补充待审的重审 (``costar_records`` 里 ``pending`` 的行).

只用行里存的来源 / 站点组 / 写法、影片现在的演员名单、演员库与演员页作品列表 (``costar_identity_check``), 不联网:
- 只有旧 NFO 给出他 (``sources`` 全是旧 NFO; 旧 NFO 不是可靠来源, 不当共演证据) -> 撤回;
- 名字 (规范化后) 或演员库里对应的实体已在现在的演员名单里 (补他进名单什么都不会改变; 名单来自旧 NFO 时要两个以上站点组列了他,
  单一来源的当名单里没有他, 走下面几条), 或演员库里他现在是男性 -> 撤回
  (``withdrawn``, 原因写在重审日志里, 行不删); 例外是同名异人的指认待审 (``identity_ambiguous``, 两个以上站点组列了或各站写法不同):
  人本来就在名单里, 问的是挂哪个实体, 见 ``_judge_entity_pick``;
- (fork) 片名人数 / 官方名单的人数核对转出来的 (``count_mismatch`` / ``official_count_matched``)、可能是改名的 (``possible_rename``) -> 保持:
  重审拿不到官方名单是否完整 / 各组名单的对应, 不按 ``judge_costar`` 改判 (名单变了重刮时引擎会重判);
- 现行规则 (``judge_costar``) 会把他补进名单 -> 需重刮 (补名单是写影片数据, 要重刮才由刮削路径做);
- 仍待审但原因码变了 -> 改写原因 (``retag``); 其余保持.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ...aggregate.actor_merge import (
    NON_INDEPENDENT_SITES,
    OFFICIAL_ACTOR_SITES,
    ExtraCostar,
    costar_is_protected,
    has_official_list,
    is_trans_film,
    live_official_lists,
    name_keys,
)
from ...aggregate.rescue import MIN_COSTAR_GROUPS, CostarIdentity, CostarReason, judge_costar
from ...aggregate.single_source import (  # (fork)
    off_era,
    official_names_by_source,
    other_evidence,
    single_source_doubt,
)
from ...aggregate.stale import current_sources
from ...crawlers.cast_names import cast_roster_scope, clean_cast_names, costar_display_name  # (fork)
from ...crawlers.models import FilmActor
from ...db.models import CostarRecord, CostarStatus
from ...db.repos.costars import costar_change_trigger  # (fork, Q336)
from ...handlers.cast_roster import CastRosterCache  # (fork)
from ...handlers.conflict_rules import load_actor_identity  # (fork)
from ...handlers.legacy_nfo import NFO_SOURCE
from ...lineage.cast_changes import CostarTransition, Reason, TriggerKind  # (fork, Q336)
from ...parsing.actor_name import has_unbalanced_brackets
from .base import RowRejudger
from .protocol import ApplyResult, RejudgeContext, RejudgeKind, RejudgeOutcome, RejudgeVerdict

ADOPT_REASON = "现行规则会把他补进名单, 要重刮才能写名单"

UNBALANCED_REASON = "名字括号不配对, 是旧规则拆开的括号残段, 按缓存重算 (不联网) 后会接回"

_PAGE_REASONS = (CostarReason.PAGE_UNVERIFIED, CostarReason.PAGE_COUNTER, CostarReason.PAGE_UNMATCHED)
_HEADCOUNT_REASONS = frozenset({CostarReason.COUNT_MISMATCH, CostarReason.OFFICIAL_COUNT_MATCHED})
"""(fork) 人数核对 (``aggregate/cast_count.py``) 转出来的待审: 重审不改判, 只做前面的撤回判断."""
_HEADCOUNT_KEEP_REASON = "片名人数 / 官方名单的人数核对仍拦着, 名单人数变了重刮时会重判"
_RENAME_KEEP_REASON = "可能是名单里某人的改名, 定不下是不是另一个人, 名单变了重刮时会重判"


class CostarRejudger(RowRejudger):
    kind = RejudgeKind.COSTAR
    table = "costar_records"
    version_columns = ("status", "reason", "sources", "groups", "written", "metadata_id", "name")
    change_columns = ("status", "reason", "updated_at")

    _cast_roster: CastRosterCache | None = None  # (fork)

    def _roster(self) -> CastRosterCache:
        if self._cast_roster is None:
            self._cast_roster = CastRosterCache(self._repo)
        return self._cast_roster

    def pending_where(self) -> list[Any]:
        return [CostarRecord.status == CostarStatus.PENDING]

    async def judge_rows(self, rows: Sequence[CostarRecord]) -> list[RejudgeVerdict]:
        out: list[RejudgeVerdict] = []
        for row in rows:
            assert row.id is not None
            meta = await self._repo.get_metadata(row.metadata_id)
            number = meta.number if meta is not None else str(row.metadata_id)
            outcome, reason, new_reason = await self._judge(row, meta)
            out.append(
                RejudgeVerdict(
                    row_id=row.id,
                    outcome=outcome,
                    subject=f"{number} · {row.name}",
                    reason=reason,
                    detail={
                        "name": row.name,
                        "metadata_id": row.metadata_id,
                        "new_reason": new_reason,
                        "adopts": reason == ADOPT_REASON,  # 现行规则会补进名单 (演员刮完后只对这类自动排重刮)
                    },
                    snapshot=self.row_snapshot(row),
                    metadata_id=row.metadata_id,
                )
            )
        return out

    async def _judge(self, row: CostarRecord, meta: Any) -> tuple[RejudgeOutcome, str, str | None]:
        if meta is None:
            return RejudgeOutcome.KEEP, "影片已不存在", None
        if has_unbalanced_brackets(
            row.name
        ):  # (fork) 旧规则拆开的括号残段: 按缓存重算后接回「现名（旧名、旧名）」, 这行由整组替换换掉
            return RejudgeOutcome.NEEDS_RESCRAPE, UNBALANCED_REASON, None
        if row.reason == CostarReason.PAGE_UNMATCHED_LISTED:  # (fork) 人在名单里, 问的是这部是不是她演的
            return RejudgeOutcome.KEEP, "资料页补进、认不出页面条目是不是本片: 没自动撤下, 等人定", None
        listed = list(meta.actors or [])
        noted = await self._judge_noted_name(row, listed, meta)  # (fork) Q213 名字是编辑备注 / 连写
        if noted is not None:
            return noted
        if (
            row.reason == CostarReason.DUPLICATE_SUSPECT
        ):  # 第六批续 (Q207 同批): 这类待审只由旧 NFO 产生, 已停产; 存量一律撤回
            return RejudgeOutcome.WITHDRAW, "疑似重复的旧 NFO 演员: 旧 NFO 不是可靠来源, 不作共演依据", None
        # 旧 NFO 不是可靠来源 (用户 12-15): 只有旧 NFO 给出他的, 不当共演证据, 不进待审 (第六批 D 路).
        if row.sources and all(str(site).split(":", 1)[0] in NON_INDEPENDENT_SITES for site in row.sources):
            return RejudgeOutcome.WITHDRAW, "只有旧 NFO 给出他, 旧 NFO 不是可靠来源, 不作共演依据", None
        ids = await self._repo.actor_ids_by_name([row.name, *listed])
        # 名单里已有他: 名字规范化后相同 (繁简 / 全半角 / 括号别名) 或演员库里对应同一个实体. 名单来自旧 NFO 的, 要两个以上站点组列了他
        # 才算数 (旧 NFO 不作判定依据, 单一来源不采用); 否则当名单里没有他, 走下面的分支. 判定在聚合阶段 (名单还没并入旧 NFO 的人) 时记下的行,
        # 之后名单变了才会留成这样.
        mine = name_keys(row.name)
        in_list = row.name in listed or (bool(mine) and any(mine & name_keys(n) for n in listed))
        same_person = row.name in ids and any(ids.get(n) == ids[row.name] for n in listed)
        nfo_only = (meta.field_sources or {}).get("actors") == NFO_SOURCE
        via = "旧 NFO 导入并进名单的, 网上来源也列了他" if nfo_only else "名单来自网上来源"
        groups = tuple(g for g in row.groups if str(g).split(":", 1)[0] not in NON_INDEPENDENT_SITES)  # 旧 NFO 不算一组
        if nfo_only and len(groups) < MIN_COSTAR_GROUPS:
            in_list = same_person = False
        if (
            in_list
            and row.reason == CostarReason.IDENTITY_AMBIGUOUS
            and (len(groups) >= MIN_COSTAR_GROUPS or len(set(row.written.values())) >= 2)
        ):
            return await self._judge_entity_pick(row, meta)
        if in_list:
            return RejudgeOutcome.WITHDRAW, f"他已在现在的演员名单里 ({via})", None
        if same_person:
            return RejudgeOutcome.WITHDRAW, f"演员库里他与名单里的某人是同一个人 ({via})", None
        if row.name in await self._males(
            [row.name], meta
        ):  # (fork) 与刮削同一口径: 含别的影片里的男优证据, 受保护的除外
            return RejudgeOutcome.WITHDRAW, "他是男优 (演员库性别为男, 或别的影片的来源明确标男)", None
        if row.name in await self._repo.costar_male_names([row.name]):  # 判男但受保护: 不删, 留待审
            if row.reason == CostarReason.MALE_PROTECTED:
                return RejudgeOutcome.KEEP, "别的片标男, 但受保护 (变性者标记 / 变性题材), 留待审", None
            return RejudgeOutcome.RETAG, f"待审原因改为 {CostarReason.MALE_PROTECTED}", str(CostarReason.MALE_PROTECTED)
        if costar_display_name(row.name) != row.name:  # (fork) DMM 系「现名（旧名）」: 待审里只显示现名, 要重刮才会换
            return (
                RejudgeOutcome.NEEDS_RESCRAPE,
                f"名字带括号旧名, 按缓存重算 (不联网) 后会换成 {costar_display_name(row.name)}",
                None,
            )
        if row.reason == CostarReason.POSSIBLE_RENAME:
            # (fork) 是不是名单里某人的改名, 重审只凭这一行定不了 (要看各组名单), 不按 ``judge_costar`` 改判, 名单变了重刮时引擎会重判
            return RejudgeOutcome.KEEP, _RENAME_KEEP_REASON, None
        if row.reason in _PAGE_REASONS:
            # (fork) 资料页补人被拦下的: 重审看不到反证, 不按 ``judge_costar`` 改判 (否则会排重刮、又转回待审); 资料或名单变了重刮时引擎重判
            return RejudgeOutcome.KEEP, "只凭演员资料页、没过补入条件的, 重刮时重判", None
        if row.reason == CostarReason.SAME_SEAT:
            # (fork) 可能同一座位要两个人一起看, 重审只凭这一行定不了: 不按 ``judge_costar`` 改判, 名单变了重刮时引擎会重判
            return RejudgeOutcome.KEEP, "两个来源给同一座位写了不同的名字, 名单变了重刮时会重判", None
        if row.reason in _HEADCOUNT_REASONS:
            # (fork) 片名人数 / 官方名单的人数核对拦下的: 补不补看名单人数与官方名单, 重审拿不到官方名单是否完整, 不按 ``judge_costar``
            # 判「会补进名单」(否则演员刮完复查会给影片排重刮, 重刮后又转回待审, 每刮一次演员就空转一次); 名单变了重刮时引擎会重判.
            return RejudgeOutcome.KEEP, _HEADCOUNT_KEEP_REASON, None
        found = {row.name: [ids[row.name]]} if row.name in ids else {}
        checked = (
            await self._repo.costar_identity_check(found, meta.number, exclude_metadata_id=row.metadata_id)
            if found
            else {}
        )
        verdict, sites = checked.get(row.name, ("unknown", frozenset()))
        extra = ExtraCostar(
            actor=FilmActor(name=row.name),
            written=dict(row.written),
            groups=groups,
            ambiguous=row.reason == CostarReason.IDENTITY_AMBIGUOUS,
        )
        context = await self._single_source_context(row, meta, listed, CostarIdentity(verdict))  # (fork)
        status, why = judge_costar(
            extra,
            CostarIdentity(verdict),
            confirmed_by=sites,
            ts_signal=await self._ts_signal(row, meta),
            ts_film=self._ts_film(meta),
            **context,
        )
        if str(status) == CostarStatus.ADOPTED.value:  # 聚合模块自带一个同值枚举
            return RejudgeOutcome.NEEDS_RESCRAPE, ADOPT_REASON, None
        new_reason = str(why) if why is not None else None
        if new_reason != row.reason:
            return RejudgeOutcome.RETAG, f"待审原因改为 {new_reason}", new_reason
        return RejudgeOutcome.KEEP, "现行规则下仍待审", None

    async def _judge_entity_pick(self, row: CostarRecord, meta: Any) -> tuple[RejudgeOutcome, str, str | None]:
        """指认待审 (人已在名单里、两个以上站点组列了或各站写法不同, 名字在演员库对应多个实体): 问的是挂哪个实体, 不因「已在名单里」撤回.
        演员库里这个名字现在只对应一个实体 -> 撤回; 本片证据 (演员页作品列表) 现在定得出实体 -> 需按缓存重算 (名单改写成那个实体的展示名); 否则保持."""
        identity = await load_actor_identity(
            self._repo, [row.name], exclude_metadata_id=row.metadata_id, number=meta.number
        )
        entity = identity.get(row.name)
        if entity is not None and entity.settled_by:
            return (
                RejudgeOutcome.NEEDS_RESCRAPE,
                "本片证据 (演员页作品列表) 已能定出是哪个实体, 按缓存重算 (不联网) 会挂上它",
                None,
            )
        if entity is None or not entity.ambiguous:
            return RejudgeOutcome.WITHDRAW, "演员库里这个名字现在只对应一个实体, 不用再指认", None
        return RejudgeOutcome.KEEP, "已在名单里, 名字在演员库对应多个实体, 挂哪个实体待人指认", None

    async def _single_source_context(
        self, row: CostarRecord, meta: Any, listed: Sequence[str], verdict: CostarIdentity
    ) -> dict[str, Any]:
        """(fork) 与刮削同一口径: 本片有没有官方名单, 这个单一来源的署名有没有认错人 / 曾用名的疑点 (清单 B-23)."""
        keyed = [
            (key, [str(a.get("name") if isinstance(a, Mapping) else a) for a in snap.get("actors") or []])
            for key, snap in current_sources(getattr(meta, "raw", None)).items()
            if isinstance(snap, Mapping) and key.split(":", 1)[0] != NFO_SOURCE
        ]
        titles = [str(snap["title"]) for snap in self._web_snapshots(meta) if snap.get("title")]

        def same(a: str, b: str) -> bool:
            return a == b or bool(name_keys(a) & name_keys(b))

        if (meta.field_sources or {}).get("actors") == NFO_SOURCE:
            # 名单来自旧 NFO: 它不作判定依据, 「名单」改用网上快照里的名字 (不含被判的这个人)
            web = list(dict.fromkeys(n for _, names in keyed for n in names if n))
            ids = await self._repo.actor_ids_by_name([row.name, *web])
            mine = (row.name, *(str(v) for k, v in row.written.items() if not k.startswith("_")))
            listed = [
                n
                for n in web
                if not (any(same(n, m) for m in mine) or (row.name in ids and ids.get(n) == ids[row.name]))
            ]
        live = live_official_lists(current_sources(getattr(meta, "raw", None)))
        official = official_names_by_source(list(live.items()), OFFICIAL_ACTOR_SITES)
        identity = await load_actor_identity(
            self._repo, [row.name, *listed], exclude_metadata_id=row.metadata_id, number=meta.number
        )
        official_listed = has_official_list(official, listed, same)
        doubt = single_source_doubt(row.name, listed, [names for _, names in keyed], identity, same)
        release = str(meta.release) if meta.release else None
        return {
            "official_listed": official_listed,
            "doubt": doubt if not official_listed or verdict is CostarIdentity.UNKNOWN else None,
            "off_era": off_era(identity.get(row.name), release),
            "backing": other_evidence(list(row.written.values()), listed, keyed, official, titles, same),
        }

    @staticmethod
    def _web_snapshots(meta: Any) -> list[Mapping[str, Any]]:
        """现行的网上来源快照 (旧 NFO 不算: 它的标签与标题不是可信证据)."""
        return [
            s
            for key, s in current_sources(getattr(meta, "raw", None)).items()
            if isinstance(s, Mapping) and key.split(":", 1)[0] != NFO_SOURCE
        ]

    async def _ts_signal(self, row: CostarRecord, meta: Any) -> bool:
        """(fork) 与刮削同一口径的个人级变性者 (TS) 信号: 名字带标记 / 来源的演员标记 / 演员库变性者标记 (不含「本片是变性题材」, 见 ``_ts_film``)."""
        marks = [
            m for s in self._web_snapshots(meta) for m in (s.get("placeholder_values") or {}).get("actor_marks", [])
        ]
        names = {row.name, *row.written.values()}
        identity = await load_actor_identity(self._repo, list(names))
        return costar_is_protected(names, identity, marks=marks, texts=[])

    def _ts_film(self, meta: Any) -> bool:
        """(fork) 片级信号: 本片是变性题材 (标签与标题取自网上来源快照); 只挡单一来源补入."""
        snaps = self._web_snapshots(meta)
        return is_trans_film(
            [*(t for s in snaps for t in (s.get("tags") or [])), *(s.get("title") or "" for s in snaps)]
        )

    async def _males(self, names: Sequence[str], meta: Any) -> set[str]:
        """(fork) 名字里按刮削同一口径判为男优的 (``costar_male_names``), 去掉受保护的: 演员库实体带变性者标记 (``performer_flag``)、
        名字带 ``[TS]`` 之类标记、本片是变性题材 (这些人不当男优去掉, 留待审)."""
        males = await self._repo.costar_male_names(list(names))
        if not males:
            return males
        # 与刮削同一个函数, 标签 / 标题 / 演员标记取自现行网上来源快照 (旧 NFO 不作判定依据), 不只看 meta.tags / meta.title
        snaps = self._web_snapshots(meta)
        marks = [m for s in snaps for m in (s.get("placeholder_values") or {}).get("actor_marks", [])]
        texts = [*(t for s in snaps for t in (s.get("tags") or [])), *(s.get("title") or "" for s in snaps)]
        identity = await load_actor_identity(self._repo, list(males))
        return {n for n in males if not costar_is_protected([n], identity, marks=marks, texts=texts)}

    async def _judge_noted_name(
        self, row: CostarRecord, listed: list[str], meta: Any
    ) -> tuple[RejudgeOutcome, str, str | None] | None:
        """(fork, Q213) 待审名字带编辑备注或把几个人连写 (``clean_cast_names`` 会改动它): 现行解析不会再产生这一行.

        清洗后什么都不剩 -> 撤回 (备注不是人); 剩下干净名字的, 都已在名单里 (名单来自网上来源) 或是男性 -> 撤回,
        否则要重算才会换成干净名字: 聚合读快照时也过 ``clean_cast_names`` (旧快照里存的还是带备注的写法), 按缓存重算就够, 不用联网.
        """
        roster = await self._roster().keys()
        with cast_roster_scope(roster):  # (fork) 「・」连写按库里已有演员与名单定拆不拆
            cleaned = clean_cast_names(row.name, known=listed)
        if cleaned == [row.name.strip()]:
            return None
        if not cleaned:
            return RejudgeOutcome.WITHDRAW, "名字是编辑备注 (括号备注 / N人目 / ほか計N名), 不是演员", None
        nfo_only = (meta.field_sources or {}).get("actors") == NFO_SOURCE
        males = await self._males(cleaned, meta)
        keys = [name_keys(n) for n in listed]  # 名单里已有: 写法相同或规范化 (繁简 / 全半角 / 括号别名) 后相同
        if not nfo_only and all(
            name in listed or name in males or any(name_keys(name) & k for k in keys) for name in cleaned
        ):
            return RejudgeOutcome.WITHDRAW, f"名字带备注或连写, 拆出的 {'、'.join(cleaned)} 已在名单里或是男性", None
        return (
            RejudgeOutcome.NEEDS_RESCRAPE,
            f"名字带备注或连写, 按缓存重算后会换成 {'、'.join(cleaned)} (缓存重算不请求站点; 带 only_sites 的重刮仍会去请求)",
            None,
        )

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        """(fork, Q336) 重审撤回是状态变化: 落库后记进演员表改动 (改写原因不算)."""
        before = (
            await self._repo.get_costar_record(verdict.row_id) if verdict.outcome is RejudgeOutcome.WITHDRAW else None
        )
        result = await super().apply(verdict, ctx)
        if not result.applied or before is None:
            return result
        after = await self._repo.get_costar_record(verdict.row_id)
        if after is not None and after.status != before.status:
            transition = CostarTransition(
                record_id=after.id,
                status_before=str(before.status),
                status_after=str(after.status),
                reason_before=before.reason,
                reason_after=after.reason,
                basis=after.basis,
            )
            await self._repo.note_costar_transitions(
                [(after.metadata_id, after.name, transition)],
                reason=Reason.COSTAR_RECOMPUTED,
                trigger=costar_change_trigger("rejudge", TriggerKind.REJUDGE),
                # (fork, Q462) 任务清理后也要查得回当时是哪些站点组
                detail=f"{verdict.reason}；站点组：{'、'.join(after.groups) or '无'}",
            )
        return result

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[CostarRecord], None]:
        from ...db.repo_types import _utcnow

        new_reason = verdict.detail.get("new_reason")

        def mutate(row: CostarRecord) -> None:
            if verdict.outcome is RejudgeOutcome.WITHDRAW:
                row.status = CostarStatus.WITHDRAWN
            else:
                row.reason = new_reason
            row.updated_at = _utcnow()

        return mutate
