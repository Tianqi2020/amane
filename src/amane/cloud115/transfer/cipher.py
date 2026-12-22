"""115 传输接口的加解密: 取下载地址的请求与应答、上传初始化的请求与应答.

算法与固定密钥取自 p115cipher (GPL-3.0). 本模块只有纯函数, 不联网, 不含任何账号信息.
"""

from __future__ import annotations

from base64 import b64decode, b64encode
from binascii import crc32
from hashlib import md5, sha1

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_RSA_N = int(
    "8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b8602136477198a6e2683149659bd122c33592"
    "fdb5ad47944ad1ea4d36c6b172aad6338c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1"
    "0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683",
    16,
)
_RSA_E = 0x10001
_RSA_BLOCK = 128
_XOR_TABLE = bytes.fromhex(
    "f0e569aebfdcbf8a1a45e8be7da673b8de8fe7c445da86c49b648b146ab4f1aa3801359e26692c86006b4fa5363462a6"
    "2a966818f24afdbd6b978f4d8f8913b76c8e93ed0e0d483ed72f88d8fefe7e8650954fd1eb832634db667b9c7e9d7a81"
    "32eab633de3aa95934663baaba816048b9d5819cf86c8477ff5478265fbee81e369f34805c452c9b76d51b8fccc3b8f5"
)
_REQUEST_SEED = bytes(16)
"""请求里的 16 字节随机数. 服务端用它派生应答的密钥, 固定为零即可."""
_REQUEST_KEY = bytes.fromhex("8da5a58d")
_REQUEST_KEY_LONG = bytes.fromhex("7806ad4c33865d184c013f46")

_AES_KEY = bytes.fromhex("fb1a19d652f5aaf7bc651d0f69bf422f")
_AES_IV = bytes.fromhex("69bf422f49960550a0ad44ec3446cb4c")
_ECDH_PUBLIC = bytes.fromhex("1d030e80a178dceececda377de128d8ed9ddcf55ae61ed46ea121a1cfc81")
"""与上面的 AES 密钥配套的客户端公钥, 随请求发给服务端; 服务端据此算出同一个 AES 密钥."""
_CRC_SALT = b"^j>WD3Kr?J2gLFjD4W2y@"
_TOKEN_SALT = "Qclm8MGWUv59TnrR0XPg"
_LZ4_BLOCK = 0x2000


class CipherError(ValueError):
    """密文的格式不对."""


def _derive(seed: bytes, length: int) -> bytes:
    key = bytearray(length)
    for i in range(length):
        key[i] = _XOR_TABLE[length * (length - 1 - i)] ^ ((seed[i] + _XOR_TABLE[length * i]) & 0xFF)
    return bytes(key)


def _xor(data: bytes, key: bytes) -> bytes:
    """开头的 ``len(data) % 4`` 字节单独用密钥开头异或, 其余部分从密钥头重新循环."""
    head = len(data) % 4
    out = bytearray(a ^ b for a, b in zip(data[:head], key, strict=False))
    out += bytes(value ^ key[i % len(key)] for i, value in enumerate(data[head:]))
    return bytes(out)


def encrypt_request(data: bytes) -> str:
    """取下载地址的请求正文 (``data`` 字段)."""
    mixed = _REQUEST_SEED + _xor(_xor(data, _REQUEST_KEY)[::-1], _REQUEST_KEY_LONG)
    out = bytearray()
    size = _RSA_BLOCK - 11
    for start in range(0, len(mixed), size):
        chunk = mixed[start : start + size]
        padded = b"\x00" + b"\x02" * (_RSA_BLOCK - 2 - len(chunk)) + b"\x00" + chunk
        out += pow(int.from_bytes(padded), _RSA_E, _RSA_N).to_bytes(_RSA_BLOCK)
    return b64encode(out).decode("ascii")


def decrypt_response(text: str) -> bytes:
    """取下载地址的应答 (``data`` 字段)."""
    try:
        raw = b64decode(text, validate=True)
    except ValueError as exc:
        raise CipherError("应答不是 base64") from exc
    if not raw or len(raw) % _RSA_BLOCK:
        raise CipherError("应答长度不对")
    plain = bytearray()
    for start in range(0, len(raw), _RSA_BLOCK):
        block = pow(int.from_bytes(raw[start : start + _RSA_BLOCK]), _RSA_E, _RSA_N).to_bytes(_RSA_BLOCK)
        end = block.find(0, 1)
        if end < 0:
            raise CipherError("应答的填充不对")
        plain += block[end + 1 :]
    if len(plain) < 16:
        raise CipherError("应答太短")
    return _xor(_xor(bytes(plain[16:]), _derive(bytes(plain[:16]), 12))[::-1], _REQUEST_KEY)


def encrypt_form(data: bytes) -> bytes:
    """上传初始化的请求正文."""
    padder = padding.PKCS7(128).padder()
    encryptor = Cipher(algorithms.AES(_AES_KEY), modes.CBC(_AES_IV)).encryptor()
    # 长度正好是 16 的倍数时服务端不要求填充块
    padded = data if len(data) % 16 == 0 else padder.update(data) + padder.finalize()
    return encryptor.update(padded) + encryptor.finalize()


def decrypt_form(data: bytes) -> bytes:
    """上传初始化的应答: AES 解密后是若干段 LZ4, 每段前有 2 字节长度, 末尾有填充."""
    usable = len(data) - len(data) % 16
    if not usable:
        raise CipherError("应答太短")
    decryptor = Cipher(algorithms.AES(_AES_KEY), modes.CBC(_AES_IV)).decryptor()
    plain = decryptor.update(data[:usable]) + decryptor.finalize()
    if 0 < (pad := plain[-1]) < 16 and plain.endswith(bytes([pad]) * pad):
        plain = plain[:-pad]
    out = bytearray()
    pos = 0
    while pos + 2 < len(plain):
        size = int.from_bytes(plain[pos : pos + 2], "little")
        if size == 0:
            break
        block = plain[pos + 2 : pos + 2 + size]
        if len(block) < size:
            raise CipherError("应答不完整")
        out += lz4_block(block)
        pos += 2 + size
    return bytes(out)


def lz4_block(src: bytes, *, limit: int = _LZ4_BLOCK) -> bytes:
    """解一段 LZ4 (block 格式). 解出的长度超过 ``limit`` 时按格式不对处理."""
    out = bytearray()
    pos = 0

    def length(base: int) -> int:
        nonlocal pos
        if base < 15:
            return base
        while True:
            step = src[pos]
            pos += 1
            base += step
            if step != 255:
                return base

    try:
        while pos < len(src):
            token = src[pos]
            pos += 1
            literal = length(token >> 4)
            if pos + literal > len(src):
                raise CipherError("LZ4 数据不完整")
            out += src[pos : pos + literal]
            pos += literal
            if pos >= len(src):
                break
            offset = src[pos] | src[pos + 1] << 8
            pos += 2
            match = length(token & 15) + 4
            if not 0 < offset <= len(out) or len(out) + match > limit:
                raise CipherError("LZ4 数据不对")
            for _ in range(match):
                out.append(out[-offset])
    except IndexError as exc:
        raise CipherError("LZ4 数据不完整") from exc
    if len(out) > limit:
        raise CipherError("LZ4 数据不对")
    return bytes(out)


def sha1_hex(data: bytes) -> str:
    return sha1(data).hexdigest().upper()


def key_token(timestamp: int) -> str:
    """上传初始化的 ``k_ec`` 参数: 时间戳与客户端公钥."""
    token = bytearray(_ECDH_PUBLIC[:15])
    token += b"\x00s\x00\x00\x00"
    token += timestamp.to_bytes(4, "little")
    token += _ECDH_PUBLIC[15:]
    token += b"\x00\x01\x00\x00\x00"
    token += crc32(_CRC_SALT + token).to_bytes(4, "little")
    return b64encode(token).decode("ascii")


def form_signature(*, user_id: str, user_key: str, file_sha1: str, target: str) -> str:
    inner = sha1(f"{user_id}{file_sha1}{target}0".encode()).hexdigest()
    return sha1(f"{user_key}{inner}000000".encode()).hexdigest().upper()


def form_token(
    *, user_id: str, file_sha1: str, size: int, timestamp: int, app_version: str, sign_key: str = "", sign_val: str = ""
) -> str:
    owner = md5(user_id.encode()).hexdigest()
    text = f"{_TOKEN_SALT}{file_sha1}{size}{sign_key}{sign_val}{user_id}{timestamp}{owner}{app_version}"
    return md5(text.encode()).hexdigest()
