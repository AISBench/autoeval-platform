"""Immutable, count-only projections of a report's selected and consumed trials."""

import json
import re
from collections import defaultdict
from datetime import datetime
from math import ceil, floor, log10

from autoeval.reporting.result_identity import deepswe_apply_failed
from autoeval_runtime.mini_events import REASONS
from autoeval_runtime.process_counts import complete, number

DIMENSIONS = ("total", "input", "output", "reasoning", "think", "content", "other")
SPLITS = ("think", "content", "other")


def split_source(entry, key):
    """V1 archives used a single source. New records can mix native and estimated channels."""
    return entry.get("sources", {}).get(key, entry["source"])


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


def verifier_seconds(raw, dataset):
    """Recover a separate verifier interval even when the trial already has token evidence."""
    try:
        artifact = raw["harbor_artifact"]
        native = json.loads(artifact["files"]["result.json"])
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


PARTS = {"think": "think_verified", "content": "content_estimated", "other": "other_estimated"}


def split_error(row):
    """Accept native and estimated partitions under the same accounting rules."""
    if row.get("split_reason"):
        return row["split_reason"]
    parts = []
    for key, alternate in PARTS.items():
        counters = {number(row.get(k)) for k in (key, alternate)} - {None}
        if len(counters) > 1:
            return "mismatch"
        if counters:
            parts.append(counters.pop())
    output = number(row.get("output"))
    if output is not None and (sum(parts) > output or (len(parts) == 3 and sum(parts) != output)):
        return "mismatch"
    if len(parts) < 3 or output is None:
        return "missing_channel"
    return None


def invalidate_split(row, reason):
    for key, alternate in PARTS.items():
        row[key] = None
        row.pop(alternate, None)
    row["split_reason"] = reason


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
    conflicts = set()
    entries = proc.get("iterations")
    valid_entries = isinstance(entries, list)
    for item in entries if isinstance(entries, list) else []:
        if (
            not isinstance(item, dict)
            or type(item.get("id")) not in (int, str)
            or not str(item["id"]).strip()
        ):
            valid_entries = False
            continue
        key = str(item["id"])
        observation = {k: number(item.get(k + "_tokens")) for k in DIMENSIONS[1:]}
        if item.get("content_source") == "estimated":
            observation["content_estimated"] = observation["content"]
            observation["content"] = None
        if "finish_reason" in item:
            reason = item.get("finish_reason")
            observation["finish_reason"] = reason if reason in REASONS else None
        if number(item.get("inference_seconds"), False) is not None:
            observation["inference_seconds"] = item["inference_seconds"]
        for field in ("think_verified", "other_estimated"):
            if number(item.get(field)) is not None:
                observation[field] = item[field]
        if item.get("split_reason") in (
            "redacted",
            "token_mismatch",
            "missing_channel",
            "model_mismatch",
            "no_tokenizer",
            "tokenizer_error",
        ):
            observation["split_reason"] = item["split_reason"]
        if rounds.setdefault(key, observation) != observation:
            valid_entries = False
            conflicts.add(key)
    for key in conflicts:
        # Retain one unobserved slot in the coverage denominator, never the first writer.
        rounds[key] = dict.fromkeys(DIMENSIONS[1:])
        rounds[key]["split_reason"] = "conflicting_round"
    rows = list(rounds.values())
    for row in rows:
        reason = split_error(row)
        if reason and (reason != "missing_channel" or row.get("split_reason")):
            invalidate_split(row, reason)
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
    calculated = complete([usage["input"], usage["output"]])
    if usage["total"] is None:
        usage["total"] = calculated
    elif calculated is not None and calculated != usage["total"]:
        usage["total"] = None
        usage["total_reason"] = "inconsistent_total"
    if conflicts:
        invalidate_split(usage, "conflicting_round")
    elif split_error(usage) == "mismatch" or any(s.get("split_reason") == "mismatch" for s in rows):
        invalidate_split(usage, "mismatch")
    elif any(s.get("split_reason") for s in rows):
        invalidate_split(usage, next(s["split_reason"] for s in rows if s.get("split_reason")))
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
    estimated = proc.get("estimated_fields")
    source = "estimated" if proc.get("source") == "estimated" else "native"
    sources = {key: source for key in SPLITS}
    if isinstance(estimated, list):
        sources = {key: "estimated" if key in estimated else "native" for key in SPLITS}
    if proc.get("reasoning_is_thinking") is True and usage["reasoning"] is not None:
        sources["think"] = "native"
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
        judging=number(proc["judging_seconds"], False)
        if proc.get("judging_seconds") is not None
        else verifier_seconds(raw, dataset),
        truncated=sum(v is True for v in events.values()),
        generated=len(events) if finished else None,
        source=source,
        sources=sources,
        **{
            key: proc[key][:100]
            for key in ("rule_version", "tokenizer_version", "events_sha256")
            if isinstance(proc.get(key), str)
            and re.fullmatch(
                "[a-f0-9]{64}" if key == "events_sha256" else "[a-zA-Z0-9._-]{1,100}", proc[key]
            )
        },
    )


def native_choice(best, sample):
    """Keep the selector outcome, never raw candidate messages or retries."""
    if not isinstance(best, dict) or not number(best.get("n")):
        return None
    version = best.get("selector_version")
    answers = best.get("samples")
    answer = answers.get(sample) if isinstance(answers, dict) else None
    if not isinstance(version, str) or not version.strip() or not isinstance(answer, dict):
        return None
    group = answer.get("candidates")
    selected = answer.get("selected")
    if (
        not isinstance(group, dict)
        or len(group) != best["n"]
        or not all(
            isinstance(k, str) and 0 < len(k) <= 128 and type(v) is bool for k, v in group.items()
        )
        or not isinstance(selected, str)
        or selected not in group
    ):
        return None
    ranking = {}
    if version == "transformers-4.57.6-beam-search-lp1":
        scores = answer.get("sequence_scores")
        if (
            not isinstance(scores, list)
            or len(scores) != len(group)
            or any(type(x) not in (int, float) or not -1e12 < x < 1e12 for x in scores)
            or set(group) != {str(i) for i in range(len(scores))}
            or selected != "0"
            or scores[0] != max(scores)
        ):
            return None
        ranking["sequence_scores"] = scores
    return {
        **ranking,
        "n": best["n"],
        "selector_version": version,
        "selected": selected,
        "candidates": group,
    }


def selected_policy(evidence):
    choices = {}
    policy = None
    for item in evidence:
        choice = item.get("native_choice")
        if not choice:
            continue
        frozen = {k: choice[k] for k in ("n", "selector_version")}
        if policy is not None and frozen != policy:
            return {}
        policy = frozen
        sample = item["sample_id"]
        if sample in choices:
            return {}
        choices[sample] = {
            k: choice[k] for k in ("selected", "candidates", "sequence_scores") if k in choice
        }
    return {"best_of_n": {**policy, "samples": choices}} if policy else {}


def _accuracy_metric(summary, n):
    accuracy = summary.get("accuracy")
    return dict(
        observe([], n, "%", "report"),
        value=accuracy,
        observed=summary.get("scored_cases", summary.get("successful_samples", 0)),
        denominator=n,
        missing_reason="unverified" if accuracy is None else None,
    )


def native_mean(body, summary, n):
    accuracy = summary.get("accuracy")
    native = number(body.get("total_score"), False)
    if (
        accuracy is not None
        and native is not None
        and summary.get("score_source") == "ais_bench_results_json"
        and abs(native - accuracy / 100) <= 0.000051
    ):
        return dict(_accuracy_metric(summary, n), value=native, unit="分", source="native")
    return None


def archived_observation(row):
    """Validate optional attempt metadata before pinning or accumulating historical usage."""
    prior = row.get("archived_trial")
    if not isinstance(prior, dict):
        return None
    usage = prior.get("usage")
    rounds = prior.get("rounds")
    if (
        ("attempt" in row and prior.get("attempt") != row["attempt"])
        or not isinstance(usage, dict)
        or not isinstance(rounds, list)
        or not isinstance(prior.get("sources", {}), dict)
        or prior.get("source") not in ("native", "estimated")
        or "first_prompt" not in prior
    ):
        return None

    def valid(item, keys):
        return isinstance(item, dict) and all(
            k in item and (item[k] is None or number(item[k]) is not None) for k in keys
        )

    if not valid(usage, DIMENSIONS) or not all(
        valid(step, ("output", "reasoning", "content")) for step in rounds
    ):
        return None
    return prior


def project(task, summary, body, history=()):
    if "cases" not in body or not task.get("samples"):
        return {}
    dataset = task["dataset"]
    agent = body.get("subcommand") in ("harbor_agent", "pier_agent")
    required = task.get("attempts", 1) if agent else 1
    selected = defaultdict(dict)
    consumed = defaultdict(dict)
    for raw in history:
        consumed[raw["case_id"]][raw["attempt"]] = archived_observation(raw) or trial(raw, dataset)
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
                if valid or (scope == "cumulative" and attempts)
                else None
                for k in DIMENSIONS
            }
            sources = {}
            for key in SPLITS:
                origins = {split_source(t, key) for t in attempts}
                sources[key] = next(iter(origins)) if len(origins) == 1 else "mixed"
                if sources[key] == "mixed":
                    counts[key] = None
            source = sources["think"] if len(set(sources.values())) == 1 else "mixed"
            row[scope] = dict(**counts, source=source, sources=sources, attempts=attempts)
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
    metrics["accuracy"] = _accuracy_metric(summary, n)
    # A weighted score does not identify a count of correct cases.
    if required == 1 and len(trials) == n and all(t["status"] == "success" for t in trials):
        binary = [c.get("score") for c in body["cases"]]
        if len(binary) == n and all(type(v) in (int, float) and v in (0, 1) for v in binary):
            correct = int(sum(binary))
            accuracy = summary.get("accuracy")
            if accuracy is not None and abs(accuracy - 100 * correct / n) < 1e-6:
                metrics["accuracy"]["numerator"] = correct
    mean = native_mean(body, summary, n)
    if mean:
        metrics["mean_score"] = mean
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
        scores = []
        for row in rows:
            choice = native_choice(best, row["sample_id"])
            if (
                not choice
                or type(policy.get("n")) is not int
                or policy["n"] != choice["n"]
                or policy.get("selector_version") != choice["selector_version"]
                or not row["selected"]["attempts"]
            ):
                continue
            score = choice["candidates"][choice["selected"]]
            row["selection"] = {
                "n": choice["n"],
                "selector_version": choice["selector_version"][:100],
                "selected": choice["selected"][:128],
                "correct": score,
                **(
                    {"sequence_scores": choice["sequence_scores"]}
                    if "sequence_scores" in choice
                    else {}
                ),
            }
            scores.append(score)
        observed = observe(scores, n, "%")
        if len(scores) != n:
            observed.update(value=None, missing_reason="incomplete_selection")
        metrics["best_of_n_accuracy"] = observed
    for key, reason in (
        ("case_failure_rate", "missing_terminal_status"),
        ("case_timeout_rate", "missing_timeout_status"),
        ("attempt_error_rate", "missing_terminal_status"),
        ("mean_score", "missing_score"),
        ("mean_inference_seconds", "no_request_timing"),
        ("mean_judging_seconds", "no_judging_timing"),
        ("mean_case_truncation_rate", "missing_finish_reason"),
        ("truncated_case_rate", "missing_finish_reason"),
    ):
        if metrics[key]["observed"] < metrics[key]["expected"]:
            metrics[key]["missing_reason"] = reason if trials else "no_attempts"
    if agent:
        for op in ("mean", "min", "max"):
            metric = metrics[op + "_iterations_per_case"]
            if metric["observed"] < n:
                metric["missing_reason"] = "incomplete_iterations" if trials else "no_attempts"
    result = {"version": 2, "agent": agent, "metrics": metrics}
    for scope in ("selected", "cumulative"):
        attempts = [t for r in rows for t in r[scope]["attempts"]]
        rounds = [it for t in attempts for it in t["rounds"]]
        tokens = {}
        expected = sum(max(required, len(r[scope]["attempts"])) for r in rows)
        for key in ("input", "output", "think"):
            tokens[f"mean_{key}_tokens_per_attempt"] = observe(
                [
                    t["usage"][key]
                    for t in attempts
                    if key != "think" or split_source(t, key) == "native"
                ],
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
            for field, label, source in (
                ("think_verified", "think_verified", "native"),
                ("other_estimated", "other_estimated", "estimated"),
            ):
                if any(field in it for it in rounds):
                    name, qualifier = label.split("_")
                    tokens[f"mean_{name}_tokens_per_iteration_{qualifier}"] = observe(
                        [it.get(field) for it in rounds], len(rounds), "Token", source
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
            split = key in SPLITS
            for source in ("native", "estimated") if split else ("native",):
                name = key if source == "native" else key + "_estimated"
                values = [
                    row[scope][key]
                    for row in rows
                    if not split or split_source(row[scope], key) == source
                ]
                if split and not any(v is not None for v in values):
                    continue
                distributions[name] = dict(
                    distribution(values, n, key == "total" and dataset.lower().startswith("gpqa")),
                    source=source,
                )
        if any(split_source(t, "think") == "estimated" for t in attempts):
            tokens["mean_think_tokens_per_attempt_estimated"] = observe(
                [t["usage"]["think"] for t in attempts if split_source(t, "think") == "estimated"],
                expected,
                "Token",
                "estimated",
            )
        for key in ("input", "output", "total", "reasoning"):
            tokens[f"mean_{key}_tokens_per_case"] = {
                k: v for k, v in distributions[key].items() if k != "bins"
            }
        reasons = {x.get("split_reason") for x in rounds + [t["usage"] for t in attempts]}
        reason = next(
            (
                k
                for k in (
                    "conflicting_round",
                    "mismatch",
                    "token_mismatch",
                    "model_mismatch",
                    "no_tokenizer",
                    "tokenizer_error",
                    "redacted",
                    "missing_channel",
                )
                if k in reasons
            ),
            "missing_split",
        )
        for name, metric in tokens.items():
            if metric["observed"] == metric["expected"] and metric["observed"]:
                continue
            if not attempts:
                metric["missing_reason"] = "no_attempts"
            elif any(f"_{k}_" in name for k in SPLITS):
                metric["missing_reason"] = reason
            elif "_total_" in name and any(t["usage"].get("total_reason") for t in attempts):
                metric["missing_reason"] = "inconsistent_total"
            elif "_iteration" in name and "conflicting_round" in reasons:
                metric["missing_reason"] = "conflicting_round"
            else:
                metric["missing_reason"] = "missing_native_count"
        result[scope] = {"metrics": tokens, "case_token_distribution": distributions}
    return {"process_metrics": result, "process_cases": rows}
