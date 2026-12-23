"""(fork) 用已登录的 115 账号跑一次云下载自检 (``cloud115/cloud_download/check.py``). 只打印每一步的结果, 不打印账号、cookie 与别的任务.

用法: uv run python scripts/cloud115_cloud_download_check.py --data-dir <数据目录>
代理默认取设置里的 ``cloud115.proxy``, 用 ``--proxy`` 换一个, ``--direct`` 直连. 磁力默认是一部开源短片, 用 ``--magnet`` 换.
"""

import argparse
import asyncio
import tomllib
from pathlib import Path

from amane.cloud115.api import Cloud115Error
from amane.cloud115.cloud_download.api import WebCloudDownload
from amane.cloud115.cloud_download.check import SAMPLE, CloudDownloadCheck
from amane.cloud115.session_store import load_session
from amane.cloud115.transfer.check import CheckStep
from amane.cloud115.web_api import RETRY_WAITS, WebApi


def show(step: CheckStep) -> None:
    print("通过" if step.ok else "失败", step.name, step.detail, sep=" | ", flush=True)  # noqa: T201


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--proxy")
    parser.add_argument("--direct", action="store_true")
    parser.add_argument("--magnet", default=SAMPLE)
    parser.add_argument("--wait", type=float, default=600.0)
    args = parser.parse_args()
    session = load_session(args.data_dir)
    if session is None:
        print("还没登录 115")  # noqa: T201
        return 2
    config = tomllib.loads((args.data_dir / "config.toml").read_text(encoding="utf-8")).get("cloud115", {})
    proxy = None if args.direct else args.proxy or config.get("proxy") or None
    web = WebApi(session, gap=(1.5, 3.0), proxy=proxy, retry_waits=RETRY_WAITS[:4])
    try:
        report = await CloudDownloadCheck(
            web,
            WebCloudDownload(web),
            root=str(config.get("archive_root") or "Amane").strip("/"),
            magnet=args.magnet,
            wait=args.wait,
            on_step=show,
        ).run()
    except Cloud115Error as exc:
        print(f"没有开始: {exc}")  # noqa: T201
        return 1
    finally:
        await web.close()
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
