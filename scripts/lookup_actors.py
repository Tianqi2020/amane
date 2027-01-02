"""(fork, Q560) 按名字联网查是不是真人女演员, 结果打印成 JSON. 只读: 不打开片库数据库, 不建演员实体.

请求限速是本进程自己的, 不与正在跑的应用共用: 应用在刮削时别跑.

用法::

    uv run python scripts/lookup_actors.py --config <数据目录>/config.toml <名字> [<名字> ...]
"""

import argparse
import asyncio
import json
import sys
import tempfile
import tomllib
from dataclasses import asdict
from pathlib import Path

from amane.app.runtime import build_network_stack
from amane.config.manager import HotSettings
from amane.handlers.actor_lookup import lookup_names

DEFAULT_SITES = ("minnano", "av_league", "avbase", "sougouwiki")


async def run(config: Path, names: list[str], sites: list[str]) -> int:
    with config.open("rb") as f:
        hot = HotSettings.load_lenient(tomllib.load(f))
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
    sys.stdout.reconfigure(encoding="utf-8")
    return asyncio.run(run(args.config, args.names, args.site or list(DEFAULT_SITES)))


if __name__ == "__main__":
    sys.exit(main())
