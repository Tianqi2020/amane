"""落盘前确认: 影片还有待审项 (字段冲突、演员 / 片商 / 标签写法、打码还原、共演、封面、演员资料未刮削) 时整理前搁置, 待人工处理后放行.

未决项的来源与归拢见 ``db/repos/unresolved.py``; 本模块只做整理用的筛选与说明. 门槛在整理内部判 (同 ``identity_gate``),
已经在队列里的整理任务同样被拦下; 搁置的文件不移动、不写 NFO、不动图片. 每个文件开始整理前现查一次这部片的未决项
(不用任务开始时的快照: 整理很久, 其间刮削可能新记了待审).

时序: 影片刮削完成后才排演员刮削, 刮完这部片的演员资料前, 这部片会因 ``actor_unscraped`` 被搁置. 「刮削过」看
``Actor.last_scraped_at`` (演员刮削结束时写, 成功失败都算, 不靠任务记录). 演员刮削结束后 ``handlers/actor_organize_followup.py``
会给挂着这个演员、还没整理过、上次整理因待审项被挡而现在已放行的影片补排整理 (只补开了自动整理的库, 已有排队中的整理不重复排,
照常受 ``held_types`` 约束); ``actor_scraping.auto_scrape`` 关着时没有人会去刮演员, 这一类不挡.
人工放行 (``organize_gate_overrides``): 放行时记下当时的未决项, 之后当前未决项全在快照里才继续放行, 出现新的就照样挡.
变性 / 伪娘类演员标记 (``performer_flag``) 只是标记, 不进未决项, 不挡落盘.
演员身份未核实 (``actor_unverified``) 同样只是提示: 站点结果没有被采用, 挡着不保护任何东西, 任何配置下都不挡落盘 (``NEVER_GATING_KINDS``);
待审行仍留在 ``actor_field_reviews``, 在演员页的身份核对面板里列出.
演员字段待审 (``actor_field``: 身高 / 三围 / 生日等取值冲突) 同样只是提示: 整理 (落盘) 不写演员的这些字段 (NFO 的演员条目只有名字、角色与头像),
只有推送演员资料 (``ACTOR_PUSH``) 才写进媒体服务器的人物条目 (推送本来就不看这些待审行, 没有挡板), 所以不挡落盘; 审核页与演员页照旧列出, 待用户判定.
"""

from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING

from ..db.models import UnresolvedKind
from ..db.repos.unresolved import UnresolvedItem

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository

KIND_LABEL: dict[UnresolvedKind, str] = {
    UnresolvedKind.NFO_FIELD: "NFO 字段冲突",
    UnresolvedKind.ACTOR_FIELD: "演员字段待审",
    UnresolvedKind.ACTOR_UNVERIFIED: "演员身份未核实",
    UnresolvedKind.ACTOR_UNSCRAPED: "演员资料未刮削",
    UnresolvedKind.FACET_DEDUP: "写法查重",
    UnresolvedKind.TAG_DEDUP: "标签写法查重",
    UnresolvedKind.ACTOR_DUP: "演员重复",
    UnresolvedKind.UNMASK: "打码还原",
    UnresolvedKind.COSTAR: "共演待审",
    UnresolvedKind.IMAGE: "封面待审",
}


NEVER_GATING_KINDS: frozenset[UnresolvedKind] = frozenset({UnresolvedKind.ACTOR_UNVERIFIED, UnresolvedKind.ACTOR_FIELD})
"""只作提示、无论配置怎样都不挡落盘的类别. 写成代码而不是默认配置, 已有的用户配置 (``gate_disabled_kinds`` 是空列表也算) 同样生效."""


def enabled_kinds(hot: HotSettings) -> frozenset[UnresolvedKind]:
    """现在会挡落盘的类别: 全部减去 ``nfo.gate_disabled_kinds`` 与 ``NEVER_GATING_KINDS``; 演员刮削没开自动时演员资料未刮削不挡."""
    disabled = set(hot.nfo.gate_disabled_kinds) | {kind.value for kind in NEVER_GATING_KINDS}
    kinds = {kind for kind in UnresolvedKind if kind.value not in disabled}
    if not hot.actor_scraping.auto_scrape:
        kinds.discard(UnresolvedKind.ACTOR_UNSCRAPED)
    return frozenset(kinds)


async def unresolved_gate(
    repo: Repository, metadata_id: int | None, kinds: frozenset[UnresolvedKind]
) -> list[UnresolvedItem]:
    """这部片挡落盘的未决项 (只算 ``kinds`` 里的类别); 空表示可以整理."""
    if metadata_id is None or not kinds:
        return []
    state = (await repo.organize_gate_states([metadata_id], kinds)).get(metadata_id)
    return state.items if state is not None and state.blocked else []


async def blocked_film_ids(repo: Repository, metadata_ids: Iterable[int], kinds: frozenset[UnresolvedKind]) -> set[int]:
    """这些影片里整理时现在会被搁置的 (有未决项, 且没有被人工放行或放行后又有新的)."""
    if not kinds:
        return set()
    return {m for m, st in (await repo.organize_gate_states(metadata_ids, kinds)).items() if st.blocked}


def describe(held: Iterable[UnresolvedItem]) -> str:
    """类别与条数的一行中文说明, 例 ``NFO 字段冲突×2, 封面待审×1``."""
    counts = Counter(item.kind for item in held)
    return ", ".join(
        f"{KIND_LABEL[kind]}×{n}"
        for kind, n in sorted(counts.items(), key=lambda kv: list(UnresolvedKind).index(kv[0]))
    )
