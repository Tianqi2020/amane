"""115 上传写入的对象存储 (阿里云 OSS): 请求签名与分块上传的四个接口.

115 给的是临时凭证, 只能写它指定的对象. 凭证与签名不写日志.
``sequential`` 使 OSS 按顺序接收分块并算出整个文件的 SHA-1, 115 据此登记; 因此一个文件的分块不能并行.
"""

from __future__ import annotations

import hashlib
import hmac
from base64 import b64encode
from dataclasses import dataclass
from email.utils import formatdate
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from curl_cffi.requests.exceptions import RequestException

from ..api import Cloud115Error, Rejected, Throttled, Unreachable

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from curl_cffi.requests import AsyncSession

ENDPOINT = "https://oss-cn-shenzhen.aliyuncs.com"
_SIGNED_PARAMS = frozenset({"uploads", "sequential", "uploadId", "partNumber"})
"""参与签名的查询参数. ``max-parts`` 等列表参数不参与."""
_TIMEOUT = 60.0
_PART_TIMEOUT = 900.0


class UploadGone(Cloud115Error):
    """分块上传任务已不存在 (过期或被取消), 只能重新开始."""


class TokenExpired(Cloud115Error):
    """临时凭证过期, 换一份后重发."""


@dataclass(frozen=True, slots=True)
class OssToken:
    key_id: str
    secret: str
    security_token: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class OssObject:
    bucket: str
    key: str


@dataclass(frozen=True, slots=True)
class Part:
    number: int
    etag: str
    size: int


def _canonical_query(params: Mapping[str, str]) -> str:
    signed = sorted((key, value) for key, value in params.items() if key in _SIGNED_PARAMS)
    return "&".join(f"{key}={value}" if value else key for key, value in signed)


def sign(
    token: OssToken, method: str, target: OssObject, params: Mapping[str, str], headers: Mapping[str, str], *, date: str
) -> dict[str, str]:
    """返回带签名的请求头 (OSS 的 V1 签名)."""
    out = {key.lower(): value for key, value in headers.items()}
    if token.security_token:
        out["x-oss-security-token"] = token.security_token
    out["date"] = date
    oss_headers = "".join(f"{key}:{out[key]}\n" for key in sorted(out) if key.startswith("x-oss-"))
    query = _canonical_query(params)
    text = "\n".join(
        (
            method,
            out.get("content-md5", ""),
            out.get("content-type", ""),
            date,
            f"{oss_headers}/{target.bucket}/{target.key}{'?' + query if query else ''}",
        )
    )
    digest = hmac.new(token.secret.encode(), text.encode(), hashlib.sha1).digest()
    out["authorization"] = f"OSS {token.key_id}:{b64encode(digest).decode('ascii')}"
    return out


def _error(status: int, content: bytes) -> Cloud115Error:
    try:
        root = ElementTree.fromstring(content)
        code, message = root.findtext("Code") or "", root.findtext("Message") or ""
    except ElementTree.ParseError:
        code, message = "", ""
    if code == "NoSuchUpload":
        return UploadGone("上传任务已不存在", code=code)
    if code in ("SecurityTokenExpired", "InvalidAccessKeyId", "RequestTimeTooSkewed"):
        return TokenExpired(message or "上传凭证过期", code=code)
    if status >= 500:
        return Unreachable("115 的存储服务出错", code=code or status)
    if status == 429:
        return Throttled("115 的存储服务拒绝了请求", code=status)
    return Rejected(message or "115 的存储服务拒绝了请求", code=code or status)


class OssClient:
    def __init__(self, http: AsyncSession[Any], *, endpoint: str = ENDPOINT, virtual_host: bool = True) -> None:
        self._http = http
        self._endpoint = endpoint
        self._virtual_host = virtual_host

    def _url(self, target: OssObject, params: Mapping[str, str]) -> str:
        parts = urlsplit(self._endpoint)
        path = quote(target.key)
        host = f"{target.bucket}.{parts.netloc}" if self._virtual_host else parts.netloc
        prefix = "" if self._virtual_host else f"/{target.bucket}"
        query = "&".join(f"{key}={quote(value, safe='')}" if value else key for key, value in params.items())
        return f"{parts.scheme}://{host}{prefix}/{path}{'?' + query if query else ''}"

    async def _request(
        self,
        method: str,
        target: OssObject,
        token: OssToken,
        params: Mapping[str, str],
        *,
        data: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = _TIMEOUT,
    ) -> tuple[bytes, Mapping[str, str | None]]:
        # curl 发送正文时会自行补 Content-Type, 与签名不一致; 因此明确给出
        base = {"content-type": "application/octet-stream", **(headers or {})}
        signed = sign(token, method, target, params, base, date=formatdate(usegmt=True))
        verb = "PUT" if method == "PUT" else "POST" if method == "POST" else "GET"
        try:
            response = await self._http.request(
                verb, self._url(target, params), data=data, headers=signed, timeout=timeout, quote=False
            )
        except RequestException as exc:
            raise Unreachable(f"连不上 115 的存储服务: {type(exc).__name__}") from None
        if response.status_code >= 300:
            raise _error(response.status_code, response.content)
        return response.content, response.headers

    async def start(self, target: OssObject, token: OssToken) -> str:
        """新建分块上传, 返回它的 id."""
        content, _ = await self._request("POST", target, token, {"uploads": "", "sequential": ""}, data=b"")
        upload_id = _xml(content).findtext("UploadId")
        if not upload_id:
            raise Rejected("115 的存储服务没有返回上传任务")
        return upload_id

    async def put_part(self, target: OssObject, token: OssToken, upload_id: str, number: int, data: bytes) -> Part:
        """上传一块, 并用返回的 ETag (这一块的 MD5) 核对."""
        params = {"partNumber": str(number), "uploadId": upload_id}
        _, headers = await self._request("PUT", target, token, params, data=data, timeout=_PART_TIMEOUT)
        etag = headers.get("etag") or ""
        if etag.strip('"').upper() != hashlib.md5(data, usedforsecurity=False).hexdigest().upper():
            raise Unreachable("上传的分块校验不对")
        return Part(number, etag, len(data))

    async def parts(self, target: OssObject, token: OssToken, upload_id: str) -> list[Part]:
        """已经收下的分块."""
        found: list[Part] = []
        marker = ""
        while True:
            params = {"uploadId": upload_id, "max-parts": "1000"}
            if marker:
                params["part-number-marker"] = marker
            root = _xml((await self._request("GET", target, token, params))[0])
            for item in root.iterfind("Part"):
                number, size = item.findtext("PartNumber"), item.findtext("Size")
                if number is None or size is None:
                    raise Unreachable("115 的存储服务返回的分块列表认不出")
                found.append(Part(int(number), item.findtext("ETag") or "", int(size)))
            following = root.findtext("NextPartNumberMarker") or ""
            if root.findtext("IsTruncated") != "true" or following in ("", marker):
                return found
            marker = following

    async def finish(
        self, target: OssObject, token: OssToken, upload_id: str, parts: list[Part], *, callback: str, callback_var: str
    ) -> bytes:
        """合并分块. OSS 随后通知 115 登记文件, 返回的是 115 的应答."""
        body = "".join(f"<Part><PartNumber>{part.number}</PartNumber><ETag>{part.etag}</ETag></Part>" for part in parts)
        headers = {
            "content-type": "text/xml",
            "x-oss-callback": b64encode(callback.encode()).decode("ascii"),
            "x-oss-callback-var": b64encode(callback_var.encode()).decode("ascii"),
        }
        data = f"<CompleteMultipartUpload>{body}</CompleteMultipartUpload>".encode()
        content, _ = await self._request(
            "POST", target, token, {"uploadId": upload_id}, data=data, headers=headers, timeout=_PART_TIMEOUT
        )
        return content


def _xml(content: bytes) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(content)
    except ElementTree.ParseError:
        raise Unreachable("115 的存储服务的应答认不出") from None
