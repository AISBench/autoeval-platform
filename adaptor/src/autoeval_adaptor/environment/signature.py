"""Ed25519 发布清单签名与验签（纯标准库实现，RFC 8032）。

发布归档中的 ``manifest.sig`` 保存 ``algorithm=ed25519``、清单摘要与签名值；
``release verify/publish`` 必须显式提供受信公钥（命令行 ``--public-key`` 或
环境变量 ``AE_RELEASE_PUBLIC_KEY``），未配置公钥或验签失败都拒绝登记索引。
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from typing import Any, Mapping

from .protocol import ContractError, ErrorCode, canonical_json

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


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
    if x % 2 != 0:
        x = _P - x
    return x


_BY = 4 * _inv(5) % _P
_BASE = (_recover_x(_BY), _BY)


def _add(p1: tuple[int, int], p2: tuple[int, int]) -> tuple[int, int]:
    x1, y1 = p1
    x2, y2 = p2
    factor = _D * x1 * x2 * y1 * y2 % _P
    x3 = (x1 * y2 + x2 * y1) * _inv(1 + factor) % _P
    y3 = (y1 * y2 + x1 * x2) * _inv(1 - factor) % _P
    return x3, y3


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
        raise ValueError("invalid point coordinate")
    x = _recover_x(y)
    if (x & 1) != (payload[31] >> 7):
        x = _P - x
    if (-x * x + y * y - 1 - _D * x * x * y * y) % _P != 0:
        raise ValueError("point is not on curve")
    return x, y


def ed25519_public_key(seed: bytes) -> bytes:
    """由 32 字节私钥种子推导 32 字节公钥。"""
    if len(seed) != 32:
        raise ValueError("ed25519 seed must be 32 bytes")
    digest = _sha512(seed)
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return _encode(_multiply(_BASE, scalar))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """RFC 8032 确定性签名，返回 64 字节签名。"""
    if len(seed) != 32:
        raise ValueError("ed25519 seed must be 32 bytes")
    digest = _sha512(seed)
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    prefix = digest[32:]
    public = _encode(_multiply(_BASE, scalar))
    nonce = int.from_bytes(_sha512(prefix + message), "little") % _L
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


def _decode_key(value: str, field: str) -> bytes:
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
    except Exception:
        raw = b""
    if len(raw) == 32:
        return raw
    raise ContractError(
        ErrorCode.INVALID_REQUEST,
        f"{field} 必须是 32 字节 Ed25519 密钥（hex 或 base64）",
        {"field": field},
    )


def load_public_key(value: str) -> bytes:
    """接受 32 字节 hex/base64 字符串，或包含该内容的文件路径。"""
    text = str(value or "").strip()
    if not text:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            "未配置受信公钥（--public-key 或 AE_RELEASE_PUBLIC_KEY）",
            {"field": "public_key"},
        )
    path = Path(text)
    if path.is_file():
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"无法读取受信公钥文件: {exc}",
                {"field": "public_key", "path": str(path)},
            ) from None
    return _decode_key(text, "public_key")


def load_private_key(value: str) -> bytes:
    """测试与发布脚本使用：接受 32 字节 seed 的 hex/base64 或文件路径。"""
    text = str(value or "").strip()
    path = Path(text)
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
    return _decode_key(text, "private_key")


def _decode_signature(value: str) -> bytes:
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
    except Exception:
        raw = b""
    return raw if len(raw) == 64 else b""


def signature_verifier(public_key: str):
    """构造 ``verify_release`` 使用的受信公钥验签器。"""
    key = load_public_key(public_key)

    def verify(manifest: Mapping[str, Any], signature: str) -> bool:
        raw_signature = _decode_signature(signature)
        if not raw_signature:
            return False
        message = canonical_json(dict(manifest)).encode("utf-8")
        return ed25519_verify(key, message, raw_signature)

    return verify


def sign_manifest(manifest: Mapping[str, Any], private_key: str) -> str:
    """返回清单 canonical JSON 的 Ed25519 签名（hex），供发布脚本写入 manifest.sig。"""
    seed = load_private_key(private_key)
    message = canonical_json(dict(manifest)).encode("utf-8")
    return ed25519_sign(seed, message).hex()
