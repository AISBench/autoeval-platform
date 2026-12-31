"""Controlled executor extension; legacy diagnostic transports keep their contract."""

import ast
import asyncio
import base64
import errno
import hashlib
import ipaddress
import json
import logging
import os
import re
import shlex
import stat
import uuid
from pathlib import Path, PurePosixPath

import autoeval_planner
from autoeval.evaluation.tool_dispatch import AGENT_FAMILIES
from autoeval.planning import container_accounts, output_mount
from autoeval.planning.debug_storage import ROOT as ARTIFACT_ROOT
from autoeval.planning.debug_storage import storage_preflight, verify_store
from autoeval.resources import ResourceBinding
from autoeval.resources.docker_executor import DockerExecutor
from autoeval.resources.models import SSHResourceBinding
from autoeval.resources.node_inventory import planning_config, shared_node
from autoeval.resources.ssh_executor import DockerBindSourceMissing, SSHExecutor
from autoeval.resources.ssh_resources import connection_for
from autoeval_runtime.job_tokenizer import WHEEL, verified_wheel
from autoeval_runtime.planning_runtime import blocking_detail, validate_spec

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
RUNTIME = PACKAGE_ROOT.parent / "autoeval_runtime" / "planning_runtime.py"
CASE_ARCHIVE_CHECK = """
import hashlib, json, posixpath, sys, tarfile

path, tag, expected = sys.argv[1:]
with tarfile.open(path, "r:") as archive:
    def member(name):
        item = archive.getmember(name)
        # docker save deduplicates identical layers using relative links.
        # Resolve only archive members, never extract to the filesystem.
        if item.issym() or item.islnk():
            base = posixpath.dirname(item.name) if item.issym() else ""
            target = posixpath.normpath(posixpath.join(base, item.linkname))
            if target.startswith(("/", "../")):
                raise ValueError("Invalid image member link")
            item = archive.getmember(target)
        if not item.isfile() or not item.size:
            raise ValueError("Missing image member")
        return archive.extractfile(item)

    manifest = json.load(member("manifest.json"))
    [image] = [row for row in manifest if tag in (row.get("RepoTags") or [])]
    config = member(image["Config"]).read()
    if "sha256:" + hashlib.sha256(config).hexdigest() != expected:
        raise ValueError("Wrong case image")
    layers = json.loads(config)["rootfs"]["diff_ids"]
    if not layers or len(layers) != len(image["Layers"]):
        raise ValueError("Incomplete case image")
    for name, digest in zip(image["Layers"], layers):
        with member(name) as stream:
            checksum = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(chunk)
            if "sha256:" + checksum.hexdigest() != digest:
                raise ValueError("Wrong layer digest")
"""

AISBENCH_TMP_CHECK = """
import os
import tempfile

os.chdir('/benchmark')
with tempfile.NamedTemporaryFile(dir='tmp', suffix='_params.py') as f:
    f.write(b'check')
    f.seek(0)
    if f.read() != b'check':
        raise OSError('readback failed')
"""

# Harbor/Pier 作业的运行中观测脚本：按 result.json 统计完成数，并给出逐 case 状态
HARBOR_PROGRESS_SCRIPT = RUNTIME.with_name("agent_stages.py").read_text(encoding="utf-8") + """
import json, math, os, sys
from pathlib import Path
from datetime import datetime, timezone

root = Path(sys.argv[1])
progress = root / "progress.json"
if progress.is_symlink():
    raise ValueError("Invalid progress path")
live = json.loads(progress.read_bytes()) if progress.is_file() else {}
if live and live.get("job_id", root.name) != root.name:
    raise ValueError("Progress belongs to another job")
if sys.argv[2:] == ["--poll"] and (live.get("stage") != "tool_running" or live.get("source")):
    print(json.dumps(live))
    raise SystemExit(0)
spec = json.loads((root / 'spec.json').read_text())
config = spec.get('compilation', {}).get('config', {})
subcommand = config.get('subcommand')
if subcommand not in ('harbor_agent', 'pier_agent'):
    print(json.dumps(live))
    raise SystemExit(0)

contract = spec.get('harbor_dispatch_contract') or {}
dataset = contract.get('dataset')
expected = set(contract.get('case_ids', []))
aliases = dict(contract.get('aliases', {}))
if subcommand == 'pier_agent':
    for case_id in expected:
        aliases.setdefault('datacurve/' + case_id, case_id)
        if len(case_id) > 32:
            for short in (case_id[:32], case_id[:32].rstrip('_-')):
                aliases.setdefault(short, case_id)
                aliases.setdefault('datacurve/' + short, case_id)
states = {}
phase_records = []
trial_scores = {}
output = Path(os.environ.get('AE_JOB_OUTPUT_DIR', root / 'output'))
for path in sorted(output.rglob('result.json')):
    if path.is_symlink() or not path.resolve().is_relative_to(output.resolve()):
        continue
    try:
        if not path.is_file() or path.stat().st_size > 2097152:
            continue
        result = json.loads(path.read_bytes())
    except (ValueError, OSError):
        continue
    if not isinstance(result, dict) or not result.get('finished_at'):
        continue
    if subcommand == 'harbor_agent':
        if 'agent_execution' not in result or 'verifier_result' not in result:
            continue
    elif not any(key in result for key in ('verifier_result', 'exception_info', 'agent_status')):
        continue
    name = result.get('task_name')
    if not isinstance(name, str) or not name:
        continue
    case_id = aliases.get(name, name)
    if subcommand == 'pier_agent' and '/' in name:
        bare = name.split('/', 1)[1]
        case_id = aliases.get(name, aliases.get(bare, bare))
    if expected and case_id not in expected:
        continue
    phase_records.append(trial_phases(case_id, path.parent.name, result))
    failed = bool(result.get('exception_info'))
    verifier = result.get('verifier_result')
    rewards = verifier.get('rewards') if isinstance(verifier, dict) else None
    reward_key = 'accuracy' if dataset == 'AutomationBench' else 'reward'
    reward = rewards.get(reward_key) if isinstance(rewards, dict) else None
    apply_failed = isinstance(rewards, dict) and rewards.get('apply_failed') == 1
    if apply_failed:
        failed = True
    states.setdefault(case_id, []).append('failed' if failed else 'succeeded')
    if (
        isinstance(reward, (int, float))
        and not isinstance(reward, bool)
        and math.isfinite(reward)
        and not apply_failed
    ):
        # 与最终报告口径保持一致：Agent 负奖励按 0 分计入
        trial_scores.setdefault(case_id, []).append(max(0.0, float(reward)))

cases = []
for case_id in sorted(states)[:1000]:
    trials = states[case_id]
    item = {
        'sample_id': case_id,
        'state': 'failed' if 'failed' in trials else 'succeeded',
    }
    scores = sorted(trial_scores.get(case_id, []))
    if scores:
        item['score'] = round(sum(scores) / len(scores), 6)
    cases.append(item)
observed_scores = [
    score
    for case_id in sorted(trial_scores)
    for score in sorted(trial_scores[case_id])
]
phases = agent_stages(phase_records, expected, config.get('params', {}).get('n_attempts', 1))
payload = {
    'job_id': root.name,
    'source': 'harbor_result_files' if subcommand == 'harbor_agent' else 'pier_result_files',
    **({'stages': phases} if phases else {}),
    'finished_case_ids': sorted(states),
    'finish_count': len(states), 'total_count': len(expected) or None,
    'observed_at': datetime.now(timezone.utc).isoformat(), 'snapshot_kind': 'live',
    'cases': cases,
}
if observed_scores:
    payload.update(
        score_count=len(observed_scores),
        score_sum=round(sum(observed_scores), 6),
        average_score=round(sum(observed_scores) / len(observed_scores), 6),
    )
if live.get("job_id") == root.name:
    for phase, stage in (live.get("stages") or {}).items():
        native = phases.get(phase, {})
        if not native.get("status") or stage.get("status") in ("succeeded", "failed", "timeout", "cancelled"):
            payload.setdefault("stages", {})[phase] = stage
    for field in ("observed_at", "snapshot_kind", "tool_exit_code", "answer_observations", "route_observation"):
        if field in live:
            payload[field] = live[field]
print(json.dumps(payload))
"""


def planner_package_files():
    """Bundle the internal Planner source for remote calculation without host installs."""
    root = Path(autoeval_planner.__file__).resolve().parent
    files = {}
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        files["deps/autoeval_planner/" + path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def runtime_files():
    """Ship exact calculation and validation source without importing the API in containers."""
    dependencies = {}
    if wheel := os.getenv("AE_EXECUTOR_TOKENIZERS_WHEEL"):
        try:
            dependencies[WHEEL] = verified_wheel(wheel)
        except (OSError, ValueError):
            logging.getLogger(__name__).warning(
                "Executor tokenizer wheel unavailable or unverified, skipping optional dependency"
            )
    source = (PACKAGE_ROOT / "catalog" / "standard_compilation.py").read_text(encoding="utf-8")
    from autoeval.catalog.adaptor_versions import RUNTIME_FIELDS

    names = {
        "COMMON", "ACCURACY", "AGENT", "PIER_TOOL_FIELDS", "PIER_PLATFORM_FIELDS", "PIER",
        "SUBCOMMAND_ALLOWED", "TOOL_BY_SUBCOMMAND", "digest", "leaves", "validate_config",
        "reject_secrets", "compilation_fields",
    }
    pieces = []
    for node in ast.parse(source).body:
        name = getattr(node, "name", None)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        if name in names:
            pieces.append(ast.get_source_segment(source, node))
    contract = "import hashlib\nimport json\n" + "\n\n".join(pieces)
    contract += f"\nRUNTIME_FIELDS = set({sorted(RUNTIME_FIELDS)!r})\n"
    engine = (
        Path(__file__)
        .with_name("planning_engine.py")
        .read_text(encoding="utf-8")
        .replace("from autoeval.catalog.standard_compilation import", "from planning_contract import")
        .replace("from autoeval.catalog.standard_inputs import", "from planning_contract import")
        .replace("from autoeval.evaluation.repetitions import", "from repetitions import")
    )
    return {
        **dependencies,
        "planning_runtime.py": RUNTIME.read_bytes(),
        "debug_files.py": RUNTIME.with_name("debug_files.py").read_bytes(),
        "performance_model.py": RUNTIME.with_name("performance_model.py").read_bytes(),
        "performance_adapter.py": RUNTIME.with_name("performance_adapter.py").read_bytes(),
        "planning_calculation.py": engine.encode(),
        "repetitions.py": (PACKAGE_ROOT / "evaluation" / "repetitions.py").read_bytes(),
        "planning_contract.py": contract.encode(),
        "beam_cpu.py": RUNTIME.with_name("beam_cpu.py").read_bytes(),
        "trial_replies.py": RUNTIME.with_name("trial_replies.py").read_bytes(),
        "answer_quality.py": RUNTIME.with_name("answer_quality.py").read_bytes(),
        "native_predictions.py": RUNTIME.with_name("native_predictions.py").read_bytes(),
        "aisbench_native.py": RUNTIME.with_name("aisbench_native.py").read_bytes(),
        "job_tokenizer.py": RUNTIME.with_name("job_tokenizer.py").read_bytes(),
        "mini_events.py": RUNTIME.with_name("mini_events.py").read_bytes(),
        "automation_events.py": RUNTIME.with_name("automation_events.py").read_bytes(),
        "process_counts.py": RUNTIME.with_name("process_counts.py").read_bytes(),
        "automation_pier.py": RUNTIME.with_name("automation_pier.py").read_bytes(),
        "process_observer.py": RUNTIME.with_name("process_observer.py").read_bytes(),
        "route_observer.py": RUNTIME.with_name("route_observer.py").read_bytes(),
        "sample_dispatch.py": RUNTIME.with_name("sample_dispatch.py").read_bytes(),
        **planner_package_files(),
    }


async def read_container_progress(adapter, job):
    key = str(uuid.UUID(job.submission_key))
    if isinstance(adapter, PlanningRemoteContainer):
        root = await adapter.job_root(key)
    else:
        root = ARTIFACT_ROOT if getattr(adapter, "debug_storage", None) else "/work/autoeval-jobs"
    # A separate SSH round trip for result files can span a short verifier
    # phase. Read the live snapshot and its native counters together.
    raw = await asyncio.to_thread(
        adapter.command,
        [
            "exec",
            adapter.container_id,
            "python3",
            "-c",
            HARBOR_PROGRESS_SCRIPT,
            root + "/" + key,
            "--poll",
        ],
    )
    value = json.loads(raw)
    if value and value.get("job_id") != key:
        raise ValueError("Progress belongs to another job")
    return value


class ArtifactExecutor(DockerExecutor):
    debug_storage = None
    runtime_python = "python3"

    async def install_runtime(self):
        # docker cp cannot see a container's tmpfs. Install inside its mount namespace.
        script = """
import base64, hashlib, json, pathlib, sys, tempfile

root = pathlib.Path(sys.argv[1])
files = json.load(sys.stdin)
root.mkdir(parents=True, exist_ok=True)
for name, encoded in files.items():
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():
        raise ValueError("Invalid runtime path")
    data = base64.b64decode(encoded, validate=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError("Runtime file conflict")
        continue
    # Another job sharing the runtime may be installing the same file concurrently.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(data)
    pathlib.Path(stream.name).replace(path)
print(json.dumps({n: hashlib.sha256((root/n).read_bytes()).hexdigest() for n in files}))
"""
        payload = json.dumps(
            {k: base64.b64encode(v).decode() for k, v in self.files.items()}
        ).encode()
        actual = json.loads(
            await asyncio.to_thread(
                self.command,
                ["exec", "-i", self.container_id, self.runtime_python, "-c", script, self.remote_dir],
                payload,
            )
        )
        if actual != {k: hashlib.sha256(v).hexdigest() for k, v in self.files.items()}:
            raise ValueError("Runtime readback mismatch")

    async def submit(self, spec, submission_key):
        if self.debug_storage:
            await asyncio.to_thread(verify_store, self, self.debug_storage)
        return await super().submit(spec, submission_key)


class PlanningRemoteContainer(ArtifactExecutor):
    """Docker lifecycle runs over pinned SSH; no host Planner execution or SFTP ambiguity."""

    def __init__(self, connection, container_id, image_id, runtime_root=None):
        super().__init__("docker", container_id, image_id)
        self.control = SSHExecutor(connection)
        self.files = {"job_runtime.py": self.runtime.read_bytes(), **runtime_files()}
        sha = hashlib.sha256(b"".join(self.files[k] for k in sorted(self.files))).hexdigest()
        root = runtime_root or "/tmp/autoeval-planning-runtime"
        path = PurePosixPath(root)
        if not path.is_absolute() or ".." in path.parts or str(path) == "/":
            raise ValueError("Planning runtime root must be an absolute directory")
        self.remote_dir = str(path / sha)

    def container_environment(self, job_root):
        return [
            "env",
            "AE_JOB_ROOT=" + job_root,
            "sh",
            "-c",
            'export PYTHONPATH="$1${PYTHONPATH:+:$PYTHONPATH}"; shift; exec "$@"',
            "autoeval-runtime",
            self.remote_dir + "/deps",
        ]

    def command(self, arguments, payload=None):
        with self.control.connect() as client:
            if arguments[0] == "exec":
                index = arguments.index(self.container_id) + 1
                if arguments[index] == "python":
                    arguments = [*arguments[:index], "python3", *arguments[index + 1 :]]
                arguments = [
                    *arguments[:index],
                    *self.container_environment(self.remote_dir + "/jobs"),
                    *arguments[index:],
                ]
            if arguments[-1] == "preflight" and payload and any(
                t.get("accuracy_mounts")
                or t.get("harbor_revision")
                or t.get("dataset") in {"GPQA", "MMMU-Pro"}
                or t.get("compilation", {}).get("config", {}).get("subcommand") in {"agentx", "llm_perf"}
                for t in (json.loads(payload) or [])
            ):
                return self.control.command(client, ["docker", *arguments], payload, timeout=300)
            return self.control.command(client, ["docker", *arguments], payload, timeout=120)

    async def validate(self, spec):
        if spec.get("kind") != "framework_smoke":
            validate_spec(spec)
        raw = await asyncio.to_thread(self.command, ["inspect", self.container_id])
        row = json.loads(raw)[0]
        if (
            row["Id"] != self.container_id
            or row["Image"] != self.image_id
            or not row["State"]["Running"]
        ):
            raise ValueError("Pinned planning container changed or stopped")

    async def job_root(self, submission_key):
        if root := getattr(self, "retained_root", None):
            return root
        if getattr(self, "debug_storage", None):
            return ARTIFACT_ROOT
        key = str(uuid.UUID(submission_key))
        runtime_root = str(PurePosixPath(self.remote_dir).parent)
        script = """import json, pathlib, re, sys
root = pathlib.Path(sys.argv[1])
found = []
if root.is_dir():
    for bucket in root.iterdir():
        if not re.fullmatch(r'[a-f0-9]{64}', bucket.name) or bucket.is_symlink():
            continue
        jobs = bucket / 'jobs'
        job = jobs / sys.argv[2]
        if jobs.is_symlink() or job.is_symlink():
            raise ValueError('Unsafe job path')
        if job.is_dir():
            found.append(str(jobs))
print(json.dumps(found))
"""
        raw = await asyncio.to_thread(
            self.command,
            ["exec", self.container_id, "python3", "-c", script, runtime_root, key],
        )
        found = json.loads(raw)
        if len(found) > 1:
            raise ValueError("Job exists in multiple pinned runtime versions")
        return found[0] if found else self.remote_dir + "/jobs"

    async def _invoke(self, action, key, payload=None):
        key = str(uuid.UUID(key))
        await self.validate({"kind": "framework_smoke", "duration_seconds": 0})
        if action in {"cancel", "cleanup"}:
            await self.install_runtime()
        root = await self.job_root(key)
        raw = await asyncio.to_thread(
            self.command,
            [
                "exec",
                "-i",
                self.container_id,
                "env",
                f"AE_JOB_ROOT={root}",
                "python3",
                self.remote_dir + "/job_runtime.py",
                action,
                key,
            ],
            json.dumps(payload).encode() if payload is not None else None,
        )
        return json.loads(raw)

    async def progress(self, job):
        return await read_container_progress(self, job)

    async def collect_log(self, job):
        """Read the owned job's bounded log tail through host SFTP."""
        import uuid

        key = str(uuid.UUID(job.submission_key))
        root = await self.job_root(key)
        script = """
import json
import pathlib
import sys
p = pathlib.Path(sys.argv[1])
assert not p.is_symlink()
p = p if p.is_file() else p.with_name('output.log')
assert not p.is_symlink()
limit = 2 * 1024 * 1024
raw = b''
size = 0
if p.is_file():
    with p.open('rb') as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - limit))
        raw = stream.read(limit)
print(json.dumps({'content': raw.decode('utf-8', errors='replace'), 'truncated': size > limit}))
"""
        return await self._read_staged_json(
            key,
            ["docker", "exec", self.container_id, "python3", "-c", script,
             root + "/" + key + "/tool.log"],
        )

    async def collect(self, job):
        """Stage large results in a host file before transfer instead of capped stdout."""
        key = str(uuid.UUID(job.submission_key))
        root = await self.job_root(key)
        return await self._read_staged_json(
            key,
            ["docker", "exec", self.container_id, *self.container_environment(root),
             "python3", self.remote_dir + "/job_runtime.py", "collect", key],
        )

    async def performance_result(self, job, kind):
        key = str(uuid.UUID(job.submission_key))
        root = await self.job_root(key)
        output = getattr(self, "host_output_path", None) or f"{root}/{key}/output"
        parsed = await self._read_staged_json(key, [
            "docker", "exec", self.container_id, "python3", self.remote_dir + "/performance_adapter.py", output, kind
        ])
        return output, parsed

    def copy_performance_file(self, output, name, destination):
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or "performances" not in relative.parts:
            raise ValueError("Invalid performance evidence path")
        # Verify the resolved path in the container before streaming the file over SSH.
        script = (
            "import pathlib,sys,shutil; root=pathlib.Path(sys.argv[1]).resolve(); "
            "p=(root/sys.argv[2]).resolve(strict=True); "
            "sys.exit(1) if not p.is_relative_to(root) or not p.is_file() else None; "
            "shutil.copyfileobj(p.open('rb'),sys.stdout.buffer)"
        )
        args = ["docker", "exec", self.container_id, "python3", "-c", script, output, name]
        with self.control.connect() as client:
            _, source, _ = client.exec_command(shlex.join(args))
            while chunk := source.read(1024 * 1024):
                destination.write(chunk)
            if source.channel.recv_exit_status() != 0:
                raise OSError("SSH performance artifact read failed")

    async def _read_staged_json(self, key, arguments):
        import uuid

        path = f"/tmp/autoeval-collect-{key}-{uuid.uuid4().hex}.json"
        command = "umask 077; set -C; " + shlex.join(arguments) + " > " + shlex.quote(path)
        limit = 16 * 1024 * 1024

        def read():
            with self.control.connect() as client:
                try:
                    self.control.command(client, ["sh", "-c", command])
                    with client.open_sftp() as sftp:
                        entry = sftp.lstat(path)
                        if not stat.S_ISREG(entry.st_mode):
                            raise ValueError("Result must be a regular file")
                        if entry.st_size > limit:
                            raise ValueError("Result too large")
                        with sftp.open(path, "rb") as stream:
                            raw = stream.read(limit + 1)
                    if len(raw) > limit:
                        raise ValueError("Result too large")
                    return json.loads(raw)
                finally:
                    try:
                        with client.open_sftp() as sftp:
                            sftp.remove(path)
                    except OSError:
                        pass

        return await asyncio.to_thread(read)

    async def preflight(self, tasks=None, *, retained_storage=True):
        await self.validate({"kind": "framework_smoke", "duration_seconds": 0})
        await self.install_runtime()
        snapshot = json.loads(
            await asyncio.to_thread(
                self.command,
                [
                    "exec",
                    "-i",
                    self.container_id,
                    "python3",
                    self.remote_dir + "/planning_runtime.py",
                    "preflight",
                ],
                json.dumps(tasks if tasks is not None else []).encode(),
            )
        )
        snapshot["planning_container"] = [self.container_id, self.image_id]
        return await storage_preflight(self, snapshot) if tasks and retained_storage else snapshot


class PlanningDocker(ArtifactExecutor):
    runtime_python = "python"

    async def job_root(self, submission_key):
        return ARTIFACT_ROOT if self.debug_storage else "/work/autoeval-jobs"

    def __init__(self, executable, container_id, image_id):
        super().__init__(executable, container_id, image_id)
        # A reused container must not see the previous wheel after an operator disables it.
        self.files = {"job_runtime.py": self.runtime.read_bytes(), **runtime_files()}
        digest = hashlib.sha256()
        for name, data in sorted(self.files.items()):
            digest.update(name.encode())
            digest.update(hashlib.sha256(data).digest())
        self.remote_dir = "/work/autoeval-runtime/" + digest.hexdigest()

    def command(self, arguments, payload=None):
        import subprocess

        if arguments[0] == "exec":
            index = arguments.index(self.container_id) + 1
            if self.debug_storage:
                arguments = [
                    *arguments[:index],
                    "env",
                    f"AE_JOB_ROOT={ARTIFACT_ROOT}",
                    *arguments[index:],
                ]
                index += 2
            arguments = [
                *arguments[:index],
                "sh",
                "-c",
                'export PYTHONPATH="$1${PYTHONPATH:+:$PYTHONPATH}"; shift; exec "$@"',
                "autoeval-runtime",
                self.remote_dir + "/deps",
                *arguments[index:],
            ]
        # Structured results are bounded independently from the diagnostic transport.
        result = subprocess.run(
            [self.executable, *arguments],
            input=payload,
            capture_output=True,
            timeout=30,
            check=True,
        )
        if len(result.stdout) > 16 * 1024 * 1024:
            raise ValueError("Controlled response too large")
        return result.stdout

    async def validate(self, spec):
        if spec.get("kind") != "framework_smoke":
            validate_spec(spec)
        await super().validate({"kind": "framework_smoke", "duration_seconds": 0})

    async def progress(self, job):
        return await read_container_progress(self, job)

    async def preflight(self, tasks=None):
        await self.validate({"kind": "framework_smoke", "duration_seconds": 0})
        await self.install_runtime()
        snapshot = json.loads(
            await asyncio.to_thread(
                self.command,
                [
                    "exec",
                    "-i",
                    self.container_id,
                    "python",
                    self.remote_dir + "/planning_runtime.py",
                    "preflight",
                ],
                json.dumps(tasks if tasks is not None else []).encode(),
            )
        )
        snapshot["planning_container"] = [self.container_id, self.image_id]
        return await storage_preflight(self, snapshot) if tasks else snapshot


class PlanningSSH(SSHExecutor):
    def __init__(self, connection):
        super().__init__(connection)
        self.sources = {self.runtime.name: self.runtime.read_bytes(), **runtime_files()}
        combined = hashlib.sha256(b"".join(self.sources.values())).hexdigest()
        self.remote_runtime = f"{self.root}/runtime/{combined}/job_runtime.py"

    def prepare(self, client):
        # Parent installs the legacy runtime with checksum validation in its own namespace.
        controlled = self.remote_runtime
        self.remote_runtime = f"{self.root}/runtime/{self.digest}.py"
        try:
            super().prepare(client)
        finally:
            self.remote_runtime = controlled
        folder = str(Path(controlled).parent).replace("\\", "/")
        self.command(
            client,
            [
                "python3",
                "-c",
                "import pathlib,sys; p=pathlib.Path(sys.argv[1]); assert not p.is_symlink(); p.mkdir(mode=0o700,exist_ok=True)",
                folder,
            ],
        )
        with client.open_sftp() as sftp:
            for name, data in self.sources.items():
                remote = folder + "/" + name
                try:
                    entry = sftp.lstat(remote)
                except FileNotFoundError:
                    with sftp.open(remote, "wx") as stream:
                        stream.write(data)
                    sftp.chmod(remote, 0o600)
                else:
                    if not stat.S_ISREG(entry.st_mode):
                        raise ValueError("Runtime must be a regular file")
                    with sftp.open(remote, "rb") as stream:
                        if stream.read(len(data) + 1) != data:
                            raise ValueError("Controlled runtime checksum mismatch")

    async def validate(self, spec):
        validate_spec(spec)

    async def preflight(self, tasks=None):
        def check():
            with self.connect() as client:
                self.prepare(client)
                path = self.remote_runtime.rsplit("/", 1)[0] + "/planning_runtime.py"
                return json.loads(
                    self.command(
                        client,
                        ["python3", path, "preflight"],
                        json.dumps(tasks if tasks is not None else []).encode(),
                    )
                )

        return await asyncio.to_thread(check)

    async def collect(self, job):
        # General results can be larger than the 1 MB diagnostic result limit.
        def collect():
            with self.connect() as client:
                self.prepare(client)
                state = json.loads(
                    self.command(
                        client,
                        [
                            "env",
                            f"AE_JOB_ROOT={self.root}/jobs",
                            "python3",
                            self.remote_runtime,
                            "collect_dispatch",
                            job.submission_key,
                        ],
                    )
                )
                if state["state"] in {"succeeded", "failed", "cancelled"}:
                    path = f"{self.root}/jobs/{job.submission_key}/result.json"
                    with client.open_sftp() as sftp:
                        try:
                            entry = sftp.lstat(path)
                        except OSError as exc:
                            if exc.errno != errno.ENOENT or state["state"] == "succeeded":
                                raise
                            return state
                        if not stat.S_ISREG(entry.st_mode):
                            raise ValueError("Result must be a regular file")
                        with sftp.open(path, "rb") as stream:
                            raw = stream.read(16 * 1024 * 1024 + 1)
                        if len(raw) > 16 * 1024 * 1024:
                            raise ValueError("Result too large")
                        state["result"] = json.loads(raw)
                return state

        return await asyncio.to_thread(collect)


async def transport(session, settings, inputs):
    if inputs["resource_kind"] == "customer_ssh":
        row = await session.get(SSHResourceBinding, inputs["resource_id"])
        if row is None:
            raise ValueError("SSH binding missing")
        from autoeval.resources.planning_containers import pinned_planning_binding

        binding = pinned_planning_binding(settings, row.id)
        return PlanningRemoteContainer(
            connection_for(row, settings),
            binding["container_id"],
            binding["image_id"],
            binding.get("runtime_root"),
        )
    row = await session.get(ResourceBinding, inputs["resource_id"])
    if row is None:
        raise ValueError("Docker binding missing")
    return PlanningDocker(settings.docker_executable, row.container_id, row.image_id)


class NodeEnvironmentUnavailable(ValueError):
    """A per-dataset registration could not be materialized on the selected node."""


class HarborDaemonUnavailable(RuntimeError):
    def __init__(self, container_id):
        super().__init__("Harbor private Docker daemon is unavailable")
        self.container_id = container_id


class RecordedContainerMissing(ValueError):
    """Docker confirmed the recorded execution container no longer exists."""


def _validated_dns_servers(values) -> list[str]:
    servers: list[str] = []
    for value in values or []:
        text = str(value).strip()
        try:
            ipaddress.ip_address(text)
        except ValueError as exc:
            raise ValueError(f"Invalid DNS server: {text!r}") from exc
        servers.append(text)
    return servers


def _validated_add_hosts(values) -> list[str]:
    mappings: list[str] = []
    for value in values or []:
        text = str(value).strip()
        host, separator, address = text.partition(":")
        if (
            not separator
            or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host)
        ):
            raise ValueError(f"Invalid add-host mapping: {text!r}")
        try:
            ipaddress.ip_address(address)
        except ValueError as exc:
            raise ValueError(f"Invalid add-host address: {text!r}") from exc
        mappings.append(f"{host}:{address}")
    return mappings


def container_network_args(template: dict) -> list[str]:
    """仅当模板或显式配置声明时注入 DNS 与 hosts；默认沿用节点 Docker DNS。"""
    args: list[str] = []
    if template.get("offline_beam"):
        return ["--network=none"]
    for server in _validated_dns_servers(template.get("dns_servers")):
        args += ["--dns", server]
    for mapping in _validated_add_hosts(template.get("add_hosts")):
        args += ["--add-host", mapping]
    return args


def template_with_network_defaults(template: dict, settings) -> dict:
    """模板显式字段优先；未声明时才使用 AE_PLANNING_DNS_SERVERS/ADD_HOSTS。"""
    merged = dict(template)
    if "dns_servers" not in merged and getattr(settings, "planning_dns_servers", None):
        merged["dns_servers"] = list(settings.planning_dns_servers)
    if "add_hosts" not in merged and getattr(settings, "planning_add_hosts", None):
        merged["add_hosts"] = list(settings.planning_add_hosts)
    return merged


class IsolatedPlanningContainer(PlanningRemoteContainer):
    """An execution container whose Docker identity is scoped to one subtask."""

    retained_root = None

    host_output_path = None
    output_probe = False

    def __init__(self, connection, owner, template):
        self.owner = str(__import__("uuid").UUID(str(owner)))
        self.template = template
        self.name = "autoeval-task-" + self.owner
        self.shared_workdir = (
            f"/var/tmp/autoeval-harbor-job-{self.owner}"
            if template.get("shared_trial_workdir") else None
        )
        super().__init__(connection, self.name, template["image_id"], self.shared_workdir)

    def _shared_workdir_command(self, client, action):
        # The SSH account also owns the private rootless daemon. Match its numeric
        # identity so mode-0700 trial directories remain accessible to both runners.
        script = """import os, pathlib, shutil, stat, sys
path = pathlib.Path(sys.argv[1])
if sys.argv[2] == 'ensure':
    path.mkdir(mode=0o700, exist_ok=True)
try:
    info = path.lstat()
except FileNotFoundError:
    if sys.argv[2] == 'remove':
        sys.exit(0)
    raise
if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
    raise ValueError('Unsafe Harbor trial directory')
if sys.argv[2] == 'remove':
    shutil.rmtree(path)
else:
    print(f'{os.getuid()}:{os.getgid()}')
"""
        return self.control.command(
            client, ["/usr/bin/python3", "-c", script, self.shared_workdir, action]
        ).decode().strip()

    def _find(self, client):
        raw = self.control.command(
            client, ["docker", "ps", "-aq", "--no-trunc", "--filter", "name=^/" + self.name + "$"]
        ).decode().splitlines()
        expected = getattr(self, "expected_container_id", None)
        if not raw:
            if expected and self.control.command(
                client, ["docker", "ps", "-aq", "--no-trunc", "--filter", "id=" + expected]
            ).strip():
                raise ValueError("Recorded task container has a different name")
            return None
        if len(raw) != 1:
            raise ValueError("Ambiguous task container")
        row = json.loads(self.control.command(client, ["docker", "inspect", raw[0]]))[0]
        if (
            (expected is not None and row["Id"] != expected)
            or row["Name"] != "/" + self.name
            or row["Image"] != self.image_id
            or (row["Config"]["Labels"] or {}).get("autoeval.dataset_execution") != self.owner
        ):
            raise NodeEnvironmentUnavailable("Task container ownership mismatch")
        return row

    def _account_mounts(self, client, identity, readonly_mounts):
        # A registered account database (or /etc mount) takes precedence.
        targets = [
            f"/etc/{db}" for db in ("passwd", "group")
            if not any(PurePosixPath(f"/etc/{db}").is_relative_to(target)
                       for _, target in readonly_mounts)
        ]
        if not targets:
            return []
        script = Path(container_accounts.__file__).read_text(encoding="utf-8")
        try:
            accounts = self.control.command(
                client, ["/usr/bin/python3", "-I", "-c", script, output_mount.ROOT,
                         self.image_id, identity], timeout=45,
            ).decode().strip()
        except RuntimeError as exc:
            raise NodeEnvironmentUnavailable("执行容器无法准备 UID/GID 映射，请检查 SSH 节点的 /usr/bin/python3 和 Docker 权限") from exc
        args = []
        for target in targets:
            source = f"{accounts}/{PurePosixPath(target).name}"
            args.extend(["--mount", f"type=bind,src={source},dst={target},readonly"])
        return args

    def _aisbench_shm_size(self, client):
        """Size /dev/shm from the execution node's real memory capacity.

        AISBench's LLM inferencer puts the whole dataset into a multiprocessing
        shared-memory segment. Docker's default 64 MiB /dev/shm is too small for
        MMMU-Pro (about 877 MiB) and other large AISBench datasets. Use an eighth
        of the node's total memory, with a 1 GiB floor for small nodes; tmpfs is
        demand-paged, so this is a capacity bound rather than a reservation.
        """
        try:
            raw = self.control.command(
                client, ["docker", "info", "--format", "{{.MemTotal}}"]
            )
        except (RuntimeError, TimeoutError) as exc:
            raise NodeEnvironmentUnavailable("environment_memory_unavailable") from exc
        try:
            total_bytes = int(raw.decode().strip())
        except (UnicodeDecodeError, ValueError) as exc:
            raise NodeEnvironmentUnavailable("environment_memory_unavailable") from exc
        if total_bytes <= 0:
            raise NodeEnvironmentUnavailable("environment_memory_unavailable")
        return max(1 << 30, total_bytes // 8)

    def _ensure(self):
        with self.control.connect() as client:
            row = self._find(client)
            if row is None:
                if getattr(self, "expected_container_id", None):
                    raise ValueError("Previously recorded task container is missing")
                try:
                    image_id = self.control.command(
                        client, ["docker", "image", "inspect", "--format", "{{.Id}}", self.image_id]
                    ).decode().strip()
                except RuntimeError as exc:
                    raise NodeEnvironmentUnavailable("shared_image_unavailable") from exc
                if image_id != self.image_id:
                    raise NodeEnvironmentUnavailable("shared_image_unavailable")
                argv = [
                    "docker", "create", "--name", self.name,
                    "--label", "autoeval.dataset_execution=" + self.owner,
                    "--workdir", "/tmp",
                    *container_network_args(self.template),
                ]
                readonly_mounts = [
                    readonly_mount_paths(mount) for mount in self.template.get("readonly_mounts", [])
                ]
                environment = self.template.get("environment", {})
                if self.host_output_path:
                    path = self.host_output_path
                    try:
                        identity = self.control.command(
                            client, output_mount.host_command(path, "prepare")
                        ).decode().strip()
                    except RuntimeError as exc:
                        raise NodeEnvironmentUnavailable("output_directory_unavailable") from exc
                    if identity in {"output_root_missing", "output_directory_not_writable",
                                    "output_directory_ownership_conflict"}:
                        raise NodeEnvironmentUnavailable(identity)
                    uid_gid = identity.split(":")
                    if len(uid_gid) != 2 or not all(i.isdecimal() for i in uid_gid):
                        raise NodeEnvironmentUnavailable("output_directory_unavailable")
                    argv += ["--mount", f"type=bind,src={path},dst={path}",
                             "--env", "AE_JOB_OUTPUT_DIR=" + path]
                    if not self.output_probe:
                        root = output_mount.workspace_root(path)
                        workspace = root + "/" + self.owner
                        argv += ["--env", "AE_RETAINED_JOB_ROOT=" + root,
                                 "--mount", f"type=bind,src={workspace},dst={workspace}"]
                    if (
                        self.template["family"] not in {"harbor", "pier"}
                        or self.template.get("rootless_docker_helper")
                        or self.template.get("host_docker_helper")
                        or self.template.get("host_docker_socket") is True
                    ):
                        # 与节点登录用户同身份运行，产物归属与平台回读一致
                        argv += ["--user", identity, "--env", "HOME=/tmp"]
                        # 数值 UID/GID 在镜像内可能没有 passwd 条目，补齐账号映射
                        argv += self._account_mounts(client, identity, readonly_mounts)
                    if self.template["family"] == "aisbench":
                        # AISBench's inferencer puts datasets into multiprocessing
                        # shared memory; Docker's 64 MiB default is insufficient.
                        argv += ["--shm-size", str(self._aisbench_shm_size(client))]
                        # AISBench writes task configs relative to /benchmark, owned by root.
                        # Give only this container's execution account a private scratch mount.
                        uid, gid = uid_gid
                        argv += [
                            "--tmpfs",
                            f"/benchmark/tmp:rw,nosuid,nodev,noexec,mode=0700,uid={uid},gid={gid}",
                        ]
                        # BFCL creates result/ and score/ while AISBench imports its tasks.
                        environment = {"BFCL_PROJECT_ROOT": "/tmp/autoeval-bfcl", **environment}
                for source, target in readonly_mounts:
                    argv += ["--mount", f"type=bind,src={source},dst={target},readonly"]
                for key, value in environment.items():
                    argv += ["--env", key + "=" + value]
                if self.template["family"] in {"harbor", "pier"}:
                    argv += ["--env", "DOCKER_HOST=unix:///tmp/autoeval-docker.sock"]
                    if helper := self.template.get("host_docker_helper"):
                        gid = self.control.command(client, [helper, "ensure", self.owner]).decode().strip()
                        if not gid.isdecimal():
                            raise ValueError("Invalid host Docker socket group")
                        identity = self._shared_workdir_command(client, "ensure")
                        path = self.shared_workdir
                        argv += [
                            "--group-add", gid, "--user", identity, "--env", "HOME=/tmp",
                            "--env", f"AE_HOST_DOCKER_OWNER={self.owner}",
                            "--mount", f"type=bind,src={path},dst={path}",
                            "--mount", "type=bind,src=/var/run/docker.sock,dst=/tmp/autoeval-docker.sock,readonly",
                            "--entrypoint", "/bin/sh", self.image_id, "-c", "exec sleep infinity",
                        ]
                    elif helper := self.template.get("rootless_docker_helper"):
                        if self.template["family"] == "pier":
                            argv += ["--env", "AE_PIER_ROOTLESS=1"]
                            if image := self.template.get("case_image"):
                                argv += ["--env", f"AE_PIER_TASK_IMAGE={image['tag']}"]
                        # A cold daemon also imports and verifies the probe and sidecar images.
                        socket = self.control.command(
                            client, [helper, "ensure", self.owner], timeout=120
                        ).decode().strip()
                        socket_path = PurePosixPath(socket)
                        if (
                            not socket_path.is_absolute()
                            or str(socket_path) != socket
                            or ".." in socket_path.parts
                            or "," in socket
                            or socket_path.parts[-2:] != (self.owner, "docker.sock")
                        ):
                            raise ValueError("Invalid Rootless Docker socket")
                        if self.template.get("shared_trial_workdir"):
                            identity = self._shared_workdir_command(client, "ensure")
                            path = self.shared_workdir
                            if not self.host_output_path:
                                argv += ["--user", identity, "--env", "HOME=/tmp"]
                            argv += ["--mount", f"type=bind,src={path},dst={path}"]
                        argv += [
                            "--mount", f"type=bind,src={socket},dst=/tmp/autoeval-docker.sock,readonly",
                            "--entrypoint", "/bin/sh", self.image_id, "-c", "exec sleep infinity",
                        ]
                    else:
                        if self.template.get("host_docker_socket") is True:
                            # 部署模式没有宿主机 helper：直接复用节点 Docker socket，
                            # 仅用于可受信外层 Runner，Case 容器不挂该 socket。
                            try:
                                self.control.command(client, ["test", "-S", "/var/run/docker.sock"])
                                socket_group = self.control.command(
                                    client, ["stat", "-c", "%g", "/var/run/docker.sock"]
                                ).decode().strip()
                            except RuntimeError as exc:
                                raise NodeEnvironmentUnavailable(
                                    "host_docker_socket_unavailable"
                                ) from exc
                            if not socket_group.isdecimal():
                                raise NodeEnvironmentUnavailable("host_docker_socket_unavailable")
                            argv += [
                                "--group-add",
                                socket_group,
                                "--mount",
                                (
                                    "type=bind,src=/var/run/docker.sock,"
                                    "dst=/tmp/autoeval-docker.sock,readonly"
                                ),
                            ]
                        argv += [self.image_id]
                else:
                    argv += ["--entrypoint", "python3", self.image_id, "-c", "import time; time.sleep(10**8)"]
                try:
                    self.control.command(client, argv)
                except DockerBindSourceMissing as exc:
                    raise NodeEnvironmentUnavailable("dataset_mount_unavailable") from exc
                row = self._find(client)
                if row is None:
                    raise RuntimeError("Task container creation could not be confirmed")
            if self.host_output_path and not output_mount.matches_mount(row, self.host_output_path):
                raise NodeEnvironmentUnavailable("output_mount_mismatch")
            if row["State"]["Status"] == "created":
                self.control.command(client, ["docker", "start", row["Id"]])
            elif not row["State"]["Running"]:
                raise ValueError("Task container stopped")
            self.container_id = row["Id"]
            self.expected_container_id = row["Id"]
            if self.host_output_path:
                if self.template["family"] == "aisbench":
                    try:
                        self.control.command(client, [
                            "docker", "exec", row["Id"], "python3", "-I", "-S", "-c",
                            "import grp, os, pwd; pwd.getpwuid(os.getuid()); grp.getgrgid(os.getgid())",
                        ])
                    except RuntimeError as exc:
                        raise NodeEnvironmentUnavailable("执行容器无法解析运行账号的 UID/GID，请检查镜像内的 python3、passwd 和 group") from exc
                    # Use the default container UID for both preflight and actual jobs.
                    try:
                        self.control.command(client, [
                            "docker", "exec", row["Id"], "python3", "-I", "-S", "-c",
                            AISBENCH_TMP_CHECK,
                        ])
                    except RuntimeError as exc:
                        raise NodeEnvironmentUnavailable(
                            "AISBench 执行账号无法读写临时目录 /benchmark/tmp"
                        ) from exc
                script = ("import os, sys, tempfile; "
                          "f = tempfile.TemporaryFile(dir=sys.argv[1]); "
                          "f.write(b'output'); f.flush(); os.fsync(f.fileno()); "
                          "f.seek(0); assert f.read() == b'output'")
                try:
                    self.control.command(client, ["docker", "exec", row["Id"],
                                                  "python3", "-c", script, self.host_output_path])
                except RuntimeError as exc:
                    raise NodeEnvironmentUnavailable("output_directory_not_writable") from exc
            return row["Id"]

    async def ensure(self):
        container_id = await asyncio.to_thread(self._ensure)
        if self.template["family"] in {"harbor", "pier"}:
            # Wait for the in-container daemon before handing the runner to the Agent tool.
            script = """
import subprocess
import time

deadline = time.monotonic() + 9
while time.monotonic() < deadline:
    try:
        probe = subprocess.run(
            ["docker", "--host", "unix:///tmp/autoeval-docker.sock", "info"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
        )
        if probe.returncode == 0:
            raise SystemExit(0)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(0.25)
raise SystemExit(1)
"""
            try:
                await asyncio.to_thread(
                    self.command, ["exec", container_id, "python3", "-c", script]
                )
            except (OSError, RuntimeError) as exc:
                raise HarborDaemonUnavailable(container_id) from exc
            if image := self.template.get("case_image"):
                await asyncio.to_thread(self._prepare_case_image, container_id, image)
        return container_id

    def _prepare_case_image(self, container_id, image):
        # Always address this job's private daemon, including during preflight.
        docker = ["docker", "exec", container_id, "docker", "--host", "unix:///tmp/autoeval-docker.sock"]
        inspect = [*docker, "image", "inspect", "--format", "{{.Id}}", image["tag"]]
        expected = image["image_id"].encode()
        with self.control.connect() as client:
            if self.output_probe:
                # Avoid unpacking multi-GB VFS layers twice within the preflight TTL.
                try:
                    self.control.command(
                        client, ["docker", "exec", container_id, "python3", "-I", "-c",
                                 CASE_ARCHIVE_CHECK, image["archive"], image["tag"], image["image_id"]],
                        timeout=120,
                    )
                except (RuntimeError, OSError) as exc:
                    raise NodeEnvironmentUnavailable("harbor_case_archive_invalid") from exc
                return
            try:
                if self.control.command(client, inspect).strip() == expected:
                    return
            except RuntimeError:
                pass  # A fresh daemon does not contain the tag yet.
            try:
                self.control.command(
                    client, [*docker, "load", "--input", image["archive"]], timeout=1200
                )
                if self.control.command(client, inspect).strip() == expected:
                    return
            except (RuntimeError, OSError) as exc:
                raise NodeEnvironmentUnavailable("harbor_private_daemon_image_import_failed") from exc
            raise NodeEnvironmentUnavailable("harbor_private_daemon_image_import_failed")

    async def preflight(self, tasks=None):
        if tasks:
            targets = [
                readonly_mount_paths(mount)[1]
                for mount in self.template.get("readonly_mounts") or []
            ]
            extra: dict = {}
            if self.template["family"] == "harbor":
                extra["harbor_mounts"] = targets
                shared = self.template.get("shared_image")
                if isinstance(shared, dict) and shared.get("harbor_revision"):
                    extra["harbor_revision"] = shared["harbor_revision"]
            elif self.template["family"] == "aisbench":
                extra["accuracy_mounts"] = targets
            if extra:
                tasks = [{**task, **extra} for task in tasks]
        result = await super().preflight(tasks, retained_storage=False)
        if not result["execution_ready"] or (
            self.template["family"] != "harbor" and not self.template.get("rootless_docker_helper")
        ):
            return result

        if self.template.get("host_docker_helper"):
            try:
                await asyncio.to_thread(
                    self.command, ["exec", self.container_id, "docker", "autoeval-check-host-images"]
                )
            except (OSError, RuntimeError):
                reason = "deepswe_host_images_unavailable"
                result["execution_ready"] = False
                result["blocking_reasons"] = [*result["blocking_reasons"], reason]
                detail = blocking_detail(reason, {"resource_id": self.owner})
                result.setdefault("blocking_details", []).append(dict(detail))
                for check in result["dataset_checks"]:
                    check["blocking_reasons"] = [*check["blocking_reasons"], reason]
                    check.setdefault("blocking_details", []).append(
                        blocking_detail(reason, {"dataset": check.get("dataset"),
                                                 "resource_id": self.owner})
                    )
            return result

        # A live daemon can still lack permission to extract a trial image layer.
        script = """
import io
import subprocess
import sys
import tarfile

archive = io.BytesIO()
with tarfile.open(fileobj=archive, mode="w") as tar:
    entry = tarfile.TarInfo("autoeval-probe")
    entry.size = 1
    tar.addfile(entry, io.BytesIO(b"1"))
docker = ["docker", "--host", "unix:///tmp/autoeval-docker.sock"]
tag = "autoeval-private-daemon-probe:" + sys.argv[1]
try:
    subprocess.run(
        docker + ["import", "-", tag], input=archive.getvalue(),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=8,
    )
finally:
    subprocess.run(
        docker + ["image", "rm", tag],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
    )
"""
        try:
            await asyncio.to_thread(
                self.command, ["exec", self.container_id, "python3", "-c", script, self.owner]
            )
        except (OSError, RuntimeError):
            reason = "harbor_private_daemon_image_import_failed"
            result["execution_ready"] = False
            result["blocking_reasons"] = [*result["blocking_reasons"], reason]
            result.setdefault("blocking_details", []).append(
                blocking_detail(reason, {"resource_id": self.owner})
            )
            for check in result["dataset_checks"]:
                check["blocking_reasons"] = [*check["blocking_reasons"], reason]
                check.setdefault("blocking_details", []).append(
                    blocking_detail(reason, {"dataset": check.get("dataset"),
                                             "resource_id": self.owner})
                )
        return result

    async def validate(self, spec):
        row = await asyncio.to_thread(self._inspect_owned)
        if row is None and getattr(self, "expected_container_id", None):
            raise RecordedContainerMissing("Previously recorded task container is missing")
        if not row or not row["State"]["Running"]:
            raise ValueError("Owned task container is unavailable")
        if self.host_output_path and not output_mount.matches_mount(row, self.host_output_path):
            raise NodeEnvironmentUnavailable("output_mount_mismatch")
        self.container_id = row["Id"]
        if self.host_output_path:
            root = output_mount.workspace_root(self.host_output_path)
            if "AE_RETAINED_JOB_ROOT=" + root in row["Config"].get("Env", []):
                path = root + "/" + self.owner
                if not any(m["Type"] == "bind" and m["Source"] == path and
                           m["Destination"] == path and m["RW"] for m in row["Mounts"]) or any(
                           m["Destination"].startswith(path + "/") for m in row["Mounts"]):
                    raise NodeEnvironmentUnavailable("workspace_mount_mismatch")
                self.retained_root = root
        if spec.get("kind") != "framework_smoke":
            validate_spec(spec)

    async def lookup(self, submission_key):
        # Ordinary inspection stays read-only. After an interrupted archive the new
        # Worker may need its own reader next to the original content-addressed files.
        from autoeval.infrastructure.contracts import JobObservation, JobRef

        job = JobRef(external_job_id=submission_key, submission_key=submission_key)
        if getattr(self, "restore_archive_reader", False):
            await self.validate({"kind": "framework_smoke"})
            await self.install_runtime()
            self.restore_archive_reader = False
        result = await self._invoke("status", submission_key)
        return JobObservation(job=job, state=result["state"], reason=result.get("reason"))

    async def collect(self, job):
        await self.validate({"kind": "framework_smoke"})
        return await super().collect(job)

    async def collect_log(self, job):
        await self.validate({"kind": "framework_smoke"})
        return await super().collect_log(job)

    def _inspect_owned(self):
        with self.control.connect() as client:
            return self._find(client)

    def _remove(self):
        with self.control.connect() as client:
            row = self._find(client)
            if row:
                if self.host_output_path and not output_mount.matches_mount(row, self.host_output_path):
                    raise NodeEnvironmentUnavailable("output_mount_mismatch")
                self.control.command(client, ["docker", "rm", "-fv", row["Id"]])
            if self._find(client) is not None:
                return False
            helper = self.template.get("host_docker_helper") or self.template.get("rootless_docker_helper")
            if helper:
                self.control.command(client, [helper, "remove", self.owner], timeout=120)
                if self.template.get("shared_trial_workdir"):
                    self._shared_workdir_command(client, "remove")
            # A recovered worker can observe a removed container before the host
            # directory cleanup has finished. The host command checks ownership.
            if self.output_probe and self.host_output_path:
                self.control.command(client, output_mount.host_command(self.host_output_path, "remove-probe"))
            return True

    async def remove(self):
        return await asyncio.to_thread(self._remove)


def executor_templates(settings, resource_id):
    return planning_config(settings).get(str(resource_id), {}).get("executors", {})


def readonly_mount_paths(mount):
    if isinstance(mount, str):
        paths = mount, mount
    elif isinstance(mount, dict) and set(mount) == {"source", "target"}:
        paths = mount["source"], mount["target"]
    else:
        raise ValueError("Invalid read-only execution mount")
    for path in paths:
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or "," in path
            or str(PurePosixPath(path)) != path
            or ".." in PurePosixPath(path).parts
            or path in {"/", "//", "/run", "/var", "/var/run"}
            or path.endswith(".sock")
        ):
            raise ValueError("Invalid read-only execution mount")
    target = PurePosixPath(paths[1])
    writable = ("/tmp", "/var/lib/docker", "/var/lib/autoeval-private-docker")
    if any(target.is_relative_to(root) or PurePosixPath(root).is_relative_to(target)
           for root in writable):
        raise ValueError("Execution mount overlaps writable runner state")
    return paths


def shared_execution_entry(runtime, node, family, task):
    mounts = node["datasets"].get(task.get("dataset"))
    params = task["compilation"]["config"].get("params", {})
    if not isinstance(mounts, list) or not mounts:
        return None
    if any(PurePosixPath(runtime.tool_root).is_relative_to(readonly_mount_paths(m)[1]) for m in mounts):
        raise ValueError("Dataset mount shadows the image tool root")
    data_path = (task["compilation"].get("runtime_config", {}).get("datasets_dir")
                 if family == "aisbench" else params.get("path"))
    if not data_path or ".." in PurePosixPath(data_path).parts or not any(
        PurePosixPath(data_path).is_relative_to(readonly_mount_paths(mount)[1])
        or PurePosixPath(readonly_mount_paths(mount)[1]).is_relative_to(data_path)
        for mount in mounts
    ):
        return None
    revision = runtime.harbor_revision if family == "harbor" else runtime.aisbench_revision
    frozen = task.get("execution_template") or {}
    if family == "harbor" and frozen.get("revision") == runtime.aisbench_revision:
        # Legacy Harbor snapshots stored the AISBench commit as the template revision.
        # Keep that identity so queued tasks are not reported as template changes.
        revision = frozen["revision"]
    return {
        **(node.get("harbor", {}) if family == "harbor" else {}),
        "image_id": runtime.image_id, "revision": revision, "readonly_mounts": mounts,
    }


def family_execution_entry(entries, family, revision):
    """Prefer the exact revision, then the family default, then any family template."""
    entry = entries.get(f"{family}@{revision}")
    if entry is None:
        entry = entries.get(family)
    if entry is None:
        entry = next(
            (
                value
                for key, value in entries.items()
                if isinstance(key, str) and key.split("@", 1)[0] == family and isinstance(value, dict)
            ),
            None,
        )
    return entry


def execution_template(settings, resource_id, task):
    from autoeval.evaluation.tool_dispatch import tool_for

    family = tool_for(task).name
    config = planning_config(settings)
    frozen = task.get("execution_template")
    if frozen and (previous := frozen.get("shared_image")) and previous != config.get("aisbench_runtime"):
        config = config.get("retained_aisbench", {}).get(previous["version"], {})
        if config.get("aisbench_runtime") != previous:
            return None
    node = config.get(str(resource_id), {})
    entries = node.get("executors", {})
    revision = task["tool"]["revision"]
    runtime = None
    # Persisted legacy tasks must still resolve against their original template.
    registration = shared_node(config, resource_id) if family in {"aisbench", "harbor"} else None
    # A frozen task keeps the execution method it was validated with; only new tasks
    # prefer an exact revision template over the host-socket helper.
    frozen_helper = bool(frozen and frozen.get("host_docker_helper"))
    host_socket = (
        family == "harbor" and task.get("dataset") == "DeepSWE"
        and not registration and "deepswe_host_socket" in entries
        and (frozen_helper or (frozen is None and entries.get(f"{family}@{revision}") is None))
    )
    if host_socket:
        entry = entries["deepswe_host_socket"]
    elif registration and (frozen is None or "shared_image" in frozen):
        runtime, node = registration
        entry = shared_execution_entry(runtime, node, family, task)
    else:
        entry = family_execution_entry(entries, family, revision)
    if not entry:
        return None
    if host_socket:
        helper = entry.get("host_docker_helper", "")
        if not re.fullmatch(r"/(?:[\w.-]+/)*[\w.-]+", helper) or ".." in PurePosixPath(helper).parts:
            raise ValueError("Invalid host Docker helper")
        if entry.get("rootless_docker_helper") or entry.get("private_docker"):
            raise ValueError("Conflicting Docker modes")
    elif family == "harbor" and entry.get("private_docker") is not True:
        return None
    image = entry.get("image_id", "")
    mounts = entry.get("readonly_mounts", [])
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("Invalid execution image")
    targets = [readonly_mount_paths(mount)[1] for mount in mounts]
    if family == "harbor" and entry.get("revision") == "eb8e0522b50c33e4d6a7bb6e5482f0de7e2f562c":
        protected = (
            "/benchmark", "/opt/autoeval-adaptor", "/opt/autoeval-harbor-093778bf",
            "/opt/venvs/harbor", "/opt/autoeval", "/opt/autoeval-r13/bin",
            "/acceptance/runtime", "/usr/local/bin",
        )
        if any(
            PurePosixPath(target).is_relative_to(root) or PurePosixPath(root).is_relative_to(target)
            for target in targets for root in protected
        ):
            raise ValueError("Execution mount shadows pinned runner code")
    if len(set(targets)) != len(targets):
        raise ValueError("Duplicate execution mount target")
    template = {
        "family": family, "revision": entry["revision"], "image_id": image,
        "readonly_mounts": mounts,
        "environment": {
            key: value for key, value in entry.get("environment", {}).items()
            if key in {"AE_VALIDATED_DATASETS", "AE_HARBOR_NETWORK_CAPACITY"}
        },
    }
    params = task.get("compilation", {}).get("config", {}).get("params", {})
    if family == "aisbench" and params.get("model_type") == "transformers_beam_cpu":
        template["offline_beam"] = True
    for key in ("dns_servers", "add_hosts"):
        values = entry.get(key)
        if values is None:
            continue
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ValueError(f"Invalid execution template {key}")
        template[key] = list(values)
    if host_socket:
        template.update(host_docker_helper=entry["host_docker_helper"], shared_trial_workdir=True)
        template["environment"].update(USER="autoeval", LOGNAME="autoeval", BFCL_PROJECT_ROOT="/tmp/autoeval-bfcl")
    if runtime:
        template["shared_image"] = runtime.model_dump()
    helper = entry.get("rootless_docker_helper")
    if helper is not None:
        if (
            family not in AGENT_FAMILIES
            or entry.get("private_docker") is not True
            or not isinstance(helper, str)
            or not re.fullmatch(r"/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", helper)
            or any(part in {".", ".."} for part in helper.split("/"))
        ):
            raise ValueError("Invalid Rootless Docker helper path")
        template["rootless_docker_helper"] = helper
        if entry.get("shared_trial_workdir") is True:
            template["shared_trial_workdir"] = True
            # The shared workdir runs under a numeric UID without a passwd entry.
            template["environment"].update(
                USER="autoeval", LOGNAME="autoeval", BFCL_PROJECT_ROOT="/tmp/autoeval-bfcl"
            )
        if entry.get("offline_case_images") is True:
            template["offline_case_images"] = True
            images = entry.get("case_image_archives", {})
            if images:
                case = images.get(task.get("dataset"))
                if (
                    not isinstance(case, dict)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9./_:-]+", case.get("tag", ""))
                    or not re.fullmatch(r"sha256:[a-f0-9]{64}", case.get("image_id", ""))
                    or case.get("archive") not in targets
                ):
                    raise ValueError("Invalid offline case image or missing read-only archive")
                template["case_image"] = {k: case[k] for k in ("archive", "tag", "image_id")}
    return template


def template_revision_matches(task, template):
    """True when a template keeps the task's contracted or frozen tool revision."""
    frozen = task.get("execution_template") or {}
    return template.get("revision") in {
        task.get("tool", {}).get("revision"),
        frozen.get("revision"),
    }


async def current_template_matches(session, settings, task):
    """复核任务冻结模板是否仍然成立。

    手工登记的模板按规划配置重算后逐字段比较；平台部署合成的模板无法从规划配置重算，
    改为用冻结身份与当前库存（Runtime 镜像、数据集资产版本/路径/绑定）逐项比较。
    """
    frozen = task.get("execution_template")
    if not frozen:
        return True
    if frozen.get("deployed_runtime"):
        from autoeval.evaluation.freeze import frozen_drift

        return not await frozen_drift(session, task, task.get("assigned_resource_id"))
    return execution_template(settings, task.get("assigned_resource_id"), task) == frozen


def _dataset_mount_priority(task, template):
    """Rank container paths, leaving file contents and readability to preflight."""
    if template.get("shared_image"):
        # shared_execution_entry already checked this dataset's registered mounts.
        return 2
    compilation = task["compilation"]
    family = template["family"]
    if family == "aisbench":
        directory = compilation.get("runtime_config", {}).get("datasets_dir")
    elif family in AGENT_FAMILIES:
        directory = compilation["config"].get("params", {}).get("path")
    else:
        return 0
    if not directory:
        return 0
    root = PurePosixPath(directory)
    # Legacy AISBench bindings often declare the common datasets_dir, while the
    # actual mount is just one dataset subdirectory (or the file inside it).
    folder = {"GPQA": "gpqa", "MMMU-Pro": "mmmu_pro"}.get(task.get("dataset"))
    expected = root / folder if folder and root.name != folder else root
    priority = 0
    for mount in template["readonly_mounts"]:
        target = PurePosixPath(readonly_mount_paths(mount)[1])
        if target.is_relative_to(expected):
            return 2
        if expected.is_relative_to(target):
            priority = 1
    return priority


def select_execution_template(settings, candidates, supported, task):
    eligible = [
        str(candidate)
        for candidate in candidates
        if supported is None or str(candidate) in supported
    ]
    best = None
    best_rank = None
    # Revision takes precedence. Keep candidate order only for equivalent bindings.
    for resource_id in eligible:
        template = execution_template(settings, resource_id, task)
        if template is None:
            continue
        rank = (template_revision_matches(task, template), _dataset_mount_priority(task, template))
        if best_rank is None or rank > best_rank:
            best = (resource_id, template)
            best_rank = rank
            if rank == (True, 2):
                break
    return best


async def isolated_transport(session, settings, resource_id, owner, template, *, container_id=None):
    row = await session.get(SSHResourceBinding, resource_id)
    if row is None:
        raise ValueError("SSH binding missing")
    adapter = IsolatedPlanningContainer(
        connection_for(row, settings), owner, template_with_network_defaults(template, settings)
    )
    adapter.expected_container_id = container_id
    return adapter
