"""Planner contracts and scheduling tests; all model data here is artificial."""

import copy
import sys
from types import SimpleNamespace

import pytest

from autoeval.planning import selection_identity
from autoeval.planning.planning_engine import (
    calculate,
)
from autoeval_runtime.planning_runtime import check_accuracy_mounts


def inputs():
    return {
        "target": {"base_url": "https://fixture.invalid", "model": "TEST-no-model"},
        "dataset_concurrency": 1,
        "runs": 4,
        "seed": 42,
        "tasks": [
            {
                "task_id": "gpqa",
                "dataset": "GPQA",
                "attempts": 1,
                "concurrency": 2,
                "samples": [{"sample_id": "0"}, {"sample_id": "1"}],
                "compilation": {
                    "config": {
                        "tool": "ais_bench",
                        "subcommand": "llm_accuracy",
                        "params": {"datasets": ["fixture_gpqa"], "batch_size": 2},
                    },
                    "locked_fields": {},
                },
            }
        ],
    }


@pytest.mark.parametrize("recommend", [False, True])
def test_repeated_dataset_estimate_uses_all_copies_and_shared_parameters(tmp_path, recommend):
    data = inputs()
    data["tasks"][0]["repeat_count"] = 3
    data["dataset_concurrency"] = 2
    report = calculate(
        data, {"decode_tps": 100, "max_concurrency": 4}, None, [], tmp_path, recommend=recommend
    )
    assert report["plan"]["dataset_order"] == ["gpqa"]
    assert [row["repeat_index"] for row in report["tasks"]] == [1, 2, 3]
    assert len({row["task_id"] for row in report["tasks"]}) == 3
    assert len(set(report["plan"]["case_concurrency"].values())) == 1
    assert len(report["plan"]["timeline"]) == 3
    if recommend:
        assert 1 <= report["plan"]["dataset_concurrency"] <= 3
    else:
        assert report["plan"]["dataset_concurrency"] == 2


def test_preflight_selection_tracks_compilation_manifest_and_profile():
    data = inputs()
    data["tasks"][0].update(
        compilation_id="compilation", manifest_id="manifest", profile_sha256="profile"
    )
    snapshot = copy.deepcopy(data)
    snapshot["dataset_concurrency"] = 4
    snapshot["tasks"][0]["concurrency"] = 6
    snapshot["tasks"][0]["repeat_count"] = 3
    snapshot["tasks"].reverse()
    assert selection_identity(snapshot) == selection_identity(data)
    for field in ("compilation_id", "compilation_sha256", "manifest_id", "manifest_sha256", "profile_sha256"):
        changed = copy.deepcopy(data)
        changed["tasks"][0][field] = "changed"
        assert selection_identity(changed) != selection_identity(data)


@pytest.mark.parametrize("dataset,filename", [("GPQA", "cases.csv"), ("MMMU-Pro", "cases.tsv")])
def test_accuracy_checks_actual_file_and_selected_range(tmp_path, monkeypatch, dataset, filename):
    config = SimpleNamespace(module="dataset_config", variable="rows")
    monkeypatch.setitem(
        sys.modules,
        "autoeval_adaptor.discovery",
        SimpleNamespace(resolve_dataset=lambda root, name: config),
    )
    monkeypatch.setitem(
        sys.modules, "autoeval_adaptor.errors", SimpleNamespace(DiscoveryError=ValueError)
    )
    utils = tmp_path / "ais_bench" / "benchmark" / "datasets" / "utils"
    utils.mkdir(parents=True)
    (utils / "datasets.py").write_text("def get_data_path(path): return path\n")
    mounted = tmp_path / "read-only-data"
    mounted.mkdir()
    delimiter = "\t" if filename.endswith(".tsv") else ","
    (mounted / filename).write_text("question,answer\none,yes\ntwo,no\n".replace(",", delimiter))
    (tmp_path / "dataset_config.py").write_text(
        "rows = " + repr([{"path": str(mounted), "name": filename}])
    )
    params = {
        "ais_bench_root": str(tmp_path),
        "datasets": ["sample"],
        "dataset_test_range": "[1:2]",
    }
    assert check_accuracy_mounts(params, [str(mounted)])
    assert not check_accuracy_mounts(params, [str(utils)])
    assert not check_accuracy_mounts({**params, "dataset_test_range": "[1:3]"}, [str(mounted)])

    from autoeval_runtime.planning_runtime import inspect_dataset

    monkeypatch.setattr("autoeval_runtime.planning_runtime.tool_available", lambda _: ("fixed", [], []))
    task = {
        "task_id": dataset,
        "dataset": dataset,
        "tool": {"revision": "fixed"},
        "compilation": {
            "runtime_config": {"datasets_dir": str(mounted)},
            "config": {"subcommand": "llm_accuracy", "params": params},
        },
    }
    assert not inspect_dataset(task, networks=None, validated={dataset})["blocking_reasons"]
    (mounted / filename).unlink()
    assert inspect_dataset(task, networks=None, validated={dataset})["blocking_reasons"] == [
        "dataset_mount_content_mismatch"
    ]
