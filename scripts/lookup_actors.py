"""(fork, Q560) 按名字联网查是不是真人女演员, 结果打印成 JSON. 只读: 不打开片库数据库, 不建演员实体.

输出只有判定结果 (名字、站点、性别、生日、作品数、网址、出错原因), 日志整个关掉; 不开任何浏览器窗口 (过盾只走远端 solver).
请求限速是本进程自己的, 不与正在跑的应用共用: 应用在刮削时别跑.

用法::

    uv run python scripts/lookup_actors.py --config <数据目录>/config.toml <名字> [<名字> ...]
"""

import argparse
import asyncio
import io
import json
import logging
import sys
import tempfile
import tomllib
from dataclasses import asdict
from pathlib import Path

import structlog

from amane.app.runtime import build_network_stack
from amane.config.manager import HotSettings
from amane.handlers.actor_lookup import lookup_names

DEFAULT_SITES = ("minnano", "av_league", "avbase", "sougouwiki")


async def run(config: Path, names: list[str], sites: list[str]) -> int:
    with config.open("rb") as f:
        hot = HotSettings.load_lenient(tomllib.load(f))
    # 不开本机浏览器 (角落小窗、无头后端都不用): 过盾只走远端 solver, 过不了照实记这一站出错
    browser = hot.network.browser.model_copy(
        update={
            "backend": ["solver"],
            "corner_window": hot.network.browser.corner_window.model_copy(update={"enabled": False}),
        }
    )
    hot = hot.model_copy(update={"network": hot.network.model_copy(update={"browser": browser})})
    with tempfile.TemporaryDirectory(prefix="amane-lookup-") as data_dir:
        stack = build_network_stack(hot, data_dir=Path(data_dir))
        try:
            crawlers = await stack.factory.get_actor_crawlers(sites)
            found = await lookup_names(crawlers, names)
        finally:
            await stack.web_client.close()
            if stack.browser is not None:
                await stack.browser.close()
    print(json.dumps([asdict(item) for item in found], ensure_ascii=False, indent=2))  # noqa: T201
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True, help="应用的 config.toml (只读, 不打印)")
    parser.add_argument("--site", action="append", help=f"来源, 可多次; 默认 {', '.join(DEFAULT_SITES)}")
    parser.add_argument("names", nargs="+")
    args = parser.parse_args()
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    # 日志里可能带代理网址等: 整个关掉, 异常也只报类型名
    logging.disable(logging.CRITICAL)
    structlog.configure(logger_factory=structlog.ReturnLoggerFactory())
    try:
        return asyncio.run(run(args.config, args.names, args.site or list(DEFAULT_SITES)))
    except Exception as error:
        print(f"lookup failed: {type(error).__name__}", file=sys.stderr)  # noqa: T201
        return 1


if __name__ == "__main__":
    sys.exit(main())
