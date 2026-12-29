"""发布清单签名与摘要复核（Ed25519，纯标准库实现）。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from typing import Any

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    return json.dumps(
        dict(manifest), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_manifest_bytes(manifest)).hexdigest()


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _inv(value: int) -> int:
    return pow(value, _P - 2, _P)


def _recover_x(y: int) -> int:
    xx = (y * y - 1) * _inv(_D * y * y + 1) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = x * _I % _P
    if (x * x - xx) % _P != 0:
        raise ValueError("invalid curve point")
    return _P - x if x % 2 else x


_BY = 4 * _inv(5) % _P
_BASE = (_recover_x(_BY), _BY)


def _add(p1: tuple[int, int], p2: tuple[int, int]) -> tuple[int, int]:
    x1, y1 = p1
    x2, y2 = p2
    factor = _D * x1 * x2 * y1 * y2 % _P
    return (
        (x1 * y2 + x2 * y1) * _inv(1 + factor) % _P,
        (y1 * y2 + x1 * x2) * _inv(1 - factor) % _P,
    )


def _multiply(point: tuple[int, int], scalar: int) -> tuple[int, int]:
    result = (0, 1)
    addend = point
    while scalar > 0:
        if scalar & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        scalar >>= 1
    return result


def _encode(point: tuple[int, int]) -> bytes:
    x, y = point
    payload = bytearray(y.to_bytes(32, "little"))
    payload[31] |= (x & 1) << 7
    return bytes(payload)


def _decode(payload: bytes) -> tuple[int, int]:
    if len(payload) != 32:
        raise ValueError("invalid point length")
    y = int.from_bytes(payload, "little") & ((1 << 255) - 1)
    if y >= _P:
        raise ValueError("invalid coordinate")
    x = _recover_x(y)
    if (x & 1) != (payload[31] >> 7):
        x = _P - x
    if (-x * x + y * y - 1 - _D * x * x * y * y) % _P != 0:
        raise ValueError("point not on curve")
    return x, y


def ed25519_public_key(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("ed25519 seed must be 32 bytes")
    digest = _sha512(seed)
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return _encode(_multiply(_BASE, scalar))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("ed25519 seed must be 32 bytes")
    digest = _sha512(seed)
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    public = _encode(_multiply(_BASE, scalar))
    nonce = int.from_bytes(_sha512(digest[32:] + message), "little") % _L
    encoded_r = _encode(_multiply(_BASE, nonce))
    challenge = int.from_bytes(_sha512(encoded_r + public + message), "little") % _L
    s = (nonce + challenge * scalar) % _L
    return encoded_r + s.to_bytes(32, "little")


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_key) != 32 or len(signature) != 64:
        return False
    try:
        public_point = _decode(public_key)
        r_point = _decode(signature[:32])
        s = int.from_bytes(signature[32:], "little")
        if s >= _L:
            return False
        challenge = int.from_bytes(
            _sha512(signature[:32] + public_key + message), "little"
        ) % _L
        return _multiply(_BASE, s) == _add(r_point, _multiply(public_point, challenge))
    except (ValueError, ZeroDivisionError):
        return False


def decode_key(value: str) -> bytes:
    text = str(value or "").strip()
    if len(text) == 64:
        try:
            raw = bytes.fromhex(text)
            if len(raw) == 32:
                return raw
        except ValueError:
            pass
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) == 32:
        return raw
    raise ValueError("public key must be 32-byte Ed25519 key in hex/base64")


def decode_signature(value: str) -> bytes:
    text = str(value or "").strip()
    if len(text) == 128:
        try:
            raw = bytes.fromhex(text)
            if len(raw) == 64:
                return raw
        except ValueError:
            pass
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raw = b""
    return raw if len(raw) == 64 else b""


def verify_manifest_signature(
    manifest: Mapping[str, Any], signature_doc: Mapping[str, Any], public_key: str
) -> tuple[bool, str | None]:
    """返回 (是否通过, 失败原因)。"""
    try:
        key = decode_key(public_key)
    except ValueError as exc:
        return False, str(exc)
    digest = manifest_digest(manifest)
    if str(signature_doc.get("manifest_sha256") or "") != digest:
        return False, "签名清单摘要与 manifest.json 不一致"
    algorithm = str(signature_doc.get("algorithm") or "").strip().lower()
    if algorithm != "ed25519":
        return False, "签名算法必须为 ed25519"
    raw_signature = decode_signature(str(signature_doc.get("signature") or ""))
    if not raw_signature:
        return False, "签名清单缺少有效 signature"
    if not ed25519_verify(key, canonical_manifest_bytes(manifest), raw_signature):
        return False, "Ed25519 签名校验失败"
    return True, None
