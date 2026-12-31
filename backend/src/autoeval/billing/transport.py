"""Server-only routing to the private budget proxy; never part of public snapshots."""

import copy
import ipaddress
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit


def authorized_scope(config, snapshot):
    expected = config.get("expected_scope")
    per_copy = "expected_repeat_counts" in config
    if not expected:
        return not per_copy
    concurrency = config.get("expected_concurrency", 24)
    subset = config.get("expected_subset_scope", "full")
    tasks = snapshot.get("inputs", {}).get("tasks", [])
    if not isinstance(expected, dict) or any(type(n) is not int or n < 1 for n in expected.values()):
        return False
    scope = Counter()
    for task in tasks:
        scope[task["dataset"]] += len(task.get("samples", []))
    if per_copy:
        # Never multiply a legacy grant without explicit authorization for each copy.
        counts = config["expected_repeat_counts"]
        if not isinstance(counts, dict) or counts.keys() != expected.keys():
            return False
        if any(type(n) is not int or not 1 <= n <= 10 for n in counts.values()):
            return False
        if dict(Counter(t["dataset"] for t in tasks)) != counts:
            return False
        if any(len(t.get("samples", [])) != expected[t["dataset"]] for t in tasks):
            return False
        expected = {key: size * counts[key] for key, size in expected.items()}
    return (
        type(concurrency) is int
        and concurrency >= 1
        and subset in {"lite", "full"}
        and dict(scope) == expected
        and all(
            task.get("concurrency") == concurrency and task.get("subset_scope") == subset
            for task in tasks
        )
        and snapshot.get("execution_origin") == "real"
    )


def execution_route(settings, run_id, target_id, dataset, section="evaluation", *, ignore_budget=False):
    if ignore_budget:
        return None
    path = getattr(settings, "billing_execution_config", None)
    if not path:
        return None
    config = json.loads(Path(path).read_text())
    grant = next(
        (
            g
            for g in config["grants"]
            if g["target_id"] == str(target_id)
            and g["dataset"] == dataset
            and g["section"] == section
        ),
        None,
    )
    if grant is None:
        raise ValueError("Budget grant missing; direct model fallback forbidden")
    base = config["private_base_url"].rstrip("/")
    parsed = urlsplit(base)
    if (
        parsed.scheme != "http"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path
    ):
        raise ValueError("Invalid private gateway address")
    if not ipaddress.ip_address(parsed.hostname).is_private:
        raise ValueError("Budget gateway must use a private IP")
    return {"base_url": base + "/runs/" + str(run_id) + "/v1", "api_key": grant["execution_token"]}


def requires_direct_https(dataset, compilation):
    # The controlled AutomationBench Pier client rejects the private HTTP metering route.
    return dataset == "AutomationBench" and compilation["config"]["subcommand"] == "pier_agent"


def route_compilation(compilation, route):
    result = copy.deepcopy(compilation)
    params = result["config"]["params"]
    field = "url" if result["config"]["subcommand"] in {"llm_accuracy", "llm_perf", "agentx"} else "api_base"
    if field == "api_base":
        upstream = urlsplit(params.get("api_base") or "").hostname
        gateway = urlsplit(route["base_url"]).hostname
        hosts = [host for host in params.get("extra_allowed_hosts", []) if host.lower() != upstream]
        if gateway and gateway not in {host.lower() for host in hosts}:
            hosts.append(gateway)
        params["extra_allowed_hosts"] = hosts
    params[field] = route["base_url"].removesuffix("/v1") if result["config"]["subcommand"] == "llm_accuracy" else route["base_url"]
    if any(key in params for key in ("host_ip", "host_port", "model_overrides")):
        raise ValueError("Alternate model routing must be removed for budgeted execution")
    return result


def budget_ignored(snapshot):
    return ((snapshot.get('model_budget') or {}).get('mode') == 'ignored'
            and (snapshot.get('inputs') or {}).get('ignore_budget') is True)
