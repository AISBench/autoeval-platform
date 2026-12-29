"""部署执行链路：下载、传输、导入与辅助资产落盘的端口级测试。"""

from __future__ import annotations

import hashlib
import json

import pytest

from autoeval.resources.deployment_execution import (
    ComponentSpec,
    DeploymentStepError,
    FetchResult,
    S3ReleaseSource,
    artifact_lock,
    execute_component,
    execute_dataset_component,
    execute_host_asset_component,
    execute_runtime_component,
    ordered_components,
    release_key_prefix,
)
from autoeval.resources.deployment_execution import (
    test_download_connectivity as probe_download_connectivity,
)
from autoeval.resources.runtime_deployments import (
    load_release_index,
    release_store,
)

HEX_A = "a" * 64
HEX_B = "b" * 64
IMAGE_ID = f"autoeval/ais_bench-harbor_agent:v3.1-x86_64@sha256:{HEX_A}"
IMAGE_DIGEST = f"sha256:{HEX_A}"
ENTRY = {
    "tool": "ais_bench",
    "scenario": "harbor_agent",
    "runtime_version": "v3.1-20261119-master",
    "arch": "x86_64",
    "image_id": IMAGE_ID,
    "manifest_sha256": HEX_B,
    "objects": [
        {"name": "image.docker.tar.zst", "size": 16, "sha256": HEX_A},
        {"name": "host-assets.tar.zst", "size": 8, "sha256": "c" * 64},
    ],
    "host_assets": {
        "asset_key": "mini-swe-agent",
        "asset_version": "debian-12-x86_64",
        "target_dir": "/home/yanhe/agent-deps/mini-swe-agent",
        "object": "host-assets.tar.zst",
        "size": 8,
        "sha256": "c" * 64,
    },
}


class FakeSource:
    def __init__(self, data: bytes = b"image-bytes-1234", *, cache_hit: bool = False):
        self.data = data
        self.sha256 = hashlib.sha256(data).hexdigest()
        self.cache_hit = cache_hit
        self.calls: list[dict] = []

    def fetch(self, *, key_prefix, object_name, sha256, size, progress=None):
        self.calls.append(
            {"key_prefix": key_prefix, "object_name": object_name, "sha256": sha256, "size": size}
        )
        path = self.path
        path.write_bytes(self.data)
        if progress is not None:
            progress(len(self.data))
        return FetchResult(
            path=path,
            sha256=self.sha256,
            size=len(self.data),
            transferred_bytes=0 if self.cache_hit else len(self.data),
            cache_hit=self.cache_hit,
        )

    @property
    def path(self):
        import tempfile
        from pathlib import Path

        return Path(tempfile.mkdtemp()) / "object.bin"


class FakeNode:
    def __init__(
        self,
        *,
        image: str | None = None,
        image_after_load: str | None = None,
        remote_sha256: str | None = HEX_A,
        available: int = 10**12,
        marker: str | None = None,
        shas: dict[str, str | None] | None = None,
        images: dict[str, str | None] | None = None,
        counts: dict[str, int | None] | None = None,
    ):
        self.staging_dir = "/home/yanhe/.autoeval/owner/deployments/d1"
        self.image = image
        self.image_after_load = image_after_load
        self.sha = remote_sha256
        self.available = available
        self.marker = marker
        self.shas = shas or {}
        self.images = images
        self.counts = counts or {}
        self.uploads: list[tuple[str, str]] = []
        self.commands: list[list[str]] = []
        self.writes: dict[str, str] = {}
        self.removed: list[str] = []
        self.counted: list[str] = []

    def image_digest(self, reference):
        if self.images is not None:
            return self.images.get(reference)
        return self.image

    def count_entries(self, path):
        self.counted.append(path)
        return self.counts.get(path)

    def upload(self, local, remote, progress=None):
        self.uploads.append((str(local), remote))
        if progress is not None:
            progress(__import__("pathlib").Path(local).stat().st_size)

    def run(self, argv, *, timeout=300):
        self.commands.append(list(argv))
        if list(argv[:2]) == ["docker", "load"] and self.image_after_load:
            self.image = self.image_after_load
        return ""

    def remote_sha256(self, path):
        return self.shas.get(path, self.sha)

    def read_text(self, path):
        return self.marker

    def write_text(self, path, text):
        self.writes[path] = text

    def available_bytes(self, path):
        return self.available

    def remove(self, path):
        self.removed.append(path)


def runtime_spec(**overrides) -> ComponentSpec:
    values = {
        "component_kind": "runtime",
        "component_key": "runtime",
        "object_name": "image.docker.tar.zst",
        "sha256": HEX_A,
        "size": 16,
        "image_id": IMAGE_ID,
        "target_dir": None,
        "asset_key": None,
        "asset_version": None,
        "force": False,
    }
    values.update(overrides)
    return ComponentSpec(**values)


def host_spec(**overrides) -> ComponentSpec:
    values = {
        "component_kind": "host_asset",
        "component_key": "mini-swe-agent",
        "object_name": "host-assets.tar.zst",
        "sha256": "c" * 64,
        "size": 8,
        "image_id": None,
        "target_dir": "/home/yanhe/agent-deps/mini-swe-agent",
        "asset_key": "mini-swe-agent",
        "asset_version": "debian-12-x86_64",
        "force": False,
    }
    values.update(overrides)
    return ComponentSpec(**values)


def test_release_key_prefix_and_proxies():
    assert release_key_prefix(ENTRY) == (
        "images/autoeval_benchmark_runtimes/ais_bench/harbor_agent/"
        "v3.1-20261119-master/x86_64"
    )


def test_runtime_component_skips_when_image_present():
    source = FakeSource()
    node = FakeNode(image=IMAGE_DIGEST)
    logs: list[tuple[str, str]] = []
    result = execute_runtime_component(
        runtime_spec(),
        source=source,
        node=node,
        key_prefix="prefix",
        log=lambda stage, message: logs.append((stage, message)),
    )
    assert result["state"] == "skipped"
    assert result["transferred_bytes"] == 0
    assert source.calls == []
    assert node.uploads == []
    assert [item[0] for item in logs] == ["checking", "verifying"]


def test_runtime_component_loads_and_verifies_identity():
    source = FakeSource()
    node = FakeNode(image=None, image_after_load=IMAGE_DIGEST)
    result = execute_runtime_component(
        runtime_spec(), source=source, node=node, key_prefix="prefix", log=lambda *_: None
    )
    assert result["state"] == "succeeded"
    assert result["transferred_bytes"] == len(source.data)
    assert result["image_digest"] == IMAGE_DIGEST
    assert result["receipt"]["image_digest"] == IMAGE_DIGEST
    assert result["receipt"]["object_sha256"] == HEX_A
    assert source.calls[0]["key_prefix"] == "prefix"
    assert node.uploads[0][1].endswith("image.docker.tar.zst")
    assert ["docker", "load", "-i", node.uploads[0][1]] in node.commands
    assert node.removed == [node.uploads[0][1]]


def test_runtime_component_force_reimports_present_image():
    source = FakeSource()
    node = FakeNode(image=IMAGE_DIGEST, image_after_load=IMAGE_DIGEST)
    result = execute_runtime_component(
        runtime_spec(force=True),
        source=source,
        node=node,
        key_prefix="prefix",
        log=lambda *_: None,
    )
    assert result["state"] == "succeeded"
    assert source.calls


def test_runtime_component_accepts_cross_backend_loaded_identity():
    class CrossBackendNode(FakeNode):
        def __init__(self):
            super().__init__(image=None)
            self.loaded = False
            self.tag = "autoeval/pier-pier_agent:test"
            self.actual = "sha256:" + "d" * 64

        def image_identity(self, reference):
            if self.loaded and reference == self.tag:
                return {
                    "Id": self.actual,
                    "Architecture": "amd64",
                    "Os": "linux",
                    "Created": "2026-01-01T00:00:00Z",
                    "Config": {"Cmd": ["/bin/sh"]},
                    "RootFS": {"Layers": ["sha256:" + "e" * 64]},
                }
            return None

        def run(self, argv, *, timeout=300):
            super().run(argv, timeout=timeout)
            if list(argv[:2]) == ["docker", "load"]:
                self.loaded = True
                return f"Loaded image: {self.tag}\n"
            return ""

    node = CrossBackendNode()
    document = {
        "Architecture": "amd64",
        "Os": "linux",
        "Created": "2026-01-01T00:00:00Z",
        "Config": {"Cmd": ["/bin/sh"]},
        "RootFS": {"Layers": ["sha256:" + "e" * 64]},
    }
    payload = {
        "architecture": document["Architecture"],
        "os": document["Os"],
        "created": document["Created"],
        "config": document["Config"],
        "layers": document["RootFS"]["Layers"],
    }
    content_digest = "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    result = execute_runtime_component(
        runtime_spec(image_id=f"{node.tag}@{content_digest}"),
        source=FakeSource(),
        node=node,
        key_prefix="p",
        log=lambda *_: None,
    )
    assert result["state"] == "succeeded"
    assert result["image_digest"] == node.actual
    assert result["receipt"]["image_digest"] == node.actual


def test_runtime_component_accepts_loaded_reference_identity_mismatch():
    class MismatchNode(FakeNode):
        def __init__(self):
            super().__init__(image=None)
            self.loaded = False
            self.tag = "autoeval/pier-pier_agent:test"

        def image_identity(self, reference):
            if self.loaded and reference == self.tag:
                return {
                    "Id": "sha256:" + "d" * 64,
                    "Architecture": "amd64",
                    "Os": "linux",
                    "Created": "2026-01-01T00:00:00Z",
                    "Config": {"Cmd": ["/bin/sh"]},
                    "RootFS": {"Layers": ["sha256:" + "f" * 64]},
                }
            return None

        def run(self, argv, *, timeout=300):
            super().run(argv, timeout=timeout)
            if list(argv[:2]) == ["docker", "load"]:
                self.loaded = True
                return f"Loaded image: {self.tag}\n"
            return ""

    spec = runtime_spec()
    result = execute_runtime_component(
        spec,
        source=FakeSource(),
        node=MismatchNode(),
        key_prefix="p",
        log=lambda *_: None,
    )
    assert result["state"] == "succeeded"
    assert result["receipt"]["image_id"] == spec.image_id
    assert result["receipt"]["image_digest"] == "sha256:" + "d" * 64
    assert result["receipt"]["identity_verified_by"] == "loaded_reference"
    assert result["receipt"]["loaded_reference"] == "autoeval/pier-pier_agent:test"


def test_runtime_component_rejects_declared_content_identity_mismatch():
    class MismatchNode(FakeNode):
        def __init__(self):
            super().__init__(image=None)
            self.loaded = False
            self.tag = "autoeval/pier-pier_agent:test"

        def image_identity(self, reference):
            if self.loaded and reference == self.tag:
                return {
                    "Id": "sha256:" + "d" * 64,
                    "Architecture": "amd64",
                    "Os": "linux",
                    "Created": "2026-01-01T00:00:00Z",
                    "Config": {"Cmd": ["/bin/sh"]},
                    "RootFS": {"Layers": ["sha256:" + "f" * 64]},
                }
            return None

        def run(self, argv, *, timeout=300):
            super().run(argv, timeout=timeout)
            if list(argv[:2]) == ["docker", "load"]:
                self.loaded = True
                return f"Loaded image: {self.tag}\n"
            return ""

    with pytest.raises(DeploymentStepError) as excinfo:
        execute_runtime_component(
            runtime_spec(image_content_id="sha256:" + "9" * 64),
            source=FakeSource(),
            node=MismatchNode(),
            key_prefix="p",
            log=lambda *_: None,
        )
    assert excinfo.value.code == "image_identity_mismatch"
    assert excinfo.value.details["expected_content_id"] == "sha256:" + "9" * 64
    assert excinfo.value.details["actual_content_id"].startswith("sha256:")


def test_runtime_component_without_image_identity_reports_digest_method():
    content_id = "sha256:" + "9" * 64
    skipped = execute_runtime_component(
        runtime_spec(image_content_id=content_id),
        source=FakeSource(),
        node=FakeNode(image=IMAGE_DIGEST),
        key_prefix="p",
        log=lambda *_: None,
    )
    assert skipped["state"] == "skipped"
    assert skipped["identity_verified_by"] == "image_identity"
    assert skipped["image_content_id"] is None
    assert skipped["receipt"]["identity_verified_by"] == "image_identity"
    assert skipped["receipt"]["image_content_id"] is None

    succeeded = execute_runtime_component(
        runtime_spec(image_content_id=content_id, force=True),
        source=FakeSource(),
        node=FakeNode(image=None, image_after_load=IMAGE_DIGEST),
        key_prefix="p",
        log=lambda *_: None,
    )
    assert succeeded["state"] == "succeeded"
    assert succeeded["identity_verified_by"] == "image_identity"
    assert succeeded["image_content_id"] is None
    assert succeeded["receipt"]["identity_verified_by"] == "image_identity"
    assert succeeded["receipt"]["image_content_id"] is None


def test_runtime_component_accepts_matching_declared_content_identity():
    node_document = {
        "Id": "sha256:" + "d" * 64,
        "Architecture": "amd64",
        "Os": "linux",
        "Created": "2026-01-01T00:00:00Z",
        "Config": {"Cmd": ["/bin/sh"]},
        "RootFS": {"Layers": ["sha256:" + "f" * 64]},
    }
    payload = {
        "architecture": node_document["Architecture"],
        "os": node_document["Os"],
        "created": node_document["Created"],
        "config": node_document["Config"],
        "layers": node_document["RootFS"]["Layers"],
    }
    content_id = "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    class ContentNode(FakeNode):
        def __init__(self):
            super().__init__(image=None)
            self.loaded = False
            self.tag = "autoeval/pier-pier_agent:test"

        def image_identity(self, reference):
            if self.loaded and reference == self.tag:
                return node_document
            return None

        def run(self, argv, *, timeout=300):
            super().run(argv, timeout=timeout)
            if list(argv[:2]) == ["docker", "load"]:
                self.loaded = True
                return f"Loaded image: {self.tag}\n"
            return ""

    result = execute_runtime_component(
        runtime_spec(image_id="autoeval/pier@sha256:" + "c" * 64, image_content_id=content_id),
        source=FakeSource(),
        node=ContentNode(),
        key_prefix="p",
        log=lambda *_: None,
    )
    assert result["state"] == "succeeded"
    assert result["identity_verified_by"] == "image_content_id"
    assert result["receipt"]["image_digest"] == node_document["Id"]
    assert result["receipt"]["image_content_id"] == content_id


def test_runtime_component_skips_by_descriptor_identity():
    class DescriptorNode(FakeNode):
        def image_identity(self, reference):
            return {
                "Id": "sha256:" + "d" * 64,
                "Descriptor": {"digest": IMAGE_DIGEST},
            }

    node = DescriptorNode(image=None)
    result = execute_runtime_component(
        runtime_spec(), source=FakeSource(), node=node, key_prefix="p", log=lambda *_: None
    )
    assert result["state"] == "skipped"
    assert result["image_digest"] == "sha256:" + "d" * 64


def test_dataset_component_matches_case_by_content_identity():
    document = {
        "Id": "sha256:" + "d" * 64,
        "Architecture": "amd64",
        "Os": "linux",
        "Created": "2026-01-01T00:00:00Z",
        "Config": {"Cmd": ["/bin/sh"]},
        "RootFS": {"Layers": ["sha256:" + "e" * 64]},
    }
    payload = {
        "architecture": document["Architecture"],
        "os": document["Os"],
        "created": document["Created"],
        "config": document["Config"],
        "layers": document["RootFS"]["Layers"],
    }
    content_id = "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    class IdentityNode(FakeNode):
        def image_identities(self, references):
            return {reference: document for reference in references}

    node = IdentityNode(
        shas={f"{PRIMARY}/task.toml": FILE_SHA},
        counts={PRIMARY: 113},
    )
    spec = dataset_spec(
        cases=(
            {
                "case_id": "case-1",
                "reference": "registry/case:1",
                "image_id": content_id,
            },
        )
    )
    result = execute_dataset_component(spec, node=node, log=lambda *_: None)
    assert result["state"] == "succeeded"
    assert result["receipt"]["cases_verified"] == 1


def test_image_content_id_ignores_docker_default_empty_config_fields():
    from autoeval.resources.deployment_execution import _image_content_id

    base = {
        "Architecture": "amd64",
        "Os": "linux",
        "Created": "2026-01-01T00:00:00Z",
        "Config": {"Cmd": ["/bin/sh"], "Env": ["A=1"]},
        "RootFS": {"Layers": ["sha256:" + "e" * 64]},
    }
    with_defaults = {
        **base,
        "Config": {
            **base["Config"],
            "Hostname": "",
            "Domainname": "",
            "AttachStdin": False,
            "ExposedPorts": None,
            "Labels": {},
            "OnBuild": [],
        },
    }
    assert _image_content_id(base) == _image_content_id(with_defaults)


def test_runtime_component_reports_identity_drift():
    source = FakeSource()
    node = FakeNode(image=None)
    node.image = None
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_runtime_component(
            runtime_spec(), source=source, node=node, key_prefix="p", log=lambda *_: None
        )
    # 导入后仍未出现预期镜像身份
    assert excinfo.value.code == "image_identity_mismatch"


def test_runtime_component_rejects_space_and_checksum():
    source = FakeSource()
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_runtime_component(
            runtime_spec(),
            source=source,
            node=FakeNode(available=1),
            key_prefix="p",
            log=lambda *_: None,
        )
    assert excinfo.value.code == "insufficient_space"

    with pytest.raises(DeploymentStepError) as excinfo:
        execute_runtime_component(
            runtime_spec(),
            source=source,
            node=FakeNode(remote_sha256=HEX_B),
            key_prefix="p",
            log=lambda *_: None,
        )
    assert excinfo.value.code == "transfer_checksum_mismatch"


def test_host_asset_component_skips_on_matching_marker():
    marker = json.dumps(
        {
            "asset_key": "mini-swe-agent",
            "asset_version": "debian-12-x86_64",
            "sha256": "c" * 64,
            "object": "host-assets.tar.zst",
        }
    )
    source = FakeSource()
    node = FakeNode(marker=marker)
    result = execute_host_asset_component(
        host_spec(), source=source, node=node, key_prefix="p", log=lambda *_: None
    )
    assert result["state"] == "skipped"
    assert result["path"] == "/home/yanhe/agent-deps/mini-swe-agent"
    assert source.calls == []


def test_host_asset_component_unpacks_and_writes_marker():
    source = FakeSource()
    node = FakeNode(remote_sha256="c" * 64)
    result = execute_host_asset_component(
        host_spec(), source=source, node=node, key_prefix="p", log=lambda *_: None
    )
    target = "/home/yanhe/agent-deps/mini-swe-agent"
    assert result["state"] == "succeeded"
    assert result["sha256"] == "c" * 64
    assert result["receipt"]["path"] == target
    assert ["mkdir", "-p", target] in node.commands
    assert any(argv[:2] == ["tar", "--zstd"] for argv in node.commands)
    marker = node.writes[f"{target}/.autoeval-host-asset.json"]
    assert json.loads(marker)["sha256"] == "c" * 64
    assert node.removed == [node.uploads[0][1]]


def test_host_asset_component_requires_identity():
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_host_asset_component(
            host_spec(target_dir=None),
            source=FakeSource(),
            node=FakeNode(),
            key_prefix="p",
            log=lambda *_: None,
        )
    assert excinfo.value.code == "host_asset_identity_missing"


def test_execute_component_rejects_unknown_kind():
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_component(
            runtime_spec(component_kind="unknown"),
            source=FakeSource(),
            node=FakeNode(),
            key_prefix="p",
            log=lambda *_: None,
        )
    assert excinfo.value.code == "component_kind_unsupported"


DATASET_MARKER = ".autoeval-asset.json"
PRIMARY = "/home/yanhe/datasets/deep-swe/tasks"
CASE_DIGEST = "sha256:" + "f" * 64
FILE_SHA = "e" * 64
DATASET_ENTRY = {
    "dataset_key": "deepswe",
    "dataset_version": "0b9fabb",
    "manifest_sha256": "d" * 64,
    "bindings": [{"name": "tasks", "default_path": PRIMARY}],
    "files": [{"binding": "tasks", "path": "task.toml", "size": 10, "sha256": FILE_SHA}],
    "directories": [{"binding": "tasks", "path": ".", "min_entries": 2}],
    "cases": [
        {"case_id": "case-1", "reference": "registry/case:1", "image_id": CASE_DIGEST}
    ],
}
DATASET_MARKER_TEXT = json.dumps(
    {"manifest_sha256": "d" * 64, "bindings": {"tasks": PRIMARY}}
)


def dataset_spec(**overrides) -> ComponentSpec:
    values = {
        "component_kind": "dataset",
        "component_key": "deepswe",
        "object_name": "",
        "sha256": "d" * 64,
        "size": None,
        "image_id": None,
        "target_dir": PRIMARY,
        "asset_key": None,
        "asset_version": "0b9fabb",
        "force": False,
        "bindings": {"tasks": PRIMARY},
        "files": tuple(DATASET_ENTRY["files"]),
        "directories": tuple(DATASET_ENTRY["directories"]),
        "cases": tuple(DATASET_ENTRY["cases"]),
    }
    values.update(overrides)
    return ComponentSpec(**values)


def dataset_node(**overrides) -> FakeNode:
    values = {
        "shas": {f"{PRIMARY}/task.toml": FILE_SHA},
        "counts": {PRIMARY: 113},
        "images": {"registry/case:1": CASE_DIGEST},
    }
    values.update(overrides)
    return FakeNode(**values)


def test_dataset_component_skips_on_matching_marker():
    node = dataset_node(marker=DATASET_MARKER_TEXT)
    result = execute_dataset_component(dataset_spec(), node=node, log=lambda *_: None)
    assert result["state"] == "skipped"
    assert result["transferred_bytes"] == 0
    assert result["receipt"]["cache_hit"] is True
    assert result["receipt"]["files_verified"] == 1
    assert result["receipt"]["cases_verified"] == 1
    assert node.writes == {}
    assert node.counted == [PRIMARY]


def test_dataset_component_verifies_files_directories_and_cases():
    node = dataset_node()
    stages: list[str] = []
    result = execute_dataset_component(
        dataset_spec(), node=node, log=lambda stage, _message: stages.append(stage)
    )
    assert result["state"] == "succeeded"
    assert result["transferred_bytes"] == 0
    assert result["receipt"]["files_verified"] == 1
    assert result["receipt"]["cases_verified"] == 1
    assert result["receipt"]["bindings"] == {"tasks": PRIMARY}
    marker = json.loads(node.writes[f"{PRIMARY}/{DATASET_MARKER}"])
    assert marker["manifest_sha256"] == "d" * 64
    assert marker["bindings"] == {"tasks": PRIMARY}
    assert node.counted == [PRIMARY]
    assert {"checking", "installing", "verifying"} <= set(stages)


def test_dataset_component_reports_missing_files_and_short_directories():
    node = dataset_node(shas={f"{PRIMARY}/task.toml": None})
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_dataset_component(dataset_spec(), node=node, log=lambda *_: None)
    assert excinfo.value.code == "asset_missing"
    assert excinfo.value.details["problems"][0]["kind"] == "file_missing"
    # 错误信息直接给出首个缺失路径，页面无需展开日志即可定位
    assert f"{PRIMARY}/task.toml" in excinfo.value.message
    assert node.writes == {}

    node = dataset_node(counts={PRIMARY: 1})
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_dataset_component(dataset_spec(), node=node, log=lambda *_: None)
    assert excinfo.value.code == "asset_missing"
    assert excinfo.value.details["problems"][0]["kind"] == "directory_too_small"


def test_dataset_component_reports_digest_drift():
    node = dataset_node(shas={f"{PRIMARY}/task.toml": "a" * 64})
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_dataset_component(dataset_spec(), node=node, log=lambda *_: None)
    assert excinfo.value.code == "asset_digest_mismatch"
    assert excinfo.value.details["problems"][0]["actual"] == "a" * 64


def test_dataset_component_reports_missing_case_images():
    node = dataset_node(images={"registry/case:1": None})
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_dataset_component(dataset_spec(), node=node, log=lambda *_: None)
    assert excinfo.value.code == "asset_missing"
    assert excinfo.value.details["missing_cases"][0]["case_id"] == "case-1"
    assert excinfo.value.details["missing_cases"][0]["expected"] == CASE_DIGEST


def test_dataset_component_installs_archives_before_verifying():
    spec = dataset_spec(
        archives=(
            {
                "binding": "tasks",
                "object": "data.tar.zst",
                "size": 32,
                "sha256": FILE_SHA,
            },
        ),
        asset_prefix="images/root/assets/x",
    )
    source = FakeSource(b"archive-bytes-0123456789abcdef")
    import re

    class StagingNode(FakeNode):
        def _norm(self, path):
            return re.sub(r"\.autoeval-staging-[0-9a-f]+(?:/.*)?$", "", str(path))

        def remote_sha256(self, path):
            return super().remote_sha256(self._norm(path))

        def count_entries(self, path):
            return super().count_entries(self._norm(path))

    node = StagingNode(
        shas={f"{PRIMARY}/task.toml": FILE_SHA},
        counts={PRIMARY: 113},
        images={"registry/case:1": CASE_DIGEST},
    )
    node.sha = FILE_SHA
    stages: list[str] = []
    result = execute_dataset_component(
        spec,
        node=node,
        log=lambda stage, _message: stages.append(stage),
        source=source,
    )
    assert result["state"] == "succeeded"
    assert result["transferred_bytes"] == len(source.data)
    assert result["receipt"]["archives_installed"] == 1
    assert any(argv[:2] == ["tar", "--zstd"] for argv in node.commands)
    assert source.calls[0]["object_name"] == "data.tar.zst"
    assert source.calls[0]["key_prefix"] == "images/root/assets/x"
    assert {"downloading", "transferring", "installing", "verifying"} <= set(stages)


def test_dataset_component_installs_nested_bindings_parent_first():
    root = "/home/yanhe/assets/llm_accuracy/mmmu_pro/smoke-v1"
    images = root + "/img"
    spec = dataset_spec(
        bindings={"root": root, "images": images},
        target_dir=root,
        directories=(),
        cases=(),
        files=(
            {"binding": "root", "path": "MMMU_Pro_10c.tsv", "sha256": FILE_SHA, "size": 10},
            {"binding": "images", "path": "case1.png", "sha256": FILE_SHA, "size": 10},
        ),
        archives=(
            {"binding": "root", "object": "root.tar.zst", "size": 16, "sha256": FILE_SHA},
            {"binding": "images", "object": "images.tar.zst", "size": 16, "sha256": FILE_SHA},
        ),
    )
    node = FakeNode(shas={}, counts={}, images={}, remote_sha256=FILE_SHA)
    result = execute_dataset_component(spec, node=node, log=lambda *_: None, source=FakeSource(b"nested-archives"))
    assert result["state"] == "succeeded"
    moves = [cmd for cmd in node.commands if cmd[:1] == ["mv"] and ".autoeval-backup-" not in cmd[1]]
    staged = [cmd for cmd in moves if ".autoeval-staging-" in cmd[1]]
    assert [cmd[2] for cmd in staged] == [root, images]
    # 子绑定的暂存目录必须位于父绑定目标之外，避免父目录切换时被一并移走
    assert all(not cmd[1].startswith(root + "/") for cmd in staged)
    assert staged[0][1].startswith(root + ".autoeval-staging-")
    assert staged[1][1].startswith(root + ".autoeval-staging-")


def test_dataset_component_restores_backup_when_staging_switch_fails():
    """mv target→backup 成功后 mv staging→target 失败，旧目录必须还原到原路径。"""
    import re

    spec = dataset_spec(
        archives=(
            {
                "binding": "tasks",
                "object": "data.tar.zst",
                "size": 32,
                "sha256": FILE_SHA,
            },
        ),
        asset_prefix="images/root/assets/x",
        force=True,
    )
    source = FakeSource(b"archive-bytes-0123456789abcdef")

    class SwitchFailNode(FakeNode):
        def __init__(self):
            super().__init__(
                shas={f"{PRIMARY}/task.toml": FILE_SHA},
                counts={PRIMARY: 113},
                images={"registry/case:1": CASE_DIGEST},
            )
            self.sha = FILE_SHA
            self.entries = {PRIMARY: "old-asset-content"}

        def _norm(self, path):
            return re.sub(r"\.autoeval-staging-[0-9a-f]+(?:/.*)?$", "", str(path))

        def remote_sha256(self, path):
            return super().remote_sha256(self._norm(path))

        def count_entries(self, path):
            return super().count_entries(self._norm(path))

        def run(self, argv, *, timeout=300):
            self.commands.append(list(argv))
            if argv[:2] == ["test", "-e"]:
                return 0 if argv[2] in self.entries else 1
            if argv[:2] == ["rm", "-rf"]:
                prefix = argv[2]
                for path in list(self.entries):
                    if path == prefix or path.startswith(prefix + "/"):
                        self.entries.pop(path)
                return ""
            if argv[:1] == ["mv"]:
                src, dst = argv[1], argv[2]
                if src in self.entries:
                    self.entries[dst] = self.entries.pop(src)
                    return ""
                if ".autoeval-staging-" in src:
                    raise DeploymentStepError(
                        "remote_command_failed", "模拟切换失败", {"argv": list(argv)}
                    )
            return ""

    node = SwitchFailNode()
    with pytest.raises(DeploymentStepError):
        execute_dataset_component(spec, node=node, log=lambda *_: None, source=source)
    # 旧目录回到原绑定路径且可读，备份与临时目录均已清理
    assert node.entries == {PRIMARY: "old-asset-content"}
    assert not any(".autoeval-backup-" in path for path in node.entries)
    assert not any(".autoeval-staging-" in path for path in node.entries)
    assert f"{PRIMARY}/{DATASET_MARKER}" not in node.writes


def test_dataset_component_verifies_precision_cases_without_image_references():
    spec = dataset_spec(
        component_key="gpqa",
        cases=tuple({"case_id": f"gpqa_diamond:{index}"} for index in range(198)),
        directories=(),
        files=tuple(DATASET_ENTRY["files"]),
    )
    node = dataset_node(images={})
    result = execute_dataset_component(spec, node=node, log=lambda *_: None)
    assert result["state"] == "succeeded"
    assert result["receipt"]["cases_verified"] == 198


def test_dataset_component_batches_case_image_checks():
    class BatchNode(FakeNode):
        def __init__(self, digests):
            super().__init__(
                shas={f"{PRIMARY}/task.toml": FILE_SHA}, counts={PRIMARY: 113}
            )
            self.digests = digests
            self.batches: list[list[str]] = []

        def image_digests(self, references):
            self.batches.append(list(references))
            return self.digests

    node = BatchNode({"registry/case:1": CASE_DIGEST})
    result = execute_dataset_component(dataset_spec(), node=node, log=lambda *_: None)
    assert result["state"] == "succeeded"
    assert node.batches == [["registry/case:1"]]


def test_dataset_component_requires_bindings():
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_dataset_component(
            dataset_spec(bindings=None), node=dataset_node(), log=lambda *_: None
        )
    assert excinfo.value.code == "dataset_binding_missing"


def test_dataset_component_force_rechecks_present_marker():
    node = dataset_node(marker=DATASET_MARKER_TEXT)
    result = execute_dataset_component(
        dataset_spec(force=True), node=node, log=lambda *_: None
    )
    assert result["state"] == "succeeded"
    assert f"{PRIMARY}/{DATASET_MARKER}" in node.writes


def test_dataset_component_marker_match_still_verifies_content():
    node = dataset_node(marker=DATASET_MARKER_TEXT, shas={f"{PRIMARY}/task.toml": None})
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_dataset_component(dataset_spec(), node=node, log=lambda *_: None)
    assert excinfo.value.code == "asset_missing"
    assert excinfo.value.details["problems"][0]["kind"] == "file_missing"


def test_component_spec_rejects_dataset_manifest_digest_drift():
    class Row:
        component_kind = "dataset"
        component_key = "deepswe"
        dataset_version = "0b9fabb"
        manifest_sha256 = "d" * 64
        object_name = None
        target_dir = PRIMARY
        bindings = None
        force = False

    stale = {**DATASET_ENTRY, "manifest_sha256": "9" * 64}
    with pytest.raises(DeploymentStepError) as excinfo:
        ComponentSpec.from_row(Row(), ENTRY, stale)
    assert excinfo.value.code == "dataset_manifest_mismatch"


def test_component_spec_requires_dataset_catalog_entry():
    class Row:
        component_kind = "dataset"
        component_key = "deepswe"
        dataset_version = "0b9fabb"
        manifest_sha256 = "d" * 64
        object_name = None
        target_dir = PRIMARY
        bindings = None
        force = False

    with pytest.raises(DeploymentStepError) as excinfo:
        ComponentSpec.from_row(Row(), ENTRY)
    assert excinfo.value.code == "dataset_catalog_missing"

    spec = ComponentSpec.from_row(Row(), ENTRY, DATASET_ENTRY)
    assert spec.sha256 == "d" * 64
    assert spec.bindings == {"tasks": PRIMARY}
    assert spec.asset_version == "0b9fabb"
    assert spec.files[0]["path"] == "task.toml"


def test_execute_component_dispatches_dataset_without_download():
    node = dataset_node()
    result = execute_component(
        dataset_spec(),
        source=FakeSource(),
        node=node,
        key_prefix="p",
        log=lambda *_: None,
    )
    assert result["state"] == "succeeded"
    assert node.uploads == []


class _Body:
    def __init__(self, payload: bytes):
        self.payload = payload

    def iter_chunks(self, size):
        for index in range(0, len(self.payload), size):
            yield self.payload[index : index + size]


class _ObjectClient:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.keys: list[str] = []

    def get_object(self, *, Bucket, Key, Range=None):
        self.keys.append(Key)
        start = 0
        if Range:
            start = int(Range.split("=")[1].rstrip("-"))
        return {"Body": _Body(self.payload[start:])}

    def head_object(self, *, Bucket, Key):
        self.keys.append(Key)
        return {"ContentLength": len(self.payload)}


class _RangeClient(_ObjectClient):
    """模拟对象存储：``honor_range=False`` 时忽略 Range 返回完整对象。"""

    def __init__(self, payload: bytes, *, honor_range: bool = True):
        super().__init__(payload)
        self.honor_range = honor_range

    def get_object(self, *, Bucket, Key, Range=None):
        self.keys.append(Key)
        start = 0
        if Range and self.honor_range:
            start = int(Range.split("=")[1].rstrip("-"))
        return {"Body": _Body(self.payload[start:])}


class _Settings:
    s3_endpoint = "http://127.0.0.1:9000"
    s3_bucket = "autoeval-evidence"
    release_s3_endpoint = None
    release_s3_bucket = None
    release_s3_access_key = None
    release_s3_secret_key = None

    class _Secret:
        def get_secret_value(self):
            return "test"

    s3_access_key = _Secret()
    s3_secret_key = _Secret()

    def __init__(self, cache_dir):
        self.deployment_cache_dir = cache_dir


def test_s3_source_downloads_verifies_and_reuses_cache(tmp_path):
    payload = b"release-object"
    sha = hashlib.sha256(payload).hexdigest()
    client = _ObjectClient(payload)
    source = S3ReleaseSource(_Settings(tmp_path), proxies={})
    source._client = lambda: client

    first = source.fetch(
        key_prefix="images/root/tool/scenario/version/arch",
        object_name="image.docker.tar.zst",
        sha256=sha,
        size=len(payload),
    )
    assert first.cache_hit is False
    assert first.transferred_bytes == len(payload)
    assert first.path.read_bytes() == payload
    assert client.keys == [
        "images/root/tool/scenario/version/arch/image.docker.tar.zst"
    ]

    second = source.fetch(
        key_prefix="images/root/tool/scenario/version/arch",
        object_name="image.docker.tar.zst",
        sha256=sha,
        size=len(payload),
    )
    assert second.cache_hit is True
    assert second.transferred_bytes == 0
    assert len(client.keys) == 1


def test_s3_source_resumes_from_partial_file(tmp_path):
    payload = b"0123456789abcdef" * 2
    sha = hashlib.sha256(payload).hexdigest()
    source = S3ReleaseSource(_Settings(tmp_path), proxies={})
    source._client = lambda: _RangeClient(payload)
    (tmp_path / f"{sha}.part").write_bytes(payload[:10])

    progress: list[int] = []
    result = source.fetch(
        key_prefix="images/root",
        object_name="image.docker.tar.zst",
        sha256=sha,
        size=len(payload),
        progress=progress.append,
    )
    assert result.resumed_from == 10
    assert result.transferred_bytes == len(payload) - 10
    assert result.path.read_bytes() == payload
    assert progress[-1] == len(payload)


def test_s3_source_restarts_when_server_ignores_range(tmp_path):
    payload = b"0123456789abcdef" * 2
    sha = hashlib.sha256(payload).hexdigest()
    source = S3ReleaseSource(_Settings(tmp_path), proxies={})
    source._client = lambda: _RangeClient(payload, honor_range=False)
    (tmp_path / f"{sha}.part").write_bytes(payload[:10])

    result = source.fetch(
        key_prefix="images/root",
        object_name="image.docker.tar.zst",
        sha256=sha,
        size=len(payload),
    )
    assert result.resumed_from == 0
    assert result.transferred_bytes == len(payload)
    assert result.path.read_bytes() == payload


def test_artifact_lock_is_shared_per_node_and_digest():
    assert artifact_lock("node-a", "sha-1") is artifact_lock("node-a", "sha-1")
    assert artifact_lock("node-a", "sha-1") is not artifact_lock("node-b", "sha-1")
    assert artifact_lock("node-a", "sha-1") is not artifact_lock("node-a", "sha-2")


def test_s3_source_rejects_digest_drift(tmp_path):
    payload = b"tampered"
    client = _ObjectClient(payload)
    source = S3ReleaseSource(_Settings(tmp_path), proxies={})
    source._client = lambda: client
    with pytest.raises(DeploymentStepError) as excinfo:
        source.fetch(
            key_prefix="images/root",
            object_name="image.docker.tar.zst",
            sha256=HEX_A,
            size=None,
        )
    assert excinfo.value.code == "object_digest_mismatch"
    assert not any(tmp_path.iterdir())


def test_connectivity_probe_reports_route_and_error(monkeypatch):
    client = _ObjectClient(b"x")
    monkeypatch.setattr(S3ReleaseSource, "_client", lambda self: client)
    result = probe_download_connectivity(_Settings("/tmp/unused"), ENTRY, "direct")
    assert result["ok"] is True
    assert result["route"] == "direct"
    assert result["size"] == 1
    assert client.keys == [f"{release_key_prefix(ENTRY)}/image.docker.tar.zst"]


def test_component_spec_uses_object_digest_not_manifest_digest():
    """Runtime 组件行摘要是发布清单身份，下载必须用该对象的 SHA-256。"""

    class Row:
        component_kind = "runtime"
        component_key = "runtime"
        object_name = "image.docker.tar.zst"
        manifest_sha256 = HEX_B
        dataset_version = None
        target_dir = None
        force = False

    spec = ComponentSpec.from_row(Row(), ENTRY)
    assert spec.sha256 == HEX_A
    assert spec.size == 16
    assert spec.image_id == IMAGE_ID


def test_component_spec_uses_host_asset_digest_not_release_manifest():
    """宿主机辅助资产冻结摘要是资产对象摘要，不能与发布清单摘要比较。"""

    class Row:
        component_kind = "host_asset"
        component_key = "mini-swe-agent"
        dataset_version = "debian-12-x86_64"
        manifest_sha256 = "c" * 64
        object_name = "host-assets.tar.zst"
        target_dir = "/home/yanhe/agent-deps/mini-swe-agent"
        bindings = None
        force = False

    spec = ComponentSpec.from_row(Row(), ENTRY)
    assert spec.asset_key == "mini-swe-agent"
    assert spec.sha256 == "c" * 64
    assert spec.object_name == "host-assets.tar.zst"

    Row.manifest_sha256 = "d" * 64
    with pytest.raises(DeploymentStepError) as excinfo:
        ComponentSpec.from_row(Row(), ENTRY)
    assert excinfo.value.code == "release_manifest_mismatch"


def test_component_spec_rejects_missing_object_digest():
    """索引条目缺少对象摘要时应明确拒绝，而不是用清单摘要做传输校验。"""

    class Row:
        component_kind = "runtime"
        component_key = "runtime"
        object_name = "image.docker.tar.zst"
        manifest_sha256 = HEX_B
        dataset_version = None
        target_dir = None
        force = False

    with pytest.raises(DeploymentStepError) as excinfo:
        ComponentSpec.from_row(Row(), {"manifest_sha256": HEX_B})
    assert excinfo.value.code == "release_objects_missing"


def test_runtime_component_reports_live_stages_and_bytes():
    reports: list[tuple[str, int]] = []
    execute_runtime_component(
        runtime_spec(),
        source=FakeSource(),
        node=FakeNode(image=None, image_after_load=IMAGE_DIGEST),
        key_prefix="prefix",
        log=lambda *_: None,
        report=lambda stage, transferred: reports.append((stage, transferred)),
    )
    stages = [stage for stage, _ in reports]
    assert stages[0] == "checking"
    assert {"downloading", "transferring", "installing", "verifying"} <= set(stages)
    assert max(bytes_ for stage, bytes_ in reports if stage == "downloading") == 16


def test_ordered_components_runtime_first_then_host_asset():
    class Row:
        def __init__(self, kind, key, id):
            self.component_kind = kind
            self.component_key = key
            self.id = id

    rows = [Row("dataset", "gpqa", "3"), Row("host_asset", "mini-swe-agent", "2"), Row("runtime", "runtime", "1")]
    assert [row.component_key for row in ordered_components(rows)] == [
        "runtime",
        "mini-swe-agent",
        "gpqa",
    ]


class _OverrideSettings(_Settings):
    release_s3_endpoint = "https://obs.example"
    release_s3_bucket = "aisbench"

    class _ObsSecret:
        def __init__(self, value):
            self.value = value

        def get_secret_value(self):
            return self.value

    release_s3_access_key = _ObsSecret("obs-ak")
    release_s3_secret_key = _ObsSecret("obs-sk")


def test_release_store_falls_back_to_evidence_storage(tmp_path):
    store = release_store(_Settings(tmp_path))
    assert store == {
        "endpoint": "http://127.0.0.1:9000",
        "bucket": "autoeval-evidence",
        "access_key": "test",
        "secret_key": "test",
    }


def test_release_store_uses_dedicated_release_bucket(tmp_path):
    store = release_store(_OverrideSettings(tmp_path))
    assert store == {
        "endpoint": "https://obs.example",
        "bucket": "aisbench",
        "access_key": "obs-ak",
        "secret_key": "obs-sk",
    }


def test_load_release_index_reads_dedicated_release_bucket(tmp_path, monkeypatch):
    import io

    import boto3

    captured = {}

    class _Client:
        def get_object(self, **kwargs):
            captured.update(kwargs)
            return {"Body": io.BytesIO(b'{"releases": [], "schema_version": 1}')}

    def fake_client(service, **kwargs):
        captured["service"] = service
        captured["client_kwargs"] = kwargs
        return _Client()

    monkeypatch.setattr(boto3, "client", fake_client)
    index = load_release_index(_OverrideSettings(tmp_path))
    assert index == {"releases": [], "schema_version": 1}
    assert captured["Bucket"] == "aisbench"
    assert captured["Key"] == "images/autoeval_benchmark_runtimes/index.json"
    assert captured["client_kwargs"]["endpoint_url"] == "https://obs.example"
    assert captured["client_kwargs"]["aws_access_key_id"] == "obs-ak"


def test_s3_source_downloads_from_dedicated_release_bucket(tmp_path, monkeypatch):
    import boto3

    payload = b"obs-release-object"
    sha = hashlib.sha256(payload).hexdigest()
    captured = {}

    def fake_client(service, **kwargs):
        captured["client_kwargs"] = kwargs
        return _ObjectClient(payload)

    monkeypatch.setattr(boto3, "client", fake_client)
    source = S3ReleaseSource(_OverrideSettings(tmp_path), proxies={})
    result = source.fetch(
        key_prefix="images/autoeval_benchmark_runtimes/pier/pier_agent/0.3.1-ds41-patch/x86_64",
        object_name="image.docker.tar.zst",
        sha256=sha,
        size=len(payload),
    )
    assert result.path.read_bytes() == payload
    assert captured["client_kwargs"]["endpoint_url"] == "https://obs.example"
    assert captured["client_kwargs"]["aws_access_key_id"] == "obs-ak"


def test_dataset_component_batches_file_digest_checks():
    class BatchFileNode(FakeNode):
        def __init__(self):
            super().__init__(
                shas={
                    f"{PRIMARY}/task.toml": FILE_SHA,
                    f"{PRIMARY}/second.toml": FILE_SHA,
                },
                counts={PRIMARY: 113},
                images={"registry/case:1": CASE_DIGEST},
            )
            self.file_batches: list[list[str]] = []

        def remote_sha256_many(self, paths, *, chunk_size=256):
            assert chunk_size == 256
            self.file_batches.append(list(paths))
            return {path: self.shas.get(path, self.sha) for path in paths}

    spec = dataset_spec(
        files=(
            {"binding": "tasks", "path": "task.toml", "sha256": FILE_SHA, "size": 10},
            {"binding": "tasks", "path": "second.toml", "sha256": FILE_SHA, "size": 10},
        )
    )
    node = BatchFileNode()
    result = execute_dataset_component(spec, node=node, log=lambda *_: None)
    assert result["state"] == "succeeded"
    assert node.file_batches == [[f"{PRIMARY}/task.toml", f"{PRIMARY}/second.toml"]]


def test_remote_sha256_many_chunks_and_keeps_missing_as_none():
    import contextlib

    from autoeval.resources.deployment_execution import SSHNodeTransport

    class DummyExecutor:
        def connect(self):
            return contextlib.nullcontext(object())

    transport = object.__new__(SSHNodeTransport)
    transport.executor = DummyExecutor()
    calls: list[list[str]] = []

    def fake_run(_client, argv, _timeout):
        calls.append(list(argv))
        chunk = argv[4:]
        records = [
            f"{path}\0{(HEX_A if path.endswith('ok') else '')}\0" for path in chunk
        ]
        return 0, "".join(records), ""

    transport._run = fake_run
    paths = [
        "/data/one/ok",
        "/data/two/missing",
        "/data/three/ok",
        "/data/tab\tfour/ok",
        "/data/newline\nfive/ok",
    ]
    result = transport.remote_sha256_many(paths, chunk_size=2)
    assert len(calls) == 3
    assert all(call[:4] == ["bash", "-c", call[2], "_"] for call in calls)
    assert [call[4:] for call in calls] == [paths[:2], paths[2:4], paths[4:]]
    assert result == {
        "/data/one/ok": HEX_A,
        "/data/two/missing": None,
        "/data/three/ok": HEX_A,
        "/data/tab\tfour/ok": HEX_A,
        "/data/newline\nfive/ok": HEX_A,
    }


def test_dataset_component_cleanup_error_does_not_mask_original_failure():
    import re

    class CleanupFailNode(FakeNode):
        def __init__(self):
            super().__init__(
                shas={f"{PRIMARY}/task.toml": FILE_SHA},
                counts={PRIMARY: 113},
                images={"registry/case:1": CASE_DIGEST},
            )
            self.sha = FILE_SHA
            self.entries = {PRIMARY: "old-asset-content"}

        def _norm(self, path):
            return re.sub(r"\.autoeval-staging-[0-9a-f]+(?:/.*)?$", "", str(path))

        def remote_sha256(self, path):
            return super().remote_sha256(self._norm(path))

        def count_entries(self, path):
            return super().count_entries(self._norm(path))

        def run(self, argv, *, timeout=300):
            self.commands.append(list(argv))
            if argv[:2] == ["test", "-e"]:
                return 0 if argv[2] in self.entries else 1
            if argv[:2] == ["rm", "-rf"]:
                if ".autoeval-staging-" in argv[2]:
                    raise RuntimeError("cleanup failed")
                return ""
            if argv[:1] == ["mv"]:
                src, dst = argv[1], argv[2]
                if src in self.entries:
                    self.entries[dst] = self.entries.pop(src)
                    return ""
                if ".autoeval-staging-" in src:
                    raise DeploymentStepError(
                        "remote_command_failed", "模拟切换失败", {"argv": list(argv)}
                    )
            return ""

    spec = dataset_spec(
        archives=(
            {
                "binding": "tasks",
                "object": "data.tar.zst",
                "size": 32,
                "sha256": FILE_SHA,
            },
        ),
        asset_prefix="images/root/assets/x",
        force=True,
    )
    with pytest.raises(DeploymentStepError) as excinfo:
        execute_dataset_component(
            spec, node=CleanupFailNode(), log=lambda *_: None, source=FakeSource(b"x" * 16)
        )
    assert excinfo.value.code == "remote_command_failed"
    assert "模拟切换失败" in excinfo.value.message
