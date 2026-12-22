"""115 传输接口的加解密. ``cipher_vectors.json`` 是用 p115cipher 对编造的数据算出的对照值."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from amane.cloud115.api import Rejected, Throttled, Unreachable
from amane.cloud115.transfer import cipher, oss
from amane.cloud115.transfer.oss import OssObject, OssToken, TokenExpired, UploadGone, sign

V = json.loads((Path(__file__).parent / "cipher_vectors.json").read_text(encoding="utf-8"))
SHA1 = "A" * 40


def test_matches_reference_values() -> None:
    assert [cipher.encrypt_request(text.encode()) for text in V["request"]] == V["request_out"]
    assert [cipher.encrypt_form(text.encode()).hex() for text in V["form"]] == V["form_out"]
    assert cipher.key_token(1700000000) == V["k_ec"]
    signature = cipher.form_signature(user_id="100001", user_key="ABCDEF0123456789", file_sha1=SHA1, target="U_1_0")
    assert signature == V["sig"]
    for expected, extra in ((V["token"], {}), (V["token2"], {"sign_key": "KEY1", "sign_val": "B" * 40})):
        token = cipher.form_token(
            user_id="100001", file_sha1=SHA1, size=123, timestamp=1700000000, app_version="36.2.28", **extra
        )
        assert token == expected


@pytest.mark.parametrize("name", ["resp_zero", "resp_pkcs"])
def test_decrypts_form_reply_with_either_padding(name: str) -> None:
    assert cipher.decrypt_form(bytes.fromhex(V[name])).decode() == V["body"]


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (b"\x50hello", b"hello"),
        (b"\x11a\x01\x00", b"a" * 6),
        (b"\x24ab\x02\x00\x10c", b"ab" * 5 + b"c"),
        (b"\x1fa\x01\x00\x03", b"a" * 23),
    ],
    ids=["literal", "repeat-one", "overlap-then-literal", "long-match"],
)
def test_lz4_block(block: bytes, expected: bytes) -> None:
    assert cipher.lz4_block(block) == expected


@pytest.mark.parametrize(
    "block",
    [
        b"\x50he",
        b"\x11a\x05\x00",
        b"\x11a\x00\x00",
        b"\x11a\x01",
        b"\xf0\xff",
        b"\x1fa\x01\x00" + b"\xff" * 40 + b"\x00",
    ],
    ids=["short-literal", "offset-too-far", "zero-offset", "cut-offset", "cut-length", "too-long"],
)
def test_lz4_rejects_broken_input(block: bytes) -> None:
    with pytest.raises(cipher.CipherError):
        cipher.lz4_block(block)


@pytest.mark.parametrize("text", ["", "%%%", "YWJj"], ids=["empty", "not-base64", "wrong-length"])
def test_decrypt_response_rejects_broken_input(text: str) -> None:
    with pytest.raises(cipher.CipherError):
        cipher.decrypt_response(text)


def test_oss_signature_matches_documented_example() -> None:
    """OSS 文档「在 Header 中包含签名」一节给出的示例."""
    token = OssToken("44CF9590006BF252F707", "OtxrzxIsfpFjA7SwPzILwy8Bw21TLhquhboDYROV", "", datetime.now(UTC))
    signed = sign(
        token,
        "PUT",
        OssObject("oss-example", "nelson"),
        {},
        {
            "Content-MD5": "ODBGOERFMDMzQTczRUY3NUE3NzA5QzdFNUYzMDQxNEM=",
            "Content-Type": "text/html",
            "X-OSS-Meta-Author": "foo@bar.com",
            "X-OSS-Magic": "abracadabra",
        },
        date="Thu, 17 Nov 2005 18:49:58 GMT",
    )
    assert signed["authorization"] == "OSS 44CF9590006BF252F707:26NBxoKdsyly4EDv6inkoDft/yA="


@pytest.mark.parametrize(
    ("status", "content", "kind"),
    [
        (404, b"<Error><Code>NoSuchUpload</Code></Error>", UploadGone),
        (403, b"<Error><Code>SecurityTokenExpired</Code></Error>", TokenExpired),
        (403, b"<Error><Code>AccessDenied</Code><Message>no</Message></Error>", Rejected),
        (502, b"<html>", Unreachable),
        (429, b"", Throttled),
        (400, b"not xml", Rejected),
    ],
)
def test_oss_errors_are_classified(status: int, content: bytes, kind: type[Exception]) -> None:
    assert type(oss._error(status, content)) is kind
