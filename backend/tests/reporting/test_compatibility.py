"""Compatibility boundaries exercised through the runtime and reporting entry points."""

import asyncio
import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from autoeval.catalog import tokenizers
from autoeval.evaluation import task_monitor
from autoeval.evaluation.monitor_counts import report_quality
from autoeval.planning.planning_transport import runtime_files
from autoeval.reporting import process_supplements, reports
from autoeval.reporting.automation_projection import _pinned_history
from autoeval.reporting.report_integrity import verify_follow_up_cases
from autoeval.reporting.task_reports import checksum
from autoeval_runtime import job_tokenizer as job
from autoeval_runtime import planning_runtime as rt
from autoeval_runtime import process_observer as observer


def test_one_head_includes_published_lineages_and_asset_scope():
    config = Config()
    config.set_main_option("script_location", "migrations")
    scripts = ScriptDirectory.from_config(config)
    (head,) = scripts.get_heads()
    revisions = [r.revision for r in scripts.walk_revisions(head=head)]
    assert {"0066_merge_metrics_custom", "0064_job_route_events"} <= set(revisions)
    assert {"0063_merge_custom_asset", "0065_merge_metrics_planner"} <= set(revisions)
    assert revisions.count("0055_target_versions") == 1
    assert {"0061_merge_runtime_custom", "0062_merge_reviews_targets"} <= set(revisions)
    assert {"0063_merge_custom_reviews", "0061_asset_scope_targets"} <= set(revisions)


def test_unknown_revision_does_not_patch():
    from autoeval.catalog.adaptor_versions import EXECUTION_ADAPTORS, LEGACY_ADAPTOR

    assert set(rt.EXECUTION_ADAPTORS) == set(EXECUTION_ADAPTORS)
    for command in ("pier_agent", "harbor_agent", "llm_accuracy"):
        for revision in (None, "unknown", LEGACY_ADAPTOR):
            assert not rt.observe_process(revision, {"subcommand": command})
    assert not rt.observe_process(rt.ADAPTOR_REVISION, {"subcommand": "performance"})


def test_legacy_methods_keep_return_type_and_single_invocation():
    seen = []

    class Legacy:
        def _parse_usage(self, data, output):
            seen.append(data)
            return 7

        def generate(self, *, request):
            return request

        def get_prediction_result(self, output):
            return output

        def _execute_agent(self):
            return "sync"

    observer.observe_predictions(Legacy, Legacy, Legacy)
    observer.observe_harbor(Legacy, None, {}, pier=True)
    model = Legacy()
    assert model._parse_usage(8, None) == 7
    assert seen == [8]
    assert model.generate(request=9) == 9
    assert model._execute_agent() == "sync"


def test_async_keywords_and_failed_telemetry_are_transparent(monkeypatch):
    from autoeval_runtime import automation_events

    bad = Mock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(automation_events, "configured_tokenizer", bad)
    seen = []

    class Model:
        async def _parse_usage(self, data, output, *, final):
            return final

        async def generate(self, prompt, limit, output, *, fail):
            seen.append(prompt)
            if fail:
                raise TypeError("native failure")
            return limit

        def get_prediction_result(self, output):
            return {}

    observer.observe_predictions(Model, Model, Model)
    model = Model()
    output = NS()
    assert asyncio.run(model._parse_usage(data={}, output=output, final=True))
    assert asyncio.run(model.generate(prompt=1, limit=2, output=output, fail=False)) == 2
    with pytest.raises(TypeError, match="native failure"):
        asyncio.run(model.generate(3, 4, output, fail=True))
    assert seen == [1, 3]


@pytest.mark.parametrize("pier", [False, True])
def test_missing_trial_properties_do_not_break_execution(tmp_path, pier):
    calls = []

    class Trial:
        task = _task = NS(name="case")

        async def run(self, value):
            calls.append(value)
            return value

        _execute_agent = _run_agent_phase = run

    observer.observe_harbor(Trial, tmp_path, {"case": "case"}, pier=pier)
    obj = Trial()
    call = obj._execute_agent if pier else obj._run_agent_phase
    assert asyncio.run(call(42)) == 42
    assert calls == [42] and not list(tmp_path.iterdir())


def test_invalid_wheel_skips_only_optional_file(tmp_path, monkeypatch):
    wheel = tmp_path / job.WHEEL
    monkeypatch.setenv("AE_EXECUTOR_TOKENIZERS_WHEEL", str(wheel))
    assert job.WHEEL not in runtime_files()
    raw = b"x" * (4 * 1024 * 1024)
    monkeypatch.setattr(job, "WHEEL_SHA256", hashlib.sha256(raw).hexdigest())
    wheel.write_bytes(raw + b"trailing data")
    assert job.WHEEL not in runtime_files()
    monkeypatch.setattr(job, "WHEEL_SHA256", hashlib.sha256(wheel.read_bytes()).hexdigest())
    assert runtime_files()[job.WHEEL] == wheel.read_bytes()


def test_malformed_quality_preserves_other_valid_counts():
    metrics = {
        "attempt_error_rate": None,
        "case_timeout_rate": {"observed": 1},
        "case_failure_rate": {"numerator": 0, "observed": 1, "expected": 1},
    }
    body = {"datasets": [{"dataset_key": "x", "process_metrics": {"metrics": metrics}}]}
    (row,) = report_quality(NS(id="report"), body)
    assert list(row.counts) == ["case_failure_rate"]


@pytest.mark.parametrize("fault", ["counts", "stages", "no_identity", "matched"])
async def test_terminal_monitor_keeps_original_snapshot(monkeypatch, fault):
    run_id = uuid4()
    run = NS(state="completed", trigger_scope="local-operator:evaluation")
    body = {} if fault == "no_identity" else {"monitor_identity": {"task_name": "job"}}
    frozen = NS(canonical_body=body, sha256=checksum(body))
    latest = {
        "collection_status": "collected",
        "snapshot_kind": "final",
        "task_name": "job",
        "observed_at": "2026-01-01T00:00:00+00:00",
        "finish_count": 1,
    }
    binding = NS(identity={"child_id": "job", "dataset": "x"}, latest=latest, attempt=1)
    artifact = NS(
        collection_key="cli-native-v1", manifest={"files": [{"path": "job.log", "sha256": "abc"}]}
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.get.return_value = run
    session.scalar.side_effect = [binding, artifact, None, frozen]
    session.scalars.side_effect = [[binding], []]
    request = NS(
        app=NS(state=NS(sessions=lambda: session, settings=NS())), state=NS(request_id="r")
    )
    stage = {
        "status": "succeeded",
        "finish_count": 1,
        "total_count": 1,
        "failed_count": 0,
        "timeout_count": 0,
    }
    counts = Mock(return_value=([], {"inference": stage}))
    if fault == "counts":
        counts.side_effect = KeyError("numerator")

    def supplement(settings, jobs, bindings, projection):
        if fault == "stages":
            projection["datasets"][0]["finish_count"] = 0
            raise OSError("damaged workspace")

    monkeypatch.setattr(task_monitor, "terminal_counts", counts)
    monkeypatch.setattr(task_monitor, "supplement_stages", supplement)
    result = (await task_monitor.latest(run_id, request))["data"]
    task_monitor.RunMonitorView.model_validate(result)
    assert result["log"]["sha256"] == "abc"
    assert result["datasets"][0]["finish_count"] == result["finish_count"] == 1
    assert ("stages" in result) == (fault in ("matched", "stages"))
    assert "stages" not in latest


def test_default_response_keeps_case_index(monkeypatch):
    monkeypatch.setattr(reports, "compare_baseline", lambda *a: None)
    monkeypatch.setattr(reports, "report_dataset", lambda *_: "x")
    index = [{"sample_id": "x", "attempts": []}]
    section = {
        "dataset_key": "x",
        "process_metrics": {},
        "archive": {},
        "summary": {},
        "case_index": index,
        "process_archives": ["private"],
        "process_lookup": {},
        "context": {"parameters": {}, "manifest_sha256": "sha", "tool": {"revision": "id"}},
    }
    data = {}
    reports.attach_datasets(data, {"schema_version": "task-report.v2", "datasets": [section]}, [])
    (row,) = data["dataset_results"]
    assert row.get("case_index") == index
    assert "process_archives" not in row and "process_lookup" not in row


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_backfill_stays_local(monkeypatch, environment):
    reader = Mock()
    monkeypatch.setattr(process_supplements, "read_manifest", reader)
    body = {"schema_version": "task-report.v2"}
    assert (
        process_supplements.with_backfill(
            NS(environment=environment, process_backfill_sha256="a" * 64), NS(id=1), body
        )
        is body
    )
    reader.assert_not_called()


@pytest.mark.parametrize("empty", [None, {}])
def test_empty_selection_skips_only_optional_reads(empty):
    reader = Mock(side_effect=RuntimeError("deep read"))
    entry = {"sample_id": "x", "attempts": [{"id": "a", "object_key": "b", "sha256": "c"}]}
    args = (reader, {"case_index": [entry]}, {"samples": [entry]})
    combined = {"cases": [{"case_id": "x"}], "best_of_n": empty}
    assert verify_follow_up_cases(*args, combined, deep=False)
    reader.assert_not_called()
    with pytest.raises(RuntimeError, match="deep read"):
        verify_follow_up_cases(*args, combined)
    with pytest.raises(RuntimeError, match="deep read"):
        verify_follow_up_cases(*args, dict(combined, best_of_n={"n": 2}), deep=False)


@pytest.mark.parametrize("prior", [{}, {"usage": {}}, {"usage": [], "rounds": [None]}])
def test_invalid_history_falls_back_to_original_attempt(prior):
    row = {"case_id": "a", "attempt": 1, "archived_trial": dict(prior, tokenizer_version="old")}
    assert _pinned_history(row, "new") == {"case_id": "a", "attempt": 1}
    assert "archived_trial" in row


async def test_publish_with_partial_history_retains_status_and_usage():
    from autoeval.catalog.tokenizers import POINTER
    from autoeval.reporting.automation_projection import project_for_report

    case = {
        "case_id": "x",
        "attempt": 2,
        "status": "success",
        "score": 1,
        "input_tokens": 8,
        "output_tokens": 2,
    }
    prior = dict(case, attempt=1, archived_trial={"tokenizer_version": "old"})
    data = await project_for_report(
        NS(scalars=AsyncMock(return_value=[])),
        NS(),
        uuid4(),
        {"dataset": "GPQA", "samples": [{"sample_id": "x"}]},
        {"accuracy": 100},
        {"subcommand": "llm_accuracy", "cases": [case]},
        [prior],
        frozen={POINTER: None},
    )
    assert data["process_metrics"]["metrics"]["accuracy"]["value"] == 100
    (row,) = data["process_cases"]
    assert row["selected"]["total"] == 10
    assert row["cumulative"]["total"] == 20
    assert "archived_trial" in prior


def test_independent_tokenizer_loads_can_overlap(monkeypatch):
    settings = NS(s3_endpoint="test", s3_bucket="test")
    started, release = Event(), Event()

    def read(client, bucket, sha, size):
        if sha == "slow":
            started.set()
            release.wait(5)
        return sha

    monkeypatch.setattr(tokenizers, "_cache", tokenizers.OrderedDict())
    monkeypatch.setattr(tokenizers, "storage", lambda *_: Mock())
    monkeypatch.setattr(tokenizers, "_read", read)
    monkeypatch.setattr(tokenizers, "tokenizer_from_bytes", lambda sha, data: data)
    with ThreadPoolExecutor(2) as pool:
        slow = pool.submit(tokenizers._cached, settings, "slow", 1)
        try:
            assert started.wait(2)
            assert pool.submit(tokenizers._cached, settings, "fast", 1).result(timeout=2) == "fast"
        finally:
            release.set()
        assert slow.result() == "slow"
