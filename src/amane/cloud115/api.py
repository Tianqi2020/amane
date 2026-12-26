"""115 网盘接口的抽象: 条目、会话、错误类别与接口协议. 实现见 ``web_api.py``, 测试用替代实现.

错误只分四类, 调用方据此决定停下还是只记单项失败: 登录失效 (``LoginLost``, 停下并提示重新登录)、
风控或操作频繁 (``Throttled``, 停下, 下次接着做)、单项被拒 (``Rejected``, 记进操作记录后继续)、
网络不可达 (``Unreachable``, 停下). 错误文本只含 115 的错误码与提示, 不含 cookie.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

ROOT_ID = "0"
"""115 根目录的 id."""


class Cloud115LoginApp(StrEnum):
    """登录绑定的登录位 (115 每个登录位同一时间只能一处在线).

    网页端与 115浏览器共用 ``web`` 登录位, 安卓 / 苹果手机是 115生活 App 自己的登录位, 都不能用:
    扫进去会把用户正在用的那一处挤下线.
    """

    TV = "tv"
    """115生活_安卓电视端."""
    WECHAT_MINI = "wechatmini"
    """115生活_微信小程序端."""
    ALIPAY_MINI = "alipaymini"
    """115生活_支付宝小程序端."""


class Cloud115SeriesRule(StrEnum):
    """归档分组收哪些片 (按系列)."""

    ANY = "any"
    SERIES = "series"
    """只收有系列的."""
    SINGLE = "single"
    """只收单集片."""


class Cloud115GroupSplit(StrEnum):
    """归档分组里再按什么分一层文件夹."""

    SERIES = "series"
    PREFIX = "prefix"
    SELLER = "seller"
    """按 FC2 卖家."""
    NONE = "none"


class Cloud115ListApi(StrEnum):
    """列目录用的接口. 两者都可能被风控; ``web`` 字段更全, ``app`` 是备选."""

    WEB = "web"
    APP = "app"


@dataclass(frozen=True, slots=True)
class Entry:
    """目录列表里的一项 (文件或目录)."""

    id: str
    parent_id: str
    name: str
    is_dir: bool
    size: int = 0
    sha1: str | None = None
    """文件内容的 SHA-1 (大写十六进制); 目录与没传完的文件为空."""
    pick_code: str | None = None
    duration_s: int | None = None
    """视频时长 (秒); 115 没算出来时为空."""
    definition: int | None = None
    """115 的清晰度档位: 1 标清、2 高清、3 超清、4 1080P、5 4K、100 原画."""
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Page:
    entries: list[Entry]
    total: int
    """目录里的条目总数 (文件加目录), 用来判断是否还有下一页."""
    trail: tuple[tuple[str, str], ...] | None = None
    """从根到这个目录的完整链 (id, 名字), 不含根; 115 这次应答里没给为空."""


@dataclass(frozen=True, slots=True)
class RecycledEntry:
    """回收站里的一项."""

    recycle_id: str
    """还原接口要的 id."""
    file_id: str | None
    """被删前的文件 id (实测 115 不给, 给了才有)."""
    name: str
    size: int
    parent_id: str | None = None
    """删除前所在文件夹的 id."""
    deleted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Account:
    user_id: str
    user_name: str | None = None
    vip: str | None = None
    """会员档的名称 (115 给的原文); 读不到为空."""
    space_total: int | None = None
    space_used: int | None = None


@dataclass(frozen=True, slots=True)
class QrToken:
    """一次扫码登录的凭证; 状态查询与取结果都要带上它."""

    uid: str
    time: int
    sign: str
    content: str
    """二维码的内容 (115 手机 App 扫的就是它)."""


class Cloud115QrStatus(StrEnum):
    WAITING = "waiting"
    SCANNED = "scanned"
    """已扫码, 等手机上点确认."""
    CONFIRMED = "confirmed"
    EXPIRED = "expired"
    CANCELED = "canceled"


@dataclass(frozen=True, slots=True)
class Session:
    """登录 115 得到的登录信息; 只存在数据目录里的会话文件, 不进设置、日志与任务记录."""

    cookies: dict[str, str]
    """115 下发的 ``UID`` / ``CID`` / ``SEID`` / ``KID``."""
    user_id: str
    user_name: str | None
    app: Cloud115LoginApp
    logged_in_at: datetime


class Cloud115Error(Exception):
    """115 接口出错. ``code`` 是 115 的错误码 (没有时为 HTTP 状态或空)."""

    def __init__(self, message: str, *, code: int | str | None = None) -> None:
        self.code = code
        super().__init__(message if code is None else f"{message} (错误码 {code})")


class LoginLost(Cloud115Error):
    """登录信息失效: 被挤下线、过期或被 115 作废. 只能重新登录."""


class Throttled(Cloud115Error):
    """115 拒绝了请求: 风控 (405) 或「操作太频繁」. 停下, 过一段时间再接着做."""


class Rejected(Cloud115Error):
    """115 拒绝了这一项操作 (文件不存在、名称不合法、同名冲突等); 其余项照常进行."""


class TwoStepNeeded(Rejected):
    """账号密码对了, 但 115 还要短信验证码. ``user_id`` 用来请 115 发短信."""

    def __init__(self, message: str, *, code: int | str | None = None, user_id: str | None = None) -> None:
        self.user_id = user_id
        super().__init__(message, code=code)


class Unreachable(Cloud115Error):
    """连不上 115 (网络错误、超时或应答不是 JSON)."""


class StopReason(StrEnum):
    """盘点或整理中途停下的原因. 除 ``LIMIT`` 外都要用户处理或过一段时间再来; 已做的都已落库, 下次接着做."""

    NOT_LOGGED_IN = "not_logged_in"
    LOGIN_LOST = "login_lost"
    THROTTLED = "throttled"
    UNREACHABLE = "unreachable"
    TOO_MANY_REJECTED = "too_many_rejected"
    """连续多项被 115 拒绝 (多半是接口或登录出了问题)."""
    OUTSIDE_ARCHIVE = "outside_archive"
    """复制归档方式下有一步想动归档外的东西 (请求没有发出)."""
    LIMIT = "limit"
    """本次的步数用完 (``cloud115.ops_per_run``)."""


class OutsideArchive(Rejected):
    """复制归档方式下请求要改归档文件夹以外的东西, 没有发出去."""


def stop_reason(exc: Cloud115Error) -> StopReason:
    if isinstance(exc, OutsideArchive):
        return StopReason.OUTSIDE_ARCHIVE
    if isinstance(exc, LoginLost):
        return StopReason.LOGIN_LOST
    if isinstance(exc, Throttled):
        return StopReason.THROTTLED
    if isinstance(exc, Unreachable):
        return StopReason.UNREACHABLE
    return StopReason.TOO_MANY_REJECTED


class Cloud115Api(Protocol):
    """已登录的 115 接口. 调用之间的间隔由实现控制; 调用方不并发调用同一个实例."""

    async def account(self) -> Account: ...

    async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
        """列出目录的一页. 目录不存在时抛 ``Rejected`` (115 会把不存在的目录当根目录列出, 实现须核对)."""
        ...

    async def mkdir(self, parent_id: str, name: str) -> str:
        """新建目录, 返回新目录的 id. 同名目录已存在时抛 ``Rejected`` (调用方先列目录找同名的)."""
        ...

    async def move(self, file_id: str, to_dir_id: str) -> None: ...

    async def copy(self, file_id: str, to_dir_id: str) -> None:
        """复制一份到 ``to_dir_id``. 115 不给新文件的 id; 目标里已有同名的不覆盖, 新的一份叫 ``名字(1).扩展名``;
        扩展名会变成小写."""
        ...

    async def rename(self, file_id: str, name: str) -> None: ...

    async def delete(self, file_id: str) -> None:
        """删除到 115 回收站 (可还原), 不是彻底删除."""
        ...

    async def recycled(self, offset: int, limit: int) -> list[RecycledEntry]:
        """回收站的一页 (最近删除的在前)."""
        ...

    async def restore(self, recycle_id: str) -> None:
        """从回收站还原到原位置."""
        ...

    async def close(self) -> None: ...
