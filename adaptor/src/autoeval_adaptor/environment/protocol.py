"""``autoeval.environment.v1`` 协议：版本、JSON 信封、错误码与摘要工具。

平台与执行节点之间只通过该协议通信：每次 CLI 调用在 stdout 输出**一份** JSON 信封，
成功为 ``ok/data/warnings``，失败为 ``ok/error`` 并使用非零退出码；人读诊断统一写 stderr。
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, TextIO

from ..errors import AdaptorError

PROTOCOL = "autoeval.environment.v1"
SUPPORTED_PROTOCOLS = (PROTOCOL,)
NODE_PROTOCOL_VERSION = "1.0"


class ErrorCode(str, Enum):
    """契约错误码。前四类为规格要求可区分的错误。"""

    INVALID_REQUEST = "invalid_request"
    PROTOCOL_UNSUPPORTED = "protocol_unsupported"
    SCENARIO_UNKNOWN = "scenario_unknown"
    ARCH_UNSUPPORTED = "arch_unsupported"
    RUNTIME_MISSING = "runtime_missing"
    ASSET_MISSING = "asset_missing"
    RELEASE_REJECTED = "release_rejected"
    FROZEN_IDENTITY_MISMATCH = "frozen_identity_mismatch"
    OWNER_MISMATCH = "owner_mismatch"
    INTERNAL_ERROR = "internal_error"


_EXIT_CODES = {
    ErrorCode.INVALID_REQUEST: 2,
    ErrorCode.PROTOCOL_UNSUPPORTED: 2,
    ErrorCode.SCENARIO_UNKNOWN: 2,
    ErrorCode.ARCH_UNSUPPORTED: 2,
    ErrorCode.RUNTIME_MISSING: 3,
    ErrorCode.ASSET_MISSING: 3,
    ErrorCode.RELEASE_REJECTED: 3,
    ErrorCode.FROZEN_IDENTITY_MISMATCH: 4,
    ErrorCode.OWNER_MISMATCH: 4,
    ErrorCode.INTERNAL_ERROR: 5,
}


@dataclass
class ContractError(AdaptorError):
    """带错误码的契约异常；``exit_code`` 用于 CLI 退出码。"""

    code: ErrorCode
    message: str
    details: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__(self.message)
        self.exit_code = _EXIT_CODES[self.code]

    def to_dict(self) -> dict:
        return {
            "code": self.code.value,
            "message": self.message,
            "details": dict(self.details),
        }


def require_protocol(value: str | None) -> str:
    if value is None:
        return PROTOCOL
    if value not in SUPPORTED_PROTOCOLS:
        raise ContractError(
            ErrorCode.PROTOCOL_UNSUPPORTED,
            f"不支持的协议版本: {value}",
            {"requested": value, "supported": list(SUPPORTED_PROTOCOLS)},
        )
    return value


def canonical_json(value: Any) -> str:
    """稳定序列化：键排序、无多余空白，用于摘要与幂等比较。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(value: Any) -> str:
    payload = value if isinstance(value, str) else canonical_json(value)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def ok_envelope(data: dict, warnings: Iterable[str] = ()) -> dict:
    return {
        "protocol": PROTOCOL,
        "node_protocol_version": NODE_PROTOCOL_VERSION,
        "ok": True,
        "data": data,
        "warnings": list(warnings),
    }


def fail_envelope(error: ContractError) -> dict:
    return {
        "protocol": PROTOCOL,
        "node_protocol_version": NODE_PROTOCOL_VERSION,
        "ok": False,
        "error": error.to_dict(),
    }


def emit(payload: dict, stream: TextIO | None = None) -> None:
    """向 stdout（或指定流）写出单行 JSON 信封。"""
    target = stream if stream is not None else sys.stdout
    target.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
    target.flush()


def diagnose(message: str) -> None:
    """人读诊断只写 stderr，避免污染 stdout 的契约输出。"""
    print(f"[environment] {message}", file=sys.stderr)
