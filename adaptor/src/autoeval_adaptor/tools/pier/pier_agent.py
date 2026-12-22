"""基于 Pier 的 DeepSWE Agent 适配器（仅 mini-swe-agent，镜像内离线运行）。

Pier 控制端、DeepSeek patch 与 mini-swe-agent 都固化在 ``pier/pier_agent`` 场景镜像里，
适配器只负责把平台参数翻译成 ``pier run`` 命令，并按时间戳目录产出统一结果。
"""

from __future__ import annotations

import ipaddress
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from ...config import MISSING, ParamReader
from ...errors import ConfigError
from ...preflight import PreflightReport
from ...registry import register
from ..base import BaseAdapter, PreparedRun

# 场景镜像内的固定路径，由 adaptor/docker/pier/pier_agent/Dockerfile 提供
PIER_PYTHON = "/opt/venvs/pier/bin/python"
PIER_CONTROLLER = "/opt/pier-controller"
# 复用 harbor agent-deps 中已解析的 mini-swe-agent venv，运行期无需安装；
# 放在 /opt 下并全局可读，因为平台按节点用户（非 root）启动作业容器
MINI_VENV = "/opt/venvs/mini-swe-agent"
AGENT_IMPORT_PATH = "local_pier_agent:ControllerMiniSwe"

# 运行期禁止外网：默认剔除节点 Docker 客户端注入的代理，仅保留显式声明
PROXY_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")

FIELDS = {
    "path": "str",
    "task_names": "list_str",
    "n_concurrent": "int",
    "n_attempts": "int",
    "max_retries": "int",
    "model_names": "list_str",
    "api_base": "str",
    "api_key": "str",
    "agent_env": "dict",
    "environment_env": "dict",
    "extra_allowed_hosts": "list_str",
    "timeout": "float",
    "override_timeout_sec": "float",
    "no_delete": "bool",
    "debug": "bool",
    "dataset_abbr": "str",
}


@register("pier", "pier_agent")
class PierAgentAdapter(BaseAdapter):
    tool = "pier"
    subcommand = "pier_agent"

    def prepare(self, params: dict, *, container=None) -> PreparedRun:
        reader = ParamReader(params)

        abbr = reader.take("abbr", required=True)
        work_dir = Path(reader.take("work_dir", required=True)).expanduser()
        python_executable = reader.take("python_executable", default=PIER_PYTHON)

        values: dict = {}
        for key, kind in FIELDS.items():
            value = reader.take_optional(key, kind=kind)
            if value is not MISSING:
                values[key] = value
        reader.finish()

        tasks_root = Path(str(values.get("path") or "")).expanduser()
        if not str(values.get("path") or "").strip():
            raise ConfigError("params 必须提供 path（DeepSWE 任务目录）")
        task_names = [str(name) for name in (values.get("task_names") or [])]
        task_path, include_task_names = _select_tasks(tasks_root, task_names)

        model_names = values.get("model_names") or []
        if len(model_names) != 1 or not str(model_names[0]).strip():
            raise ConfigError("params.model_names 必须是恰好一个模型名")

        if container is not None:
            python_executable = container.python or python_executable

        timeout = values.get("timeout")
        if timeout is None:
            timeout = values.get("override_timeout_sec")

        stamp = time.strftime("%Y%m%d_%H%M%S")
        job_name = _job_name(abbr)
        jobs_dir = work_dir / stamp / "jobs"
        command = _build_command(
            python_executable=python_executable,
            task_path=task_path,
            model=str(model_names[0]),
            jobs_dir=jobs_dir,
            job_name=job_name,
            n_concurrent=int(values.get("n_concurrent") or 1),
            n_attempts=int(values.get("n_attempts") or 1),
            max_retries=int(values.get("max_retries") or 0),
            no_delete=bool(values.get("no_delete", True)),
            include_task_names=include_task_names,
        )

        return PreparedRun(
            tool=self.tool,
            subcommand=self.subcommand,
            work_dir=work_dir,
            cwd=PIER_CONTROLLER,
            env=_build_env(
                api_base=values.get("api_base"),
                api_key=values.get("api_key"),
                agent_env=values.get("agent_env") or {},
                environment_env=values.get("environment_env") or {},
                extra_allowed_hosts=values.get("extra_allowed_hosts") or [],
            ),
            command=command,
            python_executable=python_executable,
            timeout=float(timeout) if timeout is not None else None,
            mode="agent",
            container=container,
            summary={
                "abbr": abbr,
                "model": str(model_names[0]),
                "path": str(task_path),
                "dataset_abbr": values.get("dataset_abbr"),
                "job_name": job_name,
                "jobs_dir": str(jobs_dir),
                "n_concurrent": int(values.get("n_concurrent") or 1),
                "n_attempts": int(values.get("n_attempts") or 1),
                "work_dir": str(work_dir),
                "container": container.name if container else None,
            },
            preflight_context={
                "pier": {
                    "python": python_executable,
                    "controller": AGENT_IMPORT_PATH,
                    "mini_venv": MINI_VENV,
                    "tasks": str(task_path),
                    "task_names": include_task_names,
                    "model": str(model_names[0]),
                }
            },
        )

    def preflight(self, prepared: PreparedRun):
        report = PreflightReport(tool=prepared.tool, subcommand=prepared.subcommand)
        context = prepared.preflight_context.get("pier") or {}
        report.environment["pier_python"] = context.get("python")
        report.environment["mini_venv"] = context.get("mini_venv")

        tasks = Path(str(context.get("tasks") or ""))
        task_names = [str(name) for name in context.get("task_names") or []]
        candidates = [tasks / name for name in task_names] if task_names else [tasks]
        if all(path.is_dir() and (path / "task.toml").is_file() for path in candidates):
            report.add("DeepSWE 任务目录", "pass", str(tasks))
        else:
            report.add(
                "DeepSWE 任务目录",
                "warn",
                f"当前环境看不到任务目录 {tasks}；执行节点需挂载数据集资产",
            )

        executable = Path(str(context.get("python") or ""))
        if executable.is_absolute() and executable.is_file():
            report.add("Pier 解释器", "pass", str(executable))
        else:
            report.add(
                "Pier 解释器",
                "warn",
                f"未找到 {executable}；仅在 pier/pier_agent 场景镜像内可用",
            )

        if any(key in os.environ for key in PROXY_KEYS):
            report.add(
                "运行期网络",
                "warn",
                "检测到外部代理变量，已在执行环境中剔除；评测只允许访问模型网关",
            )
        else:
            report.add("运行期网络", "pass", "未设置外部代理")
        return report

    def collect_results(self, prepared: PreparedRun, output_dir: Path) -> dict:
        from .pier_results import collect_pier_results

        return collect_pier_results(prepared, output_dir)


def _select_tasks(tasks_root: Path, task_names: list[str]) -> tuple[Path, list[str]]:
    """单 case 收窄到任务子目录；多 case 保留任务根目录并用 Pier include 过滤。"""
    if not task_names:
        return tasks_root, []
    if any(not name.strip() for name in task_names):
        raise ConfigError("task_names 不能包含空任务名")
    if len(task_names) == 1:
        candidate = tasks_root / task_names[0]
        if not candidate.is_dir():
            raise ConfigError(f"任务目录不存在: {candidate}")
        return candidate, []
    missing = [name for name in task_names if not (tasks_root / name).is_dir()]
    if missing:
        raise ConfigError(f"任务目录不存在: {tasks_root / missing[0]}")
    return tasks_root, task_names


def _job_name(abbr: str) -> str:
    value = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(abbr)).strip("_")
    return f"pier_{value or 'run'}"


def _build_command(
    *,
    python_executable: str,
    task_path: Path,
    model: str,
    jobs_dir: Path,
    job_name: str,
    n_concurrent: int,
    n_attempts: int,
    max_retries: int,
    no_delete: bool,
    include_task_names: list[str] | None = None,
) -> list[str]:
    # pier 控制台脚本与解释器同目录（POSIX 路径，避免 Windows 反斜杠污染命令）
    base = str(python_executable or "")
    pier = base.rsplit("/", 1)[0] + "/pier" if "/" in base else "pier"
    command = [
        pier,
        "run",
        "-p",
        str(task_path),
        "--env",
        "docker",
        "--agent-import-path",
        AGENT_IMPORT_PATH,
        # worker 要求 openai/ 前缀；含斜杠的网关模型名（如 Qwen/Qwen3-32B）也要补前缀
        "--model",
        model if model.startswith("openai/") else f"openai/{model}",
        "--jobs-dir",
        str(jobs_dir),
        "--job-name",
        job_name,
        "--n-attempts",
        str(n_attempts),
        "--n-concurrent",
        str(n_concurrent),
        "--max-retries",
        str(max_retries),
        # 运行期不得重建/拉取镜像：任务镜像由数据集资产预导入
        "--no-force-build",
    ]
    for name in include_task_names or []:
        command += ["--include-task-name", str(name)]
    if no_delete:
        command.append("--no-delete")
    command.append("-y")
    return command


def _build_env(
    *,
    api_base,
    api_key,
    agent_env: dict,
    environment_env: dict,
    extra_allowed_hosts: list,
) -> dict:
    env = os.environ.copy()
    overrides = {**environment_env, **agent_env}
    # 运行期不继承外部代理；仅当调用方显式给出代理时才放行
    explicit = {key: value for key, value in overrides.items() if key in PROXY_KEYS}
    for key in PROXY_KEYS:
        env.pop(key, None)
    env.update(explicit)

    bypass = _no_proxy(api_base, extra_allowed_hosts, env)
    for key in NO_PROXY_KEYS:
        env[key] = bypass

    if api_base:
        env["OPENAI_API_BASE"] = str(api_base)
        env["OPENAI_BASE_URL"] = str(api_base)
    if api_key:
        env["OPENAI_API_KEY"] = str(api_key)
    env["MINI_VENV"] = MINI_VENV
    env["PYTHONPATH"] = (
        PIER_CONTROLLER + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    )
    env.setdefault("MINISWE_MODE", "tools")
    env.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    env["PYTHONUNBUFFERED"] = "1"
    env.update({key: str(value) for key, value in overrides.items()})

    if api_base and str(api_base).startswith("http://"):
        host = urlsplit(str(api_base)).hostname or ""
        allowed_http_hosts = set()
        for value in extra_allowed_hosts or []:
            text = str(value).strip()
            if not text:
                continue
            candidate = text if "//" in text else "//" + text
            host_name = urlsplit(candidate).hostname
            if host_name:
                allowed_http_hosts.add(host_name)
        try:
            private = ipaddress.ip_address(host).is_private
        except ValueError:
            private = host in {"localhost", "127.0.0.1"}
        if not private and host not in allowed_http_hosts:
            raise ConfigError("明文 HTTP 只允许访问本地、私网或已显式允许的模型主机")
    return env


def _no_proxy(api_base, extra_allowed_hosts: list, env: dict) -> str:
    hosts = []
    for value in (api_base, *extra_allowed_hosts):
        if not value:
            continue
        host = urlsplit(str(value)).hostname if "//" in str(value) else str(value)
        if host:
            hosts.append(host)
    existing = next((env.get(key) for key in NO_PROXY_KEYS if env.get(key)), "")
    values = [item for item in str(existing).split(",") if item]
    for host in hosts:
        if host not in values:
            values.append(host)
    return ",".join(values)
