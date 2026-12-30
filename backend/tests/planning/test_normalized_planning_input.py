"""内部归一化 PlanningTaskSpec 生成、消费、回退与接口兼容测试。"""

import asyncio
import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoeval.planning import routes
from autoeval.planning.artifacts import preflight_matches
from autoeval.planning.planning_engine import (
    PLANNING_TASK_SPECS_FIELD,
    apply_concurrency,
    build_planning_task_specs,
    calculate,
    planning_idempotency_payload,
    planning_payload_digest,
    strip_planning_internal_fields,
)
from autoeval.planning.schemas import ApplyInput, PlanInput

FIXTURE = Path(__file__).parent / "fixtures" / "planner_golden.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
CASE_BY_NAME = {case["name"]: case for case in CASES}


AGE_WARNING = re.compile(r"服务器资源快照已 [\d.]+ 天未更新")


def _normalize(report):
    result = {key: value for key, value in report.items() if key != "generated_at"}
    result["warnings"] = [
        AGE_WARNING.sub("服务器资源快照已 <age> 天未更新", warning)
        for warning in result.get("warnings", [])
    ]
    return result


def _golden_report(case):
    return _normalize(case["report"])


def _stable(report):
    return _normalize(report)


def _accuracy_inputs(recommend=True, repeat=1):
    return {
        "target_id": "11111111-1111-1111-1111-111111111111",
        "resource_id": "22222222-2222-2222-2222-222222222222",
        "resource_kind": "customer_ssh",
        "target": {"base_url": "https://fixture.invalid/v1", "model": "TEST-no-model"},
        "dataset_concurrency": 1,
        "recommend": recommend,
        "runs": 3,
        "seed": 42,
        "tasks": [
            {
                "task_id": "gpqa",
                "dataset": "GPQA",
                "attempts": 1,
                "concurrency": 2,
                "repeat_count": repeat,
                "samples": [{"sample_id": "0"}, {"sample_id": "1"}],
                "compilation": {
                    "config": {
                        "tool": "ais_bench",
                        "subcommand": "llm_accuracy",
                        "params": {
                            "datasets": ["fixture_gpqa"],
                            "dataset_test_range": "[0:2]",
                            "batch_size": 2,
                        },
                    },
                    "locked_fields": {},
                },
            }
        ],
    }


def test_build_planning_task_specs_for_three_tools():
    cases = {
        "accuracy": CASE_BY_NAME["accuracy-r1-rec1-snap0-hist0"],
        "harbor": CASE_BY_NAME["harbor-r1-rec1-snap0-hist0"],
        "pier": CASE_BY_NAME["pier-r1-rec1-snap0-hist0"],
    }
    expected_types = {
        "accuracy": ("ais_bench", "llm_accuracy", "ais_bench/llm_accuracy", "llm"),
        "harbor": ("ais_bench", "harbor_agent", "ais_bench/harbor_agent", "agent"),
        "pier": ("pier", "pier_agent", "pier/pier_agent", "agent"),
    }
    expected_alias = {
        "accuracy": "fixture_gpqa",
        "harbor": "fixture_deepswe",
        "pier": "fixture_deepswe",
    }
    for name, case in cases.items():
        specs = build_planning_task_specs(case["inputs"])
        assert specs is not None
        assert specs["schema_version"] == 1
        assert specs["capability_revision"] == "capabilities-1"
        (spec,) = specs["tasks"]
        tool, subcommand, task_type, workload = expected_types[name]
        assert spec["task_id"] == ("gpqa" if name == "accuracy" else "deepswe")
        assert spec["group_id"] == spec["task_id"]
        assert spec["dataset"] == ("GPQA" if name == "accuracy" else "DeepSWE")
        assert (spec["tool"], spec["subcommand"], spec["task_type"], spec["workload"]) == (
            tool,
            subcommand,
            task_type,
            workload,
        )
        assert spec["dataset_alias"] == expected_alias[name]
        assert spec["history_alias"] == expected_alias[name]
        assert spec["case_count"] == 3
        assert spec["case_count_override"] == 3
        assert spec["case_limit"] == 3
        assert spec["attempts"] == 1
        assert spec["declared_case_concurrency"] is None
        assert spec["display_name"] == expected_alias[name]


def test_build_planning_task_specs_respects_recommend_for_declared_concurrency():
    keep = _accuracy_inputs(recommend=False)
    specs = build_planning_task_specs(keep)
    assert specs is not None
    assert specs["tasks"][0]["declared_case_concurrency"] == 2
    assert keep["tasks"][0]["compilation"]["config"]["params"]["batch_size"] == 2

    recommend = _accuracy_inputs(recommend=True)
    specs = build_planning_task_specs(recommend)
    assert specs is not None
    assert specs["tasks"][0]["declared_case_concurrency"] is None
    assert recommend["tasks"][0]["compilation"]["config"]["params"]["batch_size"] == 2


def test_build_planning_task_specs_returns_none_without_mutating_inputs():
    inputs = _accuracy_inputs()
    original = copy.deepcopy(inputs)
    inputs["tasks"][0]["compilation"]["config"]["tool"] = "unknown"
    malformed = copy.deepcopy(inputs)
    assert build_planning_task_specs(inputs) is None
    assert inputs == malformed

    multi = _accuracy_inputs()
    multi["tasks"][0]["compilation"]["config"]["params"]["datasets"] = ["a", "b"]
    multi_before = copy.deepcopy(multi)
    assert build_planning_task_specs(multi) is None
    assert multi == multi_before

    broken = _accuracy_inputs()
    broken["tasks"][0]["compilation"]["config"]["params"].pop("datasets")
    broken_before = copy.deepcopy(broken)
    assert build_planning_task_specs(broken) is None
    assert broken == broken_before
    assert original != inputs


def test_internal_field_helpers_preserve_old_contracts():
    from autoeval.catalog.standard_inputs import digest

    inputs = _accuracy_inputs()
    old_digest = digest(inputs)
    assert planning_payload_digest(inputs) == old_digest

    specs = build_planning_task_specs(inputs)
    augmented = {**inputs, PLANNING_TASK_SPECS_FIELD: specs}
    assert planning_payload_digest(augmented) == old_digest
    assert strip_planning_internal_fields(augmented) == inputs
    assert planning_idempotency_payload({**augmented, "intent_key": "k"}) == inputs
    assert planning_idempotency_payload(inputs) == inputs
    assert preflight_matches({**inputs, PLANNING_TASK_SPECS_FIELD: specs}, inputs) is True


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_normalized_and_raw_paths_match_golden(tmp_path, case):
    inputs = copy.deepcopy(case["inputs"])
    specs = build_planning_task_specs(inputs)
    assert specs is not None
    normalized = {**inputs, PLANNING_TASK_SPECS_FIELD: specs}
    report = calculate(
        normalized,
        case["curve"],
        case["resource"],
        case["history"],
        tmp_path,
        recommend=case["recommend"],
    )
    assert _stable(report) == _golden_report(case)
    assert report["input_sha256"] == case["report"]["input_sha256"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: {**raw, "schema_version": 999},
        lambda raw: {**raw, "capability_revision": "capabilities-0"},
        lambda raw: {**raw, "tasks": [{**raw["tasks"][0], "unknown": 1}]},
        lambda raw: {**raw, "tasks": [{**raw["tasks"][0], "case_count": 999}]},
        lambda raw: {**raw, "tasks": [{**raw["tasks"][0], "task_id": "other"}]},
        lambda raw: [{**raw["tasks"][0], "task_id": "other"}],
    ],
)
def test_invalid_normalized_specs_fall_back_to_raw_path(tmp_path, mutate):
    case = CASE_BY_NAME["accuracy-r1-rec1-snap0-hist1"]
    inputs = copy.deepcopy(case["inputs"])
    specs = build_planning_task_specs(inputs)
    assert specs is not None
    broken = mutate(copy.deepcopy(specs))
    inputs[PLANNING_TASK_SPECS_FIELD] = broken
    report = calculate(
        inputs,
        case["curve"],
        case["resource"],
        case["history"],
        tmp_path,
        recommend=case["recommend"],
    )
    assert _stable(report) == _golden_report(case)


def test_missing_normalized_field_uses_old_path(tmp_path):
    case = CASE_BY_NAME["pier-r3-rec1-snap1-hist1"]
    assert PLANNING_TASK_SPECS_FIELD not in case["inputs"]
    report = calculate(
        copy.deepcopy(case["inputs"]),
        case["curve"],
        case["resource"],
        case["history"],
        tmp_path,
        recommend=case["recommend"],
    )
    assert _stable(report) == _golden_report(case)


class _FakeSession:
    def __init__(self, row=None):
        self.row = row

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def begin(self):
        return self

    async def get(self, model, identifier):
        return self.row

    async def flush(self):
        return None


def _fake_request(session, *, normalized_specs=True):
    settings = SimpleNamespace(planning_normalized_specs=normalized_specs)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                settings=settings,
                sessions=lambda: session,
            )
        ),
        state=SimpleNamespace(request_id="test-request"),
    )
    return request


def _plan_body():
    return PlanInput(
        target_id="11111111-1111-1111-1111-111111111111",
        resource_id="22222222-2222-2222-2222-222222222222",
        resource_kind="customer_ssh",
        throughput_profile_id="33333333-3333-3333-3333-333333333333",
        tasks=[
            {
                "task_id": "gpqa",
                "dataset": "GPQA",
                "compilation_id": "44444444-4444-4444-4444-444444444444",
                "manifest_id": "55555555-5555-5555-5555-555555555555",
            }
        ],
    )


@pytest.mark.parametrize("normalized", [False, True])
def test_plan_route_only_injects_specs_when_flag_enabled(monkeypatch, normalized):
    inputs = _accuracy_inputs()
    curve = SimpleNamespace(
        kind="throughput",
        payload={
            "target_id": inputs["target_id"],
            "resource_id": inputs["resource_id"],
            "resource_kind": inputs["resource_kind"],
        },
    )
    session = _FakeSession(curve)
    captured = {}

    async def resolve_inputs(session, settings, body):
        return copy.deepcopy(inputs)

    async def enqueue(kind, payload, request):
        captured["kind"] = kind
        captured["payload"] = payload
        return {"data": {"id": "job", "state": "pending"}, "request_id": "test"}

    monkeypatch.setattr(routes, "resolve_inputs", resolve_inputs)
    monkeypatch.setattr(routes, "enqueue", enqueue)
    result = asyncio.run(
        routes.plan(_plan_body(), _fake_request(session, normalized_specs=normalized))
    )
    assert result["data"]["state"] == "pending"
    assert captured["kind"] == "plan"
    if normalized:
        assert captured["payload"][PLANNING_TASK_SPECS_FIELD]["tasks"][0]["task_id"] == "gpqa"
    else:
        assert PLANNING_TASK_SPECS_FIELD not in captured["payload"]


def test_preflight_route_never_injects_specs(monkeypatch):
    inputs = _accuracy_inputs()
    session = _FakeSession()
    captured = {}

    async def resolve_inputs(session, settings, body, **kwargs):
        return copy.deepcopy(inputs)

    async def enqueue(kind, payload, request):
        captured["kind"] = kind
        captured["payload"] = payload
        return {"data": {"id": "job", "state": "pending"}, "request_id": "test"}

    monkeypatch.setattr(routes, "resolve_inputs", resolve_inputs)
    monkeypatch.setattr(routes, "enqueue", enqueue)
    result = asyncio.run(
        routes.preflight(_plan_body(), _fake_request(session, normalized_specs=True))
    )
    assert result["data"]["state"] == "pending"
    assert captured["kind"] == "preflight"
    assert PLANNING_TASK_SPECS_FIELD not in captured["payload"]


def test_apply_plan_uses_payload_digest_and_strips_internal_field(monkeypatch):
    inputs = _accuracy_inputs()
    specs = build_planning_task_specs(inputs)
    assert specs is not None
    payload = {**inputs, PLANNING_TASK_SPECS_FIELD: specs, "intent_key": "old-key"}
    report = {
        "plan": {
            "case_concurrency": {"gpqa": 3},
            "dataset_concurrency": 1,
            "dataset_order": ["gpqa"],
        }
    }
    job = SimpleNamespace(
        kind="plan",
        state="completed",
        payload=payload,
        result={"resource_sha256": "a" * 64, "report": report},
        id="66666666-6666-6666-6666-666666666666",
    )
    fresh = SimpleNamespace(
        sha256="a" * 64,
        payload={
            "execution_ready": True,
            "supported_datasets": ["GPQA"],
            "cpu_cores": 16,
            "mem_mb": 65536,
            "disk_gb": 100,
            "network_available": 16,
        },
    )
    captured = {}

    async def current_preflight(session, payload):
        return fresh

    async def artifact(session, settings, kind, values):
        captured["kind"] = kind
        captured["values"] = values
        return SimpleNamespace(id="exec-1", sha256="b" * 64)

    monkeypatch.setattr(routes, "current_preflight", current_preflight)
    monkeypatch.setattr(routes, "artifact", artifact)
    body = ApplyInput(input_sha256=planning_payload_digest(payload))
    result = asyncio.run(
        routes.apply_plan(
            "66666666-6666-6666-6666-666666666666",
            body,
            _fake_request(_FakeSession(job)),
        )
    )
    assert result["data"]["execution_plan_id"] == "exec-1"
    assert captured["kind"] == "execution"
    execution_inputs = captured["values"]["inputs"]
    assert PLANNING_TASK_SPECS_FIELD not in execution_inputs
    assert execution_inputs["tasks"][0]["concurrency"] == 3
    assert execution_inputs["tasks"][0]["compilation"]["config"]["params"]["batch_size"] == 3
    assert PLANNING_TASK_SPECS_FIELD in job.payload
    with pytest.raises(ValueError, match="Concurrency must be an integer between 1 and 256"):
        apply_concurrency({"config": inputs["tasks"][0]["compilation"]["config"]}, 0)


def test_runtime_files_include_new_planner_modules_and_run_isolated(tmp_path):
    from autoeval.planning.planning_transport import runtime_files

    files = runtime_files()
    for name in (
        "deps/autoeval_planner/capabilities.py",
        "deps/autoeval_planner/adapters.py",
        "deps/autoeval_planner/planning_input.py",
    ):
        assert name in files
    calculation = files["planning_calculation.py"].decode()
    assert "from autoeval." not in calculation
    runtime_dir = tmp_path / "runtime"
    for name, data in files.items():
        path = runtime_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    inputs = _accuracy_inputs()
    specs = build_planning_task_specs(inputs)
    assert specs is not None
    payload = {
        "inputs": {**inputs, PLANNING_TASK_SPECS_FIELD: specs},
        "curve": {"decode_tps": 100, "max_concurrency": 4},
    }
    (runtime_dir / "request.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    script = (
        "import json, tempfile\n"
        "from planning_calculation import apply_concurrency, calculate\n"
        "pier = {'config': {'tool':'pier','subcommand':'pier_agent','params':{}}, "
        "'runtime_config':{'mounts':['/tasks']}, 'locked_fields':{'params.mounts':['/tasks']}}\n"
        "assert apply_concurrency(pier, 2)['config']['params'] == {'n_concurrent':2}\n"
        "payload = json.load(open('request.json', encoding='utf-8'))\n"
        "report = calculate(payload['inputs'], payload['curve'], None, [], tempfile.mkdtemp(), recommend=True)\n"
        "print(json.dumps({'sha': report['input_sha256'], 'order': report['plan']['dataset_order']}))\n"
    )
    env = {**os.environ, "PYTHONPATH": str(runtime_dir / "deps") + os.pathsep + str(runtime_dir)}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=runtime_dir,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["order"] == ["gpqa"]
    assert output["sha"] == planning_payload_digest(payload["inputs"])


def test_create_run_accepts_normalized_plan_payload_and_rejects_changed_inputs(monkeypatch):
    import uuid
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from autoeval.evaluation import submission
    from autoeval.planning.models import PlanningArtifact, PlanningJob
    from autoeval.resources.models import TargetBinding

    resolved = {
        "target_id": "11111111-1111-1111-1111-111111111111",
        "resource_id": "22222222-2222-2222-2222-222222222222",
        "resource_kind": "customer_ssh",
        "resource_ids": [],
        "dataset_concurrency": 1,
        "recommend": False,
        "throughput_profile_id": None,
        "runs": 100,
        "seed": 20261111,
        "target": {"base_url": "https://model.example.invalid/v1", "model": "m"},
        "tasks": [
            {
                "task_id": "gpqa",
                "dataset": "GPQA",
                "attempts": 1,
                "concurrency": 3,
                "samples": [{"sample_id": "0"}],
                "compilation": {
                    "config": {
                        "tool": "ais_bench",
                        "subcommand": "llm_accuracy",
                        "params": {
                            "datasets": ["fixture_gpqa"],
                            "batch_size": 3,
                            "max_num_workers": 1,
                        },
                    },
                    "locked_fields": {},
                },
                "execution_template": {"image_id": "img"},
                "manifest_id": str(uuid.uuid4()),
                "manifest_sha256": "b" * 64,
                "compilation_id": str(uuid.uuid4()),
                "tool": {"family": "ais_bench"},
            }
        ],
    }
    specs = build_planning_task_specs(copy.deepcopy(resolved))
    assert specs is not None
    execution_plan_id = uuid.uuid4()
    source_plan_id = uuid.uuid4()
    fresh = SimpleNamespace(
        sha256="a" * 64,
        payload={
            "execution_ready": True,
            "execution_templates": {"gpqa": {"image_id": "img"}},
            "supported_datasets": ["GPQA"],
            "cpu_cores": 16,
            "mem_mb": 65536,
            "disk_gb": 100,
            "network_available": 16,
        },
    )
    execution = SimpleNamespace(
        kind="execution",
        payload={
            "source_plan_id": str(source_plan_id),
            "resource_sha256": fresh.sha256,
            "inputs": copy.deepcopy(resolved),
            "report": {
                "plan": {
                    "case_concurrency": {"gpqa": 3},
                    "dataset_concurrency": 1,
                    "dataset_order": ["gpqa"],
                }
            },
        },
    )
    original = SimpleNamespace(
        payload={**resolved, PLANNING_TASK_SPECS_FIELD: specs, "intent_key": "old-key"}
    )
    target = SimpleNamespace(
        id=uuid.UUID(resolved["target_id"]),
        base_url="https://model.example.invalid/v1",
        remote_model="m",
        model_version_id=uuid.uuid4(),
        service_name="fixture",
        service_kind="official",
    )

    class _Session:
        def __init__(self):
            self.added = []
            self.execute = AsyncMock()

        async def scalar(self, _statement):
            return None

        async def get(self, model, _identifier):
            if model is TargetBinding:
                return target
            if model is PlanningArtifact:
                return execution
            if model is PlanningJob:
                return original
            return None

        def add(self, obj):
            self.added.append(obj)

        async def flush(self):
            from autoeval.infrastructure.models import EvaluationRun

            for obj in self.added:
                if isinstance(obj, EvaluationRun) and getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()

    settings = SimpleNamespace(
        evaluation_origin="real",
        enforce_task_budget=False,
        allowed_model_hosts=[],
        billing_execution_config=None,
    )
    body = PlanInput(
        target_id=uuid.UUID(resolved["target_id"]),
        resource_id=uuid.UUID(resolved["resource_id"]),
        resource_kind="customer_ssh",
        tasks=[
            {
                "task_id": "gpqa",
                "dataset": "GPQA",
                "compilation_id": str(uuid.uuid4()),
                "manifest_id": str(uuid.uuid4()),
            }
        ],
    )
    monkeypatch.setattr(submission, "resolve_inputs", AsyncMock(return_value=resolved))
    monkeypatch.setattr(submission, "current_preflight", AsyncMock(return_value=fresh))
    session = _Session()
    result = asyncio.run(
        submission.create_run(session, settings, body, execution_plan_id, "idem-key")
    )
    assert result["state"] == "accepted"

    changed = copy.deepcopy(resolved)
    changed["tasks"][0]["concurrency"] = 4
    monkeypatch.setattr(submission, "resolve_inputs", AsyncMock(return_value=changed))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(submission.create_run(session, settings, body, execution_plan_id, "idem-key-2"))
    assert exc.value.status_code == 409
    assert "Selected inputs changed" in exc.value.detail
