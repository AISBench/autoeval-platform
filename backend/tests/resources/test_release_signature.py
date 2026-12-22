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
    assert "AE_RELEASE_PUBLIC_KEY" in str(excinfo.value)
    assert excinfo.value.details["env"] == "AE_RELEASE_PUBLIC_KEY"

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


def test_settings_reads_trusted_release_public_key_from_env(monkeypatch):
    from autoeval.infrastructure.config import Settings

    monkeypatch.setenv("AE_RELEASE_PUBLIC_KEY", PUBLIC_KEY)
    assert Settings().release_public_key == PUBLIC_KEY