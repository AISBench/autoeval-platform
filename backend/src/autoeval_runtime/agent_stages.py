"""Count native agent and verifier terminals without using job completion or scores."""

from datetime import datetime


def _interval(record, key):
    try:
        start, end = (
            datetime.fromisoformat(record[key][field]) for field in ("started_at", "finished_at")
        )
        return bool(
            start.tzinfo
            and end.tzinfo
            and datetime.fromisoformat(record["started_at"])
            <= start
            <= end
            <= datetime.fromisoformat(record["finished_at"])
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _terminal(statuses):
    statuses = set(statuses)
    return next((s for s in ("timeout", "failed", "cancelled") if s in statuses), "succeeded")


def trial_phases(case, folder, result):
    """Keep stage observations only, discarding large result payloads after each read."""
    if not result.get("finished_at") or result.get("step_results"):
        return None
    config = result.get("config") or {}
    if not isinstance(config, dict):
        return None
    name = result.get("trial_name", folder)
    if not folder or name != folder or config.get("trial_name", name) != name:
        return None
    error = result.get("exception_info") or {}
    code = error.get("exception_type") if isinstance(error, dict) else None
    agent = result.get("agent_status")
    if agent == "success":
        agent = "succeeded"
    if agent not in ("succeeded", "failed", "timeout", "cancelled"):
        agent = None
    verifier = result.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, dict) else None
    judge = "succeeded" if isinstance(rewards, dict) and rewards and not error else None
    if code == "VerifierTimeoutError":
        judge = "timeout"
    elif code == "AgentTimeoutError":
        agent = "timeout"
    # Only accept a complete native agent phase with its own result. The
    # interval includes tool time and is never used as model latency.
    if (
        not agent
        and (not error or code == "VerifierTimeoutError")
        and result.get("trial_name")
        and isinstance(result.get("agent_result"), dict)
        and _interval(result, "agent_execution")
    ):
        agent = "succeeded"
    plan = config.get("verifier")
    enabled = isinstance(plan, dict) and plan.get("disable") is False
    if isinstance(plan, dict) and plan.get("disable") is True:
        judge = None
    key = result.get("id") or name
    if not isinstance(key, str):
        return None
    return key, (case, name, agent, judge, enabled)


def agent_stages(records, expected, attempts):
    """Require the configured trial count per frozen tool case."""
    if not expected or type(attempts) is not int or attempts < 1:
        return {}
    trials = {}
    ambiguous = set()
    for record in records:
        if not record:
            continue
        key, row = record
        case = row[0]
        if case not in expected:
            continue
        prior = trials.setdefault(key, row)
        if prior != row:
            ambiguous.update((case, prior[0]))

    groups = {}
    for case, name, agent, judge, enabled in trials.values():
        group = groups.setdefault(case, {})
        if name in group:
            ambiguous.add(case)
        group[name] = (agent, judge, enabled)
    complete = {
        case: list(group.values())
        for case, group in groups.items()
        if len(group) == attempts and case not in ambiguous
    }
    phases = {}
    for index, phase in enumerate(("inference", "judging")):
        events = []
        for case, rows in sorted(complete.items()):
            values = [row[index] for row in rows]
            if all(values):
                events.append({"sample_id": case, "status": _terminal(values)})
        if not events:
            continue
        stage = {"events": events}
        if phase == "inference" or (
            len(complete) == len(expected)
            and all(row[2] for rows in complete.values() for row in rows)
        ):
            stage["planned_ids"] = sorted(expected)
            if len(events) == len(expected):
                stage["status"] = _terminal(e["status"] for e in events)
        phases[phase] = stage
    return phases
