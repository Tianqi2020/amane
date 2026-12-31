"""翻译失败的原因归类与收集.

翻译器遇到请求失败时返回 ``None`` (调用方保留原文), 不抛异常; 原因由此处经 ``ContextVar`` 交给调用方:
刮削在翻译前 ``collect_failures()`` 开一个收集器, 翻译器在重试用尽时 ``record_failure()``, 刮削取回后写进任务结果.
并发子任务 (``asyncio.gather``) 会拷贝上下文, 但共用同一个收集器对象, 记录不丢.
没有开收集器时 ``record_failure`` 什么也不做.
"""

import ipaddress
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as dc_field
from enum import StrEnum
from urllib.parse import urlsplit

from ..enums import MetadataField


class TranslationFailureKind(StrEnum):
    UNREACHABLE = "unreachable"
    """连不上翻译服务 (连接被拒、DNS、断开)."""
    TIMEOUT = "timeout"
    HTTP_ERROR = "http_error"
    """服务有响应但返回错误状态 (如网关 502); 状态码见 ``status_code``."""
    MODEL_NOT_FOUND = "model_not_found"
    """(fork) 翻译服务返回 404 (模型 / 接口不存在): 固定失败, 重试也不会变好, 不再重试、翻译器冷却一段时间; 改设置 (重建翻译器) 或手动重试才再请求."""
    INVALID_OUTPUT = "invalid_output"
    """请求成功但没拿到可用译文 (空输出、含乱码或模型拒答)."""
    NAMES_ALTERED = "names_altered"
    """译文改动了人名 / 片商 / 系列等必须原样保留的专名 (占位符丢失或译文里找不到原名), 重试一次仍不合格."""
    OTHER = "other"
    """其余异常, 或原因未知 (如与别的任务合并请求时, 失败记在发起请求的那一个任务里)."""


UNAVAILABLE_KINDS = frozenset(
    {
        TranslationFailureKind.UNREACHABLE,
        TranslationFailureKind.TIMEOUT,
        TranslationFailureKind.HTTP_ERROR,
        TranslationFailureKind.MODEL_NOT_FOUND,
    }
)
"""说明翻译服务本身不可用的原因 (而不是个别文本没翻出来); 连续出现时值得汇总告警."""

PERMANENT_KINDS = frozenset({TranslationFailureKind.MODEL_NOT_FOUND})
"""(fork) 固定失败: 不重试 (界面标「固定失败 (原因)」), 暂时失败 (连不上 / 超时 / 5xx 等) 照旧重试一次."""
MODEL_NOT_FOUND_STATUS = 404


def endpoint_category(base_url: str | None) -> str:
    """翻译服务地址的类别 (写日志用, 不带主机名 / 端口 / 凭据): ``<主机类别>:<路径形状>``.

    主机类别 ``loopback`` (本机) / ``private`` (局域网地址) / ``named`` (内网主机名, 无点) / ``remote`` (公网域名或地址) / ``unset``;
    路径形状 ``v1`` (以 ``/v1`` 结尾) / ``root`` (没有路径) / ``other`` (别的路径). 404 (记成「模型不存在」) 时靠它区分是模型名不对还是地址路径配错
    (本机服务地址缺了 ``/v1``、多写了一段等)."""
    text = (base_url or "").strip()
    if not text:
        return "unset:root"
    parts = urlsplit(text if "://" in text else f"//{text}")
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/")
    shape = "root" if not path else "v1" if path.endswith("/v1") else "other"
    if not host:
        kind = "unset"
    elif host == "localhost":
        kind = "loopback"
    else:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            kind = "remote" if "." in host else "named"
        else:
            kind = "loopback" if address.is_loopback else "private" if address.is_private else "remote"
    return f"{kind}:{shape}"


@dataclass(frozen=True)
class FailureEvent:
    field: MetadataField
    kind: TranslationFailureKind
    status_code: int | None = None
    retry: str | None = None
    """重问所用策略的标识 (没重问过为空)."""


def classify_exception(exc: BaseException) -> tuple[TranslationFailureKind, int | None]:
    """按异常类型名与 ``status_code`` 归类, 不依赖具体的 provider SDK; 顺着 ``__cause__`` 找."""
    seen: set[int] = set()
    current: BaseException | None = exc
    status: int | None = None
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "status_code", None)
        if isinstance(code, int) and not isinstance(code, bool):
            status = code
            break
        name = type(current).__name__.lower()
        if "timeout" in name:
            return TranslationFailureKind.TIMEOUT, None
        if "connect" in name or name in {"gaierror", "connectionerror", "connectionrefusederror"}:
            return TranslationFailureKind.UNREACHABLE, None
        current = current.__cause__ or current.__context__
    if status == MODEL_NOT_FOUND_STATUS:
        return TranslationFailureKind.MODEL_NOT_FOUND, status
    if status is not None:
        return TranslationFailureKind.HTTP_ERROR, status
    return TranslationFailureKind.OTHER, None


@dataclass
class TranslationRecorder:
    failures: list[FailureEvent] = dc_field(default_factory=list)
    successes: int = 0
    """真正发出 LLM 请求并拿到可用译文的次数 (缓存命中、无需翻译、与别的任务合并的请求都不计)."""
    answered: set[MetadataField] = dc_field(default_factory=set)
    """(fork) 上面那些请求各是哪个字段的."""
    plot_residue: bool = False
    """(fork) 定稿的简介译文里还夹着漏译的日文 (``llm/term_keep.py`` 的口径)."""
    plot_flawed: bool = False
    """(fork) 定稿的简介译文采用了, 但译后检查还有毛病 (``llm/translation_check.py`` 可以先用的那一档)."""
    plot_kept: bool = False
    """(fork) 这次没拿到可用的简介译文, 库里已有的中文简介留着没动."""
    outer: TranslationRecorder | None = None
    """(fork) 套在外面的收集器: 里层收到的同时记给外层 (任务级的「服务连不上」不被处理器自己的收集器截走)."""

    def chain(self) -> Iterator[TranslationRecorder]:
        """(fork) 自己和各层外层, 每个记一次."""
        recorder: TranslationRecorder | None = self
        while recorder is not None:
            yield recorder
            recorder = recorder.outer


_collector: ContextVar[TranslationRecorder | None] = ContextVar("translation_failures", default=None)


@contextmanager
def collect_failures() -> Generator[TranslationRecorder]:
    """开一个收集器; 块内 (含其派生的并发任务) 的 ``record_failure`` / ``record_success`` 都进这个对象, 也进套在外面的收集器."""
    recorder = TranslationRecorder(outer=_collector.get())  # (fork)
    token = _collector.set(recorder)
    try:
        yield recorder
    finally:
        _collector.reset(token)


def _chain() -> Iterator[TranslationRecorder]:
    """(fork) 现在开着的各层收集器, 由里到外."""
    recorder = _collector.get()
    return recorder.chain() if recorder is not None else iter(())


def record_failure(
    field: MetadataField, kind: TranslationFailureKind, status_code: int | None = None, *, retry: str | None = None
) -> None:
    for recorder in _chain():
        recorder.failures.append(FailureEvent(field, kind, status_code, retry))


def record_success(field: MetadataField) -> None:
    for recorder in _chain():
        recorder.successes += 1
        recorder.answered.add(field)


def record_plot_residue() -> None:
    """(fork) 定稿的简介译文里还夹着漏译的日文."""
    for recorder in _chain():
        recorder.plot_residue = True


def record_plot_flawed() -> None:
    """(fork) 定稿的简介译文还有译后检查查出的毛病."""
    for recorder in _chain():
        recorder.plot_flawed = True


def record_plot_kept() -> None:
    """(fork) 没拿到可用的简介译文, 留着库里已有的中文简介."""
    for recorder in _chain():
        recorder.plot_kept = True
