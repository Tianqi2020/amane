"""本机上的假 115 传输服务: 下载地址、上传登记与分块存储, 加解密与签名都按真接口核对.

下载地址的应答由 115 的私钥加密, 测试换成自己生成的一对密钥 (``install_keys``).
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from base64 import b64decode, b64encode
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, parse_qsl, unquote, urlsplit

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from amane.cloud115.transfer import cipher
from amane.cloud115.transfer.api import Endpoints
from amane.cloud115.transfer.oss import OssObject, OssToken, sign

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

USER_ID = "100001"
USER_KEY = "TESTKEY"
BUCKET = "bucket"
_BLOCK = 128


@dataclass
class PendingUpload:
    name: str
    size: int
    sha1: str
    target: str
    pick_code: str
    parts: dict[int, bytes] = field(default_factory=dict)


@dataclass
class Fake115:
    files: dict[str, bytes] = field(default_factory=dict)
    """提取码 → 内容 (可下载的)."""
    known: set[str] = field(default_factory=set)
    """115 已有的内容 (SHA-1), 上传时秒传."""
    stored: dict[str, tuple[str, str, bytes]] = field(default_factory=dict)
    """传完的: 提取码 → (目标, 文件名, 内容)."""
    uploads: dict[str, PendingUpload] = field(default_factory=dict)
    cut_after: list[int] = field(default_factory=list)
    """接下来几次下载各在发出这么多字节后断开."""
    status_once: dict[str, list[int]] = field(default_factory=dict)
    """接口名 → 接下来几次直接返回的 HTTP 状态."""
    corrupt: bool = False
    """下载的内容改坏一个字节."""
    link_generation: int = 0
    links_valid_from: int = 0
    """小于它的下载地址都已失效."""
    token_generation: int = 0
    tokens_valid_from: int = 0
    lose_finish_reply: bool = False
    requests: list[str] = field(default_factory=list)
    ranges: list[tuple[int, int]] = field(default_factory=list)
    active: int = 0
    most_active: int = 0
    open_limit: int | None = None
    """同一个地址同时最多打开几次, 超过的返回 403."""
    link_query: str = ""
    """加在下载地址后面的参数, 如 ``?c=2``."""
    open_by_link: Counter[str] = field(default_factory=Counter)
    refused: int = 0
    delay_s: float = 0.0
    release_when: Callable[[], bool] | None = None
    released: threading.Event = field(default_factory=threading.Event)
    private: rsa.RSAPrivateNumbers = field(
        default_factory=lambda: rsa.generate_private_key(65537, 1024).private_numbers()
    )
    lock: threading.Lock = field(default_factory=threading.Lock)

    def install_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cipher, "_RSA_N", self.private.public_numbers.n)

    def take_status(self, name: str) -> int | None:
        with self.lock:
            pending = self.status_once.get(name)
            return pending.pop(0) if pending else None

    # --- 115 一侧的加解密 ---

    def _power(self, block: bytes) -> bytes:
        n = self.private.public_numbers.n
        return pow(int.from_bytes(block), self.private.d, n).to_bytes(_BLOCK)

    def open_request(self, text: str) -> dict[str, Any]:
        raw = b64decode(text)
        plain = b"".join(
            block[block.index(0, 1) + 1 :]
            for start in range(0, len(raw), _BLOCK)
            if (block := self._power(raw[start : start + _BLOCK]))
        )
        assert plain[:16] == bytes(16)
        key = bytes.fromhex("8da5a58d")
        long_key = bytes.fromhex("7806ad4c33865d184c013f46")
        return json.loads(cipher._xor(cipher._xor(plain[16:], long_key)[::-1], key))

    def seal_response(self, body: dict[str, Any]) -> str:
        seed = bytes(range(16))
        data = cipher._xor(json.dumps(body).encode(), bytes.fromhex("8da5a58d"))
        plain = seed + cipher._xor(data[::-1], cipher._derive(seed, 12))
        out = b""
        for start in range(0, len(plain), _BLOCK - 11):
            chunk = plain[start : start + _BLOCK - 11]
            out += self._power(b"\x00\x01" + b"\xff" * (_BLOCK - 3 - len(chunk)) + b"\x00" + chunk)
        return b64encode(out).decode()


def open_form(body: bytes) -> dict[str, str]:
    decryptor = Cipher(algorithms.AES(cipher._AES_KEY), modes.CBC(cipher._AES_IV)).decryptor()
    plain = decryptor.update(body) + decryptor.finalize()
    if 0 < plain[-1] < 16 and plain.endswith(bytes([plain[-1]]) * plain[-1]):
        plain = plain[: -plain[-1]]
    return dict(parse_qsl(plain.decode()))


def seal_form(body: dict[str, Any]) -> bytes:
    data = json.dumps(body).encode()
    if len(data) < 15:
        block = bytes([len(data) << 4]) + data
    else:
        rest = len(data) - 15
        block = b"\xf0" + b"\xff" * (rest // 255) + bytes([rest % 255]) + data
    plain = len(block).to_bytes(2, "little") + block
    plain += bytes(16 - len(plain) % 16)
    encryptor = Cipher(algorithms.AES(cipher._AES_KEY), modes.CBC(cipher._AES_IV)).encryptor()
    return encryptor.update(plain) + encryptor.finalize()


def _handler(fake: Fake115) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _reply(self, content: bytes, *, status: int = 200, headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _json(self, body: dict[str, Any], **kwargs: Any) -> None:
            self._reply(json.dumps(body).encode(), **kwargs)

        def _xml_error(self, code: str, status: int = 403) -> None:
            self._reply(f"<Error><Code>{code}</Code><Message>{code}</Message></Error>".encode(), status=status)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _route(self) -> None:
            url = urlsplit(self.path)
            body = self._body()
            name = url.path.split("/")[1]
            with fake.lock:
                fake.requests.append(name)
            status = fake.take_status(name)
            if status is not None:
                self._reply(b"", status=status)
                return
            getattr(self, f"do_{name}")(url.path, dict(parse_qsl(url.query, keep_blank_values=True)), body)

        do_GET = do_POST = do_PUT = _route

        def _logged_in(self) -> bool:
            return "UID=" in (self.headers.get("Cookie") or "")

        def do_downurl(self, path: str, query: dict[str, str], body: bytes) -> None:
            assert self._logged_in()
            asked = fake.open_request(parse_qs(body.decode())["data"][0])
            code = asked["pickcode"]
            assert asked["user_id"] == USER_ID
            found = {}
            if code in fake.files:
                with fake.lock:
                    fake.link_generation += 1
                    generation = fake.link_generation
                host = self.headers["Host"]
                address = f"http://{host}/cdn/{generation}/{code}{fake.link_query}"
                found = {"1": {"pick_code": code, "url": {"url": address}}}
            self._json({"state": True, "data": fake.seal_response(found)}, headers={"Set-Cookie": "link=ok; Path=/cdn"})

        def do_cdn(self, path: str, query: dict[str, str], body: bytes) -> None:
            with fake.lock:
                crowded = fake.open_limit is not None and fake.open_by_link[path] >= fake.open_limit
                fake.refused += crowded
                fake.open_by_link[path] += not crowded
            if crowded:
                self._reply(b"<h1>403 Forbidden</h1> /a.rar?t=1&u=2", status=403, headers={"Set-Cookie": "x=secret"})
                return
            self._send_file(path)

        def _send_file(self, path: str) -> None:
            _, _, generation, code = path.split("/")
            ok = self.headers.get("User-Agent") == "Mozilla/5.0" and self.headers.get_all("Cookie") == ["link=ok"]
            if not ok or int(generation) < fake.links_valid_from:
                self._reply(b"", status=403)
                return
            content = fake.files[code]
            matched = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers["Range"])
            assert matched is not None
            start, end = int(matched[1]), int(matched[2])
            piece = bytearray(content[start : end + 1])
            if fake.corrupt and start == 0:
                piece[0] ^= 1
            with fake.lock:
                fake.ranges.append((start, end))
                fake.active += 1
                fake.most_active = max(fake.most_active, fake.active)
                cut = fake.cut_after.pop(0) if fake.cut_after else None
            if fake.release_when is not None:  # (fork, Q343) 放行的连接先不回应, 等要看的情形都出现了
                deadline = time.monotonic() + 10
                while not fake.released.is_set() and time.monotonic() < deadline:
                    if fake.release_when():
                        fake.released.set()
                    time.sleep(0.01)
            time.sleep(fake.delay_s)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(content)}")
            self.send_header("Content-Length", str(len(piece)))
            self.end_headers()
            with fake.lock:
                fake.active -= 1
                fake.open_by_link[path] -= 1
            self.wfile.write(piece if cut is None else piece[:cut])
            if cut is not None:
                self.wfile.flush()
                self.close_connection = True

        def do_key(self, path: str, query: dict[str, str], body: bytes) -> None:
            self._json({"state": True, "data": {"userkey": USER_KEY}})

        def do_init(self, path: str, query: dict[str, str], body: bytes) -> None:
            form = open_form(body)
            assert b64decode(query["k_ec"])[20:24] == int(form["t"]).to_bytes(4, "little")
            size, sha1 = int(form["filesize"]), form["fileid"]
            assert form["sig"] == cipher.form_signature(
                user_id=USER_ID, user_key=USER_KEY, file_sha1=sha1, target=form["target"]
            )
            sign_key, sign_val = form.get("sign_key", ""), form.get("sign_val", "")
            assert form["token"] == cipher.form_token(
                user_id=USER_ID,
                file_sha1=sha1,
                size=size,
                timestamp=int(form["t"]),
                app_version=form["appversion"],
                sign_key=sign_key,
                sign_val=sign_val,
            )
            if size >= 1000 and not sign_key:
                self._reply(seal_form({"status": 7, "sign_key": "K1", "sign_check": "3-12"}))
                return
            if form["filename"].startswith("拒绝") and sha1 not in fake.known:
                self._reply(seal_form({"status": 0, "statuscode": 10002, "statusmsg": "校验失败"}))
                return
            with fake.lock:  # 几个文件同时登记时, 取号和占号之间不能插进别的线程, 否则两个文件同号
                code = f"pick{len(fake.uploads) + len(fake.stored) + 1}"
                reused = sha1 in fake.known
                if not reused:
                    pending = PendingUpload(form["filename"], size, sha1, form["target"], code)
                    pending.parts = {}
                    fake.uploads[code] = pending
            if reused:
                self._reply(seal_form({"status": 2, "pickcode": code}))
                return
            self._reply(seal_form({"status": 1, "pickcode": code, **_ticket(code)}))

        def do_resume(self, path: str, query: dict[str, str], body: bytes) -> None:
            code = parse_qs(body.decode())["pickcode"][0]
            self._json({"state": True, **_ticket(code)})

        def do_token(self, path: str, query: dict[str, str], body: bytes) -> None:
            fake.token_generation += 1
            expires = datetime.now(UTC) + timedelta(hours=1)
            self._json(
                {
                    "StatusCode": "200",
                    "AccessKeyId": "id",
                    "AccessKeySecret": "secret",
                    "SecurityToken": str(fake.token_generation),
                    "Expiration": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )

        def do_bucket(self, path: str, query: dict[str, str], body: bytes) -> None:
            code = unquote(path).split("/")[-1]
            generation = self.headers["x-oss-security-token"]
            given = {key.lower(): value for key, value in self.headers.items()}
            kept = {key: value for key, value in given.items() if key.startswith("x-oss-") or key == "content-type"}
            kept.pop("x-oss-security-token")
            token = OssToken("id", "secret", generation, datetime.now(UTC))
            target = OssObject(BUCKET, f"dir/{code}")
            expected = sign(token, self.command, target, query, kept, date=given["date"])["authorization"]
            if given["authorization"] != expected:
                self._xml_error("SignatureDoesNotMatch")
                return
            if int(generation) < fake.tokens_valid_from:
                self._xml_error("SecurityTokenExpired")
                return
            pending = fake.uploads.get(code)
            if "uploads" in query:
                assert "sequential" in query
                self._reply(f"<R><UploadId>up-{code}</UploadId></R>".encode())
            elif pending is None:
                self._xml_error("NoSuchUpload", status=404)
            elif self.command == "PUT":
                number = int(query["partNumber"])
                assert number == len(pending.parts) + 1
                pending.parts[number] = body
                self._reply(b"", headers={"ETag": f'"{hashlib.md5(body).hexdigest().upper()}"'})
            elif self.command == "GET":
                listed = "".join(
                    f"<Part><PartNumber>{n}</PartNumber><ETag>x</ETag><Size>{len(data)}</Size></Part>"
                    for n, data in pending.parts.items()
                )
                self._reply(f"<R><IsTruncated>false</IsTruncated>{listed}</R>".encode())
            else:
                self._finish(pending, body)

        def _finish(self, pending: PendingUpload, body: bytes) -> None:
            assert body.count(b"<Part>") == len(pending.parts)
            assert json.loads(b64decode(self.headers["x-oss-callback"])) == {"u": pending.pick_code}
            content = b"".join(pending.parts.values())
            matches = hashlib.sha1(content).hexdigest().upper() == pending.sha1
            with fake.lock:  # 移出和存入要一起做, 中间的总数少一个, 新登记的文件会取到用过的号
                del fake.uploads[pending.pick_code]
                if matches:
                    fake.stored[pending.pick_code] = (pending.target, pending.name, content)
            if not matches:
                self._json({"state": False, "message": "sha1 不一致"})
                return
            if fake.lose_finish_reply:
                self.close_connection = True
                return
            self._json({"state": True, "data": {"pick_code": pending.pick_code}})

    return Handler


def _ticket(code: str) -> dict[str, Any]:
    return {
        "bucket": BUCKET,
        "object": f"dir/{code}",
        "callback": {"callback": json.dumps({"u": code}), "callback_var": json.dumps({"x:pick_code": code})},
    }


@contextmanager
def serve(fake: Fake115) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(fake))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def endpoints(base: str) -> Endpoints:
    return Endpoints(
        downurl=f"{base}/downurl",
        upload_key=f"{base}/key",
        init=f"{base}/init",
        resume=f"{base}/resume",
        token=f"{base}/token",
    )
