"""Pier 0.3.1 bridge to the pinned AutomationBench official worker."""

import asyncio
import hashlib
import json
import os
import shlex
import tempfile
from pathlib import Path
from uuid import UUID

from pier.agents.base import BaseAgent

MODEL = "deepseek-flash"
BASE = "https://api.deepseek.com"
LIMIT = 32
OUTPUT = 8192
GUARD = "a3a191b1e20902f619b75e8e58a8de839ebbcd3d81085bb6ad947ea3683dbeb4"
ENV = {
    "AE_ACCEPTANCE_MODEL": MODEL,
    "AE_ACCEPTANCE_API_BASE": BASE,
    "AE_ACCEPTANCE_MAX_REQUESTS": str(LIMIT),
    "AE_ACCEPTANCE_MAX_OUTPUT_TOKENS": str(OUTPUT),
    "AE_ACCEPTANCE_EFFORT": "high",
    "NO_PROXY": "api.deepseek.com",
    "no_proxy": "api.deepseek.com",
}

# Executed inside the pinned task container. No prompt or policy is added.
WORKER = """
import hashlib, os, sitecustomize, sys
from pathlib import Path
import httpx
import automationbench.clients as clients
from automationbench_adapter.main import main

guard = Path(sitecustomize.__file__)
if (hashlib.sha256(guard.read_bytes()).hexdigest() != sys.argv.pop(1)
        or Path(httpx.AsyncClient.send.__code__.co_filename) != guard):
    raise RuntimeError("Missing HTTP request budget guard")
clients._RETRY_MAX_ATTEMPTS = 1
client = clients.RetryingOpenAIChatCompletionsClient
setup = client.setup_client
def one_attempt(self, config):
    sdk = setup(self, config)
    sdk.max_retries = 0
    return sdk
client.setup_client = one_attempt
path = Path(sys.argv.pop(1))
os.environ["OPENAI_API_KEY"] = path.read_text().strip()
path.unlink()
main()
"""


def bind_trial(trial):
    """Pier's session_id is a display name. Bind events to the actual result UUID."""
    execute = trial._execute_agent

    async def run(self):
        if isinstance(self._agent, AutomationBenchOfficialAgent):
            self._agent.trial_id = str(UUID(str(self.result.id)))
        return await execute(self)

    trial._execute_agent = run


def usage(folder, trial_id, model=MODEL, limit=LIMIT):
    """Only supply native totals to Pier for a sealed, matching worker output."""
    completion = json.loads((folder / "completion.json").read_bytes())
    data = (folder / "events.jsonl").read_bytes()
    if (
        completion["trial_id"] != trial_id
        or completion["model"] != model
        or completion["termination"] != "completed"
        or hashlib.sha256(data).hexdigest() != completion["files"]["events.jsonl"]
    ):
        raise ValueError("Mismatched official completion")
    events = [json.loads(line) for line in data.splitlines()]
    if len(events) != completion["last_event_sequence"] or events[-1]["kind"] != "frozen":
        raise ValueError("Incomplete official completion")
    if any(e["trial_id"] != trial_id or e["sequence"] != i for i, e in enumerate(events, 1)):
        raise ValueError("Mismatched event stream")
    rows = [e["response"] for e in events if e["kind"] == "model_response"]
    if not 0 < len(rows) <= limit or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Unexpected number of responses")

    def total(field):
        values = [(row.get("usage") or {}).get(field) for row in rows]
        if all(type(value) is int and value >= 0 for value in values):
            return sum(values)
        return None

    return total("prompt_tokens"), total("completion_tokens")


class AutomationBenchOfficialAgent(BaseAgent):
    SUPPORTS_ATIF = True

    @staticmethod
    def name():
        return "automationbench-official"

    def version(self):
        return "0.1.0"

    async def setup(self, environment):
        if (
            self._parsed_model_name != os.environ.get("AE_ACCEPTANCE_MODEL", MODEL)
            or not environment.capabilities.mounted
        ):
            raise ValueError("Requires the registered model and mounted logs")
        if "AE_PIER_CREDENTIAL_FILE" in os.environ:
            # The registered offline image is the base in the task Dockerfile.
            # Materialize only its two COPY inputs in the isolated trial container.
            if (await environment.exec("mkdir -p /opt/task")).return_code:
                raise RuntimeError("Cannot prepare AutomationBench task inputs")
            for name in ("runtime_input.json", "official_record.json"):
                await environment.upload_file(
                    environment.environment_dir / name, "/opt/task/" + name
                )
        result = await environment.exec(
            "python -c 'import automationbench.runner, automationbench_adapter.runtime'"
        )
        if result.return_code:
            raise RuntimeError("AutomationBench worker unavailable")

    async def run(self, instruction, environment, context):
        # The official runtime obtains the original messages from the task image.
        env = {k: os.environ[k] for k in ENV} if "AE_PIER_CREDENTIAL_FILE" in os.environ else ENV
        limit = int(env["AE_ACCEPTANCE_MAX_REQUESTS"])
        output = int(env["AE_ACCEPTANCE_MAX_OUTPUT_TOKENS"])
        config = {
            "model": env["AE_ACCEPTANCE_MODEL"],
            "base_url": env["AE_ACCEPTANCE_API_BASE"],
            "sampling_args": {
                "max_tokens": output,
                "extra_body": {
                    "max_tokens": output,
                    "thinking": {"type": "enabled"},
                    "reasoning_effort": env["AE_ACCEPTANCE_EFFORT"],
                },
            },
        }
        trial_id = str(UUID(self.trial_id))
        target = f"/tmp/ae-{trial_id}"
        command = shlex.join(
            [
                "python",
                "-c",
                WORKER,
                GUARD,
                target,
                "run",
                "--task-dir",
                "/opt/task",
                "--artifacts",
                "/logs/agent",
                "--trial-id",
                trial_id,
                "--config",
                json.dumps(config),
            ]
        )
        try:
            # Only the controller sees the platform's private credential file.
            # The standalone CLI accepts a one-shot pipe instead.
            if credential := os.environ.get("AE_PIER_CREDENTIAL_FILE"):
                key = json.loads(Path(credential).read_bytes())["value"].encode().strip()
            else:
                with os.fdopen(int(os.environ.pop("AE_PIER_KEY_FD")), "rb") as pipe:
                    key = pipe.read(1024).strip()
            if not key or len(key) >= 1024:
                raise ValueError("Missing or invalid one-shot input")
            with tempfile.NamedTemporaryFile(dir="/tmp") as source:
                source.write(key)
                source.flush()
                await environment.upload_file(Path(source.name), target)
            result = await environment.exec(command, env=env)
            if result.return_code:
                raise RuntimeError("Official worker did not complete")
        finally:
            cleanup = asyncio.create_task(
                environment.exec(
                    f"rm -f -- {target} && python -m automationbench_adapter stop --artifacts /logs/agent",
                    timeout_sec=20,
                )
            )
            try:
                stopped = await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
            if stopped.return_code:
                raise RuntimeError("Worker shutdown not confirmed")
        context.n_input_tokens, context.n_output_tokens = usage(
            self.logs_dir, trial_id, config["model"], limit
        )
