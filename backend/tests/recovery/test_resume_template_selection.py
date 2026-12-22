"""T4.4 回归：旧 Harbor 精确模板与 DeepSWE host-socket 快照的模板选择。

普通恢复必须沿用冻结模板，出现漂移时阻塞；显式手动重试才切换到当前模板，
并记录 ``using_current_template`` 与模板摘要。
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from autoeval.catalog.standard_inputs import digest
from autoeval.evaluation import resume_preview

HARBOR_TEMPLATE = {
    "family": "harbor",
    "revision": "a" * 40,
    "image_id": "sha256:" + "1" * 64,
    "readonly_mounts": [{"source": "/data/deep-swe/tasks", "target": "/data/deep-swe/tasks"}],
    "environment": {},
}
SOCKET_TEMPLATE = {
    "family": "harbor",
    "revision": "b" * 40,
    "image_id": "sha256:" + "2" * 64,
    "readonly_mounts": [{"source": "/data/deep-swe/tasks", "target": "/data/deep-swe/tasks"}],
    "environment": {
        "USER": "autoeval",
        "LOGNAME": "autoeval",
        "BFCL_PROJECT_ROOT": "/tmp/autoeval-bfcl",
    },
    "host_docker_helper": "/opt/autoeval/socket-helper",
    "shared_trial_workdir": True,
}


def harbor_task(template):
    samples = [
        {"sample_id": f"case-{index}", "sha256": str(index) * 64, "tool_case_id": f"case-{index}"}
        for index in range(2)
    ]
    return {
        "task_id": "deep",
        "dataset": "DeepSWE",
        "assigned_resource_id": "node",
        "execution_template": template,
        "attempts": 1,
        "samples": samples,
        "tool": {"family": "harbor", "revision": template.get("revision")},
        "compilation": {
            "config": {"subcommand": "harbor_agent", "params": {"path": "/data/deep-swe/tasks"}}
        },
    }


def run_and_job(task, *, run_state="cancelled"):
    run = SimpleNamespace(
        id=uuid.uuid4(), trigger_scope="local-operator:orchestration", state=run_state
    )
    job = SimpleNamespace(
        id=uuid.uuid4(), state="failed", payload=task, summary={"dispatch_reconciled": True}
    )
    snapshot = SimpleNamespace(
        canonical_body={"inputs": {"tasks": [task]}},
        sha256=digest({"inputs": {"tasks": [task]}}),
    )
    return run, job, snapshot


async def preview(task, operation, target=None, *, run_state="cancelled"):
    run, job, snapshot = run_and_job(task, run_state=run_state)
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[snapshot, None, None]),
        scalars=AsyncMock(side_effect=[[], [job], [], []]),
    )
    return await resume_preview.preview_scope(session, None, run, operation, target or {})


@pytest.mark.asyncio
async def test_legacy_harbor_template_resumes_without_reselection(monkeypatch):
    task = harbor_task(HARBOR_TEMPLATE)
    monkeypatch.setattr(resume_preview, "execution_template", lambda *_: HARBOR_TEMPLATE)
    monkeypatch.setattr(resume_preview, "follow_up_target_blocker", AsyncMock(return_value=None))
    monkeypatch.setattr(resume_preview, "follow_up_budget_blocker", AsyncMock(return_value=None))
    result = await preview(task, "resume")
    assert result.selection["blockers"] == []
    (shard,) = result.shards
    assert shard["execution_template"] == HARBOR_TEMPLATE
    assert "warnings" not in result.selection


@pytest.mark.asyncio
async def test_legacy_harbor_template_drift_blocks_resume(monkeypatch):
    task = harbor_task(HARBOR_TEMPLATE)
    changed = {**HARBOR_TEMPLATE, "image_id": "sha256:" + "9" * 64}
    monkeypatch.setattr(resume_preview, "execution_template", lambda *_: changed)
    result = await preview(task, "resume")
    assert result.selection["blockers"] == ["resource_changed"]
    # 被阻塞的普通恢复不会静默切换模板
    assert [shard["execution_template"] for shard in result.shards] == [HARBOR_TEMPLATE]


@pytest.mark.asyncio
async def test_manual_retry_switches_legacy_harbor_template_and_records_hash(monkeypatch):
    task = harbor_task(HARBOR_TEMPLATE)
    changed = {**HARBOR_TEMPLATE, "image_id": "sha256:" + "9" * 64}
    monkeypatch.setattr(resume_preview, "execution_template", lambda *_: changed)
    monkeypatch.setattr(resume_preview, "follow_up_target_blocker", AsyncMock(return_value=None))
    monkeypatch.setattr(resume_preview, "follow_up_budget_blocker", AsyncMock(return_value=None))
    result = await preview(task, "case_retry", {"dataset_key": "DeepSWE", "sample_id": "case-1"})
    assert result.selection["blockers"] == []
    assert result.selection["warnings"] == ["using_current_template"]
    assert result.selection["execution_template_sha256"] == digest(changed)
    (shard,) = result.shards
    assert shard["execution_template"] == changed
    assert [sample["sample_id"] for sample in shard["samples"]] == ["case-1"]


@pytest.mark.asyncio
async def test_frozen_host_socket_snapshot_keeps_its_execution_method(tmp_path, monkeypatch):
    node = str(uuid.uuid4())
    inventory = {
        node: {
            "executors": {
                "harbor@rev": {
                    "revision": "a" * 40,
                    "image_id": "sha256:" + "1" * 64,
                    "private_docker": True,
                    "readonly_mounts": [
                        {"source": "/data/deep-swe/tasks", "target": "/data/deep-swe/tasks"}
                    ],
                },
                "deepswe_host_socket": {
                    "revision": "b" * 40,
                    "image_id": "sha256:" + "2" * 64,
                    "host_docker_helper": "/opt/autoeval/socket-helper",
                    "readonly_mounts": [
                        {"source": "/data/deep-swe/tasks", "target": "/data/deep-swe/tasks"}
                    ],
                },
            }
        }
    }
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory), encoding="utf-8")
    settings = SimpleNamespace(planning_container_config=str(path))
    task = harbor_task(SOCKET_TEMPLATE)
    task["assigned_resource_id"] = node
    run, job, snapshot = run_and_job(task)
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[snapshot, None, None]),
        scalars=AsyncMock(side_effect=[[], [job], [], []]),
    )
    monkeypatch.setattr(resume_preview, "execution_template", _real_execution_template)
    monkeypatch.setattr(resume_preview, "follow_up_target_blocker", AsyncMock(return_value=None))
    monkeypatch.setattr(resume_preview, "follow_up_budget_blocker", AsyncMock(return_value=None))
    result = await resume_preview.preview_scope(session, settings, run, "resume", {})
    assert result.selection["blockers"] == []
    (shard,) = result.shards
    assert shard["execution_template"] == SOCKET_TEMPLATE
    assert shard["execution_template"]["host_docker_helper"] == "/opt/autoeval/socket-helper"


def _real_execution_template(settings, resource_id, task):
    from autoeval.planning.planning_transport import execution_template

    return execution_template(settings, resource_id, task)


@pytest.mark.asyncio
async def test_current_deployment_rebuilds_template_and_identity(monkeypatch):
    from autoeval.evaluation import freeze
    from autoeval.resources import deployment_templates, runtime_selection

    task = harbor_task(HARBOR_TEMPLATE)
    task["assigned_resource_id"] = str(uuid.uuid4())
    task["frozen_identity"] = {"scenario": "harbor_agent", "assets": [{"dataset_key": "deepswe"}]}
    calls = {}

    async def fake_template(_session, resource_id, **kwargs):
        calls["template"] = (resource_id, kwargs)
        return {"image_id": "sha256:" + "5" * 64}

    async def fake_selection(_session, resource_id, **kwargs):
        calls["selection"] = kwargs
        return {
            "runtime": {"image_id": "sha256:" + "5" * 64},
            "datasets": [{"dataset_key": "deepswe"}],
        }

    def fake_identity(payload):
        calls["identity_task"] = payload
        return {"digest": "d" * 64}

    monkeypatch.setattr(deployment_templates, "deployment_template", fake_template)
    monkeypatch.setattr(runtime_selection, "load_runtime_selection", fake_selection)
    monkeypatch.setattr(freeze, "build_frozen_identity", fake_identity)

    template, identity = await resume_preview.current_deployment(SimpleNamespace(), task)
    assert template == {"image_id": "sha256:" + "5" * 64}
    assert identity == {"digest": "d" * 64}
    resource_id, options = calls["template"]
    assert resource_id == uuid.UUID(task["assigned_resource_id"])
    assert options == {
        "dataset": "DeepSWE",
        "family": "harbor",
        "revision": "a" * 40,
        "mount_target": "/data/deep-swe/tasks",
    }
    assert calls["selection"]["scenario"] == "harbor_agent"
    assert calls["selection"]["tool"] == "ais_bench"
    assert calls["selection"]["dataset_keys"] == ["deepswe"]
    assert calls["identity_task"]["runtime_selection"]["datasets"] == [{"dataset_key": "deepswe"}]

    pier_task = {
        **task,
        "tool": {"family": "pier", "revision": "p" * 40},
        "execution_template": {**HARBOR_TEMPLATE, "family": "pier"},
        "frozen_identity": {"scenario": "pier_agent", "assets": [{"dataset_key": "deepswe"}]},
        "compilation": {
            "config": {"subcommand": "pier_agent", "params": {"path": "/data/deep-swe/tasks"}}
        },
    }
    await resume_preview.current_deployment(SimpleNamespace(), pier_task)
    assert calls["selection"]["tool"] == "pier"
    assert calls["selection"]["scenario"] == "pier_agent"

    monkeypatch.setattr(deployment_templates, "deployment_template", AsyncMock(return_value=None))
    assert await resume_preview.current_deployment(SimpleNamespace(), task) == (None, None)

    monkeypatch.setattr(
        deployment_templates, "deployment_template", AsyncMock(return_value={"image_id": "x"})
    )
    monkeypatch.setattr(freeze, "build_frozen_identity", lambda _task: None)
    assert await resume_preview.current_deployment(SimpleNamespace(), task) == (None, None)


@pytest.mark.asyncio
async def test_deployed_harbor_snapshot_resumes_while_identity_matches(monkeypatch):
    template = {
        **HARBOR_TEMPLATE,
        "host_docker_socket": True,
        "deployed_runtime": {"dataset_key": "deepswe", "image_reference": "registry/harbor:x"},
    }
    task = harbor_task(template)
    monkeypatch.setattr(resume_preview, "current_template_matches", AsyncMock(return_value=True))
    rebuilt = AsyncMock()
    monkeypatch.setattr(resume_preview, "current_deployment", rebuilt)
    monkeypatch.setattr(resume_preview, "follow_up_target_blocker", AsyncMock(return_value=None))
    monkeypatch.setattr(resume_preview, "follow_up_budget_blocker", AsyncMock(return_value=None))
    result = await preview(task, "resume")
    assert result.selection["blockers"] == []
    (shard,) = result.shards
    assert shard["execution_template"] == template
    rebuilt.assert_not_awaited()


@pytest.mark.asyncio
async def test_deployed_harbor_drift_blocks_resume_but_manual_retry_refreezes(monkeypatch):
    template = {
        **HARBOR_TEMPLATE,
        "host_docker_socket": True,
        "deployed_runtime": {"dataset_key": "deepswe", "image_reference": "registry/harbor:x"},
    }
    task = harbor_task(template)
    replacement = {
        **template,
        "image_id": "sha256:" + "7" * 64,
        "deployed_runtime": {
            **template["deployed_runtime"],
            "image_reference": "registry/harbor:y",
        },
    }
    identity = {"snapshot_version": "planned-run.v2", "digest": "c" * 64}
    monkeypatch.setattr(resume_preview, "current_template_matches", AsyncMock(return_value=False))
    monkeypatch.setattr(
        resume_preview, "current_deployment", AsyncMock(return_value=(replacement, identity))
    )

    blocked = await preview(task, "resume")
    assert blocked.selection["blockers"] == ["resource_changed"]
    assert [shard["execution_template"] for shard in blocked.shards] == [template]

    monkeypatch.setattr(resume_preview, "follow_up_target_blocker", AsyncMock(return_value=None))
    monkeypatch.setattr(resume_preview, "follow_up_budget_blocker", AsyncMock(return_value=None))
    retried = await preview(
        task, "case_retry", {"dataset_key": "DeepSWE", "sample_id": "case-1"}, run_state="failed"
    )
    assert retried.selection["blockers"] == []
    assert retried.selection["warnings"] == ["using_current_template"]
    assert retried.selection["execution_template_sha256"] == digest(replacement)
    (shard,) = retried.shards
    assert shard["execution_template"] == replacement
    assert shard["frozen_identity"] == identity
    assert [sample["sample_id"] for sample in shard["samples"]] == ["case-1"]
