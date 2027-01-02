"""(fork) 演员的最新艺名: 不只看 sougouwiki 的页面跳转 (页面名多半停在旧名), 先看 avbase 逐部作品与库里影片的署名.

依次 (``decide_current_name``):

0. (用户 12-27, 清单 B-07) 现名之后最新的单人作品署通用短名时不改名, 提现名待审 (``_newer_short_name``). 否则看各个名字在单人作品 (含素人; 合集、多人作品、再版 (``reissue_works``) 不算; 还没发行的预售只用来判重叠) 上的使用时间
   (``name_usage``): 不重叠就取最新的那个名字; 有重叠就不改名, 交人审核 (可能把几个人并成了一个);
   但重叠只由一部单独作品造成、最新的仍是现名时放过, 保持现名不提审核 (用户 12-28, ``lone_overlap_work``). 不看 avbase 有没有给出 ``current_name``, 不看生日.
   要改的名字像旧名重现时保持现名并提现名待审 (``_held_back``, ``CurrentName.doubt``). 现名以外的名字只有一部单人作品、片名里它紧跟在职务或部门词后面时不算 (``_is_role_name``).
   只算展示名与别的来源组页面也记着的全名 (只有 avbase 署过的一次性化名、通用名不算). 单人作品取 avbase 演员页 (``solo_credits``) 与库里影片.
   同一名字相邻两部相隔 ``actor_scraping.name_period_gap_days`` 天 (默认 ``PERIOD_GAP_DAYS``) 以内算同一段; 隔得更久是又用回来, 另算一段. 两个名字的段有交集即重叠.
   要改的新名只有一个发行日上的单人作品、而现名在那之后还有原创作品 (多人原创也算) 时保持现名, 不进审核 (``_one_off_name``);
   现名之后的作品全被判成再版或切片时保持现名并提待审 (``_only_reissues_since``).
   没有单人作品可看, 或展示名一部单人作品都没有 (比不出先后) 时, 按下面各条.
1. avbase 演员页原创单体作品最新一部的署名 (``crawlers/actor/avbase_credits.py``, 结果在 avbase 快照的
   ``current_name`` / ``current_name_basis``), 且这个名字另有一个与 avbase 不同来源组 (``source_group``) 的资料站页面
   (主名 / 现名 / 别名) 或这次的 sougouwiki 结果也记着: 「这个署名是这位演员」只有 avbase 一站说时不采用
   (素人企划给职业演员起的化名, avbase 也归到本人名下). 别站都只把它记作别名, 而至少 ``MIN_MAIN_NAME_GROUPS`` 个来源组的主名
   一致写着另一个名字时也不采用 (``_settled_elsewhere``): 那是她的一个化名, 不是改名.
2. 看原创作品的先后 (``_reassigned``; 快照的 ``original_credits``, 旧快照没有时不走): 更晚的署名多半是合集 / 再版署的旧名, 只有原创作品说明得了方向.
   以展示名 D 最后一部原创为界, 之后的非素人原创只署着一个别的名字 N, 来自至少 ``MIN_NEW_NAME_MAKERS`` 家片商 (一两家可能是厂牌给的化名,
   或两个名字并用), N 不是通用名 / 厂牌化名 / 带年份的写法, 别的来源组的页面也记着它, 就用 N. 素人番号 / 素人片商的作品不算 (D 的界线按全部原创).
   同一部作品的几段、几种片商写法只算一次 (解析端归并, 见 ``avbase_credits``).
   不改的情形: minnano 的主名 (有现名取现名) 与 avbase 的页面主名都还是 D (这两站改名后会更新主名, 别的站常停在旧名); D 与 N 没在同一张已收的页面上
   出现过 (主名、现名、别名或 avbase 作品表署名), 可能是认错了人; D 一部原创都没有, 而 minnano 的主名是 D, 或 avbase 作品表没在合集 / 再版以外
   署过 D、avbase 页面主名也不是 N (D 可能才是刚改的新名);
   比 N 更晚还有认不出是不是原创的作品署着 D, 而 avbase 的页面主名不是 N. avbase 一侧只看页面主名, 不看按作品算出的 ``current_name``.
   别站主名的多少不作依据: 刚改名时多数站写的是旧名.
   排在第 1 条之后: 第 1 条没采用的、第 4 条「展示名是并用名字之一」的都让位给它. 展示名已经是按它改到的名字时停住 (那两站一致写着另一个名字时除外).
3. avbase 看过作品却定不下 (没有原创作品 / 两个名字并用)、或署名没通过第 1 条的核对时: minnano 与 avbase 的主名是同一写法就用它.
   avbase 快照没看过作品 (旧格式, 没有 ``current_name_basis``) 时不走这条: 主名可能早已改过, 不能用旧快照把已经按作品定下的名字改回去
   (这样的存量由 ``handlers/actor_site_backfill.py::queue_avbase_credit_backfill`` 排 avbase 重刮补齐, 补齐后再按本规则定名).
   这条有两道护栏 (调用方传入当前展示名 ``display`` 时生效): 展示名要出现在两站任一页面的别名里 (证明是同一个人改的名, 不是两个人);
   官方出演者栏 (DMM) 现在仍署着展示名的不改 (影片署名还在用这个名字, 归官方署名的规则 ``official_cast.decide_official_name`` 管).
   展示名本身就是这个一致的主名时不用护栏 (结果就是不改): 护栏不能把「已经是现艺名」判成不通过再退到第 4 条改回旧名,
   否则每重算一遍来回翻 (审计 P2: 结果不能以当前展示名为输入翻转).
4. avbase 说两个名字并用 (``avbase_credits.parallel_names``) 时只在这几个名字里定 (``_among_parallel``), 后面几条不再看: 库里的影片只是她作品的一小部分,
   资料站主名与 sougouwiki 页面名也常停在其中一个. 展示名就在其中的不改, 除非最近一部署的是另一个名字, 且官方括号或第 6 条也认它 (最近一部可能只是一次性的名字).
5. 库里影片的署名 (``film_name_credits.newest_credit``): 官方把旧名写在新名后面的括号里, 或最近的署名明显晚于别的名字的最近一次署名.
   要能证明它比当前展示名与 sougouwiki 页面名都新; 那个名字没在库里影片上署过的 (可能更晚才改) 不走这条.
   不把全名展示名换成通用名 (``is_generic_name``): 多人共用, 认不出是谁.
6. minnano 与另一个来源组的资料站主名是同一写法 (第 3 条的护栏照查): avbase 按展示名找到了另一位 / 没有结果时靠它.
   两站的主名也会停在旧名, 所以排在能看出先后的依据之后; avbase 快照没看过作品时同第 3 条, 不走.
7. avbase 的署名因别站主名一致而没采用 (第 1 条), 或 avbase 自己判为厂牌化名 (只出现在一个厂牌的番号上, ``label_alias``) 而按同一口径
   别站主名一致写着另一个名字, 展示名却正是这个署名 (或已经是那个主名) 时, 用那个主名.
8. sougouwiki 页面跳转到的页面名 (``ActorMetadata.current_name``).

第 3、6、7、8 条的名字还要过作品表这一关 (``_is_outdated``): avbase 演员页第 1 页一次都没署过它、却署过展示名的不采用;
它最近一部非合集作品比展示名的早的, 要拿它当主名的来源组更多才采用 (展示名已判为化名时不比日期).

第 4、5、7 条与作品表这一关以当前展示名为输入, 不会来回翻 (第 2 条改到新名后仍停在新名), 但换了展示名后护栏的结论会变, 一遍不一定到头: ``settle_current_name`` 拿定出的名字
当展示名接着算, 到不动为止 (至多 ``MAX_SETTLE_ROUNDS`` 遍, 还在变就记警告、保留原名).
按新名再算出现使用时间重叠的, 不改名, 提现名待审.

只凭生日认回来的旧名页面 (``fill_only``) 照样作依据 (第 1 条的核对、第 3、6 条), 但不算「别站主名」的一票: 它的主名本来就可能是旧名.

纯函数, 不读库. 调用方: ``handlers/actor_stage_name.py::StageNameUpdater.latest_name``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial

import structlog

from ..crawlers.actor import ActorMetadata
from ..crawlers.actor.avbase_credits import label_alias, parallel_names
from ..crawlers.parsing import fold_number
from ..enums import SiteName
from ..parsing.actor_name import year_marked_base
from ..utils.jp_variants import to_standard
from ..utils.name_key import match_key
from .actor_identity import source_group
from .content_retype import is_amateur_label
from .film_name_credits import NameCredit, newest_credit
from .identity import norm_person_name
from .name_strength import is_generic_name
from .reissue_works import WorkIndex

__all__ = [
    "AMATEUR_MAKER_WORDS",
    "LATER_MARK",
    "MAX_SETTLE_ROUNDS",
    "ONE_OFF_MARK",
    "PERIOD_GAP_DAYS",
    "SOUGOUWIKI_BASIS",
    "CurrentName",
    "NamePeriod",
    "decide_current_name",
    "lone_overlap_work",
    "may_have_newer_name",
    "name_usage",
    "overlapping_periods",
    "settle_current_name",
]

logger = structlog.get_logger(__name__)

MAX_SETTLE_ROUNDS = 5

SOUGOUWIKI_BASIS = "sougouwiki 记载的最新艺名"

ONE_OFF_MARK = "这一次单人作品, 现名"
"""``_one_off_name`` 保持现名的依据里的固定字样 (规则重跑按它挑人)."""

MIN_MAIN_NAME_GROUPS = 2
"""这么多个来源组 (不含 avbase 一组) 的主名一致, 才足以否定 avbase 的署名."""

MIN_NEW_NAME_MAKERS = 3
"""第 2 条: 界线之后署新名的原创来自这么多家片商, 才算改名 (一两家可能是厂牌给的化名)."""

AMATEUR_MAKER_WORDS = (
    "素人",
    "しろうと",
    "シロウト",
    "シロート",
    "ナンパ",
    "人妻",
    "ワイフ",
    "エステ",
    "同人",
    "個撮",
    "投稿",
    "ハメ撮り",
    "はめまん",
    "エチチ",
    "S-CUTE",
    "GENEKI",
)
"""片商名含这些的是素人片: 给职业演员起一次性化名, 第 2 条里不算改署."""


PERIOD_GAP_DAYS = 365
"""第 0 条: 同一名字相邻两部单人作品相隔这么多天以内算连续在用; 更久之后又署上的另算一段."""


_ROLE_WORDS = (
    r"(?:(?:制作|製作|宣伝|営業|総務|人事|経理)部|社員|課|係)[\s・:：]*"
    r"(?:(?:中途|新卒|新人|入社)?(?:[0-9０-９一二三四五六七八九十]+年目)?の?[\s・:：]*)?"  # 「営業部 中途1年目 ○○」
)
"""第 0 条: 片名里后面直接接人名的职务 / 部门词."""


@dataclass(frozen=True)
class CurrentName:
    name: str
    basis: str
    """依据, 写进改名 / 合并的审核记录."""
    doubt: str = ""
    """非空: 本来要改名但拿不准, ``name`` 是保持的现名; 由 ``handlers/actor_name_overlap.py`` 按它提现名待审."""
    other: str = ""
    """``doubt`` 说的另一个名字."""


@dataclass(frozen=True)
class NamePeriod:
    """一个名字连续在用的一段 (按单人作品)."""

    name: str
    first: str
    first_number: str
    last: str
    last_number: str
    numbers: tuple[str, ...] = ()

    def describe(self) -> str:
        if self.first_number == self.last_number:
            return f"「{self.name}」{self.first} ({self.first_number})"
        return f"「{self.name}」{self.first} ({self.first_number}) 至 {self.last} ({self.last_number})"


def name_usage(
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    display: str = "",
    credits: Sequence[NameCredit] = (),
    works_index: WorkIndex | None = None,
    today: date | None = None,
    presales: bool = False,
    without: str = "",
    short_names: bool = False,
) -> list[NamePeriod]:
    """第 0 条: 各个名字在单人作品上的使用时间段, 按开始日期排; 参数同 ``decide_current_name``.

    ``presales``: 把还没发行的预售也算上. 预售说明这个名字还在用, 只用来判重叠; 定最新的名字时不算.
    ``without``: 当这部作品不存在 (``lone_overlap_work`` 用). ``short_names``: 通用短名 (``is_generic_name``) 也算段 (``_newer_short_name`` 用)."""
    avbase = snapshots.get(str(SiteName.AVBASE))
    found: list[tuple[str, str, str]] = []  # (名字, 日期, 番号)
    released = {fold_number(film.number): film.release.isoformat() for film in credits}
    if avbase is not None:
        found.extend(
            (name, day, number)
            for name, listed in avbase.solo_credits.items()
            for day, number, *parents in listed
            # 收录它的作品在库里、发售得不比它晚: 从那部切出来的再版, 署名是那部当时的
            if not any(released.get(fold_number(p), "9999") < day for p in parents)
        )
    found.extend((film.name, film.release.isoformat(), film.number) for film in credits if film.solo and film.name)
    if works_index is not None:
        # 重新上架的旧片按最早的发行日期算
        found = [(name, _first_day(works_index, number, day), number) for name, day, number in found]
        # 切片本身不算; 母片只查得到日期的, 署名按母片的日期算
        found.extend(
            (name, source[1].isoformat(), source[0])
            for name, _, number in list(found)
            if works_index.reissue(number) is not None and (source := works_index.source_work(number)) is not None
        )
    until = "9999" if presales else (today or datetime.now(tz=UTC).date()).isoformat()
    found = [
        item
        for item in found
        if item[1] <= until
        and item[2] != without
        and (
            works_index is None
            or (works_index.reissue(item[2]) is None and _PACK_TITLE.search(works_index.title(item[2])) is None)
        )
    ]
    shown = _usage_key(display)
    known: dict[str, bool] = {}
    works: defaultdict[str, set[tuple[str, str]]] = defaultdict(set)
    written: dict[str, tuple[str, str]] = {}  # 比对键 -> (最近一次署的日期, 写法)
    for name, day, number in found:
        key = _usage_key(name)
        if key not in known:
            known[key] = key == shown or (
                (short_names or not is_generic_name(name)) and _vouching_site(name, snapshots, sougouwiki) is not None
            )
        if not known[key]:
            continue
        works[key].add((day, number))
        written[key] = max(written.get(key, ("", "")), (day, year_marked_base(name) or name))
    gap = works_index.period_gap_days if works_index is not None else PERIOD_GAP_DAYS
    periods: list[NamePeriod] = []
    for key, listed in works.items():
        if key != shown and works_index is not None and len(listed) == 1:
            ((_, number),) = listed
            if _is_role_name(written[key][1], works_index.title(number)):
                continue  # 唯一一部单人作品的片名把它写成职务名, 不作新名依据
        run: list[tuple[str, str]] = []
        for day, number in sorted(listed):
            if run and (date.fromisoformat(day) - date.fromisoformat(run[-1][0])).days > gap:
                periods.append(_period(written[key][1], run))
                run = []
            run.append((day, number))
        periods.append(_period(written[key][1], run))
    return sorted(periods, key=lambda p: (p.first, p.last, p.name))


SHORT_NAME_MARK = "短名多人共用"
"""现名待审理由里认这一类的字样 (规则登记按它挑演员)."""


def _newer_short_name(
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    display: str,
    credits: Sequence[NameCredit],
    works_index: WorkIndex | None,
) -> CurrentName | None:
    """(fork) 现名之后最新的单人作品署的是通用短名 (罗马字 / 只有名; 别的来源组页面也记着): 第 0 条不拿短名比先后, 但不能当没看见.
    程序核不了是不是同一个人 (清单 B-08), 保持现名并提现名待审 (清单 B-07). 短名只是现名的一部分 (只写名) 不算."""
    shown = _usage_key(display)
    if not shown:
        return None
    periods = name_usage(snapshots, sougouwiki, display, credits, works_index, short_names=True)
    others = [p for p in periods if _usage_key(p.name) != shown]
    if not others:
        return None
    newest = max(others, key=lambda p: p.last)
    if not is_generic_name(newest.name) or _usage_key(newest.name) in shown:
        return None
    original = _last_original(snapshots, display, works_index)
    mine = max(
        [p.last for p in periods if _usage_key(p.name) == shown] + ([original[0]] if original else []), default=""
    )
    if newest.last <= mine:
        return None
    doubt = (
        f"现名「{display}」之后的单人作品署短名「{newest.name}」({newest.describe()}), "
        f"{SHORT_NAME_MARK}, 程序核不了是不是同一个人, 没有改名"
    )
    return CurrentName(display, doubt, doubt, newest.name)


def _first_day(works_index: WorkIndex, number: str, day: str) -> str:
    return works_index.first_released(number, date.fromisoformat(day)).isoformat()


def _is_role_name(name: str, title: str) -> bool:
    """片名里 ``name`` 紧跟在职务或部门词后面 (「制作部 ○○」): 是给出演者安的员工名, 不是艺名."""
    return re.search(_ROLE_WORDS + re.escape(name), title) is not None


def _period(name: str, run: Sequence[tuple[str, str]]) -> NamePeriod:
    return NamePeriod(name, *run[0], *run[-1], tuple(number for _, number in run))


def overlapping_periods(periods: Sequence[NamePeriod]) -> list[tuple[NamePeriod, NamePeriod]]:
    """时间有交集的两段 (不同的名字)."""
    return [
        (a, b)
        for i, a in enumerate(periods)
        for b in periods[i + 1 :]
        if _usage_key(a.name) != _usage_key(b.name) and a.first <= b.last and b.first <= a.last
    ]


def lone_overlap_work(
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    display: str,
    credits: Sequence[NameCredit] = (),
    works_index: WorkIndex | None = None,
) -> str | None:
    """重叠只由一部单独作品造成时返回它的番号 (用户 12-28: 放过, 不进审核, 保持现名), 否则 ``None``. 参数同 ``name_usage``.

    要同时成立: 最新一段的名字是现名; 有重叠; 不在最新段里的作品中, 去掉它就没有任何重叠的只有唯一一部, 而它单独成一段."""
    usage = partial(name_usage, snapshots, sougouwiki, display, credits, works_index)
    everything, current = usage(presales=True), usage()
    pairs = overlapping_periods(everything)
    if not pairs or not current:
        return None
    newest = max(current, key=lambda p: p.last)
    if _usage_key(newest.name) != _usage_key(display):
        return None
    numbers = {n for pair in pairs for p in pair for n in p.numbers} - set(newest.numbers)
    fixes = [n for n in numbers if not overlapping_periods(usage(presales=True, without=n))]
    if len(fixes) != 1 or not any(p.numbers == (fixes[0],) for p in everything):
        return None
    return fixes[0]


def _usage_key(name: str) -> str:
    return _reading_key(year_marked_base(name) or name)


def _latest_in_use(
    periods: Sequence[NamePeriod],
    display: str,
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    credits: Sequence[NameCredit],
    works_index: WorkIndex | None,
    fill_only: Collection[str] = (),
) -> CurrentName | None:
    """第 0 条的结论 (``periods`` 已知互不重叠): 最新的名字; 没有单人作品时 ``None``. 展示名没有单人作品不挡改名 (清单 B-07, D1248
    的「只算单人作品」只管时间重叠), 但要新名最近的单人作品比展示名最近的非再版原创或库里署名作品晚; 展示名一部这样的作品都查不到时,
    能找到的最近一部作品就是新名那部."""
    if not periods:
        return None
    newest = max(periods, key=lambda p: p.last)
    shown, key = _usage_key(display), _usage_key(newest.name)
    if shown and key != shown and (kept := _one_off_name(periods, newest, display, snapshots, works_index)):
        return kept
    unsolo = shown and key != shown and not any(_usage_key(p.name) == shown for p in periods)
    if unsolo and newest.last <= _last_dated(snapshots, display, credits, works_index):
        return None
    if (
        shown
        and key != shown
        and (held := _held_back(newest, display, snapshots, sougouwiki, credits, works_index)) is not None
    ):
        logger.info("actor stage name held back", display=display, newest=newest.name, reason=held)
        mine = max((p for p in periods if _usage_key(p.name) == shown), key=lambda p: p.last, default=None)
        shown_last = (
            f"现名「{display}」最近的单人作品 {mine.last} ({mine.last_number})"
            if mine is not None
            else f"现名「{display}」没有单人作品, 最近的作品 {_last_dated(snapshots, display, credits, works_index) or '查不到'}"
        )
        doubt = f"{held}. 「{newest.name}」最近的单人作品 {newest.last} ({newest.last_number}), {shown_last}"
        return CurrentName(display, held, doubt, newest.name)
    if shown and key != shown and (kept := _later_original(newest, display, snapshots, works_index)) is not None:
        return kept
    if shown and key != shown:  # (fork) 新名只有一个独立来源时保持现名
        lacking = second_source_missing(newest.name, display, snapshots, sougouwiki, credits, works_index, fill_only)
        if lacking is not None:
            return CurrentName(display, lacking)
    earlier = "; ".join(p.describe() for p in periods if p != newest)
    basis = f"单人作品 (含素人) 上各名字的使用时间不重叠, 最新的是 {newest.describe()}"
    return CurrentName(display if key == shown else newest.name, f"{basis}; 此前: {earlier}" if earlier else basis)


_PACK_TITLE = re.compile(r"【[^】]*パック[^】]*】|特別編集")
"""片名带「【…パック…】」标签的是合辑, 带「特別編集」的是旧素材再编辑, 都不算原创署名."""
_NOT_A_NAME_SOURCE = frozenset({str(SiteName.GFRIENDS), "local_nfo"})
"""图片源和旧 NFO 的页名不是独立的资料来源."""
LATER_MARK = "最晚作品之后还有原创"
"""现名在新名之后还有原创时依据里带的标记 (重算挑人用)."""


def _one_off_name(
    periods: Sequence[NamePeriod],
    newest: NamePeriod,
    display: str,
    snapshots: Mapping[str, ActorMetadata],
    works_index: WorkIndex | None,
) -> CurrentName | None:
    """第 0 条: 定「最近一部」时, 展示名署在原创作品上的日期 (多人原创也算; 合集、总集编、再版、切片不算) 计入现名的使用期.
    要改的新名只有一个发行日上的单人作品 (一部, 或同日几部), 而现名在那之后还有原创: 新名落在现名使用期以内, 与 ``lone_overlap_work``
    同一口径保持现名, 不进审核.
    现名之后的作品全被判成再版或切片时见 ``_only_reissues_since``."""
    days = _release_days(periods, newest.name, snapshots, works_index)
    if len(days) != 1:
        return None
    ((day, number),) = days.items()
    later = _last_original(snapshots, display, works_index)
    if later is None or later[0] <= day:
        return _only_reissues_since(newest.name, day, number, display, snapshots, works_index)
    basis = (
        f"「{newest.name}」只有 {day} ({number}) {ONE_OFF_MARK}「{display}」之后还有原创作品 "
        f"{later[0]} ({later[1]}), 保持现名"
    )
    return CurrentName(display, basis)


def _later_original(
    newest: NamePeriod, display: str, snapshots: Mapping[str, ActorMetadata], works_index: WorkIndex | None
) -> CurrentName | None:
    """第 0 条改名前: 现名在新名最晚作品之后还有原创 (多人也算) 时保持现名提待审, 写明是哪一部
    (多人作品的前缀里合集多, 是不是新拍的核不了, 由人定)."""
    last = max([newest.last, *(day for day, _ in _originals(snapshots, newest.name, works_index))])
    later = _last_original(snapshots, display, works_index)
    if later is None or later[0] <= last:
        return None
    held = f"保持现名「{display}」: 在「{newest.name}」{LATER_MARK}署「{display}」"
    doubt = f"{held}: {later[0]} {later[1]}. 「{newest.name}」最晚作品 {last}"
    return CurrentName(display, held, doubt, newest.name)


def _release_days(
    periods: Sequence[NamePeriod], name: str, snapshots: Mapping[str, ActorMetadata], works_index: WorkIndex | None
) -> dict[str, str]:
    """署 ``name`` 的原创作品的发行日 (每天记一个番号): 单人作品各段的首末, 加 avbase 作品表里的原创 (多人也算). 收录了其中另一部的合集不另算."""
    key = _usage_key(name)
    found = {
        (day, number)
        for p in periods
        if _usage_key(p.name) == key
        for day, number in ((p.first, p.first_number), (p.last, p.last_number))
    }
    found.update((day, number) for day, number in _originals(snapshots, name, works_index))
    if works_index is None:
        return dict(sorted(found))
    numbers = {fold_number(number) for _, number in found}
    return dict(sorted(f for f in found if not works_index.contained(f[1]) & (numbers - {fold_number(f[1])})))


def _only_reissues_since(
    name: str,
    day: str,
    number: str,
    display: str,
    snapshots: Mapping[str, ActorMetadata],
    works_index: WorkIndex | None,
) -> CurrentName | None:
    """同上, 新名只署过一次, 现名在那之后还有作品但全被判成再版或切片: 「算不算再版」决定哪个名字更新, 拿不准, 保持现名提待审,
    写明是哪几部、各判成什么 (别的名字在那之后被判掉的作品一并写上). 合辑不算. 现名之后没有这种作品时 ``None``."""
    mine = _judged_since(day, display, snapshots, works_index)
    if not mine:
        return None
    held = (
        f"保持现名「{display}」: 「{name}」只有 {day} ({number}) {ONE_OFF_MARK}「{display}」"
        "之后的作品都被判成再版或切片, 拿不准哪个名字更新"
    )
    doubt = f"{held}. 「{display}」: {'; '.join(mine)}"
    avbase = snapshots[str(SiteName.AVBASE)]
    skip = {_usage_key(display), _usage_key(name)}
    for other in dict.fromkeys([*avbase.solo_credits, *avbase.original_credits]):
        if _usage_key(other) in skip or is_generic_name(other):
            continue
        skip.add(_usage_key(other))
        if found := _judged_since(day, other, snapshots, works_index):
            doubt += f". 另有「{other}」可能更新: {'; '.join(found)}"
    return CurrentName(display, held, doubt, name)


def _judged_since(
    since: str, name: str, snapshots: Mapping[str, ActorMetadata], works_index: WorkIndex | None
) -> list[str]:
    """avbase 作品表里署着 ``name``、发行在 ``since`` 之后、被判成再版 / 切片 / 重新上架的已发行作品: ``日期 番号 (判定)``."""
    avbase = snapshots.get(str(SiteName.AVBASE))
    if avbase is None or works_index is None:
        return []
    key, today = _usage_key(name), datetime.now(tz=UTC).date().isoformat()
    listed = [
        (day, number)
        for table in (avbase.solo_credits, avbase.original_credits)
        for credited, rows in table.items()
        if _usage_key(credited) == key
        # 两张表的行不一样长: 单人作品 [日期, 番号, ...], 原创作品 [日期, 片商, 番号]
        for day, number in ((row[0], row[1] if table is avbase.solo_credits else row[2]) for row in rows)
    ]
    found: list[str] = []
    for day, number in sorted(set(listed)):
        if not since < day <= today:
            continue
        first = _first_day(works_index, number, day)
        why = works_index.reissue(number) or (f"重新上架, 最早 {first} 发行" if first < day else "")
        if why:
            found.append(f"{day} {number} ({why})")
    return found


def _last_original(
    snapshots: Mapping[str, ActorMetadata], display: str, works_index: WorkIndex | None
) -> tuple[str, str] | None:
    """avbase 作品表里署着 ``display`` 的最近一部已发行原创 ``(日期, 番号)``; 没有时 ``None``."""
    return max(_originals(snapshots, display, works_index), default=None)


def _last_dated(
    snapshots: Mapping[str, ActorMetadata], name: str, credits: Sequence[NameCredit], works_index: WorkIndex | None
) -> str:
    """署着 ``name`` 的最近一部非再版作品 (avbase 原创作品表与库里影片署名, 多人也算) 的日期; 查不到时空串."""
    key, today = _usage_key(name), datetime.now(tz=UTC).date().isoformat()
    days = [day for day, _ in _originals(snapshots, name, works_index)]
    days.extend(
        film.release.isoformat()
        for film in credits
        if film.name
        and _usage_key(film.name) == key
        and (works_index is None or works_index.reissue(film.number) is None)
    )
    return max((day for day in days if day <= today), default="")


def _originals(
    snapshots: Mapping[str, ActorMetadata], name: str, works_index: WorkIndex | None
) -> list[tuple[str, str]]:
    """avbase 作品表里署着 ``name`` 的已发行原创 ``(日期, 番号)``, 不含再版与合辑."""
    avbase = snapshots.get(str(SiteName.AVBASE))
    if avbase is None:
        return []
    key, today = _usage_key(name), datetime.now(tz=UTC).date().isoformat()
    found = [
        (day if works_index is None else _first_day(works_index, number, day), number)
        for credited, listed in avbase.original_credits.items()
        if _usage_key(credited) == key
        for day, _, number in listed
        if works_index is None
        or (works_index.reissue(number) is None and _PACK_TITLE.search(works_index.title(number)) is None)
    ]
    return [item for item in found if item[0] <= today]


def _held_back(
    newest: NamePeriod,
    display: str,
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    credits: Sequence[NameCredit],
    works_index: WorkIndex | None,
) -> str | None:
    """第 0 条改名前的两道保护: 新名比现名更早用过 (不论几家片商用着); 或新名最近这一段只有一家片商, 又与现名写法相近.
    返回保持现名的理由."""
    if works_index is None:
        return None
    # 没写片商的作品按番号前缀算一家
    makers = {works_index.maker(n) or n.rpartition("-")[0] or n for n in newest.numbers}
    where = f"「{newest.name}」最近一段 ({newest.first} 至 {newest.last}) "
    where += f"只有 {next(iter(makers))} 一家片商" if len(makers) == 1 else f"有 {len(makers)} 家片商"
    older = _older_than(newest.name, display, snapshots, sougouwiki, credits, works_index)
    if older:
        return f"保持现名「{display}」: {where}, {older}, 像旧片或片商沿用旧名, 不是改名"
    if len(makers) == 1 and _spelled_alike(newest.name, display):
        return f"保持现名「{display}」: {where}, 与现名写法相近, 不当改名"
    return None


def _spelled_alike(first: str, second: str) -> bool:
    """两个名字开头或结尾有两个字以上相同."""
    a, b = _usage_key(first), _usage_key(second)
    return len(a) > 2 and len(b) > 2 and (a[:2] == b[:2] or a[-2:] == b[-2:])


def _older_than(
    name: str,
    display: str,
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    credits: Sequence[NameCredit],
    works_index: WorkIndex,
) -> str:
    """``name`` 比现名 ``display`` 更早用过的依据; 没有时空串. DMM 编号只用来决定要不要保护."""
    new, old = _usage_key(name), _usage_key(display)
    avbase = snapshots.get(str(SiteName.AVBASE))
    first: dict[str, str] = {}
    dated = [(film.name, film.release.isoformat(), film.number) for film in credits if film.name]
    if avbase is not None:
        # 两张表的行不一样长: 单人作品 [日期, 番号, ...母作品], 原创作品 [日期, 片商, 番号]
        dated.extend((c, day, number) for c, listed in avbase.solo_credits.items() for day, number, *_ in listed)
        dated.extend((c, day, number) for c, listed in avbase.original_credits.items() for day, _, number in listed)
        ids = {_usage_key(n): int(i) for n, i in avbase.name_ids.items() if i.isdigit()}
        if new in ids and old in ids and ids[new] < ids[old]:
            return f"它的 DMM 女优编号 ({ids[new]}) 比现名 ({ids[old]}) 早"
    for credited, written, number in dated:
        key, day = _usage_key(credited), _first_day(works_index, number, written)
        first[key] = min(first.get(key, day), day)
    if new in first and old in first and first[new] < first[old]:
        return f"它在 {first[new]} 就署过, 早于现名最早的 {first[old]}"
    pages = [*snapshots.items(), *([(str(SiteName.SOUGOUWIKI), sougouwiki)] if sougouwiki is not None else [])]
    for site, meta in pages:
        # 旧 NFO 的简介也不能用来否掉别的来源给的名字: 那同样是拿它当依据 (用户 12-19)
        if site not in _NOT_A_NAME_SOURCE and _renamed_to(meta.overview or "", display, name):
            return f"{site} 的简介写着后来改名「{display}」"
    return ""


def _renamed_to(overview: str, display: str, other: str) -> bool:
    """简介提到 ``other``, 之后写着改名为 ``display`` (之后没再写改名为 ``other``)."""

    def said(name: str) -> int:
        """最后一处「改名为 ``name``」的位置; 没有时 -1."""
        pattern = f"「{re.escape(name)}」に(?:再)?改名|改名(?:为|為)[「“]?{re.escape(name)}"
        return max((m.start() for m in re.finditer(pattern, overview)), default=-1)

    renamed = said(display)
    return 0 <= overview.find(other) < renamed and said(other) < renamed


def settle_current_name(
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    display: str = "",
    official_names: Sequence[str] = (),
    credits: Sequence[NameCredit] = (),
    fill_only: Collection[str] = (),
    works_index: WorkIndex | None = None,
) -> CurrentName | None:
    """``decide_current_name`` 算到名字不动为止, 返回停下来的名字与改到它时的依据; 到上限还在变返回 ``None`` (不改名). 参数同它.

    改到新名后再算出现使用时间重叠时不改名: 返回现名, ``doubt`` 写明两个名字与重叠的时间段."""
    name, result = display, None
    for _ in range(MAX_SETTLE_ROUNDS):
        step = decide_current_name(snapshots, sougouwiki, name, official_names, credits, fill_only, works_index)
        if step is None and result is not None and display:
            periods = name_usage(snapshots, sougouwiki, name, credits, works_index, presales=True)
            pairs = overlapping_periods(periods)
            if pairs and lone_overlap_work(snapshots, sougouwiki, name, credits, works_index) is None:
                why = "; ".join(f"{a.describe()} 与 {b.describe()} 重叠" for a, b in pairs)
                doubt = (
                    f"按单人作品要从「{display}」改成「{name}」, 但按新名再算几个名字的使用时间重叠, 没有改名: {why}"
                )
                return CurrentName(display, doubt, doubt, name)
        if step is None or (result is not None and same_name(step.name, name)):
            return result
        if same_name(step.name, name):
            return step
        name, result = step.name, step
    logger.warning("actor stage name did not settle, keeping the current name", display=display, last=name)
    return None


def same_name(new: str, shown: str) -> bool:
    """改名那一步当作没改的几种写法 (与 ``StageNameUpdater.apply`` 同一口径): 比对键 / 新旧字体相同, 或只多了年份括号."""
    return (
        match_key(new) == match_key(shown) or to_standard(new) == to_standard(shown) or year_marked_base(new) == shown
    )


def rename_unsupported(
    name: str,
    original: str,
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    credits: Sequence[NameCredit] = (),
    works_index: WorkIndex | None = None,
    fill_only: Collection[str] = (),
) -> str | None:
    """(fork, B-07) 已经从 ``original`` 改成 ``name`` 的现名说得出哪里错时给出理由: 缺第二个独立来源; 或它比原名更早用过,
    且按发行日期最近一部单人原创 (不计再发行、合集) 署的不是它 (不晚于原名的最近一部; 否则是回到旧名).
    说不出错处的 (只是按现行规则从原名推不出它) 返回 ``None``, 不撤. 来源口径与正向规则一样 (带 sougouwiki)."""
    missing = second_source_missing(name, original, snapshots, sougouwiki, credits, works_index, fill_only)
    if missing or works_index is None:
        return missing
    older = _older_than(name, original, snapshots, sougouwiki, credits, works_index)
    if not older:
        return None
    last: dict[str, str] = {}
    for period in name_usage(snapshots, sougouwiki, original, credits, works_index):
        key = _usage_key(period.name)
        last[key] = max(last.get(key, ""), period.last)
    mine, theirs = last.get(_usage_key(name), ""), last.get(_usage_key(original), "")
    if not theirs or mine > theirs:
        return None
    return (
        f"「{name}」比原名「{original}」更早用过 ({older}), 按发行日期最近一部单人原创署的是原名 "
        f"({theirs}; 现名 {mine or '没有'})"
    )


def second_source_missing(
    name: str,
    display: str,
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    credits: Sequence[NameCredit] = (),
    works_index: WorkIndex | None = None,
    fill_only: Collection[str] = (),
) -> str | None:
    """(fork, 用户 12-19「多源交叉核对, 只有一个独立来源的不采用」) 把展示名 ``display`` 换成 ``name`` 还差第二个独立来源时给出理由.

    够数: 至少两个来源组的资料页主名或现名是它; 或它在至少两个片商 (查不到片商的按番号前缀) 的单人作品上署过
    (再版、合集不算); 或只在一个片商署过 (作品署名算一个来源), 另有至少一个资料页主名或现名是它.
    图片源、``fill_only`` 里只填空的页不算票."""
    key, shown = _usage_key(name), _usage_key(display)
    if not shown or key == shown or to_standard(name) == to_standard(display):
        return None
    pages = [*snapshots.items()]
    if sougouwiki is not None:
        pages.append((str(SiteName.SOUGOUWIKI), sougouwiki))
    mains: defaultdict[str, set[str]] = defaultdict(set)
    for site, meta in pages:
        if site not in _NOT_A_NAME_SOURCE and site not in fill_only and (main := _main_name(meta)):
            mains[_usage_key(main)].add(source_group(site))
    if len(mains[key]) >= 2:
        return None
    periods = name_usage(snapshots, sougouwiki, display, credits, works_index)
    makers = {
        (works_index.maker(n) if works_index is not None else "") or n.split("-")[0].upper()
        for p in periods
        if _usage_key(p.name) == key
        for n in p.numbers
    }
    if len(makers) >= 2 or (makers and mains[key]):
        return None
    return (
        f"「{name}」只有一个独立来源 (单人作品片商 {len(makers)} 个, 资料页主名 {len(mains[key])} 组), "
        f"不足以换掉现名「{display}」, 只作别名"
    )


def decide_current_name(
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    display: str = "",
    official_names: Sequence[str] = (),
    credits: Sequence[NameCredit] = (),
    fill_only: Collection[str] = (),
    works_index: WorkIndex | None = None,
) -> CurrentName | None:
    """按模块说明的顺序定最新艺名; ``snapshots``: 可信的站点快照 (站 -> 快照, 不含 sougouwiki), ``sougouwiki``: 这次的 sougouwiki 结果.

    ``display`` / ``official_names``: 当前展示名与官方出演者栏给这位演员署过的名字 (含括号里的写法), 用于第 3、6 条的两道护栏; ``display`` 为空不查.
    ``credits``: 库里影片对她的署名 (第 4、5 条); ``fill_only``: 不算主名票数的站."""
    if overlapping_periods(name_usage(snapshots, sougouwiki, display, credits, works_index, presales=True)):
        lone = lone_overlap_work(snapshots, sougouwiki, display, credits, works_index)
        if lone is None:
            return None  # 第 0 条: 时间重叠, 不改名, 由 ``handlers/actor_name_overlap.py`` 提待审
        return CurrentName(display, f"使用时间重叠只由一部单独作品 ({lone}) 造成, 最新的仍是现名, 保持现名")
    if (short := _newer_short_name(snapshots, sougouwiki, display, credits, works_index)) is not None:
        return short
    periods = name_usage(snapshots, sougouwiki, display, credits, works_index)
    if (in_use := _latest_in_use(periods, display, snapshots, sougouwiki, credits, works_index, fill_only)) is not None:
        return in_use
    avbase = snapshots.get(str(SiteName.AVBASE))
    denied = label_alias(avbase.current_name_basis) if avbase is not None else ""
    mains = _main_names(snapshots, sougouwiki, fill_only)
    settled: str | None = None
    if avbase is not None and avbase.current_name_basis:
        reason = avbase.current_name_basis
        if avbase.current_name:
            site = _vouching_site(avbase.current_name, snapshots, sougouwiki)
            settled = _settled_elsewhere(avbase, avbase.current_name, snapshots, sougouwiki, fill_only)
            if site is not None and settled is None:
                return CurrentName(avbase.current_name, f"{reason}, {site} 也记着这个名字")
            reason = f"avbase 署名「{avbase.current_name}」" + (
                "别的资料站都没记载" if site is None else f"别的资料站只记作别名, 主名多是「{settled}」"
            )
            denied = avbase.current_name
        elif denied:  # 厂牌化名: avbase 没给现名, 照样看别站是否一致写着另一个主名 (第 7 条)
            settled = _settled_elsewhere(avbase, denied, snapshots, sougouwiki, fill_only)
        if (moved := _reassigned(avbase, snapshots, sougouwiki, display)) is not None:
            return moved
        minnano = snapshots.get(str(SiteName.MINNANO))
        if (
            minnano is not None
            and minnano.name
            and avbase.name
            and match_key(minnano.name) == match_key(avbase.name)
            and _main_name_is_safe(display, official_names, minnano, avbase)
            and not _is_outdated(avbase.name, display, avbase, denied, mains)
        ):
            return CurrentName(avbase.name, f"minnano 与 avbase 的主名一致 ({reason})")
        if (among := _among_parallel(avbase, snapshots, display, official_names, credits)) is not None:
            return among
    current = (sougouwiki.current_name or "").strip() if sougouwiki is not None else ""
    newest = newest_credit(credits, [display, current], [m.name or "" for m in snapshots.values()])
    if newest is not None and (is_generic_name(display) or not is_generic_name(newest.name)):
        return CurrentName(newest.name, newest.basis)
    if (
        (avbase is None or avbase.current_name_basis)
        and (agreed := _agreed_name(snapshots, display, official_names)) is not None
        and not _is_outdated(agreed.name, display, avbase, denied, mains)
    ):
        return agreed
    if (
        settled is not None
        and match_key(display) in {match_key(denied), match_key(settled)}
        and not _is_outdated(settled, display, avbase, denied, mains)
    ):
        return CurrentName(
            settled, f"avbase 署名「{denied}」只是别名, {len(mains[match_key(settled)])} 个来源组的主名一致"
        )
    if current and not _is_outdated(current, display, avbase, denied, mains):
        return CurrentName(current, SOUGOUWIKI_BASIS)
    return None


def may_have_newer_name(avbase: ActorMetadata, display: str) -> bool:
    """avbase 页还有别的名字: 第 2 条可能改名, 值得按原页重解析. 不比日期: 旧快照里展示名更晚的那部常是合集 / 认不出是不是原创的作品.
    没有署名表的旧快照看页面列的名字."""
    names = avbase.credited_names or [avbase.name or "", *avbase.aliases]
    shown = _reading_key(display)
    return any(name and _reading_key(name) != shown for name in names)


def _reading_key(name: str) -> str:
    """假名 (片 / 平) 与异体字写法归一的比对键."""
    return match_key(norm_person_name(to_standard(name)))


def _reassigned(
    avbase: ActorMetadata, snapshots: Mapping[str, ActorMetadata], sougouwiki: ActorMetadata | None, display: str
) -> CurrentName | None:
    """第 2 条. 展示名就是按它改到的名字时返回展示名本身 (停住, 不被后面的条改回去)."""
    if not avbase.original_credits or not display:
        return None
    if (moved := _moved_from(avbase, snapshots, sougouwiki, display)) is not None:
        return moved
    shown = _reading_key(display)
    if _updated_main_name(avbase, snapshots) not in (None, shown):
        return None  # 改名后会更新主名的两站一致写着另一个名字: 可能又改了名, 交给第 3 条
    # 改过来的旧名可能一部原创都没有 (只在合集上署过、或只有资料站写着): 页面上出现过的名字 (含别名) 都拿来核对,
    # 范围不能比 ``_listed_together`` 窄, 否则从某页别名里的旧名改过来后停不住
    pages = (
        n for _, meta in _other_pages(snapshots, sougouwiki) for n in (meta.name, meta.current_name, *meta.aliases)
    )
    for other in dict.fromkeys([*avbase.original_credits, *avbase.credited_names, *avbase.aliases, *pages]):
        if not other or _reading_key(other) == shown:
            continue
        back = _moved_from(avbase, snapshots, sougouwiki, other)
        if back is not None and _reading_key(back.name) == shown:
            return CurrentName(display, back.basis)
    return None


def _updated_main_name(avbase: ActorMetadata, snapshots: Mapping[str, ActorMetadata]) -> str | None:
    """minnano 的主名 (有现名取现名) 与 avbase 的页面主名一致时的比对键; 不一致或缺一站时 ``None``."""
    minnano = snapshots.get(str(SiteName.MINNANO))
    # avbase 只看页面主名: 它的 ``current_name`` 是我们按作品算的, 不是站点更新的主名
    key = _reading_key(avbase.name or "")
    return key if key and minnano is not None and _reading_key(_main_name(minnano)) == key else None


def _moved_from(
    avbase: ActorMetadata, snapshots: Mapping[str, ActorMetadata], sougouwiki: ActorMetadata | None, old: str
) -> CurrentName | None:
    """第 2 条: 署着 ``old`` 的人按原创作品是不是已改用另一个名字."""
    shown = _reading_key(old)
    if _updated_main_name(avbase, snapshots) == shown:
        return None
    works: defaultdict[str, list[tuple[str, str, str, str]]] = defaultdict(list)  # 名字 -> (日期, 片商, 番号, 写法)
    for credited, listed in avbase.original_credits.items():
        works[_reading_key(credited)].extend((day, maker, number, credited) for day, maker, number in listed)
    cut = max((w[0] for w in works.get(shown, ())), default="")
    newer = {
        key: found
        for key, listed in works.items()
        if key != shown and (found := [w for w in listed if w[0] > cut and not _is_amateur_work(w[1], w[2])])
    }
    if len(newer) != 1:
        return None
    ((key, after),) = newer.items()
    main = _reading_key(avbase.name or "")
    unsettled = max((day for n, day in avbase.credited_names.items() if _reading_key(n) == shown), default="")
    if not cut:  # 旧名一部原创都没有, 分不清谁先谁后: 它其实可能是刚改的新名
        minnano = snapshots.get(str(SiteName.MINNANO))
        if minnano is not None and _reading_key(_main_name(minnano)) == shown:
            return None
        if not unsettled and main != key:
            return None
    last, _, _, name = max(after)
    makers = {w[1] for w in after if w[1]}
    if (
        len(makers) < MIN_NEW_NAME_MAKERS
        or is_generic_name(name)
        or year_marked_base(name)
        or match_key(name) == match_key(label_alias(avbase.current_name_basis))
        or (unsettled > last and main != key)
        or (site := _vouching_site(name, snapshots, sougouwiki)) is None
        or not _listed_together(old, name, avbase, snapshots, sougouwiki)
    ):
        return None
    return CurrentName(
        name,
        f"avbase「{old}」最后一部原创 ({cut or '无'}) 之后 {len(after)} 部原创署「{name}」"
        f"({min(after)[0]} 至 {last}), {len(makers)} 家片商, {site} 也记着这个名字",
    )


def _listed_together(
    first: str,
    second: str,
    avbase: ActorMetadata,
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
) -> bool:
    """两个名字在同一张已收的页面上都出现过."""
    wanted = {_reading_key(first), _reading_key(second)}
    pages = [*snapshots.values(), *([sougouwiki] if sougouwiki is not None else [])]
    listed = [[m.name, m.current_name, *m.aliases] for m in pages]
    listed.append([avbase.name, *avbase.aliases, *avbase.credited_names, *avbase.original_credits])
    return any(wanted <= {_reading_key(n) for n in names if n} for names in listed)


def _is_amateur_work(maker: str, number: str) -> bool:
    return is_amateur_label(number) or any(word in maker.upper() for word in AMATEUR_MAKER_WORDS)


def _is_outdated(
    name: str, display: str, avbase: ActorMetadata | None, denied: str, mains: Mapping[str, Collection[str]]
) -> bool:
    """资料站给的 ``name`` 按 avbase 作品表看不是展示名之后的新名字: 表里一次都没署过它、却署过展示名; 或它最近一部非合集作品比展示名的早,
    而拿它当主名的来源组又不比拿展示名当主名的多. 没有作品表时不查.

    ``denied``: avbase 上已经判为化名的署名, 展示名就是它时不比日期 (化名的作品往往最新); ``mains``: 见 ``_main_names``."""
    new_key, old_key = match_key(name), match_key(display)
    if avbase is None or not avbase.credited_names or new_key == old_key:
        return False
    last: dict[str, str] = {}
    for credited, day in avbase.credited_names.items():
        last[match_key(credited)] = max(last.get(match_key(credited), ""), day)
    if new_key not in last or old_key not in last:
        return new_key not in last and old_key in last
    if old_key == match_key(denied) or last[new_key] >= last[old_key]:
        return False
    return len(mains.get(new_key, ())) <= len(mains.get(old_key, ()))


def _among_parallel(
    avbase: ActorMetadata,
    snapshots: Mapping[str, ActorMetadata],
    display: str,
    official_names: Sequence[str],
    credits: Sequence[NameCredit],
) -> CurrentName | None:
    """第 4 条: avbase 说几个名字并用时取哪一个; 没说并用, 或展示名不在其中、别的来源也没认哪一个时 ``None``."""
    names = {match_key(n): n for n in parallel_names(avbase.current_name_basis)}
    if not names:
        return None
    shown = match_key(display)
    if shown not in names and shown not in {match_key(n) for n in (avbase.name, *avbase.aliases) if n}:
        return None  # 证明不了展示名与这一页是同一个人
    reason = avbase.current_name_basis or ""
    backed: dict[str, str] = {}
    for film in credits:
        for new, old in film.replaced:
            if match_key(new) in names and match_key(old) in {shown, *names}:
                backed.setdefault(match_key(new), f"官方在 {film.number} 把旧名写在「{new}」后面的括号里")
    if shown in names:
        if (agreed := _agreed_name(snapshots, display, official_names)) is not None:
            backed.setdefault(match_key(agreed.name), agreed.basis)
        newest = next(iter(names))
        if newest == shown or newest not in backed:
            return CurrentName(display, f"{reason}, 展示名是其中之一, 不改")
        return CurrentName(names[newest], f"{reason}, {backed[newest]}")
    minnano = snapshots.get(str(SiteName.MINNANO))
    if minnano is not None and (main := match_key(minnano.name or "")) in names:
        backed.setdefault(main, f"minnano 主名也是「{names[main]}」")
    if len(backed) != 1:
        return None
    ((key, why),) = backed.items()
    return CurrentName(names[key], f"{reason}, {why}")


def _agreed_name(
    snapshots: Mapping[str, ActorMetadata], display: str, official_names: Sequence[str]
) -> CurrentName | None:
    """第 6 条: minnano 与另一个来源组的站主名一致, 且过了护栏."""
    pair = _agreeing_pages(snapshots)
    if pair is None or not _main_name_is_safe(display, official_names, pair[0], pair[2]):
        return None
    return CurrentName(pair[0].name or "", f"minnano 与 {pair[1]} 的主名一致")


def _agreeing_pages(snapshots: Mapping[str, ActorMetadata]) -> tuple[ActorMetadata, str, ActorMetadata] | None:
    """第 6 条: minnano 的页面, 与它主名相同的另一个来源组的站和页面. 维基一组 (含 avbase) 不算: avbase 归第 1、3 条, 维基的条目名多是出道时的名字."""
    minnano = snapshots.get(str(SiteName.MINNANO))
    if minnano is None or not minnano.name:
        return None
    skipped = {source_group(str(SiteName.MINNANO)), source_group(str(SiteName.AVBASE))}
    for site, page in snapshots.items():
        if source_group(site) not in skipped and page.name and match_key(page.name) == match_key(minnano.name):
            return minnano, site, page
    return None


def _main_name_is_safe(display: str, official_names: Sequence[str], *pages: ActorMetadata) -> bool:
    """第 3、6 条的护栏: 展示名在两站任一页面的别名 (含主名 / 现名) 里, 且官方出演者栏没署展示名; ``display`` 为空不查."""
    shown = match_key(display)
    if not shown:
        return True
    if any(match_key(page.name) == shown for page in pages):
        return True  # (fork, 审计 P2) 展示名本身就是两站一致的主名: 不改名, 不受官方署名与别名护栏影响 (否则 f(A)=B 而 f(B)=A, 每算一遍翻一次)
    if any(match_key(n) == shown for n in official_names):
        return False
    return any(match_key(n) == shown for page in pages for n in (page.name, page.current_name, *page.aliases) if n)


def _vouching_site(name: str, snapshots: Mapping[str, ActorMetadata], sougouwiki: ActorMetadata | None) -> str | None:
    """与 avbase 不同来源组、页面上也记着 ``name`` 的站 (先看库里的可信快照, 再看这次的 sougouwiki 结果); 没有时 ``None``."""
    key = match_key(name)
    for site, meta in _other_pages(snapshots, sougouwiki):
        if key in {match_key(n) for n in (meta.name, meta.current_name, *meta.aliases) if n}:
            return site
    return None


def _settled_elsewhere(
    avbase: ActorMetadata,
    credit: str,
    snapshots: Mapping[str, ActorMetadata],
    sougouwiki: ActorMetadata | None,
    fill_only: Collection[str],
) -> str | None:
    """avbase 的署名 ``credit`` 在别站都不是主名 / 现名, 而 ``MIN_MAIN_NAME_GROUPS`` 个以上来源组的主名一致时, 那个主名; 否则 ``None``.

    avbase 自己的主名就是这个署名时不查: 那是站点编辑认定的名字, 不是一个厂牌的署名."""
    key = match_key(credit)
    if key == match_key(avbase.name or ""):
        return None
    if any(
        key in {match_key(n) for n in (meta.name, meta.current_name) if n}
        for _, meta in _other_pages(snapshots, sougouwiki)
    ):
        return None
    mains = _main_names(snapshots, sougouwiki, fill_only)
    top = max(mains, key=lambda k: len(mains[k]), default=None)
    if top is None or len(mains[top]) < MIN_MAIN_NAME_GROUPS:
        return None
    return next(main for _, meta in _other_pages(snapshots, sougouwiki) if match_key(main := _main_name(meta)) == top)


def _main_name(meta: ActorMetadata) -> str:
    return meta.current_name or meta.name or ""


def _main_names(
    snapshots: Mapping[str, ActorMetadata], sougouwiki: ActorMetadata | None, fill_only: Collection[str]
) -> dict[str, set[str]]:
    """资料站的主名 (有现名的取现名; 比对键) -> 这样写的来源组, 不含 avbase 一组."""
    groups: defaultdict[str, set[str]] = defaultdict(set)
    for site, meta in _other_pages(snapshots, sougouwiki):
        if site not in fill_only and (main := _main_name(meta)):
            groups[match_key(main)].add(source_group(site))
    return dict(groups)


def _other_pages(
    snapshots: Mapping[str, ActorMetadata], sougouwiki: ActorMetadata | None
) -> Iterator[tuple[str, ActorMetadata]]:
    """与 avbase 不同来源组的页面: 库里的可信快照, 再加这次的 sougouwiki 结果."""
    avbase_group = source_group(str(SiteName.AVBASE))
    yield from ((site, meta) for site, meta in snapshots.items() if source_group(site) != avbase_group)
    if sougouwiki is not None:
        yield str(SiteName.SOUGOUWIKI), sougouwiki
