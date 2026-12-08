"""Run in the patched Harbor runner against a local Linux AMD64 test daemon."""

import asyncio
import json
import logging
import subprocess
import tempfile
import uuid
from pathlib import Path

from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig, NetworkPolicy
from harbor.models.trial.paths import TrialPaths


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import sleep
class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        print("POST", self.headers["Host"], flush=True)
        sleep(float(self.headers["X-Delay"]))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")
ThreadingHTTPServer(("", 8080), Model).serve_forever()
"""

CLIENT = """
import http.client, sys, time
host, port, delay = sys.argv[1:]
start = time.monotonic()
conn = http.client.HTTPConnection(host, int(port), timeout=35)
try:
    conn.request("POST", "/v1/chat/completions", b"{}", {"X-Delay": delay})
    r = conn.getresponse()
    assert (r.status, r.read()) == (200, b"ok")
    result = "ok"
except (http.client.RemoteDisconnected, ConnectionResetError):
    result = "closed"
print(result, time.monotonic() - start)
"""


async def request(env, host, delay, expected, port=8080):
    result = await env._run_docker_compose_command(
        ["exec", "-T", "main", "python", "-c", CLIENT, host, str(port), str(delay)]
    )
    status, elapsed = result.stdout.strip().split()
    print(f"{host}:{port} delay={delay}s {status} {float(elapsed):.3f}s", flush=True)
    assert status == expected
    return float(elapsed)


async def scenario(root, client_image, short):
    root.mkdir()
    policy = NetworkPolicy(network_mode="allowlist", allowed_hosts=["mock-model"])
    overlay = root / "fixture.json"
    overlay.write_text(
        json.dumps(
            {
                "networks": {"default": {"internal": True}},
                "services": {
                    "mock-model": {
                        "image": client_image,
                        "pull_policy": "never",
                        "command": ["python", "-u", "-c", SERVER],
                        "networks": {"default": {"aliases": ["blocked-model"]}},
                        "healthcheck": {
                            "test": [
                                "CMD",
                                "python",
                                "-c",
                                "import socket; socket.create_connection(('localhost', 8080), 1).close()",
                            ],
                            "interval": "1s",
                            "timeout": "3s",
                            "retries": 10,
                        },
                    },
                },
            }
        )
    )
    # Keep fixture files outside the task environment uploaded by Harbor.
    env_dir = root / "environment"
    env_dir.mkdir()
    logger = logging.getLogger(root.name)
    logger.setLevel(logging.INFO)
    trial_log = root / "trial.log"
    log_handler = logging.FileHandler(trial_log)
    logger.addHandler(log_handler)
    env = DockerEnvironment(
        environment_dir=env_dir,
        environment_name="egress-verification",
        session_id=f"egress-check-{uuid.uuid4().hex[:12]}",
        trial_paths=TrialPaths(root),
        task_env_config=EnvironmentConfig(docker_image=client_image),
        persistent_env={"EGRESS_CONTROL_READ_TIMEOUT": "2s", "EGRESS_CONTROL_DIAL_TIMEOUT": "1s"}
        if short
        else {},
        network_policy=policy,
        extra_docker_compose=[overlay],
        logger=logger,
    )
    try:
        await env.start(force_build=False)
        if short:
            assert 1.5 <= await request(env, "mock-model", 6, "closed") < 5
            server = await env._run_docker_compose_command(["ps", "-q", "mock-model"])
            # Drop incoming test SYNs on an otherwise unused port of the mock only.
            docker(
                "run",
                "--rm",
                "--network",
                f"container:{server.stdout.strip()}",
                "--cap-add",
                "NET_ADMIN",
                "--entrypoint",
                "sh",
                "autoeval/harbor-egress:timeouts-v1-amd64",
                "-c",
                "command -v nft >/dev/null && nft add table inet verify && "
                "nft 'add chain inet verify input { type filter hook input priority 0; }' && "
                "nft add rule inet verify input tcp dport 8081 drop",
            )
            assert 0.8 <= await request(env, "mock-model", 0, "closed", port=8081) < 5
        else:
            for delay in (1, 18):
                assert await request(env, "mock-model", delay, "ok") >= delay
            records = await env._run_docker_compose_command(
                ["logs", "--no-log-prefix", env._EGRESS_CONTROL_SERVICE_NAME]
            )
            completed = [
                json.loads(line) for line in records.stdout.splitlines() if line.startswith("{")
            ]
            slow = next(r for r in completed if r.get("duration", 0) >= 18_000_000_000)
            assert slow["inputBytes"] > 0 and slow["outputBytes"] > 0
            print(f"18s response inputBytes={slow['inputBytes']} outputBytes={slow['outputBytes']}")
            await request(env, "blocked-model", 0, "closed")
            await env._apply_network_policy(NetworkPolicy(network_mode="no-network"))
            await request(env, "mock-model", 0, "closed")
        logs = await env._run_docker_compose_command(["logs", "--no-log-prefix", "mock-model"])
        assert logs.stdout.splitlines().count("POST mock-model:8080") == (1 if short else 2)
        assert "POST blocked-model" not in logs.stdout
    finally:
        await env.stop(delete=True)
        logger.removeHandler(log_handler)
        log_handler.close()
    if short:
        log = trial_log.read_text()
        for phase, value in (("response_headers", "2s"), ("dial", "1s")):
            line = next(
                line for line in log.splitlines() if f"egress timeout phase={phase} " in line
            )
            print(line)
            assert f"configured={value} elapsed_ms=" in line and "outputBytes=0" in line


async def main():
    client = docker("image", "inspect", "--format", "{{.Id}}", "python:3.12-slim")
    with tempfile.TemporaryDirectory() as tmp:
        await scenario(Path(tmp) / "default", client, short=False)
        await scenario(Path(tmp) / "overrides", client, short=True)


if __name__ == "__main__":
    asyncio.run(main())
