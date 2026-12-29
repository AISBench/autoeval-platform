"""数据集资产：定义校验、目录/文件/case 核对与准备回执测试。"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from autoeval_adaptor.environment import ContractError, ErrorCode, cli
from autoeval_adaptor.environment.assets import (
    ASSET_MARKER,
    AssetDirectory,
    AssetFile,
    Binding,
    CaseImage,
    DatasetAsset,
    asset_catalog,
    check_asset,
    get_asset,
    list_assets,
    parse_asset_ref,
    prepare_asset,
    resolve_bindings,
)

DIGEST = "sha256:" + "a" * 64


class FakeRunner:
    """按 ``docker info`` 与 ``docker image inspect`` 伪造 daemon 结果。"""

    def __init__(self, digests: dict[str, str | None] | None = None, docker_ok: bool = True):
        self.digests = digests or {}
        self.docker_ok = docker_ok
        self.calls: list[list[str]] = []

    @staticmethod
    def _rest(argv):
        args = list(argv)
        if args[:1] == ["docker"]:
            args = args[1:]
            if args[:1] == ["-H"]:
                args = args[2:]
        return args

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        rest = self._rest(argv)
        if rest[:1] == ["info"]:
            return subprocess.CompletedProcess(
                argv, 0 if self.docker_ok else 1, b"29.0.0\n", b""
            )
        if rest[:2] == ["image", "inspect"]:
            value = self.digests.get(rest[-1])
            if value is None:
                return subprocess.CompletedProcess(argv, 1, b"", b"no such image")
            return subprocess.CompletedProcess(argv, 0, (value + "\n").encode(), b"")
        raise AssertionError(f"未预期的命令: {argv}")


def _file_asset(tmp_path, *, extra: dict | None = None) -> tuple[DatasetAsset, bytes]:
    payload = b"Question,Correct\nWhat is 2 plus 2?,4\n"
    root = tmp_path / "gpqa"
    root.mkdir(parents=True, exist_ok=True)
    (root / "gpqa_diamond.csv").write_bytes(payload)
    values = {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "dataset_key": "gpqa",
        "dataset_version": "test-v1",
        "architectures": ("x86_64", "aarch64"),
        "bindings": (Binding("root", str(root)),),
        "files": (
            AssetFile(
                binding="root",
                path="gpqa_diamond.csv",
                size=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
            ),
        ),
        "loader": "test loader",
        "source": "test fixture",
    }
    values.update(extra or {})
    return DatasetAsset(**values), payload


def _case_asset(tmp_path, cases: tuple[CaseImage, ...]) -> DatasetAsset:
    tasks = tmp_path / "tasks"
    (tasks / "case-1").mkdir(parents=True, exist_ok=True)
    (tasks / "case-2").mkdir(parents=True, exist_ok=True)
    return DatasetAsset(
        tool="ais_bench",
        scenario="harbor_agent",
        dataset_key="deepswe",
        dataset_version="test-v1",
        architectures=("x86_64",),
        bindings=(Binding("tasks", str(tasks)),),
        directories=(AssetDirectory(binding="tasks", path=".", min_entries=2),),
        cases=cases,
        loader="harbor tasks",
        source="test fixture",
    )


def test_check_asset_accepts_content_identity(tmp_path):
    from autoeval_adaptor.environment.image_identity import image_content_id

    document = {
        "Id": "sha256:" + "b" * 64,
        "Architecture": "amd64",
        "Os": "linux",
        "Created": "2026-01-01T00:00:00Z",
        "Config": {"Cmd": ["/bin/sh"]},
        "RootFS": {"Layers": ["sha256:" + "c" * 64]},
    }

    class DocRunner(FakeRunner):
        def __call__(self, argv, **kwargs):
            rest = self._rest(argv)
            if rest[:2] == ["image", "inspect"]:
                self.calls.append(list(argv))
                return subprocess.CompletedProcess(
                    argv, 0, (json.dumps(document) + "\n").encode(), b""
                )
            return super().__call__(argv, **kwargs)

    asset = _case_asset(
        tmp_path,
        (CaseImage("case-1", "registry/case:1", image_content_id(document)),),
    )
    report = check_asset(asset, runner=DocRunner())
    assert report["state"] == "ready"
    assert report["cases"]["verified"] == 1
    assert report["problems"] == []


def test_catalog_declares_four_datasets_with_versions():
    assets = {asset.key: asset for asset in list_assets()}
    assert set(assets) == {
        "ais_bench/llm_accuracy/gpqa@smoke-v1",
        "ais_bench/llm_accuracy/mmmu_pro@smoke-v1",
        "ais_bench/harbor_agent/deepswe@0b9fabb",
        "ais_bench/harbor_agent/automation_bench@latest",
        "pier/pier_agent/deepswe@0b9fabb",
    }
    gpqa = assets["ais_bench/llm_accuracy/gpqa@smoke-v1"]
    assert gpqa.available is True
    assert gpqa.default_bindings() == {
        "root": "{workdir}/assets/llm_accuracy/gpqa/smoke-v1"
    }
    assert gpqa.archives[0].object == "data.tar.zst"
    deepswe = assets["ais_bench/harbor_agent/deepswe@0b9fabb"]
    assert len(deepswe.cases) == 113
    assert deepswe.architectures == ("x86_64",)
    automation = assets["ais_bench/harbor_agent/automation_bench@latest"]
    assert automation.available is False
    assert "未找到" in automation.unavailable_reason


def test_catalog_entries_carry_manifest_identity_and_no_node_paths_in_identity():
    catalog = {item["dataset_key"]: item for item in asset_catalog()}
    assert set(catalog["gpqa"]) >= {
        "manifest_sha256",
        "architectures",
        "bindings",
        "files",
        "case_count",
    }
    assert len(catalog["gpqa"]["manifest_sha256"]) == 64
    asset, _ = _file_asset(Path(tempfile.mkdtemp()))
    moved = replace(asset, bindings=(Binding("root", "/srv/other/gpqa"),))
    assert moved.manifest_sha256() == asset.manifest_sha256()


def test_manifest_identity_changes_with_content():
    asset, _ = _file_asset(Path(tempfile.mkdtemp()))
    changed = replace(
        asset,
        files=(AssetFile(binding="root", path="gpqa_diamond.csv", size=1, sha256="b" * 64),),
    )
    assert changed.manifest_sha256() != asset.manifest_sha256()


def test_check_reports_ready_with_bindings_override(tmp_path):
    asset, _ = _file_asset(tmp_path)
    report = check_asset(asset, runner=FakeRunner())
    assert report["state"] == "ready"
    assert report["problems"] == []
    assert report["bindings"] == {"root": str(tmp_path / "gpqa")}
    assert report["files"][0]["state"] == "ok"


def test_check_reports_missing_and_digest_mismatch(tmp_path):
    asset, _ = _file_asset(tmp_path)
    (tmp_path / "gpqa" / "gpqa_diamond.csv").write_bytes(b"tampered")
    report = check_asset(asset, runner=FakeRunner())
    assert report["state"] == "not_ready"
    assert [item["kind"] for item in report["problems"]] == ["file_digest_mismatch"]

    (tmp_path / "gpqa" / "gpqa_diamond.csv").unlink()
    report = check_asset(asset, runner=FakeRunner())
    assert [item["kind"] for item in report["problems"]] == ["file_missing"]


def test_check_rejects_arch_without_case_artifacts(tmp_path):
    asset = get_asset("ais_bench", "harbor_agent", "deepswe", "0b9fabb")
    with pytest.raises(ContractError) as excinfo:
        check_asset(
            asset,
            {"tasks": str(tmp_path)},
            arch="aarch64",
            runner=FakeRunner(),
        )
    assert excinfo.value.code is ErrorCode.ARCH_UNSUPPORTED
    assert excinfo.value.details["supported"] == ["x86_64"]


def test_check_reports_missing_case_images(tmp_path):
    cases = (
        CaseImage("case-1", "registry/case:1", DIGEST),
        CaseImage("case-2", "registry/case:2", "sha256:" + "b" * 64),
    )
    asset = _case_asset(tmp_path, cases)
    report = check_asset(
        asset,
        runner=FakeRunner({"registry/case:1": DIGEST, "registry/case:2": None}),
    )
    assert report["state"] == "not_ready"
    assert [item["case_id"] for item in report["cases"]["missing"]] == ["case-2"]
    assert report["cases"]["verified"] == 1
    assert report["problems"][0]["kind"] == "case_image_missing"
    assert report["problems"][0]["expected"] == "sha256:" + "b" * 64


def test_check_reports_docker_unavailable(tmp_path):
    cases = (CaseImage("case-1", "registry/case:1", DIGEST),)
    asset = _case_asset(tmp_path, cases)
    report = check_asset(asset, runner=FakeRunner(docker_ok=False))
    assert report["state"] == "not_ready"
    assert report["problems"][0]["kind"] == "docker_unavailable"


def test_check_uses_private_daemon_socket(tmp_path):
    cases = (CaseImage("case-1", "registry/case:1", DIGEST),)
    asset = _case_asset(tmp_path, cases)
    runner = FakeRunner({"registry/case:1": DIGEST})
    report = check_asset(
        asset,
        runner=runner,
        docker=("docker", "-H", "unix:///run/user/1000/daemon.sock"),
    )
    assert report["state"] == "ready"
    assert runner.calls[0][:3] == ["docker", "-H", "unix:///run/user/1000/daemon.sock"]


def test_prepare_writes_marker_then_skips_then_reprepares_with_force(tmp_path):
    asset, _ = _file_asset(tmp_path)
    runner = FakeRunner()

    first = prepare_asset(asset, runner=runner)
    assert first["action"] == "prepared"
    assert first["downloaded_bytes"] == 0
    marker = tmp_path / "gpqa" / ASSET_MARKER
    assert marker.is_file()
    stored = json.loads(marker.read_text(encoding="utf-8"))
    assert stored["manifest_sha256"] == asset.manifest_sha256()

    second = prepare_asset(asset, runner=runner)
    assert second["action"] == "skipped"
    assert second["downloaded_bytes"] == 0

    forced = prepare_asset(asset, runner=runner, force=True)
    assert forced["action"] == "reprepared"
    assert forced["cases"]["total"] == 0


def test_prepare_rejects_not_ready_asset(tmp_path):
    asset, _ = _file_asset(tmp_path)
    (tmp_path / "gpqa" / "gpqa_diamond.csv").unlink()
    with pytest.raises(ContractError) as excinfo:
        prepare_asset(asset, runner=FakeRunner())
    assert excinfo.value.code is ErrorCode.ASSET_MISSING
    assert excinfo.value.details["problems"][0]["kind"] == "file_missing"
    assert excinfo.value.exit_code == 3


def test_unavailable_asset_reports_reason(tmp_path):
    asset = get_asset("ais_bench", "harbor_agent", "automation_bench")
    with pytest.raises(ContractError) as excinfo:
        check_asset(asset, {"tasks": str(tmp_path)}, runner=FakeRunner())
    assert excinfo.value.code is ErrorCode.ASSET_MISSING
    assert "未登记可用来源" in excinfo.value.message


def test_unknown_dataset_and_version_are_rejected():
    with pytest.raises(ContractError) as excinfo:
        get_asset("ais_bench", "llm_accuracy", "squad")
    assert excinfo.value.code is ErrorCode.ASSET_MISSING
    assert "ais_bench/llm_accuracy/gpqa@smoke-v1" in excinfo.value.details["known"]

    with pytest.raises(ContractError) as excinfo:
        get_asset("ais_bench", "llm_accuracy", "gpqa", "v9")
    assert excinfo.value.details["known"] == ["smoke-v1"]


def test_parse_asset_ref_and_binding_overrides(tmp_path):
    assert parse_asset_ref("ais_bench/llm_accuracy/gpqa@smoke-v1") == (
        "ais_bench",
        "llm_accuracy",
        "gpqa",
        "smoke-v1",
    )
    assert parse_asset_ref("ais_bench/llm_accuracy/gpqa")[3] is None
    with pytest.raises(ContractError):
        parse_asset_ref("gpqa@smoke-v1")

    asset = get_asset("ais_bench", "llm_accuracy", "gpqa")
    with pytest.raises(ContractError) as excinfo:
        resolve_bindings(asset, {"unknown": str(tmp_path)})
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST
    assert resolve_bindings(asset, {"root": str(tmp_path)}) == {"root": str(tmp_path)}


def test_cli_assets_list_check_and_prepare(tmp_path, capsys, monkeypatch):
    asset, _ = _file_asset(tmp_path)
    monkeypatch.setattr(
        cli,
        "list_assets",
        lambda tool=None, scenario=None: (asset,),
    )
    monkeypatch.setattr(
        cli,
        "get_asset",
        lambda tool, scenario, key, version=None: asset,
    )

    assert cli.main(["assets", "list"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["data"]["assets"][0]["dataset_key"] == "gpqa"

    assert cli.main(
        [
            "assets",
            "check",
            "--dataset",
            "ais_bench/llm_accuracy/gpqa@test-v1",
            "--bind",
            f"root={tmp_path / 'gpqa'}",
        ]
    ) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["data"]["state"] == "ready"

    assert cli.main(
        [
            "assets",
            "prepare",
            "--dataset",
            "ais_bench/llm_accuracy/gpqa@test-v1",
            "--bind",
            f"root={tmp_path / 'gpqa'}",
        ]
    ) == 0
    prepared = json.loads(capsys.readouterr().out)
    assert prepared["data"]["action"] == "prepared"


def test_cli_assets_rejects_bad_bind(capsys, monkeypatch):
    asset, _ = _file_asset(Path(tempfile.mkdtemp()))
    monkeypatch.setattr(
        cli,
        "get_asset",
        lambda tool, scenario, key, version=None: asset,
    )
    code = cli.main(
        ["assets", "check", "--dataset", "ais_bench/llm_accuracy/gpqa@test-v1", "--bind", "broken"]
    )
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "invalid_request"
