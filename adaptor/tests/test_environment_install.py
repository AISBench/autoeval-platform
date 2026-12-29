"""宿主机安装：镜像导入、身份复核与辅助资产落盘校验测试。"""

from __future__ import annotations

import hashlib
import subprocess

import pytest
from autoeval_adaptor.environment import ContractError, ErrorCode
from autoeval_adaptor.environment.image_identity import (
    image_content_id,
    image_identity_matches,
    loaded_image_reference,
)
from autoeval_adaptor.environment.install import (
    HostAssetInstall,
    check_install,
    image_digest,
    import_image,
)

HEX_A = "a" * 64
IMAGE_ID = f"autoeval/ais_bench-harbor_agent:v3.1-x86_64@sha256:{HEX_A}"
DIGEST = f"sha256:{HEX_A}"


class FakeRunner:
    """记录调用；``docker load`` 与 ``docker image inspect`` 可按用例伪造结果。"""

    def __init__(self, image_id: str | None = DIGEST, load_code: int = 0, load_stderr: bytes = b""):
        self.calls: list[list[str]] = []
        self.image_id = image_id
        self.load_code = load_code
        self.load_stderr = load_stderr

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if list(argv[:2]) == ["docker", "load"]:
            return subprocess.CompletedProcess(argv, self.load_code, b"", self.load_stderr)
        if list(argv[:3]) == ["docker", "image", "inspect"]:
            if self.image_id is None:
                return subprocess.CompletedProcess(argv, 1, b"", b"no such image")
            return subprocess.CompletedProcess(argv, 0, (self.image_id + "\n").encode(), b"")
        raise AssertionError(f"未预期的命令: {argv}")


def _archive(tmp_path, data: bytes = b"image-bytes"):
    path = tmp_path / "image.docker.tar.zst"
    path.write_bytes(data)
    return path


def test_image_content_id_is_backend_independent():
    common = {
        "Architecture": "amd64",
        "Os": "linux",
        "Created": "2026-01-01T00:00:00Z",
        "Config": {"Env": ["A=1"]},
        "RootFS": {"Layers": ["sha256:" + "c" * 64]},
    }
    containerd = {**common, "Id": "sha256:" + "a" * 64}
    classic = {**common, "Id": "sha256:" + "b" * 64}
    with_defaults = {
        **common,
        "Id": classic["Id"],
        "Config": {
            **common["Config"],
            "Hostname": "",
            "AttachStdin": False,
            "ExposedPorts": None,
            "Labels": {},
            "OnBuild": [],
        },
    }
    assert image_content_id(containerd) == image_content_id(classic)
    assert image_content_id(with_defaults) == image_content_id(containerd)
    assert image_identity_matches(containerd, image_content_id(classic))
    assert image_identity_matches(classic, image_content_id(containerd))
    assert not image_identity_matches(classic, "sha256:" + "d" * 64)


def test_loaded_image_reference_parses_docker_load_output():
    assert loaded_image_reference(b"Loaded image: repo:tag\n") == "repo:tag"
    assert (
        loaded_image_reference(b"progress\nLoaded image ID: sha256:" + b"a" * 64 + b"\n")
        == "sha256:" + "a" * 64
    )
    assert loaded_image_reference(b"") is None


def test_image_digest_accepts_reference_and_rejects_tag_only():
    assert image_digest(IMAGE_ID) == DIGEST
    assert image_digest(DIGEST) == DIGEST
    with pytest.raises(ContractError) as excinfo:
        image_digest("autoeval/ais_bench-harbor_agent:v3.1-x86_64")
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST


def test_import_image_loads_and_verifies_identity(tmp_path):
    archive = _archive(tmp_path)
    runner = FakeRunner()
    record = import_image(archive, IMAGE_ID, manifest_sha256=HEX_A, runner=runner)

    assert record["image_digest"] == DIGEST
    assert record["archive_sha256"] == hashlib.sha256(b"image-bytes").hexdigest()
    assert record["loaded"] is True
    assert runner.calls[0] == ["docker", "load", "-i", str(archive)]
    assert runner.calls[1][:3] == ["docker", "image", "inspect"]


def test_import_image_rejects_missing_archive_and_load_failure(tmp_path):
    with pytest.raises(ContractError) as excinfo:
        import_image(tmp_path / "missing.tar.zst", IMAGE_ID, runner=FakeRunner())
    assert excinfo.value.code is ErrorCode.RUNTIME_MISSING

    archive = _archive(tmp_path)
    with pytest.raises(ContractError) as excinfo:
        import_image(
            archive,
            IMAGE_ID,
            runner=FakeRunner(load_code=1, load_stderr=b"invalid tar"),
        )
    assert excinfo.value.code is ErrorCode.RUNTIME_MISSING
    assert "invalid tar" in excinfo.value.details["stderr"]


def test_import_image_rejects_identity_drift(tmp_path):
    archive = _archive(tmp_path)
    with pytest.raises(ContractError) as excinfo:
        import_image(archive, IMAGE_ID, runner=FakeRunner(image_id="sha256:" + "b" * 64))
    assert excinfo.value.code is ErrorCode.RELEASE_REJECTED
    assert excinfo.value.details["expected"] == DIGEST


def test_check_install_requires_present_image():
    with pytest.raises(ContractError) as excinfo:
        check_install(IMAGE_ID, runner=FakeRunner(image_id=None))
    assert excinfo.value.code is ErrorCode.RUNTIME_MISSING

    with pytest.raises(ContractError) as excinfo:
        check_install(IMAGE_ID, runner=FakeRunner(image_id="sha256:" + "b" * 64))
    assert excinfo.value.code is ErrorCode.RELEASE_REJECTED


def test_check_install_without_host_assets(tmp_path):
    record = check_install(IMAGE_ID, runner=FakeRunner(), extractor=None)
    assert record["present"] is True
    assert record["host_assets"] is None


def test_check_install_extracts_host_assets(tmp_path):
    archive = tmp_path / "host-assets.tar.zst"
    archive.write_bytes(b"host-bytes")
    target = tmp_path / "agent-deps"
    calls: list[tuple] = []

    def extractor(source, destination):
        calls.append((source, destination))
        destination.mkdir(parents=True)
        (destination / "mini-swe-agent").write_text("deps")

    record = check_install(
        IMAGE_ID,
        host_assets=HostAssetInstall(
            archive=str(archive),
            target_dir=str(target),
            sha256=hashlib.sha256(b"host-bytes").hexdigest(),
            asset_key="mini-swe-agent",
            asset_version="debian-12-x86_64",
        ),
        runner=FakeRunner(),
        extractor=extractor,
    )

    host_assets = record["host_assets"]
    assert len(calls) == 1
    assert calls[0][0] == archive
    assert calls[0][1].name.startswith(".agent-deps.staging-")
    assert host_assets["path"] == str(target)
    assert host_assets["asset_key"] == "mini-swe-agent"
    assert host_assets["unpacked"] is True
    assert len(host_assets["tree_sha256"]) == 64
    assert (target / "mini-swe-agent").read_text() == "deps"


def test_check_install_inspect_does_not_unpack(tmp_path):
    archive = tmp_path / "host-assets.tar.zst"
    archive.write_bytes(b"host-bytes")
    target = tmp_path / "agent-deps"
    target.mkdir()
    (target / "mini-swe-agent").write_text("deps")
    record = check_install(
        IMAGE_ID,
        host_assets=HostAssetInstall(
            archive=str(archive),
            target_dir=str(target),
            sha256=hashlib.sha256(b"host-bytes").hexdigest(),
            asset_key="mini-swe-agent",
            asset_version="debian-12-x86_64",
        ),
        runner=FakeRunner(),
        extractor=None,
    )
    assert record["host_assets"]["unpacked"] is False
    assert record["host_assets"]["path"] == str(target)


def test_check_install_inspect_blocks_missing_target(tmp_path):
    archive = tmp_path / "host-assets.tar.zst"
    archive.write_bytes(b"host-bytes")
    with pytest.raises(ContractError) as excinfo:
        check_install(
            IMAGE_ID,
            host_assets=HostAssetInstall(
                archive=str(archive),
                target_dir=str(tmp_path / "agent-deps"),
                sha256=hashlib.sha256(b"host-bytes").hexdigest(),
                asset_key="mini-swe-agent",
                asset_version="debian-12-x86_64",
            ),
            runner=FakeRunner(),
            extractor=None,
        )
    assert excinfo.value.code is ErrorCode.ASSET_MISSING


def test_check_install_rejects_host_asset_digest_drift(tmp_path):
    archive = tmp_path / "host-assets.tar.zst"
    archive.write_bytes(b"host-bytes")
    with pytest.raises(ContractError) as excinfo:
        check_install(
            IMAGE_ID,
            host_assets=HostAssetInstall(
                archive=str(archive),
                target_dir=str(tmp_path / "agent-deps"),
                sha256=HEX_A,
                asset_key="mini-swe-agent",
                asset_version="debian-12-x86_64",
            ),
            runner=FakeRunner(),
            extractor=lambda source, destination: None,
        )
    assert excinfo.value.code is ErrorCode.ASSET_MISSING
    assert excinfo.value.details["expected"] == HEX_A
    assert excinfo.value.details["actual"] == hashlib.sha256(b"host-bytes").hexdigest()


def test_check_install_rejects_missing_host_asset_archive(tmp_path):
    with pytest.raises(ContractError) as excinfo:
        check_install(
            IMAGE_ID,
            host_assets=HostAssetInstall(
                archive=str(tmp_path / "missing.tar.zst"),
                target_dir=str(tmp_path / "agent-deps"),
                sha256=HEX_A,
                asset_key="mini-swe-agent",
                asset_version="debian-12-x86_64",
            ),
            runner=FakeRunner(),
            extractor=lambda source, destination: None,
        )
    assert excinfo.value.code is ErrorCode.ASSET_MISSING


def test_host_asset_rejects_relative_or_escaping_target(tmp_path):
    archive = tmp_path / "host-assets.tar.zst"
    archive.write_bytes(b"host-bytes")
    digest = hashlib.sha256(b"host-bytes").hexdigest()
    with pytest.raises(ContractError) as excinfo:
        HostAssetInstall(
            archive=str(archive),
            target_dir="relative/agent-deps",
            sha256=digest,
            asset_key="mini-swe-agent",
            asset_version="debian-12-x86_64",
        ).validate()
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST

    with pytest.raises(ContractError) as excinfo:
        HostAssetInstall(
            archive=str(archive),
            target_dir=str(tmp_path / "agent-deps"),
            sha256=digest,
            asset_key="mini-swe-agent",
            asset_version="debian-12-x86_64",
            allowed_root=str(tmp_path / "allowed"),
        ).validate()
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST
    assert "allowed_root" in excinfo.value.details


def test_failed_extraction_keeps_existing_host_asset(tmp_path):
    archive = tmp_path / "host-assets.tar.zst"
    archive.write_bytes(b"host-bytes")
    target = tmp_path / "agent-deps"
    target.mkdir()
    (target / "existing").write_text("keep")

    def failing_extractor(source, destination):
        destination.mkdir(parents=True)
        (destination / "partial").write_text("partial")
        raise ContractError(ErrorCode.ASSET_MISSING, "boom")

    with pytest.raises(ContractError):
        check_install(
            IMAGE_ID,
            host_assets=HostAssetInstall(
                archive=str(archive),
                target_dir=str(target),
                sha256=hashlib.sha256(b"host-bytes").hexdigest(),
                asset_key="mini-swe-agent",
                asset_version="debian-12-x86_64",
            ),
            runner=FakeRunner(),
            extractor=failing_extractor,
        )
    assert (target / "existing").read_text() == "keep"
    assert not (target / "partial").exists()


def test_safe_extract_rejects_unsafe_members():
    import tarfile

    from autoeval_adaptor.environment.install import _validate_member

    def member(name, mode=0o644, link="", kind=tarfile.REGTYPE):
        info = tarfile.TarInfo(name)
        info.mode = mode
        info.linkname = link
        info.type = kind
        return info

    _validate_member(member("ok/file.txt"))
    for bad in (
        member("/etc/passwd"),
        member("../escape"),
        member("dir/../../escape"),
        member("setuid", mode=0o4755),
        member("link", link="/etc/passwd", kind=tarfile.SYMTYPE),
        member("link", link="../escape", kind=tarfile.SYMTYPE),
        member("dev", kind=tarfile.CHRTYPE),
    ):
        with pytest.raises(ContractError) as excinfo:
            _validate_member(bad)
        assert excinfo.value.code is ErrorCode.ASSET_MISSING
