"""The actual worker bundle must see the original reply before archive preview masking."""

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from io import BytesIO
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from tokenizers import Tokenizer, models, pre_tokenizers

from autoeval.catalog import tokenizers as catalog
from autoeval.planning.planning_transport import (
    PlanningDocker,
    PlanningRemoteContainer,
    PlanningSSH,
    runtime_files,
)
from autoeval_runtime import job_tokenizer as job
from autoeval_runtime import native_predictions as native
from autoeval_runtime import planning_runtime as runtime
from autoeval_runtime import process_observer
from autoeval_runtime.automation_events import configured_tokenizer
from autoeval_runtime.debug_files import permitted, redact_json


def test_offline_worker_dependency_is_pinned_and_scoped(tmp_path, monkeypatch):
    wheel = tmp_path / job.WHEEL
    monkeypatch.delenv("AE_EXECUTOR_TOKENIZERS_WHEEL", raising=False)
    assert job.WHEEL not in runtime_files()
    original_dir = PlanningDocker("docker", "test", "image").remote_dir
    monkeypatch.setenv("AE_EXECUTOR_TOKENIZERS_WHEEL", str(wheel))
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("tokenizers/__init__.py", "")
    raw = buf.getvalue()
    wheel.write_bytes(raw)
    with pytest.raises(ValueError, match="uv.lock"):
        job.verified_wheel(wheel)
    assert job.WHEEL not in runtime_files()
    assert PlanningDocker("docker", "test", "image").remote_dir == original_dir
    monkeypatch.setattr(job, "WHEEL_SHA256", hashlib.sha256(raw).hexdigest())
    docker = PlanningDocker("docker", "test", "image")
    assert docker.files[job.WHEEL] == raw and docker.remote_dir != original_dir
    monkeypatch.delenv("AE_EXECUTOR_TOKENIZERS_WHEEL")
    assert PlanningDocker("docker", "test", "image").remote_dir == original_dir
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(job.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(job.platform, "libc_ver", lambda: ("glibc", "2.36"))
    original = sys.path.copy()
    monkeypatch.setenv("PYTHONPATH", "existing")
    with pytest.raises(InterruptedError), job.offline_dependency(tmp_path, wheel):
        path = sys.path[0]
        assert os.path.isfile(os.path.join(path, "tokenizers", "__init__.py"))
        assert os.environ["PYTHONPATH"] == path + os.pathsep + "existing"
        raise InterruptedError()
    assert not os.path.exists(path) and sys.path == original
    assert os.environ["PYTHONPATH"] == "existing"
    wheel.write_bytes(raw + b"changed")
    with pytest.raises(ValueError, match="uv.lock"), job.offline_dependency(tmp_path, wheel):
        pytest.fail("Tampered wheel was accepted")
    monkeypatch.setattr(job.platform, "libc_ver", lambda: ("glibc", "2.9"))
    with job.offline_dependency(tmp_path, wheel):
        assert sys.path == original
    monkeypatch.setattr(job.platform, "libc_ver", lambda: ("glibc", "2.36"))
    monkeypatch.setattr(job.platform, "machine", lambda: "aarch64")
    with job.offline_dependency(tmp_path, wheel):
        assert sys.path == original


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_runtime_installer_uses_stdin_and_verifies_readback(tmp_path, monkeypatch, remote):
    monkeypatch.delenv("AE_EXECUTOR_TOKENIZERS_WHEEL", raising=False)
    worker = (
        PlanningRemoteContainer(NS(workdir="/tmp/jobs", owner_id="test"), "test", "image")
        if remote
        else PlanningDocker("docker", "test", "image")
    )
    worker.remote_dir = str(tmp_path / "runtime")
    worker.files = {job.WHEEL: b"wheel bytes", "deps/pkg/example.py": b"pass"}

    def command(args, payload):
        assert args[:5] == ["exec", "-i", "test", "python3" if remote else "python", "-c"]
        assert b"wheel bytes" not in str(args).encode()
        return subprocess.run(
            [sys.executable, *args[4:]], input=payload, capture_output=True, check=True
        ).stdout

    monkeypatch.setattr(worker, "command", command)
    await worker.install_runtime()
    await worker.install_runtime()
    assert (tmp_path / "runtime" / job.WHEEL).read_bytes() == b"wheel bytes"
    assert (tmp_path / "runtime/deps/pkg/example.py").read_bytes() == b"pass"
    monkeypatch.setattr(worker, "command", lambda *_: b"{}")
    with pytest.raises(ValueError, match="readback mismatch"):
        await worker.install_runtime()


@pytest.fixture
def dispatch(monkeypatch):
    tokenizer = Tokenizer(models.WordLevel({"private-vocab": 0}, unk_token="private-vocab"))
    tokenizer.pre_tokenizer = pre_tokenizers.Split("", behavior="isolated")
    data = tokenizer.to_str().encode()
    sha = hashlib.sha256(data).hexdigest()
    model_id = str(uuid4())
    ref = {
        "model_version_id": model_id,
        "id": str(uuid4()),
        "sha256": sha,
        "size": len(data),
        "version": "v1",
        "revision": 1,
    }
    snapshot = {"model_version_id": model_id, "process_tokenizer": ref, "remote_model": "m"}

    def get_object(*, Bucket, Key):
        assert Bucket == "only" and Key == f"tokenizers/v1/{sha}/tokenizer.json"
        return {"Body": BytesIO(data)}

    monkeypatch.setattr(
        catalog, "storage", lambda settings: NS(get_object=get_object, close=lambda: None)
    )

    def spec(command="llm_accuracy", frozen=None):
        result = {
            "kind": "adaptor",
            "tool": {},
            "compilation": {
                "config": {"subcommand": command, "params": {"model": "m"}},
                "adaptor_revision": next(iter(runtime.EXECUTION_ADAPTORS)),
            },
            "credential": "runtime-only",
            **catalog.execution_tokenizer(
                NS(s3_bucket="only"), snapshot if frozen is None else frozen, command
            ),
        }
        if command != "llm_perf":
            runtime.validate_spec(result)
        return result

    return spec, snapshot, data


@pytest.mark.parametrize("command", ["llm_accuracy", "harbor_agent", "pier_agent"])
def test_bundle_and_pinned_identity(dispatch, tmp_path, monkeypatch, command):
    spec, snapshot, data = dispatch
    assert "process_tokenizer" not in spec("llm_perf")
    assert "process_tokenizer" not in spec(frozen={})
    for frozen in (
        dict(snapshot, model_version_id=str(uuid4())),
        dict(snapshot, process_tokenizer=None),
    ):
        assert spec(frozen=frozen)["process_tokenizer"] is None
    bad = spec()
    bad["process_tokenizer"]["sha256"] = "0" * 64
    with pytest.raises(ValueError):
        job.unpack(bad)
    tx = spec(command)
    raw = job.unpack(tx)
    assert data == raw and "data" not in tx["process_tokenizer"]
    assert "data" not in snapshot["process_tokenizer"]
    job.stage(tmp_path, raw)
    assert not permitted(job.FILE)
    monkeypatch.setenv("AE_PROCESS_TOKENIZER_MODEL", "wrong")
    ssh = PlanningSSH(NS(workdir="/work", owner_id="owner"))
    for name, body in runtime_files().items():
        assert ssh.sources[name] == body
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(body)
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os,sys,json
from pathlib import Path
import job_tokenizer as job
from automation_events import configured_tokenizer
from planning_runtime import validate_spec
spec=json.load(sys.stdin)
validate_spec(spec)
with job.activate(Path.cwd(),spec):
    binding=configured_tokenizer()
    assert binding[:2]==('m','sha256-'+spec['process_tokenizer']['sha256'])
    assert len(binding[2].encode("abc").ids)==3
assert os.environ['AE_PROCESS_TOKENIZER_MODEL']=='wrong'
""",
        ],
        cwd=tmp_path,
        input=json.dumps(tx),
        text=True,
        check=True,
    )
    assert not (tmp_path / job.FILE).exists()


def test_explicit_unbind_and_cleanup(dispatch, tmp_path):
    spec, snapshot, data = dispatch
    tx = spec()
    job.stage(tmp_path, job.unpack(tx))
    with job.activate(tmp_path, tx):
        assert configured_tokenizer()
        with job.activate(tmp_path / "unused", spec(frozen=dict(snapshot, process_tokenizer=None))):
            assert configured_tokenizer() is None
        assert configured_tokenizer()
    other = tmp_path / "other"
    other.mkdir()
    job.stage(other, b"x" * len(data))
    with pytest.raises(InterruptedError), job.activate(other, tx):
        assert configured_tokenizer() is None
        raise InterruptedError()
    assert not (other / job.FILE).exists()


@pytest.mark.parametrize("dataset", ["GPQA_diamond", "mmmu_pro", "future"])
@pytest.mark.parametrize("cancelled", [True, False])
def test_llm_before_redaction(dispatch, tmp_path, dataset, cancelled):
    spec = dispatch[0]()
    job.stage(tmp_path, job.unpack(spec))
    answer = "<think>abc</think>ok"
    item = {
        "uuid": "q",
        "prediction": answer,
        "data_abbr": dataset,
        "id": 0,
        "success": True,
        "output_tokens": len(answer),
        "reasoning_tokens": 3,
    }
    path = tmp_path / "predictions" / "model"
    path.mkdir(parents=True)
    file = path / "raw.jsonl"
    file.write_text(json.dumps(item))
    contract = {
        "model_abbr": "model",
        "case_ids": ["5"],
        "dataset_abbr": dataset,
        "slice_index_to_tool_id": {"0": "5"},
    }
    files = native.collect(tmp_path, contract)
    case = {
        "case_id": "5",
        "native_prediction_sha256": files[0]["sha256"],
        "status": "success",
        "score": 0,
    }
    captured = {"native_files": files, "case_contract": contract}
    if not cancelled:
        captured["unified_result"] = {"cases": [case]}
    with job.activate(tmp_path, spec):
        native.capture_predictions(captured, spec)
        masked = redact_json(file.read_bytes(), file.name, ("abc",))
        assert b"[REDACTED]" in masked
        assert not native.prediction_process(json.loads(masked), configured_tokenizer(), "m").get(
            "think_tokens"
        )
    if cancelled:
        wrong = dict(case, native_prediction_sha256="0" * 64)
        native.restore_predictions([case, wrong], captured["prediction_counts"])
        assert "process" not in wrong
    proc = case["process"]
    assert [proc[k + "_tokens"] for k in ("think", "content", "other")] == [3, 2, 15]
    assert "abc" not in json.dumps(proc) and case["score"] == 0


@pytest.mark.asyncio
async def test_stream_before_handler_drops_channels(dispatch, tmp_path):
    class Model:
        async def _parse_usage(self, data, output):
            pass

        async def generate(self, prompt, limit, output):
            for delta in [
                {"reasoning_content": "a"},
                {"reasoning_content": "bc"},
                {"content": "ok"},
            ]:
                await self._parse_usage(
                    {"id": "q", "model": "m", "choices": [{"delta": delta}]}, output
                )
            await self._parse_usage(
                {"id": "q", "usage": {"completion_tokens": 8, "reasoning_tokens": 3}}, output
            )

    class Handler:
        def get_prediction_result(self, output):
            return {"prediction": "[REDACTED]", "output_tokens": 8, "success": True}

    spec = dispatch[0]()
    job.stage(tmp_path, job.unpack(spec))
    process_observer.observe_predictions(Model, Handler, Model)
    with job.activate(tmp_path, spec):
        output = NS()
        await Model().generate(None, 8, output)
        item = Handler().get_prediction_result(output)
        assert "abc" not in json.dumps([vars(output), item])
        proc = native.prediction_process(item, configured_tokenizer(), "m")
        assert (
            proc["think_tokens"] == 3 and proc["content_tokens"] == 2 and proc["other_tokens"] == 3
        )
        assert "think_tokens" not in native.prediction_process(
            item, configured_tokenizer(), "other"
        )
        assert "think_tokens" not in native.prediction_process(
            dict(item, output_tokens=7), configured_tokenizer(), "m"
        )


def test_submit_and_child_share_only_private_file(dispatch, tmp_path):
    """Run the shipped stdin protocol. Substitute the OS launch and the benchmark only."""
    adapter = PlanningSSH(NS(workdir="/work", owner_id="owner"))
    for name, data in adapter.sources.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(data)
    tx = dispatch[0]("harbor_agent")
    script = """
import io,json,sys,uuid,os
from pathlib import Path
from unittest.mock import patch,Mock
sys.modules.setdefault('fcntl',Mock())
import job_runtime as runner, planning_runtime as runtime
from job_tokenizer import FILE
from automation_events import configured_tokenizer
runner.ROOT=Path.cwd()/'jobs'
os.environ.pop('AE_RETAINED_JOB_ROOT',None)
raw=sys.stdin.read()
tx=json.loads(raw)
def execute(folder,spec):
    assert configured_tokenizer()[:2]==("m","sha256-"+tx['process_tokenizer']['sha256'])
    assert "data" not in spec["process_tokenizer"]
    assert (folder/FILE).is_file()
    return {"observed":True}
runtime.execute=execute
for fail in (True,False):
    key=str(uuid.uuid4())
    folder=runner.ROOT/key
    sys.argv=['job_runtime.py','submit',key]
    sys.stdin=io.StringIO(raw)
    def launch(argv,**kwargs):
        assert tx['process_tokenizer']['data'] not in str(argv)
        if fail:
            raise OSError('launch failed')
        runner.child(folder)
        return Mock(pid=123)
    read=Path.read_text
    def read_text(path,*a,**kw):
        if path.name=='boot_id':
            return 'boot'
        return read(path,*a,**kw)
    with patch.object(runner,'identity',return_value='pid'),patch.object(Path,'read_text',read_text),patch.object(runner.subprocess,'Popen',launch):
        try:
            runner.main()
            assert not fail and json.loads((folder/'result.json').read_text())['observed']
        except OSError as exc:
            assert fail and str(exc)=='launch failed'
    assert not (folder/FILE).exists()
    assert all(tx['process_tokenizer']['data'] not in p.read_text() for p in folder.iterdir() if p.is_file())
"""
    subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, input=json.dumps(tx), text=True, check=True
    )
