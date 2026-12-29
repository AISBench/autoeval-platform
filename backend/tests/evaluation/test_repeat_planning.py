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


def test_pier_planning_is_explicitly_disabled(tmp_path):
    from autoeval.planning.planning_engine import planning_blocker

    data = inputs()
    data["tasks"][0]["compilation"]["config"] = {
        "tool": "pier",
        "subcommand": "pier_agent",
        "params": {"path": "/data/pier/tasks", "n_concurrent": 1},
    }
    assert planning_blocker(data) and "暂不支持" in planning_blocker(data)
    with pytest.raises(ValueError, match="暂不支持"):
        calculate(data, {"decode_tps": 100, "max_concurrency": 4}, None, [], tmp_path)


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


def test_planner_library_keeps_repeated_samples_separate(tmp_path):
    from autoeval_planner.library.db import Library

    from autoeval.planning.planning_engine import import_history

    observation = {
        "run_id": "a5f7a5a1-16ed-42f6-843a-f67180e2a147",
        "dataset": "GPQA",
        "sample_id": "same",
        "attempt": 1,
        "state": "succeeded",
        "metadata": {"input_tokens": 100, "output_tokens": 20},
        "finished_at": "2026-12-16T00:00:00Z",
    }
    with Library(tmp_path / "history.sqlite3") as library:
        import_history(library, [observation, {**observation, "repeat_index": 2}])
        assert library.count_cases("GPQA") == 2


def test_budget_requires_explicit_repeat_authorization():
    from autoeval.billing.transport import authorized_scope
    from autoeval.evaluation.repetitions import expand_tasks

    task = inputs()["tasks"][0]
    task.update(concurrency=24, subset_scope="full", repeat_count=3)
    tasks = list(expand_tasks([task]))
    snapshot = {"execution_origin": "real", "inputs": {"tasks": tasks}}
    single = {"expected_scope": {"GPQA": 2}}
    grant = {**single, "expected_repeat_counts": {"GPQA": 3}}
    assert authorized_scope({"expected_scope": {"GPQA": 6}}, snapshot)
    assert authorized_scope(grant, snapshot)
    assert not authorized_scope(single, snapshot)
    for invalid in (None, {}, {"GPQA": 2}, {"GPQA": True}, {"GPQA": 3, "other": 1}):
        assert not authorized_scope({**single, "expected_repeat_counts": invalid}, snapshot)
    tasks[0]["samples"].append(tasks[1]["samples"].pop())
    assert not authorized_scope(grant, snapshot)
    snapshot["inputs"]["tasks"] = tasks[2:]
    assert authorized_scope(single, snapshot)
