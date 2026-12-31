"""Run platform preflight and archived native selection checks in a disconnected candidate."""

import argparse
import json
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[3] / "backend"


def payload():
    runtime = BACKEND / "src/autoeval_runtime"
    sources = {
        name: (runtime / name).read_text(encoding="utf8")
        for name in ("performance_adapter.py", "planning_runtime.py")
    }
    fixture = json.loads((BACKEND / "tests/fixtures/process_metrics/qwen_cpu.json").read_bytes())
    selection = fixture["llm"]["output"]["best_of_n"]
    policy = json.loads((HERE / "policy.json").read_bytes())
    if fixture["policy"] != policy["best_of_n"]:
        raise ValueError("Fixture selector does not match policy")
    return (
        f"sources = {sources!r}\nnative = {selection!r}\nexpected = {policy!r}\n"
        + r"""
import json, runpy, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, "/opt/beam")
runpy.run_path("/opt/beam/check.py", run_name="__main__")
if expected != json.loads(Path("/opt/beam/policy.json").read_bytes()):
    raise ValueError("Candidate policy mismatch")
with tempfile.TemporaryDirectory() as folder:
    for name, text in sources.items():
        (Path(folder) / name).write_text(text, encoding="utf8")
    sys.path.insert(0, folder)
    import planning_runtime as runtime
    tool = {
        "revision": "525ed1779f50a8ac068b8638771f633a151e769f",
        "scorer_reference": "ais_bench/benchmark/datasets/gpqa.py",
        "scorer_sha256": "c3321392c91b7faa3f03988f120f2d9e46a0953efedab70fcbbaafb4a318abd4",
    }
    config = {"subcommand": "llm_accuracy", "params": {
        "ais_bench_root": "/benchmark", "best_of_n": expected["best_of_n"],
    }}
    spec = {"compilation": {"config": config, "adaptor_revision": runtime.PROCESS_ADAPTOR},
            "tool": tool}
    version, errors, warnings = runtime.tool_available(spec)
    if errors or warnings or version != tool["revision"]:
        raise RuntimeError((version, errors, warnings))
    cli = runtime.adaptor_command()
    help_text = subprocess.check_output([*cli, "--help"], timeout=30)
    if b"--local" not in help_text or runtime.adaptor_options(cli) != ["--local"]:
        raise RuntimeError("Missing process adaptor CLI")
from autoeval_adaptor.tools.ais_bench.process import selection
groups = selection({"best_of_n": native})["best_of_n"]["samples"]
if len(groups) != 2 or groups != native["samples"]:
    raise ValueError("Incomplete native groups")
correct = sum(row["candidates"][row["selected"]] for row in groups.values())
if correct != 1:
    raise ValueError("Unexpected selection verdict")
native["samples"]["1"]["selected"] = "1"
if set(selection({"best_of_n": native})["best_of_n"]["samples"]) != {"0"}:
    raise ValueError("Accepted a tampered selection")
print(json.dumps({"aisbench": version, "verified": len(groups), "correct": correct,
                  "tamper_rejected": True, "source": "qwen_cpu_replay"}))
"""
    ).encode()


def command(image):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("Use the full local image ID")
    return [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs",
        "/tmp:rw,nosuid,size=512m",
        "--cpus=2",
        "--memory=4g",
        "-e",
        "HF_HOME=/tmp/hf",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "--entrypoint",
        "python3",
        "-i",
        image,
        "-",
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    subprocess.run(command(parser.parse_args().image), input=payload(), check=True)
