"""Checks against fixed replies: no provider calls or executor dependencies."""

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from autoeval.evaluation.configuration_review import generation_fields, public_parameters
from autoeval.evaluation.reply_quality import merge_observations, overview, quality_rows
from autoeval_runtime.answer_quality import archived_replies, live_trials, reply
from autoeval_runtime.trial_replies import record_completion


@pytest.mark.parametrize(
    ("row", "success", "expected"),
    [
        ({"prediction": "A", "output_tokens": 5, "finish_reason": "stop"}, True, (5, False, False)),
        ({"prediction": "A", "output_tokens": 5}, True, (5, None, False)),
        (
            {"response": "  ", "usage": {"output_tokens": 0}, "finish_reason": "length"},
            True,
            (0, True, True),
        ),
        (
            {"message": "", "tool_calls": [{}], "finish_reason": "tool_calls"},
            True,
            (None, False, None),
        ),
        ({"response": None}, False, (None, None, None)),
    ],
)
def test_only_measured_reply_fields(row, success, expected):
    observed = reply(row, success)
    assert (observed["tokens"], observed["truncated"], observed["empty"]) == expected


def test_concurrent_agent_calls_are_scoped_and_replays_are_idempotent(tmp_path):
    journal = tmp_path / "sample-dispatch"
    journal.mkdir()
    for sample in ("a", "b"):
        marker = json.dumps({"trial_name": sample + "-trial", "tool_case_id": sample}).encode()
        (journal / hashlib.sha256(marker).hexdigest()).write_bytes(marker)
    stamp = datetime.now(UTC)
    response = {
        "choices": [{"message": {"content": " "}, "finish_reason": "length"}],
        "usage": {"completion_tokens": 0},
    }
    for sample in ("a", "b", "a"):
        record_completion(journal, sample + "-trial", "id", response, stamp)
    record_completion(
        journal,
        "a-trial",
        "id2",
        {"choices": [{"message": {"content": "A"}, "finish_reason": "stop"}]},
        stamp,
    )
    data = live_trials(tmp_path, journal, {"sample_ids": {"a": "A", "b": "B"}})
    assert {r["sample"]: len(r["replies"]) for r in data} == {"A": 2, "B": 1}
    first = merge_observations([], data, stamp.isoformat())
    assert merge_observations(first, data, stamp.isoformat()) == first
    assert len(archived_replies({"observed_replies": first[0]["replies"]}, True)) == len(
        first[0]["replies"]
    )


@pytest.mark.asyncio
async def test_quality_merge_round_filter_and_denominators(monkeypatch):
    stamp = datetime.now(UTC)
    run = SimpleNamespace(id="run", state="completed")
    job = SimpleNamespace(id="child", payload={"dataset": "GPQA"})
    monkeypatch.setattr(
        "autoeval.evaluation.reply_quality.jobs_by_round", AsyncMock(return_value=[(2, job)])
    )
    truncated = reply({"message": "", "finish_reason": "length", "output_tokens": 0})
    old = reply({"message": "answer", "finish_reason": "stop", "output_tokens": 8})

    def attempt(i, reading):
        meta = {"quality_replies": [reading]}
        if i == 2:
            meta.update(execution_collection_key="round-shard:child", native_attempt_no=1)
        return SimpleNamespace(
            id=f"case-{i}",
            dataset_key="GPQA",
            sample_id="a",
            attempt_no=i,
            tool_metadata=meta,
            finished_at=stamp,
        )

    records = [attempt(1, old), attempt(2, truncated)]
    monitor = SimpleNamespace(
        identity={"child_id": "child"},
        latest={"answer_observations": [{"sample": "a", "attempt": 1, "replies": [truncated]}]},
    )
    for basis, n, average in (("latest", 1, 0), ("all", 2, 4)):
        session = SimpleNamespace(scalars=AsyncMock(side_effect=[[monitor], records]))
        rows = await quality_rows(session, None, run, basis)
        totals = overview(rows).total
        assert totals.replies == n and totals.average == average
        assert totals.truncated == totals.empty == 1
        assert totals.known_empty == totals.known_truncated == n
        assert rows[-1].round == 2 and rows[-1].attempt == 2 and rows[-1].source == "archived"


def test_frozen_fields_and_redaction():
    task = {
        "concurrency": 3,
        "attempts": 2,
        "compilation": {
            "config": {
                "subcommand": "harbor_agent",
                "params": {
                    "llm_kwargs": {"max_tokens": 4096, "temperature": 0, "top_p": 0.9},
                    "agent_env": {"TOKEN": "private"},
                },
            }
        },
    }
    assert generation_fields(task)["output_limit"] == 4096
    assert generation_fields(task)["temperature"] == 0
    assert "private" not in json.dumps(public_parameters(task))


@pytest.mark.asyncio
async def test_round_config_counts_actual_dispatch_and_pending(monkeypatch):
    from contextlib import asynccontextmanager

    from autoeval.evaluation import evaluation_tasks as routes

    task = {
        "dataset": "GPQA",
        "samples": [{"sample_id": str(i)} for i in range(5)],
        "compilation": {"custom_version": {"name": "周测", "version_label": "v1"}},
    }
    first = SimpleNamespace(
        payload=task, state="completed", summary={"confirmed_not_dispatched": []}
    )
    retry = SimpleNamespace(
        payload={**task, "samples": [task["samples"][3]]}, state="pending", summary=None
    )
    frozen = SimpleNamespace(canonical_body={"inputs": {"tasks": [task]}})

    @asynccontextmanager
    async def sessions():
        yield SimpleNamespace(scalar=AsyncMock(return_value=frozen))

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessions=sessions)),
        state=SimpleNamespace(request_id="r"),
    )
    monkeypatch.setattr(routes, "review_run", AsyncMock())
    monkeypatch.setattr(routes, "jobs_by_round", AsyncMock(return_value=[(1, first), (2, retry)]))

    async def check(n):
        result = await routes.round_configuration("id", n, request)
        return result["data"][0]

    assert (await check(1))["dispatched"] == ["0", "1", "2", "3", "4"]
    assert (await check(2))["selected"] == ["3"] and (await check(2))["dispatched"] == []
    retry.state = "unresolved"
    assert (await check(2))["dispatched"] is None
    retry.summary = {"confirmed_not_dispatched": []}
    assert (await check(2))["dispatched"] == ["3"] and (await check(2))["version"] == "v1"


def test_timeout_without_response_is_separate_from_empty_answer():
    timed_out = reply({"response": None, "error_code": "UPSTREAM_TIMEOUT"}, success=False)
    assert timed_out["kind"] == "timeout" and timed_out["empty"] is None


@pytest.mark.asyncio
async def test_quality_drilldown_pages_matching_attempts_and_their_replies(monkeypatch):
    from contextlib import asynccontextmanager

    from autoeval.evaluation import evaluation_tasks as routes
    from autoeval.evaluation.reply_quality import ReplyItem

    def observed(sample, attempt, number, empty):
        return ReplyItem(
            dataset="GPQA",
            sample=sample,
            attempt=attempt,
            round=attempt,
            number=number,
            tokens=0,
            reason="stop",
            kind="answer",
            truncated=False,
            empty=empty,
            source="live",
            observed_at=None,
            attempt_tokens=None,
        )

    session = SimpleNamespace(scalars=AsyncMock(return_value=[]))

    @asynccontextmanager
    async def sessions():
        yield session

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessions=sessions, settings=None)),
        state=SimpleNamespace(request_id="r"),
    )
    run = object()
    monkeypatch.setattr(routes, "review_run", AsyncMock(return_value=run))
    observations = [
        observed("A", 1, 1, False),
        observed("A", 2, 1, True),
        observed("A", 2, 2, False),
        observed("A", 2, 3, True),
        observed("B", 1, 1, True),
    ]

    async def collect(session, settings, run, basis, *, dataset_key, sample_id):
        return [
            r
            for r in observations
            if r.dataset == dataset_key and (sample_id is None or r.sample == sample_id)
        ]

    monkeypatch.setattr(routes, "quality_rows", collect)
    for offset, expected in [(0, ("A", 2, 2)), (1, ("B", 1, 1))]:
        page = await routes.quality_attempts(
            "id", request, "GPQA", metric="empty", basis="all", offset=offset, limit=1
        )
        assert page["total"] == 2 and page["next_offset"] == (1 if offset == 0 else None)
        item = routes.QualityAttempt.model_validate(page["data"][0])
        assert (item.sample_id, item.attempt_no, item.reply_count) == expected
        assert item.observed_only and not item.evidence_available
    page = (
        await routes.quality_replies(
            "id",
            request,
            "GPQA",
            metric="empty",
            basis="all",
            sample_id="A",
            attempt_no=2,
            offset=1,
            limit=1,
        )
    )["data"]
    assert page.total == 2 and [r.number for r in page.items] == [3]

    # A prior observation can have the same native attempt number as a later retry.
    observations.append(observed("A", 2, 1, True).model_copy(update={"round": 3}))
    groups = await routes.quality_attempts(
        "id", request, "GPQA", sample_id="A", basis="all", metric="empty", offset=0, limit=10
    )
    assert [(r["round_no"], r["reply_count"]) for r in groups["data"]] == [(2, 2), (3, 1)]
    isolated = (
        await routes.quality_replies(
            "id",
            request,
            "GPQA",
            sample_id="A",
            attempt_no=2,
            round_no=3,
            basis="all",
            offset=0,
            limit=10,
        )
    )["data"]
    assert isolated.total == 1 and isolated.items[0].round == 3


def test_task_parameters_hide_nested_headers_and_environment_assignments():
    config = {
        "verifier_env": ["FOO=hidden-marker"],
        "llm_kwargs": {
            "extra_headers": {"X-Api-Key": "hidden-marker"},
            "max_tokens": 65536,
        },
        "mcp_servers": [
            {
                "env": {"FOO": "hidden-marker"},
                "X-API-Key": "hidden-marker",
                "apiKey": "hidden-marker",
                "customHeaders": {"X": "hidden-marker"},
            }
        ],
    }
    safe = public_parameters(config)
    assert "hidden-marker" not in json.dumps(safe)
    assert safe["llm_kwargs"]["max_tokens"] == 65536
    assert config["verifier_env"] == ["FOO=hidden-marker"]


def test_agent_sampling_fields_fall_back_per_field_and_keep_zero():
    params = {
        "agent_kwargs": {"sampling_args": {"max_tokens": 65536, "temperature": 0.8, "top_p": 0.9}},
        "llm_kwargs": {"temperature": 0},
    }
    task = {
        "dataset": "AutomationBench",
        "compilation": {"config": {"subcommand": "harbor_agent", "params": params}},
    }
    fields = generation_fields(task)
    assert (fields["output_limit"], fields["temperature"], fields["top_p"]) == (65536, 0, 0.9)
    params["llm_kwargs"]["max_tokens"] = 4096
    assert generation_fields(task)["output_limit"] == 4096
    params["agent_kwargs"]["sampling_args"] = None
    assert generation_fields(task)["top_p"] is None


def test_sparse_replay_preserves_known_fields_and_honors_false_and_zero():
    group = {"sample": "A", "trial": "first", "attempt": 1}
    row = reply({"message": "", "finish_reason": "length", "output_tokens": 6})
    first = merge_observations([], [dict(group, replies=[row])], "2026-12-14T10:00:00Z")
    sparse = dict(group, replies=[{"kind": "unknown", "truncated": None}])
    assert merge_observations(first, [sparse], "later") == first
    updated = reply({"message": "A", "finish_reason": "stop", "output_tokens": 0})
    final = merge_observations(first, [dict(group, replies=[updated])], "later")
    assert final[0]["replies"][0] == {**updated, "observed_at": "2026-12-14T10:00:00Z"}


def test_longer_agent_trajectory_keeps_callback_metrics_through_archive(tmp_path):
    journal = tmp_path / "sample-dispatch"
    journal.mkdir()
    (journal / "marker").write_text(json.dumps({"trial_name": "trial", "tool_case_id": "id"}))
    contract = {"sample_ids": {"id": "A"}}
    stamp = datetime.now(UTC)
    record_completion(
        journal,
        "trial",
        "call1",
        {
            "choices": [{"message": {"content": " "}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 0},
        },
        stamp,
    )
    initial = live_trials(tmp_path, journal, contract)
    agent = tmp_path / "trial" / "agent"
    agent.mkdir(parents=True)
    (agent / "trajectory.json").write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "source": "agent",
                        "timestamp": stamp.isoformat(),
                        "metrics": {"completion_tokens": 0},
                    },
                    {"source": "agent", "message": "B", "metrics": {"completion_tokens": 8}},
                ]
            }
        )
    )
    final = live_trials(tmp_path, journal, contract)
    archived = archived_replies({"observed_replies": final[0]["replies"]}, True)
    assert len(archived) == 2
    assert archived[0] == initial[0]["replies"][0]
    assert archived[1]["tokens"] == 8 and archived[1]["truncated"] is None


@pytest.mark.asyncio
async def test_sparse_archive_supplements_live_replies_without_counting_tools(monkeypatch):
    job = SimpleNamespace(id="child", payload={"dataset": "DeepSWE"})
    monkeypatch.setattr(
        "autoeval.evaluation.reply_quality.jobs_by_round", AsyncMock(return_value=[(1, job)])
    )
    stamp = datetime.now(UTC)
    group = {
        "sample": "A",
        "trial": "trial",
        "attempt": 1,
        "replies": [
            reply({"message": "", "finish_reason": "length", "output_tokens": 0}),
            reply({"message": "", "finish_reason": "tool_calls", "output_tokens": 8}),
        ],
    }
    observations = merge_observations([], [group], stamp.isoformat())
    monitor = SimpleNamespace(
        identity={"child_id": "child"}, latest={"answer_observations": observations}
    )
    record = SimpleNamespace(
        id="case",
        dataset_key="DeepSWE",
        sample_id="A",
        attempt_no=1,
        finished_at=stamp,
        tool_metadata={
            "quality_trial": "trial",
            "quality_replies": [
                reply({"output_tokens": 0}),
                reply({"message": ""}),
            ],
        },
    )
    session = SimpleNamespace(scalars=AsyncMock(side_effect=[[monitor], [record]]))
    rows = await quality_rows(session, None, SimpleNamespace(id="run", state="completed"), "latest")
    totals = overview(rows).total
    assert totals.replies == totals.known_truncated == 2
    assert totals.truncated == totals.empty == totals.known_empty == 1
    assert rows[0].reason == "length" and rows[0].source == "mixed"
    assert rows[1].kind == "tool" and rows[1].empty is None


@pytest.mark.asyncio
async def test_quality_keeps_repeated_samples_separate(monkeypatch):
    monkeypatch.setattr(
        "autoeval.evaluation.reply_quality.jobs_by_round", AsyncMock(return_value=[])
    )
    records = [
        SimpleNamespace(
            id=f"case-{index}",
            dataset_key="GPQA",
            repeat_index=index,
            sample_id="same",
            attempt_no=attempt,
            finished_at=None,
            tool_metadata={"quality_replies": [reply({"output_tokens": tokens})]},
        )
        for index, attempt, tokens in [(1, 1, 8), (2, 1, 4), (1, 2, 0)]
    ]
    session = SimpleNamespace(scalars=AsyncMock(side_effect=[[], records]))
    rows = await quality_rows(session, None, SimpleNamespace(id="run", state="completed"), "latest")
    assert [(r.repeat_index, r.attempt, r.tokens) for r in rows] == [(1, 2, 0), (2, 1, 4)]
    assert overview(rows).datasets["GPQA#2"].maximum == 4


def test_partial_callbacks_cannot_move_a_truncation_to_another_reply(tmp_path):
    from autoeval_runtime.answer_quality import combine_streams, trajectory_replies

    journal = tmp_path / "sample-dispatch"
    journal.mkdir()
    (journal / "marker").write_text(json.dumps({"trial_name": "t", "tool_case_id": "id"}))
    contract = {"sample_ids": {"id": "A"}}
    stamp = datetime.now(UTC)
    record_completion(
        journal,
        "t",
        "call2",
        {
            "id": "second",
            "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 0},
        },
        stamp,
    )
    initial = merge_observations([], live_trials(tmp_path, journal, contract), stamp.isoformat())
    agent = tmp_path / "t/agent"
    agent.mkdir(parents=True)
    (agent / "trajectory.json").write_text(
        json.dumps(
            {
                "steps": [
                    {"source": "agent", "response_id": "first", "message": "A", "output_tokens": 8},
                    {"source": "agent", "response_id": "second", "message": "", "output_tokens": 0},
                ]
            }
        )
    )
    latest = live_trials(tmp_path, journal, contract)
    monitored = merge_observations(initial, latest, stamp.isoformat())
    assert merge_observations(monitored, latest, "next poll") == monitored
    (agent / "trajectory.json").write_text("{")
    assert (
        merge_observations(monitored, live_trials(tmp_path, journal, contract), "partial")
        == monitored
    )
    archived = archived_replies({"observed_replies": latest[0]["replies"]}, True)
    for rows in (archived, monitored[0]["replies"]):
        assert [(r["tokens"], r["empty"], r["truncated"]) for r in rows] == [
            (8, False, None),
            (0, True, True),
        ]
    assert trajectory_replies({"steps": 42}) == []
    uncertain = [{"observed_at": stamp.isoformat(), "tokens": 0}] * 2
    assert combine_streams(uncertain, [archived[1]]) == uncertain
    assert combine_streams([{"tokens": 0}], [archived[1]]) == [archived[1]]
    assert combine_streams([{"tokens": 8}, {"tokens": 0}], [archived[1]]) == [
        {"tokens": 8},
        {"tokens": 0},
    ]


@pytest.mark.parametrize("key,changed", [("temperature", 0.6), ("top_p", 1), ("max_tokens", 4096)])
async def test_harbor_generation_display_and_approved_standard_history(monkeypatch, key, changed):
    from uuid import uuid4

    from autoeval.catalog.custom_parameters import parameter_overlay
    from autoeval.reporting import badcases
    from autoeval.reporting.task_reports import dataset_context

    params = {
        "agent_kwargs": {
            "sampling_args": {"temperature": 0, "top_p": 0.95, "max_tokens": 2048},
            "verifier": {"temperature": 2, "max_tokens": 3},
        }
    }
    config = {"subcommand": "harbor_agent", "params": params}
    params.update(
        parameter_overlay(
            config,
            {
                "output": 2048,
                "temperature": 0,
                "top_p": 0.95,
                "concurrency": 1,
            },
        )["params"]
    )
    task = {
        "dataset": "AutomationBench",
        "samples": [{"sample_id": "A"}],
        "compilation_id": "c",
        "manifest_id": "m",
        "manifest_sha256": "hash",
        "tool": {"revision": "r"},
        "concurrency": 1,
        "subset_scope": "lite",
        "compilation": {"config": config, "custom_version": {"id": "v"}},
    }
    frozen = {"inputs": {}, "target_id": "service", "remote_model": "model"}
    original = dataset_context(frozen, task)
    params["llm_kwargs"][key] = changed
    other = dataset_context(frozen, task)
    view = badcases.config_view(original)
    assert (view["output"], view["temperature"], view["top_p"]) == (2048, 0, 0.95)
    assert all(view[k] == v for k, v in original["parameters"].items())
    assert not badcases.same_config(view, badcases.config_view(other))
    del params["llm_kwargs"]
    assert badcases.same_config(view, badcases.config_view(dataset_context(frozen, task)))
    # Historical eligibility uses reviewed standard inputs. The effective parameters
    # above are still shown separately for each submitted custom version.
    reports = []
    sources = []
    for name, context in [("matching", original), ("different", other)]:
        input_id = uuid4()
        context["inputs"]["tasks"][0]["compilation"]["input_id"] = str(input_id)
        sources.append(
            SimpleNamespace(
                id=input_id,
                source_model="model",
                benchmark="AutomationBench",
                payload={"files": {"standard_config.json": {"raw": json.dumps(context["parameters"])}}},
            )
        )
        report = SimpleNamespace(
            id=name,
            execution_origin="real",
            run_id=name,
            created_at=datetime.now(UTC),
            review_status="approved",
            sha256=str(input_id),
        )
        reports.append((report, None, SimpleNamespace(canonical_body=context)))

    async def verified(settings, report, run, snapshot, **kwargs):
        return "verified", {
            "schema_version": "task-report.v2",
            "datasets": [{"context": snapshot.canonical_body, "archive": {"id": report.id}}],
        }

    monkeypatch.setattr(badcases, "verified_report_body", verified)
    monkeypatch.setattr(
        badcases,
        "_section_cases_async",
        AsyncMock(return_value=({"A": {"score": 0, "attempt_no": 1}}, True)),
    )
    session = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: sources)))
    identity = badcases._standard_identity_from_row(sources[0])
    history = await badcases.comparable_history(session, None, reports, "AutomationBench", identity)
    assert history["report_ids"] == ["matching"]
    assert [row["score"] for row in history["scores"]["A"]] == [0]


def test_quality_attempts_handles_unavailable_report(monkeypatch):
    from contextlib import asynccontextmanager
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from autoeval.entrypoints.api import create_app
    from autoeval.evaluation import evaluation_tasks
    from autoeval.infrastructure.config import Settings
    from autoeval.reporting import case_metrics

    record = SimpleNamespace(id=uuid4(), tool_metadata={})

    @asynccontextmanager
    async def sessions():
        yield SimpleNamespace(
            scalars=AsyncMock(side_effect=[[record], SimpleNamespace(all=list)]),
            scalar=AsyncMock(return_value=SimpleNamespace()),
            get=AsyncMock(return_value=None),
        )

    settings = Settings(environment="test", auth_mode="local")
    app = create_app(settings)
    app.state.sessions = sessions
    app.state.settings = settings
    app.state.platform_config_ready = True
    row = SimpleNamespace(
        execution_id=str(record.id), sample="A", attempt=1, round=1, repeat_index=1, number=1
    )
    monkeypatch.setattr(evaluation_tasks, "review_run", AsyncMock())
    monkeypatch.setattr(evaluation_tasks, "quality_rows", AsyncMock(return_value=[row]))

    def unavailable(*args):
        raise ValueError("Manifest integrity mismatch")

    monkeypatch.setattr(case_metrics, "read_manifest", unavailable)
    url = f"/api/autoeval/v1/evaluation-tasks/{uuid4()}/answer-quality/attempts"
    response = TestClient(app, raise_server_exceptions=False).get(
        url, params={"dataset_key": "GPQA"}
    )
    assert response.status_code == 503, response.text
    assert "证据不可用" in response.text


@pytest.mark.parametrize("subcommand", ["harbor_agent", "pier_agent"])
async def test_harbor_scan_to_published_sample_ids(tmp_path, monkeypatch, subcommand):
    import subprocess
    import sys
    from contextlib import asynccontextmanager
    from uuid import uuid4

    from autoeval.evaluation import task_monitor
    from autoeval.planning import planning_observations as obs
    from autoeval.planning.planning_transport import read_container_progress

    child = SimpleNamespace(
        id=uuid4(),
        payload={
            "dataset": "DeepSWE",
            "samples": [
                {"sample_id": "sample-a", "tool_case_id": "a"},
                {"sample_id": "sample-b", "tool_case_id": "b"},
            ],
        },
    )
    root = tmp_path / str(child.id)
    output = root / "output"
    output.mkdir(parents=True)
    monkeypatch.delenv("AE_JOB_OUTPUT_DIR", raising=False)
    (root / "spec.json").write_text(
        json.dumps(
            {
                "compilation": {"config": {"subcommand": subcommand}},
                "harbor_dispatch_contract": obs.harbor_dispatch_contract(child.payload),
            }
        )
    )
    (root / "progress.json").write_text(
        json.dumps({"stage": "tool_running", "job_id": str(child.id)})
    )

    def command(args):
        assert args[-1] == "--poll" and args[-2].endswith("/" + root.name)
        return subprocess.check_output([sys.executable, "-c", args[-3], str(root), args[-1]])

    adapter = SimpleNamespace(container_id="fixture", command=command)
    job = SimpleNamespace(submission_key=str(child.id))
    binding = SimpleNamespace(
        id=uuid4(), run_id=uuid4(), latest=None, identity={"task_name": str(child.id)}
    )
    snapshots = []

    @asynccontextmanager
    async def sessions():
        yield SimpleNamespace(
            scalar=AsyncMock(return_value=binding), begin=sessions, add=snapshots.append
        )

    monkeypatch.setattr(task_monitor, "write_manifest", lambda *args: None)
    monkeypatch.setattr(task_monitor, "read_manifest", lambda *args: None)
    for name in ("a", "b"):
        for directory, task in (
            ("trial", "datacurve/" + name),
            ("duplicate", name),
            ("other", "outside"),
        ):
            folder = output / directory
            folder.mkdir(exist_ok=True)
            (folder / "result.json").write_text(
                json.dumps(
                    {
                        "task_name": task,
                        "finished_at": "2026-01-01",
                        "agent_execution": {},
                        "verifier_result": {},
                    }
                )
            )
        progress = await read_container_progress(adapter, job)
        assert progress["finish_count"] == 1 and progress["finished_case_ids"] == [name]
        projected = await obs.publish(sessions, None, binding.run_id, child, progress)
        assert projected["finished_sample_ids"] == ["sample-" + name]
    assert len(snapshots) == 2
    await obs.publish_lifecycle(sessions, None, binding.run_id, child, "completed", final=True)
    assert binding.latest["finished_sample_ids"] == ["sample-b"]


@pytest.mark.asyncio
async def test_cancelled_partial_callback_matches_only_second_response(monkeypatch):
    from autoeval_runtime.answer_quality import response_key

    job = SimpleNamespace(id="child", payload={"dataset": "DeepSWE"})
    monkeypatch.setattr(
        "autoeval.evaluation.reply_quality.jobs_by_round", AsyncMock(return_value=[(1, job)])
    )
    stamp = datetime.now(UTC)
    group = {
        "sample": "A",
        "trial": "trial",
        "attempt": 1,
        "replies": [
            {
                **reply({"finish_reason": "length", "output_tokens": 0}),
                "response_key": response_key("b"),
            }
        ],
    }
    observations = merge_observations([], [group], stamp.isoformat())
    monitor = SimpleNamespace(
        identity={"child_id": "child"}, latest={"answer_observations": observations}
    )
    record = SimpleNamespace(
        id="case",
        dataset_key="DeepSWE",
        sample_id="A",
        attempt_no=1,
        finished_at=stamp,
        tool_metadata={
            "quality_trial": "trial",
            "quality_replies": [
                {"tokens": 8, "response_key": response_key("a")},
                {"tokens": 0, "response_key": response_key("b")},
            ],
        },
    )
    session = SimpleNamespace(scalars=AsyncMock(side_effect=[[monitor], [record]]))
    rows = await quality_rows(session, None, SimpleNamespace(id="run", state="cancelled"), "latest")
    assert [(r.tokens, r.reason) for r in rows] == [(8, None), (0, "length")]
