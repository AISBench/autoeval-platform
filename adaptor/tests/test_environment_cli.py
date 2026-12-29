"""``autoeval-environment`` CLI 契约测试：成功、失败与 stdout/stderr 分离。"""

from __future__ import annotations

import json

from autoeval_adaptor.environment import PROTOCOL
from autoeval_adaptor.environment import cli
from autoeval_adaptor.environment.cli import main
from autoeval_adaptor.environment.scenarios import SCENARIOS, get_scenario

HEX_A = "a" * 64
IMAGE_ID = f"autoeval/ais_bench-harbor_agent:v3.1-x86_64@sha256:{HEX_A}"


def _stdout_payload(capsys) -> dict:
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1, f"stdout 只能有一份 JSON，实际: {lines}"
    payload = json.loads(lines[0])
    assert payload["protocol"] == PROTOCOL
    return payload | {"_stderr": captured.err}


def test_handshake_success(capsys):
    assert main(["handshake"]) == 0
    payload = _stdout_payload(capsys)
    assert payload["ok"] is True
    assert payload["data"]["protocols"] == [PROTOCOL]
    assert "ais_bench/llm_accuracy" in payload["data"]["scenarios"]
    assert payload["_stderr"] == ""


def test_describe_success_keeps_stdout_clean(capsys):
    assert main(
        [
            "describe",
            "--tool",
            "ais_bench",
            "--scenario",
            "llm_accuracy",
            "--arch",
            "amd64",
        ]
    ) == 0
    payload = _stdout_payload(capsys)
    assert payload["ok"] is True
    assert payload["warnings"] == []
    data = payload["data"]
    assert data["scenario"]["key"] == "ais_bench/llm_accuracy"
    assert data["runtime"]["arch"] == "x86_64"
    assert data["runtime"]["image"].endswith("-x86_64")
    assert "image_id" in data["required_identity_fields"]
    assert payload["_stderr"] == ""


def test_unknown_scenario_fails_with_json_and_stderr(capsys):
    code = main(["describe", "--tool", "ais_bench", "--scenario", "nope", "--arch", "x86_64"])
    payload = _stdout_payload(capsys)
    assert code == 2
    assert payload["ok"] is False
    assert payload["error"]["code"] == "scenario_unknown"
    assert "[environment]" in payload["_stderr"]


def test_unsupported_arch_failure(monkeypatch, capsys):
    scenario = get_scenario("ais_bench", "llm_accuracy")
    monkeypatch.setitem(
        SCENARIOS,
        ("ais_bench", "llm_accuracy"),
        type(scenario)(**{**scenario.__dict__, "architectures": ("x86_64",)}),
    )
    code = main(
        ["describe", "--tool", "ais_bench", "--scenario", "llm_accuracy", "--arch", "aarch64"]
    )
    payload = _stdout_payload(capsys)
    assert code == 2
    assert payload["error"]["code"] == "arch_unsupported"
    assert payload["error"]["details"]["supported"] == ["x86_64"]


def test_unsupported_protocol_failure(capsys):
    code = main(["--protocol", "autoeval.environment.v2", "handshake"])
    payload = _stdout_payload(capsys)
    assert code == 2
    assert payload["ok"] is False
    assert payload["error"]["code"] == "protocol_unsupported"
    assert payload["_stderr"].startswith("[environment]")


def test_scenarios_listing(capsys):
    assert main(["scenarios", "--tool", "ais_bench"]) == 0
    payload = _stdout_payload(capsys)
    keys = [item["key"] for item in payload["data"]["scenarios"]]
    assert keys == ["ais_bench/harbor_agent", "ais_bench/llm_accuracy"]


def test_env_import_emits_receipt(monkeypatch, tmp_path, capsys):
    seen = {}

    def fake_import(archive, image_id, manifest_sha256=None):
        seen.update(archive=str(archive), image_id=image_id, manifest_sha256=manifest_sha256)
        return {"image_id": image_id, "loaded": True, "archive_sha256": HEX_A}

    monkeypatch.setattr(cli, "import_image", fake_import)
    assert main(["env", "import", "--archive", str(tmp_path / "image.tar.zst"), "--image-id", IMAGE_ID]) == 0
    payload = _stdout_payload(capsys)
    assert payload["ok"] is True
    assert payload["data"]["loaded"] is True
    assert seen["image_id"] == IMAGE_ID
    assert payload["_stderr"] == ""


def test_env_inspect_passes_read_only_extractor(monkeypatch, capsys):
    captured = {}

    def fake_check(image_id, *, host_assets=None, extractor="unset", manifest_sha256=None):
        captured.update(image_id=image_id, host_assets=host_assets, extractor=extractor)
        return {"image_id": image_id, "present": True, "host_assets": None}

    monkeypatch.setattr(cli, "check_install", fake_check)
    assert main(["env", "inspect", "--image-id", IMAGE_ID]) == 0
    payload = _stdout_payload(capsys)
    assert payload["data"]["present"] is True
    assert captured["extractor"] is None
    assert captured["host_assets"] is None


def test_env_check_install_requires_complete_host_asset_args(capsys):
    code = main(
        [
            "env",
            "check-install",
            "--image-id",
            IMAGE_ID,
            "--asset-key",
            "mini-swe-agent",
        ]
    )
    payload = _stdout_payload(capsys)
    assert code == 2
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_request"
    assert "archive" in payload["error"]["details"]["missing"]


def test_release_verify_requires_trusted_public_key(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("AE_RELEASE_PUBLIC_KEY", raising=False)
    code = main(["release", "verify", "--release-dir", str(tmp_path)])
    payload = _stdout_payload(capsys)
    assert code == 2
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_request"
    assert "公钥" in payload["error"]["message"]
