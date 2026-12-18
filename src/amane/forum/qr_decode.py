"""百度网盘二维码解码: 从图片里读出分享链接与提取码 (只读本地图片, 不联网).

二维码内容来自论坛帖子, 是不可信数据: 只当文本存, 不请求解出的链接, 界面也不自动打开. 只采用 ``pan.baidu.com`` / ``yun.baidu.com`` 的 http(s) 链接
(不带账号口令、不带端口、没有空白与控制字符); 别的域名或不是链接的不采用. 日志里只写原因, 不写解出的内容.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import zxingcpp
from PIL import Image

__all__ = ["DECODE_FAILED", "DECODE_OK", "DECODE_REJECTED", "QrResult", "decode_baidu_qr"]

DECODE_OK = "ok"
DECODE_FAILED = "failed"
DECODE_REJECTED = "rejected"

ALLOWED_HOSTS = frozenset({"pan.baidu.com", "yun.baidu.com"})
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
"""解码前先量尺寸, 超过就不解 (防解压炸弹)."""
MAX_URL_LENGTH = 500
_CODE = re.compile(r"[A-Za-z0-9]{4}")
_SHORT_PATH = re.compile(r"/s/[A-Za-z0-9_-]+")
_SURL = re.compile(r"[A-Za-z0-9_-]+")
_UNSAFE = re.compile(r"[\s\x00-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class QrResult:
    status: str
    """``ok`` / ``failed`` (读不出二维码、图片坏或太大) / ``rejected`` (读出来了但不是百度网盘链接)."""
    reason: str = ""
    """没成功时的原因 (固定短语, 不含二维码内容)."""
    url: str | None = None
    code: str | None = None
    """链接里 ``pwd`` 参数带的提取码 (四位字母数字才采用)."""


def _failed(reason: str) -> QrResult:
    return QrResult(DECODE_FAILED, reason)


def _rejected(reason: str) -> QrResult:
    return QrResult(DECODE_REJECTED, reason)


def parse_share_url(text: str) -> QrResult:
    """二维码文本 → 结果: 只认百度网盘域名的 http(s) 链接."""
    text = text.strip()
    if (
        not text or len(text) > MAX_URL_LENGTH or not text.isascii() or _UNSAFE.search(text)
    ):  # 非 ASCII: 挡零宽字符与双向控制符
        return _rejected("not_a_url")
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").casefold()
        port = parts.port
    except ValueError:
        return _rejected("not_a_url")
    if parts.scheme.casefold() not in ("http", "https") or not host:
        return _rejected("not_a_url")
    if host not in ALLOWED_HOSTS or parts.username is not None or parts.password is not None or port is not None:
        return _rejected("foreign_domain")
    query = parse_qs(parts.query)
    if _SHORT_PATH.fullmatch(parts.path) or (
        parts.path == "/share/init" and _SURL.fullmatch(query.get("surl", [""])[0])
    ):
        pwd = query.get("pwd", [""])[0]
    else:
        return _rejected("unsupported_path")  # 只认分享链接的两种写法, 与帖子正文里识别百度链接的口径一致
    return QrResult(DECODE_OK, url=text, code=pwd if _CODE.fullmatch(pwd) else None)


def decode_baidu_qr(data: bytes) -> QrResult:
    """图片字节 → 解码结果 (同步, CPU 活, 调用方放线程里跑)."""
    if not data or len(data) > MAX_IMAGE_BYTES:
        return _failed("image_size")
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG")) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                return _failed("image_too_large")
            image.load()
            found = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormats(zxingcpp.BarcodeFormat.QRCode))
    except Exception:  # 图片库对损坏文件会抛各种异常 (含 SyntaxError: broken PNG file): 一律当读不出, 不能连累调用方
        return _failed("unreadable_image")
    if not found:
        return _failed("no_qr_code")
    results = [parse_share_url(code.text) for code in found]
    return next((r for r in results if r.status == DECODE_OK), results[0])
