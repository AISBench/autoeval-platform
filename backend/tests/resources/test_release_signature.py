"""平台部署前发布清单摘要与 Ed25519 签名复核测试。"""

from __future__ import annotations

import pytest

from autoeval.resources.deployment_execution import (
    DeploymentStepError,
    verify_release_entry_artifacts,
)
from autoeval.resources.release_signature import (
    ed25519_public_key,
    ed25519_sign,
    manifest_digest,
)

SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
PUBLIC_KEY = ed25519_public_key(SEED).hex()


def _artifacts():
    manifest = {
        "tool": "ais_bench",
        "scenario": "harbor_agent",
        "runtime_version": "v3.1-test",
        "arch": "x86_64",
        "os": "linux",
        "image_id": "autoeval/ais_bench-harbor_agent@sha256:" + "a" * 64,
        "objects": [
            {"name": "image.docker.tar.zst", "size": 10, "sha256": "b" * 64}
        ],
    }
    digest = manifest_digest(manifest)
    entry = {
        **{key: manifest[key] for key in ("tool", "scenario", "runtime_version", "arch", "os", "image_id")},
        "manifest_sha256": digest,
        "objects": manifest["objects"],
    }
    from autoeval.resources.release_signature import canonical_manifest_bytes

    signature = {
        "algorithm": "ed25519",
        "manifest_sha256": digest,
        "signature": ed25519_sign(SEED, canonical_manifest_bytes(manifest)).hex(),
    }
    return entry, manifest, signature


def test_verify_release_artifacts_accepts_signed_manifest():
    entry, manifest, signature = _artifacts()
    verify_release_entry_artifacts(entry, manifest, signature, PUBLIC_KEY)


def test_verify_release_artifacts_rejects_missing_key_and_tampering():
    entry, manifest, signature = _artifacts()
    with pytest.raises(DeploymentStepError) as excinfo:
        verify_release_entry_artifacts(entry, manifest, signature, "")
    assert excinfo.value.code == "release_signature_unverified"

    bad = dict(signature)
    bad["signature"] = "00" * 64
    with pytest.raises(DeploymentStepError) as excinfo:
        verify_release_entry_artifacts(entry, manifest, bad, PUBLIC_KEY)
    assert excinfo.value.code == "release_signature_invalid"

    tampered = dict(manifest)
    tampered["image_id"] = "autoeval/ais_bench-harbor_agent@sha256:" + "c" * 64
    with pytest.raises(DeploymentStepError) as excinfo:
        verify_release_entry_artifacts(entry, tampered, signature, PUBLIC_KEY)
    assert excinfo.value.code == "release_manifest_mismatch"


def test_verify_release_artifacts_rejects_index_field_drift():
    entry, manifest, signature = _artifacts()
    drifted = {**entry, "image_id": "autoeval/ais_bench-harbor_agent@sha256:" + "d" * 64}
    with pytest.raises(DeploymentStepError) as excinfo:
        verify_release_entry_artifacts(drifted, manifest, signature, PUBLIC_KEY)
    assert excinfo.value.code == "release_manifest_mismatch"
    assert excinfo.value.details["field"] == "image_id"


def test_verify_release_artifacts_validates_optional_image_content_id():
    entry, manifest, _signature = _artifacts()
    content_id = "sha256:" + "e" * 64
    manifest_content = {**manifest, "image_content_id": content_id}
    entry_content = {**entry, "image_content_id": content_id}
    from autoeval.resources.release_signature import canonical_manifest_bytes

    digest = manifest_digest(manifest_content)
    signature_content = {
        "algorithm": "ed25519",
        "manifest_sha256": digest,
        "signature": ed25519_sign(SEED, canonical_manifest_bytes(manifest_content)).hex(),
    }
    entry_content["manifest_sha256"] = digest
    verify_release_entry_artifacts(entry_content, manifest_content, signature_content, PUBLIC_KEY)

    drifted = {**entry_content, "image_content_id": "sha256:" + "f" * 64}
    with pytest.raises(DeploymentStepError) as excinfo:
        verify_release_entry_artifacts(drifted, manifest_content, signature_content, PUBLIC_KEY)
    assert excinfo.value.code == "release_manifest_mismatch"
    assert excinfo.value.details["field"] == "image_content_id"

    invalid = {**manifest_content, "image_content_id": "not-a-digest"}
    with pytest.raises(DeploymentStepError):
        verify_release_entry_artifacts(
            {**entry_content, "image_content_id": "not-a-digest"},
            invalid,
            signature_content,
            PUBLIC_KEY,
        )