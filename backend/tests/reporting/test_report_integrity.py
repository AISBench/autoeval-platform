import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from autoeval.catalog.adaptor_versions import CURRENT_ADAPTOR, PIER_ADAPTOR
from autoeval.reporting import leaderboards, report_integrity


def test_legacy_pier_replay_requires_frozen_identity_and_unchanged_scores():
    config = {"tool": "pier", "subcommand": "pier_agent"}
    task = {
        "dataset": "DeepSWE",
        "compilation": {"config": config, "adaptor_revision": PIER_ADAPTOR},
    }
    raw = {**config, "score_source": "pier_job_result"}
    rebuilt = {
        "score_source": "pier_job_result",
        "metric_conversion": "verified_case_accuracy",
        "adaptor_revision": PIER_ADAPTOR,
        "accuracy": 100,
    }
    old = {**rebuilt, "adaptor_revision": CURRENT_ADAPTOR}
    matches = report_integrity._summary_matches
    assert matches(task, raw, rebuilt, rebuilt)
    assert matches(task, raw, rebuilt, old)
    assert not matches(task, raw, rebuilt, {**old, "accuracy": 0})
    assert not matches(task, raw, rebuilt, {**old, "adaptor_revision": "0" * 40})
    assert not matches({**task, "dataset": "AutomationBench"}, raw, rebuilt, old)
    assert not matches(task, {**raw, "tool": "harbor"}, rebuilt, old)
    assert not matches(task, {**raw, "score_source": "pier_native_verifier"}, rebuilt, old)
    failure = dict(
        rebuilt,
        score_source="trials",
        metric_conversion="failed_as_zero_case_accuracy",
        validity="failed",
        expected_cases=1,
        failed_cases=1,
        accuracy=0,
    )
    trial = dict(raw, score_source="trials")
    archived = dict(failure, adaptor_revision=CURRENT_ADAPTOR)
    assert matches(task, trial, failure, archived)
    assert not matches(task, trial, failure, dict(archived, accuracy=100))
    assert not matches(task, raw, failure, archived)
    for patch in ({"validity": "complete"}, {"failed_cases": 0}, {"accuracy": 1}):
        assert not matches(task, trial, failure | patch, archived | patch)
    task["compilation"]["adaptor_revision"] = CURRENT_ADAPTOR
    assert not matches(task, raw, rebuilt, old)
    assert rebuilt["adaptor_revision"] == PIER_ADAPTOR
    assert old["adaptor_revision"] == CURRENT_ADAPTOR


@pytest.mark.parametrize(
    "problem,expected",
    [
        (None, "verified"),
        ("missing", "missing"),
        ("network", "unavailable"),
        ("checksum", "invalid"),
        ("identity", "invalid"),
        ("summary", "invalid"),
    ],
)
async def test_report_integrity_fails_closed_without_rewriting_history(
    monkeypatch, problem, expected
):
    run = SimpleNamespace(id=uuid.uuid4())
    snapshot = SimpleNamespace(sha256="a" * 64)
    report = SimpleNamespace(
        snapshot_sha256=snapshot.sha256,
        execution_origin="simulation",
        summary={"accuracy": 37},
        validity="complete",
    )
    body = {
        "schema_version": "gpqa-report.v1",
        "run_id": str(run.id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": "simulation",
        "summary": report.summary.copy(),
        "validity": "complete",
    }

    def read(*args, **kwargs):
        if problem == "missing":
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        if problem == "network":
            raise EndpointConnectionError(endpoint_url="http://fixture")
        if problem == "checksum":
            raise ValueError("checksum mismatch")
        if problem == "identity":
            body["run_id"] = str(uuid.uuid4())
        if problem == "summary":
            body["summary"] = {"accuracy": 100}
        return body

    monkeypatch.setattr(report_integrity, "read_manifest", read)
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )
    assert await report_integrity.report_evidence_status(None, report, run, snapshot) == expected
    assert report.validity == "complete" and report.summary == {"accuracy": 37}


@pytest.mark.parametrize("status", ["missing", "invalid", "unavailable"])
async def test_leaderboard_excludes_unverified_objects_even_with_complete_database_row(
    monkeypatch, status
):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, statement):
            return SimpleNamespace(all=lambda: [(object(), object(), object())])

    checker = AsyncMock(return_value=(status, None))
    rank = Mock(return_value=[])
    monkeypatch.setattr(leaderboards, "verified_report_body", checker)
    monkeypatch.setattr(leaderboards, "rank_leaderboard", rank)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessions=Session, settings=None)),
        state=SimpleNamespace(request_id="fixture"),
    )
    result = await leaderboards.leaderboard(request, dataset_key="GPQA", metric_name="accuracy")
    assert result["data"] == [] and result["excluded_unverified_reports"] == 1
    assert rank.call_args.args[0] == []
    assert checker.call_args.kwargs["use_cache"] is False


async def test_report_verification_cache_reuses_and_separates_verification_modes(monkeypatch):
    report_integrity._REPORT_BODY_CACHE.clear()
    run = SimpleNamespace(id=uuid.uuid4())
    snapshot = SimpleNamespace(sha256="a" * 64)
    summary = {"accuracy": 37}
    body = {
        "schema_version": "gpqa-report.v1",
        "run_id": str(run.id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": "simulation",
        "summary": summary,
        "validity": "complete",
    }
    report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="report",
        sha256="b" * 64,
        snapshot_sha256=snapshot.sha256,
        execution_origin="simulation",
        summary=summary,
        validity="complete",
    )
    reads, created, closed = [], [], []

    def read(settings, row, **kwargs):
        reads.append(row.object_key)
        return body

    def storage(settings, **kwargs):
        created.append(settings.s3_endpoint)
        return SimpleNamespace(close=lambda: closed.append(settings.s3_endpoint))

    monkeypatch.setattr(report_integrity, "read_manifest", read)
    monkeypatch.setattr("autoeval.catalog.datasets.storage", storage)
    settings = SimpleNamespace(s3_endpoint="http://s3-a", s3_bucket="bucket-a")

    assert await report_integrity.verified_report_body(settings, report, run, snapshot) == (
        "verified",
        body,
    )
    assert len(reads) == 1 and len(created) == 1 and len(closed) == 1
    assert report_integrity.cached_verified_report_body(settings, report, run, snapshot) == body
    assert (
        report_integrity.cached_verified_report_body(
            settings, report, run, snapshot, verify_case_evidence=False
        )
        is None
    )
    assert await report_integrity.verified_report_body(settings, report, run, snapshot) == (
        "verified",
        body,
    )
    assert len(reads) == 1 and len(created) == 1 and len(closed) == 1

    await report_integrity.verified_report_body(
        settings, report, run, snapshot, verify_performance_bytes=True
    )
    await report_integrity.verified_report_body(
        settings, report, run, snapshot, verify_case_evidence=False
    )
    assert len(reads) == 3 and len(created) == 3 and len(closed) == 3

    await report_integrity.verified_report_body(
        SimpleNamespace(s3_endpoint="http://s3-b", s3_bucket="bucket-a"),
        report,
        run,
        snapshot,
    )
    assert len(reads) == 4

    client = SimpleNamespace(close=lambda: closed.append("client"))
    before = len(reads)
    for _ in range(2):
        assert report_integrity.verify_report_body_sync(
            settings, report, run, snapshot, client=client
        ) == ("verified", body)
    assert len(reads) == before + 2
    assert "client" not in closed


async def test_report_verification_cache_only_keeps_verified_results_and_is_bounded(monkeypatch):
    report_integrity._REPORT_BODY_CACHE.clear()
    run = SimpleNamespace(id=uuid.uuid4())
    snapshot = SimpleNamespace(sha256="a" * 64)
    summary = {"accuracy": 37}
    objects = {
        "report": {
            "schema_version": "gpqa-report.v1",
            "run_id": str(run.id),
            "snapshot_sha256": snapshot.sha256,
            "execution_origin": "simulation",
            "summary": {"accuracy": 100},
            "validity": "complete",
        }
    }
    reads = []

    def read(settings, row, **kwargs):
        reads.append(row.object_key)
        return objects[row.object_key]

    monkeypatch.setattr(report_integrity, "read_manifest", read)
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )
    settings = SimpleNamespace(s3_endpoint="http://s3-a", s3_bucket="bucket-a")
    report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="report",
        sha256="b" * 64,
        snapshot_sha256=snapshot.sha256,
        execution_origin="simulation",
        summary=summary,
        validity="complete",
    )

    assert (
        await report_integrity.report_evidence_status(settings, report, run, snapshot) == "invalid"
    )
    assert len(reads) == 1
    assert (
        await report_integrity.report_evidence_status(settings, report, run, snapshot) == "invalid"
    )
    assert len(reads) == 2

    objects["report"] = {**objects["report"], "summary": summary}
    assert (
        await report_integrity.report_evidence_status(settings, report, run, snapshot) == "verified"
    )
    assert len(reads) == 3
    assert (
        await report_integrity.report_evidence_status(settings, report, run, snapshot) == "verified"
    )
    assert len(reads) == 3

    for index in range(10):
        extra_summary = {"accuracy": index}
        extra_key = f"r{index}"
        objects[extra_key] = {
            **objects["report"],
            "summary": extra_summary,
        }
        extra_report = SimpleNamespace(
            id=uuid.uuid4(),
            object_key=extra_key,
            sha256=f"{index:064x}",
            snapshot_sha256=snapshot.sha256,
            execution_origin="simulation",
            summary=extra_summary,
            validity="complete",
        )
        assert (
            await report_integrity.report_evidence_status(settings, extra_report, run, snapshot)
            == "verified"
        )
    assert len(report_integrity._REPORT_BODY_CACHE) == report_integrity._REPORT_BODY_CACHE_LIMIT
    before = len(reads)
    assert (
        await report_integrity.report_evidence_status(settings, report, run, snapshot) == "verified"
    )
    assert len(reads) == before + 1


def test_verify_follow_up_cases_shallow_structure_without_reading_evidence():
    task = {"dataset": "GPQA", "samples": [{"sample_id": "s1"}, {"sample_id": "s2"}]}
    reference = {"id": "1", "object_key": "k1", "sha256": "a" * 64}
    combined = {"cases": [{"case_id": "s1"}, {"case_id": "s1"}, {"case_id": "s2"}]}
    dataset = {
        "case_index": [
            {"sample_id": "s1", "attempts": [reference, {**reference, "id": "2"}]},
            {"sample_id": "s2", "attempts": [{**reference, "id": "3"}]},
        ]
    }

    def read(*args, **kwargs):
        raise AssertionError("shallow verification must not read case evidence")

    assert (
        report_integrity.verify_follow_up_cases(read, dataset, task, combined, deep=False) is True
    )
    assert (
        report_integrity.verify_follow_up_cases(
            read, dataset, task, {"cases": combined["cases"][:2]}, deep=False
        )
        is False
    )
    assert (
        report_integrity.verify_follow_up_cases(
            read,
            {"case_index": [dataset["case_index"][1], dataset["case_index"][0]]},
            task,
            combined,
            deep=False,
        )
        is False
    )
    assert (
        report_integrity.verify_follow_up_cases(
            read,
            {
                "case_index": [
                    {
                        "sample_id": "s1",
                        "attempts": [{**reference, "sha256": ""}, {**reference, "id": "2"}],
                    },
                    dataset["case_index"][1],
                ]
            },
            task,
            combined,
            deep=False,
        )
        is False
    )
    assert (
        report_integrity.verify_follow_up_cases(
            read,
            {
                "case_index": [
                    {"sample_id": "s1", "attempts": [reference, {**reference}]},
                    dataset["case_index"][1],
                ]
            },
            task,
            combined,
            deep=False,
        )
        is False
    )


async def test_current_metrics_uses_structural_report_verification(monkeypatch):
    from autoeval.reporting import case_metrics

    run_id = uuid.uuid4()
    report = SimpleNamespace(id=uuid.uuid4(), object_key="report", sha256="b" * 64)
    snapshot = SimpleNamespace(sha256="a" * 64)

    class Session:
        def __init__(self):
            self.scalar_calls = 0

        async def scalar(self, statement):
            self.scalar_calls += 1
            return report if self.scalar_calls == 1 else snapshot

        async def get(self, model, identifier):
            return SimpleNamespace(id=identifier)

    captured = {}

    async def report_status(settings, rep, run, snap, *, verify_case_evidence=True):
        captured["verify_case_evidence"] = verify_case_evidence
        return "verified"

    monkeypatch.setattr(
        case_metrics,
        "read_manifest",
        lambda settings, row: {"schema_version": "task-report.v2", "datasets": []},
    )
    monkeypatch.setattr(case_metrics, "report_evidence_status", report_status)
    row = SimpleNamespace(id=uuid.uuid4(), tool_metadata={"score": 1})
    result = await case_metrics.current_metrics(Session(), SimpleNamespace(), run_id, [row])
    assert captured == {"verify_case_evidence": False}
    assert result[row.id] == (
        {"score": 1, "duration_status": "not_collected", "token_status": "not_collected"},
        None,
    )


async def test_current_metrics_reuses_cached_verified_body(monkeypatch):
    from autoeval.reporting import case_metrics

    run_id = uuid.uuid4()
    report = SimpleNamespace(id=uuid.uuid4(), object_key="report", sha256="b" * 64)
    snapshot = SimpleNamespace(sha256="a" * 64)
    body = {"schema_version": "task-report.v2", "datasets": []}

    class Session:
        def __init__(self):
            self.scalar_calls = 0

        async def scalar(self, statement):
            self.scalar_calls += 1
            return report if self.scalar_calls == 1 else snapshot

        async def get(self, model, identifier):
            return SimpleNamespace(id=identifier)

    def unexpected_read(*args, **kwargs):
        raise AssertionError("cached verified body must avoid S3 report reads")

    async def verified(settings, rep, run, snap, *, verify_case_evidence=True):
        assert verify_case_evidence is False
        return "verified"

    monkeypatch.setattr(case_metrics, "read_manifest", unexpected_read)
    monkeypatch.setattr(case_metrics, "report_evidence_status", verified)
    monkeypatch.setattr(
        case_metrics, "cached_verified_report_body", lambda *args, **kwargs: body
    )
    row = SimpleNamespace(id=uuid.uuid4(), tool_metadata={"score": 1})
    result = await case_metrics.current_metrics(Session(), SimpleNamespace(), run_id, [row])
    assert row.id in result


async def test_report_read_endpoints_use_structural_verification(monkeypatch):
    from autoeval.reporting import reports

    captured = []
    monkeypatch.setattr(
        reports,
        "storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )

    def verify(settings, report, run, snapshot, *, client=None, verify_case_evidence=True):
        captured.append((client is not None, verify_case_evidence))
        return "verified", None

    monkeypatch.setattr(reports, "verify_report_body_sync", verify)
    rows = [(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())]
    assert await reports.catalog_evidence(None, rows) == [("verified", None)]
    assert captured == [(True, False)]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, statement):
            return SimpleNamespace(
                one_or_none=lambda: (
                    SimpleNamespace(execution_origin="real"),
                    SimpleNamespace(),
                    SimpleNamespace(),
                )
            )

        async def scalars(self, statement):
            return SimpleNamespace(all=list)

        async def scalar(self, statement):
            return None

    async def verified_body(settings, report, run, snapshot, **kwargs):
        captured.append(kwargs)
        return "verified", None

    monkeypatch.setattr(reports, "verified_report_body", verified_body)
    monkeypatch.setattr(reports, "report_data", lambda *args, **kwargs: {"id": "fixture"})
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                sessions=Session,
                settings=SimpleNamespace(environment="development"),
            )
        ),
        state=SimpleNamespace(request_id="fixture"),
    )
    result = await reports.detail(uuid.uuid4(), request)
    assert result["data"] == {"id": "fixture"}
    assert captured[-1] == {"verify_performance_bytes": True, "verify_case_evidence": False}


async def test_live_verification_bypasses_warm_cache_when_archive_is_missing(monkeypatch):
    report_integrity._REPORT_BODY_CACHE.clear()
    run = SimpleNamespace(id=uuid.uuid4())
    snapshot = SimpleNamespace(sha256="a" * 64)
    summary = {"accuracy": 37}
    body = {
        "schema_version": "gpqa-report.v1",
        "run_id": str(run.id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": "simulation",
        "summary": summary,
        "validity": "complete",
    }
    report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="report",
        sha256="b" * 64,
        snapshot_sha256=snapshot.sha256,
        execution_origin="simulation",
        summary=summary,
        validity="complete",
    )
    state = {"missing": False}
    reads = []

    def read(settings, row, **kwargs):
        reads.append(row.object_key)
        if state["missing"]:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return body

    monkeypatch.setattr(report_integrity, "read_manifest", read)
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )
    settings = SimpleNamespace(s3_endpoint="http://s3-a", s3_bucket="bucket-a")
    assert await report_integrity.report_evidence_status(settings, report, run, snapshot) == "verified"
    state["missing"] = True
    assert await report_integrity.report_evidence_status(settings, report, run, snapshot) == "verified"
    assert len(reads) == 1
    assert (
        await report_integrity.report_evidence_status(
            settings, report, run, snapshot, use_cache=False
        )
        == "missing"
    )
    assert len(reads) == 2
    assert await report_integrity.verified_report_body(
        settings, report, run, snapshot, use_cache=False
    ) == ("missing", None)
    assert len(reads) == 3


async def test_report_review_uses_live_full_verification(monkeypatch):
    from autoeval.reporting import reports

    report_id = uuid.uuid4()
    run_id = uuid.uuid4()
    row = SimpleNamespace(
        id=report_id,
        run_id=run_id,
        execution_origin="real",
        validity="complete",
        review_status="pending",
        reviewed_by=None,
        reviewed_at=None,
        review_note=None,
    )
    run = SimpleNamespace(id=run_id, state="completed")
    snapshot = SimpleNamespace(sha256="a" * 64, canonical_body={})

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Session:
        def __init__(self):
            self.get_calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def begin(self):
            return Transaction()

        async def get(self, model, identifier, **kwargs):
            self.get_calls += 1
            return row if self.get_calls == 1 else run

        async def scalar(self, statement):
            return snapshot

    captured = {}

    async def verify(settings, rep, r, s, **kwargs):
        captured.update(kwargs)
        return "verified", None

    monkeypatch.setattr(reports, "verified_report_body", verify)
    monkeypatch.setattr(reports, "report_task_type", lambda frozen: "accuracy")
    monkeypatch.setattr(reports, "record_audit", lambda *args, **kwargs: None)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessions=Session, settings=None)),
        state=SimpleNamespace(request_id="fixture"),
    )
    result = await reports.review(
        report_id,
        reports.ReviewInput(decision="approve"),
        request,
        principal=SimpleNamespace(provider="local", login="admin"),
    )
    assert captured == {"use_cache": False}
    assert result["data"]["review_status"] == "approved"
