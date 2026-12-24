"""发布归档、签名清单、对象核验与索引登记门禁测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autoeval_adaptor.environment import ContractError, ErrorCode
from autoeval_adaptor.environment.release import (
    HOST_ASSETS_OBJECT,
    MANIFEST_NAME,
    SIGNATURE_NAME,
    SMOKE_REPORT_NAME,
    HostAsset,
    PackageObject,
    build_manifest,
    file_sha256,
    manifest_sha256,
    publish_release,
    release_entry,
    update_index,
    verify_release,
    write_manifest_json,
)
from autoeval_adaptor.environment.signature import (
    ed25519_public_key,
    sign_manifest,
    signature_verifier,
)

SIGNING_SEED_HEX = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
PUBLIC_KEY_HEX = ed25519_public_key(bytes.fromhex(SIGNING_SEED_HEX)).hex()
VERIFIER = signature_verifier(PUBLIC_KEY_HEX)


def _write_signature(release_dir: Path, manifest: dict) -> str:
    digest = manifest_sha256(manifest)
    (release_dir / SIGNATURE_NAME).write_text(
        json.dumps(
            {
                "algorithm": "ed25519",
                "manifest_sha256": digest,
                "signature": sign_manifest(manifest, SIGNING_SEED_HEX),
            }
        ),
        encoding="utf-8",
    )
    return digest

HEX_A = "a" * 64
HEX_B = "b" * 64
BASE_DIGEST = "sha256:" + HEX_B
BASE_IMAGE = "ghcr.io/aisbench/agent-runtime:v3.1-20261013-master-ubuntu24.04-py312-x86_64"
PAYLOAD_NAMES = ("image.docker.tar.zst", SMOKE_REPORT_NAME, "smoke-logs.tar.zst")
HARBOR_HOST_ASSET = HostAsset(
    asset_key="mini-swe-agent",
    asset_version="debian-12-x86_64",
    target_dir="/home/yanhe/agent-deps/mini-swe-agent",
)


def _image_id(scenario: str = "llm_accuracy", tag_hex: str = HEX_A) -> str:
    return f"autoeval/ais_bench-{scenario}@sha256:{tag_hex}"


def _make_release(
    tmp_path: Path,
    *,
    scenario: str = "llm_accuracy",
    arch: str = "x86_64",
    smoke_ok: bool = True,
    smoke_image: str | None = None,
    smoke_arch: str | None = None,
    manifest_objects: tuple[str, ...] = PAYLOAD_NAMES,
    payloads: dict[str, bytes] | None = None,
    delete_files: tuple[str, ...] = (),
    corrupt: dict[str, bytes] | None = None,
    signature_digest: str | None = None,
    build_commit: str = "1c077f8d757711a7f7ad533eb1485979f49f840b",
    host_assets: HostAsset | dict | None | bool = True,
) -> tuple[Path, str]:
    release_dir = tmp_path / "release"
    release_dir.mkdir(parents=True)
    blobs = payloads or {
        "image.docker.tar.zst": b"image-bytes",
        "smoke-logs.tar.zst": b"logs-bytes",
    }
    image_id = _image_id(scenario)
    report = {
        "ok": smoke_ok,
        "scenario": scenario,
        "arch": smoke_arch or arch,
        "image_id": smoke_image or image_id,
        "checks": [
            {"name": "text_sample", "status": "pass"},
            {"name": "multimodal_sample", "status": "pass"},
        ],
    }
    blobs = dict(blobs)
    blobs[SMOKE_REPORT_NAME] = json.dumps(report).encode("utf-8")
    # ``host_assets=True`` 时按场景推断：harbor_agent 必须声明，精度场景默认不声明
    if host_assets is True:
        host_assets = HARBOR_HOST_ASSET if scenario == "harbor_agent" else None
    declared_host_assets = host_assets if host_assets is not True else None
    if declared_host_assets:
        blobs[HOST_ASSETS_OBJECT] = b"host-asset-bytes"
        manifest_objects = (*manifest_objects, HOST_ASSETS_OBJECT)
    for name, data in blobs.items():
        (release_dir / name).write_bytes(data)

    objects = [
        PackageObject(name, (release_dir / name).stat().st_size, file_sha256(release_dir / name))
        for name in manifest_objects
    ]
    manifest = build_manifest(
        tool="ais_bench",
        scenario=scenario,
        runtime_version="v3.1-20261013-master",
        arch=arch,
        image_id=image_id,
        base_image=BASE_IMAGE,
        base_digest=BASE_DIGEST,
        build_commit=build_commit,
        objects=objects,
        host_assets=declared_host_assets,
    )
    write_manifest_json(manifest, release_dir / MANIFEST_NAME)
    digest = manifest_sha256(manifest)
    (release_dir / SIGNATURE_NAME).write_text(
        json.dumps(
            {
                "algorithm": "ed25519",
                "manifest_sha256": signature_digest or digest,
                "signature": sign_manifest(manifest, SIGNING_SEED_HEX),
            }
        ),
        encoding="utf-8",
    )
    for name in delete_files:
        (release_dir / name).unlink()
    for name, data in (corrupt or {}).items():
        (release_dir / name).write_bytes(data)
    return release_dir, digest


def test_verify_release_success_reports_identity(tmp_path):
    release_dir, digest = _make_release(tmp_path)
    verification = verify_release(release_dir, expected_manifest_sha256=digest, signature_verifier=VERIFIER)
    assert verification["manifest_sha256"] == digest
    assert verification["identity"]["arch"] == "x86_64"
    assert verification["identity"]["image_id"] == _image_id()
    assert verification["release_prefix"] == (
        "obs://aisbench/images/autoeval_benchmark_runtimes/"
        "ais_bench/llm_accuracy/v3.1-20261013-master/x86_64/"
    )
    assert verification["smoke"]["ok"] is True
    assert verification["package_bytes"] > 0


def test_verify_rejects_missing_report_file(tmp_path):
    release_dir, _ = _make_release(tmp_path, delete_files=(SMOKE_REPORT_NAME,))
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.code is ErrorCode.RELEASE_REJECTED
    assert excinfo.value.details["stage"] == "objects"


def test_verify_rejects_manifest_without_required_object(tmp_path):
    release_dir, _ = _make_release(tmp_path)
    manifest = json.loads((release_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["objects"] = [
        item for item in manifest["objects"] if item["name"] != SMOKE_REPORT_NAME
    ]
    write_manifest_json(manifest, release_dir / MANIFEST_NAME)
    _write_signature(release_dir, manifest)

    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "manifest"
    assert SMOKE_REPORT_NAME in excinfo.value.details["missing"]


def test_verify_rejects_failed_smoke(tmp_path):
    release_dir, _ = _make_release(tmp_path, smoke_ok=False)
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "smoke"


def test_verify_rejects_smoke_identity_mismatch(tmp_path):
    release_dir, _ = _make_release(tmp_path, smoke_image=_image_id(tag_hex=HEX_B))
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "smoke"
    assert "镜像" in excinfo.value.message

    release_dir2, _ = _make_release(tmp_path / "arch", smoke_arch="aarch64")
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir2, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "smoke"
    assert "架构" in excinfo.value.message


def test_verify_rejects_object_digest_drift(tmp_path):
    release_dir, _ = _make_release(tmp_path, corrupt={"image.docker.tar.zst": b"tampered"})
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "objects"
    assert excinfo.value.details["object"] == "image.docker.tar.zst"


def test_verify_rejects_expected_digest_mismatch(tmp_path):
    release_dir, _ = _make_release(tmp_path)
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, expected_manifest_sha256=HEX_A, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "manifest_digest"


def test_verify_rejects_signature_mismatch(tmp_path):
    release_dir, _ = _make_release(tmp_path, signature_digest=HEX_A)
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "signature"


def test_verify_requires_trusted_public_key_and_rejects_bad_signature(tmp_path):
    release_dir, digest = _make_release(tmp_path)
    assert verify_release(release_dir, signature_verifier=VERIFIER)["manifest_sha256"] == digest

    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir)
    assert excinfo.value.details["stage"] == "signature"
    assert "公钥" in excinfo.value.message

    with pytest.raises(ContractError) as excinfo:
        verify_release(
            release_dir,
            signature_verifier=lambda manifest, signature: False,
        )
    assert excinfo.value.details["stage"] == "signature"

    with pytest.raises(ContractError) as excinfo:
        verify_release(
            release_dir,
            signature_verifier=signature_verifier("00" * 32),
        )
    assert excinfo.value.details["stage"] == "signature"


def test_build_manifest_rejects_unexpected_object_and_arch(tmp_path):
    with pytest.raises(ContractError) as excinfo:
        build_manifest(
            tool="ais_bench",
            scenario="llm_accuracy",
            runtime_version="v3.1",
            arch="x86_64",
            image_id=_image_id(),
            base_image=BASE_IMAGE,
            base_digest=BASE_DIGEST,
            build_commit="abc",
            objects=[
                PackageObject(name, 1, HEX_A)
                for name in (*PAYLOAD_NAMES, "extra.bin")
            ],
        )
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST

    with pytest.raises(ContractError) as excinfo:
        build_manifest(
            tool="ais_bench",
            scenario="unknown",
            runtime_version="v3.1",
            arch="x86_64",
            image_id=_image_id(),
            base_image=BASE_IMAGE,
            base_digest=BASE_DIGEST,
            build_commit="abc",
            objects=[PackageObject(name, 1, HEX_A) for name in PAYLOAD_NAMES],
        )
    assert excinfo.value.code is ErrorCode.SCENARIO_UNKNOWN


def test_publish_registers_and_is_idempotent(tmp_path):
    release_dir, digest = _make_release(tmp_path)
    index_path = tmp_path / "index.json"
    first = publish_release(release_dir, index_path, signature_verifier=VERIFIER)
    assert first["published"] is True
    assert first["release_count"] == 1
    assert first["entry"]["manifest_sha256"] == digest

    second = publish_release(release_dir, index_path, signature_verifier=VERIFIER)
    assert second["published"] is False
    assert second["release_count"] == 1


def test_publish_rejects_version_overwrite_and_keeps_index(tmp_path):
    release_dir, _ = _make_release(tmp_path / "first")
    index_path = tmp_path / "index.json"
    publish_release(release_dir, index_path, signature_verifier=VERIFIER)
    before = index_path.read_text(encoding="utf-8")

    changed, _ = _make_release(tmp_path / "second", build_commit="deadbeef")
    with pytest.raises(ContractError) as excinfo:
        publish_release(changed, index_path, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "index"
    assert index_path.read_text(encoding="utf-8") == before


def test_publish_keeps_other_scenarios_and_architectures(tmp_path):
    index_path = tmp_path / "index.json"
    accuracy, _ = _make_release(tmp_path / "accuracy")
    harbor, _ = _make_release(tmp_path / "harbor", scenario="harbor_agent", arch="aarch64")
    publish_release(accuracy, index_path, signature_verifier=VERIFIER)
    result = publish_release(harbor, index_path, signature_verifier=VERIFIER)
    assert result["release_count"] == 2

    entries = json.loads(index_path.read_text(encoding="utf-8"))["releases"]
    assert {(item["scenario"], item["arch"]) for item in entries} == {
        ("llm_accuracy", "x86_64"),
        ("harbor_agent", "aarch64"),
    }


def test_update_index_rejects_conflicting_digest():
    index = {
        "schema_version": 1,
        "releases": [
            {
                "tool": "ais_bench",
                "scenario": "llm_accuracy",
                "runtime_version": "v1",
                "arch": "x86_64",
                "manifest_sha256": HEX_A,
            }
        ],
    }
    with pytest.raises(ContractError) as excinfo:
        update_index(
            index,
            {
                "tool": "ais_bench",
                "scenario": "llm_accuracy",
                "runtime_version": "v1",
                "arch": "x86_64",
                "manifest_sha256": HEX_B,
            },
        )
    assert excinfo.value.code is ErrorCode.RELEASE_REJECTED


def test_publish_failure_does_not_create_index(tmp_path):
    release_dir, _ = _make_release(tmp_path, smoke_ok=False)
    index_path = tmp_path / "index.json"
    with pytest.raises(ContractError):
        publish_release(release_dir, index_path, signature_verifier=VERIFIER)
    assert not index_path.exists()


def test_build_manifest_allows_harbor_without_host_assets(tmp_path):
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    for name in PAYLOAD_NAMES:
        (release_dir / name).write_bytes(b"payload")
    objects = [
        PackageObject(name, (release_dir / name).stat().st_size, file_sha256(release_dir / name))
        for name in PAYLOAD_NAMES
    ]
    # 可选依赖未声明时仍可发布；声明时对象必须存在
    manifest = build_manifest(
        tool="ais_bench",
        scenario="harbor_agent",
        runtime_version="v3.1",
        arch="x86_64",
        image_id=_image_id("harbor_agent"),
        base_image=BASE_IMAGE,
        base_digest=BASE_DIGEST,
        build_commit="abc",
        objects=objects,
    )
    assert "host_assets" not in manifest

    with pytest.raises(ContractError) as excinfo:
        build_manifest(
            tool="ais_bench",
            scenario="harbor_agent",
            runtime_version="v3.1",
            arch="x86_64",
            image_id=_image_id("harbor_agent"),
            base_image=BASE_IMAGE,
            base_digest=BASE_DIGEST,
            build_commit="abc",
            objects=objects,
            host_assets=HostAsset("mini-swe-agent", "debian-12-x86_64", "/opt/agent-deps"),
        )
    assert HOST_ASSETS_OBJECT in excinfo.value.message


def test_verify_reports_declared_host_assets_and_indexes_them(tmp_path):
    release_dir, _ = _make_release(tmp_path, scenario="harbor_agent")
    verification = verify_release(release_dir, signature_verifier=VERIFIER)
    host_assets = verification["host_assets"]
    assert host_assets["asset_key"] == "mini-swe-agent"
    assert host_assets["target_dir"] == "/home/yanhe/agent-deps/mini-swe-agent"
    assert host_assets["sha256"] == file_sha256(release_dir / HOST_ASSETS_OBJECT)
    assert host_assets["acquisition"] == "harbor agent-deps build"

    entry = release_entry(verification)
    assert entry["host_assets"]["asset_version"] == "debian-12-x86_64"
    index_path = tmp_path / "index.json"
    publish_release(release_dir, index_path, signature_verifier=VERIFIER)
    published = json.loads(index_path.read_text(encoding="utf-8"))["releases"][0]
    assert published["host_assets"]["sha256"] == host_assets["sha256"]


def test_verify_allows_harbor_release_without_host_assets(tmp_path):
    release_dir, _ = _make_release(tmp_path, scenario="harbor_agent", host_assets=None)
    verification = verify_release(release_dir, signature_verifier=VERIFIER)
    assert verification["host_assets"] is None
    assert "host_assets" not in release_entry(verification)
    assert release_entry(verification)["datasets"] == ["deepswe", "automation_bench"]


def test_verify_rejects_host_assets_digest_drift(tmp_path):
    release_dir, _ = _make_release(tmp_path, scenario="harbor_agent")
    manifest = json.loads((release_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["host_assets"]["sha256"] = HEX_A
    write_manifest_json(manifest, release_dir / MANIFEST_NAME)
    _write_signature(release_dir, manifest)

    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "host_assets"
    assert excinfo.value.details["declared"]["sha256"] == HEX_A


def test_verify_rejects_host_assets_archive_missing(tmp_path):
    release_dir, _ = _make_release(tmp_path, scenario="harbor_agent")
    (release_dir / HOST_ASSETS_OBJECT).unlink()
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "objects"


def test_precision_release_has_no_host_assets(tmp_path):
    release_dir, _ = _make_release(tmp_path)
    verification = verify_release(release_dir, signature_verifier=VERIFIER)
    assert verification["host_assets"] is None
    assert "host_assets" not in release_entry(verification)


def test_update_index_preserves_assets_and_republish_is_unchanged(tmp_path):
    release_dir, _ = _make_release(tmp_path)
    index_path = tmp_path / "index.json"
    assets = [{"tool": "ais_bench", "scenario": "harbor_agent", "dataset_key": "deepswe"}]
    index_path.write_text(
        json.dumps({"schema_version": 1, "releases": [], "assets": assets}),
        encoding="utf-8",
    )
    first = publish_release(release_dir, index_path, signature_verifier=VERIFIER)
    assert first["published"] is True
    before = index_path.read_text(encoding="utf-8")
    stored = json.loads(before)
    assert stored["assets"] == assets
    assert len(stored["releases"]) == 1

    second = publish_release(release_dir, index_path, signature_verifier=VERIFIER)
    assert second["published"] is False
    assert index_path.read_text(encoding="utf-8") == before
    assert json.loads(index_path.read_text(encoding="utf-8"))["assets"] == assets


def test_publish_without_public_key_keeps_index_untouched(tmp_path):
    release_dir, _ = _make_release(tmp_path)
    index_path = tmp_path / "index.json"
    with pytest.raises(ContractError) as excinfo:
        publish_release(release_dir, index_path)
    assert excinfo.value.details["stage"] == "signature"
    assert not index_path.exists()


def test_verify_rejects_runtime_version_path_traversal(tmp_path):
    release_dir, _ = _make_release(tmp_path)
    manifest = json.loads((release_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["runtime_version"] = "../../evil"
    write_manifest_json(manifest, release_dir / MANIFEST_NAME)
    _write_signature(release_dir, manifest)
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "manifest"


def test_verify_rejects_unregistered_scenario(tmp_path):
    release_dir, _ = _make_release(tmp_path)
    manifest = json.loads((release_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["scenario"] = "unknown"
    write_manifest_json(manifest, release_dir / MANIFEST_NAME)
    _write_signature(release_dir, manifest)
    with pytest.raises(ContractError) as excinfo:
        verify_release(release_dir, signature_verifier=VERIFIER)
    assert excinfo.value.details["stage"] == "manifest"


def test_concurrent_publish_keeps_both_releases(tmp_path):
    import threading

    first_dir, _ = _make_release(tmp_path / "one")
    second_dir, _ = _make_release(tmp_path / "two", scenario="harbor_agent", arch="aarch64")
    index_path = tmp_path / "index.json"
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def worker(release_dir):
        try:
            barrier.wait(timeout=5)
            publish_release(release_dir, index_path, signature_verifier=VERIFIER)
        except Exception as exc:  # pragma: no cover - 失败时输出断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(item,)) for item in (first_dir, second_dir)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert errors == []
    stored = json.loads(index_path.read_text(encoding="utf-8"))
    assert {(item["scenario"], item["arch"]) for item in stored["releases"]} == {
        ("llm_accuracy", "x86_64"),
        ("harbor_agent", "aarch64"),
    }


def test_build_manifest_records_optional_image_content_id():
    content_id = "sha256:" + HEX_A
    manifest = build_manifest(
        tool="ais_bench",
        scenario="llm_accuracy",
        runtime_version="v3.1-20261013-master",
        arch="x86_64",
        image_id=_image_id(),
        base_image=BASE_IMAGE,
        base_digest=BASE_DIGEST,
        build_commit="1c077f8d757711a7f7ad533eb1485979f49f840b",
        objects=[
            PackageObject(name, 1, HEX_B) for name in PAYLOAD_NAMES
        ],
        image_content_id=content_id,
    )
    assert manifest["image_content_id"] == content_id
    with pytest.raises(ContractError):
        build_manifest(
            tool="ais_bench",
            scenario="llm_accuracy",
            runtime_version="v3.1-20261013-master",
            arch="x86_64",
            image_id=_image_id(),
            base_image=BASE_IMAGE,
            base_digest=BASE_DIGEST,
            build_commit="1c077f8d757711a7f7ad533eb1485979f49f840b",
            objects=[PackageObject(name, 1, HEX_B) for name in PAYLOAD_NAMES],
            image_content_id="invalid",
        )


def test_ed25519_rfc8032_vector():
    from autoeval_adaptor.environment.signature import ed25519_sign, ed25519_verify

    seed = bytes.fromhex(SIGNING_SEED_HEX)
    signature = ed25519_sign(seed, b"")
    assert ed25519_verify(bytes.fromhex(PUBLIC_KEY_HEX), b"", signature)
    assert not ed25519_verify(bytes.fromhex(PUBLIC_KEY_HEX), b"tampered", signature)
