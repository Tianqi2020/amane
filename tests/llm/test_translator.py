"""LLM 翻译器单元测试.

请求经 pydantic-ai ``FunctionModel`` 或 SDK 客户端的 MockTransport 驱动, 不触网. 覆盖:
- 跨语系走 LLM, 中文走 zhconv, 已是目标语言不动 的分流
- 重试次数直通 SDK, 重试耗尽返回 None (不抛异常), 思维链剥离, 空结果
- build_translator 的装配开关与代理客户端
- 自定义提示词进入请求, 以及提示词变化后的缓存失效
"""

import asyncio
from collections.abc import Mapping, Sequence

import aiosqlite
import httpx2
import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.enums import ApiType, Language, MetadataField
from amane.llm import LLMTranslator, TranslationCache, build_system_prompt, build_translator, term_guard, transport
from amane.llm import translator as translator_module
from amane.llm.cache import CachedTranslation
from amane.llm.failures import TranslationFailureKind, collect_failures
from amane.llm.translation_log import translation_log
from amane.llm.translator import invalid_translation_reason
from tests.helpers import wait_until

MODEL = "function:respond:"  # 测试里 FunctionModel 的 model_name
_SYSTEM_ZH = build_system_prompt(Language.ZH_CN, MetadataField.TITLE)


def _tr(row: CachedTranslation | None) -> str:
    """缓存行的译文 (没有行时测试直接失败)."""
    assert row is not None
    return row.translation


def _prompts(messages: Sequence[ModelMessage]) -> tuple[str, str]:
    """取出最后一次请求的 system 与 user 文本."""
    request = messages[-1]
    assert isinstance(request, ModelRequest)
    system = "".join(part.content for part in request.parts if isinstance(part, SystemPromptPart))
    user = "".join(
        part.content for part in request.parts if isinstance(part, UserPromptPart) and isinstance(part.content, str)
    )
    return system, user


def _recording_model(result: str | None = "TRANSLATED") -> tuple[FunctionModel, list[tuple[str, str]]]:
    """记录请求内容并返回固定正文的模型."""
    calls: list[tuple[str, str]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(_prompts(messages))
        return ModelResponse(parts=[TextPart(result or "")])

    return FunctionModel(respond), calls


def _gate_model(result: str = "译文") -> tuple[FunctionModel, asyncio.Event, asyncio.Event, list[str]]:
    """首个请求阻塞在 release 上, 用于构造确定的并发窗口; 返回模型、开始与放行事件、请求过的原文."""
    started = asyncio.Event()
    release = asyncio.Event()
    users: list[str] = []

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        users.append(_prompts(messages)[1])
        started.set()
        await release.wait()
        return ModelResponse(parts=[TextPart(result)])

    return FunctionModel(respond), started, release, users


def _translator(
    model: Model,
    cache: TranslationCache | None = None,
    *,
    system_prompt: str | None = None,
    field_prompts: Mapping[MetadataField, str] | None = None,
) -> LLMTranslator:
    """rate_limit 拉高: 用例内的连续调用不等待限速."""
    return LLMTranslator(model, cache, rate_limit=100.0, system_prompt=system_prompt, field_prompts=field_prompts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,target,model_called",
    [
        # 跨语系 → 调模型
        ("こんにちは世界", Language.ZH_CN, True),
        ("Hello world", Language.ZH_CN, True),
        # 排版字符与变音字母不改分流
        ("It won’t stop", Language.ZH_CN, True),
        ("Café Müller", Language.ZH_CN, True),
        # 中文标题带中点 U+30FB 不判日文
        ("Rei Lakeside Lovers・神木麗", Language.ZH_CN, False),
        # 中文内部 → zhconv, 不调模型
        ("後愛上你", Language.ZH_CN, False),
        ("你好世界", Language.ZH_CN, False),
        # 中文源 + 非中文目标: 设计不覆盖该方向 (现实目标皆中文), 不调模型
        ("你好世界", Language.JP, False),
        # 已是目标语言 → 不调模型
        ("Hello world", Language.EN, False),
        ("こんにちは", Language.JP, False),
        # 空串 → 不调模型
        ("", Language.ZH_CN, False),
        ("   ", Language.ZH_CN, False),
    ],
)
async def test_translate_routing(text, target, model_called):
    model, calls = _recording_model()
    t = _translator(model)
    await t.translate(text, target, MetadataField.TITLE)
    assert bool(calls) == model_called


@pytest.mark.asyncio
async def test_zhconv_conversion():
    """繁→简由内置 zhconv 完成, 不经模型."""
    model, calls = _recording_model()
    t = _translator(model)
    assert await t.translate("後愛上你", Language.ZH_CN, MetadataField.TITLE) == "后爱上你"
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,target,expected",
    [
        # 已是目标变体: 直接返回 None, 不得二次改写
        ("头发", Language.ZH_CN, None),
        ("干擾", Language.ZH_TW, None),
        ("公里", Language.ZH_TW, None),
        # 变体不一致时转换
        ("頭髮", Language.ZH_CN, "头发"),
        ("干扰", Language.ZH_TW, "干擾"),
        ("这次來拍", Language.ZH_CN, "这次来拍"),  # 混合文本
        # 共用字: 转换等于原文
        ("你好世界", Language.ZH_CN, None),
    ],
)
async def test_chinese_variant_conversion(text, target, expected):
    t = _translator(_recording_model()[0])
    assert await t.translate(text, target, MetadataField.TITLE) == expected


@pytest.mark.asyncio
async def test_common_chars_return_none():
    """共用字 (简繁同形): 转换后等于原文 → None (调用方保留原值)."""
    t = _translator(_recording_model()[0])
    assert await t.translate("你好世界", Language.ZH_CN, MetadataField.TITLE) is None


@pytest.mark.asyncio
async def test_already_target_lang_returns_none():
    t = _translator(_recording_model()[0])
    assert await t.translate("Hello world", Language.EN, MetadataField.TITLE) is None
    assert await t.translate("こんにちは", Language.JP, MetadataField.PLOT) is None


@pytest.mark.asyncio
async def test_llm_path_returns_model_result():
    t = _translator(_recording_model("译文")[0])
    assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) == "译文"


@pytest.mark.asyncio
async def test_empty_model_result_returns_none():
    """模型返回空正文 → translate 返回 None, 不抛."""
    t = _translator(_recording_model("")[0])
    assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) is None


@pytest.mark.asyncio
async def test_request_failure_returns_none(monkeypatch):
    """请求持续失败时 translate 返回 None (调用方保留原值), 不向上抛异常."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        # retry-after 让 SDK 不需要真实退避等待.
        return httpx2.Response(500, json={"error": {"message": "blocked"}}, headers={"retry-after": "0.01"})

    def mock_client(
        *,
        proxy: str | None = None,
        timeout: httpx2.Timeout | None = None,
        follow_redirects: bool = False,
        trust_env: bool = True,
        transport: object = None,  # (fork)
    ) -> httpx2.AsyncClient:
        """顶替翻译自建的传输客户端: 请求由 MockTransport 承载, 不触网."""
        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(transport, "AsyncClient", mock_client)
    t = build_translator(
        enabled=True,
        api_type=ApiType.CHAT,
        api_key="test-key",
        base_url="https://api.example/v1",
        model="test-model",
        rate_limit=100.0,
    )
    assert t is not None
    assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) is None


def _translator_over(handler, monkeypatch):
    def mock_client(
        *,
        proxy: str | None = None,
        timeout: httpx2.Timeout | None = None,
        follow_redirects: bool = False,
        trust_env: bool = True,
        transport: object = None,  # (fork)
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(transport, "AsyncClient", mock_client)
    t = build_translator(
        enabled=True,
        api_type=ApiType.CHAT,
        api_key="test-key",
        base_url="https://api.example/v1",
        model="test-model",
        rate_limit=100.0,
    )
    assert t is not None
    return t


@pytest.mark.asyncio
async def test_success_counted_only_for_real_requests(cache):
    """真发出请求拿到译文计一次成功; 缓存命中与无需翻译不计."""
    from amane.llm.failures import collect_failures

    t = _translator(_recording_model("译文")[0], cache)
    with collect_failures() as rec:
        assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) == "译文"
        assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) == "译文"  # 缓存命中
        assert await t.translate("你好", Language.ZH_CN, MetadataField.TITLE) is None  # 已是目标语言
    assert rec.successes == 1 and rec.failures == []


@pytest.mark.asyncio
async def test_failure_reason_collected_for_http_status(monkeypatch):
    """网关 502: 开了收集器时记下 http_error 与状态码; 没开收集器时行为不变 (返回 None)."""
    from amane.llm.failures import TranslationFailureKind, collect_failures

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(502, json={"error": {"message": "bad gateway"}}, headers={"retry-after": "0.01"})

    t = _translator_over(handler, monkeypatch)
    with collect_failures() as rec:
        assert await t.translate("Hello", Language.ZH_CN, MetadataField.PLOT) is None
    assert [(e.field, e.kind, e.status_code) for e in rec.failures] == [
        (MetadataField.PLOT, TranslationFailureKind.HTTP_ERROR, 502)
    ]
    assert await t.translate("Hello", Language.ZH_CN, MetadataField.PLOT) is None


@pytest.mark.asyncio
async def test_failure_reason_collected_for_connection_error(monkeypatch):
    """连不上翻译服务: 记 unreachable."""
    from amane.llm.failures import TranslationFailureKind, collect_failures

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    t = _translator_over(handler, monkeypatch)
    with collect_failures() as rec:
        assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) is None
    assert [e.kind for e in rec.failures] == [TranslationFailureKind.UNREACHABLE]


@pytest.mark.asyncio
async def test_empty_result_recorded_as_invalid_output():
    from amane.llm.failures import TranslationFailureKind, collect_failures

    t = _translator(_recording_model("")[0])
    with collect_failures() as rec:
        assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) is None
    assert [e.kind for e in rec.failures] == [TranslationFailureKind.INVALID_OUTPUT]


@pytest.mark.asyncio
async def test_think_block_stripped():
    """思维链写在正文里 (不是 ``ThinkingPart``) 时剥离, 只留译文."""
    t = _translator(_recording_model("<think>先分析</think> 译文 ")[0])
    assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) == "译文"


@pytest.mark.parametrize(
    "enabled,api_key,expected_none",
    [
        (False, "key", True),  # 未启用
        (True, None, True),  # 缺密钥
        (True, "", True),  # 空密钥
        (True, "key", False),  # 正常装配
    ],
)
def test_build_translator_gating(enabled, api_key, expected_none):
    t = build_translator(
        enabled=enabled,
        api_type=ApiType.CHAT,
        api_key=api_key,
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
        rate_limit=2.0,
    )
    assert (t is None) == expected_none


@pytest.mark.parametrize(
    ("english_model", "expected"),
    [
        ("", "gpt-4o-mini"),  # 没配: 罗马字原文也送主模型
        ("   ", "gpt-4o-mini"),  # 只有空白算没配
        ("gpt-4o-mini", "gpt-4o-mini"),  # 与主模型相同: 不另建
        (" qwen-x ", "qwen-x"),  # 配了别的模型: 罗马字原文送它 (去掉两端空白)
    ],
)
def test_build_translator_english_model_routes_romanized_text(english_model: str, expected: str) -> None:
    """(fork) ``llm.english_model``: 罗马字原文送哪个模型; 日文原文总送主模型."""
    t = build_translator(
        enabled=True,
        api_type=ApiType.CHAT,
        api_key="key",
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
        rate_limit=2.0,
        english_model=english_model,
    )
    assert t is not None
    assert t.model_name_for("Hello world, an English plot.") == expected
    assert t.model_name_for("日本語の文章です") == "gpt-4o-mini"


@pytest.mark.asyncio
async def test_build_translator_builds_proxy_client(monkeypatch):
    """proxy 与超时进入翻译自建的传输客户端, 并作为 ``http_client`` 交给共享 model 工厂."""
    captured: dict[str, object] = {}
    real_client = httpx2.AsyncClient

    def recording_client(
        *,
        proxy: str | None = None,
        timeout: httpx2.Timeout | None = None,
        follow_redirects: bool = False,
        trust_env: bool = True,
        transport: object = None,  # (fork)
    ) -> httpx2.AsyncClient:
        client = real_client(proxy=proxy, timeout=timeout, follow_redirects=follow_redirects, trust_env=trust_env)
        captured.update(proxy=proxy, client=client)
        return client

    def fake_build_model(
        api_type: ApiType,
        *,
        base_url: str,
        api_key: str | None,
        model: str,
        http_client: httpx2.AsyncClient | None = None,
        sdk_retries_timeouts: bool = True,
        catalog: object = None,  # (fork)
        previous_of: str | None = None,  # (fork)
    ) -> FunctionModel:
        captured.update(api_type=api_type, http_client=http_client)
        return _recording_model()[0]

    monkeypatch.setattr(transport, "AsyncClient", recording_client)
    monkeypatch.setattr(translator_module, "build_model", fake_build_model)
    t = build_translator(
        enabled=True,
        api_type=ApiType.ANTHROPIC,
        api_key="key",
        base_url="https://api.example/v1",
        model="test-model",
        rate_limit=2.0,
        proxy="http://proxy.example:8080",
    )
    assert t is not None
    client = captured["client"]
    assert isinstance(client, httpx2.AsyncClient)
    assert captured["proxy"] == "http://proxy.example:8080"
    assert client.timeout.read == client.timeout.connect == 60.0  # (fork) pool 故意错开一点, 见 transport
    assert captured["api_type"] is ApiType.ANTHROPIC
    assert captured["http_client"] is client
    await client.aclose()


# --- 译文缓存 ---


@pytest.fixture
def cache(tmp_path):
    return TranslationCache(tmp_path / "translations.db")


@pytest.mark.asyncio
async def test_cache_roundtrip(cache):
    assert await cache.get("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL) is None
    await cache.put("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, "你好", MODEL)
    assert _tr(await cache.get("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)) == "你好"
    await cache.close()


@pytest.mark.asyncio
async def test_cache_key_components(cache):
    """target / field / 提示词 都参与键: 任一不同即为独立条目."""
    await cache.put("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, "标题译", MODEL)
    assert await cache.get("Hello", Language.ZH_TW, MetadataField.TITLE, _SYSTEM_ZH, MODEL) is None  # target 不同
    assert await cache.get("Hello", Language.ZH_CN, MetadataField.PLOT, _SYSTEM_ZH, MODEL) is None  # field 不同
    assert await cache.get("World", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL) is None  # 文本不同
    # 提示词不同: 同一文本在另一份提示词下没有可用译文
    other = build_system_prompt(Language.ZH_CN, MetadataField.TITLE, system_prompt="只用中性词汇.")
    assert await cache.get("Hello", Language.ZH_CN, MetadataField.TITLE, other, MODEL) is None
    await cache.close()


@pytest.mark.asyncio
async def test_legacy_cache_schema_reset(tmp_path):
    """旧版表不含提示词列: 打开时旧表改名保留并重建新表, 不因缺列报错."""
    path = tmp_path / "translations.db"
    conn = await aiosqlite.connect(path)
    await conn.execute(
        "CREATE TABLE translations ("
        " text_hash TEXT NOT NULL, target TEXT NOT NULL, field TEXT NOT NULL,"
        " translation TEXT NOT NULL, PRIMARY KEY (text_hash, target, field))"
    )
    await conn.execute(
        "INSERT INTO translations (text_hash, target, field, translation) VALUES (?, ?, ?, ?)",
        ("deadbeef", Language.ZH_CN, MetadataField.TITLE, "旧译文"),
    )
    await conn.commit()
    await conn.close()

    cache = TranslationCache(path)
    assert await cache.get("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL) is None
    await cache.put("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, "新译文", MODEL)
    assert _tr(await cache.get("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)) == "新译文"
    await cache.close()

    # 旧表不删, 改名保留, 旧译文仍在 (换了模型可能复现不出).
    conn = await aiosqlite.connect(path)
    async with conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'translations_old_%'"
    ) as cur:
        old_tables = [str(row[0]) async for row in cur]
    assert len(old_tables) == 1
    async with conn.execute(f'SELECT translation FROM "{old_tables[0]}"') as cur:
        assert [row[0] async for row in cur] == ["旧译文"]
    await conn.close()


@pytest.mark.asyncio
async def test_cache_persists_across_connections(tmp_path):
    """缓存落盘: 新建连接 (模拟重启) 仍可命中."""
    path = tmp_path / "translations.db"
    c1 = TranslationCache(path)
    await c1.put("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, "你好", MODEL)
    await c1.close()
    c2 = TranslationCache(path)
    assert _tr(await c2.get("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)) == "你好"
    await c2.close()


@pytest.mark.asyncio
async def test_translator_uses_cache_on_repeat(cache):
    """重复翻译同一文本只调一次模型 - 这是全缓存重刮不重译的核心保证."""
    model, calls = _recording_model("译文")
    t = _translator(model, cache)
    first = await t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE)
    second = await t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE)
    assert first == second == "译文"
    assert len(calls) == 1  # 第二次命中缓存
    await cache.close()


@pytest.mark.asyncio
async def test_translator_custom_prompt_reaches_model(cache):
    """自定义指令与字段说明进入 system 提示词, 原文仍作 user 提示词."""
    model, calls = _recording_model("译文")
    t = _translator(
        model,
        system_prompt="只用中性词汇.",
        field_prompts={MetadataField.TITLE: "标题不超过 30 字."},
    )
    await t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE)
    system, user = calls[0]
    assert "只用中性词汇." in system
    assert "标题不超过 30 字." in system
    assert user == "Hello world"


@pytest.mark.asyncio
async def test_translator_prompt_change_keeps_cached_translation(cache):
    """改提示词不让已有译文失效 (用户 12-17 定: 只有原文变了才重译): 同一文本仍命中旧译文, 不调模型."""
    model, calls = _recording_model("译文")
    before = _translator(model, cache)
    assert await before.translate("Hello world", Language.ZH_CN, MetadataField.TITLE) == "译文"
    assert len(calls) == 1

    after = _translator(model, cache, system_prompt="只用中性词汇.")
    assert await after.translate("Hello world", Language.ZH_CN, MetadataField.TITLE) == "译文"
    assert len(calls) == 1  # 提示词变了仍命中, 不调模型

    # 原文变了才重译
    assert await after.translate("Hello again", Language.ZH_CN, MetadataField.TITLE) == "译文"
    assert len(calls) == 2
    await cache.close()


@pytest.mark.asyncio
async def test_zhconv_path_skips_cache(cache):
    """中文简繁转换不经缓存 (zhconv 本身廉价且确定)."""
    model, calls = _recording_model()
    t = _translator(model, cache)
    assert await t.translate("後愛上你", Language.ZH_CN, MetadataField.TITLE) == "后爱上你"
    assert not calls
    # 缓存中不应留下中文转换条目
    assert await cache.get("後愛上你", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL) is None
    await cache.close()


@pytest.mark.asyncio
async def test_failed_translation_not_cached(cache):
    """模型返回空 → 不写缓存, 下次仍会重试."""
    model, _ = _recording_model(None)
    t = _translator(model, cache)
    assert await t.translate("Hello", Language.ZH_CN, MetadataField.TITLE) is None
    assert await cache.get("Hello", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL) is None
    await cache.close()


@pytest.mark.asyncio
async def test_use_cache_false_bypasses_read_but_refreshes(cache):
    """use_cache=False: 跳过缓存读取强制重译, 但仍回写刷新缓存."""
    await cache.put("Hello world", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, "旧译文", MODEL)
    model, calls = _recording_model("新译文")
    t = _translator(model, cache)
    # 强制重译: 忽略缓存里的"旧译文", 调模型
    result = await t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE, use_cache=False)
    assert result == "新译文"
    assert len(calls) == 1
    # 缓存被刷新为新译文
    assert _tr(await cache.get("Hello world", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)) == "新译文"
    await cache.close()


# --- 并发合并 ---


@pytest.mark.asyncio
async def test_concurrent_translations_share_one_request(cache):
    """同一文本的并发翻译只请求一次模型: 分集并发刮削拿到同一译文, 不因采样漂移."""
    model, started, release, users = _gate_model("同一译文")
    t = _translator(model, cache)

    first = asyncio.create_task(t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE))
    await started.wait()
    followers = [asyncio.create_task(t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE)) for _ in range(4)]
    release.set()

    assert await asyncio.gather(first, *followers) == ["同一译文"] * 5
    assert users == ["Hello world"]
    assert _tr(await cache.get("Hello world", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)) == "同一译文"
    await cache.close()


@pytest.mark.asyncio
async def test_distinct_texts_translate_separately():
    """不同原文是不同的合并键, 不互相复用."""
    model, started, release, users = _gate_model()
    t = _translator(model)

    first = asyncio.create_task(t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE))
    await started.wait()
    second = asyncio.create_task(t.translate("Other text", Language.ZH_CN, MetadataField.TITLE))
    release.set()

    assert await asyncio.gather(first, second) == ["译文", "译文"]
    assert users == ["Hello world", "Other text"]


@pytest.mark.asyncio
async def test_forced_translation_joins_in_flight_request(cache):
    """use_cache=False 的并发调用不读取缓存, 但共用同一次重译, 不重复请求."""
    await cache.put("Hello world", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, "旧译文", MODEL)
    model, started, release, users = _gate_model("新译文")
    t = _translator(model, cache)

    first = asyncio.create_task(t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE, use_cache=False))
    await started.wait()
    follower = asyncio.create_task(t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE, use_cache=False))
    release.set()

    assert await asyncio.gather(first, follower) == ["新译文"] * 2
    assert users == ["Hello world"]
    assert _tr(await cache.get("Hello world", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)) == "新译文"
    await cache.close()


@pytest.mark.asyncio
async def test_max_concurrency_caps_in_flight_requests():
    """同时在途的请求数不超过 max_concurrency, 其余排队, 最终全部完成."""
    in_flight = 0
    peak = 0
    gate = asyncio.Event()

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await gate.wait()
        in_flight -= 1
        return ModelResponse(parts=[TextPart("译文")])

    t = LLMTranslator(FunctionModel(respond), None, rate_limit=100.0, max_concurrency=2)
    tasks = [asyncio.create_task(t.translate(f"text {i}", Language.ZH_CN, MetadataField.PLOT)) for i in range(6)]
    await wait_until(lambda: in_flight == 2)
    await asyncio.sleep(0.05)  # 否定断言: 超出限速桶的间隔 (0.01s), 第三个仍进不来
    assert peak == 2
    gate.set()
    assert await asyncio.gather(*tasks) == ["译文"] * 6
    assert peak == 2


@pytest.mark.asyncio
async def test_queue_wait_not_counted_against_request_timeout():
    """排队等名额的时间不计入请求超时: 超时只在 httpx 客户端的单次请求上, 信号量在其外."""
    gate = asyncio.Event()
    started = 0

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal started
        started += 1
        await gate.wait()
        return ModelResponse(parts=[TextPart("译文")])

    t = LLMTranslator(FunctionModel(respond), None, rate_limit=100.0, max_concurrency=1)
    first = asyncio.create_task(t.translate("one", Language.ZH_CN, MetadataField.PLOT))
    second = asyncio.create_task(t.translate("two", Language.ZH_CN, MetadataField.PLOT))
    await asyncio.sleep(0.2)
    assert started == 1  # 第二个仍在排队, 尚未发出请求
    gate.set()
    assert await asyncio.gather(first, second) == ["译文", "译文"]


@pytest.mark.asyncio
async def test_build_translator_uses_configured_timeout_and_concurrency(monkeypatch):
    captured: dict[str, object] = {}

    def recording_client(**kwargs):
        captured.update(kwargs)
        return httpx2.AsyncClient()

    monkeypatch.setattr(transport, "AsyncClient", recording_client)
    t = build_translator(
        enabled=True,
        api_type=ApiType.CHAT,
        api_key="k",
        base_url="http://127.0.0.1:11434/v1",
        model="m",
        rate_limit=2.0,
        max_concurrency=3,
        timeout=123.0,
    )
    assert t is not None
    timeout = captured["timeout"]
    assert isinstance(timeout, httpx2.Timeout)
    assert timeout.read == 123.0 and timeout.connect == 123.0
    assert t._slots._value == 3


@pytest.mark.asyncio
async def test_timeout_retried_once_then_succeeds():
    """第一次失败 (如超时) 自动重试一次, 第二次成功即返回译文."""
    attempts = 0

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("Request timed out.")
        return ModelResponse(parts=[TextPart("译文")])

    t = LLMTranslator(FunctionModel(respond), None, rate_limit=100.0)
    assert await t.translate("Hello", Language.ZH_CN, MetadataField.PLOT) == "译文"
    assert attempts == 2


@pytest.mark.asyncio
async def test_failure_after_one_retry_returns_none():
    attempts = 0

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        raise TimeoutError("Request timed out.")

    t = LLMTranslator(FunctionModel(respond), None, rate_limit=100.0)
    assert await t.translate("Hello", Language.ZH_CN, MetadataField.PLOT) is None
    assert attempts == 2


class TestGarbledOutput:
    """模型输出带解码替换字符 (被截断的字节): 当作没拿到译文, 不写缓存, 旧缓存里的乱码译文也不再命中."""

    @pytest.mark.asyncio
    async def test_garbled_result_dropped_and_not_cached(self, tmp_path) -> None:
        model, calls = _recording_model("乱�码")
        cache = TranslationCache(tmp_path / "t.db")
        translator = _translator(model, cache)

        assert await translator.translate("こんにちは世界", Language.ZH_CN, MetadataField.TITLE) is None
        assert await cache.get("こんにちは世界", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL) is None
        assert len(calls) == 2  # (fork) 乱码也换提示词再问一次, 仍乱码才判失败

    @pytest.mark.asyncio
    async def test_garbled_cache_entry_is_a_miss(self, tmp_path) -> None:
        cache = TranslationCache(tmp_path / "t.db")
        await cache.put("こんにちは世界", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, "旧�译文", MODEL)
        model, calls = _recording_model("你好世界")
        translator = _translator(model, cache)

        assert await translator.translate("こんにちは世界", Language.ZH_CN, MetadataField.TITLE) == "你好世界"
        assert len(calls) == 1
        assert (
            _tr(await cache.get("こんにちは世界", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)) == "你好世界"
        )


class TestRefusedOutput:
    """模型拒绝翻译: 拒答不当译文, 不写缓存, 旧缓存里的拒答也不再命中; 正常译文 (含「无法判断」一类措辞) 照常采用."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("output", "accepted"),
        [
            ("I'm sorry, but I can't help with that request.", False),
            ("I cannot translate this content.", False),
            ("Sorry, I won't translate this.", False),
            ("我无法协助翻译这类内容。", False),
            ("抱歉，我无法翻译这段内容。", False),
            ("很抱歉，我无法为您翻译。", False),
            ("對不起，我不能翻譯這類內容。", False),
            ("对不起，我不能和你在一起。", True),
            ("抱歉，我不能协助处理该请求。", False),
            ("<think>审核</think>我不能帮助翻译这段文字。", False),
            ("她在温泉旅馆与丈夫的上司重逢。", True),
            ("我无法判断这是哪一天。", True),
            ("I cannot determine the date.", True),
            ("i can't stop loving you", True),
            ("「抱歉，我不能去」她说。", True),
        ],
    )
    async def test_refusal_dropped_and_not_cached(self, tmp_path, output: str, accepted: bool) -> None:
        model, calls = _recording_model(output)
        cache = TranslationCache(tmp_path / "t.db")
        translator = _translator(model, cache)

        result = await translator.translate("こんにちは世界", Language.ZH_CN, MetadataField.TITLE)
        cached = await cache.get("こんにちは世界", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)
        if accepted:
            assert result is not None and cached is not None and cached.translation == result
        else:
            assert result is None and cached is None
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_refusal_cache_entry_is_a_miss(self, tmp_path) -> None:
        cache = TranslationCache(tmp_path / "t.db")
        await cache.put(
            "こんにちは世界", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, "I'm sorry, but I can't help.", MODEL
        )
        model, calls = _recording_model("你好世界")
        translator = _translator(model, cache)

        assert await translator.translate("こんにちは世界", Language.ZH_CN, MetadataField.TITLE) == "你好世界"
        assert len(calls) == 1
        assert (
            _tr(await cache.get("こんにちは世界", Language.ZH_CN, MetadataField.TITLE, _SYSTEM_ZH, MODEL)) == "你好世界"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["overview", "name"])
async def test_refusal_is_dropped_at_every_entry_point(tmp_path, entry: str) -> None:
    model, _ = _recording_model("抱歉，我无法翻译这段内容。")
    translator = _translator(model, TranslationCache(tmp_path / "t.db"))
    with collect_failures() as rec:
        if entry == "overview":
            result = await translator.translate_overview("彼女は女優です。", Language.ZH_CN)
        else:
            result = await translator.translate_name("素人シリーズ", Language.ZH_CN, MetadataField.SERIES)
    assert result is None
    assert [f.kind for f in rec.failures] == [TranslationFailureKind.INVALID_OUTPUT]


class TestCachePurgeAndOutputs:
    @pytest.mark.asyncio
    async def test_garbled_rows_purged_on_open(self, tmp_path) -> None:
        path = tmp_path / "t.db"
        first = TranslationCache(path)
        await first.put("a", Language.ZH_CN, MetadataField.TITLE, "p", "坏�译文", MODEL)
        await first.put("b", Language.ZH_CN, MetadataField.TITLE, "p", "好译文", MODEL)
        await first.close()

        second = TranslationCache(path)
        assert await second.get("a", Language.ZH_CN, MetadataField.TITLE, "p", MODEL) is None
        assert _tr(await second.get("b", Language.ZH_CN, MetadataField.TITLE, "p", MODEL)) == "好译文"
        await second.close()

    @pytest.mark.asyncio
    async def test_has_output(self, tmp_path) -> None:
        cache = TranslationCache(tmp_path / "t.db")
        await cache.put("a", Language.ZH_CN, MetadataField.TITLE, "p", "译文", MODEL)
        translator = _translator(_recording_model()[0], cache)
        assert await cache.has_output("译文", MetadataField.TITLE) is True
        assert await cache.has_output("译文", MetadataField.PLOT) is False
        assert await translator.is_cached_output("译文", MetadataField.TITLE) is True
        assert await translator.is_cached_output("别的", MetadataField.TITLE) is False
        await cache.close()


@pytest.mark.asyncio
async def test_translate_overview_uses_actor_hint_and_shared_cache(cache):
    """演员简介: 用演员简介的字段说明 (不是影片简介的); 同一简介再译命中缓存. 缓存命中只看原文 + 目标语言 + 字段, 影片简介与演员简介同文时共用."""
    model, calls = _recording_model("译文")
    t = _translator(model, cache, field_prompts={MetadataField.PLOT: "影片简介自定义"})
    text = "さつき恵奈は日本の女優。"

    assert await t.translate_overview(text, Language.ZH_CN) == "译文"
    assert await t.translate_overview(text, Language.ZH_CN) == "译文"  # 命中缓存
    assert len(calls) == 1
    system, user = calls[0]
    assert "演员的个人简介" in system and "影片简介自定义" not in system
    assert user == text
    # 强制重译: 跳过读取, 仍请求模型
    await t.translate_overview(text, Language.ZH_CN, use_cache=False)
    assert len(calls) == 2
    # 命中只看原文 + 语言 + 字段 (不看提示词): 同文的影片简介直接用演员简介的译文, 不再请求
    assert await t.translate(text, Language.ZH_CN, MetadataField.PLOT) == "译文"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_overview_prompt_digest_changes_with_custom_prompt():
    plain = _translator(_recording_model()[0])
    custom = _translator(_recording_model()[0], system_prompt="自定义 {target_lang}")
    assert plain.overview_prompt_digest(Language.ZH_CN) == plain.overview_prompt_digest(Language.ZH_CN)
    assert plain.overview_prompt_digest(Language.ZH_CN) != custom.overview_prompt_digest(Language.ZH_CN)
    assert len(plain.overview_prompt_digest(Language.ZH_CN)) == 12


@pytest.mark.asyncio
async def test_placeholder_note_added_only_when_text_has_placeholders(cache):
    """带占位符的文本才追加占位符说明 (影片字段与演员简介同一口径); 演员简介的摘要按带说明的写法算."""
    model, calls = _recording_model("译文")
    t = _translator(model, cache)

    await t.translate("⟦T1⟧は日本の女優。", Language.ZH_CN, MetadataField.PLOT)
    await t.translate("さつきは日本の女優。", Language.ZH_CN, MetadataField.PLOT)
    await t.translate_overview("さつきは日本の女優だ。", Language.ZH_CN)

    assert "占位符" in calls[0][0] and "占位符" not in calls[1][0] and "占位符" not in calls[2][0]
    assert "占位符" in t.overview_prompt(Language.ZH_CN, placeholders=True)


@pytest.mark.asyncio
async def test_overview_prompt_digest_includes_glossary():
    t = _translator(_recording_model()[0])
    base = t.overview_prompt_digest(Language.ZH_CN)
    with_glossary = t.overview_prompt_digest(Language.ZH_CN, ["マドンナ"])
    assert with_glossary != base
    assert with_glossary == t.overview_prompt_digest(Language.ZH_CN, ["マドンナ", "マドンナ"])
    assert t.overview_prompt_digest(Language.ZH_CN, ["b", "a"]) == t.overview_prompt_digest(Language.ZH_CN, ["a", "b"])


class TestPromptEchoAndMismatch:
    """模型把提示词原样吐回来、或译文与原文长度悬殊: 重问一次, 仍不行就当翻译失败, 不写缓存."""

    PLOT_SRC = "温泉旅館で夫の上司と再会した人妻が、忘れられない一夜を過ごす。" * 3

    @pytest.mark.asyncio
    async def test_prompt_echo_dropped_after_one_retry(self, tmp_path) -> None:
        system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        model, calls = _recording_model(system)
        cache = TranslationCache(tmp_path / "t.db")
        translator = _translator(model, cache)
        with collect_failures() as rec:
            result = await translator.translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT)
        assert result is None
        assert len(calls) == 2
        assert [f.kind for f in rec.failures] == [TranslationFailureKind.INVALID_OUTPUT]
        assert await cache.get(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT, system, MODEL) is None

    @pytest.mark.asyncio
    async def test_partial_prompt_echo_with_translation_is_dropped(self) -> None:
        echo = "这部影片的简介, 完整通顺地翻译全部内容。只输出译文本身, 不要解释。"
        model, calls = _recording_model(echo)
        assert await _translator(model).translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT) is None
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_second_attempt_good_is_used(self) -> None:
        system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        answers = iter([system, "人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3])

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[TextPart(next(answers))])

        result = await _translator(FunctionModel(respond)).translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT)
        assert result is not None and "温泉旅馆" in result

    @pytest.mark.asyncio
    async def test_retry_request_differs_from_first(self) -> None:
        """重问必须是另一个请求 (提示词与温度都不同), 回显后第二次拿到译文就采用."""
        system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        good = "人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3
        answers = iter([system, good])
        seen: list[tuple[str, str, float | None]] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            sys_prompt, user = _prompts(messages)
            settings = info.model_settings
            seen.append((sys_prompt, user, settings.get("temperature") if settings else None))
            return ModelResponse(parts=[TextPart(next(answers))])

        with collect_failures() as rec:
            result = await _translator(FunctionModel(respond)).translate(
                self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT
            )
        assert result == good
        (sys1, user1, temp1), (sys2, user2, temp2) = seen
        assert sys1 == system and user1 == self.PLOT_SRC and temp1 is None
        assert sys2 != sys1 and user2 != user1 and self.PLOT_SRC in user2
        assert "完整通顺地翻译全部内容" not in sys2  # 字段说明已去掉
        assert temp2 == translator_module.RETRY_TEMPERATURE
        assert rec.failures == []

    def test_retry_keeps_placeholder_and_glossary_notes(self) -> None:
        system, user = translator_module.build_retry_prompts(Language.ZH_CN, "こんにちは", ["NOTE-A", "NOTE-B"])
        assert "NOTE-A NOTE-B" in system and "こんにちは" in user

    @pytest.mark.asyncio
    async def test_both_invalid_records_failure_with_retry_strategy(self, tmp_path) -> None:
        system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        model, calls = _recording_model(system)
        cache = TranslationCache(tmp_path / "t.db")
        with collect_failures() as rec:
            result = await _translator(model, cache).translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT)
        assert result is None
        assert len(calls) == 2 and calls[0] != calls[1]
        assert [(f.kind, f.retry) for f in rec.failures] == [
            (TranslationFailureKind.INVALID_OUTPUT, translator_module.RETRY_STRATEGY)
        ]

    @pytest.mark.asyncio
    async def test_retry_echoing_user_instruction_is_invalid(self) -> None:
        """重问的输出回显了 user 里的那句指令, 也判无效."""
        _, retry_user = translator_module.build_retry_prompts(Language.ZH_CN, self.PLOT_SRC, sakura=True)
        answers = iter([self.PLOT_SRC, "将下面的日文文本翻译成中文"])

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[TextPart(next(answers))])

        with collect_failures() as rec:
            result = await _translator(FunctionModel(respond, model_name="sakura-14b")).translate(
                self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT
            )
        assert result is None
        assert [f.kind for f in rec.failures] == [TranslationFailureKind.INVALID_OUTPUT]
        assert "将下面的日文文本翻译成中文" in retry_user

    @pytest.mark.asyncio
    async def test_retry_echoing_sakura_system_prompt_is_invalid(self) -> None:
        sakura = translator_module.build_retry_prompts(Language.ZH_CN, self.PLOT_SRC, sakura=True)[0]
        answers = iter([self.PLOT_SRC, sakura])

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[TextPart(next(answers))])

        t = _translator(FunctionModel(respond, model_name="Sakura-14B-v2"))
        assert await t.translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT) is None

    def test_retry_system_ends_with_output_constraint(self) -> None:
        system, _ = translator_module.build_retry_prompts(Language.ZH_CN, "こんにちは", ["NOTE"])
        assert system.endswith("只输出译文。")

    @pytest.mark.asyncio
    async def test_wrapper_in_retry_result_is_invalid(self) -> None:
        system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        answers = iter([system, "译文：" + "人妻在温泉旅馆与丈夫的上司重逢。" * 3])

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[TextPart(next(answers))])

        t = _translator(FunctionModel(respond))
        assert await t.translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT) is None

    @pytest.mark.asyncio
    async def test_wrapper_in_first_result_triggers_retry(self) -> None:
        good = "人妻在温泉旅馆与丈夫的上司重逢。" * 3
        answers = iter(["以下是翻译结果：" + good, good])

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[TextPart(next(answers))])

        t = _translator(FunctionModel(respond))
        assert await t.translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT) == good

    @pytest.mark.asyncio
    async def test_normal_translation_passes(self) -> None:
        model, calls = _recording_model("人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3)
        assert await _translator(model).translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT) is not None
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_extreme_length_ratio_dropped(self) -> None:
        model, calls = _recording_model("无关内容" * 40)
        assert await _translator(model).translate("こんにちは世界", Language.ZH_CN, MetadataField.TITLE) is None
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_echo_cache_entry_is_a_miss(self, tmp_path) -> None:
        system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        cache = TranslationCache(tmp_path / "t.db")
        await cache.put(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT, system, system, MODEL)
        good = "人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3
        model, calls = _recording_model(good)
        assert await _translator(model, cache).translate(self.PLOT_SRC, Language.ZH_CN, MetadataField.PLOT) == good
        assert len(calls) == 1

    def test_source_that_contains_prompt_text_is_not_echo(self) -> None:
        system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        source = "只输出译文本身, 不要解释、不要引号"
        assert invalid_translation_reason(source, source, system) is None


class TestRetryEndToEnd:
    """重问请求的实际内容与失败记录 (经真实 ``LLMTranslator`` 与 ``FunctionModel``)."""

    SRC = "温泉旅館で夫の上司と再会した人妻が、忘れられない一夜を過ごす。" * 3
    GOOD = "人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3

    @staticmethod
    def _scripted(answers: list[str], *, name: str = "m"):
        it = iter(answers)
        seen: list[tuple[str, str, float | None]] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            system, user = _prompts(messages)
            settings = info.model_settings
            seen.append((system, user, settings.get("temperature") if settings else None))
            return ModelResponse(parts=[TextPart(next(it))])

        return FunctionModel(respond, model_name=name), seen

    @pytest.mark.asyncio
    async def test_translate_retry_keeps_placeholder_and_glossary_notes(self) -> None:
        first_system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        model, seen = self._scripted([first_system, self.GOOD])
        text = f"⟦T1⟧{self.SRC}"
        result = await _translator(model).translate(text, Language.ZH_CN, MetadataField.PLOT, glossary=["Madonna"])
        assert result == self.GOOD
        retry_system = seen[1][0]
        assert term_guard.PLACEHOLDER_NOTE in retry_system
        assert term_guard.glossary_note(["Madonna"]) in retry_system
        assert retry_system.endswith("只输出译文。")

    @pytest.mark.asyncio
    async def test_translate_overview_retry_keeps_placeholder_and_glossary_notes(self) -> None:
        probe = _translator(FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("")])))
        model, seen = self._scripted([probe.overview_prompt(Language.ZH_CN, ["Madonna"], placeholders=True), self.GOOD])
        text = f"⟦T1⟧{self.SRC}"
        result = await _translator(model).translate_overview(text, Language.ZH_CN, glossary=["Madonna"])
        assert result == self.GOOD
        retry_system = seen[1][0]
        assert term_guard.PLACEHOLDER_NOTE in retry_system
        assert term_guard.glossary_note(["Madonna"]) in retry_system

    @pytest.mark.asyncio
    async def test_overview_without_placeholders_never_mentions_them(self) -> None:
        """原文没有占位符时提示词里提到占位符, 小模型会在译文里照抄一个."""
        model, seen = self._scripted(["日本模特"])
        assert await _translator(model).translate_overview("Japanese model", Language.ZH_CN) == "日本模特"
        assert "⟦" not in seen[0][0]
        assert term_guard.NAMES_NOTE in seen[0][0]

    @pytest.mark.parametrize(
        ("name", "text", "sakura_user"),
        [
            ("sakura-14b-v2:latest", SRC, True),
            ("SAKURA-32B", SRC, True),
            ("qwen3-14b", SRC, False),
            ("sakura-14b", "Hello world, this is a long English sentence about a hot spring inn. " * 3, False),
        ],
    )
    @pytest.mark.asyncio
    async def test_prompt_branch_selection(self, name: str, text: str, sakura_user: bool) -> None:
        # 首次原样吐回原文 / 提示词都算无效 (sakura 首次不发 system, 只会吐回原文)
        first = text if sakura_user else build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        model, seen = self._scripted([first, self.GOOD], name=name)
        await _translator(model).translate(text, Language.ZH_CN, MetadataField.PLOT)
        system, user, temp = seen[1]
        assert temp == translator_module.RETRY_TEMPERATURE
        if sakura_user:
            assert user.startswith("将下面的日文文本翻译成中文：") and "轻小说" in system
        else:
            assert user.startswith("将下面的文本翻译成简体中文：") and "轻小说" not in system
        assert text.strip() in user

    @pytest.mark.parametrize(
        ("second", "kind"),
        [("", TranslationFailureKind.INVALID_OUTPUT), ("译\ufffd文" * 10, TranslationFailureKind.INVALID_OUTPUT)],
    )
    @pytest.mark.asyncio
    async def test_retry_failure_record_carries_strategy(self, second: str, kind: TranslationFailureKind) -> None:
        first_system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        model, _ = self._scripted([first_system, second])
        with collect_failures() as rec:
            assert await _translator(model).translate(self.SRC, Language.ZH_CN, MetadataField.PLOT) is None
        assert [(f.kind, f.retry) for f in rec.failures] == [(kind, translator_module.RETRY_STRATEGY)]

    @pytest.mark.asyncio
    async def test_retry_refusal_record_carries_strategy(self) -> None:
        first_system = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)
        model, _ = self._scripted([first_system, "抱歉，我无法协助翻译此内容。" + "。" * 60])
        with collect_failures() as rec:
            assert await _translator(model).translate(self.SRC, Language.ZH_CN, MetadataField.PLOT) is None
        assert [f.retry for f in rec.failures] == [translator_module.RETRY_STRATEGY]

    @pytest.mark.asyncio
    async def test_retry_http_error_record_carries_strategy(self, monkeypatch) -> None:
        calls = {"n": 0}

        def handler(request: httpx2.Request) -> httpx2.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx2.Response(
                    200,
                    json={
                        "id": "x",
                        "object": "chat.completion",
                        "created": 0,
                        "model": "m",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": build_system_prompt(Language.ZH_CN, MetadataField.PLOT),
                                },
                            }
                        ],
                    },
                )
            return httpx2.Response(502, json={"error": {"message": "bad"}}, headers={"retry-after": "0.01"})

        t = _translator_over(handler, monkeypatch)
        with collect_failures() as rec:
            assert await t.translate(self.SRC, Language.ZH_CN, MetadataField.PLOT) is None
        assert rec.failures and rec.failures[-1].kind is TranslationFailureKind.HTTP_ERROR
        assert rec.failures[-1].retry == translator_module.RETRY_STRATEGY


class TestExplanatoryWrapper:
    """译文开头或结尾带说明性前后缀 (「译文：」「（注：…）」) 判无效; 原文里本来就有的不算."""

    SRC = "温泉旅館で夫の上司と再会した人妻が、忘れられない一夜を過ごす。" * 3
    BODY = "人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3

    @pytest.mark.parametrize(
        "result",
        [
            "译文：" + BODY,
            "翻译：" + BODY,
            "翻译结果：\n" + BODY,
            "以下是翻译结果：" + BODY,
            "以下是简介的中文译文:" + BODY,
            "Translation: " + BODY,
            BODY + "（注：此处按字面翻译）",
            BODY + "\n(Note: literal)",
            BODY + "\n（说明：已省略敬语）",
        ],
    )
    def test_wrapper_detected(self, result: str) -> None:
        assert invalid_translation_reason(result, self.SRC, "系统提示词里没有这些字") == "explanatory_wrapper"

    def test_parenthetical_present_in_source_is_not_wrapper(self) -> None:
        src = "NTR（寝取られ）の物語。" * 6 + "（注：実話に基づく）"
        out = "NTR（寝取られ）的故事。" * 6 + "（注：实话改编）"
        assert invalid_translation_reason(out, src, "系统提示词里没有这些字") is None

    def test_ordinary_parenthetical_and_colon_not_flagged(self) -> None:
        src = "NTR（寝取られ）の物語。" * 6
        out = "这是一个关于NTR（寝取られ）的故事：" + "她与丈夫重逢。" * 6
        assert invalid_translation_reason(out, src, "系统提示词里没有这些字") is None


_EN_PLOT = "Mau is a newcomer who is nervous about her very first shoot in the studio today."
_JA_PLOT = "素人ホイホイえろきゅんレーベル第2弾!! 今回も揃いも揃った極上美少女たちが、カメラの前でありのままの姿を見せてくれました。"


class TestInvalidTranslationReasonTable:
    """``invalid_translation_reason`` 的边界: 各判据的阈值都要被钉住."""

    SYSTEM = build_system_prompt(Language.ZH_CN, MetadataField.PLOT)

    @pytest.mark.parametrize(
        ("source", "result", "target", "expected"),
        [
            # 短原文配正常译文
            ("美少女", "美少女", Language.ZH_CN, None),
            ("こんにちは世界", "你好世界", Language.ZH_CN, None),
            # 译文与提示词只有短重合 (5 字): 回显窗口是 12 字, 不误伤
            ("専門の映画作品", "这是一部专业的影视作品", Language.ZH_CN, None),
            # 原文 40 字以上、译文过短 (< 8%)
            ("あ" * 40, "译", Language.ZH_CN, "length_mismatch"),
            ("あ" * 40, "译译译", Language.ZH_CN, "length_mismatch"),
            ("あ" * 40, "译译译译", Language.ZH_CN, None),
            # 原文不足 40 字时不查过短
            ("あ" * 39, "译", Language.ZH_CN, None),
            # 60 字下限: 长过 6 倍但不超过 60 字不算
            ("あいうえお", "译" * 60, Language.ZH_CN, None),
            ("あいうえお", "译" * 61, Language.ZH_CN, "length_mismatch"),
            # 目标是英文: 短日文标题的英文译文字母多, 不误判
            ("あいうえお", "Busty Housewife Caught Cheating With Her Husbands Boss At A Hot Spring", Language.EN, None),
            ("あいうえお", "x" * 100, Language.EN, None),
            ("あいうえお", "x" * 240, Language.EN, None),
            ("あいうえお", "x" * 241, Language.EN, "length_mismatch"),
            ("あいうえお", "x" * 300, Language.EN, "length_mismatch"),
            # (fork) 目标是中文、原文不少于 40 字而译文一个汉字都没有: 模型把外文原样吐回
            (_EN_PLOT, _EN_PLOT, Language.ZH_CN, "untranslated"),
            (_EN_PLOT, _EN_PLOT, Language.ZH_TW, "untranslated"),
            ("あ" * 40, "a" * 40, Language.ZH_CN, "untranslated"),
            (_EN_PLOT, "Mau 是新人, 第一次拍摄就很紧张。" * 2, Language.ZH_CN, None),
            (_EN_PLOT[:39], _EN_PLOT[:39], Language.ZH_CN, None),  # 原文不足 40 字 (英文短片名可以原样保留)
            (_EN_PLOT, _EN_PLOT, Language.EN, None),
            # (fork) 原文的假名留下一半以上: 只换了几个字形, 主体还是日文
            (_JA_PLOT, _JA_PLOT.replace("極", "极").replace("揃", "齐"), Language.ZH_CN, "untranslated"),
            (_JA_PLOT, _JA_PLOT, Language.EN, "untranslated"),
            (_JA_PLOT, _JA_PLOT, Language.JP, None),
            # 合格译文只留下人名与括起来的专有名词
            (
                _JA_PLOT,
                "这次也聚齐了极品美少女。⟦T1⟧在「ホイホイえろきゅん」里展现了真实的一面, 敬请期待。",
                Language.ZH_CN,
                None,
            ),
            # 原文假名不足 20 个时不按比例判
            (
                "あいうえおかきくけこさしすせそたちつて",
                "あいうえおかきくけこさしすせそたちつて的",
                Language.ZH_CN,
                None,
            ),
        ],
    )
    def test_table(self, source: str, result: str, target: Language, expected: str | None) -> None:
        assert invalid_translation_reason(result, source, self.SYSTEM, target) == expected

    def test_echo_needs_twelve_chars(self) -> None:
        window = "只输出译文本身不要解释不要"  # 提示词里的 12 字
        assert invalid_translation_reason(f"前{window}后", "原文", self.SYSTEM) == "prompt_echo"
        assert invalid_translation_reason(f"前{window[:11]}后", "原文", self.SYSTEM) is None


@pytest.mark.asyncio
async def test_remember_overwrites_cached_translation_under_the_same_key(cache):
    """``remember`` 写回后缓存命中的是写回的译文 (最新的一条); 参考表 / 提示词不同也一样命中, 不重译."""
    model, calls = _recording_model("重译")
    t = _translator(model, cache)
    text, glossary = "⟦T1⟧は「ヴェルフィーネクロニカ」に出演。", ["MOODYZ"]
    assert await t.translate(text, Language.ZH_CN, MetadataField.PLOT, use_cache=False, glossary=glossary) == "重译"
    await t.remember(f" {text} ", Language.ZH_CN, MetadataField.PLOT, "首译", glossary=glossary)
    assert await t.translate(text, Language.ZH_CN, MetadataField.PLOT, glossary=glossary) == "首译"
    assert len(calls) == 1
    # 参考表不同不影响命中 (只看原文 + 语言 + 字段)
    assert await t.translate(text, Language.ZH_CN, MetadataField.PLOT) == "首译" and len(calls) == 1
    await cache.close()


@pytest.mark.asyncio
async def test_remember_without_cache_is_a_noop():
    model, _ = _recording_model()
    await _translator(model).remember("テキスト", Language.ZH_CN, MetadataField.PLOT, "译文")


class TestGarbledRetryAndEntities:
    """(fork) 乱码换提示词再试一次; 译文里多出的 HTML 实体先解码, 解不干净就重问."""

    SRC = "温泉旅館で夫の上司と再会した人妻が、忘れられない一夜を過ごす。" * 3

    @pytest.mark.asyncio
    async def test_garbled_first_answer_recovers_on_the_retry(self) -> None:
        """MOGI-096 / MEYD-468: 第一次出现 U+FFFD, 换提示词再问一次拿到干净译文就算成功."""
        good = "人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3
        answers = iter(["人妻在温泉旅馆�与丈夫的上司重逢" * 3, good])
        calls: list[tuple[str, str]] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            calls.append(_prompts(messages))
            return ModelResponse(parts=[TextPart(next(answers))])

        result = await _translator(FunctionModel(respond)).translate(self.SRC, Language.ZH_CN, MetadataField.PLOT)
        assert result == good
        assert len(calls) == 2 and calls[0][0] != calls[1][0]  # 重问换了提示词

    @pytest.mark.asyncio
    async def test_entity_in_translation_is_decoded_without_retry(self) -> None:
        model, calls = _recording_model(
            "人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3 + " Tom&#39;s &amp; Jerry"
        )
        result = await _translator(model).translate(self.SRC, Language.ZH_CN, MetadataField.PLOT)
        assert result is not None and result.endswith("Tom's & Jerry")
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_entity_in_source_is_left_alone(self) -> None:
        src = self.SRC + " &amp;"
        model, _ = _recording_model("人妻在温泉旅馆与丈夫的上司重逢, 度过难忘的一夜。" * 3 + " &amp;")
        result = await _translator(model).translate(src, Language.ZH_CN, MetadataField.PLOT)
        assert result is not None and result.endswith("&amp;")

    @pytest.mark.asyncio
    async def test_miswritten_fullwidth_entity_is_decoded_even_when_the_source_has_it(self) -> None:
        model, _ = _recording_model("今天天气很好, 适合出门散步。＆#9825;")
        source = "今日はとてもいい天気なので、散歩に行きます。＆#9825;"
        result = await _translator(model).translate(source, Language.ZH_CN, MetadataField.PLOT)
        assert result is not None and result.endswith("♡")


@pytest.mark.asyncio
async def test_prior_translation_record_with_same_input_hash_is_reused_without_the_model(cache):
    """缓存里没有行, 但第二层记着这部片这个字段用同一份原文译过 (输入哈希相同): 沿用它, 不调模型; 原文变了才调模型. 没有记录 (空) 按现状."""
    import hashlib

    from amane.llm.translator import PriorTranslation, prior_translations

    model, calls = _recording_model("新译文")
    t = _translator(model, cache)
    text = "Hello world"
    key: tuple[str, str] = ("title", hashlib.sha256(text.encode()).hexdigest())
    prior: dict[tuple[str, str], PriorTranslation] = {
        key: PriorTranslation("库里的译文", "old-model", "2026-12-01T00:00:00+00:00")
    }
    with prior_translations(prior):
        assert await t.translate(text, Language.ZH_CN, MetadataField.TITLE) == "库里的译文"
        assert not calls
        assert await t.translate("Hello again", Language.ZH_CN, MetadataField.TITLE) == "新译文"  # 原文变了
        assert len(calls) == 1
    # 补回了缓存行, 之后不靠第二层也命中
    assert await t.translate(text, Language.ZH_CN, MetadataField.TITLE) == "库里的译文"
    assert len(calls) == 1
    # 用户手动重译 (use_cache=False) 不走沿用
    other: dict[tuple[str, str], PriorTranslation] = {key: PriorTranslation("x", "m", None)}
    with prior_translations(other):
        assert await t.translate("Hello world", Language.ZH_CN, MetadataField.TITLE, use_cache=False) == "新译文"
    assert len(calls) == 2
    # 没有记录: 现状 (调模型)
    with prior_translations({}):
        assert await t.translate("Brand new", Language.ZH_CN, MetadataField.TITLE) == "新译文"
    await cache.close()


def _named_model(name: str, reply: str, calls: list[str]) -> FunctionModel:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(_prompts(messages)[1])
        return ModelResponse(parts=[TextPart(reply)])

    return FunctionModel(respond, model_name=name)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("with_english", "text", "expected_model"),
    [
        (True, "こんにちは世界、これは日本語の文章です", "sakura-x"),
        (True, "Hello world, this is an English plot.", "qwen-x"),
        (True, "Ｈｅｌｌｏ　ｗｏｒｌｄ", "qwen-x"),  # 全角字母也算罗马字
        (True, "Rei と出会う someone", "sakura-x"),  # 夹着假名的是日文
        (False, "Hello world, this is an English plot.", "sakura-x"),
    ],
    ids=["日文原文: 主模型", "英文原文: 英译模型", "全角英文: 英译模型", "夹假名: 主模型", "没配英译模型: 主模型"],
)
async def test_romanized_source_goes_to_the_english_model(
    cache: TranslationCache, with_english: bool, text: str, expected_model: str
) -> None:
    """(fork) 配了英译模型时罗马字原文 (没有假名、没有汉字) 送它, 其余送主模型; 缓存与翻译记录记实际送去的模型."""
    sakura_calls: list[str] = []
    qwen_calls: list[str] = []
    translator = LLMTranslator(
        _named_model("sakura-x", "主模型的译文", sakura_calls),
        cache,
        rate_limit=100.0,
        english_model=_named_model("qwen-x", "英译模型的译文", qwen_calls) if with_english else None,
    )
    with translation_log() as events:
        out = await translator.translate(text, Language.ZH_CN, MetadataField.TITLE)
    assert out == ("英译模型的译文" if expected_model == "qwen-x" else "主模型的译文")
    assert (len(sakura_calls), len(qwen_calls)) == ((0, 1) if expected_model == "qwen-x" else (1, 0))
    assert translator.model_name_for(text) == expected_model
    assert [e.model for e in events] == [expected_model]
    [cached] = await cache.candidates(text, Language.ZH_CN, MetadataField.TITLE)
    assert cached.model == expected_model


@pytest.mark.asyncio
async def test_last_method_holds_dates_of_the_flawed_sentence_only() -> None:
    """(fork) 模型总给日期补一个年份: 前几种问法都不合格后逐句译, 合格的句子留下, 只把不合格那句的日期换成占位符重问."""
    source = "彼女は温泉旅館の看板娘です。8月1日から特別な催しを開いています。"
    seen: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        _, user = _prompts(messages)
        seen.append(user)
        first, second = "她是温泉旅馆的招牌店员。", "从1996年8月1日起举办特别活动。"
        if "看板娘" in user and "催し" in user:
            answer = first + second
        elif "看板娘" in user:
            answer = first
        elif "⟦T1⟧" in user:
            answer = "从⟦T1⟧起举办特别活动。"
        else:
            answer = second
        return ModelResponse(parts=[TextPart(answer)])

    with collect_failures() as recorder:
        result = await _translator(FunctionModel(respond)).translate(source, Language.ZH_CN, MetadataField.PLOT)
    assert result == "她是温泉旅馆的招牌店员。从8月1日起举办特别活动。"
    assert recorder.failures == []
    assert sum("看板娘" in user for user in seen) == 3  # 现有提示词、极简提示词、逐句的第一句各一次


@pytest.mark.asyncio
async def test_reused_translation_records_the_model_that_made_it(cache):
    """缓存命中与沿用第二层: 翻译记录记实际出译文的模型, 不是当前型号."""
    import hashlib

    from amane.llm.translator import PriorTranslation, prior_translations

    await cache.put("Hello world", Language.ZH_CN, MetadataField.TITLE, "旧提示词", "旧译文", "model-a")
    model, calls = _recording_model("新译文")
    translator = _translator(model, cache)
    key = ("title", hashlib.sha256(b"Hello again").hexdigest())
    with translation_log() as events, prior_translations({key: PriorTranslation("库里的译文", "model-b", None)}):
        assert await translator.translate("Hello world", Language.ZH_CN, MetadataField.TITLE) == "旧译文"
        assert await translator.translate("Hello again", Language.ZH_CN, MetadataField.TITLE) == "库里的译文"
    assert [event.model for event in events] == ["model-a", "model-b"]
    assert not calls
    await cache.close()
