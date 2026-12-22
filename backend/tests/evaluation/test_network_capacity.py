"""Harbor 网络容量自动检测测试。"""

from __future__ import annotations

import json
import subprocess

from autoeval_runtime import planning_runtime


def test_network_capacity_from_docker_default_address_pools():
    assert planning_runtime.network_capacity_from_pools(
        [{"Base": "10.100.0.0/16", "Size": 24}]
    ) == 256
    assert planning_runtime.network_capacity_from_pools(
        [
            {"Base": "172.16.0.0/12", "Size": 16},
            {"Base": "10.0.0.0/8", "Size": 24},
        ]
    ) == 16 + 65536
    assert planning_runtime.network_capacity_from_pools(
        [{"Base": "bad", "Size": 24}, {"Base": "10.0.0.0/8", "Size": 4}, None]
    ) == 0


def test_docker_network_capacity_reads_docker_info(monkeypatch):
    monkeypatch.delenv("AE_HARBOR_NETWORK_CAPACITY", raising=False)
    payload = {"DefaultAddressPools": [{"Base": "10.100.0.0/16", "Size": 24}]}
    monkeypatch.setattr(
        planning_runtime.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, json.dumps(payload).encode(), b""
        ),
    )
    assert planning_runtime.docker_network_capacity() == 256


def test_docker_network_capacity_env_override(monkeypatch):
    monkeypatch.setenv("AE_HARBOR_NETWORK_CAPACITY", "512")
    assert planning_runtime.docker_network_capacity() == 512


def test_docker_network_capacity_falls_back_when_unknown(monkeypatch):
    monkeypatch.delenv("AE_HARBOR_NETWORK_CAPACITY", raising=False)
    monkeypatch.setattr(
        planning_runtime.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, json.dumps({"DefaultAddressPools": []}).encode(), b""
        ),
    )
    assert planning_runtime.docker_network_capacity() == planning_runtime.DEFAULT_NETWORK_CAPACITY

    monkeypatch.setattr(
        planning_runtime.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, b"", b"error"),
    )
    assert planning_runtime.docker_network_capacity() == planning_runtime.DEFAULT_NETWORK_CAPACITY

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 10)

    monkeypatch.setattr(planning_runtime.subprocess, "run", timeout)
    assert planning_runtime.docker_network_capacity() == planning_runtime.DEFAULT_NETWORK_CAPACITY


def test_external_network_count_excludes_predefined_networks():
    assert planning_runtime.external_network_count(
        ["bridge", "host", "none", "pier-net", "pier-net", ""]
    ) == 1
    assert planning_runtime.external_network_count(["bridge", "host", "none"]) == 0
