"""Immutable, count-only projections of a report's selected and consumed trials."""

from collections import defaultdict
from math import ceil, floor, isfinite, log10

from autoeval.reporting.result_identity import deepswe_apply_failed

DIMENSIONS = ("total", "input", "output", "reasoning", "think", "content", "other")


def number(value, integer=True):
    if type(value) is int and 0 <= value < 2**63:
        return value
    if not integer and type(value) is float and isfinite(value) and value >= 0:
        return value
    return None


def complete(values):
    values = list(values)
    return sum(values) if values and None not in values else None


def observe(values, expected, unit, source="native", operation="mean"):
    known = [v for v in values if v is not None]
    n = len(known)
    numerator = sum(known) if n else None
    value = None
    if n:
        value = {"min": min(known), "max": max(known), "mean": numerator / n}[operation]
        if unit == "%":
            value *= 100
    return {
        "value": value,
        "unit": unit,
        "numerator": numerator,
        "denominator": n,
        "observed": n,
        "expected": expected,
        "source": source,
        "missing_reason": None if n else "not_collected",
    }


def distribution(values, expected, gpqa):
    known = sorted(v for v in values if v is not None)
    metric = observe(known, expected, "Token")
    if not known:
        return dict(metric, bins=[])
    scale = 10 ** max(0, floor(log10(max(1, known[-1] / 8))))
    width = next(i * scale for i in (1, 2, 5, 10) if i * scale >= known[-1] / 8)
    if gpqa and known[-1] < 400000:
        width = 20000
    counts = [0] * (known[-1] // width + 1)
    for value in known:
        counts[value // width] += 1
    bins = [
        {
            "lower": i * width,
            "upper": (i + 1) * width if i + 1 < len(counts) else None,
            "count": count,
        }
        for i, count in enumerate(counts)
    ]
    return dict(
        metric, bins=bins, **{f"p{p}": known[ceil(p * len(known) / 100) - 1] for p in (50, 90, 95)}
    )


def trial(raw, dataset):
    proc = raw.get("process")
    proc = proc if isinstance(proc, dict) else {}
    status = raw.get("status")
    if dataset == "DeepSWE" and deepswe_apply_failed(raw):
        status = "failed"
    exception = raw.get("exception_type")
    timeout = proc.get("timeout")
    if type(timeout) is not bool:
        timeout = (
            True
            if exception
            in (
                "VerifierTimeoutError",
                "AgentTimeoutError",
                "TimeoutError",
                "InferenceTimeoutError",
                "TimeoutExpired",
            )
            else False
            if status == "success"
            or exception in ("VerifierError", "AgentError", "ValueError", "RuntimeError")
            else None
        )
    rounds = {}
    entries = proc.get("iterations")
    valid_entries = isinstance(entries, list)
    for item in entries if isinstance(entries, list) else []:
        if not isinstance(item, dict) or type(item.get("id")) not in (int, str):
            valid_entries = False
            continue
        key = str(item["id"])
        observation = {k: number(item.get(k + "_tokens")) for k in DIMENSIONS[1:]}
        if item.get("content_source") == "estimated":
            observation["content_estimated"] = observation["content"]
            observation["content"] = None
        if rounds.setdefault(key, observation) != observation:
            valid_entries = False
    rows = list(rounds.values())
    full = proc.get("iterations_complete") is True and bool(rows) and valid_entries
    usage = {}
    for key in DIMENSIONS:
        usage[key] = number(
            raw.get(key + "_tokens") if key in ("input", "output") else proc.get(key + "_tokens")
        )
        if usage[key] is None and full and key != "total":
            usage[key] = complete(r[key] for r in rows)
    if usage["reasoning"] is not None and proc.get("reasoning_is_thinking") is True:
        usage["think"] = usage["reasoning"]
    if usage["total"] is None:
        usage["total"] = complete([usage["input"], usage["output"]])
    generations = proc.get("generations")
    events = {}
    consistent = isinstance(generations, list)
    for event in generations if isinstance(generations, list) else []:
        if isinstance(event, dict) and type(event.get("id")) in (int, str):
            reason = event.get("finish_reason")
            truncated = (
                True
                if reason in ("length", "max_tokens", "max_output_tokens")
                else False
                if reason in ("stop", "tool_calls", "end_turn", "eos", "function_call")
                else None
            )
            key = str(event["id"])
            if events.setdefault(key, truncated) != truncated:
                consistent = False
                events[key] = True if True in (events[key], truncated) else None
        else:
            consistent = False
    finished = (
        consistent
        and bool(events)
        and proc.get("generations_complete") is True
        and None not in events.values()
    )
    return dict(
        attempt=raw["attempt"],
        status=status,
        timeout=timeout,
        timeout_stage="judging"
        if exception == "VerifierTimeoutError"
        else "inference"
        if exception == "InferenceTimeoutError"
        else proc.get("timeout_stage")
        if proc.get("timeout_stage") in ("judging", "inference")
        else None,
        usage=usage,
        rounds=rows,
        iterations=len(rows) if full else None,
        first_prompt=rows[0]["input"] if full else None,
        inference=number(proc.get("inference_seconds"), False),
        judging=number(proc.get("judging_seconds"), False),
        truncated=sum(v is True for v in events.values()),
        generated=len(events) if finished else None,
        source="estimated" if proc.get("source") == "estimated" else "native",
        **{
            key: proc[key][:100]
            for key in ("rule_version", "tokenizer_version")
            if isinstance(proc.get(key), str)
        },
    )


def project(task, summary, body, history=()):
    if "cases" not in body or not task.get("samples"):
        return {}
    dataset = task["dataset"]
    agent = body.get("subcommand") == "harbor_agent"
    required = task.get("attempts", 1) if agent else 1
    selected = defaultdict(dict)
    consumed = defaultdict(dict)
    for raw in history:
        consumed[raw["case_id"]][raw["attempt"]] = raw.get("archived_trial") or trial(raw, dataset)
    for raw in body["cases"]:
        sample = raw["case_id"]
        t = trial(raw, dataset)
        selected[sample][raw["attempt"]] = t
        consumed[sample][raw["attempt"]] = t
    rows = []
    for item in task["samples"]:
        sample = item["sample_id"]
        group = selected[sample]
        if not agent and group:
            group = {max(group): group[max(group)]}
        trials = list(group.values())
        valid = len(trials) == required
        failed = any(t["status"] == "failed" for t in trials)
        success = valid and all(t["status"] == "success" for t in trials)
        timeout = any(t["timeout"] is True for t in trials)
        generated = complete(t["generated"] for t in trials) if valid else None
        truncated = sum(t["truncated"] for t in trials)
        row = {
            "sample_id": sample,
            "failed": True if failed else False if success else None,
            "timeout": True
            if timeout
            else False
            if valid and (success or failed) and all(t["timeout"] is False for t in trials)
            else None,
            "truncated": True if truncated else False if generated else None,
            "truncation": truncated / generated if generated else None,
            "iterations": complete(t["iterations"] for t in trials) if valid else None,
        }
        for scope, attempts in (
            ("selected", trials),
            ("cumulative", [consumed[sample][i] for i in sorted(consumed[sample])]),
        ):
            counts = {
                k: complete(t["usage"][k] for t in attempts)
                if valid or (scope == "cumulative" and not trials and attempts)
                else None
                for k in DIMENSIONS
            }
            sources = {t["source"] for t in attempts}
            source = next(iter(sources)) if len(sources) == 1 else "mixed"
            if source == "mixed":
                counts.update(think=None, content=None, other=None)
            row[scope] = dict(**counts, source=source, attempts=attempts)
        rows.append(row)
    n = len(rows)
    metrics = {}
    for key, field in (
        ("case_failure_rate", "failed"),
        ("case_timeout_rate", "timeout"),
        ("truncated_case_rate", "truncated"),
        ("mean_case_truncation_rate", "truncation"),
    ):
        metrics[key] = observe([r[field] for r in rows], n, "%")
    trials = [t for row in rows for t in row["selected"]["attempts"]]
    metrics["attempt_error_rate"] = observe(
        [t["status"] == "failed" for t in trials if t["status"] in ("success", "failed")],
        n * required,
        "%",
    )
    for field in ("inference", "judging"):
        metrics[f"mean_{field}_seconds"] = observe([t[field] for t in trials], n * required, "s")
    if agent:
        for op in ("mean", "min", "max"):
            metrics[op + "_iterations_per_case"] = observe(
                [r["iterations"] for r in rows], n, "轮", operation=op
            )
    accuracy = summary.get("accuracy")
    metrics["accuracy"] = dict(
        observe([], n, "%", "report"),
        value=accuracy,
        observed=summary.get("scored_cases", summary.get("successful_samples", 0)),
        denominator=n,
        missing_reason="unverified" if accuracy is None else None,
    )
    native = number(body.get("total_score"), False)
    if (
        accuracy is not None
        and native is not None
        and summary.get("score_source") == "ais_bench_results_json"
        and abs(native - accuracy / 100) <= 0.000051
    ):
        metrics["mean_score"] = dict(metrics["accuracy"], value=native, unit="分", source="native")
    else:
        scores = [case.get("score") for case in body["cases"]]
        verified_equal = (
            summary.get("validity") == "complete"
            and len(scores) == n * required
            and all(type(v) in (int, float) and 0 <= v <= 1 for v in scores)
        )
        metrics["mean_score"] = observe(scores if verified_equal else [], n * required, "分")
    best = body.get("best_of_n")
    params = task.get("compilation", {}).get("config", {}).get("params", {})
    policy = params.get("best_of_n")
    if not agent and isinstance(policy, dict):
        metrics["best_of_n_accuracy"] = observe([], n, "%")
    if (
        not agent
        and isinstance(best, dict)
        and number(best.get("n"))
        and isinstance(policy, dict)
        and type(policy.get("n")) is int
        and policy["n"] == best["n"]
        and isinstance(best.get("selector_version"), str)
        and best["selector_version"]
        and policy.get("selector_version") == best["selector_version"]
    ):
        answers = best.get("samples")
        scores = []
        for row in rows:
            answer = answers.get(row["sample_id"]) if isinstance(answers, dict) else None
            if not isinstance(answer, dict):
                continue
            candidates = answer.get("candidates")
            if (
                isinstance(candidates, dict)
                and len(candidates) == best["n"]
                and all(type(value) is bool for value in candidates.values())
                and isinstance(answer.get("selected"), str)
            ):
                score = candidates.get(answer["selected"])
                if type(score) is bool:
                    scores.append(score)
        metrics["best_of_n_accuracy"] = observe(scores if len(scores) == n else [], n, "%")
    result = {"version": 1, "agent": agent, "metrics": metrics}
    for scope in ("selected", "cumulative"):
        attempts = [t for r in rows for t in r[scope]["attempts"]]
        rounds = [it for t in attempts for it in t["rounds"]]
        tokens = {}
        expected = sum(max(required, len(r[scope]["attempts"])) for r in rows)
        for key in ("input", "output", "think"):
            tokens[f"mean_{key}_tokens_per_attempt"] = observe(
                [t["usage"][key] for t in attempts if key != "think" or t["source"] == "native"],
                expected,
                "Token",
            )
        if agent:
            for key in ("output", "reasoning", "content"):
                tokens[f"mean_{key}_tokens_per_iteration"] = observe(
                    [it[key] for it in rounds], len(rounds), "Token"
                )
            if any("content_estimated" in it for it in rounds):
                tokens["mean_content_tokens_per_iteration_estimated"] = observe(
                    [it.get("content_estimated") for it in rounds],
                    len(rounds),
                    "Token",
                    "estimated",
                )
            first = []
            for row in rows:
                group = row[scope]["attempts"]
                total = complete(t["first_prompt"] for t in group)
                first.append(
                    total / len(group) if total is not None and len(group) >= required else None
                )
            tokens["mean_first_prompt_tokens_per_case"] = observe(first, n, "Token")
        distributions = {}
        for key in DIMENSIONS:
            split = key in ("think", "content", "other")
            for source in ("native", "estimated") if split else ("native",):
                name = key if source == "native" else key + "_estimated"
                values = [
                    row[scope][key] for row in rows if not split or row[scope]["source"] == source
                ]
                if split and not any(v is not None for v in values):
                    continue
                distributions[name] = dict(
                    distribution(values, n, key == "total" and dataset.lower().startswith("gpqa")),
                    source=source,
                )
        if any(t["source"] == "estimated" for t in attempts):
            tokens["mean_think_tokens_per_attempt_estimated"] = observe(
                [t["usage"]["think"] for t in attempts if t["source"] == "estimated"],
                expected,
                "Token",
                "estimated",
            )
        for key in ("input", "output", "total", "reasoning"):
            tokens[f"mean_{key}_tokens_per_case"] = {
                k: v for k, v in distributions[key].items() if k != "bins"
            }
        result[scope] = {"metrics": tokens, "case_token_distribution": distributions}
    return {"process_metrics": result, "process_cases": rows}
