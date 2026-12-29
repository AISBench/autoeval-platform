import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest

from autoeval.planning import planning_observations


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self):
        self.added = []

    async def scalar(self, query):
        return None

    def begin(self):
        return _Transaction()

    def add(self, row):
        self.added.append(row)


class _SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


class _Sessions:
    def __init__(self):
        self.session = _Session()

    def __call__(self):
        return _SessionContext(self.session)


def _stub_storage(monkeypatch):
    stored = {}

    def write_manifest(settings, key, raw):
        stored[key] = raw

    def read_manifest(settings, row):
        raw = stored[row.object_key]
        assert hashlib.sha256(raw).hexdigest() == row.sha256
        return json.loads(raw)

    monkeypatch.setattr(planning_observations, "write_manifest", write_manifest)
    monkeypatch.setattr(planning_observations, "read_manifest", read_manifest)
    return stored


async def test_short_secret_in_generated_metadata_does_not_block_archive(monkeypatch):
    stored = _stub_storage(monkeypatch)
    sessions = _Sessions()
    payload = {
        "files": [
            {
                "path": "job-abcd.log",
                "content": "completed without credential",
                "sha256": "abcd" + "0" * 60,
                "preview_sha256": "abcd" + "1" * 60,
                "digest": "abcd",
            }
        ]
    }
    run_id, child_id = uuid.uuid4(), uuid.uuid4()
    await planning_observations.archive_native_bundle(
        sessions,
        SimpleNamespace(s3_bucket="bucket"),
        run_id,
        child_id,
        "job-outputs",
        payload,
        "abcd",
    )
    assert len(stored) == 1
    key, raw = next(iter(stored.items()))
    bundle = json.loads(raw)
    assert bundle["files"] == payload["files"]
    assert bundle["run_id"] == str(run_id)
    assert key.startswith(f"job-outputs/{run_id}/{child_id}/")
    row = sessions.session.added[0]
    assert row.sha256 == hashlib.sha256(raw).hexdigest()


async def test_long_secret_in_digest_fields_is_not_treated_as_content(monkeypatch):
    stored = _stub_storage(monkeypatch)
    secret = "abcdef12"
    payload = {
        "files": [
            {
                "sha256": secret + "0" * 56,
                "preview_sha256": secret + "1" * 56,
                "digest": secret,
                "content": "clean evidence",
            }
        ]
    }
    await planning_observations.archive_native_bundle(
        _Sessions(),
        SimpleNamespace(s3_bucket="bucket"),
        uuid.uuid4(),
        uuid.uuid4(),
        "job-outputs",
        payload,
        secret,
    )
    assert len(stored) == 1


async def test_long_secret_only_in_file_sha256_does_not_block_archive(monkeypatch):
    stored = _stub_storage(monkeypatch)
    secret = "abcdef12"
    payload = {
        "files": [
            {
                "path": "large-output.log",
                "size": 65537,
                "content": "clean evidence",
                "file_sha256": secret + "0" * 56,
            }
        ]
    }
    await planning_observations.archive_native_bundle(
        _Sessions(),
        SimpleNamespace(s3_bucket="bucket"),
        uuid.uuid4(),
        uuid.uuid4(),
        "job-outputs",
        payload,
        secret,
    )
    assert len(stored) == 1
    raw = next(iter(stored.values()))
    assert json.loads(raw)["files"] == payload["files"]


@pytest.mark.parametrize(
    "payload",
    [
        {"files": [{"path": "job.log", "content": "api key abcdef12"}]},
        {"trials": [{"result": {"nested": ["clean", {"log": "abcdef12"}]}}]},
    ],
)
async def test_long_secret_in_evidence_content_blocks_archive(monkeypatch, payload):
    stored = _stub_storage(monkeypatch)
    with pytest.raises(ValueError, match="Credential found in native evidence"):
        await planning_observations.archive_native_bundle(
            _Sessions(),
            SimpleNamespace(s3_bucket="bucket"),
            uuid.uuid4(),
            uuid.uuid4(),
            "job-outputs",
            payload,
            "abcdef12",
        )
    assert stored == {}


@pytest.mark.parametrize("field", ["redacted_sha256", "original_sha256", "sample_sha256"])
async def test_process_hash_prefix_is_not_credential_content(monkeypatch, field):
    stored = _stub_storage(monkeypatch)
    payload = {"files": [{field: "abcdef12" + "0" * 56, "content": "ok"}]}
    await planning_observations.archive_native_bundle(
        _Sessions(),
        SimpleNamespace(s3_bucket="bucket"),
        uuid.uuid4(),
        uuid.uuid4(),
        "job-outputs",
        payload,
        "abcdef12",
    )
    assert len(stored) == 1


@pytest.mark.parametrize(
    "evidence,secret",
    [
        ({"content": "Authorization: Bearer abcd"}, "abcd"),
        ({"result": {"answer": "abcd"}}, "abcd"),
        ({"content": '{"answer":"abc\\u0064ef12"}'}, "abcdef12"),
        ({"content": '{"ok":1}\n{"note":"abc\\u0064"}\n'}, "abcd"),
        ({"content": '{"digest":"abc\\u0064ef12"}'}, "abcdef12"),
        ({"result": {"digest": "abcdef12"}}, "abcdef12"),
        ({"sha256": {"log": "abcdef12"}}, "abcdef12"),
        ({"file_sha256": "log containing abcdef12"}, "abcdef12"),
        ({"nested": {"abcdef12": "value"}}, "abcdef12"),
        ({"nested": {"abcd": "value"}}, "abcd"),
        ({"abcdef12": "value"}, "abcdef12"),
        ({"nested": {"files": {"digest": "abcdef12"}}}, "abcdef12"),
    ],
)
async def test_native_content_cannot_bypass_credential_check(monkeypatch, evidence, secret):
    stored = _stub_storage(monkeypatch)
    with pytest.raises(ValueError, match="Credential found"):
        await planning_observations.archive_native_bundle(
            _Sessions(),
            SimpleNamespace(s3_bucket="bucket"),
            uuid.uuid4(),
            uuid.uuid4(),
            "job-outputs",
            {"files": [evidence]},
            secret,
        )
    assert not stored


@pytest.mark.parametrize("secret", ["files", "content"])
async def test_short_key_matching_archive_field_name_is_not_a_leak(monkeypatch, secret):
    stored = _stub_storage(monkeypatch)
    await planning_observations.archive_native_bundle(
        _Sessions(),
        SimpleNamespace(s3_bucket="bucket"),
        uuid.uuid4(),
        uuid.uuid4(),
        "job-outputs",
        {"files": [{"content": "clean evidence"}]},
        secret,
    )
    assert len(stored) == 1


async def test_native_trials_check_model_key_in_addition_to_route_key(monkeypatch):
    stored = _stub_storage(monkeypatch)
    child = SimpleNamespace(
        id=uuid.uuid4(),
        payload={
            "compilation": {"config": {"subcommand": "pier_agent", "params": {}}},
            "dataset": "AutomationBench",
        },
    )
    with pytest.raises(ValueError, match="Credential found"):
        await planning_observations.archive_native(
            _Sessions(),
            SimpleNamespace(s3_bucket="bucket"),
            uuid.uuid4(),
            child,
            {"harbor_native_trials": [{"files": {"result.json": '{"note":"model-secret"}'}}]},
            "route-secret",
            model_secret="model-secret",
        )
    assert not stored


async def test_json_preview_masks_both_keys_before_hashing_and_archive(monkeypatch):
    stored = _stub_storage(monkeypatch)
    content = json.dumps({"usage": {"input_tokens": 0}, "notes": ["abcd", "model-secret"]})
    entry = {
        "path": "output/metrics.json",
        "state": "text",
        "content": content,
        "size": len(content),
        "end": len(content),
    }
    child = SimpleNamespace(id=uuid.uuid4(), summary={}, payload={"dataset": "AutomationBench"})
    await planning_observations.archive_native(
        _Sessions(),
        SimpleNamespace(s3_bucket="bucket", environment="test"),
        uuid.uuid4(),
        child,
        {"job_outputs": [entry]},
        "abcd",
        model_secret="model-secret",
    )
    (saved,) = json.loads(next(iter(stored.values())))["files"]
    assert json.loads(saved["content"]) == {
        "usage": {"input_tokens": 0},
        "notes": ["[REDACTED]", "[REDACTED]"],
    }
    assert saved["redacted_sha256"] == hashlib.sha256(saved["content"].encode()).hexdigest()
