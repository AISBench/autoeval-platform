"""Shared numeric rules for executor and report observations."""

from datetime import datetime
from math import isfinite


def number(value, integer=True):
    if type(value) is int and 0 <= value < 2**63:
        return value
    if not integer and type(value) is float and isfinite(value) and value >= 0:
        return value
    return None


def complete(values):
    values = list(values)
    return sum(values) if values and None not in values else None


def harbor_result(case, dataset):
    """Match the embedded trial, sample and completion identity before reading counters."""
    import json

    artifact = case.get("harbor_artifact") or {}
    if not isinstance(artifact, dict):
        return None
    files = artifact.get("files") or {}
    if not isinstance(files, dict) or not files.get("result.json"):
        return None
    try:
        native = json.loads(files["result.json"])
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(native, dict):
        return None
    trial = case.get("trial_name") or case.get("trial_dir")
    sample = case["case_id"]
    prefix = {"DeepSWE": "datacurve/", "AutomationBench": "automationbench/"}.get(dataset, "")
    if (
        not trial
        or native.get("trial_name") != trial
        or artifact.get("trial_name", trial) != trial
        or native.get("task_name") not in {sample, prefix + sample}
        or native.get("finished_at") != case.get("finished_at")
    ):
        return None
    return native


def verifier_seconds(raw, dataset, native=None):
    """Recover a separate verifier interval even when the trial already has token evidence."""
    try:
        artifact = raw.get("harbor_artifact") or {}
        if native is None:
            native = harbor_result(raw, dataset)
            if native is None:
                return None
        name = raw.get("trial_name") or raw.get("trial_dir")
        sample = raw["case_id"]
        prefix = {"DeepSWE": "datacurve/", "AutomationBench": "automationbench/"}.get(dataset, "")
        if not (
            name
            and name == artifact.get("trial_name", name) == native["trial_name"]
            and native["task_name"] in (sample, prefix + sample)
            and native["finished_at"] == raw["finished_at"]
            and not native.get("step_results")
        ):
            return None
        timing = native["verifier"]
        start = datetime.fromisoformat(timing["started_at"])
        end = datetime.fromisoformat(timing["finished_at"])
        if (
            start.tzinfo
            and end.tzinfo
            and datetime.fromisoformat(native["started_at"])
            <= start
            <= end
            <= datetime.fromisoformat(native["finished_at"])
        ):
            return (end - start).total_seconds()
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        pass
    return None


def harbor_counts(case, dataset):
    """Only the legacy exporter represented absent values as zero."""
    result = dict(case)
    for key in ("input_tokens", "output_tokens"):
        if result.get(key) == 0:
            result[key] = None
    native = harbor_result(case, dataset)
    if not native:
        return result
    steps = native.get("step_results") or []
    if not isinstance(steps, list) or not all(isinstance(v, dict) for v in steps):
        return dict(result, input_tokens=None, output_tokens=None)
    contexts = [
        v["agent_result"] for v in [native, *steps] if isinstance(v.get("agent_result"), dict)
    ]
    for key in ("input_tokens", "output_tokens"):
        count = complete(number(c.get("n_" + key)) for c in contexts)
        if contexts and count is None:
            result[key] = None
        elif count is not None:
            result[key] = count if result.get(key) in (None, count) else None
    return result
