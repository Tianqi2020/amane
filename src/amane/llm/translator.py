"""跨语系经缓存后经 pydantic-ai ``Model`` 翻译; 简繁经 ``zhconv``, 不经 LLM、不写入缓存.

已是目标语言返回 ``None``. ``build_translator`` 在 enabled=False 或缺 api_key 时返回 ``None``.
"""

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from typing import cast

import structlog
from aiolimiter import AsyncLimiter
from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings

from ..enums import ApiType, Language, MetadataField
from ..utils import zhconv
from ..utils.language import (
    KANA,
    has_han,
    is_chinese_target,
    is_chinese_with_kana,
    is_garbled,
    is_romanized,
    needs_llm_translation,
    tag_needs_translation,
)
from ..utils.refusal import is_translation_refusal
from ..utils.text import decode_entities, has_entity, has_fullwidth_entity
from . import offline
from .ask_style import AskRequest, configured_request, is_sakura, next_request, sakura_requests
from .availability import Pause, TranslationGate, translation_gate
from .cache import (
    BASELINE_MODEL,
    BASIS_BASELINE,
    BASIS_INFERRED,
    BASIS_OBSERVED,
    BASIS_REMEMBERED,
    CachedTranslation,
    TranslationCache,
    basis_rank,
)
from .claude_cli import ClaudeCliClient
from .cli_model import cli_translate_model
from .coalescer import TranslationCoalescer
from .date_hold import hold_dates, release_dates
from .failures import (
    MODEL_NOT_FOUND_STATUS,
    PERMANENT_KINDS,
    TranslationFailureKind,
    classify_exception,
    endpoint_category,
    record_failure,
    record_success,
)
from .fallback import (  # (fork)
    Failure,
    FailureCause,
    FallbackEvent,
    ModelSightings,
    attempt_from_response,
    classify_error,
    is_local_service,
    plan_backup,
    record_call,
)
from .latest_model import ModelCatalog, PreviousClaudeModel  # (fork)
from .model import build_model
from .model_switch import ModelSwitch
from .plot_words import listed_makers, maker_names, plain_words
from .segments import split_segments, split_sentences
from .stand_in import current_roles, current_turn, dress
from .term_guard import (
    NAMES_NOTE,
    PLACEHOLDER_NOTE,
    GuardedText,
    SentText,
    fewer_term_guards,
    glossary_note,
    has_placeholders,
)
from .translation_check import blocking_reason, check_translation, rewritten_names
from .translation_log import ZHCONV_MODEL, TranslationEvent, emit
from .transport import llm_http_client

logger = structlog.get_logger()

DEFAULT_TIMEOUT = 60.0
"""LLM 单次请求超时 (秒) 的默认值. 重试由 SDK 按其默认策略承担, 翻译器不配置次数."""

DEFAULT_MAX_CONCURRENCY = 2
"""同时在途翻译请求数的默认上限."""
MODEL_MISSING_COOLDOWN_SECONDS = 600.0
"""(fork) 确认模型不存在 (404) 后翻译器不再发请求的时长; 改翻译设置会重建翻译器, 冷却随之清零."""

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
"""去除提供商写进正文的思维链, 仅保留最终答案. ``ModelResponse.text`` 已排除 ``ThinkingPart``."""

# Language 枚举 → zhconv locale 代码 (仅中文变体).
_ZHCONV_LOCALE: dict[Language, str] = {
    Language.ZH_CN: "zh-cn",
    Language.ZH_TW: "zh-tw",
}

_LANG_NAME: dict[Language, str] = {
    Language.ZH_CN: "简体中文",
    Language.ZH_TW: "繁體中文",
    Language.JP: "日本語",
    Language.EN: "English",
}

_FIELD_HINT: dict[MetadataField, str] = {
    MetadataField.TITLE: "这是一部影片的标题, 翻译应简洁自然, 保留专有名词与番号.",
    MetadataField.PLOT: "这是一部影片的简介, 完整通顺地翻译全部内容. 简介里【】括起来的宣传语 (宣传标题、卖点语句) 也要照译, 不要原样保留; 只有作品名、社团名、作者名等专有名词保持原写法.",
    MetadataField.TAGS: "这是影片的类型标签, 是简短的词或短语. 按影片类型的通用叫法翻译, 保持短语形式, 不要解释. 输入可能已是中文, 已是自然的简体中文就原样输出.",
}

ACTOR_OVERVIEW_HINT = (
    "这是一位演员的个人简介 (来自百科的人物介绍), 完整通顺地翻译全部内容. "
    "人名、作品名、公司名等专有名词必须保持原写法: 假名人名不要转写成汉字, 日文汉字不要改成简体字, 不要增删或臆造内容."
)
"""演员简介的字段说明: 用于 ``translate_overview``, 与影片简介分开 (译文缓存键含提示词, 两者互不命中)."""

NAME_HINTS: dict[MetadataField, str] = {
    MetadataField.ACTORS: (
        "这是一位日本演员的艺名. 给出中文圈对这个艺名的常用写法: 汉字按中文字形写, 假名按读音选常见的汉字或保留原样, "
        "不要加姓名以外的任何内容."
    ),
    MetadataField.SERIES: (
        "这是一个影片系列的名称, 简洁地翻译, 保留其中的英文、数字与番号; 括号里多是所属公司, 保留括号, 公司名写通行的英文名."
    ),
    MetadataField.STUDIO: "这是一家影片制作公司的名称; 已是英文或品牌名的保持原样, 日文按意思简洁翻译.",
    MetadataField.PUBLISHER: (
        "这是一个影片厂牌的名称; 已是英文或品牌名的保持原样, 日文按意思简洁翻译. "
        "括号里多是所属公司或读音: 公司名写通行的英文名并保留括号, 只是前面英文的片假名读音则去掉括号."
    ),
}
"""(fork) 名称中文版 (``translate_name``) 的字段说明: 与影片字段分开 (译文缓存键含提示词, 互不命中)."""

TARGET_LANG_PLACEHOLDER = "{target_lang}"
"""自定义提示词中引用目标语言名的占位符."""

_DEFAULT_SYSTEM_PROMPT = f"你是专业的影视元数据翻译. 将用户提供的文本翻译为{TARGET_LANG_PLACEHOLDER}."

_OUTPUT_CONSTRAINT = "只输出译文本身, 不要解释、不要引号、不要附加任何内容."

RETRY_TEMPERATURE = 0.7
"""(fork) 重问的采样温度. 首次请求不设, 用服务端默认值; 重问明确调高, 让输出分布与首次不同."""

RETRY_STRATEGY = f"minimal_prompt+temperature={RETRY_TEMPERATURE}"
"""(fork) 重问所用策略的标识, 写进日志与失败记录 (``TranslationFailure.retry``)."""

_SAKURA_SYSTEM_ZH_CN = (
    "你是一个轻小说翻译模型，可以流畅通顺地以日本轻小说的风格将日文翻译成简体中文，"
    "并联系上下文正确使用人称代词，不擅自添加原文中没有的代词。"
)
_RETRY_OUTPUT_CONSTRAINT = "只输出译文。"
_KANA = re.compile(r"[\u3041-\u309f\u30a1-\u30fa]")


def build_retry_prompts(
    target: Language, text: str, notes: Sequence[str] = (), *, sakura: bool = False
) -> tuple[str, str]:
    """(fork) 重问用的 (system, user) 提示词: 去掉字段说明与输出约束, 改用极简翻译指令.

    首次提示词的长说明会让部分本机翻译模型把提示词原样吐回, 同样的请求再问仍是同样的输出.
    ``sakura`` 为真 (模型名含 sakura) 且是日文转简体中文时用 Sakura 官方推荐的提示词格式, 其余模型用通用极简指令.
    ``notes`` 是占位符与参考表说明, 与译文正确性相关, 保留在 system 里; system 末尾固定一句输出约束.
    """
    if sakura and target is Language.ZH_CN and _KANA.search(text):
        system = _SAKURA_SYSTEM_ZH_CN
        user = f"将下面的日文文本翻译成中文：{text}"
    else:
        system = f"你是一个翻译模型，可以流畅通顺地将文本翻译成{_LANG_NAME[target]}。"
        user = f"将下面的文本翻译成{_LANG_NAME[target]}：{text}"
    return " ".join([system, *notes, _RETRY_OUTPUT_CONSTRAINT]), user


def build_system_prompt(
    target: Language,
    field: MetadataField,
    *,
    system_prompt: str | None = None,
    field_prompts: Mapping[MetadataField, str] | None = None,
    hint: str | None = None,
) -> str:
    """组装 system 提示词 = 指令 + 字段说明 + 固定输出约束.

    ``system_prompt`` 覆盖内置指令, 空白时回退内置; ``field_prompts`` 逐字段覆盖内置说明,
    无覆盖或覆盖值为空白时回退内置. 输出约束不允许配置: 译文写入标量字段, 附加解释会污染元数据.
    占位符仅替换 ``{target_lang}``, 其余花括号按字面保留.
    """
    instruction = (system_prompt or "").strip() or _DEFAULT_SYSTEM_PROMPT
    if hint is None:
        override = (field_prompts or {}).get(field, "")
        hint = override.strip() or _FIELD_HINT.get(field, "")
    parts = [_render_placeholders(instruction, target)]
    if hint:
        parts.append(_render_placeholders(hint, target))
    parts.append(_OUTPUT_CONSTRAINT)
    return " ".join(parts)


_NORMALIZE = re.compile(r"[\W_]+")
_ECHO_WINDOW = 12
"""提示词回显判据: 译文里出现提示词里连续这么多个字 (去掉空白与标点后), 而原文里没有."""
_LENGTH_MAX_RATIO = 6
_LENGTH_MAX_MIN_CHARS = 60
_ENGLISH_LENGTH_SCALE = 4
_LENGTH_MIN_RATIO = 0.08
_LENGTH_MIN_SOURCE_CHARS = 40
_KANA_KEPT_RATIO = 0.5
"""(fork) 目标不是日文时, 译文里的假名数达到原文假名数的这个比例就是主体没译 (合格译文只剩人名与少数专有名词, 全库实测不到两成)."""
_KANA_KEPT_MIN_SOURCE = 20
"""(fork) 原文至少这么多个假名才按保留比例判 (太短的原文人名就占了大半)."""


_WRAPPER_PREFIX = re.compile(
    r"^\s*(?:"
    r"(?:以下是|以下为|下面是|这是|这里是)[^:：\n]{0,12}?(?:翻译|译文|结果)[^:：\n]{0,6}[:：]"
    r"|(?:译文|翻译|翻译结果|中文翻译|Translation|Translated text)\s*[:：]"
    r"|(?:Here is|Here's)\b[^:\n]{0,30}[:：]"
    r")",
    re.IGNORECASE,
)
_WRAPPER_NOTE = re.compile(r"[（(]\s*(?:注|注释|说明|备注|译注|译者注|Note|NB)\s*[:：][^）)\n]*[）)]", re.IGNORECASE)


def _wrapper_reason(result: str, source: str) -> str | None:
    """(fork) 译文开头 / 结尾带说明性前后缀 (「译文：」「以下是翻译结果：」「（注：…）」) 时给出原因.
    原文自带同类写法 (译文里的注释是译自原文的) 时不算; 前后缀本身出现在原文里的也不算."""
    src = _squash(source)
    prefix = _WRAPPER_PREFIX.search(result)
    if prefix and not _WRAPPER_PREFIX.search(source) and _squash(prefix.group()) not in src:
        return "explanatory_wrapper"
    notes = list(_WRAPPER_NOTE.finditer(result))
    if notes and not result[notes[-1].end() :].strip() and not _WRAPPER_NOTE.search(source):
        return "explanatory_wrapper"
    return None


def _squash(text: str) -> str:
    return _NORMALIZE.sub("", text)


def echoes_source(result: str, source: str) -> bool:
    """(fork, Q480) 去掉空白与标点后和原文一样、且原文含假名: 模型把日文原样吐回. 多短都算."""
    return KANA.search(source) is not None and _squash(result) == _squash(source)


_BRACKETED = re.compile(r"\[[^\[\]]*\]|【[^【】]*】|［[^［］]*］")
_PARENTHESIZED = re.compile(r"\([^()]*\)|（[^（）]*）")
_LATIN = re.compile(r"[A-Za-zＡ-Ｚａ-ｚ]")
_KANA_RUN = r"[\u3041-\u309f\u30a1-\u30fa\u30fc-\u30ff\uff66-\uff9f]"
"""(fork) 能把一串假名接长的字 (含长音与促音, 不含中点)."""
_OWN_NAMES: ContextVar[tuple[str, ...] | None] = ContextVar("translation_own_names", default=None)


def only_names_have_kana(source: str, names: Sequence[str]) -> bool:
    """(fork, Q480) 原文有假名, 但假名全在 ``names`` (整处出现的) 里: 原样返回就是对的.

    先去掉不含假名的方括号、【】段 (事务所名), 再去名字和只含 ASCII 的圆括号; 剩下的部分还有假名或拉丁字母
    (英文简介夹一个日文名) 就照常要译. 一两个假名的短别名不参与 (会删掉普通词里的假名)."""
    if KANA.search(source) is None:
        return False
    left = _BRACKETED.sub(lambda m: m[0] if KANA.search(m[0]) else " ", source)
    for name in sorted(("".join(n.split()) for n in names), key=len, reverse=True):
        if not name or (len(name) <= 2 and all(KANA.match(ch) for ch in name)):
            continue
        pattern = r"\s*".join(map(re.escape, name))
        if KANA.match(name[0]):
            pattern = f"(?<!{_KANA_RUN})" + pattern
        if KANA.match(name[-1]):
            pattern += f"(?!{_KANA_RUN})"
        left = re.sub(pattern, " ", left)
    left = _PARENTHESIZED.sub(lambda m: " " if m[0][1:-1].isascii() else m[0], left)
    return KANA.search(left) is None and _LATIN.search(left) is None


@contextmanager
def keeping_names(names: Sequence[str]) -> Generator[None]:
    """(fork, Q480) 演员简介专用: 这段时间里, 只有本人名字与事务所名带假名的原文原样返回不算没译."""
    token = _OWN_NAMES.set(tuple(names))
    try:
        yield
    finally:
        _OWN_NAMES.reset(token)


def invalid_translation_reason(
    result: str, source: str, system_prompt: str, target: Language | None = None
) -> str | None:
    """译文明显不是原文的翻译时给出原因, 否则 ``None``.

    - ``prompt_echo``: 模型把提示词原样吐回来 (译文里有提示词里一段连续的字, 而原文里没有; 原文自己带的不算);
    - ``explanatory_wrapper``: 译文带说明性前后缀 (原文里没有);
    - ``length_mismatch``: 译文长度与原文极不相称 (长过原文 6 倍且超过 60 字, 或原文够长而译文不足其 8%).
      目标语言是英文时字母数远多于日文字数, 上限放宽到 4 倍 (24 倍且超过 240 字).
    - ``untranslated``: (fork) 目标是中文、原文够长而译文里一个汉字都没有: 模型把外文原样吐回 (只会日译中的模型遇到英文原文);
      或目标不是日文、原文的假名在译文里留下一半以上: 只换了几个字形, 主体还是日文.
    """
    out, src, prompt = _squash(result), _squash(source), _squash(system_prompt)
    if len(prompt) >= _ECHO_WINDOW:
        for i in range(len(prompt) - _ECHO_WINDOW + 1):
            window = prompt[i : i + _ECHO_WINDOW]
            if window in out and window not in src:
                return "prompt_echo"
    scale = _ENGLISH_LENGTH_SCALE if target is Language.EN else 1
    if len(out) > _LENGTH_MAX_MIN_CHARS * scale and len(out) > _LENGTH_MAX_RATIO * scale * max(len(src), 1):
        return "length_mismatch"
    if len(src) >= _LENGTH_MIN_SOURCE_CHARS and len(out) < _LENGTH_MIN_RATIO * len(src):
        return "length_mismatch"
    if target is not None and is_chinese_target(target) and len(src) >= _LENGTH_MIN_SOURCE_CHARS and not has_han(out):
        return "untranslated"  # (fork)
    if target is not None and target is not Language.JP and _kana_kept(result, source):
        return "untranslated"  # (fork)
    return _wrapper_reason(result, source)


def _kana_kept(result: str, source: str) -> bool:
    """(fork) 原文的假名在译文里留下了 ``_KANA_KEPT_RATIO`` 以上."""
    source_kana = len(KANA.findall(source))
    return source_kana >= _KANA_KEPT_MIN_SOURCE and len(KANA.findall(result)) >= _KANA_KEPT_RATIO * source_kana


def rejection_reason(
    result: str, source: str, system_prompt: str, target: Language | None, field: MetadataField
) -> str | None:
    """(fork) 这份译文不能采用的原因: ``invalid_translation_reason``, 简介 (影片、演员) 另过译后检查里「必须重译」的那一档.

    标题与简介原样吐回带假名的原文也算没译 (``echoes_source``); 名字与标签允许保持原写法, 不按这条判."""
    # (fork) 原文本来就是中文 (夹着假名人名): 照原样收下
    if (
        field in (MetadataField.TITLE, MetadataField.PLOT)
        and echoes_source(result, source)
        and is_chinese_with_kana(source)
    ):
        return None
    reason = invalid_translation_reason(result, source, system_prompt, target)
    if (
        reason is None
        and field in (MetadataField.TITLE, MetadataField.PLOT)
        and target not in (None, Language.JP)
        and echoes_source(result, source)
        and ((names := _OWN_NAMES.get()) is None or not only_names_have_kana(source, names))
    ):
        reason = "untranslated"
    if reason is None and field is MetadataField.PLOT and target is not None:
        reason = blocking_reason(check_translation(result, source, target))
    return reason


def _rejected_detail(result: str, source: str, target: Language, field: MetadataField) -> str | None:
    """(fork) 译后检查里「必须重译」的各条具体是什么 (多出来的年份、日期等), 写进日志供查是真写错还是误拦."""
    if field is not MetadataField.PLOT:
        return None
    found = [f"{i.code}: {i.detail}"[:80] for i in check_translation(result, source, target) if i.blocking]
    return "; ".join(found[:5]) or None


SEGMENTED_STRATEGY = "segmented"
"""(fork) 第三种问法的标识: 原文按句子分段, 各段用极简提示词分别译再拼起来."""

DATES_HELD_STRATEGY = "dates_held"
"""(fork) 第四种问法的标识: 原文的年月日换成占位符, 逐句译 (极简提示词), 合格的句子留下; 不合格的那句把年月日换成占位符重问 (``date_hold``)."""

LATEST_STRATEGY = DATES_HELD_STRATEGY
"""(fork) 现有最新一种问法. 不合格的失败记录记着它, 之后加了新问法才自动再试一次; 加问法时改这里."""

_STRATEGIES = {1: RETRY_STRATEGY, 2: SEGMENTED_STRATEGY, 3: DATES_HELD_STRATEGY}

_HELD_TRIES = 3
"""(fork) 第四种问法里一句换上日期占位符后最多问几次."""

_FIRST_METHOD: ContextVar[int] = ContextVar("translation_first_method", default=0)


@contextmanager
def asking_from(method: int) -> Generator[None]:
    """(fork) 这段时间里的翻译从第几种问法起: 0 现有提示词, 1 极简提示词, 2 分段, 3 日期占位. 排到队尾的重译据此换做法."""
    token = _FIRST_METHOD.set(max(0, min(method, 3)))
    try:
        yield
    finally:
        _FIRST_METHOD.reset(token)


_FORCED_BACKUP: ContextVar[bool] = ContextVar("translation_forced_backup", default=False)
_ANSWERED: ContextVar[list[str] | None] = ContextVar("translation_backup_answers", default=None)
_SUBJECT: ContextVar[str] = ContextVar("translation_subject", default="")


@contextmanager
def asking_backup() -> Generator[None]:
    """(fork) 这段时间里的翻译直接问备用型号, 不问主用、不读缓存之外的合并: 调用方在翻译器外面判出主用的译文不合格
    (人名、片商名没保住) 时用. 没配备用时照常问主用; 调用方先看 ``LLMTranslator.has_backup``."""
    token = _FORCED_BACKUP.set(True)
    try:
        yield
    finally:
        _FORCED_BACKUP.reset(token)


@contextmanager
def answering_models() -> Generator[list[str]]:
    """(fork) 收集这段时间里由备用型号作答的译文各是哪个型号 (主用答的不记): 返回值只给译文文字的
    ``translate_overview`` / ``translate_name``, 调用方据此记下实际作答的型号."""
    answered: list[str] = []
    token = _ANSWERED.set(answered)
    try:
        yield answered
    finally:
        _ANSWERED.reset(token)


@dataclass(slots=True)
class _Round:
    """(fork) 一轮处理 (一部片 / 一个人) 里问过备用型号的请求."""

    answers: dict[tuple[str, str, str, str], str | _Miss] = dataclass_field(default_factory=dict)
    """(型号, system, user, 参数) → 答复: 同一请求不问第二次."""
    answered: set[str] = dataclass_field(default_factory=set)
    """备用答出过译文的原文."""
    asked: int = 0
    """真正发给备用的请求数."""


_ROUND: ContextVar[_Round | None] = ContextVar("translation_round", default=None)


@contextmanager
def translating_for(subject: str) -> Generator[None]:
    """(fork) 这段时间里的翻译是为哪部片 / 哪个人做的, 写进备用型号的调用记录; 也划定「一轮」: 里面问过备用的请求
    记住答复, 不重复问. 套在另一个里面时沿用外层那一轮."""
    token = _SUBJECT.set(subject)
    opened = _ROUND.set(_Round()) if _ROUND.get() is None else None
    try:
        yield
    finally:
        _SUBJECT.reset(token)
        if opened is not None:
            _ROUND.reset(opened)


@dataclass(frozen=True, slots=True)
class Backup:
    """(fork) 某个主用模型的备用型号."""

    model: Model
    name: str
    """备用设置的写法 (具体型号或 ``claude-<档>-previous``), 写进调用记录."""


FallbackSink = Callable[[FallbackEvent], Awaitable[None]]
"""(fork) 走了备用的调用记录交给它落库 (由调用方接)."""


@dataclass(frozen=True, slots=True)
class _Miss:
    """(fork) 一个型号没给出可用译文: 原因 (决定换不换备用) 与要记进失败列表的内容."""

    failure: Failure
    kind: TranslationFailureKind
    status: int | None = None
    retry: str | None = None


def _render_placeholders(template: str, target: Language) -> str:
    """不使用 ``str.format``: 提示词允许出现 JSON 示例等花括号."""
    return template.replace(TARGET_LANG_PLACEHOLDER, _LANG_NAME[target])


@dataclass(frozen=True, slots=True)
class _Translated:
    """一次翻译的结果与它的来历 (合并的并发请求共用同一份, 每个调用方各记各的留痕)."""

    text: str
    cache_hit: bool
    model_basis: str
    translated_at: datetime | None
    retry_strategy: str | None = None
    system_prompt: str | None = None
    """(fork) 本次请求实际发出的 system 提示词; 没有请求模型 (缓存 / 第二层) 时为 ``None``."""
    model: str | None = None
    """(fork) 实际出译文的模型: 备用型号作答, 或沿用已有译文 (缓存 / 第二层); 为 ``None`` 时记当前型号."""
    fallback_from: str | None = None
    """(fork) 备用型号作答时的主用型号名."""


def _notes_for(text: str, source: str, notes: Sequence[str]) -> list[str]:
    """(fork) 与发出的原文 ``source`` 一致的说明: 占位符都换了替身时不带占位符说明, 参考表里的片商名同样换写."""
    if source == text:
        return list(notes)
    dressed = has_placeholders(text) and not has_placeholders(source)
    return [listed_makers(n) for n in notes if n != PLACEHOLDER_NOTE or not dressed]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PriorTranslation:
    """第二层 (``translation_records``) 里这部片现行的一条译文: 当时送翻译的原文哈希与模型输出."""

    output: str
    model: str
    translated_at: str | None
    basis: str = ""
    """记录的模型依据 (``llm/cache.py`` 的 ``BASIS_*``); 空是不详."""
    fallback_from: str | None = None
    """(fork) 这条是备用型号答的时, 当时的主用型号."""


@dataclass(frozen=True)
class KnownTranslation:
    """(fork) 翻译某份原文时会沿用的已有译文 (``LLMTranslator.known_translation_rank``)."""

    rank: int
    """等级 (``llm/cache.py::basis_rank``)."""
    from_record: bool
    """来自第二层记录 (不是译文缓存)."""
    translated_at: str | None
    """译文时间 (ISO 8601); 不详为 None."""


_PRIOR: ContextVar[Mapping[tuple[str, str], PriorTranslation] | None] = ContextVar("prior_translations", default=None)


@contextmanager
def prior_translations(prior: Mapping[tuple[str, str], PriorTranslation]) -> Generator[None]:
    """这部片已有的译文记录 (键 ``(字段, 原文哈希)``). 译文缓存里没有、但第二层记着「同一份原文 (哈希相同) 译过」时沿用它, 不调模型:
    原文没变就不重译 (用户 2026-12-17 定); 原文变了 (哈希对不上) 才走翻译."""
    token = _PRIOR.set(prior)
    try:
        yield
    finally:
        _PRIOR.reset(token)


def _original(text: str) -> str | None:
    """(fork, Q570) 换过占位符的文本的原文."""
    return text.original if isinstance(text, SentText) else None


def _merge_key(text: str) -> str:
    """(fork, Q570) 并发合并键里的文本: 送翻译写法和原文都一样才合并 (缓存按原文写, 占位符按送翻译写法还原)."""
    return f"{text}\0{_original(text) or ''}"


def _names_wrong(translation: str, guard: GuardedText) -> bool:
    """(fork, Q602) 缓存里这份译文有必需名字的某一处被改写. 名字整个丢了的不在这里管: 刮削自己会跳过缓存再问一次."""
    plain = guard.restore(translation)
    if plain is None:
        return True
    original = cast(SentText, guard.text).original
    required = [t for i, t in enumerate(guard.terms) if i not in guard.optional]
    return bool(rewritten_names(plain, original, required, stored=True))


def _as_sent(plain: str, guard: GuardedText) -> str:
    """(fork, Q570) 缓存里还原过的译文换回占位符写法; 换回去再还原对不上的 (名字空格不同之类) 原样用."""
    form = guard.placeholderize(plain)
    return form if guard.restore(form) == plain else plain


def _older_writings(text: str) -> Iterator[GuardedText]:
    """(fork, Q570) 这份原文以前可能的送翻译写法: 术语表后来才加了名字时, 旧缓存行与第二层记录按少换几个名字的写法记着."""
    if not isinstance(text, SentText):
        return
    terms, optional = text.guard.terms, text.guard.optional
    required = [t for i, t in enumerate(terms) if i not in optional]
    aliases = [t for i, t in enumerate(terms) if i in optional]
    for guard in fewer_term_guards(text.original, required, aliases):
        if str(guard.text).strip() != text:
            yield guard


def _rewritten_as(translation: str, older: GuardedText, guard: GuardedText) -> str | None:
    """(fork, Q570) 旧写法下的译文换成现在的占位符写法; 旧占位符还原不了的为 ``None``."""
    plain = older.restore_whole(translation)
    return None if plain is None else _as_sent(plain, guard)


def _prior_for(text: str, field: MetadataField) -> PriorTranslation | None:
    """(fork) 第二层里同一份原文的译文记录; 按现在的写法查不到时认旧写法 (Q570)."""
    prior = _PRIOR.get() or {}
    if (found := prior.get((str(field), _sha256(text)))) is not None or not prior or not isinstance(text, SentText):
        return found
    for older in _older_writings(text):
        if (found := prior.get((str(field), _sha256(str(older.text).strip())))) is not None:
            output = _rewritten_as(found.output, older, text.guard)
            if output is not None:
                return replace(found, output=output)
    return None


class LLMTranslator:
    def __init__(
        self,
        model: Model,
        cache: TranslationCache | None = None,
        *,
        coalescer: TranslationCoalescer | None = None,
        rate_limit: float = 2.0,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        system_prompt: str | None = None,
        field_prompts: Mapping[MetadataField, str] | None = None,
        endpoint: str = "",
        gate: TranslationGate | None = None,
        english_model: Model | None = None,
        backup: Backup | None = None,
        english_backup: Backup | None = None,
        local_service: bool = False,
        on_fallback: FallbackSink | None = None,
        primary_setting: str = "",
        english_setting: str = "",
    ) -> None:
        self._model = model
        # (fork) 设置里写的主用 (可能是「最新」类写法), 写进调用记录
        self._primary_setting = primary_setting or str(model.model_name)
        self._english_setting = english_setting or (str(english_model.model_name) if english_model else "")
        # (fork) 备用型号: 主用拒答或出错时用同样的提示词问它, 见 ``fallback``. 没给就没有备用, 行为不变
        self._backup = backup
        self._english_backup = english_backup
        self._local_service = local_service
        self._on_fallback = on_fallback
        self._gate = gate if gate is not None else translation_gate()  # (fork) 会话级: 看守开 / 合, 见 ``availability``
        # (fork) 原文是罗马字 (英文等, 没有假名与汉字) 时用的模型: 只会日译中的模型 (sakura) 把英文当日文, 常原样吐回
        self._english_model = english_model
        # (fork) 两种模型不来回切换: 日文 (主模型) 优先, 英文等日文译完再统一译, 见 ``model_switch``
        self._switch = ModelSwitch() if english_model is not None else None
        self._endpoint = endpoint  # (fork) 服务地址的类别 (``failures.endpoint_category``), 只写日志
        self._cache = cache
        # 热重载会重建 translator; 生产环境传入会话级实例, 使过渡期内旧、新 worker 共用请求.
        self._coalescer = coalescer if coalescer is not None else TranslationCoalescer()
        # LLM 端点独立限速, 与站点 host 限速隔离: 桶容量 1, 严格平滑.
        # 包住一次翻译调用; 该调用内部的重试由 SDK 客户端承担.
        self._limiter = AsyncLimiter(1, 1 / rate_limit)
        # 并发上限: 限速只管发起频率, 不管在途数; 本地模型吃不下大量并发时请求会在服务端排队并撞上超时.
        # 信号量在请求超时之外, 排队等名额的时间不计入超时 (超时只存在于 httpx 客户端的单次请求).
        # 热重载重建 translator 时随之重建, 新上限生效; 过渡期内旧、新实例各自计数.
        self._slots = asyncio.Semaphore(max(1, max_concurrency))
        self._system_prompt = system_prompt
        self._field_prompts: Mapping[MetadataField, str] = field_prompts or {}
        self._model_missing_until: dict[str, float] = {}
        """(fork) 各模型不存在 (404) 的冷却截止 (``time.monotonic``); 重建翻译器 (改设置) 即清零."""

    async def translate(
        self,
        text: str,
        target: Language,
        field: MetadataField,
        *,
        use_cache: bool = True,
        glossary: Sequence[str] = (),
    ) -> str | None:
        text = text.strip()
        if not text:
            return None

        # 标签不沿用句子级判据: 纯汉字写法日中同形, 简繁转换会把日文汉字改成不通的中文.
        if tag_needs_translation(text, target) if field is MetadataField.TAGS else needs_llm_translation(text, target):
            system, notes = self._field_system(text, target, field, glossary)
            # 同一文本的并发翻译合并为一次请求: 分集并发刮削时各任务拿到同一译文, 不因采样漂移.
            # 缓存读取也放在合并范围内: 若在登记之外读取, 命中与登记之间仍可能各自请求一次.
            # 离线重算 (闸门不放行模型) 只读缓存: 不进合并范围, 免得它的「没有译文」被同时在跑的真实刮削当成答复.
            if offline.blocking() or _FORCED_BACKUP.get():
                done = await self._translate_llm(text, target, field, system, use_cache=use_cache, notes=notes)
            else:
                done = await self._coalescer.run(
                    (_merge_key(text), target, field, system),
                    lambda: self._translate_llm(text, target, field, system, use_cache=use_cache, notes=notes),
                )
            if done is None:
                return None
            emit(
                TranslationEvent(
                    field=field,
                    target=target,
                    input_sha256=_sha256(text),
                    prompt_sha256=_sha256(system if done.system_prompt is None else done.system_prompt),
                    model=self._answered_name(done, text),  # (fork)
                    fallback_from=done.fallback_from,
                    model_basis=done.model_basis,
                    output=done.text,
                    cache_hit=done.cache_hit,
                    translated_at=done.translated_at,
                    retry_strategy=done.retry_strategy,
                )
            )
            return done.text

        # 中文文本: 已是目标变体直接返回, 否则做字形与地区词转换; 转换后等于原文同样返回 None.
        locale = _ZHCONV_LOCALE.get(target)
        if locale is not None:
            if zhconv.issimp(text, full=True) is (target == Language.ZH_CN):
                return None
            converted = zhconv.convert(text, locale)
            if converted == text:
                return None
            emit(
                TranslationEvent(
                    field=field,
                    target=target,
                    input_sha256=_sha256(text),
                    prompt_sha256=_sha256(f"zhconv:{locale}"),
                    model=ZHCONV_MODEL,
                    model_basis=BASIS_OBSERVED,
                    output=converted,
                    cache_hit=False,
                    translated_at=datetime.now(UTC),
                )
            )
            return converted

        return None

    def _field_system(
        self, text: str, target: Language, field: MetadataField, glossary: Sequence[str]
    ) -> tuple[str, list[str]]:
        """影片字段翻译的系统提示词 (也是缓存键的一部分) 与附加说明."""
        system = build_system_prompt(
            target,
            field,
            system_prompt=self._system_prompt,
            field_prompts=self._field_prompts,
        )
        notes: list[str] = []
        if has_placeholders(text):
            notes.append(PLACEHOLDER_NOTE)
        if glossary:
            notes.append(glossary_note(glossary))
        return " ".join([system, *notes]), notes

    async def remember(
        self, text: str, target: Language, field: MetadataField, translation: str, *, glossary: Sequence[str] = ()
    ) -> None:
        """把 ``translation`` 写成 ``text`` 的缓存译文, 缓存键与 ``translate`` 相同 (见 ``TranslationCacheWriter``)."""
        text = text.strip()
        if self._cache is None or not text or not translation or is_translation_refusal(translation, text):
            return
        if offline.blocking():
            return  # 离线重算只读: 不回写译文缓存
        # (fork) 放行调模型的重算照常回写, 与 ``_translate_llm`` 写缓存同口径: 重译 (已写进缓存) 比首译差而回退首译时,
        # 不盖掉那行, 之后的离线采用会命中更差的重译, 与重算定下的不一致.
        system, _ = self._field_system(text, target, field, glossary)
        model_name, fallback_from = self.model_name_for(text), None
        # (fork) 回写的是备用型号答过的那份译文时, 型号仍记备用
        for cached in await self._cached(text, target, field):
            if cached.translation == translation:
                if cached.fallback_from:
                    model_name, fallback_from = cached.model, cached.fallback_from
                break
        await self._store(
            text,
            target,
            field,
            system,
            translation,
            model_name,
            model_basis=BASIS_REMEMBERED,
            fallback_from=fallback_from,
        )

    async def has_known_translation(
        self, text: str, target: Language, field: MetadataField, *, glossary: Sequence[str] = ()
    ) -> bool:
        """这份原文 (已是送翻译的写法, 含占位符) 现在是否已有可用译文: 译文缓存里有合格的, 或第二层记着同一份原文译过 (``prior_translations``).
        只读, 不调模型. 基线 (库里已有译文立为基线) 的前提."""
        text = text.strip()
        if not text:
            return False
        system, _ = self._field_system(text, target, field, glossary)
        if self._cache is not None:
            for cached in await self._cached(text, target, field):
                if (
                    not is_garbled(cached.translation)
                    and not is_translation_refusal(cached.translation, text)
                    and rejection_reason(cached.translation, text, system, target, field) is None
                ):
                    return True
        prior = _prior_for(text, field)
        return (
            prior is not None
            and not is_garbled(prior.output)
            and not is_translation_refusal(prior.output, text)
            and rejection_reason(prior.output, text, system, target, field) is None
        )

    async def known_translation_rank(
        self, text: str, target: Language, field: MetadataField, *, glossary: Sequence[str] = ()
    ) -> KnownTranslation | None:
        """翻译这份原文时会沿用的已有译文 (等级、是否来自第二层记录、译文时间); 没有可用的为 ``None``. 选法与 ``_translate_llm`` 相同 (缓存先、第二层后), 只读."""
        text = text.strip()
        if not text:
            return None
        system, _ = self._field_system(text, target, field, glossary)
        if self._cache is not None:
            for cached in await self._cached(text, target, field):
                if (
                    not is_garbled(cached.translation)
                    and not is_translation_refusal(cached.translation, text)
                    and rejection_reason(cached.translation, text, system, target, field) is None
                ):
                    return KnownTranslation(basis_rank(cached.model_basis), False, cached.translated_at)
        prior = _prior_for(text, field)
        if (
            prior is not None
            and not is_garbled(prior.output)
            and not is_translation_refusal(prior.output, text)
            and rejection_reason(prior.output, text, system, target, field) is None
        ):
            return KnownTranslation(basis_rank(prior.basis), True, prior.translated_at)
        return None

    async def has_cached_rows(self, texts: Sequence[str], target: Language, field: MetadataField) -> bool:
        """译文缓存里是否有这些原文 (送翻译的写法) 中任何一份的译文行 (不论合不合格). 只读. 判断「这部片以前译过没有」用."""
        if self._cache is None:
            return False
        for text in dict.fromkeys(t.strip() for t in texts):
            if text and await self._cached(text, target, field):
                return True
        return False

    async def remember_baseline(
        self,
        text: str,
        target: Language,
        field: MetadataField,
        translation: str,
        *,
        stored: str | None = None,
        glossary: Sequence[str] = (),
    ) -> None:
        """基线: 把库里已有的译文立为 ``text`` 的译文, 只记第二层 (这部片自己的译文记录), 之后原文哈希对不上才重译.
        **不写译文缓存**: 缓存按原文哈希跨片共用, 基线只对本片有证据. ``translation`` 是送翻译的写法 (人名换回占位符), ``stored`` 是落库值.
        离线 / 沙盒 (有闸门) 不写."""
        text = text.strip()
        if (
            offline.current_gate() is not None
            or not text
            or not translation
            or is_translation_refusal(translation, text)
        ):
            return  # (fork) 拒答不立基线
        system, _ = self._field_system(text, target, field, glossary)
        emit(
            TranslationEvent(
                field=field,
                target=target,
                input_sha256=_sha256(text),
                prompt_sha256=_sha256(system),
                model=BASELINE_MODEL,
                model_basis=BASIS_BASELINE,
                output=translation,
                cache_hit=False,
                translated_at=datetime.now(UTC),
                stored=stored if stored != translation else None,
            )
        )

    @property
    def model_name(self) -> str:
        """实际在用的模型名 (写进译文记录, 不取配置里可能已改的值)."""
        return str(self._model.model_name)

    def _model_for(self, text: str) -> Model:
        """(fork) 送这段原文用哪个模型: 配了英译模型且原文是罗马字时用它, 否则主模型."""
        return self._english_model if self._english_model is not None and is_romanized(text) else self._model

    def model_name_for(self, text: str) -> str:
        """(fork) 这段原文实际送去的模型名 (写进缓存与翻译记录)."""
        return str(self._model_for(text).model_name)

    def _backup_for(self, model: Model) -> Backup | None:
        """(fork) 英译模型有它自己的备用 (``auto`` 按它自己的档算上一版)."""
        return self._english_backup if model is self._english_model else self._backup

    def has_backup(self, text: str) -> bool:
        """(fork) 这段原文 (去首尾空白) 送去的模型有没有备用型号."""
        return self._backup_for(self._model_for(text.strip())) is not None

    def can_ask_backup(self, text: str) -> bool:
        """(fork) 译文在外面判为不合格时, 还值不值得直接问备用: 有备用, 且这一轮里备用还没为这段原文答出过译文."""
        round_ = _ROUND.get()
        return self.has_backup(text) and (round_ is None or text.strip() not in round_.answered)

    def _answered_name(self, done: _Translated, text: str) -> str:
        """(fork) 写进记录的型号: 备用答的记备用, 别的照旧记这段原文配的主用; 顺带交给 ``answering_models``."""
        if done.fallback_from is None or done.model is None:
            return done.model or self.model_name_for(text)  # 沿用的已有译文记当时出它的型号
        if (round_ := _ROUND.get()) is not None:
            round_.answered.add(text.strip())
        if (answered := _ANSWERED.get()) is not None:
            answered.append(done.model)
        return done.model

    def overview_prompt(self, target: Language, glossary: Sequence[str] = (), *, placeholders: bool = False) -> str:
        """演员简介翻译用的系统提示词 (内置字段说明, 不受影片简介的字段提示词覆盖影响); ``glossary`` 非空时
        追加片商 / 系列名参考表 (排序去重, 同样的名字永远得到同一条提示词, 译文缓存键因此稳定).
        (fork) ``placeholders``: 原文带占位符时才带占位符说明."""
        base = build_system_prompt(
            target, MetadataField.PLOT, system_prompt=self._system_prompt, hint=ACTOR_OVERVIEW_HINT
        )
        prompt = f"{base} {PLACEHOLDER_NOTE if placeholders else NAMES_NOTE}"
        return f"{prompt} {glossary_note(glossary)}" if glossary else prompt

    def overview_prompt_digest(self, target: Language, glossary: Sequence[str] = ()) -> str:
        """``overview_prompt`` 的摘要 (SHA-256 前 12 位), 写进翻译记录, 提示词 (含参考表) 变了摘要就变."""
        return hashlib.sha256(self.overview_prompt(target, glossary, placeholders=True).encode()).hexdigest()[:12]

    async def translate_overview(
        self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str | None:
        """翻译演员简介. 与 ``translate`` 同一套缓存、并发合并、并发上限与限速 (本机模型的显存按整个翻译器算),
        只有字段说明不同. 调用方先判过确实需要翻译; 失败 (重试一次后仍无译文) 返回 ``None``."""
        text = text.strip()
        if not text:
            return None
        held = has_placeholders(text)
        system = self.overview_prompt(target, glossary, placeholders=held)
        notes = [PLACEHOLDER_NOTE if held else NAMES_NOTE, *([glossary_note(glossary)] if glossary else [])]
        if offline.blocking() or _FORCED_BACKUP.get():
            done = await self._translate_llm(
                text, target, MetadataField.PLOT, system, use_cache=use_cache, notes=notes, overview=True
            )
        else:
            done = await self._coalescer.run(
                (_merge_key(text), target, MetadataField.PLOT, system),
                lambda: self._translate_llm(
                    text, target, MetadataField.PLOT, system, use_cache=use_cache, notes=notes, overview=True
                ),
            )
        if done is None:
            return None
        self._answered_name(done, text)  # (fork)
        return done.text  # 演员简介的留痕在 ``actor_overview`` 记录里, 不进影片字段的翻译记录

    def name_prompt(self, target: Language, field: MetadataField) -> str:
        """(fork) 名称中文版的系统提示词 (``field`` 是 ``NAME_HINTS`` 的键)."""
        return build_system_prompt(target, field, system_prompt=self._system_prompt, hint=NAME_HINTS[field])

    async def translate_name(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True
    ) -> str | None:
        """(fork) 翻译一个名字 (演员 / 系列 / 片商 / 厂牌). 与 ``translate`` 同一套缓存、并发合并、并发上限与限速;
        留痕在名称中文版的记录里, 不进影片字段的翻译记录. 失败 (重试一次后仍无译文) 返回 ``None``."""
        text = text.strip()
        if not text:
            return None
        system = self.name_prompt(target, field)
        if offline.blocking() or _FORCED_BACKUP.get():
            done = await self._translate_llm(text, target, field, system, use_cache=use_cache)
        else:
            done = await self._coalescer.run(
                (text, target, field, system),
                lambda: self._translate_llm(text, target, field, system, use_cache=use_cache),
            )
        if done is None:
            return None
        self._answered_name(done, text)  # (fork)
        return done.text

    async def _cached(self, text: str, target: Language, field: MetadataField) -> list[CachedTranslation]:
        """(fork, Q570) 缓存候选, 写法同 ``text``: 先按原文做键的 (存的是名字还原后的译文, 换回这次的占位符),
        后按送翻译写法存的旧行."""
        assert self._cache is not None
        legacy = await self._cache.candidates(text, target, field)
        if not isinstance(text, SentText):
            return legacy
        keyed = await self._cache.candidates(text.original, target, field)
        found = [*(replace(c, translation=_as_sent(c.translation, text.guard)) for c in keyed), *legacy]
        if not found:
            found = await self._older_rows(text, target, field)
        if _FIRST_METHOD.get() == 0:
            return found
        # 排队重译: 有名字被改写的缓存译文不再沿用 (按原文做键后它总能命中, 会永远换不掉)
        return [c for c in found if not _names_wrong(c.translation, text.guard)]

    async def _older_rows(self, text: SentText, target: Language, field: MetadataField) -> list[CachedTranslation]:
        """(fork, Q570, A-04) 没补到原文键的旧行: 术语表加名字前按另一种占位符写法存的."""
        assert self._cache is not None
        for older in _older_writings(text):
            rows = await self._cache.candidates(str(older.text).strip(), target, field)
            usable = [
                replace(c, translation=rewritten)
                for c in rows
                if (rewritten := _rewritten_as(c.translation, older, text.guard)) is not None
            ]
            if usable:
                return usable
        return []

    async def _store(
        self,
        text: str,
        target: Language,
        field: MetadataField,
        system_prompt: str,
        translation: str,
        model: str,
        *,
        model_basis: str = BASIS_OBSERVED,
        retry_strategy: str | None = None,
        fallback_from: str | None = None,
    ) -> datetime:
        """(fork, Q570) 写缓存: 换过占位符的按原文做键、存还原后的译文; 占位符还原不了的照旧按送翻译写法存."""
        assert self._cache is not None
        if isinstance(text, SentText) and (plain := text.guard.restore_whole(translation)) is not None:
            text, translation = text.original, plain
        return await self._cache.put(
            text,
            target,
            field,
            system_prompt,
            translation,
            model,
            model_basis=model_basis,
            retry_strategy=retry_strategy,
            fallback_from=fallback_from,
        )

    async def is_cached_output(self, text: str, field: MetadataField) -> bool:
        return self._cache is not None and await self._cache.has_output(text, field)

    async def _translate_llm(
        self,
        text: str,
        target: Language,
        field: MetadataField,
        system_prompt: str,
        *,
        use_cache: bool,
        notes: Sequence[str] = (),
        overview: bool = False,
    ) -> _Translated | None:
        """合并键内的一次完整翻译: 读缓存, 请求模型, 回写缓存."""
        # 缓存命中即跳过 LLM: 全缓存重刮, 配置不变时不重复翻译, 也避免 temperature 漂移.
        # 命中只看原文 + 目标语言 (+ 字段): 提示词变了、模型换了、术语表改了, 已有译文照样用, 只有原文变了才重新翻译.
        # use_cache=False 时跳过读取 (用户手动重译), 但仍回写以刷新缓存.
        if self._cache is not None and use_cache:
            for cached in await self._cached(text, target, field):
                # 含替换字符的旧缓存是被截断的字节, 拒答是没译出来, 都当作不合格, 取下一条; 全不合格才重译.
                if (
                    not is_garbled(cached.translation)
                    and not is_translation_refusal(cached.translation, text)
                    and rejection_reason(cached.translation, text, system_prompt, target, field) is None
                ):
                    at = datetime.fromisoformat(cached.translated_at) if cached.translated_at else None
                    return _Translated(
                        cached.translation,
                        True,
                        cached.model_basis or "unknown",
                        at,
                        model=cached.model,  # (fork)
                        fallback_from=cached.fallback_from,
                    )
        prior = _prior_for(text, field) if use_cache else None
        # 缓存里没有, 但第二层记着这部片这个字段用同一份原文译过: 原文没变, 沿用 (译文要过同样的质量检查).
        if (
            prior is not None
            and not is_garbled(prior.output)
            and not is_translation_refusal(prior.output, text)
            and rejection_reason(prior.output, text, system_prompt, target, field) is None
        ):
            at = datetime.fromisoformat(prior.translated_at) if prior.translated_at else None
            if self._cache is not None and offline.current_gate() is None and prior.model != BASELINE_MODEL:
                await self._store(
                    text,
                    target,
                    field,
                    system_prompt,
                    prior.output,
                    prior.model,
                    model_basis=BASIS_INFERRED,
                    fallback_from=prior.fallback_from,
                )  # 补回缓存行, 下次直接命中
            return _Translated(
                prior.output,
                True,
                BASIS_INFERRED,
                at,
                model=prior.model,  # (fork)
                fallback_from=prior.fallback_from,
            )
        model = self._model_for(text)  # (fork) 按原文的文字选模型
        model_name = str(model.model_name)
        request = await self._ask_request(text, target, field, system_prompt, model_name, notes, overview)  # (fork)
        # (fork) 几种问法依次试: 现有提示词 -> 极简提示词 -> 分段 -> 日期占位 (简介里有年月日时); 排到队尾的重译从靠后的起 (``asking_from``).
        segments = split_segments(request.source) if field is MetadataField.PLOT else []
        dated = field is MetadataField.PLOT and bool(hold_dates(request.source)[1])
        methods = [0, 1, *([2] if segments else []), *([3] if dated else [])]
        first = _FIRST_METHOD.get()
        backup = self._backup_for(model)
        # (fork) 「上一版」查不到更低版本就是没有备用; 查型号列表要联网, 离线闸门不放行时不查
        if backup is not None and not offline.blocking() and not await self._usable(backup):
            if _FORCED_BACKUP.get():
                return None
            backup = None
        strict = backup is not None  # (fork) 有备用时拒答、截断当场算失败, 拒答与型号不可用不做同型号重试
        fallback_from: str | None = None
        answer: tuple[str, str | None] | _Miss
        try:
            if backup is not None and _FORCED_BACKUP.get():
                # (fork) 主用的译文在翻译器外面判为不合格 (``asking_backup``): 不再问主用
                answer = _Miss(
                    Failure.of(FailureCause.BAD_TRANSLATION, "人名没保住"), TranslationFailureKind.INVALID_OUTPUT
                )
            else:
                answer = await self._pass(
                    model,
                    [m for m in methods if m >= first] or methods[-1:],
                    request,
                    segments,
                    text,
                    target,
                    field,
                    notes,
                    strict=strict,
                )
            # (fork) 备用从第一种问法起, 第一问与主用第一次问逐字相同 (同一个 ``request``), 不带主用的答复
            if isinstance(answer, _Miss) and backup is not None and answer.failure.cause.switches:
                missed = answer
                round_ = _ROUND.get()
                asked = round_.asked if round_ is not None else 0
                answer = await self._pass(
                    backup.model, methods, request, segments, text, target, field, notes, strict=True
                )
                failed = answer.failure if isinstance(answer, _Miss) else None
                if round_ is None or round_.asked > asked:  # 答复是记住的那份就不再记一次调用
                    await self._record_fallback(field, model, missed.failure, backup, failed)
                if failed is None:
                    fallback_from, model_name = model_name, str(backup.model.model_name)
        except offline.ModelCallSkipped:
            return None  # 离线重算: 缓存里没有, 不调模型 (已记「需要模型」)
        if isinstance(answer, _Miss):
            record_failure(field, answer.kind, answer.status, retry=answer.retry)
            return None
        result, retry_tag = answer
        record_success(field)
        translated_at = datetime.now(UTC)
        if self._cache is not None:
            translated_at = await self._store(
                text,
                target,
                field,
                request.system,
                result,
                model_name,
                retry_strategy=retry_tag,
                fallback_from=fallback_from,
            )
        return _Translated(
            result,
            False,
            BASIS_OBSERVED,
            translated_at,
            retry_tag,
            request.system,
            model=model_name if fallback_from else None,
            fallback_from=fallback_from,
        )

    async def _usable(self, backup: Backup) -> bool:
        """(fork) 「上一版」要查过型号列表才知道有没有; 没有更低的版本就是没有备用."""
        if not isinstance(backup.model, PreviousClaudeModel) or await backup.model.resolve() is not None:
            return True
        logger.warning("no previous model to fall back to", backup=backup.name)
        return False

    async def _record_fallback(
        self, field: MetadataField, model: Model, failure: Failure, backup: Backup, backup_failure: Failure | None
    ) -> None:
        """(fork) 记一次换备用; 落库失败不影响翻译."""
        event = FallbackEvent(
            task=f"translate:{field}",
            subject=_SUBJECT.get(),
            primary=self._english_setting if model is self._english_model else self._primary_setting,
            primary_model=str(model.model_name),
            failure=failure,
            backup=backup.name,
            backup_model=str(backup.model.model_name),
            backup_failure=backup_failure,
        )
        record_call(event)
        if self._on_fallback is not None:
            try:
                await self._on_fallback(event)
            except Exception as e:
                logger.warning("fallback record failed", error=str(e))

    async def _pass(
        self,
        model: Model,
        methods: Sequence[int],
        request: AskRequest,
        segments: Sequence[tuple[str, str]],
        text: str,
        target: Language,
        field: MetadataField,
        notes: Sequence[str],
        *,
        strict: bool,
    ) -> tuple[str, str | None] | _Miss:
        """(fork) 用一个型号走完问法链: 返回 (译文, 走过的重问策略), 没有可用译文返回原因 (不在这里记失败)."""
        retry_tag: str | None = None  # 走过重问时的策略标识, 之后的失败记录都带上
        result = ""
        invalid: str | None = None
        for method in methods:
            if method:
                retry_tag = _STRATEGIES[method]
                if invalid is not None:
                    logger.warning(
                        "translation looks invalid, retrying", field=str(field), reason=invalid, strategy=retry_tag
                    )
            answered = await self._attempt(method, model, request, segments, text, target, field, notes, strict=strict)
            if isinstance(answered, _Miss):
                return answered
            result, echoes, unfit = answered
            invalid = next(
                (r for source in echoes if (r := rejection_reason(result, text, source, target, field))), None
            )
            if invalid is None and has_entity(result) and not has_entity(text):
                invalid = "html_entity"
            if invalid is None and is_garbled(result):
                # (fork) 译文混进解码失败的字符 (U+FFFD): 同样换提示词再问一次
                invalid = "replacement_character"
            invalid = invalid or (unfit[0] if unfit else None)  # (fork) 有一句重问后仍不合格: 整篇不采用
            if invalid is None:
                if retry_tag:
                    logger.info("translation recovered by retry", field=str(field), strategy=retry_tag)
                break
        bad = _Miss(Failure.of(FailureCause.BAD_TRANSLATION), TranslationFailureKind.INVALID_OUTPUT, retry=retry_tag)
        if invalid is not None:
            detail = _rejected_detail(result, text, target, field) or (
                _rejected_detail(unfit[1], unfit[2], target, field) if unfit else None
            )
            logger.warning(
                "translation still invalid, dropped",
                field=str(field),
                reason=invalid,
                strategy=retry_tag,
                detail=detail,
            )
            return bad
        if is_garbled(result):
            # 模型输出里混进解码失败的字符: 视为没拿到译文, 不写缓存, 调用方保留原文.
            logger.warning("translation contains replacement character, dropped", field=str(field))
            return bad
        if is_translation_refusal(result, text):
            # 模型拒绝翻译 (内容审核): 拒答不是译文, 同样不写缓存, 调用方保留原文、下次刮削重试.
            logger.warning("translation refused by model, dropped", field=str(field))
            return _Miss(Failure.of(FailureCause.REFUSAL), TranslationFailureKind.INVALID_OUTPUT, retry=retry_tag)
        return result, retry_tag

    async def _attempt(
        self,
        method: int,
        model: Model,
        request: AskRequest,
        segments: Sequence[tuple[str, str]],
        text: str,
        target: Language,
        field: MetadataField,
        notes: Sequence[str],
        *,
        strict: bool,
    ) -> tuple[str, tuple[str, ...], tuple[str, str, str] | None] | _Miss:
        """(fork) 按第 ``method`` 种问法问一次: 返回 (换回占位符的译文, 查提示词回显要对照的文字, 重问后仍不合格的那一句的
        ``(原因, 译文, 原句)``); 没拿到时返回原因."""
        if method == 0:
            answer = await self._ask(
                model,
                system_prompt=request.system,
                user_prompt=request.user,
                field=field,
                source=text,
                strict=strict,
            )
            if isinstance(answer, _Miss):
                return answer
            return self._settled(answer, request, text), (request.echo_source,), None
        # 重问必须换请求: 同样的提示词与参数会得到同样的输出 (本机模型对长提示词陷入回显时尤其如此),
        # 所以换极简提示词并调高温度. 回显的是哪份提示词就按哪份判, 也覆盖首次的提示词.
        sakura = is_sakura(str(model.model_name))
        settings = ModelSettings(temperature=RETRY_TEMPERATURE)
        strategy = _STRATEGIES[method]
        piece_notes = _notes_for(text, request.source, notes)
        if method == 2:
            pieces = list(segments)
        elif method == 3:
            pieces = split_sentences(request.source)
        else:
            pieces = [(request.source, "")]
        answers: list[str] = []
        echoes: list[str] = []
        unfit: tuple[str, str, str] | None = None

        async def ask(piece: str, extra: Sequence[str]) -> str | _Miss:
            system, user = build_retry_prompts(target, piece, extra, sakura=sakura)
            echoes.append(f"{system} {user}".replace(piece, " "))
            return await self._ask(
                model,
                system_prompt=system,
                user_prompt=user,
                field=field,
                source=text,
                strict=strict,
                settings=settings,
                retry=strategy,
            )

        for piece, gap in pieces:
            answer = await ask(piece, piece_notes)
            if isinstance(answer, _Miss):
                return answer
            if method == 3 and (reason := blocking_reason(check_translation(answer, piece, target))) is not None:
                # 合格的句子留下, 只重问不合格的这一句: 日期换成占位符, 模型看不到数字就编不出来
                masked, held = hold_dates(piece)
                extra = piece_notes if PLACEHOLDER_NOTE in piece_notes else [PLACEHOLDER_NOTE, *piece_notes]
                for _ in range(_HELD_TRIES if held else 0):
                    again = await ask(masked, extra)
                    if isinstance(again, _Miss):
                        return again
                    released = release_dates(again, masked, held)  # 占位符丢了 / 多了的不要
                    if released is not None and blocking_reason(check_translation(released, piece, target)) is None:
                        answer = released
                        break
                else:  # 没得占位, 或重问几次仍不合格
                    unfit = unfit or (reason, answer, piece)
            answers.append(answer + gap)
        return self._settled("".join(answers), request, text), (*dict.fromkeys(echoes), request.echo_source), unfit

    @staticmethod
    def _settled(answer: str, request: AskRequest, text: str) -> str:
        """(fork) 替身换回占位符; 原文没有实体而译文有 (模型把 ' 写成 &#39; 之类) 的解码.
        全角写坏的实体 (``＆#39;``) 不论原文有没有都解: 它不会是有意写的."""
        result = request.settle(answer)
        invented = has_entity(result) and not has_entity(text)
        return decode_entities(result) if invented or has_fullwidth_entity(result) else result

    async def _ask_request(
        self,
        text: str,
        target: Language,
        field: MetadataField,
        system_prompt: str,
        model_name: str,
        notes: Sequence[str],
        overview: bool,
    ) -> AskRequest:
        """(fork) 这次请求发什么: 默认是 ``system_prompt`` 加原文; sakura 系模型译日文简介时换问法, 见 ``ask_style``.
        ``overview`` 为真是演员简介: 字段说明固定, 不看影片简介的自定义说明."""
        general = configured_request(text, system_prompt)
        customized = (self._system_prompt or "").strip() or (
            not overview and self._field_prompts.get(field, "").strip()
        )
        if (
            customized
            or field is not MetadataField.PLOT
            or target is not Language.ZH_CN
            or not is_sakura(model_name)
            or not _KANA.search(text)
        ):
            return general
        dressed = dress(maker_names(text) if overview else plain_words(text), current_roles(), current_turn())
        requests = sakura_requests(
            dressed.text,
            build_retry_prompts(target, dressed.text, _notes_for(text, dressed.text, notes), sakura=True),
            general if overview else None,
            dressed.undress,
        )
        if self._cache is None:
            return requests[0]
        asked = await self._cache.asked_at(
            _original(text) or text, target, field, model_name, [r.system for r in requests]
        )
        return next_request(requests, asked)

    def _model_turn(self, model: Model) -> AbstractAsyncContextManager[None]:
        """(fork) 轮到这个模型才放行 (日文的主模型优先, 英译模型等日文译完); 没设英译模型时不等."""
        return self._switch.use(model is not self._english_model) if self._switch is not None else nullcontext()

    async def _ask(
        self,
        model: Model,
        *,
        system_prompt: str,
        user_prompt: str,
        field: MetadataField,
        source: str,
        strict: bool,
        settings: ModelSettings | None = None,
        retry: str | None = None,
    ) -> str | _Miss:
        """(fork) 问备用时, 一轮里逐字相同的请求只发一次 (``translating_for``), 见 ``_ask_once``."""
        round_ = _ROUND.get()
        key = (str(model.model_name), system_prompt, user_prompt, repr(settings))
        backup = model is not self._model and model is not self._english_model
        if backup and round_ is not None and key in round_.answers:
            return round_.answers[key]
        answer = await self._ask_once(
            model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            field=field,
            source=source,
            strict=strict,
            settings=settings,
            retry=retry,
        )
        if backup and round_ is not None:
            round_.asked += 1
            if isinstance(answer, str) or answer.failure.cause.immediate:  # 超时等下次仍可再问
                round_.answers[key] = answer
        return answer

    async def _ask_once(
        self,
        model: Model,
        *,
        system_prompt: str,
        user_prompt: str,
        field: MetadataField,
        source: str,
        strict: bool,
        settings: ModelSettings | None = None,
        retry: str | None = None,
    ) -> str | _Miss:
        """单轮请求. 重试由 SDK 客户端承担; 无内容或抛异常时返回原因, 不抛异常 (离线重算的闸门拦下时抛 ``ModelCallSkipped``, 由 ``_translate_llm`` 收住).

        (fork) ``strict`` (有备用型号, 或问的就是备用): 拒答、被拦、型号不可用不做同型号重试, 拒答与截断当场算没拿到."""
        offline.check(f"translate:{field}")
        paused = self._gate.reason
        if paused is Pause.SERVICE_DOWN or (paused is Pause.MODEL_MISSING and model is self._model):
            # (fork) 看守在等条件 (服务没起 / 主模型不在列表里): 不发请求, 记同一类失败, 译文留给条件满足后的自动重译.
            # 看守只查主模型, 英译模型缺失不合闸, 只按下面的时间冷却
            if paused is Pause.SERVICE_DOWN:
                return _Miss(Failure.of(FailureCause.UNREACHABLE), TranslationFailureKind.UNREACHABLE, retry=retry)
            return _Miss(  # 看守只管本机服务: 模型没起来是等它, 不换备用 (E-15)
                Failure.of(FailureCause.LOCAL_MODEL_MISSING),
                TranslationFailureKind.MODEL_NOT_FOUND,
                MODEL_NOT_FOUND_STATUS,
                retry,
            )
        guarded = self._gate.supervised and model is self._model  # (fork) 主模型有看守时只听闸: 开闸即恢复 (E-15)
        if not guarded and time.monotonic() < self._model_missing_until.get(str(model.model_name), 0.0):
            # (fork) 没有看守时的兜底 (英译、备用模型总走这里): 刚确认过这个模型不存在 (404), 冷却期内不再发请求, 直接记同一个固定失败
            cause = FailureCause.LOCAL_MODEL_MISSING if self._local_service else FailureCause.MODEL_UNAVAILABLE
            return _Miss(Failure.of(cause), TranslationFailureKind.MODEL_NOT_FOUND, MODEL_NOT_FOUND_STATUS, retry)
        system_parts = [SystemPromptPart(content=system_prompt)] if system_prompt else []  # (fork) 空的不发
        messages: list[ModelMessage] = [ModelRequest(parts=[*system_parts, UserPromptPart(content=user_prompt)])]
        # 请求失败 (含超时) 自动重试一次; 重试同样先拿并发名额, 不在占着名额时等待.
        response = None
        for attempt in (1, 2):
            async with (
                self._model_turn(model),  # (fork) 模型轮换在拿名额之前: 等着的英文请求不占名额, 见 ``model_switch``
                self._slots,
                offline.shared_slot("llm", "translate", self._limiter.time_period),
                self._limiter,
            ):  # (fork) shared_slot: 重算子进程共用名额与发起间隔
                try:
                    response = await model_request(model, messages, model_settings=settings)
                    break
                except Exception as e:
                    kind, status_code = classify_exception(e)
                    failure = classify_error(e, local_service=self._local_service)  # (fork)
                    if kind in PERMANENT_KINDS:
                        # (fork) 固定失败 (模型 / 接口不存在): 重试也不会变好, 不重试; 翻译器冷却一段时间, 免得每部片都白问一遍
                        self._model_missing_until[str(model.model_name)] = (
                            time.monotonic() + MODEL_MISSING_COOLDOWN_SECONDS
                        )
                        if model is self._model:
                            self._gate.report(Pause.MODEL_MISSING)  # (fork) 有看守时: 合闸、等模型出现
                        logger.warning(
                            "LLM model not found, not retrying",
                            status_code=status_code,
                            kind=str(kind),
                            endpoint=self._endpoint
                            or None,  # 地址类别 (主机类别:路径形状): 区分模型名不对与地址路径配错
                            error=str(e),
                        )
                        return _Miss(failure, kind, status_code, retry)
                    if attempt == 1 and not (strict and failure.cause.immediate):
                        logger.info("LLM request failed, retrying once", error=str(e))
                        continue
                    logger.warning("LLM request failed, retries exhausted", error=str(e))
                    if kind is TranslationFailureKind.UNREACHABLE:
                        self._gate.report(Pause.SERVICE_DOWN)  # (fork) 有看守时: 合闸、由软件起服务后再试
                    return _Miss(failure, kind, status_code, retry)
        assert response is not None
        text = response.text
        cleaned = _THINK.sub("", text).strip() if text else None
        cause: FailureCause | None = None
        if response.finish_reason == "content_filter":  # (fork) 接口分类器拒答, 答了一半的也不用
            refused = attempt_from_response(response).failure
            assert refused is not None
            logger.warning("translation refused by model, dropped", field=str(field))
            return _Miss(refused, TranslationFailureKind.INVALID_OUTPUT, retry=retry)
        if not cleaned:
            cause = FailureCause.TRUNCATED if response.finish_reason == "length" else FailureCause.EMPTY
        elif strict and response.finish_reason == "length":
            cause = FailureCause.TRUNCATED
        elif strict and is_translation_refusal(cleaned, source):
            logger.warning("translation refused by model, dropped", field=str(field))
            cause = FailureCause.REFUSAL
        if cause is not None or not cleaned:
            return _Miss(Failure.of(cause or FailureCause.EMPTY), TranslationFailureKind.INVALID_OUTPUT, retry=retry)
        return cleaned


def build_translator(
    *,
    enabled: bool,
    api_type: ApiType,
    api_key: str | None,
    base_url: str,
    model: str,
    rate_limit: float,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    timeout: float = DEFAULT_TIMEOUT,
    proxy: str | None = None,
    system_prompt: str | None = None,
    field_prompts: Mapping[MetadataField, str] | None = None,
    cache: TranslationCache | None = None,
    coalescer: TranslationCoalescer | None = None,
    gate: TranslationGate | None = None,
    english_model: str = "",
    fallback_model: str = "",
    on_fallback: FallbackSink | None = None,
    cli_client: ClaudeCliClient | None = None,
    cli_model: str = "",
) -> LLMTranslator | None:
    """未启用或缺密钥时返回 ``None``. ``cache`` 与 ``coalescer`` 热重载时复用同一实例.
    ``english_model``: (fork) 原文是罗马字时用的模型 (同一服务地址与密钥); 空或与 ``model`` 相同时不另建.
    ``fallback_model``: (fork) 备用型号 (设置 ``llm.fallback_model`` 的写法), 空 = 不用备用; 两个主用模型各按自己的型号算.
    ``on_fallback``: (fork) 走了备用的调用记录交给它."""
    if cli_client is not None:  # (fork, Q586) 订阅方式: 不需要接口密钥, 走 Claude Code
        return _build_cli_translator(
            enabled=enabled,
            client=cli_client,
            model=cli_model,
            fallback_model=fallback_model,
            cache=cache,
            coalescer=coalescer,
            rate_limit=rate_limit,
            max_concurrency=max_concurrency,
            system_prompt=system_prompt,
            field_prompts=field_prompts,
            gate=gate,
            on_fallback=on_fallback,
        )
    if not enabled or not api_key:
        return None
    # 翻译路径自建传输客户端 (proxy + 超时) 并交给 provider; 助理不传, 由 pydantic-ai 构造默认客户端.
    http_client = llm_http_client(base_url, proxy=proxy, timeout=timeout)  # (fork) 本机模型不走代理
    catalog = ModelCatalog()  # (fork) 主用与备用共用一份型号列表

    def build(name: str, previous_of: str | None = None) -> Model:
        return build_model(
            api_type,
            base_url=base_url,
            api_key=api_key,
            model=name,
            http_client=http_client,
            sdk_retries_timeouts=False,  # (fork)
            catalog=catalog,
            previous_of=previous_of,
        )

    def backup_of(primary: str) -> Backup | None:  # (fork)
        plan = plan_backup(primary, fallback_model, ModelSightings())
        if plan is None:
            return None
        if api_type is ApiType.ANTHROPIC:  # 「最新 / 上一版」写法由模型自己查型号列表换算
            return Backup(build(plan.name, plan.previous_of), plan.name)
        return Backup(build(plan.model), plan.name) if plan.model is not None else None

    english = english_model.strip() if english_model.strip() != model else ""
    return LLMTranslator(
        build(model),
        cache,
        coalescer=coalescer,
        rate_limit=rate_limit,
        max_concurrency=max_concurrency,
        system_prompt=system_prompt,
        field_prompts=field_prompts,
        endpoint=f"{api_type}/{endpoint_category(base_url)}",
        gate=gate,
        english_model=build(english) if english else None,
        backup=backup_of(model),
        english_backup=backup_of(english) if english else None,
        local_service=is_local_service(base_url),
        on_fallback=on_fallback,
        primary_setting=model,
        english_setting=english,
    )


def _build_cli_translator(
    *,
    enabled: bool,
    client: ClaudeCliClient,
    model: str,
    fallback_model: str,
    cache: TranslationCache | None,
    coalescer: TranslationCoalescer | None,
    rate_limit: float,
    max_concurrency: int,
    system_prompt: str | None,
    field_prompts: Mapping[MetadataField, str] | None,
    gate: TranslationGate | None,
    on_fallback: FallbackSink | None,
) -> LLMTranslator | None:
    """(fork, Q586) 走订阅的翻译器: 备用型号照 ``llm.fallback_model`` (认不出具体型号时不用备用)."""
    if not enabled or not model:
        return None
    plan = plan_backup(model, fallback_model, ModelSightings())
    backup = None
    if plan is not None and plan.model is not None:
        backup = Backup(cli_translate_model(client, plan.model), plan.name)
    return LLMTranslator(
        cli_translate_model(client, model),
        cache,
        coalescer=coalescer,
        rate_limit=rate_limit,
        max_concurrency=max_concurrency,
        system_prompt=system_prompt,
        field_prompts=field_prompts,
        endpoint="claude_cli",
        gate=gate,
        backup=backup,
        on_fallback=on_fallback,
        primary_setting=model,
    )
