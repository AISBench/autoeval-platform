import json

import pytest

from autoeval_planner.errors import LibraryError
from autoeval_planner.library.db import Library
from autoeval_planner.library.importer import detect_source, import_source


def _write_predictions(tmp_path, dataset_abbr="GPQA_diamond", rows=None):
    run_dir = tmp_path / "gpqa_run" / "20260101_000000"
    predictions = run_dir / "predictions" / "vllm-api-general-chat"
    predictions.mkdir(parents=True)
    rows = rows or [
        {
            "data_abbr": dataset_abbr,
            "id": 1,
            "success": True,
            "start_time": "2026-01-01T00:00:00+00:00",
            "end_time": "2026-01-01T00:00:02+00:00",
            "input_tokens": 100,
            "output_tokens": 200,
        },
        {
            "data_abbr": dataset_abbr,
            "id": 2,
            "success": False,
            "start_time": "2026-01-01T00:00:03+00:00",
            "end_time": "2026-01-01T00:00:05+00:00",
            "input_tokens": 50,
            "output_tokens": 300,
        },
    ]
    path = predictions / f"{dataset_abbr}.jsonl"
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return run_dir


def test_detect_ais_bench_run(tmp_path):
    run_dir = _write_predictions(tmp_path)
    info = detect_source(run_dir)
    assert info.kind == "ais_bench_run"
    assert info.run_id == "gpqa_run_20260101_000000"


def test_import_run_registers_dataset_and_is_idempotent(tmp_path):
    run_dir = _write_predictions(tmp_path)
    db_path = tmp_path / "library.sqlite3"

    with Library(db_path) as library:
        summary = import_source(
            library,
            run_dir,
            task_type="ais_bench/llm_accuracy",
            alias="gpqa_gen_0_shot_cot_chat_prompt",
            observed_concurrency=8,
            decode_tps=1000.0,
        )
        assert summary.datasets[0].dataset_key == "GPQA_diamond"
        assert summary.datasets[0].case_count == 2
        assert summary.datasets[0].input_tokens_total == 150
        assert summary.datasets[0].output_tokens_total == 500
        assert summary.datasets[0].error_cases == 1

        assert (
            library.lookup_alias("gpqa_gen_0_shot_cot_chat_prompt", "ais_bench/llm_accuracy")
            == "GPQA_diamond"
        )
        cases = library.load_cases("GPQA_diamond")
        assert len(cases) == 2
        # 200 tokens * 8 / 1000 = 1.6s，实测 2s，剩余 0.4s 计入 overhead
        assert abs(cases[0]["overhead_sec"] - 0.4) < 1e-6

        import_source(
            library,
            run_dir,
            task_type="ais_bench/llm_accuracy",
            alias="gpqa_gen_0_shot_cot_chat_prompt",
            observed_concurrency=8,
            decode_tps=1000.0,
        )
        assert library.count_cases("GPQA_diamond") == 2

        datasets = library.list_datasets()
        assert len(datasets) == 1
        assert datasets[0].run_count == 1
        assert datasets[0].aliases == (
            "GPQA_diamond",
            "gpqa_gen_0_shot_cot_chat_prompt",
        )


def test_import_unified_result(tmp_path):
    path = tmp_path / "run" / "unified_result.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tool": "ais_bench",
                "subcommand": "harbor_agent",
                "case_count": 1,
                "cases": [
                    {
                        "case_id": "task-1",
                        "attempt": 1,
                        "status": "success",
                        "duration_sec": 120.0,
                        "input_tokens": 5000,
                        "output_tokens": 800,
                        "started_at": "2026-01-01T00:00:00+00:00",
                        "finished_at": "2026-01-01T00:02:00+00:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    db_path = tmp_path / "library.sqlite3"

    with Library(db_path) as library:
        summary = import_source(
            library,
            path,
            task_type="ais_bench/harbor_agent",
            alias="harbor_deepswe-v1.1",
        )
        assert summary.source_type == "unified_result"
        assert summary.datasets[0].dataset_key == "harbor_deepswe-v1.1"
        assert library.load_cases("harbor_deepswe-v1.1")[0]["output_tokens"] == 800


def test_profile_dedupes_case_ids_across_runs():
    from autoeval_planner.library.profile import profile_from_rows

    rows = [
        {
            "case_id": "a",
            "input_tokens": 100,
            "output_tokens": 1000,
            "overhead_sec": 0.0,
            "status": "success",
        },
        {
            "case_id": "a",
            "input_tokens": 300,
            "output_tokens": 3000,
            "overhead_sec": 60.0,
            "status": "success",
        },
        {
            "case_id": "b",
            "input_tokens": 200,
            "output_tokens": 2000,
            "overhead_sec": 30.0,
            "status": "success",
        },
    ]
    profile = profile_from_rows("d", "ais_bench/harbor_agent", rows, ["r1", "r2"])

    assert profile.case_count == 2
    assert profile.cases[0].output_tokens == 2000
    assert profile.cases[0].overhead_sec == 30.0


def test_import_harbor_run(tmp_path):
    run_dir = tmp_path / "deepswe_run" / "20260101_000000"
    details = run_dir / "results" / "mini-swe-agent" / "harbor_deepswe" / "details"
    for index, status in enumerate(["ok", "failed"]):
        trial = details / f"task-{index}__abc"
        trial.mkdir(parents=True)
        payload = {
            "task_name": f"task-{index}",
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:10:00+00:00",
            "agent_result": {"n_input_tokens": 1000, "n_output_tokens": 100},
            "step_results": [{"agent_result": {"n_input_tokens": 500, "n_output_tokens": 50}}],
            "exception_info": None if status == "ok" else {"exception_type": "RuntimeError"},
        }
        (trial / "result.json").write_text(json.dumps(payload), encoding="utf-8")

    db_path = tmp_path / "library.sqlite3"
    with Library(db_path) as library:
        summary = import_source(
            library,
            run_dir,
            task_type="ais_bench/harbor_agent",
            alias="harbor_deepswe-v1.1",
            observed_concurrency=16,
            decode_tps=2300.0,
        )
        assert summary.source_type == "harbor_run"
        assert summary.datasets[0].case_count == 2
        assert summary.datasets[0].input_tokens_total == 3000
        assert summary.datasets[0].output_tokens_total == 300
        assert summary.datasets[0].error_cases == 1
        assert (
            library.lookup_alias("harbor_deepswe-v1.1", "ais_bench/harbor_agent")
            == "harbor_deepswe"
        )

        cases = library.load_cases("harbor_deepswe")
        assert {case["status"] for case in cases} == {"success", "failed"}
        assert cases[0]["duration_sec"] == 600.0
        # 150 tokens * 16 / 2300 ≈ 1.04s，剩余 598.96s 计入 overhead
        assert cases[0]["overhead_sec"] > 590


def test_mixed_timezone_duration_is_missing_with_warning(tmp_path):
    run_dir = _write_predictions(
        tmp_path,
        rows=[
            {
                "data_abbr": "GPQA_diamond",
                "id": 1,
                "success": True,
                "start_time": "2026-01-01T00:00:00+00:00",
                "end_time": "2026-01-01T00:00:02+00:00",
                "input_tokens": 100,
                "output_tokens": 200,
            },
            {
                "data_abbr": "GPQA_diamond",
                "id": 2,
                "success": True,
                "start_time": "2026-01-01T00:00:00",
                "end_time": "2026-01-01T00:00:01Z",
                "input_tokens": 100,
                "output_tokens": 200,
            },
        ],
    )
    with Library(tmp_path / "library.sqlite3") as library:
        summary = import_source(
            library,
            run_dir,
            task_type="ais_bench/llm_accuracy",
            observed_concurrency=8,
            decode_tps=1000.0,
        )
        assert summary.datasets[0].case_count == 2
        assert any("时区格式不一致" in warning for warning in summary.warnings)
        cases = {case["case_id"]: case for case in library.load_cases("GPQA_diamond")}
        assert cases["1"]["duration_sec"] == 2.0
        assert cases["2"]["duration_sec"] is None
        assert cases["2"]["overhead_sec"] == 0.0


def test_invalid_token_value_is_skipped_with_single_warning(tmp_path):
    rows = [
        {
            "data_abbr": "GPQA_diamond",
            "id": 1,
            "start_time": "2026-01-01T00:00:00+00:00",
            "end_time": "2026-01-01T00:00:02+00:00",
            "input_tokens": 100,
            "output_tokens": 200,
        },
        {
            "data_abbr": "GPQA_diamond",
            "id": 2,
            "start_time": "2026-01-01T00:00:00+00:00",
            "end_time": "2026-01-01T00:00:02+00:00",
            "input_tokens": 100,
            "output_tokens": "N/A",
        },
        {
            "data_abbr": "GPQA_diamond",
            "id": 3,
            "start_time": "2026-01-01T00:00:00+00:00",
            "end_time": "2026-01-01T00:00:02+00:00",
            "input_tokens": 50,
            "output_tokens": 300,
        },
    ]
    run_dir = _write_predictions(tmp_path, rows=rows)
    with Library(tmp_path / "library.sqlite3") as library:
        summary = import_source(library, run_dir, task_type="ais_bench/llm_accuracy")
        assert summary.datasets[0].case_count == 2
        assert summary.datasets[0].output_tokens_total == 500
        assert summary.warnings == ["GPQA_diamond.jsonl: 跳过 1 行无效/缺少 token 的记录"]
        assert library.count_cases("GPQA_diamond") == 2


def test_unified_result_numeric_zero_case_id_is_preserved(tmp_path):
    path = tmp_path / "run" / "unified_result.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "cases": [
                    {
                        "case_id": "first",
                        "attempt": 1,
                        "duration_sec": 1.0,
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "status": "success",
                    },
                    {
                        "case_id": 0,
                        "trial_name": "ignored",
                        "attempt": 1,
                        "duration_sec": 1.0,
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "status": "success",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    with Library(tmp_path / "library.sqlite3") as library:
        import_source(
            library,
            path,
            task_type="ais_bench/harbor_agent",
            alias="unified_test",
        )
        cases = library.load_cases("unified_test")
        assert {case["case_id"] for case in cases} == {"first", "0"}


def test_predictions_stream_keeps_unicode_line_separators(tmp_path):
    rows = [
        {
            "data_abbr": "GPQA_diamond",
            "id": 1,
            "prompt": "line1\u2028line2\u2029line3",
            "start_time": "2026-01-01T00:00:00+00:00",
            "end_time": "2026-01-01T00:00:02+00:00",
            "input_tokens": 100,
            "output_tokens": 200,
        }
    ]
    run_dir = _write_predictions(tmp_path, rows=rows)
    with Library(tmp_path / "library.sqlite3") as library:
        summary = import_source(library, run_dir, task_type="ais_bench/llm_accuracy")
        assert summary.datasets[0].case_count == 1
        assert summary.warnings == []


def test_dry_run_does_not_write(tmp_path):
    run_dir = _write_predictions(tmp_path)
    db_path = tmp_path / "library.sqlite3"

    with Library(db_path) as library:
        import_source(
            library,
            run_dir,
            task_type="ais_bench/llm_accuracy",
            dry_run=True,
        )
        assert library.list_datasets() == []


def _unified_result(path, cases):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": 1, "cases": cases}),
        encoding="utf-8",
    )
    return path


def _seed_library(library, tmp_path, *, task_type="ais_bench/harbor_agent"):
    run_dir = _write_predictions(tmp_path)
    import_source(
        library,
        run_dir,
        task_type=task_type,
        alias="shared-alias",
    )


def _assert_seeded_state(library, *, task_type="ais_bench/harbor_agent"):
    assert library.lookup_alias("shared-alias", task_type) == "GPQA_diamond"
    datasets = library.list_datasets()
    assert [dataset.dataset_key for dataset in datasets] == ["GPQA_diamond"]
    assert datasets[0].run_count == 1
    assert library.count_cases("GPQA_diamond") == 2


@pytest.mark.parametrize(
    "invalid",
    [
        {"output_tokens": "N/A"},
        {"input_tokens": -1},
        {"attempt": "N/A"},
        {"attempt": 0},
    ],
)
def test_unified_result_invalid_record_is_skipped_with_single_warning(tmp_path, invalid):
    valid = {
        "case_id": "first",
        "attempt": 1,
        "duration_sec": 1.0,
        "input_tokens": 10,
        "output_tokens": 5,
        "status": "success",
    }
    path = _unified_result(
        tmp_path / "run" / "unified_result.json",
        [
            valid,
            {**valid, "case_id": "bad", **invalid},
            {**valid, "case_id": "last", "output_tokens": 7},
        ],
    )
    with Library(tmp_path / "library.sqlite3") as library:
        summary = import_source(
            library,
            path,
            task_type="ais_bench/harbor_agent",
            alias="unified_invalid",
        )
        assert summary.datasets[0].case_count == 2
        assert summary.datasets[0].input_tokens_total == 20
        assert summary.datasets[0].output_tokens_total == 12
        assert summary.warnings == ["unified_result.json: 跳过 1 条无效 token/attempt 的记录"]
        assert library.count_cases("unified_invalid") == 2


def test_unified_result_invalid_duration_is_missing_with_warning(tmp_path):
    base = {"case_id": "case", "attempt": 1, "input_tokens": 10, "output_tokens": 5}
    path = _unified_result(
        tmp_path / "run" / "unified_result.json",
        [
            {**base, "case_id": "ok", "duration_sec": "2.5"},
            {**base, "case_id": "text", "duration_sec": "N/A"},
            {**base, "case_id": "negative", "duration_sec": -3},
        ],
    )
    with Library(tmp_path / "library.sqlite3") as library:
        summary = import_source(library, path, task_type="ais_bench/harbor_agent")
        assert summary.datasets[0].case_count == 3
        assert summary.warnings == ["unified_result.json: 2 条记录的耗时无效，已按缺失时长处理"]
        cases = {case["case_id"]: case for case in library.load_cases("run")}
        assert cases["ok"]["duration_sec"] == 2.5
        assert cases["text"]["duration_sec"] is None
        assert cases["negative"]["duration_sec"] is None


@pytest.mark.parametrize(
    "cases",
    [
        [],
        [{"case_id": "bad", "output_tokens": "N/A"}],
        [{"case_id": "bad", "attempt": "N/A"}],
    ],
)
def test_unified_result_without_valid_cases_raises_without_writing(tmp_path, cases):
    task_type = "ais_bench/harbor_agent"
    path = _unified_result(tmp_path / "empty" / "unified_result.json", cases)
    with Library(tmp_path / "library.sqlite3") as library:
        _seed_library(library, tmp_path / "seed", task_type=task_type)
        with pytest.raises(LibraryError, match="未解析到任何 case"):
            import_source(
                library,
                path,
                task_type=task_type,
                alias="shared-alias",
            )
        _assert_seeded_state(library, task_type=task_type)


@pytest.mark.parametrize("corrupt", [False, True])
def test_harbor_run_without_valid_trials_raises_without_writing(tmp_path, corrupt):
    task_type = "ais_bench/harbor_agent"
    run_dir = tmp_path / "empty_harbor" / "20260101_000000"
    details = run_dir / "results" / "mini-swe-agent" / "harbor_deepswe" / "details"
    for trial in ("task-1", "task-2"):
        trial_dir = details / trial
        trial_dir.mkdir(parents=True)
        if corrupt:
            (trial_dir / "result.json").write_text("{broken", encoding="utf-8")
    with Library(tmp_path / "library.sqlite3") as library:
        _seed_library(library, tmp_path / "seed", task_type=task_type)
        with pytest.raises(LibraryError, match="未解析到任何 case"):
            import_source(
                library,
                run_dir,
                task_type=task_type,
                alias="shared-alias",
            )
        _assert_seeded_state(library, task_type=task_type)


def test_harbor_run_skips_empty_dataset_and_keeps_valid_one(tmp_path):
    run_dir = tmp_path / "mixed_harbor" / "20260101_000000"
    results = run_dir / "results" / "mini-swe-agent"
    empty_details = results / "empty_dataset" / "details"
    (empty_details / "task-missing").mkdir(parents=True)
    valid_details = results / "valid_dataset" / "details"
    valid_trial = valid_details / "task-1"
    valid_trial.mkdir(parents=True)
    (valid_trial / "result.json").write_text(
        json.dumps(
            {
                "task_name": "task-1",
                "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
            }
        ),
        encoding="utf-8",
    )
    with Library(tmp_path / "library.sqlite3") as library:
        summary = import_source(
            library,
            run_dir,
            task_type="ais_bench/harbor_agent",
        )
        assert [item.dataset_key for item in summary.datasets] == ["valid_dataset"]
        assert [dataset.dataset_key for dataset in library.list_datasets()] == ["valid_dataset"]
        assert library.count_cases("empty_dataset") == 0
