"""Standalone Linux runtime copied beside job_runtime; never accepts shell commands."""

import hashlib
import importlib.metadata
import importlib.util
import ipaddress
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

ADAPTOR_REVISION = "955089ab32ef696c231d628f5ad0d9da28f430c4"
DEEPSWE_ADAPTOR = "db6bf10c61d28d37da32b1b122ba2c216bc8c3b7"
PIER_ADAPTOR = "e5fc4f8f8f08bc06c933b2d0b95c34db02f26e32"
PROCESS_ADAPTOR = "5d78e6b5eac8ce652b4477459858c08c8082a1d6"
PROCESS_ADAPTORS = ("dab837b8d14c4c71944478563616dbdcb7f15a72", "3b9d0b0686a47e3e8292d4a97757525271b20876", PROCESS_ADAPTOR)
LOCAL_CLI_ADAPTORS = (DEEPSWE_ADAPTOR, *PROCESS_ADAPTORS, PIER_ADAPTOR)
EXECUTION_ADAPTORS = (ADAPTOR_REVISION, *LOCAL_CLI_ADAPTORS)
PACKAGE_MODULES = {
    "autoeval-benchmark-adaptor": "autoeval_adaptor",
}


if __package__:
    from . import performance_adapter
else:
    import performance_adapter


def installed_revision(distribution):
    try:
        package = importlib.metadata.distribution(distribution)
        direct = json.loads(package.read_text("direct_url.json") or "{}")
        return direct.get("vcs_info", {}).get("commit_id")
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError, TypeError):
        return None


def planner_available():
    try:
        return importlib.util.find_spec("autoeval_planner") is not None
    except (ImportError, ValueError, OSError):
        return False


def bundled_planner_revision():
    try:
        from autoeval_planner import PLANNER_REVISION

        return PLANNER_REVISION
    except (ImportError, AttributeError):
        return None


def installed_tool_versions():
    planner = bundled_planner_revision()
    adaptor = installed_revision("autoeval-benchmark-adaptor")
    return {
        "planner": {
            "expected": planner or "bundled",
            "actual": planner,
        },
        "adaptor": {"expected": ADAPTOR_REVISION, "actual": adaptor},
    }


def package_available(distribution):
    """True when the distribution is installed and its module can be imported."""
    try:
        package = importlib.metadata.distribution(distribution)
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError, TypeError):
        return False
    module = PACKAGE_MODULES.get(distribution)
    if module is None:
        try:
            names = (package.read_text("top_level.txt") or "").split()
        except (OSError, ValueError):
            names = []
        module = names[0] if names else None
    if not module:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, OSError):
        return False


def performance_adapter_available():
    try:
        performance_adapter.adapter_digest()
    except (OSError, ValueError):
        return False
    return True


def _git_revision(root):
    try:
        return subprocess.run(
            ["git", "-c", f"safe.directory={root}", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _module_importable(params, module, root=None):
    executable = params.get("python_executable") or sys.executable
    script = f"import sys; sys.path.insert(0, sys.argv[1]); import {module}"
    arguments = [executable, "-c", script, str(root) if root is not None else ""]
    try:
        return subprocess.run(
            arguments, capture_output=True, check=False, timeout=10
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def harbor_available(params):
    return _module_importable(params, "harbor")


def harbor_actual_revision(params):
    script = """
import importlib.metadata as md, json, pathlib, subprocess, sys
import harbor
module = pathlib.Path(harbor.__file__).resolve()
checkout = next((p for p in module.parents if (p / ".git").exists()), None)
git = ["git", "-c", "safe.directory=" + str(checkout), "-C", str(checkout)]
if checkout and subprocess.run(git + ["ls-files", "--error-unmatch", str(module.relative_to(checkout))],
                               capture_output=True).returncode == 0:
    print(subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip())
else:
    package = md.distribution("harbor")
    value = json.loads(package.read_text("direct_url.json") or "{}").get("vcs_info", {}).get("commit_id")
    print(value or "")
"""
    try:
        completed = subprocess.run(
            [params.get("python_executable") or sys.executable, "-c", script],
            capture_output=True,
            timeout=10,
            check=False,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    revision = next(
        (line.strip() for line in reversed(completed.stdout.splitlines()) if line.strip()), ""
    )
    return revision if completed.returncode == 0 and revision else None


def pier_available(params):
    """Pier 场景镜像内 datacurve-pier 可导入且控制器脚本存在。"""
    return _module_importable(params, "pier")


def pier_actual_version(params):
    script = """
import importlib.metadata as md
print(md.version("datacurve-pier"))
"""
    try:
        completed = subprocess.run(
            [params.get("python_executable") or sys.executable, "-c", script],
            capture_output=True,
            timeout=10,
            check=False,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    version = next(
        (line.strip() for line in reversed(completed.stdout.splitlines()) if line.strip()), ""
    )
    return version if completed.returncode == 0 and version else None


def scorer_path(spec):
    params = spec["compilation"]["config"].get("params", {})
    reference = spec.get("tool", {}).get("scorer_reference")
    root_value = params.get("ais_bench_root")
    if not reference or not isinstance(root_value, str) or not root_value:
        return None
    root = Path(root_value).resolve()
    try:
        path = (root / reference).resolve()
        path.relative_to(root)
    except (OSError, ValueError):
        return None
    return path


def tool_available(spec):
    """Capability check: tool files exist and the entry can be imported.

    Version and scorer hash differences are reported as warnings; only missing
    executables, sources or scorers block. Returns ``(revision, reasons, warnings)``
    so the observed identity can be recorded next to the produced result.
    """
    config = spec["compilation"]["config"]
    params = config.get("params", {})
    tool = spec.get("tool", {})
    reasons, warnings = [], []
    if (
        spec["compilation"].get("adaptor_revision") in PROCESS_ADAPTORS
        and installed_revision("autoeval-benchmark-adaptor") != spec["compilation"]["adaptor_revision"]
    ):
        return None, ["process_adaptor_mismatch"], warnings
    expected = tool.get("revision")
    if config.get("subcommand") == "pier_agent":
        # Pier 场景不依赖 AISBench 源码根：只核对镜像内 Pier 与控制端可用
        if not params.get("python_executable"):
            params = {**params, "python_executable": scenario_python("pier", "pier_agent")}
        if not pier_available(params):
            return None, ["pier_unavailable"], warnings
        revision = pier_actual_version(params)
        expected_pier = spec.get("pier_version") or expected
        if revision and expected_pier and revision != expected_pier:
            warnings.append("pier_version_differs")
        return revision, reasons, warnings
    root_value = params.get("ais_bench_root")
    root = Path(root_value) if isinstance(root_value, str) and root_value else None
    if root is None or not root.is_dir():
        return None, ["tool_root_unavailable"], warnings
    if config.get("subcommand") == "harbor_agent":
        if not harbor_available(params):
            return None, ["harbor_unavailable"], warnings
        revision = harbor_actual_revision(params)
        expected_harbor = spec.get("harbor_revision") or expected
        if revision and expected_harbor and revision != expected_harbor:
            warnings.append("harbor_version_differs")
        _check_scorer(spec, tool, reasons, warnings)
        return revision, reasons, warnings
    revision = _git_revision(root)
    if revision and expected and revision != expected:
        warnings.append("tool_version_differs")
    if not _module_importable(params, "ais_bench", root):
        reasons.append("ais_bench_entry_unavailable")
    _check_scorer(spec, tool, reasons, warnings)
    return revision, reasons, warnings


def tool_identity(spec, revision, warnings):
    """Record the expected and observed tool identity beside the produced result."""
    return {
        "expected": spec.get("tool", {}).get("revision"),
        "actual": revision,
        "warnings": list(warnings),
    }


def _check_scorer(spec, tool, reasons, warnings):
    scorer = scorer_path(spec)
    if scorer is None:
        reasons.append("scorer_reference_missing")
    elif not scorer.is_file() or not os.access(scorer, os.R_OK):
        reasons.append("scorer_unavailable")
    elif tool.get("scorer_sha256"):
        try:
            digest = hashlib.sha256(scorer.read_bytes()).hexdigest()
        except OSError:
            digest = None
        if digest and digest != tool["scorer_sha256"]:
            warnings.append("scorer_hash_differs")



def adaptor_options(command=None):
    """按实际调用的适配器版本或 CLI 能力选择参数，兼容不支持 ``--local`` 的旧镜像。"""
    revision = installed_revision("autoeval-benchmark-adaptor")
    if revision in LOCAL_CLI_ADAPTORS:
        return ["--local"]
    if revision == ADAPTOR_REVISION:
        return []
    # 镜像缺少 direct_url.json 时无法从元数据判断版本，直接探测实际 CLI 能力。
    entry = list(command) if command is not None else adaptor_command()
    try:
        result = subprocess.run(
            [*entry, "--help"],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            stdout = (
                result.stdout.decode("utf-8", "replace")
                if isinstance(result.stdout, bytes)
                else str(result.stdout or "")
            )
            stderr = (
                result.stderr.decode("utf-8", "replace")
                if isinstance(result.stderr, bytes)
                else str(result.stderr or "")
            )
            help_text = stdout + stderr
            if help_text.strip():
                return ["--local"] if "--local" in help_text else []
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def configured_adaptor(path):
    entry = adaptor_command()
    return [*entry, "--config", str(path), *adaptor_options(entry)]


class AutomationSamplingMismatch(ValueError):
    """Request parameters conflict with the registered acceptance image."""


def openai_gateway_model(name):
    # Keep the complete registered route on the wire. LiteLLM otherwise consumes
    # the first segment of e.g. "volcengine/model" as a provider name.
    return f"openai/{name}" if name and not name.startswith("openai/") else name


def approved_harbor_origin(params):
    """Allow runner-side IPv4 resolution only for the job's explicit HTTPS host."""
    from urllib.parse import urlsplit

    hosts = params.get("extra_allowed_hosts")
    try:
        endpoint = urlsplit(params.get("api_base") or "")
        host = endpoint.hostname
        if (
            endpoint.scheme == "https"
            and host
            and endpoint.username is None
            and endpoint.port in (None, 443)
            and not endpoint.query
            and not endpoint.fragment
            and isinstance(hosts, list)
            and host in hosts
        ):
            return f"https://{host}"
    except ValueError:
        return None
    return None


def automation_pier_settings(params):
    """Validate the controlled HTTP client before any model request."""
    from urllib.parse import urlsplit

    options = params.get("agent_env") or {}
    models = params.get("model_names")
    base = (params.get("api_base") or "").rstrip("/")
    target = urlsplit(base)
    # Only a frozen, explicit setting may raise the cost ceiling of a trial.
    # Preserve the old per-response default for configs without a budget.
    limits = {
        "AE_AUTOMATION_MAX_REQUESTS": (32, 32),
        "AE_AUTOMATION_MAX_OUTPUT_TOKENS": (8192, 65536),
    }
    if (
        not isinstance(options, dict)
        or options.keys() - limits.keys()
        or params.get("environment_env")
        or params.get("max_retries", 0) != 0
        or params.get("n_attempts", 1) != 1
        or not isinstance(models, list)
        or len(models) != 1
        or not isinstance(models[0], str)
        or not models[0]
        or target.scheme != "https"
        or not target.hostname
        or target.username is not None
        or target.query
        or target.fragment
    ):
        raise AutomationSamplingMismatch("automationbench_sampling_mismatch")
    settings = {
        "AE_ACCEPTANCE_API_BASE": base,
        "AE_ACCEPTANCE_MODEL": models[0].removeprefix("openai/"),
        "AE_ACCEPTANCE_EFFORT": "high",
    }
    for key, (default, maximum) in limits.items():
        raw = str(options.get(key, default))
        if not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) <= maximum:
            raise AutomationSamplingMismatch("automationbench_sampling_mismatch")
        settings[key.replace("AUTOMATION", "ACCEPTANCE")] = raw
    for key, value in settings.items():
        if os.getenv(key, value).rstrip("/") != value:
            raise AutomationSamplingMismatch("automationbench_sampling_mismatch")
    return settings


def automation_pier_tasks(params, case_ids, destination=None):
    """Use the loaded offline base only for the supported COPY-only task format."""
    import tomllib

    names = params.get("task_names")
    if (
        not isinstance(names, list)
        or not names
        or not isinstance(case_ids, list)
        or len(names) != len(case_ids)
        or not all(isinstance(name, str) for name in names + case_ids)
        or len(set(names)) != len(names)
        or set(names) != set(case_ids)
    ):
        raise ValueError("AutomationBench task selection mismatch")
    # The compiler preserves user order, while dispatch freezes manifest order.
    root = Path(params["path"]).resolve(strict=True)
    for name in case_ids:
        if not name or name in (".", "..") or Path(name).name != name:
            raise ValueError("Invalid task name")
        task = root / name
        if task.is_symlink() or any(item.is_symlink() for item in task.rglob("*")):
            raise ValueError("Invalid task path")
        raw = (task / "task.toml").read_text(encoding="utf-8")
        definition = tomllib.loads(raw)
        if definition["task"]["name"] != "automationbench/" + name:
            raise ValueError("AutomationBench task identity mismatch")
        for file in (
            "tests/test.sh",
            "tests/evaluation_input.json",
            "environment/runtime_input.json",
            "environment/official_record.json",
        ):
            if not (task / file).is_file():
                raise ValueError("AutomationBench input missing")
        lines = (task / "environment/Dockerfile").read_text(encoding="utf-8").splitlines()
        if (
            len(lines) != 3
            or not lines[0].startswith("FROM ")
            or lines[1:]
            != ["COPY runtime_input.json official_record.json /opt/task/", "WORKDIR /opt/task"]
            or "[environment]" not in raw
            or definition.get("environment", {}).get("docker_image")
        ):
            raise ValueError("Unsupported AutomationBench task image")
        image = lines[0][5:].strip()
        if os.getenv("AE_PIER_TASK_IMAGE", image) != image:
            raise ValueError("AutomationBench image differs from the frozen template")
        if not image or image.startswith("-") or len(image.split()) != 1:
            raise ValueError("Invalid task image")
        if destination is not None:
            subprocess.run(
                ["docker", "image", "inspect", image], check=True, capture_output=True, timeout=30
            )
            copy = shutil.copytree(task, destination / name)
            # Never edit the registered, read-only dataset. Bind the already
            # loaded base image and copy both inputs from the trial setup.
            (copy / "task.toml").write_text(
                raw.replace(
                    "[environment]", "[environment]\ndocker_image = " + json.dumps(image), 1
                ),
                encoding="utf-8",
            )


def configure_automation_pier(params, contract, secret_path, environment, compatibility, command):
    environment.update(automation_pier_settings(params))
    destination = secret_path.parent / "automation-tasks"
    # For a full manifest there may be no explicit tool-side filter.
    params.setdefault("task_names", contract["case_ids"])
    automation_pier_tasks(params, contract["case_ids"], destination)
    params.update(
        path=str(destination),
        task_names=list(contract["case_ids"]),
        api_key="private-runtime-credential",
    )
    environment["AE_PIER_CREDENTIAL_FILE"] = str(secret_path)
    with (compatibility / "sitecustomize.py").open("a", encoding="utf-8") as stream:
        stream.write(
            "import os, sys\n"
            "if os.path.basename(sys.argv[0]) == 'pier' and sys.argv[1:2] == ['run']:\n"
            "    from pier.trial.trial import Trial\n"
            "    from automation_pier import bind_trial\n"
            "    bind_trial(Trial)\n"
        )
    # The pinned adapter has a fixed default controller. Select the official
    # worker only in this CLI process, retaining its arguments and collector.
    return [
        sys.executable,
        "-c",
        (
            "from autoeval_adaptor.tools.pier import pier_agent; "
            "pier_agent.AGENT_IMPORT_PATH='automation_pier:AutomationBenchOfficialAgent'; "
            "from autoeval_adaptor.cli import main; raise SystemExit(main())"
        ),
        *command[command.index("--config") :],
    ]


def prepare_automation_sampling(params):
    """Route the official scaffold explicitly and respect the image's HTTP budget guard."""
    from urllib.parse import urlsplit

    if params.get("agent_import_path") != "automationbench_adapter.agent:AutomationBenchOfficialAgent":
        return
    # This agent ignores the top-level api_base and otherwise defaults to the
    # public endpoint. Never let a gateway credential follow that default.
    base = (params.get("api_base") or "").rstrip("/")
    options = params.get("agent_kwargs") or {}
    guarded = bool(os.getenv("AE_ACCEPTANCE_MAX_REQUESTS"))
    allowed = os.getenv("AE_ACCEPTANCE_API_BASE", "https://api.deepseek.com/v1").rstrip("/")
    # Only the registered top-level endpoint is trusted, including outside acceptance.
    target = urlsplit(base)
    if (
        not base
        or (options.get("base_url") or base).rstrip("/") != base
        or (
            guarded
            and (
                base != allowed
                or target.scheme != "https"
                or not target.hostname
                or target.username is not None
                or target.query
                or target.fragment
            )
        )
    ):
        raise AutomationSamplingMismatch("automationbench_sampling_mismatch")
    params["agent_kwargs"] = {**options, "base_url": base}
    if not guarded:
        return
    sampling = (params.get("agent_kwargs") or {}).get("sampling_args") or {}
    extra = sampling.get("extra_body") or {}
    limit = sampling.get("max_tokens", extra.get("max_tokens"))
    if (
        params.get("model_names") != [os.getenv("AE_ACCEPTANCE_MODEL")]
        or type(limit) is not int
        or str(limit) != os.getenv("AE_ACCEPTANCE_MAX_OUTPUT_TOKENS")
        or extra.get("max_tokens", limit) != limit
        or "max_completion_tokens" in sampling
        or "max_completion_tokens" in extra
        or extra.get("reasoning_effort", sampling.get("reasoning_effort")) != os.getenv("AE_ACCEPTANCE_EFFORT")
        or (extra.get("thinking", sampling.get("thinking")) or {}).get("type") != "enabled"
    ):
        raise AutomationSamplingMismatch("automationbench_sampling_mismatch")
    # Verifiers merges extra_body after renaming top-level max_tokens.
    sampling.pop("max_tokens", None)
    sampling["extra_body"] = {**extra, "max_tokens": limit}


def check_tool_environment(config, *, local=False, python_executable=None):
    """Run the pinned adaptor's dependency checks without inference or real credentials."""
    value = json.loads(json.dumps(config))
    prepare_automation_sampling(value["params"])
    with tempfile.TemporaryDirectory(prefix="autoeval-preflight-") as directory:
        value["params"]["work_dir"] = directory
        value["params"]["api_key"] = "non-generating-preflight-placeholder"
        path = Path(directory) / "config.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        path.chmod(0o600)
        command = configured_adaptor(path)
        if local and python_executable:
            command += ["--python", python_executable]
        result = subprocess.run(
            [*command, "--preflight-only"],
            capture_output=True,
            check=False,
            timeout=10,
        )
        return result.returncode == 0


def agent_bundle_available(path):
    if not path:
        return True
    try:
        bundle = Path(path)
        if bundle.is_file():
            with bundle.open("rb") as source:
                return bool(source.read(1))
        if bundle.is_dir():
            # 平台部署的宿主机辅助资产是按基础镜像拆分的依赖包目录
            return any(
                entry.is_file() and entry.stat().st_size > 0
                for entry in bundle.iterdir()
            )
        return False
    except (OSError, TypeError, ValueError):
        return False


def check_task_selection(config, mount_targets=()):
    params = config["params"]
    selection = {
        key: params[key]
        for key in ("task_names", "exclude_task_names", "n_tasks")
        if params.get(key) is not None
    }
    selection["path"] = params["path"]
    code = (
        "import asyncio,json,sys; from pathlib import Path; "
        "from harbor.models.job.config import DatasetConfig; "
        "d=json.loads(sys.argv[1]);d['path']=Path(d['path']); "
        "tasks=asyncio.run(DatasetConfig(**d).get_task_configs(disable_verification=False)); "
        "assert tasks, 'No tasks selected'; "
        "roots=[Path(p).resolve(strict=True) for p in json.loads(sys.argv[2])]; "
        "assert not roots or all(any(Path(t.path).resolve(strict=True).is_relative_to(r) "
        "for r in roots) for t in tasks), 'Task outside registered mounts'"
    )
    return (
        subprocess.run(
            [params.get("python_executable") or sys.executable, "-c", code,
             json.dumps(selection), json.dumps(mount_targets)],
            capture_output=True,
            check=False,
            timeout=5,
        ).returncode
        == 0
    )


def check_accuracy_mounts(params, targets):
    """Read the data file selected by the locked AISBench config inside a declared mount."""
    from autoeval_adaptor.discovery import resolve_dataset
    from autoeval_adaptor.errors import DiscoveryError

    root = Path(params["ais_bench_root"])
    try:
        refs = [resolve_dataset(root, name) for name in params["datasets"]]
    except DiscoveryError:
        return False
    code = r"""
import csv, importlib, itertools, json, pathlib, re, sys
root, refs, mounts, selection = json.loads(sys.argv[1])
sys.path.insert(0, root)
from ais_bench.benchmark.datasets.utils.datasets import get_data_path
last = re.fullmatch(r"\[\d+:(\d+)\]", selection or "")
required = int(last.group(1)) if last else 1
csv.field_size_limit(2**31 - 1)
for module, variable in refs:
    rows = getattr(importlib.import_module(module), variable)
    if not rows:
        sys.exit(1)
    for row in rows:
        path = pathlib.Path(get_data_path(row["path"]))
        if path.is_dir() and row.get("name"):
            path = path / row["name"]
        path = path.resolve(strict=True)
        if not any(path.is_relative_to(pathlib.Path(m).resolve()) for m in mounts):
            sys.exit(1)
        with path.open(encoding="utf-8-sig", newline="") as source:
            records = csv.reader(source, delimiter="\t" if path.suffix.lower() == ".tsv" else ",")
            next(records, None)
            if sum(1 for _ in itertools.islice(records, required)) != required:
                sys.exit(1)
"""
    inputs = [str(root), [(ref.module, ref.variable) for ref in refs], targets,
              params.get("dataset_test_range")]
    return subprocess.run(
        [params.get("python_executable") or sys.executable, "-c", code, json.dumps(inputs)],
        capture_output=True, check=False, timeout=40,
    ).returncode == 0


def scenario_python(tool, scenario):
    """场景运行镜像声明的 Python 解释器（由 Adaptor 场景描述符提供）。"""
    try:
        from autoeval_adaptor.environment.scenarios import get_scenario

        return get_scenario(tool, scenario).python or None
    except (ImportError, AttributeError, ValueError, OSError):
        return None


# Agent 子命令到 Adaptor 场景的映射（场景描述符登记在 Adaptor 包内）
AGENT_SCENARIOS = {
    "harbor_agent": ("ais_bench", "harbor_agent"),
    "pier_agent": ("pier", "pier_agent"),
}


def uses_scenario_python(task):
    """独立 Pier 镜像和平台部署的执行器都使用场景内的解释器。"""
    return task["compilation"]["config"].get("subcommand") == "pier_agent" or bool(
        (task.get("execution_template") or {}).get("deployed_runtime")
    )


def _beam_requested(params):
    return (
        params.get("model_type") == "transformers_beam_cpu"
        or params.get("url") == "https://beam.autoeval.invalid"
    )


def _beam_module(config):
    if config.get("subcommand") != "llm_accuracy" or not _beam_requested(config.get("params", {})):
        return None
    if __package__:
        from . import beam_cpu
    else:
        import beam_cpu
    return beam_cpu


def model_endpoint(params):
    """从工具参数解析被测模型服务地址（精度为 url，Agent 为 api_base）。"""
    if _beam_requested(params):
        return ""
    endpoint = str(params.get("url") or params.get("api_base") or "").strip()
    if not endpoint and params.get("host_ip"):
        port = params.get("host_port")
        endpoint = f"http://{params['host_ip']}" + (f":{port}" if port else "")
    return endpoint


def probe_model_endpoint(endpoint, timeout=5.0):
    """在评测执行环境中直连模型服务，验证 DNS/TCP/TLS/HTTP 可访问性。

    返回 ``None`` 表示可访问（任意 HTTP 响应均可，401/403 也说明服务可达）；
    返回 {"reason": ...} 表示不可访问。无端点配置时保持旧的配置行为不阻塞。
    """
    import socket
    import ssl
    import time
    from urllib.parse import urlsplit

    if not endpoint:
        return None
    target = str(endpoint).strip()
    if "://" not in target:
        target = "http://" + target
    try:
        parsed = urlsplit(target)
        host = parsed.hostname
    except ValueError:
        return {"reason": f"地址格式无效: {endpoint}"}
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not host:
        return {"reason": f"地址格式无效: {endpoint}"}
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return {"reason": f"端口无效: {endpoint}"}
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return {"reason": f"DNS 解析失败: {exc}"}
    addresses = list(dict.fromkeys(item[4][0] for item in infos if item[4]))
    if not addresses:
        return {"reason": "DNS 未返回地址"}
    deadline = time.monotonic() + timeout
    last_error = ""
    for address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            last_error = last_error or "连接超时"
            break
        sock = None
        try:
            sock = socket.create_connection((address, port), timeout=remaining)
            sock.settimeout(max(0.1, deadline - time.monotonic()))
            if scheme == "https":
                context = ssl.create_default_context()
                sock = context.wrap_socket(sock, server_hostname=host)
            path = (parsed.path.rstrip("/") or "") + "/models"
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {parsed.netloc}\r\n"
                "Connection: close\r\n"
                "User-Agent: autoeval-preflight\r\n\r\n"
            )
            sock.sendall(request.encode())
            response = bytearray()
            while b"\r\n" not in response and len(response) < 1024:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(max(0.05, remaining))
                try:
                    chunk = sock.recv(256)
                except TimeoutError:
                    break
                if not chunk:
                    break
                response.extend(chunk)
            if b"\r\n" not in response:
                last_error = "服务未返回完整 HTTP 状态行"
                continue
            first_line = bytes(response).split(b"\r\n", 1)[0].decode("latin1", "replace")
            if first_line.startswith("HTTP/"):
                parts = first_line.split()
                if len(parts) < 2 or len(parts[1]) != 3 or not parts[1].isdigit():
                    last_error = f"无效的 HTTP 状态行: {first_line[:80]}"
                    continue
                if int(parts[1]) >= 500:
                    last_error = f"服务返回 {first_line}"
                    continue
                return None
            last_error = f"非 HTTP 响应: {first_line[:80]}"
        except ssl.SSLError as exc:
            last_error = f"TLS 校验失败: {exc}"
            break
        except OSError as exc:
            last_error = str(exc) or type(exc).__name__
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return {"reason": last_error or "连接失败"}


def aisbench_url(base_url):
    """AISBench 会自行拼接 ``v1/chat/completions``；登记地址自带的 ``/v1`` 需要去掉。"""
    text = str(base_url or "").rstrip("/")
    return text.removesuffix("/v1")


def adaptor_command():
    """适配器入口：优先控制台脚本，镜像只装了源码时退回模块入口。"""
    executable = shutil.which("autoeval-adaptor")
    if executable:
        return [executable]
    return [
        sys.executable,
        "-c",
        "from autoeval_adaptor.cli import main; raise SystemExit(main())",
    ]


def harbor_revision_matches(params, expected):
    # Resolve the module using the interpreter actually selected for the Agent task.
    script = """
import importlib.metadata as md, json, pathlib, subprocess, sys
import harbor
module = pathlib.Path(harbor.__file__).resolve()
checkout = next((p for p in module.parents if (p / ".git").exists()), None)
git = ["git", "-c", "safe.directory=" + str(checkout), "-C", str(checkout)]
if checkout and subprocess.run(git + ["ls-files", "--error-unmatch", str(module.relative_to(checkout))],
                               capture_output=True).returncode == 0:
    actual = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
else:
    package = md.distribution("harbor")
    assert module.parent == pathlib.Path(package.locate_file("harbor")).resolve()
    actual = json.loads(package.read_text("direct_url.json") or "{}").get("vcs_info", {}).get("commit_id")
sys.exit(0 if actual == sys.argv[1] else 1)
"""
    return subprocess.run(
        [params.get("python_executable") or sys.executable, "-c", script, expected],
        capture_output=True, timeout=10, check=False,
    ).returncode == 0


def blocking_detail(code, context):
    """Explain one blocking reason with the observed value and a fix action."""
    data_path = context.get("data_path")
    tool_root = context.get("tool_root")
    scorer = context.get("scorer")
    python = context.get("python")
    dataset = context.get("dataset")
    image_id = context.get("image_id")
    resource_id = context.get("resource_id")
    actual = context.get("actual_tool_revision")
    if code == "dataset_path_missing":
        return {
            "code": code,
            "title": "数据路径未配置",
            "detail": f"数据集 {dataset} 没有可用的数据路径。",
            "action": "在标准配置或服务器资源中登记数据集目录后重新预检。",
        }
    if code == "dataset_path_unavailable":
        return {
            "code": code,
            "title": "数据目录不可用",
            "detail": f"数据集 {dataset} 的目录不存在或不可访问：{data_path}",
            "action": "确认目录已挂载到执行环境并具备读取权限后重新预检。",
        }
    if code == "dataset_mount_content_mismatch":
        return {
            "code": code,
            "title": "数据集挂载内容不符",
            "detail": f"数据文件不在登记挂载内或无法按切片读取：{data_path}",
            "action": "核对数据文件和切片范围。若镜像未内置所需数据，请选择带对应只读挂载的资源并重新预检。",
        }
    if code == "tool_root_unavailable":
        return {
            "code": code,
            "title": "工具目录不可用",
            "detail": f"AISBench 工具根目录不存在或不是目录：{tool_root}",
            "action": "登记该服务器实际的 AISBench 源码目录，或修正标准配置中的工具根路径。",
        }
    if code == "ais_bench_entry_unavailable":
        return {
            "code": code,
            "title": "AISBench 入口不可导入",
            "detail": f"在 {tool_root} 下用 {python} 无法导入 ais_bench。",
            "action": "确认工具根目录包含 ais_bench 包及其依赖，并检查 python_executable。",
        }
    if code == "scorer_reference_missing":
        return {
            "code": code,
            "title": "评分文件未登记",
            "detail": f"工具档案缺少评分文件引用（工具根 {tool_root}）。",
            "action": "重新生成或同步标准配置，使评分文件引用与工具版本一致。",
        }
    if code == "scorer_unavailable":
        return {
            "code": code,
            "title": "评分文件不可读",
            "detail": f"评分文件不存在或不可读：{scorer}",
            "action": "恢复评分文件，或更新标准配置中的评分文件路径。",
        }
    if code == "harbor_unavailable":
        return {
            "code": code,
            "title": "Harbor 组件不可导入",
            "detail": f"用 {python} 无法导入 harbor（工具根 {tool_root}）。",
            "action": "在镜像或工具根目录安装 Harbor，并检查 python_executable。",
        }
    if code == "tool_environment_preflight_failed":
        return {
            "code": code,
            "title": "工具依赖预检失败",
            "detail": f"数据集 {dataset} 的 Harbor 工具依赖预检未通过。",
            "action": "检查镜像内 Harbor、Agent 依赖和挂载后重新预检。",
        }
    if code == "tool_environment_preflight_unavailable":
        return {
            "code": code,
            "title": "工具依赖预检不可用",
            "detail": f"数据集 {dataset} 的 Harbor 依赖预检无法执行（工具根 {tool_root}）。",
            "action": "确认执行环境的 Python 与 Harbor 依赖可启动后重新预检。",
        }
    if code == "task_selection_preflight_failed":
        return {
            "code": code,
            "title": "任务选择不可用",
            "detail": f"数据集 {dataset} 所选任务无法在登记挂载内解析。",
            "action": "检查 task_names、任务路径和登记挂载后重新预检。",
        }
    if code == "harbor_network_unavailable":
        return {
            "code": code,
            "title": "Harbor 网络容量不足",
            "detail": f"数据集 {dataset} 需要可用的 Harbor 网络，但当前未检测到可用网络。",
            "action": "释放 Docker 网络或调整网络容量预算后重新预检。",
        }
    if code == "model_endpoint_unreachable":
        endpoint = context.get("endpoint")
        reason = context.get("endpoint_problem") or "连接失败"
        return {
            "code": code,
            "title": "被测模型服务不可访问",
            "detail": f"在评测执行环境中无法访问模型服务 {endpoint}：{reason}",
            "action": "检查评测节点到模型服务的 DNS、网络、TLS 与代理配置，确认服务可用后重新预检。",
        }
    if code == "offline_beam_unavailable":
        return {
            "code": code,
            "title": "离线束搜索预检失败",
            "detail": "执行环境或样本与冻结的 GPQA 选优配置不匹配。",
            "action": "核对独立断网镜像、只读权重、分词器、样本摘要和原生选优参数。",
        }
    if code == "performance_environment_unavailable":
        return {
            "code": code,
            "title": "性能测评环境不可用",
            "detail": f"数据集 {dataset} 的 tokenizer 或语料路径无法加载：{data_path}",
            "action": "检查 tokenizer 挂载、语料路径和依赖后重新预检。",
        }
    if code == "tool_check_unavailable":
        return {
            "code": code,
            "title": "工具能力检查失败",
            "detail": f"无法检查数据集 {dataset} 的工具目录 {tool_root}。",
            "action": "确认工具目录可访问后重新预检。",
        }
    if code == "ssh_execution_template_changed":
        return {
            "code": code,
            "title": "执行模板已变更",
            "detail": f"数据集 {dataset} 的执行模板与冻结值不一致（镜像 {image_id}）。",
            "action": "重新检查环境，或重新配置该数据集的执行模板后再提交。",
        }
    if code == "planning_container_missing":
        return {
            "code": code,
            "title": "固定规划容器未登记",
            "detail": (
                f"资源 {resource_id} 在 planning config 中没有固定规划容器绑定"
                "（Selected SSH resource has no pinned planning container）。"
            ),
            "action": "重新部署该资源以自动创建并登记固定规划容器，或在受保护配置中登记容器 ID 与镜像 ID 后重新预检。",
        }
    if code == "planning_container_identity_mismatch":
        return {
            "code": code,
            "title": "固定规划容器身份不一致",
            "detail": (
                f"资源 {resource_id} 登记的固定规划容器不存在、未运行或容器 ID 与配置不一致。"
            ),
            "action": "确认固定规划容器正在运行且容器 ID 与 planning config 一致，或重新部署资源后重新预检。",
        }
    if code == "planning_container_image_mismatch":
        return {
            "code": code,
            "title": "固定规划容器镜像不一致",
            "detail": f"资源 {resource_id} 的固定规划容器实际镜像与 planning config 登记不一致。",
            "action": "核对计划容器使用的完整镜像 ID 并更新配置，或重新部署资源后重新预检。",
        }
    if code == "dataset_mount_missing":
        return {
            "code": code,
            "title": "数据集挂载缺失",
            "detail": f"资源 {resource_id} 未登记数据集 {dataset} 的挂载。",
            "action": "在服务器资源中为该数据集登记挂载目录后重新预检。",
        }
    if code == "dataset_execution_config_mismatch":
        return {
            "code": code,
            "title": "执行配置不匹配",
            "detail": f"资源 {resource_id} 已登记数据集 {dataset} 的挂载，但没有可用的执行模板。",
            "action": "核对工具版本、镜像与挂载，使模板与标准配置匹配后重新预检。",
        }
    if code == "dataset_resource_mismatch":
        return {
            "code": code,
            "title": "执行资源不匹配",
            "detail": f"数据集 {dataset} 没有可用的 SSH 执行资源。",
            "action": "选择已登记且可执行的服务器资源后重新预检。",
        }
    if code == "dataset_mount_unavailable":
        return {
            "code": code,
            "title": "数据集挂载不可用",
            "detail": f"数据集 {dataset} 的挂载源在服务器上不存在：{data_path}",
            "action": "恢复挂载源目录或更新资源登记后重新预检。",
        }
    if code == "environment_memory_unavailable":
        return {
            "code": code,
            "title": "节点内存容量不可用",
            "detail": f"无法读取资源 {resource_id} 的 Docker 总内存以规划 AISBench /dev/shm。",
            "action": "确认节点 Docker 可用并能返回 docker info MemTotal 后重新预检。",
        }
    if code == "shared_image_unavailable":
        return {
            "code": code,
            "title": "共享镜像不可用",
            "detail": f"资源 {resource_id} 上找不到执行模板镜像 {image_id}。",
            "action": "在服务器上加载登记镜像，或更新资源登记后重新预检。",
        }
    if code in {
        "output_directory_unavailable",
        "output_directory_not_writable",
        "output_directory_ownership_conflict",
        "output_mount_mismatch",
    }:
        return {
            "code": code,
            "title": "输出目录不可用",
            "detail": f"数据集 {dataset} 的输出目录无法挂载或写入（资源 {resource_id}）。",
            "action": "检查输出目录的挂载、归属与写权限后重新预检。",
        }
    if code == "automationbench_sampling_mismatch":
        return {
            "code": code,
            "title": "AutomationBench 请求参数与镜像限制不符",
            "detail": "服务地址、模型、输出 Token 上限或推理参数与当前镜像的验收配置不一致。",
            "action": "核对模型服务地址与 Agent 的 base_url，选择支持该地址和请求参数的镜像后重新预检。",
        }
    if code == "harbor_agent_bundle_unavailable":
        return {
            "code": code,
            "title": "Harbor Agent 依赖包不可用",
            "detail": f"{dataset} 的 deps_path 指向的文件缺失、为空或执行账号无法读取。",
            "action": "核对 Runner 镜像、依赖包只读挂载和执行账号权限后重新预检。",
        }
    if code == "harbor_case_archive_invalid":
        return {
            "code": code,
            "title": "Harbor 离线镜像包不可用",
            "detail": f"{dataset} 的离线包无法读取或与登记的镜像不符。",
            "action": "核对只读挂载、docker save 归档、镜像标签和完整镜像 ID 后重新预检。",
        }
    if code == "harbor_private_daemon_unavailable":
        return {
            "code": code,
            "title": "Harbor 私有 Docker 不可用",
            "detail": f"数据集 {dataset} 的私有 Docker 守护进程未就绪（资源 {resource_id}）。",
            "action": "检查私有 Docker 服务与 socket 权限后重新预检。",
        }
    if code == "host_docker_socket_unavailable":
        return {
            "code": code,
            "title": "节点 Docker 不可用",
            "detail": f"资源 {resource_id} 上找不到可用的 Docker socket（/var/run/docker.sock）。",
            "action": "在节点启动 Docker 守护进程，或改用带私有 Docker 的场景后再重新预检。",
        }
    if code in {
        "deepswe_host_images_unavailable",
        "harbor_private_daemon_image_import_failed",
    }:
        return {
            "code": code,
            "title": "Harbor 私有镜像不可用",
            "detail": f"Harbor 私有 Docker 无法导入或访问任务镜像（资源 {resource_id}）。",
            "action": "检查私有 Docker 的镜像导入权限与磁盘空间后重新预检。",
        }
    if code == "debug_storage_unavailable":
        return {
            "code": code,
            "title": "持久化挂载不可用",
            "detail": f"执行器 {resource_id} 缺少可写持久挂载。",
            "action": "为规划容器登记可写持久卷后重新预检。",
        }
    if code == "process_adaptor_mismatch":
        return {
            "code": code,
            "title": "过程指标适配器版本不匹配",
            "detail": "当前镜像未安装编译时指定的过程指标适配器版本。",
            "action": "请选择包含该 Git 版本的执行镜像，或用默认适配器重新编译。",
        }
    if code == "adaptor_unavailable":
        return {
            "code": code,
            "title": "Adaptor 不可导入",
            "detail": f"实际版本 {actual} 的执行 Adaptor 无法导入。",
            "action": "在规划容器内安装或修复 autoeval-benchmark-adaptor 后重新预检。",
        }
    if code == "planner_unavailable":
        return {
            "code": code,
            "title": "Planner 不可导入",
            "detail": f"实际版本 {actual} 的规划器无法导入。",
            "action": "内置 Planner 已随后端版本分发，请检查后端镜像或规划运行时文件完整性后重新预检。",
        }
    return {
        "code": code,
        "title": "环境检查未通过",
        "detail": f"检查项 {code} 未通过（数据集 {dataset}）。",
        "action": "检查执行资源与工具配置后重新预检。",
    }


def inspect_dataset(task, *, networks, validated, endpoint_probes=None):
    config = task["compilation"]["config"]
    params = config["params"]
    runtime = task["compilation"].get("runtime_config", {})
    expected = task.get("tool", {}).get("revision")
    scorer = scorer_path(task)
    context = {
        "dataset": task["dataset"],
        "tool_root": params.get("ais_bench_root"),
        "scorer": str(scorer) if scorer else task.get("tool", {}).get("scorer_reference"),
        "python": params.get("python_executable") or sys.executable,
        "expected_tool_revision": expected,
    }
    endpoint = model_endpoint(params)
    endpoint_problem = None
    if endpoint:
        endpoint_problem = (
            endpoint_probes.get(endpoint)
            if endpoint_probes is not None
            else probe_model_endpoint(endpoint)
        )

    def apply_endpoint_check(reasons):
        if not (endpoint and endpoint_problem):
            return
        reasons.append("model_endpoint_unreachable")
        context["endpoint"] = endpoint
        context["endpoint_problem"] = endpoint_problem.get("reason")

    if config["subcommand"] in {"llm_perf", "agentx"} and params.get("kind") in {"agentx", "inference"}:
        data_path = params.get("corpus_path", params.get("tokenizer_path"))
        reasons, warnings = [], []
        revision = None
        try:
            revision, reasons, warnings = tool_available(task)
        except (KeyError, OSError, ValueError, subprocess.SubprocessError):
            reasons.append("tool_check_unavailable")
        try:
            performance_adapter.check_environment(params)
        except (ValueError, ImportError, OSError, subprocess.SubprocessError):
            reasons.append("performance_environment_unavailable")
        context.update(data_path=data_path, actual_tool_revision=revision)
        apply_endpoint_check(reasons)
        return {
            "task_id": task["task_id"], "dataset": task["dataset"],
            "tool_root": params.get("ais_bench_root"), "data_path": data_path,
            "tool_revision": revision, "expected_tool_revision": expected,
            "blocking_reasons": reasons, "warnings": warnings,
            "blocking_details": [blocking_detail(reason, context) for reason in reasons],
        }
    data_path = (
        runtime.get("datasets_dir")
        if config["subcommand"] == "llm_accuracy"
        else params.get("path")
    )
    reasons, warnings = [], []
    if not data_path:
        reasons.append("dataset_path_missing")
    elif not Path(data_path).is_dir():
        reasons.append("dataset_path_unavailable")
    tool_revision = None
    try:
        tool_revision, tool_reasons, warnings = tool_available(task)
        reasons.extend(tool_reasons)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        reasons.append("tool_check_unavailable")
    if beam := _beam_module(config):
        try:
            contract = task.get("case_contract")
            beam.validate(params, contract)
            if (
                task["compilation"]["adaptor_revision"] != PROCESS_ADAPTOR
                or not task.get("execution_template", {}).get("offline_beam")
                or not {"/opt/beam/model", "/opt/beam/sample.json"} <= set(task.get("accuracy_mounts", []))
            ):
                raise ValueError("Missing offline beam template")
            beam.assets()
            beam.sample_for(contract)
        except (ImportError, KeyError, OSError, ValueError, TypeError):
            reasons.append("offline_beam_unavailable")
    accuracy_roots = task.get("accuracy_mounts")
    # Legacy accuracy images may have a datasets directory containing only synthetic data.
    # Resolve the selected config just as for shared images, before any model request.
    if (
        not accuracy_roots
        and task["dataset"] in {"GPQA", "MMMU-Pro"}
        and config["subcommand"] == "llm_accuracy"
        and params.get("datasets")
        and data_path
    ):
        accuracy_roots = [data_path]
    if not reasons and accuracy_roots:
        try:
            if not check_accuracy_mounts(params, accuracy_roots):
                reasons.append("dataset_mount_content_mismatch")
        except (ImportError, KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            reasons.append("dataset_mount_content_mismatch")
    if not reasons and config.get("subcommand") in {"harbor_agent", "pier_agent"}:
        deployed = uses_scenario_python(task)
        subcommand = config["subcommand"]
        agent_python = (
            params.get("python_executable")
            or scenario_python(*AGENT_SCENARIOS[subcommand])
            if deployed
            else None
        )
        try:
            if subcommand == "pier_agent" and task["dataset"] == "AutomationBench":
                automation_pier_settings(params)
                if params.get("task_names"):
                    automation_pier_tasks(params, params["task_names"])
            if not agent_bundle_available(params.get("deps_path")):
                reasons.append("harbor_agent_bundle_unavailable")
            elif not check_tool_environment(
                config, local=deployed, python_executable=agent_python
            ):
                reasons.append("tool_environment_preflight_failed")
            elif subcommand == "harbor_agent" and not check_task_selection(
                config, task.get("harbor_mounts", ())
            ):
                reasons.append("task_selection_preflight_failed")
        except AutomationSamplingMismatch:
            reasons.append("automationbench_sampling_mismatch")
        except (OSError, KeyError, ValueError, subprocess.SubprocessError):
            reasons.append("tool_environment_preflight_unavailable")
    if task["dataset"] in {"DeepSWE", "AutomationBench"} and not networks:
        reasons.append("harbor_network_unavailable")
    apply_endpoint_check(reasons)
    if task["dataset"] not in validated:
        warnings.append("dataset_not_validated")
    context.update(data_path=data_path, actual_tool_revision=tool_revision)
    return {
        "task_id": task["task_id"],
        "dataset": task["dataset"],
        "data_path": data_path,
        "tool_root": params.get("ais_bench_root"),
        "tool_revision": tool_revision,
        "expected_tool_revision": expected,
        "blocking_reasons": reasons,
        "warnings": warnings,
        "blocking_details": [blocking_detail(reason, context) for reason in reasons],
    }



DEFAULT_NETWORK_CAPACITY = 16
PREDEFINED_DOCKER_NETWORKS = {"bridge", "host", "none"}


def network_capacity_from_pools(pools) -> int:
    """计算 Docker 默认地址池可划分的网络数量。"""
    total = 0
    for pool in pools or []:
        if not isinstance(pool, dict):
            continue
        try:
            network = ipaddress.ip_network(str(pool.get("Base") or ""), strict=False)
            size = int(pool.get("Size") or 0)
        except (ValueError, TypeError):
            continue
        if size < network.prefixlen:
            continue
        total += 1 << (size - network.prefixlen)
    return total


def docker_network_capacity() -> int:
    """读取 Docker 默认地址池容量；未知时回退默认预算，显式环境变量优先。"""
    configured = str(os.environ.get("AE_HARBOR_NETWORK_CAPACITY") or "").strip()
    if configured:
        try:
            value = int(configured)
            if value >= 0:
                return value
        except ValueError:
            pass
    try:
        response = subprocess.run(
            ["docker", "info", "--format", "{{json .}}"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return DEFAULT_NETWORK_CAPACITY
    if response.returncode != 0:
        return DEFAULT_NETWORK_CAPACITY
    try:
        info = json.loads(response.stdout.decode("utf-8", "replace"))
    except ValueError:
        return DEFAULT_NETWORK_CAPACITY
    pools = info.get("DefaultAddressPools") if isinstance(info, dict) else None
    total = network_capacity_from_pools(pools)
    return total if total > 0 else DEFAULT_NETWORK_CAPACITY


def external_network_count(names) -> int:
    """统计已占用网络数时排除 Docker 预置网络。"""
    return len(
        {
            str(name).strip()
            for name in names
            if str(name).strip() and str(name).strip() not in PREDEFINED_DOCKER_NETWORKS
        }
    )


MAX_PROBE_CONCURRENCY = 1024


def probe_concurrency_limit(cpu_cores, mem_mb, process_limit) -> int:
    """按执行容器容量推导安全的探测并发上限。

    CPU、可用内存与进程/线程限制共同约束并发探测请求；协议上限为 1024。
    AE_MAX_PROBE_CONCURRENCY 仍作为运维显式上限保留。
    """
    try:
        cpu = max(1, int(cpu_cores or 1))
    except (TypeError, ValueError):
        cpu = 1
    try:
        memory = max(1, int(mem_mb or 0))
    except (TypeError, ValueError):
        memory = 1
    limits = [
        MAX_PROBE_CONCURRENCY,
        cpu * 8,  # 以网络等待为主，每 CPU 允许 8 个在途探测
        max(1, memory // 128),  # 每个在途探测预留约 128 MiB
    ]
    try:
        process = int(process_limit or 0)
    except (TypeError, ValueError):
        process = 0
    if process > 0:
        limits.append(max(1, process // 4))
    configured = os.environ.get("AE_MAX_PROBE_CONCURRENCY", "").strip()
    if configured:
        try:
            limits.append(max(1, int(configured)))
        except ValueError:
            pass
    return max(1, min(limits))


def preflight(tasks=None):
    import resource

    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        mem[key] = int(value.strip().split()[0])
    networks = None
    if shutil.which("docker"):
        capacity = docker_network_capacity()
        used = 0
        try:
            response = subprocess.run(
                ["docker", "network", "ls", "--format", "{{.Name}}"],
                capture_output=True,
                timeout=10,
                check=False,
            )
            if response.returncode == 0:
                used = external_network_count(
                    response.stdout.decode("utf-8", "replace").splitlines()
                )
        except (OSError, subprocess.SubprocessError):
            used = 0
        networks = max(0, capacity - used)
    cpu = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    versions = installed_tool_versions()
    planner_ready = planner_available()
    adaptor_ready = package_available("autoeval-benchmark-adaptor")
    if tasks:
        expected = {task["compilation"].get("adaptor_revision", ADAPTOR_REVISION) for task in tasks}
        if len(expected) == 1:
            versions["adaptor"]["expected"] = next(iter(expected))
    # Respect container cgroup limits rather than treating the host as available capacity.
    cpu_max = Path("/sys/fs/cgroup/cpu.max")
    if cpu_max.exists():
        quota, period = cpu_max.read_text().split()
        if quota != "max":
            cpu = min(cpu, int(quota) / int(period))
    available_mem = mem["MemAvailable"] // 1024
    memory_max = Path("/sys/fs/cgroup/memory.max")
    if memory_max.exists() and memory_max.read_text().strip() != "max":
        available_mem = min(
            available_mem,
            max(
                0,
                (
                    int(memory_max.read_text())
                    - int(Path("/sys/fs/cgroup/memory.current").read_text())
                )
                // 1024**2,
            ),
        )
    validated = {name.strip() for name in os.environ.get("AE_VALIDATED_DATASETS", "").split(",")}
    endpoint_probes = {}
    for task in tasks or []:
        endpoint = model_endpoint(task.get("compilation", {}).get("config", {}).get("params", {}))
        if endpoint and endpoint not in endpoint_probes:
            endpoint_probes[endpoint] = probe_model_endpoint(endpoint)
    checks = (
        [
            inspect_dataset(
                task,
                networks=networks,
                validated=validated,
                endpoint_probes=endpoint_probes,
            )
            for task in tasks
        ]
        if tasks is not None
        else []
    )
    if tasks is None:
        # A probe without a task selection reports only previously declared capabilities.
        supported = [
            d
            for d in ["GPQA", "MMMU-Pro", "DeepSWE"]
            if d in validated and (d != "DeepSWE" or networks)
        ]
    else:
        supported = sorted({c["dataset"] for c in checks if not c["blocking_reasons"]})
    blockers = []
    if tasks and all(t["compilation"]["config"]["params"].get("kind") in {"agentx", "inference"} for t in tasks):
        adaptor_ready = performance_adapter_available()
        versions["adaptor"] = {
            "actual": performance_adapter.adapter_digest(),
            "expected": tasks[0]["compilation"]["adaptor_revision"],
        }
    if not adaptor_ready:
        blockers.append("adaptor_unavailable")
    selection_ready = bool(supported) and all(not check["blocking_reasons"] for check in checks)
    if not selection_ready:
        blockers.append("no_supported_datasets")
    return {
        "cpu_cores": cpu,
        "mem_mb": available_mem,
        "disk_gb": shutil.disk_usage(Path.cwd()).free / 1024**3,
        "network_available": networks,
        "captured_at": datetime.now(UTC).isoformat(),
        "planner_ready": planner_ready,
        "adaptor_ready": adaptor_ready,
        "tool_versions": versions,
        "dataset_checks": checks,
        "blocking_reasons": blockers,
        "blocking_details": [d for check in checks for d in check.get("blocking_details", [])],
        "execution_ready": adaptor_ready and selection_ready,
        "supported_datasets": supported,
        "max_probe_concurrency": probe_concurrency_limit(
            cpu,
            available_mem,
            resource.getrlimit(resource.RLIMIT_NPROC)[0],
        ),
        "node_id": hashlib.sha256(Path("/proc/sys/kernel/random/boot_id").read_bytes()).hexdigest(),
        "process_limit": resource.getrlimit(resource.RLIMIT_NPROC)[0],
    }


def validate_spec(spec):
    if spec.get("kind") not in {"planner_probe", "planner_plan", "adaptor"}:
        raise ValueError("Unsupported controlled job")
    if spec["kind"] == "planner_plan":
        if set(spec) != {"kind", "credential", "inputs", "curve", "resource", "history"}:
            raise ValueError("Unknown plan fields")
        if len(json.dumps(spec)) > 8 * 1024 * 1024:
            raise ValueError("Plan input too large")
        return
    if spec["kind"] == "planner_probe":
        if set(spec) - {"kind", "options", "credential"}:
            raise ValueError("Unknown probe fields")
        options = spec["options"]
        required = {
            "base_url",
            "model",
            "concurrency_levels",
            "requests_per_level",
            "prompt_tokens",
            "max_tokens",
        }
        if not required.issubset(options) or set(options) - required - {
            "adaptive",
            "max_concurrency",
        }:
            raise ValueError("Unsupported probe options")
        maximum = options.get("max_concurrency", 1024)
        if type(maximum) is not int or not 1 <= maximum <= MAX_PROBE_CONCURRENCY:
            raise ValueError("Invalid max concurrency")
        if any(
            type(n) is not int or not 1 <= n <= maximum
            for n in options["concurrency_levels"]
        ):
            raise ValueError("Invalid concurrency")
        if type(options.get("adaptive", False)) is not bool:
            raise ValueError("Invalid adaptive flag")
        if (
            not 1 <= options["requests_per_level"] <= 64
            or not 1 <= options["max_tokens"] <= 4096
            or not 1 <= options["prompt_tokens"] <= 4096
        ):
            raise ValueError("Invalid probe budget")
    else:
        if set(spec) - {
            "kind",
            "compilation",
            "tool",
            "credential",
            "case_contract",
            "harbor_dispatch_contract",
            "process_tokenizer",
            "skip_aisbench_warmup",
            "route_target",
            "http_endpoint",
        } or not {
            "kind",
            "compilation",
            "tool",
            "credential",
        }.issubset(spec):
            raise ValueError("Unknown adaptor fields")
        config = spec["compilation"].get("config", {})
        if "process_tokenizer" in spec and config.get("subcommand") not in {
            "llm_accuracy", "harbor_agent", "pier_agent"
        }:
            raise ValueError("Unexpected tokenizer for non-accuracy job")
        perf = config.get("subcommand") in {"agentx", "llm_perf"} and config.get("params", {}).get("kind") in {"agentx", "inference"}
        allowed_revisions = (performance_adapter.adapter_digest(),) if perf else EXECUTION_ADAPTORS
        if spec["compilation"]["adaptor_revision"] not in allowed_revisions:
            raise ValueError("Unpinned adaptor")
        if "skip_aisbench_warmup" in spec and (
            spec["skip_aisbench_warmup"] is not True
            or spec["compilation"]["config"]["subcommand"] != "llm_accuracy"
        ):
            raise ValueError("Warmup control requires AISBench accuracy")


def aisbench_without_warmup(folder, executable):
    wrapper = folder / "aisbench-python-no-warmup"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-m" ] && [ "$2" = "ais_bench.benchmark.cli.main" ]; then\n'
        '  set -- "$@" --num-warmups 0\n'
        "fi\n"
        f'exec {shlex.quote(executable)} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    return str(wrapper)


def verify_tool(spec):
    config = spec["compilation"]["config"]
    root = Path(config["params"]["ais_bench_root"])
    if not root.is_absolute():
        raise ValueError("Absolute tool root required")
    revision = (
        subprocess.run(
            ["git", "-c", f"safe.directory={root}", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            timeout=10,
        )
        .stdout.decode()
        .strip()
    )
    if revision != spec["tool"]["revision"]:
        raise ValueError("Tool revision mismatch")
    scorer = (root / spec["tool"]["scorer_reference"]).resolve()
    if (
        not scorer.is_relative_to(root.resolve())
        or hashlib.sha256(scorer.read_bytes()).hexdigest() != spec["tool"]["scorer_sha256"]
    ):
        raise ValueError("Scorer identity mismatch")
    return revision


class AdaptorTimeout(TimeoutError):
    """The adapter and its process both reported a job-level timeout."""


def controlled_failure_reason(spec, exc):
    if spec.get("kind") != "planner_probe":
        if isinstance(exc, AdaptorTimeout):
            return "adaptor_timeout"
        if isinstance(exc, ValueError):
            message = str(exc)
            if message == "Exactly one regular unified_result.json required":
                return "native_unified_result_missing_or_ambiguous"
            safe = {
                "Planner unavailable": "planner_unavailable",
                "Adaptor unavailable": "adaptor_unavailable",
                "Performance adapter unavailable": "performance_environment_unavailable",
                "Dataset directory missing in execution environment": "dataset_path_unavailable",
            }
            if message in safe:
                return safe[message]
            if message.startswith("Tool unavailable"):
                return "tool_unavailable"
        return "controlled_job_failed"
    from autoeval_planner.errors import ProbeError

    if isinstance(exc, TimeoutError):
        return "probe_timeout"
    if isinstance(exc, OSError) and not isinstance(exc, ProbeError):
        return "probe_connection_failed"
    if not isinstance(exc, ProbeError):
        return "remote_probe_failed"
    message = str(exc).lower()
    if any(value in message for value in ("timed out", "timeout", "http 408", "http 504")):
        return "probe_timeout"
    if "http 401" in message or "http 403" in message:
        return "probe_authentication_failed"
    if "http 429" in message:
        return "probe_rate_limited"
    if any(
        value in message
        for value in ("http 400", "http 404", "http 405", "http 415", "http 422", "json")
    ):
        return "probe_protocol_incompatible"
    if "璇锋眰澶辫触" in message:
        return "probe_connection_failed"
    return "remote_probe_failed"


def missing_prediction_diagnostic(output):
    """Only expose a fixed reason, never model responses or credentials from native logs."""
    fallback = (
        "AISBench exited successfully but produced no unified cases "
        "or native prediction files for the frozen selection."
    )
    try:
        for index, path in enumerate(output.glob("*/logs/infer/*/*.out")):
            if index >= 16:
                break
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(
                output.resolve()
            ):
                continue
            with path.open("rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
                for line in stream.read(65536).splitlines():
                    if (
                        b"TINFER-RUNTIME-001" in line
                        and b"all warmup requests failed" in line
                        and b"Payment Required" in line
                    ):
                        return (
                            "AISBench 模型预热失败（Payment Required），未生成预测。"
                            "请检查模型服务的余额、额度及计费状态。"
                        )
    except (OSError, RuntimeError):
        pass
    return fallback


def read_unified_result(output, credential):
    candidates = list(output.rglob("unified_result.json"))
    if len(candidates) != 1 or candidates[0].is_symlink() or not candidates[0].is_file():
        raise ValueError("Exactly one regular unified_result.json required")
    with candidates[0].open("rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("Unified result too large")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise TypeError("Unified result must be an object")
    if credential and credential in json.dumps(result, ensure_ascii=False):
        raise ValueError("Credential present in result")
    return result, len(raw)


def read_job_result(output, credential, subcommand, returncode):
    # A timed-out CLI can exit before producing any unified cases. Preserve a
    # usable result whenever present, including partial trials. Never infer a
    # sample, generation or judging timeout from the job exit code alone.
    try:
        return read_unified_result(output, credential)
    except ValueError:
        if returncode != 124 or any(output.rglob("unified_result.json")):
            raise
        path = output / "adaptor_result.json"
        try:
            if path.is_file() and not path.is_symlink():
                with path.open("rb") as stream:
                    raw = stream.read(1024 * 1024 + 1)
                record = json.loads(raw) if len(raw) <= 1024 * 1024 else None
                if (
                    isinstance(record, dict)
                    and record.get("subcommand") == subcommand
                    and record.get("status") == "timeout"
                    and record.get("exit_code") == 124
                ):
                    raise AdaptorTimeout() from None
        except AdaptorTimeout:
            raise
        except (ValueError, OSError, RecursionError):
            pass
        raise


def restore_accuracy_indices(result, contract):
    mapping = (contract or {}).get("slice_index_to_tool_id")
    if mapping is None:
        return
    for case in result.get("cases", []):
        index = str(case.get("case_id"))
        if index not in mapping:
            raise ValueError("Unified output exceeds frozen accuracy slice")
        case["native_case_id"] = index
        case["case_id"] = mapping[index]
    selection = result.get("best_of_n")
    if isinstance(selection, dict) and isinstance(selection.get("samples"), dict):
        groups = selection["samples"]
        if all(index in mapping for index in groups):
            selection["samples"] = {mapping[index]: value for index, value in groups.items()}
        else:
            result.pop("best_of_n", None)


def collect_terminal_harbor_trials(output, credential):
    """Preserve terminal native scoring files without guessing unified sample scores."""
    candidates = []
    root = output.resolve()
    for path in sorted(output.rglob("result.json")):
        if (
            path.is_symlink()
            or not path.is_file()
            or not path.resolve().is_relative_to(root)
            or path.stat().st_size > 8 * 1024 * 1024
        ):
            continue
        try:
            with path.open("rb") as stream:
                raw = stream.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024 or (credential and credential.encode() in raw):
                continue
            result = json.loads(raw)
        except (OSError, ValueError):
            continue
        if (
            isinstance(result, dict)
            and result.get("trial_name") == path.parent.name
            and isinstance(result.get("task_name"), str)
            and result.get("finished_at")
        ):
            candidates.append({"trial_dir": path.parent.name})
    if not candidates:
        return []
    attach_harbor_evidence(
        output, {"cases": candidates}, 8 * 1024 * 1024, credential, include_trajectories=False
    )
    return [case["harbor_artifact"] for case in candidates]


def job_outputs(folder, credential):
    """Capture bounded previews of the tool's two output trees before cleanup."""
    import codecs
    import stat

    if __package__:
        from .debug_files import AUTH, LIMIT, OUTPUT_ROOTS, permitted, redact_json, text_preview
    else:
        from debug_files import AUTH, LIMIT, OUTPUT_ROOTS, permitted, redact_json, text_preview

    entries = []
    budget = 1024 * 1024
    secret = credential.encode() if credential else b""
    if not hasattr(os, "fwalk"):
        return entries

    def walk():
        for root in OUTPUT_ROOTS:
            output = performance_adapter.job_output_dir(folder) if root == "output" else folder / root
            if output.is_dir() and not output.is_symlink():
                for directory, dirs, names, parent in os.fwalk(output, follow_symlinks=False):
                    yield Path(root) / Path(directory).relative_to(output), dirs, names, parent

    for relative, dirs, names, parent in walk():
        dirs.sort()
        for name in sorted(names):
            path = (relative / name).as_posix()
            if (credential and credential in path) or AUTH.search(path):
                continue
            if any(ord(c) < 32 or c == chr(92) for c in path):
                continue
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                entry = {"path": path, "size": info.st_size}
                entries.append(entry)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or not all(permitted(part) for part in (relative / name).parts)):
                    entry["state"] = "protected"
                    continue
                if budget <= 2:
                    entry["state"] = "separate"
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(fd)
                    if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                        continue
                    limit = min(LIMIT, opened.st_size)
                    raw = stream.read(limit + len(secret))
                if len(raw) < limit:
                    continue
                visible = raw[:limit]
                if secret:
                    split = raw.find(secret, max(0, limit - len(secret) + 1))
                    if 0 <= split < limit:
                        visible = raw[:split] + b"[REDACTED]"
                    visible = visible.replace(secret, b"[REDACTED]")
                if any(ch < 32 and ch not in b"\t\r\n" for ch in visible):
                    entry["state"] = "binary"
                    continue
                decoder = codecs.getincrementaldecoder("utf8")()
                text = decoder.decode(visible, final=limit == opened.st_size)
                end = limit - len(decoder.getstate()[0])
                if name.lower().endswith((".json",".jsonl")):
                    if limit!=opened.st_size:
                        entry["state"]="separate"
                        continue
                    try:
                        masked=redact_json(raw[:limit],name,(credential,))
                    except (ValueError,RecursionError,OverflowError):
                        entry.update(state="protected",preview_error="invalid_json")
                        continue
                    preview={"state":"text","content":masked.decode()}
                    entry.update(original_sha256=hashlib.sha256(raw[:limit]).hexdigest(),
                                 redacted_sha256=hashlib.sha256(masked).hexdigest(),redaction_rule="json-v1")
                else:
                    preview = text_preview(text, 0, end, opened.st_size)
                if preview["state"] == "text":
                    cost = len(json.dumps(preview["content"]).encode())
                    if cost <= budget:
                        entry["content"] = preview["content"]
                        entry["end"] = end
                        budget -= cost
                    else:
                        entry["state"] = "separate"
                else:
                    entry["state"] = preview["state"]
            except UnicodeError:
                entry["state"] = "binary"
            except OSError:
                continue
    return entries


def observe_process(revision, config):
    return revision in EXECUTION_ADAPTORS and config.get("subcommand") in (
        "llm_accuracy", "harbor_agent", "pier_agent"
    )


def attach_harbor_evidence(output, result, budget, credential=None, *, include_trajectories=True, legacy_counts=False):
    """Keep scoring for every case before spending the remainder on trajectories."""
    root = output.resolve()
    directories = {}
    for path in output.rglob("*"):
        if path.is_dir() and not path.is_symlink():
            directories.setdefault(path.name, []).append(path)
    trails = []
    trials = []

    def content(path):
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
            return None
        if path.stat().st_size > 8 * 1024 * 1024:
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None
        if len(text.encode()) > 8 * 1024 * 1024 or (credential and credential in text):
            return None
        return text

    for case in result.get("cases", []):
        name = case.get("trial_dir", "")
        paths = directories.get(name, []) if name and Path(name).name == name else []
        if len(paths) > 1:
            raise ValueError("Ambiguous native trial directory")
        files = {}
        if len(paths) == 1:
            for relative in (
                "result.json",
                "verifier/reward.txt",
                "verifier/reward.json",
                "verifier/reward-details.json",
            ):
                value = content(paths[0] / relative)
                if value is not None:
                    files[relative] = value
        artifact = {"trial_name": name, "files": files}
        size = len(json.dumps(artifact).encode())
        if size > min(10 * 1024 * 1024, budget):
            raise ValueError("Scoring evidence exceeds collection budget; preserve remote output")
        budget -= size
        case["harbor_artifact"] = artifact
        if len(paths) == 1 and "result.json" in files:
            trials.append((case, paths[0], files["result.json"]))
        if len(paths) == 1 and include_trajectories:
            trails.append((case, paths[0] / "agent/trajectory.json"))
    # Reserve space for every score first, then counts, then optional trajectories.
    if trials:
        if __package__:
            from .automation_events import configured_tokenizer, live_fields
            from .mini_events import live_mini
        else:
            from automation_events import configured_tokenizer, live_fields
            from mini_events import live_mini
        if legacy_counts:
            if __package__:
                from .process_counts import harbor_counts
            else:
                from process_counts import harbor_counts
        for case, directory, text in trials:
            if legacy_counts and not case.get("process") and case.get("case_id"):
                case.update(harbor_counts(case, "DeepSWE"))
            # Identify the official scaffold by native Trial evidence, not the runner.
            # Only the legacy Harbor exporter used zero for an absent counter.
            fields = live_fields(
                directory, case, text, legacy_zeros=result.get("subcommand") != "pier_agent"
            )
            if not fields:
                fields = live_mini(directory, case, configured_tokenizer())
            if not fields:
                continue
            target = case if "case_id" in case else case["harbor_artifact"]
            extra = len(json.dumps(fields).encode()) + 32
            if extra <= budget:
                target.update(fields)
                budget -= extra
            elif "case_id" in case:
                for key in ("input_tokens", "output_tokens"):
                    if key in fields and case.get(key) == 0 and fields[key] != 0:
                        case[key] = None
    for case, path in trails:
        value = content(path)
        if value is None:
            continue
        artifact = case["harbor_artifact"]
        enriched = {**artifact, "files": {**artifact["files"], "agent/trajectory.json": value}}
        extra = len(json.dumps(enriched).encode()) - len(json.dumps(artifact).encode())
        if extra <= budget:
            case["harbor_artifact"] = enriched
            budget -= extra
        else:
            case["trajectory_evidence"] = {
                "status": "retained_remote",
                "relative_path": str(path.relative_to(output)),
                "sha256": hashlib.sha256(value.encode()).hexdigest(),
            }


PIER_ROOTLESS_HOOK = """\
import os
import shlex
import sys

if os.path.basename(sys.argv[0]) == "pier" and sys.argv[1:2] == ["run"]:
    from pier.environments.docker.docker import DockerEnvironment

    async def _restore_owner(self, path, recursive=False):
        # In the private daemon only uid/gid 0 maps to the controller account.
        flags = "-hR" if recursive else "-h"
        await self.exec(f"chown {flags} 0:0 -- {shlex.quote(path)}", user="root")

    DockerEnvironment._chown_to_host_user = _restore_owner
"""


def scope_harbor_compose(folder, environment):
    """Prefix pinned Harbor's Compose project names and journal them before Docker I/O."""
    import uuid

    docker = shutil.which("docker", path=environment.get("PATH"))
    if not docker:
        return
    try:
        daemon = subprocess.check_output(
            [docker, "info", "--format", "{{.ID}}"],
            env=environment,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return
    if not daemon:
        return
    owner = uuid.UUID(environment.get("AE_HOST_DOCKER_OWNER", folder.name)).hex
    journal = folder / "compose-projects"
    journal.mkdir(mode=0o700, exist_ok=True)
    wrapper_dir = folder / "compose-bin"
    wrapper_dir.mkdir(mode=0o700, exist_ok=True)
    wrapper = wrapper_dir / "docker"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['compose'] and '--project-name' in args:\n"
        "    index = args.index('--project-name') + 1\n"
        "    digest = hashlib.sha256(args[index].encode()).hexdigest()[:16]\n"
        f"    project = 'ae-{owner}-' + digest\n"
        f"    (Path({str(journal)!r}) / project).touch(mode=0o600, exist_ok=True)\n"
        "    args[index] = project\n"
        f"os.execv({docker!r}, [{docker!r}, *args])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    (journal / "daemon.json").write_text(json.dumps({"id": daemon}), encoding="utf-8")
    environment["PATH"] = str(wrapper_dir) + os.pathsep + environment.get("PATH", "")


class OnlineBadcaseObserver:
    """Incrementally read ``online_badcase`` tags for the frozen accuracy slice.

    Only records from the contracted dataset and the frozen tool cases are
    counted: native slice indices are mapped back to the frozen sample
    identifiers, so a ``[4:6]`` slice reports the same samples as the manifest.
    The observer is read-only and bounded: it never raises into the execution
    loop, never touches model requests, and keeps only the most recent hits.
    """

    DETAIL_LIMIT = 20
    DETAIL_FIELDS = (
        "reason",
        "period",
        "detected_at_chars",
        "total_chars",
        "repeat_chars",
        "wasted_ms",
        "aborted",
        "max_out_len_hit",
    )

    def __init__(self, output, contract):
        self.output = Path(output)
        self.model_abbr = str(contract["model_abbr"])
        self.dataset_abbr = str(contract["dataset_abbr"])
        self.sample_ids = dict(contract["sample_ids"])
        # Native index -> frozen tool case id; absent when the slice starts at 0.
        self.slice_map = dict(contract.get("slice_index_to_tool_id") or {})
        self._files = {}
        self._seen = set()
        self._details = deque(maxlen=self.DETAIL_LIMIT)

    def poll(self):
        # AISBench writes into a timestamped run directory below the work dir.
        directories = sorted(
            path
            for path in self.output.rglob(self.model_abbr)
            if path.is_dir() and path.parent.name == "predictions"
        )
        for directory in directories:
            for path in sorted(directory.glob("*.jsonl")):
                if path.is_symlink() or not path.is_file():
                    continue
                self._read(path)
        totals = {
            "hits": 0,
            "aborted": 0,
            "max_out_len_hits": 0,
            "wasted_chars": 0,
            "wasted_ms": 0,
            "wasted_ms_samples": 0,
        }
        for state in self._files.values():
            for key in totals:
                totals[key] += state[key]
        if not totals["wasted_ms_samples"]:
            # No record carried a duration; report absence instead of a fake zero.
            totals["wasted_ms"] = None
        else:
            totals["wasted_ms"] = round(totals["wasted_ms"], 1)
        return {
            "enabled": True,
            **totals,
            "details": list(self._details),
        }

    def _new_state(self):
        return {
            "offset": 0,
            "hits": 0,
            "aborted": 0,
            "max_out_len_hits": 0,
            "wasted_chars": 0,
            "wasted_ms": 0,
            "wasted_ms_samples": 0,
        }

    def _reset(self):
        """A rewritten predictions file invalidates offsets and dedupe state."""
        self._files = {}
        self._seen = set()
        self._details.clear()

    def _read(self, path):
        key = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            return
        state = self._files.setdefault(key, self._new_state())
        offset = state["offset"]
        if size < offset:
            self._reset()
            state = self._files.setdefault(key, self._new_state())
            offset = 0
        if size == offset:
            return
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                raw = handle.read(size - offset)
        except OSError:
            return
        # Keep a trailing partial record for the next poll.
        cut = raw.rfind(b"\n")
        if cut < 0:
            return
        state["offset"] = offset + cut + 1
        for line in raw[: cut + 1].splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(row, dict):
                continue
            badcase = row.get("online_badcase")
            if not isinstance(badcase, dict):
                continue
            if row.get("data_abbr") != self.dataset_abbr:
                continue
            native_id = str(row.get("id"))
            sample_id = self.sample_ids.get(self.slice_map.get(native_id, native_id))
            if sample_id is None:
                continue
            if sample_id in self._seen:
                continue
            self._seen.add(sample_id)
            state["hits"] += 1
            if badcase.get("aborted") is True:
                state["aborted"] += 1
            if badcase.get("max_out_len_hit") is True:
                state["max_out_len_hits"] += 1
            state["wasted_chars"] += self._wasted_chars(badcase)
            wasted_ms = badcase.get("wasted_ms")
            if isinstance(wasted_ms, (int, float)) and not isinstance(wasted_ms, bool):
                state["wasted_ms"] += max(0, wasted_ms)
                state["wasted_ms_samples"] += 1
            self._details.append(self._detail(sample_id, native_id, badcase))

    @staticmethod
    def _wasted_chars(badcase):
        total = badcase.get("total_chars")
        detected = badcase.get("detected_at_chars")
        if (
            isinstance(total, int)
            and not isinstance(total, bool)
            and isinstance(detected, int)
            and not isinstance(detected, bool)
        ):
            return max(0, total - detected)
        repeat = badcase.get("repeat_chars")
        return repeat if isinstance(repeat, int) and not isinstance(repeat, bool) else 0

    def _detail(self, sample_id, native_id, badcase):
        detail = {"case_id": sample_id[:64]}
        if native_id != sample_id:
            detail["native_case_id"] = native_id[:64]
        for key in self.DETAIL_FIELDS:
            value = badcase.get(key)
            if key in {"aborted", "max_out_len_hit"}:
                if isinstance(value, bool):
                    detail[key] = value
            elif isinstance(value, bool):
                continue
            elif isinstance(value, int) or (key == "wasted_ms" and isinstance(value, float)):
                detail[key] = value
            elif isinstance(value, str):
                detail[key] = value[:64]
        return detail


class SafeToolLog:
    """Strip request diagnostics across pipe chunks before writing a readable log."""

    def __init__(self, stream):
        self.stream = stream
        self.pending = b""
        self.discard = False

    def write(self, data):
        if __package__:
            from .debug_files import clean_log, text_preview
        else:
            from debug_files import clean_log, text_preview
        *lines, self.pending = (self.pending + data).split(b"\n")
        for line in lines:
            if self.discard:
                self.discard = False
                continue
            safe = clean_log(line.decode("utf-8", "replace"))
            text = text_preview(safe, 0, len(line), len(line)).get("content", "[REDACTED]")
            self.stream.write(text.encode() + b"\n")
        if len(self.pending) > 65536:
            self.pending = b""
            if not self.discard:
                self.stream.write(b"[REDACTED long diagnostic]\n")
            self.discard = True

    def flush(self):
        self.stream.flush()

    def finish(self):
        if self.pending:
            self.write(b"\n")
        self.flush()


def capture_tool_log(proc, log, credential, publish):
    """Drain combined tool output while publishing progress on a two-second cadence."""
    import selectors
    import time

    pending = b""
    key = credential.encode()
    due = time.monotonic()
    with proc.stdout as stream, selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if now >= due:
                publish()
                due = now + 2
            if not selector.select(max(0, due - now)):
                if proc.poll() is not None:
                    break
                continue
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                break
            data = pending + chunk
            pieces = data.split(key) if key else [data]
            if len(pieces) > 1:
                log.write(b"[REDACTED]".join(pieces[:-1]) + b"[REDACTED]")
            tail = pieces[-1]
            # Keep only a suffix which could complete the credential on the next read.
            i = tail.find(key[:1], max(0, len(tail) - len(key) + 1)) if key else -1
            while i >= 0 and not key.startswith(tail[i:]):
                i = tail.find(key[:1], i + 1)
            cut = len(tail) if i < 0 else i
            log.write(tail[:cut])
            log.flush()
            pending = tail[cut:]
        if pending:
            log.write(b"[REDACTED]")
        while proc.poll() is None:
            publish()
            time.sleep(2)


def _plain_http_allowed(endpoint, hostname, spec):
    try:
        private_address = ipaddress.ip_address(hostname).is_private
    except ValueError:
        private_address = False
    approved_endpoint = str(spec.get("http_endpoint") or "").rstrip("/").removesuffix("/v1")
    return bool(hostname) and (
        private_address or endpoint.rstrip("/").removesuffix("/v1") == approved_endpoint
    )


def _collect_native_files(collect, output, contract):
    if not contract:
        return []
    try:
        return collect(output, contract)
    except ValueError as exc:
        if str(exc) != "Native prediction evidence exceeds budget":
            raise
        return []


def execute(folder, spec):
    validate_spec(spec)
    private = folder
    if str(folder.parent) in {"/var/lib/autoeval/artifacts", os.getenv("AE_RETAINED_JOB_ROOT")}:
        private = Path("/tmp") / ("autoeval-private-" + folder.name)
    agent_config_path = None
    output = None
    secret_path = private / "credential.json"
    key = json.loads(secret_path.read_text())["value"]
    try:
        if spec["kind"] == "planner_plan":
            if not planner_available():
                raise ValueError("Planner unavailable")
            from planning_calculation import calculate

            work = folder / "calculation"
            work.mkdir(exist_ok=True)
            return {
                "report": calculate(
                    spec["inputs"],
                    spec["curve"],
                    spec["resource"],
                    spec["history"],
                    str(work),
                    recommend=spec["inputs"].get("recommend", True),
                )
            }
        if spec["kind"] == "planner_probe":
            if not planner_available():
                raise ValueError("Planner unavailable")
            import urllib.request

            from autoeval_planner.probe import run_probe

            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            # 探测请求直接访问已登记的模型 endpoint；平台容器继承 HTTP(S) 代理，
            # 私有模型地址经代理可能返回空响应，探测分支需显式绕过代理。
            urllib.request.install_opener(
                urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
            )

            import time

            started = time.monotonic()
            progress_path = folder / "progress.json"
            initial_total = len(spec["options"]["concurrency_levels"])

            def publish(stage, concurrency=None, completed=0, total=None):
                value = {
                    "job_id": folder.name,
                    "stage": stage,
                    "current_concurrency": concurrency,
                    "completed_levels": completed,
                    "total_levels": total if total is not None else initial_total,
                    "observed_at": datetime.now(UTC).isoformat(),
                    "elapsed_sec": round(time.monotonic() - started, 3),
                }
                temporary = progress_path.with_suffix(".tmp")
                temporary.write_text(json.dumps(value))
                # Windows scanners can briefly hold the previous progress file.
                for attempt in range(5):
                    try:
                        temporary.replace(progress_path)
                        break
                    except PermissionError:
                        if attempt == 4:
                            raise
                        time.sleep(0.02)

            def progress_update(stage, concurrency, completed, total):
                publish(stage, concurrency, completed, total)

            publish("preparing", completed=0)
            probe_options = dict(spec["options"])
            adaptive = bool(probe_options.pop("adaptive", False))
            maximum = int(probe_options.pop("max_concurrency", 1024))
            # Retries disabled; budget includes a full non-stream fallback per level.
            profile = run_probe(
                api_key=key,
                adaptive=adaptive,
                max_concurrency=maximum,
                progress=progress_update,
                **probe_options,
                retries=0,
                timeout=120,
                stream=True,
            )
            publish("archiving", completed=len(profile.levels), total=len(profile.levels))
            return {
                "curve": profile.to_dict(),
                "progress": json.loads(progress_path.read_text()),
            }
        config = spec["compilation"]["config"]
        # Keep the public directory entry in the ephemeral job tree. The browser
        # opens the verified bind source for this entry when a mount is recorded.
        (folder / "output").mkdir(exist_ok=True)
        if config["subcommand"] in {"agentx", "llm_perf"} and config["params"].get("kind") in {"agentx", "inference"}:
            if not performance_adapter_available():
                raise ValueError("Performance adapter unavailable")
            revision, reasons, warnings = tool_available(spec)
            if reasons:
                raise ValueError("Tool unavailable: " + reasons[0])
            return {
                **performance_adapter.execute(config["params"], folder, key),
                # The performance result cannot encode its own tool identity; keep the
                # observed version beside it instead of only the contracted one.
                "tool_identity": tool_identity(spec, revision, warnings),
            }
        if not package_available("autoeval-benchmark-adaptor"):
            raise ValueError("Adaptor unavailable")
        revision, reasons, warnings = tool_available(spec)
        if reasons:
            raise ValueError("Tool unavailable: " + reasons[0])
        identity = tool_identity(spec, revision, warnings)
        config = json.loads(json.dumps(spec["compilation"]["config"]))
        config["params"]["api_key"] = key
        if config.get("subcommand") == "llm_accuracy" and isinstance(
            config["params"].get("url"), str
        ):
            # 已冻结的旧配置可能把带 /v1 的登记地址直接写进了 url
            config["params"]["url"] = aisbench_url(config["params"]["url"])
        if spec.get("skip_aisbench_warmup"):
            executable = config["params"].get("python_executable") or sys.executable
            config["params"]["python_executable"] = aisbench_without_warmup(folder, executable)
        output = performance_adapter.job_output_dir(folder)
        output.mkdir(exist_ok=True)
        config["params"]["work_dir"] = str(output)
        config_path = private / "private-config.json"
        command = configured_adaptor(config_path)
        if uses_scenario_python(spec):
            # 部署合成模板的镜像解释器未必带场景工具，按场景声明指定
            subcommand = config.get("subcommand")
            scenario = AGENT_SCENARIOS.get(subcommand)
            agent_python = config["params"].get("python_executable") or (
                scenario_python(*scenario) if scenario else None
            )
            if agent_python:
                config["params"]["python_executable"] = agent_python
                command += ["--python", agent_python]
        runtime = spec["compilation"].get("runtime_config", {})
        if set(runtime) - {"execution", "datasets_dir", "container_name"}:
            raise ValueError("Unsupported nested runtime settings")
        # The selected Docker container / SSH host is already the execution environment.
        # No nested container launch is inferred from compiler UI defaults.
        if runtime.get("datasets_dir") and not Path(runtime["datasets_dir"]).is_dir():
            raise ValueError("Dataset directory missing in execution environment")
        # Keep upstream/scorer source immutable. MMEngine must not serialize imported
        # Python modules as literal configuration values (e.g. copy=<module ...>).
        compatibility = folder / "config-compatibility"
        compatibility.mkdir(exist_ok=True)
        (compatibility / "sitecustomize.py").write_text(
            "import types\nfrom mmengine.config import Config\n"
            "_dump = Config.dump\n"
            "def _safe_dump(self, *args, **kwargs):\n"
            "    for name in list(self.keys()):\n"
            "        if isinstance(self[name], types.ModuleType): self.pop(name)\n"
            "    return _dump(self, *args, **kwargs)\n"
            "Config.dump = _safe_dump\n"
        )
        environment = dict(os.environ)
        if config.get("subcommand") == "pier_agent":
            # Pier has its own virtualenv without MMEngine. Do not import it here.
            (compatibility / "sitecustomize.py").write_text(
                PIER_ROOTLESS_HOOK if environment.get("AE_PIER_ROOTLESS") == "1" else "",
                encoding="utf-8",
            )
            # Pier 在进程内用 tempfile 生成额外的 compose 资源覆盖文件（含 Node CPU clamp 挂载）。
            # 容器内 /tmp 对宿主机 Docker daemon 不可见，改到宿主与容器同路径挂载的输出目录。
            pier_tmp = output / ".autoeval-tmp"
            pier_tmp.mkdir(exist_ok=True)
            environment["TMPDIR"] = str(pier_tmp)
        contract = spec.get("case_contract")
        observe = observe_process(spec["compilation"].get("adaptor_revision"), config)
        harbor_contract = None
        tool_root = config["params"].get("ais_bench_root")
        route_folder = folder / "route-observation"
        observe_route = bool(contract and spec.get("route_target"))
        route_seen = set()
        if config.get("subcommand") == "llm_accuracy" and contract:
            with (compatibility / "sitecustomize.py").open("a", encoding="utf-8") as stream:
                stream.write(
                    "from sample_dispatch import install, is_task_process\n"
                    f"if is_task_process({tool_root!r}, 'llm_accuracy'):\n"
                    "    from ais_bench.benchmark.openicl.icl_inferencer.icl_gen_inferencer "
                    "import GenInferencer\n"
                    f"    install(GenInferencer, {str(folder / 'sample-dispatch')!r}, {contract!r})\n"
                )
                if observe_route and "tool_version_differs" in warnings:
                    try:
                        route_folder.mkdir(exist_ok=True, mode=0o700)
                        (route_folder / "failed").touch(mode=0o600)
                    except OSError:
                        pass
                elif observe_route:
                    stream.write(
                        "    try:\n"
                        "        import route_observer\n"
                        f"        route_observer.install(GenInferencer, {str(route_folder)!r}, "
                        f"{contract!r}, {spec['route_target']!r})\n"
                        "    except Exception:\n"
                        "        import pathlib\n"
                        "        try:\n"
                        f"            _route = pathlib.Path({str(route_folder)!r})\n"
                        "            _route.mkdir(exist_ok=True, mode=0o700)\n"
                        "            (_route / 'failed').touch(mode=0o600)\n"
                        "        except OSError:\n"
                        "            pass\n"
                    )
                if observe:
                    stream.write(
                        "    from process_observer import install_predictions\n"
                        "    install_predictions()\n"
                        f"if is_task_process({tool_root!r}, 'llm_judging'):\n"
                        "    from ais_bench.benchmark.openicl.icl_evaluator.icl_base_evaluator "
                        "import BaseEvaluator\n"
                        "    from process_observer import observe_evaluator\n"
                        f"    observe_evaluator(BaseEvaluator, {str(folder)!r}, {len(contract['case_ids'])})\n"
                    )
        params = config["params"]
        if config.get("subcommand") == "harbor_agent":
            prepare_automation_sampling(params)
            if (
                params.get("agent_name") == "mini-swe-agent"
                and not params.get("agent_import_path")
                and params.get("dataset_abbr") == "harbor_deepswe-v1.1"
                and params.get("api_base")
            ):
                # Harbor also consumes the model name before constructing the installed agent.
                if params.get("model_names"):
                    params["model_names"] = list(map(openai_gateway_model, params["model_names"]))
                environment["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
                params["agent_env"] = {
                    **(params.get("agent_env") or {}),
                    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                }
            kwargs = params.get("agent_kwargs") or {}
            if (
                spec["compilation"]["adaptor_revision"] in LOCAL_CLI_ADAPTORS
                and params.get("agent_name") == "mini-swe-agent"
                and not params.get("agent_import_path")
                and params.get("dataset_abbr") == "harbor_deepswe-v1.1"
                and kwargs.get("config") is not None
            ):
                inline = kwargs["config"]
                if not isinstance(inline, dict) or kwargs.get("config_file") is not None:
                    raise ValueError("Expected one inline MiniSweAgent configuration mapping")
                # MMEngine wraps inline mappings in ConfigDict, which Harbor's YAML
                # dumper cannot serialize. Harbor accepts the same JSON via config_file.
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=private, suffix=".json", delete=False
                ) as agent_config:
                    agent_config_path = Path(agent_config.name)
                    json.dump(inline, agent_config, ensure_ascii=False, allow_nan=False)
                # An absent key makes AISBench inject its default inline config.
                kwargs.update(config=None, config_file=str(agent_config_path))
            harbor_contract = spec.get("harbor_dispatch_contract")
            if harbor_contract:
                with (compatibility / "sitecustomize.py").open("a", encoding="utf-8") as stream:
                    stream.write(
                        "from sample_dispatch import install_harbor, is_task_process, is_inline_harbor\n"
                        f"_agent_worker = is_task_process({tool_root!r}, 'harbor_agent')\n"
                        "if _agent_worker:\n"
                        "    from harbor.trial.trial import Trial\n"
                        f"    install_harbor(Trial, {str(folder / 'sample-dispatch')!r}, "
                        f"{harbor_contract['aliases']!r})\n"
                    )
                    if observe:
                        stream.write(
                            f"if _agent_worker or is_inline_harbor({tool_root!r}):\n"
                            "    from harbor.trial.trial import Trial\n"
                            "    from process_observer import observe_harbor\n"
                            f"    observe_harbor(Trial, {str(folder)!r}, {harbor_contract['aliases']!r})\n"
                        )
                    if observe and params.get("agent_name")=="mini-swe-agent":
                        stream.write(
                            "    try:\n"
                            "        import litellm\n"
                            "        from process_observer import observe_completions\n"
                            f"        observe_completions(litellm, {str(folder)!r})\n"
                            "    except Exception:\n"
                            "        pass\n"
                        )
            scope_harbor_compose(folder, environment)
        if config.get("subcommand") == "pier_agent":
            harbor_contract = spec.get("harbor_dispatch_contract")
            if harbor_contract and harbor_contract.get("dataset") == "AutomationBench":
                command = configure_automation_pier(
                    config["params"], harbor_contract, secret_path, environment, compatibility, command
                )
            if observe and harbor_contract:
                with (compatibility / "sitecustomize.py").open("a", encoding="utf-8") as stream:
                    stream.write(
                        "\nimport os, sys\n"
                        "if os.path.basename(sys.argv[0]) == 'pier' and sys.argv[1:2] == ['run']:\n"
                        "    from pier.trial.trial import Trial\n"
                        "    from process_observer import observe_harbor\n"
                        f"    observe_harbor(Trial, {str(folder)!r}, "
                        f"{harbor_contract['aliases']!r}, pier=True)\n"
                    )
            # Pier 同样用 docker compose 起 trial/verifier，限定项目名后再做 Docker I/O
            scope_harbor_compose(folder, environment)
        from urllib.parse import urlsplit

        endpoint = config["params"].get("url") or config["params"].get("api_base") or ""
        hostname = urlsplit(endpoint).hostname if endpoint else None
        if endpoint.startswith("http://") and not _plain_http_allowed(endpoint, hostname, spec):
            raise ValueError("Plain HTTP requires the approved local model endpoint or a private proxy")
        if hostname:
            # 评测容器会继承节点 Docker 客户端的代理配置；模型端点已在目标登记中核准，
            # 这里为其设置直连，避免节点侧代理故障或未覆盖该域名导致整批请求失败。
            bypass = ",".join(filter(None, [environment.get("NO_PROXY", ""), hostname]))
            environment["NO_PROXY"] = environment["no_proxy"] = bypass
            if config.get("subcommand") == "harbor_agent":
                # The isolated trial may have no resolver. Harbor checks the
                # phase allowlist again before sharing this mapping with it.
                origin = approved_harbor_origin(config["params"])
                if origin:
                    environment["AE_DEEPSWE_MODEL_ORIGIN"] = origin
                agent_env = config["params"].setdefault("agent_env", {})
                agent_env["NO_PROXY"] = agent_env["no_proxy"] = bypass
        with config_path.open("w", encoding="utf-8") as stream:
            config_path.chmod(0o600)
            json.dump(config, stream)
        environment["PYTHONPATH"] = (
            os.pathsep.join(
                [str(compatibility), str(Path(__file__).parent), environment.get("PYTHONPATH", "")]
            )
        )
        if beam := _beam_module(config):
            beam.validate(config["params"], contract)
            if spec["compilation"]["adaptor_revision"] != PROCESS_ADAPTOR or key:
                raise ValueError("Offline beam requires the pinned adapter and a keyless local target")
            environment.update(
                HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HOME="/tmp",
                USER="autoeval", LOGNAME="autoeval",
            )
            command = [
                sys.executable, str(Path(__file__).with_name("beam_cpu.py")),
                str(folder), str(output), json.dumps(contract),
            ]
        generation_kwargs = config["params"].get("generation_kwargs")
        observer = (
            OnlineBadcaseObserver(output, contract)
            if config.get("subcommand") == "llm_accuracy"
            and isinstance(generation_kwargs, dict)
            and generation_kwargs.get("online_badcase")
            and contract
            else None
        )
        if __package__:
            from autoeval_runtime.answer_quality import live_trials, reply
        else:
            from answer_quality import live_trials, reply
        progress = {
            "job_id": folder.name,
            "stage": "tool_running",
            "observed_at": datetime.now(UTC).isoformat(),
        }
        if observer is not None:
            progress["online_badcase"] = observer.poll()
        (folder / "progress.json").write_text(json.dumps(progress))
        import time

        if __package__:
            from .native_predictions import (
                capture_predictions,
                collect,
                prediction_stages,
                selected,
            )
        else:
            from native_predictions import capture_predictions, collect, prediction_stages, selected

        if observe:
            if __package__:
                from . import process_observer
            else:
                import process_observer

        final_stages = {}
        start = datetime.now(UTC).timestamp()
        with (folder / "tool.log").open("ab") as log:
            retained = private != folder or observe_route
            proc = subprocess.Popen(
                command, stdout=subprocess.PIPE if retained else log,
                stderr=subprocess.STDOUT, env=environment,
            )

            def publish(final=False):
                value = dict(progress, observed_at=datetime.now(UTC).isoformat())
                if observer is not None:
                    try:
                        value["online_badcase"] = observer.poll()
                    except (OSError, ValueError, UnicodeError):
                        value["online_badcase"] = {
                            "enabled": True,
                            "collection_error": "online_badcase_observation_failed",
                        }
                if contract:
                    try:
                        found = selected(collect(output, contract), contract)
                        value["answer_observations"] = [
                            {"sample": contract["sample_ids"][key], "attempt": 1,
                             "replies": [reply(row, row.get("success") is True)]}
                            for key, (row, _) in found.items()
                        ]
                        value.update(
                            finish_count=len(found),
                            total_count=len(contract["case_ids"]),
                            source="aisbench_native_predictions",
                            stages=prediction_stages(output, contract, found),
                            process_id=proc.pid,
                            start_time=start,
                            snapshot_kind="final" if final else "live",
                            # 运行中逐样本可见：只暴露样本标识与执行状态，不含证据
                            cases=[
                                {
                                    "sample_id": str(case_id),
                                    "state": "succeeded" if row.get("success") else "failed",
                                    "input_tokens": row.get("input_tokens"),
                                    "output_tokens": row.get("output_tokens"),
                                }
                                for case_id, (row, _file) in sorted(found.items())[:1000]
                            ],
                        )
                        if final:
                            value["tool_exit_code"] = proc.returncode
                    except (OSError, ValueError, UnicodeError):
                        value["collection_error"] = "native_prediction_observation_failed"
                if observe:
                    try:
                        if contract and "stages" in value:
                            process_observer.llm_stages(folder, value["stages"], found)
                        elif harbor_contract:
                            value.update(
                                stages=process_observer.harbor_stages(
                                    folder, harbor_contract["case_ids"], params.get("n_attempts", 1)
                                ),
                                snapshot_kind="final" if final else "live",
                            )
                        if final:
                            value["tool_exit_code"] = proc.returncode
                            final_stages.update(value.get("stages", {}))
                            for phase in final_stages.values():
                                # An interrupted worker has no authoritative phase terminal event.
                                if phase.get("status") in ("waiting", "running"):
                                    phase.pop("status")
                    except (LookupError, TypeError, OSError, ValueError, RuntimeError, AttributeError):
                        # Optional telemetry must not interrupt a running tool.
                        value["collection_error"] = "phase_observation_failed"
                if spec.get("harbor_dispatch_contract"):
                    try:
                        value["answer_observations"] = live_trials(
                            output, folder / "sample-dispatch", spec["harbor_dispatch_contract"]
                        )
                    except (OSError, ValueError):
                        value["collection_error"] = "trajectory_observation_failed"
                if observe_route:
                    try:
                        if __package__:
                            from .route_observer import publish as route_progress
                        else:
                            from route_observer import publish as route_progress
                        value["route_observation"] = route_progress(
                            route_folder, len(contract["case_ids"]), final, log, route_seen
                        )
                    except Exception:  # noqa: BLE001 - optional telemetry
                        value["route_observation"] = {"failed": True, "final": final, "groups": []}
                temporary = folder / "progress.tmp"
                temporary.write_text(json.dumps(value))
                temporary.replace(folder / "progress.json")

            if retained:
                if observe_route:
                    safe_log = SafeToolLog(log)
                    capture_tool_log(proc, safe_log, key, publish)
                    safe_log.finish()
                else:
                    capture_tool_log(proc, log, key, publish)
            else:
                while proc.poll() is None:
                    publish()
                    time.sleep(2)
            completed = subprocess.CompletedProcess(command, proc.returncode)
            publish(final=True)
        with (folder / "tool.log").open("rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 12000))
            diagnostic = stream.read(12000).decode("utf-8", errors="replace")
        if key:
            diagnostic = diagnostic.replace(key, "[REDACTED]")
        result, size = read_job_result(output, key, config["subcommand"], completed.returncode)
        restore_accuracy_indices(result, contract)
        if observe and contract and final_stages:
            try:
                process_observer.singleton_timing(folder, result, final_stages)
            except (KeyError, TypeError, OSError, ValueError, AttributeError):
                pass
        native_files = _collect_native_files(collect, output, contract)
        if spec.get("harbor_dispatch_contract"):
            # A diagnostic read cannot invalidate a completed tool result.
            try:
                observations = live_trials(output, folder / "sample-dispatch", spec["harbor_dispatch_contract"])
            except (OSError, ValueError):
                observations = []
            trials = {g["trial"]: g["replies"] for g in observations}
            for case in result.get("cases", []):
                trial = case.get("trial_name") or case.get("trial_dir")
                if trial in trials:
                    case["observed_replies"] = trials[trial]
        elif contract:
            native = selected(native_files, contract)
            for case in result.get("cases", []):
                match = native.get(str(case.get("case_id")))
                if match:
                    row = match[0]
                    case["observed_replies"] = [reply({**case, **row}, row.get("success") is True)]
        if config.get("subcommand") in {"harbor_agent", "pier_agent"}:
            attach_harbor_evidence(
                output, result, max(0, 12 * 1024 * 1024 - size), key,
                legacy_counts=spec["compilation"].get("adaptor_revision") == DEEPSWE_ADAPTOR,
            )
            if observe:
                try:
                    process_observer.attach_timings(folder,result)
                except (OSError, ValueError, TypeError,AttributeError):
                    pass
        if contract and native_files:
            capture_predictions(
                {"unified_result": result, "native_files": native_files, "case_contract": contract},
                spec,
            )
        if completed.returncode:
            result_diagnostic = diagnostic
        elif contract and contract["case_ids"] and not result.get("cases") and not native_files:
            result_diagnostic = missing_prediction_diagnostic(output)
        else:
            result_diagnostic = None
        return {
            "unified_result": result,
            "job_outputs": job_outputs(folder, key),
            "native_files": native_files,
            "case_contract": contract,
            "tool_exit_code": completed.returncode,
            "diagnostic": result_diagnostic,
            "tool_identity": identity,
        }
    except Exception:
        # A tool can leave completed trials without producing a valid unified result.
        if outputs := job_outputs(folder, key):
            with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as stream:
                json.dump({"job_outputs": outputs}, stream)
            Path(stream.name).replace(folder / "result.json")
        raise
    finally:
        if agent_config_path is not None:
            agent_config_path.unlink(missing_ok=True)
        secret_path.unlink(missing_ok=True)
        (private / "private-config.json").unlink(missing_ok=True)
        if output is not None and key:
            if __package__:
                from .debug_files import scrub_generated_configs
            else:
                from debug_files import scrub_generated_configs
            try:
                scrub_generated_configs(output, key)
            except OSError:
                print("Generated configuration cleanup incomplete", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["preflight"]:
        raw = sys.stdin.read()
        print(json.dumps(preflight(json.loads(raw) if raw.strip() else None)))
