"""Extract numeric timeout diagnostics before Harbor removes the sidecar."""

import json
import re


def timeout_summaries(output):
    phases = {}
    finished = {}
    for line in output.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        sid = record.get("sid")
        if not isinstance(sid, str):
            continue
        message = str(record.get("msg", "")).lower()
        if "timeout" in message or "deadline exceeded" in message:
            if "read response:" in message:
                phases[sid] = "response_headers"
            elif "dial tcp" in message:
                phases[sid] = "dial"
        if all(type(record.get(k)) is int for k in ("duration", "inputBytes", "outputBytes")):
            finished[sid] = record

    for sid, phase in phases.items():
        record = finished.get(sid)
        if record:
            yield (
                phase,
                (
                    f"elapsed_ms={record['duration'] / 1e6:.1f} "
                    f"inputBytes={record['inputBytes']} outputBytes={record['outputBytes']}"
                ),
            )


async def collect_timeouts(environment):
    try:
        result = await environment._run_docker_compose_command(
            [
                "logs",
                "--no-color",
                "--no-log-prefix",
                "--tail",
                "4096",
                environment._EGRESS_CONTROL_SERVICE_NAME,
            ],
            check=False,
            timeout_sec=10,
        )
        if result.return_code != 0:
            return
        output = result.stdout or ""
        failures = list(timeout_summaries(output))
        if not failures:
            return
        limits = re.findall(
            r"^egress readTimeout=(\d{1,4}s) dialTimeout=(\d{1,3}s)$", output, re.MULTILINE
        )
        if limits:
            read, dial = limits[-1]
        else:
            # A busy trial may have rotated its startup line out of the log tail.
            values = await environment._run_docker_compose_command(
                [
                    "exec",
                    "-T",
                    environment._EGRESS_CONTROL_SERVICE_NAME,
                    "printenv",
                    "EGRESS_CONTROL_READ_TIMEOUT",
                    "EGRESS_CONTROL_DIAL_TIMEOUT",
                ],
                timeout_sec=5,
            )
            read, dial = values.stdout.splitlines()
        for phase, summary in failures:
            limit = read if phase == "response_headers" else dial
            if re.fullmatch(r"[1-9][0-9]{0,3}s", limit):
                environment.logger.warning(
                    "egress timeout phase=%s configured=%s %s", phase, limit, summary
                )
    except Exception as exc:  # noqa: BLE001 -- diagnostics must never prevent teardown
        # Keep the original task outcome and continue container cleanup.
        environment.logger.warning("Egress diagnostic collection failed (%s)", type(exc).__name__)
