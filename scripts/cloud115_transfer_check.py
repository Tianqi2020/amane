"""(fork) 用已登录的 115 账号跑一次传输自检 (``cloud115/transfer/check.py``). 只打印每一步的结果, 不打印账号与 cookie.

用法: uv run python scripts/cloud115_transfer_check.py --data-dir <数据目录> --workdir <临时文件夹>
代理默认取设置里的 ``cloud115.proxy``, 用 ``--proxy`` 换一个, ``--direct`` 直连; ``--speed-mb`` 另外测一次速度,
``--speed-files`` 是每一轮同时传几个文件. ``--download-direct``: 上传照用代理, 下载直连.
"""

import argparse
import asyncio
import tomllib
from pathlib import Path
from typing import Any

from curl_cffi.requests import AsyncSession

from amane.cloud115.api import Cloud115Error
from amane.cloud115.session_store import load_session
from amane.cloud115.transfer.api import TransferApi
from amane.cloud115.transfer.check import CheckStep, TransferCheck
from amane.cloud115.transfer.oss import OssClient
from amane.cloud115.web_api import WebApi


def show(step: CheckStep) -> None:
    print("通过" if step.ok else "失败", step.name, step.detail, sep=" | ", flush=True)  # noqa: T201


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--proxy")
    parser.add_argument("--direct", action="store_true")
    parser.add_argument("--download-direct", action="store_true")
    parser.add_argument("--speed-mb", type=int, default=0)
    parser.add_argument("--speed-files", type=int, nargs="+", default=[1, 5])
    args = parser.parse_args()
    session = load_session(args.data_dir)
    if session is None:
        print("还没登录 115")  # noqa: T201
        return 2
    config = tomllib.loads((args.data_dir / "config.toml").read_text(encoding="utf-8")).get("cloud115", {})
    proxy = None if args.direct else args.proxy or config.get("proxy") or None
    web = WebApi(session, gap=(1.5, 3.0), proxy=proxy)
    clients = max(10, *args.speed_files) * 2
    uploads: AsyncSession[Any] = AsyncSession(proxy=proxy, max_clients=clients)
    downloads: AsyncSession[Any] = AsyncSession(proxy=None if args.download_direct else proxy, max_clients=clients)
    try:
        report = await TransferCheck(
            web,
            TransferApi(web),
            downloads,
            oss=OssClient(uploads),
            root=str(config.get("archive_root") or "Amane").strip("/"),
            workdir=args.workdir,
            speed_size=args.speed_mb * 1024 * 1024,
            speed_files=args.speed_files,
            on_step=show,
        ).run()
    except Cloud115Error as exc:
        print(f"没有开始: {exc}")  # noqa: T201
        return 1
    finally:
        await uploads.close()
        await downloads.close()
        await web.close()
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
