"""场景运行时身份、资产绑定与规范化描述符。

描述符是平台冻结、节点复核的同一份规范化结构：字段排序固定，``digest()`` 为其
规范化 JSON 的 SHA-256；临时主机探测结果不得进入描述符，避免污染摘要。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from .protocol import PROTOCOL, ContractError, ErrorCode, canonical_json, sha256_hex

_ARCH_ALIASES = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "x64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}
_IMAGE_ID_RE = re.compile(r"^(?:sha256:[0-9a-f]{64}|[^\s@]+@sha256:[0-9a-f]{64})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RUNTIME_VERSION_RE = re.compile(r"^[0-9A-Za-z._-]+$")

RUNTIME_IDENTITY_FIELDS = (
    "tool",
    "scenario",
    "runtime_version",
    "os",
    "arch",
    "image_id",
    "manifest_sha256",
)


def normalize_arch(arch: str) -> str:
    key = (arch or "").strip().lower()
    if key not in _ARCH_ALIASES:
        raise ContractError(
            ErrorCode.ARCH_UNSUPPORTED,
            f"不支持的架构: {arch!r}",
            {
                "requested": arch,
                "supported": sorted(set(_ARCH_ALIASES.values())),
            },
        )
    return _ARCH_ALIASES[key]


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"字段 {field} 必须是非空字符串",
            {"field": field, "value": value},
        )
    return value.strip()


def _require_sha256(value: Any, field: str) -> str:
    text = _require_text(value, field)
    if not _SHA256_RE.fullmatch(text):
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"字段 {field} 必须是 64 位十六进制 SHA-256",
            {"field": field, "value": text},
        )
    return text


def _require_image_id(value: Any, field: str = "image_id") -> str:
    text = _require_text(value, field)
    if not _IMAGE_ID_RE.fullmatch(text):
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"字段 {field} 必须是完整镜像 ID（含 sha256 摘要），不能只写 tag",
            {"field": field, "value": text},
        )
    return text


def validate_runtime_version(value: Any) -> str:
    """运行时版本会进入发布路径与索引键，只允许安全字符并拒绝路径片段。"""
    text = _require_text(value, "runtime_version")
    if (
        not _RUNTIME_VERSION_RE.fullmatch(text)
        or ".." in text
        or text in {".", ".."}
    ):
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"runtime_version 只能是字母、数字与 ._- 且不能包含路径片段: {text!r}",
            {"field": "runtime_version", "value": text},
        )
    return text


@dataclass(frozen=True)
class RuntimeIdentity:
    """一次场景发布的运行时身份；数据集不参与该身份。"""

    tool: str
    scenario: str
    runtime_version: str
    os: str
    arch: str
    image_id: str
    manifest_sha256: str

    def validate(self) -> "RuntimeIdentity":
        _require_text(self.tool, "tool")
        _require_text(self.scenario, "scenario")
        validate_runtime_version(self.runtime_version)
        _require_text(self.os, "os").lower()
        normalize_arch(self.arch)
        _require_image_id(self.image_id)
        _require_sha256(self.manifest_sha256, "manifest_sha256")
        return self

    def to_dict(self) -> dict:
        return {
            "tool": self.tool,
            "scenario": self.scenario,
            "runtime_version": self.runtime_version,
            "os": self.os.lower(),
            "arch": normalize_arch(self.arch),
            "image_id": self.image_id,
            "manifest_sha256": self.manifest_sha256,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "RuntimeIdentity":
        if not isinstance(payload, Mapping):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "runtime 必须是对象",
                {"field": "runtime", "value": payload},
            )
        missing = [key for key in RUNTIME_IDENTITY_FIELDS if key not in payload]
        if missing:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"runtime 缺少字段: {', '.join(missing)}",
                {"missing": missing},
            )
        return cls(
            tool=payload["tool"],
            scenario=payload["scenario"],
            runtime_version=payload["runtime_version"],
            os=payload["os"],
            arch=payload["arch"],
            image_id=payload["image_id"],
            manifest_sha256=payload["manifest_sha256"],
        ).validate()


@dataclass(frozen=True)
class AssetBinding:
    """数据集资产绑定；清单摘要约束传输与重试。"""

    dataset_key: str
    dataset_version: str
    manifest_sha256: str | None = None

    def validate(self) -> "AssetBinding":
        _require_text(self.dataset_key, "dataset_key")
        _require_text(self.dataset_version, "dataset_version")
        if self.manifest_sha256 is not None:
            _require_sha256(self.manifest_sha256, "assets[].manifest_sha256")
        return self

    def to_dict(self) -> dict:
        payload = {
            "dataset_key": self.dataset_key,
            "dataset_version": self.dataset_version,
        }
        if self.manifest_sha256 is not None:
            payload["manifest_sha256"] = self.manifest_sha256
        return payload


@dataclass(frozen=True)
class EnvironmentDescriptor:
    """场景运行时、标准输入与资产身份的规范化描述符。"""

    runtime: RuntimeIdentity
    standard_input_sha256: str | None = None
    assets: tuple[AssetBinding, ...] = ()
    case_images: tuple[tuple[str, str], ...] = ()

    def validate(self) -> "EnvironmentDescriptor":
        self.runtime.validate()
        if self.standard_input_sha256 is not None:
            _require_sha256(self.standard_input_sha256, "standard_input_sha256")
        seen: set[tuple[str, str]] = set()
        for asset in self.assets:
            asset.validate()
            key = (asset.dataset_key, asset.dataset_version)
            if key in seen:
                raise ContractError(
                    ErrorCode.INVALID_REQUEST,
                    f"资产重复: {asset.dataset_key}@{asset.dataset_version}",
                    {"dataset_key": asset.dataset_key, "dataset_version": asset.dataset_version},
                )
            seen.add(key)
        for case_id, image_id in self.case_images:
            _require_text(case_id, "case_images[].case_id")
            _require_image_id(image_id, "case_images[].image_id")
        return self

    def to_dict(self) -> dict:
        return {
            "protocol": PROTOCOL,
            "runtime": self.runtime.to_dict(),
            "standard_input_sha256": self.standard_input_sha256,
            "assets": [
                asset.to_dict()
                for asset in sorted(
                    self.assets, key=lambda item: (item.dataset_key, item.dataset_version)
                )
            ],
            "case_images": dict(sorted(self.case_images)),
        }

    def digest(self) -> str:
        return descriptor_digest(self.to_dict())


def descriptor_digest(payload: Mapping[str, Any] | EnvironmentDescriptor) -> str:
    """规范化描述符摘要；忽略可能存在的 ``descriptor_sha256`` 字段。"""
    if isinstance(payload, EnvironmentDescriptor):
        payload = payload.to_dict()
    normalized = {key: value for key, value in dict(payload).items() if key != "descriptor_sha256"}
    return sha256_hex(canonical_json(normalized))


def assert_frozen_identity(
    frozen: RuntimeIdentity | Mapping[str, Any],
    current: RuntimeIdentity | Mapping[str, Any],
) -> None:
    """冻结身份与当前身份不一致时阻塞派发。"""
    frozen_payload = frozen.to_dict() if isinstance(frozen, RuntimeIdentity) else dict(frozen)
    current_payload = current.to_dict() if isinstance(current, RuntimeIdentity) else dict(current)

    mismatched = {}
    for field_name in RUNTIME_IDENTITY_FIELDS:
        before = frozen_payload.get(field_name)
        after = current_payload.get(field_name)
        if specified(before) and specified(after) and before != after:
            mismatched[field_name] = {"frozen": before, "current": after}
    if mismatched:
        raise ContractError(
            ErrorCode.FROZEN_IDENTITY_MISMATCH,
            f"冻结运行时身份与当前不一致: {', '.join(sorted(mismatched))}",
            {"mismatched": mismatched},
        )


def specified(value: Any) -> bool:
    return value not in (None, "")
