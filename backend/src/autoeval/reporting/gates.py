"""Required scoring evidence is independent of official accuracy and review."""

from collections import Counter


def scoring_gate(task, cases):
    if task.get("required_for_gate") is not True:
        return "not_applicable"

    observed = Counter()
    for case in cases:
        raw = case["raw"]
        process = raw.get("process") or {}
        if (
            raw.get("exception_type") in ("VerifierTimeoutError", "VerifierError", "JudgeError")
            or (isinstance(process, dict) and process.get("timeout_stage") == "judging")
            or case.get("score") is None
        ):
            return "PENDING"
        observed[case["sample_id"]] += 1
    if any(observed[s["sample_id"]] != task.get("attempts", 1) for s in task["samples"]):
        return "PENDING"
    # Evidence sufficiency alone never constitutes an automated release decision.
    return "not_applicable"


def report_gate(summary, frozen):
    tasks = (frozen.get("inputs") or {}).get("tasks") or []
    results = summary.get("dataset_results") or []
    if len(tasks) == 1 and tasks[0].get("required_for_gate") and not results:
        return summary.get("gate_status", "PENDING")
    for task in tasks:
        if task.get("required_for_gate") is not True:
            continue
        matching = [
            r["summary"]
            for r in results
            if r.get("dataset_key") == task["dataset"]
            and r.get("repeat_index", 1) == task.get("repeat_index", 1)
        ]
        if len(matching) != 1 or matching[0].get("gate_status") != "not_applicable":
            return "PENDING"
    return summary.get("gate_status", "not_applicable")
