#!/usr/bin/env python3
"""Pier 场景镜像自检：固定版本、DeepSeek patch 与离线 mini-swe 环境可用性。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PIER_PYTHON = "/opt/venvs/pier/bin/python"
MINI_VENV = Path(os.environ.get("MINI_VENV", "/opt/venvs/mini-swe-agent"))
PIER_VERSION = "0.3.1"
MINI_SWE_VERSION = "2.4.6"


def _run(python: str, code: str) -> str:
    result = subprocess.run(
        [python, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "MSWEA_SILENT_STARTUP": "1"},
    )
    return result.stdout.strip()


def main() -> int:
    pier_version = _run(
        PIER_PYTHON,
        "import importlib.metadata as m; print(m.version('datacurve-pier'))",
    )
    assert pier_version == PIER_VERSION, pier_version
    _run(PIER_PYTHON, "from pier.environments.docker.parallelism import parallelism_env")
    _run(PIER_PYTHON, "from pier.agents.installed.dsh_minimal import DshMinimal")

    mini_python = str(MINI_VENV / "bin/python")
    mini_version = _run(
        mini_python,
        "import importlib.metadata as m, minisweagent; print(m.version('mini-swe-agent'))",
    )
    assert mini_version == MINI_SWE_VERSION, mini_version
    mini_runtime = _run(mini_python, "import sys; print(sys.version.split()[0])")

    paths = [
        MINI_VENV,
        MINI_VENV / "bin",
        MINI_VENV / "bin/python",
        MINI_VENV / "pyvenv.cfg",
    ]
    if Path("/usr/bin/python3.11").exists():
        paths += [Path("/usr/bin/python3.11"), Path("/usr/lib/python3.11")]
    unreadable = [
        str(path)
        for path in paths
        if not (os.stat(path).st_mode & 0o004)
        or (path.is_dir() and not (os.stat(path).st_mode & 0o001))
    ]
    assert not unreadable, f"non-world-readable: {', '.join(unreadable)}"

    print(
        json.dumps(
            {
                "pier": pier_version,
                "mini_swe_agent": mini_version,
                "mini_python": mini_runtime,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
