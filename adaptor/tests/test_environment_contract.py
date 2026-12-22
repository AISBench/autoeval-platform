"""autoeval.environment.v1 协议与描述符契约测试。"""

from __future__ import annotations

import json

import pytest

from autoeval_adaptor.environment import (
    PROTOCOL,
    AssetBinding,
    ContractError,
    EnvironmentDescriptor,
    ErrorCode,
    RuntimeIdentity,
    assert_frozen_identity,
    descriptor_digest,
    fail_envelope,
    normalize_arch,
    ok_envelope,
    require_protocol,
    sha256_hex,
)

HEX_A = "a" * 64
HEX_B = "b" * 64
IMAGE_ID = "autoeval/ais_bench-llm_accuracy@sha256:" + HEX_A


def _runtime(**overrides) -> RuntimeIdentity:
    payload = {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "runtime_version": "v3.1-20261013-master",
        "os": "linux",
        "arch": "x86_64",
        "image_id": IMAGE_ID,
        "manifest_sha256": HEX_B,
    }
    payload.update(overrides)
    return RuntimeIdentity(**payload)


def test_ok_envelope_shape():
    payload = ok_envelope({"a": 1}, warnings=["w"])
    assert payload["protocol"] == PROTOCOL
    assert payload["ok"] is True
    assert payload["data"] == {"a": 1}
    assert payload["warnings"] == ["w"]


def test_fail_envelope_shape():
    error = ContractError(
        ErrorCode.SCENARIO_UNKNOWN, "未注册", {"tool": "x", "scenario": "y"}
    )
    payload = fail_envelope(error)
    assert payload["ok"] is False
    assert payload["error"] == {
        "code": "scenario_unknown",
        "message": "未注册",
        "details": {"tool": "x", "scenario": "y"},
    }
    assert error.exit_code == 2


def test_exit_codes_distinguish_categories():
    assert ContractError(ErrorCode.INVALID_REQUEST, "x").exit_code == 2
    assert ContractError(ErrorCode.RUNTIME_MISSING, "x").exit_code == 3
    assert ContractError(ErrorCode.ASSET_MISSING, "x").exit_code == 3
    assert ContractError(ErrorCode.FROZEN_IDENTITY_MISMATCH, "x").exit_code == 4
    assert ContractError(ErrorCode.OWNER_MISMATCH, "x").exit_code == 4


def test_require_protocol_accepts_current_and_rejects_other():
    assert require_protocol(PROTOCOL) == PROTOCOL
    assert require_protocol(None) == PROTOCOL
    with pytest.raises(ContractError) as excinfo:
        require_protocol("autoeval.environment.v2")
    assert excinfo.value.code is ErrorCode.PROTOCOL_UNSUPPORTED
    assert excinfo.value.details["supported"] == [PROTOCOL]


def test_sha256_hex_is_canonical_over_object_order():
    assert sha256_hex({"b": 1, "a": 2}) == sha256_hex(json.loads('{"a": 2, "b": 1}'))
    assert sha256_hex({"a": 2, "b": 1}) != sha256_hex({"a": 1, "b": 2})
    assert len(sha256_hex({})) == 64


def test_normalize_arch_aliases():
    assert normalize_arch("amd64") == "x86_64"
    assert normalize_arch("ARM64") == "aarch64"
    with pytest.raises(ContractError) as excinfo:
        normalize_arch("riscv64")
    assert excinfo.value.code is ErrorCode.ARCH_UNSUPPORTED


def test_runtime_identity_rejects_tag_only_image():
    with pytest.raises(ContractError) as excinfo:
        _runtime(image_id="autoeval/ais_bench-llm_accuracy:latest").validate()
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST
    assert excinfo.value.details["field"] == "image_id"


def test_runtime_identity_roundtrip_normalizes_arch():
    payload = _runtime(arch="amd64").validate().to_dict()
    assert payload["arch"] == "x86_64"
    assert payload["os"] == "linux"
    assert RuntimeIdentity.from_dict(payload).to_dict() == payload


def test_runtime_identity_from_dict_reports_missing_fields():
    with pytest.raises(ContractError) as excinfo:
        RuntimeIdentity.from_dict({"tool": "ais_bench"})
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST
    assert "manifest_sha256" in excinfo.value.details["missing"]


def test_descriptor_digest_is_stable_and_order_independent():
    first = EnvironmentDescriptor(
        runtime=_runtime(),
        standard_input_sha256=HEX_A,
        assets=(
            AssetBinding("mmmu_pro", "v1", HEX_B),
            AssetBinding("gpqa", "v1", HEX_A),
        ),
        case_images=(("case-b", IMAGE_ID),),
    )
    second = EnvironmentDescriptor(
        runtime=_runtime(),
        standard_input_sha256=HEX_A,
        assets=(
            AssetBinding("gpqa", "v1", HEX_A),
            AssetBinding("mmmu_pro", "v1", HEX_B),
        ),
        case_images=(("case-b", IMAGE_ID),),
    )
    assert first.digest() == second.digest()
    assert first.to_dict()["assets"][0]["dataset_key"] == "gpqa"
    assert descriptor_digest(first.to_dict()) == first.digest()


def test_descriptor_digest_ignores_embedded_digest_field():
    payload = EnvironmentDescriptor(runtime=_runtime()).to_dict()
    payload["descriptor_sha256"] = "c" * 64
    assert descriptor_digest(payload) == EnvironmentDescriptor(
        runtime=_runtime()
    ).digest()


def test_descriptor_rejects_duplicate_assets_and_bad_case_image():
    duplicate = EnvironmentDescriptor(
        runtime=_runtime(),
        assets=(AssetBinding("gpqa", "v1"), AssetBinding("gpqa", "v1")),
    )
    with pytest.raises(ContractError) as excinfo:
        duplicate.validate()
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST

    bad_case = EnvironmentDescriptor(
        runtime=_runtime(), case_images=(("case-a", "autoeval/case:latest"),)
    )
    with pytest.raises(ContractError) as excinfo:
        bad_case.validate()
    assert excinfo.value.details["field"] == "case_images[].image_id"


def test_assert_frozen_identity_detects_drift():
    frozen = _runtime().to_dict()
    assert_frozen_identity(frozen, frozen)

    drifted = _runtime(image_id="autoeval/ais_bench-llm_accuracy@sha256:" + HEX_B).to_dict()
    with pytest.raises(ContractError) as excinfo:
        assert_frozen_identity(frozen, drifted)
    assert excinfo.value.code is ErrorCode.FROZEN_IDENTITY_MISMATCH
    assert excinfo.value.details["mismatched"]["image_id"]["current"].endswith(HEX_B)
