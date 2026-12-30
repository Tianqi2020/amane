"""RC1 G0809-19: 英译模型持续有请求时, 主模型请求一直等.

前提: 已切到英译模型; 批量任务里英译请求前后交叠地不断来 (并发名额大于 1 时就是这样); 这时来了一条日文 (主模型) 请求.
``docs/dev/llm.md`` 写「主模型优先」「切过去后先做完排着的英译」. 断言: 日文请求不用等后来才到的那一长串英译全部做完.
"""

import asyncio

import pytest

from amane.llm.model_switch import ModelSwitch

U = 0.05


@pytest.mark.asyncio
async def test_a_primary_request_is_not_starved_by_english_requests_arriving_after_it() -> None:
    switch = ModelSwitch(idle_seconds=U)
    log: list[str] = []

    async def job(name: str, primary: bool, delay: float) -> None:
        await asyncio.sleep(delay)
        async with switch.use(primary):
            log.append(name)
            await asyncio.sleep(2 * U)

    english = [job(f"E{i}", False, i * U) for i in range(20)]  # 每隔 1 个单位来一条, 每条做 2 个单位: 一直有在跑的
    await asyncio.wait_for(asyncio.gather(*english, job("J", True, 1.5 * U)), timeout=20)

    ahead = log.index("J")
    assert ahead <= 5, f"日文请求排到第 {ahead + 1} 个才进, 前面进了 {ahead} 条英译 (多数是它之后才到的)"
