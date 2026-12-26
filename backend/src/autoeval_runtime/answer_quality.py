"""Small, content-free observations shared by the executor and archive reader."""

import hashlib
import json
from collections import Counter
from datetime import datetime


def measured(*values):
    return next((v for v in values if type(v) is int and v >= 0), None)


def reply(row, success=True):
    usage = row.get("usage") or row.get("metrics") or {}
    usage = usage if isinstance(usage, dict) else {}
    reason = row.get("finish_reason")
    if not reason and isinstance(row.get("extra"), dict):
        reason = row["extra"].get("finish_reason")
    details = row.get("extra_details") or row.get("extra_details_data")
    if not reason and isinstance(details, dict):
        reason = details.get("finish_reason")
    allowed = {
        "length",
        "max_tokens",
        "max_output_tokens",
        "stop",
        "end_turn",
        "tool_calls",
        "tool_use",
        "function_call",
        "content_filter",
        "stop_sequence",
    }
    reason = reason if isinstance(reason, str) and reason in allowed else None
    content = row.get("prediction", row.get("response", row.get("message")))
    tool = bool(row.get("tool_calls")) or reason in {"tool_calls", "tool_use", "function_call"}
    failure = str(row.get("error_code") or row.get("exception_type") or "").lower()
    failure_kind = "timeout" if "timeout" in failure or "timed_out" in failure else "error"
    return {
        "tokens": measured(
            row.get("output_tokens"),
            usage.get("completion_tokens"),
            usage.get("output_tokens"),
            row.get("output_token_len"),
        ),
        "reason": reason,
        "truncated": reason in {"length", "max_tokens", "max_output_tokens"} if reason else None,
        "empty": not content.strip() if success and not tool and isinstance(content, str) else None,
        "kind": failure_kind if not success else "tool" if tool else "answer",
    }


def merge_reply(previous, current):
    """Combine observations of one reply without treating zero or False as missing."""
    merged = {**previous, **current}
    for key, value in previous.items():
        if merged[key] is None or (key == "kind" and merged[key] == "unknown"):
            merged[key] = value
    # A trajectory without tool_calls looks like a plain answer even if the
    # model explicitly reported a tool call. Do not count it as an empty answer.
    if merged.get("reason") in ("tool_calls", "tool_use", "function_call"):
        merged["kind"] = "tool"
    if merged.get("kind") in ("tool", "error", "timeout"):
        merged["empty"] = None
    return merged


def response_key(identifier):
    if isinstance(identifier, str) and identifier:
        return hashlib.sha256(identifier.encode()).hexdigest()
    return None


def observation_time(row):
    try:
        stamp = datetime.fromisoformat(row["observed_at"])
        return stamp if stamp.utcoffset() is not None else None
    except (KeyError, TypeError, ValueError):
        return None


def combine_streams(trajectory, callbacks):
    """Join only unique response IDs or exact timestamps within this trial."""
    if not callbacks:
        return trajectory
    if len(callbacks) > len(trajectory):
        return callbacks

    def by_id(row):
        return row.get("response_key")

    merged = list(trajectory)
    used = set()
    for identify in (by_id, observation_time):
        counts = Counter(map(identify, trajectory))
        events = Counter(map(identify, callbacks))
        unique = {identify(row): i for i, row in enumerate(callbacks)}
        for index, step in enumerate(trajectory):
            key = identify(step)
            if not key or counts[key] != 1 or events[key] != 1:
                continue
            i = unique[key]
            current = callbacks[i]
            if i in used or merged[index] is not step:
                continue
            if by_id(step) and by_id(current) and by_id(step) != by_id(current):
                continue
            if any(
                step.get(k) is not None and current.get(k) is not None and step[k] != current[k]
                for k in ("tokens", "reason")
            ):
                continue
            merged[index] = merge_reply(step, current)
            used.add(i)
    # A partial second stream may describe the same replies. Never concatenate it.
    # With no join key and full callback coverage use the callback stream alone.
    if not used and len(callbacks) == len(trajectory) and not any(map(by_id, trajectory)):
        return callbacks
    return merged


def trajectory_replies(document):
    if not isinstance(document, dict) or not isinstance(document.get("steps"), list):
        return []
    result = []
    for step in document.get("steps") or []:
        if isinstance(step, dict) and step.get("source") == "agent":
            row = {**reply(step), "observed_at": step.get("timestamp")}
            if key := response_key(step.get("response_id")):
                row["response_key"] = key
            result.append(row)
    return result


def archived_replies(case, agent):
    observed = case.get("observed_replies")
    if isinstance(observed, list) and observed:
        clean = []
        for item in observed:
            if not isinstance(item, dict):
                continue
            base = reply({"finish_reason": item.get("reason"), "output_tokens": item.get("tokens")})
            if base["truncated"] is None and type(item.get("truncated")) is bool:
                base["truncated"] = item["truncated"]
            base["empty"] = item.get("empty") if type(item.get("empty")) is bool else None
            base["kind"] = (
                item.get("kind")
                if item.get("kind") in ("tool", "error", "timeout", "answer")
                else "unknown"
            )
            if isinstance(item.get("observed_at"), str):
                base["observed_at"] = item["observed_at"][:48]
            clean.append(base)
        if clean:
            return clean
    if not agent:
        return [reply(case, case.get("status") == "success" or case.get("state") == "succeeded")]
    files = (case.get("harbor_artifact") or {}).get("files") or {}
    try:
        return trajectory_replies(json.loads(files.get("agent/trajectory.json", "{}")))
    except (TypeError, ValueError):
        return []


def live_trials(output, journal, contract):
    """Accept only trials registered by this job's pinned Harbor dispatch hook."""
    if not contract or not journal.is_dir():
        return []
    root = output.resolve()
    trials = {}
    for marker in journal.iterdir():
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 4096:
            continue
        try:
            intent = json.loads(marker.read_bytes())
            sample = contract["sample_ids"][intent["tool_case_id"]]
            trials[intent["trial_name"]] = (sample, marker.stat().st_mtime_ns)
        except (ValueError, KeyError, TypeError, OSError):
            continue
    observations = []
    attempt_numbers = {}
    counts = {}
    for trial, (sample, _) in sorted(trials.items(), key=lambda pair: (pair[1][1], pair[0])):
        counts[sample] = counts.get(sample, 0) + 1
        attempt_numbers[trial] = counts[sample]
    for path in root.rglob("agent/trajectory.json"):
        trial = path.parent.parent.name
        if trial not in trials or not path.resolve().is_relative_to(root):
            continue
        try:
            if path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
                continue
            replies = trajectory_replies(json.loads(path.read_bytes()))
        except (OSError, ValueError):
            continue
        if replies:
            observations.append(
                {
                    "sample": trials[trial][0],
                    "trial": trial,
                    "attempt": attempt_numbers[trial],
                    "replies": replies,
                }
            )
    callbacks = {}
    directory = journal.parent / "reply-observations"
    if directory.is_dir():
        for path in directory.iterdir():
            if path.is_symlink() or len(path.name) != 64 or path.stat().st_size > 4096:
                continue
            try:
                event = json.loads(path.read_bytes())
                trial = event["trial"]
                if trial in trials:
                    callbacks.setdefault(trial, []).append(
                        (event["reply"]["observed_at"], path.name, event["reply"])
                    )
            except (OSError, ValueError, KeyError, TypeError):
                continue
    by_trial = {g["trial"]: g for g in observations}
    for trial, events in callbacks.items():
        replies = combine_streams(
            by_trial.get(trial, {}).get("replies", []),
            [callback for _, _, callback in sorted(events)],
        )
        by_trial[trial] = {
            "sample": trials[trial][0],
            "trial": trial,
            "attempt": attempt_numbers[trial],
            "replies": replies,
        }
    for group in by_trial.values():
        # The journal is cumulative. Positions can change when a missing event arrives.
        group["complete_snapshot"] = True
        for row in group["replies"]:
            row.pop("response_key", None)
    return list(by_trial.values())


def agent_output_total(case):
    files = (case.get("harbor_artifact") or {}).get("files") or {}
    if "result.json" in files:
        try:
            native = json.loads(files["result.json"])
            if "agent_result" in native:
                return measured((native["agent_result"] or {}).get("n_output_tokens"))
        except (ValueError, TypeError, AttributeError):
            return None
    return measured(case.get("output_tokens"))
