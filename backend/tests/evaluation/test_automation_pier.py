"""Offline checks of the acceptance-only bridge. No Pier install or API access."""

import hashlib
import json
import os
import runpy
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setitem(sys.modules, "pier.agents.base", SimpleNamespace(BaseAgent=object))
    script = (
        Path(__file__).resolve().parents[3] / "deploy/langfuse/acceptance/pier/automation_pier.py"
    )
    return runpy.run_path(str(script))


def seal(folder, trial):
    events = [
        {
            "kind": "model_response",
            "response": {
                "id": "one",
                "usage": {"prompt_tokens": 0, "completion_tokens": 12},
            },
        },
        {"kind": "frozen"},
    ]
    raw = b"".join(
        json.dumps(dict(event, sequence=i, trial_id=trial)).encode() + b"\n"
        for i, event in enumerate(events, 1)
    )
    (folder / "events.jsonl").write_bytes(raw)
    (folder / "completion.json").write_text(
        json.dumps(
            {
                "trial_id": trial,
                "last_event_sequence": 2,
                "model": "deepseek-flash",
                "termination": "completed",
                "files": {"events.jsonl": hashlib.sha256(raw).hexdigest()},
            }
        )
    )


def test_accepted_usage_requires_sealed_identity(bridge, tmp_path):
    trial = str(uuid4())
    seal(tmp_path, trial)
    assert bridge["usage"](tmp_path, trial) == (0, 12)
    with pytest.raises(ValueError):
        bridge["usage"](tmp_path, str(uuid4()))
    (tmp_path / "events.jsonl").write_bytes(b"")
    with pytest.raises(ValueError):
        bridge["usage"](tmp_path, trial)


@pytest.mark.parametrize("failure", [False, True])
async def test_pier_worker_one_shot(bridge, tmp_path, monkeypatch, failure):
    agent = bridge["AutomationBenchOfficialAgent"]()
    trial = uuid4()
    agent.logs_dir = tmp_path
    context = SimpleNamespace()
    seal(tmp_path, str(trial))
    reader, writer = os.pipe()
    with os.fdopen(writer, "wb") as stream:
        stream.write(b"offline-placeholder")
    monkeypatch.setenv("AE_PIER_KEY_FD", str(reader))
    # Windows runners have no /tmp. The real worker uses the private Linux /tmp.
    temp = bridge["tempfile"]
    create = temp.NamedTemporaryFile
    monkeypatch.setattr(temp, "NamedTemporaryFile", lambda **kw: create(dir=tmp_path))
    env = SimpleNamespace(
        upload_file=AsyncMock(),
        exec=AsyncMock(
            side_effect=[SimpleNamespace(return_code=int(failure)), SimpleNamespace(return_code=0)]
        ),
    )

    class Trial:
        _agent = agent
        result = SimpleNamespace(id=trial)

        async def _execute_agent(self):
            await self._agent.run("unused", env, context)

    bridge["bind_trial"](Trial)
    if failure:
        with pytest.raises(RuntimeError, match="did not complete"):
            await Trial()._execute_agent()
    else:
        await Trial()._execute_agent()
        assert (context.n_input_tokens, context.n_output_tokens) == (0, 12)
    assert "AE_PIER_KEY_FD" not in os.environ
    assert "offline-placeholder" not in str(env.exec.await_args_list)
    start, stop = env.exec.await_args_list
    args = shlex.split(start.args[0])
    assert args[args.index("--trial-id") + 1] == str(trial)
    assert "automationbench_adapter stop" in stop.args[0]
    assert start.kwargs["env"]["AE_ACCEPTANCE_MAX_REQUESTS"] == "32"
    config = json.loads(args[-1])
    assert config["base_url"] == "https://api.deepseek.com"
    assert config["sampling_args"]["extra_body"]["max_tokens"] == 8192
    assert not env.upload_file.await_args.args[0].exists()
