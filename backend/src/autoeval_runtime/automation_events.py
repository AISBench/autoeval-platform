"""Portable AutomationBench event reader shared by the remote runtime and archive replay."""

import hashlib
import json
import math
import os
import re
from functools import lru_cache
from pathlib import Path

if __package__:
    from .process_counts import complete, number, verifier_seconds
else:
    from process_counts import complete, number, verifier_seconds

MAX_BYTES = 64 * 1024 * 1024
MASK = "[REDACTED]"
SHA = re.compile("[0-9a-f]{64}")


def tokenizer_for(model, digest, path):
    """Explicit offline binding. Never infer the tokenizer from a model alias."""
    if not model or not SHA.fullmatch(digest):
        raise ValueError("Expected a model name and lowercase SHA-256")
    return model, "sha256-" + digest, tokenizer_from_bytes(digest, Path(path).read_bytes())


def tokenizer_from_bytes(digest, raw):
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Tokenizer digest mismatch")
    from tokenizers import Tokenizer

    try:
        tokenizer = Tokenizer.from_str(raw.decode("utf8"))
    except Exception as exc:
        raise ValueError("Cannot load tokenizer JSON") from exc
    if (
        tokenizer.truncation
        or tokenizer.padding
        or not tokenizer.get_vocab_size(with_added_tokens=False)
    ):
        raise ValueError("The tokenizer must not truncate or pad")
    return tokenizer


def _size(tokenizer, text):
    return len(tokenizer.encode(text, add_special_tokens=False).ids)


def _estimate(binding, model, message, reasoning, output):
    if not binding or binding[0] != model or reasoning is None or output is None:
        return None
    body = message.get("content")
    if body is None and "content" in message and message.get("tool_calls"):
        body = ""
    thinking = message.get("reasoning_content")
    if not isinstance(body, str) or not isinstance(thinking, str):
        return None
    if MASK in body or MASK in thinking:
        return None
    try:
        if _size(binding[2], thinking) != reasoning:
            return None
        tokens = _size(binding[2], body)
    except Exception:  # noqa: BLE001 - tokenizers raises plain Exception on encode errors
        # A local encoding failure must not discard native usage or finish reasons.
        return None
    return tokens if tokens + reasoning <= output else None


def require(ok):
    if not ok:
        raise ValueError("Invalid AutomationBench evidence")


def _seconds(request, event):
    if event.get("duration_ms") is not None:
        value = number(event["duration_ms"], False)
        return value / 1000 if value is not None else None
    start, end = (number(row.get("time"), False) for row in (request, event))
    return end - start if start is not None and end is not None and end >= start else None


def parse_events(payload, completion, binding, *, blocked_after=None):
    rounds, generations, times, messages = [], [], [], []
    seen = set()
    request = None
    sequence = 0
    kind = None
    model = completion["model"]
    require(isinstance(model, str) and model)
    # A gateway may return a dated deployment name. Only trust an explicitly
    # frozen route corroborated by the opening record and every request.
    routed = False
    deployment = None
    for line in payload.split(b"\n"):
        if not line.strip():
            continue
        event = json.loads(line)
        sequence += 1
        require(kind != "frozen" and number(event["sequence"]) == sequence)
        require(event["trial_id"] == completion["trial_id"])
        kind = event["kind"]
        if sequence == 1 and kind == "running":
            digest = event.get("config_sha256")
            routed = bool(
                binding
                and binding[0] == model == event.get("model")
                and "/" in model
                and model.rsplit("/", 1)[1]
                and isinstance(digest, str)
                and SHA.fullmatch(digest)
                and completion.get("config_sha256") == digest
            )
        elif kind == "running":
            routed = False
        if blocked_after is not None:
            require((sequence == 1) == (kind == "running"))
            if kind == "infra_error":
                require(request is not None and sequence == completion["last_event_sequence"])
                require(event["error_type"] == "RuntimeError")
                continue
        if kind == "model_request":
            require(request is None and event.get("model", model) == model)
            routed = routed and event.get("model") == model
            request = event
        elif kind == "model_response":
            require(request is not None and MASK.encode() not in line)
            times.append(_seconds(request, event))
            request = None
            response = event["response"]
            identifier = response["id"]
            require(isinstance(identifier, str) and identifier and identifier not in seen)
            seen.add(identifier)
            msg = response["message"]
            if deployment is None:
                deployment = response["model"]
                require(isinstance(deployment, str) and deployment and MASK not in deployment)
            require(response["model"] == deployment and msg["role"] == "assistant")
            if deployment != model:
                stem = model.rsplit("/", 1)[-1].replace(".", "-")
                require(routed and re.fullmatch(re.escape(stem) + r"-[0-9]{6,8}", deployment))
            messages.append((msg.get("content"), msg.get("reasoning_content")))
            usage = response.get("usage") or {}
            prompt = number(usage.get("prompt_tokens"))
            output = number(usage.get("completion_tokens"))
            reasoning = number(usage.get("reasoning_tokens"))
            if output is not None:
                require(reasoning is None or reasoning <= output)
                if prompt is not None and usage.get("total_tokens") is not None:
                    require(number(usage["total_tokens"]) == prompt + output)
            row = {
                "id": sequence,
                "input_tokens": prompt,
                "output_tokens": output,
                "reasoning_tokens": reasoning,
            }
            estimate = _estimate(binding, model, msg, reasoning, output)
            if estimate is not None:
                row.update(
                    content_tokens=estimate,
                    content_source="estimated",
                    think_verified=reasoning,
                    other_estimated=output - reasoning - estimate,
                )
            rounds.append(row)
            reason = msg.get("finish_reason")
            flag = msg.get("is_truncated")
            if flag is not None and flag is not (
                reason in ("length", "max_tokens", "max_output_tokens")
            ):
                reason = None
            if reason not in (
                "stop",
                "tool_calls",
                "end_turn",
                "eos",
                "function_call",
                "length",
                "max_tokens",
                "max_output_tokens",
            ):
                reason = None
            row["finish_reason"] = reason
            if times[-1] is not None:
                row["inference_seconds"] = times[-1]
            generations.append(
                {"id": sequence, "finish_reason": reason if isinstance(reason, str) else None}
            )
        else:
            require(request is None)
    require(rounds and sequence == number(completion["last_event_sequence"]))
    if blocked_after is None:
        require(kind == "frozen")
    else:
        require(kind == "infra_error" and len(rounds) == blocked_after)
    proc = {
        "iterations": rounds,
        "iterations_complete": True,
        "generations": generations,
        "generations_complete": True,
    }
    if deployment != model:
        require(routed)
        proc["rule_version"] = "automationbench-route-v1"
    if None not in times:
        proc["inference_seconds"] = math.fsum(times)
    if any("content_tokens" in step for step in rounds):
        proc.update(tokenizer_version=binding[1], estimated_fields=["content", "other"])
        if all("content_tokens" in step for step in rounds):
            proc.update(
                reasoning_is_thinking=True,
                content_tokens=sum(step["content_tokens"] for step in rounds),
                other_tokens=sum(
                    step["output_tokens"] - step["reasoning_tokens"] - step["content_tokens"]
                    for step in rounds
                ),
            )
    return proc, messages


INVALID = (KeyError, TypeError, AttributeError, OSError, ValueError, OverflowError, RecursionError)


@lru_cache(maxsize=1)
def _binding(model, version, path):
    return tokenizer_for(model, version.removeprefix("sha256-"), path)


def configured_tokenizer():
    model = os.getenv("AE_PROCESS_TOKENIZER_MODEL")
    version = os.getenv("AE_PROCESS_TOKENIZER_VERSION", "")
    path = os.getenv("AE_PROCESS_TOKENIZER_JSON")
    if model and version.startswith("sha256-") and path:
        try:
            return _binding(model, version, path)
        except (ImportError, *INVALID):
            pass
    return None


def _bounded(path, root, limit):
    require(not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(root))
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(0 < len(data) <= limit)
    return data


def _budget_observations(directory, native, case):
    """A blocked request never went to the model. Require the entire HTTP audit."""
    root = directory.resolve()
    folder = directory / "agent"
    require(not folder.is_symlink() and not (folder / "completion.json").exists())
    require(native["exception_info"]["exception_type"] == "RuntimeError")
    require(isinstance(native["id"], str) and native["id"])
    audit = [
        json.loads(line)
        for line in _bounded(folder / "budget-audit.jsonl", root, 65536).splitlines()
    ]
    require(audit.pop() == {"event": "blocked", "reason": "request_budget"})
    require(0 < len(audit) <= 64 and len(audit) % 2 == 0)
    model = audit[0]["model"]
    for index, (sent, received) in enumerate(zip(audit[::2], audit[1::2], strict=True), 1):
        require(sent["event"] == "request" and sent["model"] == model)
        require(number(sent["number"]) == index)
        require(received["event"] == "response" and number(received["number"]) == index)
        require(received["status"] == 200)
    payload = _bounded(folder / "events.jsonl", root, MAX_BYTES)
    lines = payload.splitlines()
    require(json.loads(lines[0])["model"] == model)
    terminal = {"model": model, "trial_id": native["id"], "last_event_sequence": len(lines)}
    proc, _ = parse_events(payload, terminal, configured_tokenizer(), blocked_after=len(audit) // 2)
    proc["rule_version"] = "automationbench-budget-v1"
    proc["events_sha256"] = hashlib.sha256(payload).hexdigest()
    require(
        all(
            number(r[k]) is not None
            for r in proc["iterations"]
            for k in ("input_tokens", "output_tokens")
        )
    )
    return _totals(proc, native, case)


def _observations(directory, native, case):
    folders = [d for d in (directory / "agent", directory) if (d / "completion.json").is_file()]
    (folder,) = folders
    require(not folder.is_symlink())
    root = directory.resolve()
    completion = json.loads(_bounded(folder / "completion.json", root, 65536))
    require(completion["schema_version"] == "1.0" and completion["termination"] == "completed")
    require(
        isinstance(native["id"], str) and native["id"] and completion["trial_id"] == native["id"]
    )
    payload = _bounded(folder / "events.jsonl", root, MAX_BYTES)
    digest = hashlib.sha256(payload).hexdigest()
    require(digest == completion["files"]["events.jsonl"])
    prior = case.get("process") or {}
    require(prior.get("events_sha256", digest) == digest)
    proc, _ = parse_events(payload, completion, configured_tokenizer())
    if prior.get("events_sha256"):
        require(proc.get("tokenizer_version") and not prior.get("tokenizer_version"))
        for key in ("content_tokens", "other_tokens", "generations"):
            require(prior.get(key) is None or prior[key] == proc.get(key))
    proc["events_sha256"] = digest
    proc.setdefault("rule_version", "automationbench-events-v1")
    return _totals(proc, native, case)


def _totals(proc, native, case):
    totals = {}
    for key in ("input_tokens", "output_tokens", "reasoning_tokens"):
        total = complete(r[key] for r in proc["iterations"])
        if total is None:
            continue
        require(number(total) is not None)
        for counter in ((native.get("agent_result") or {}).get("n_" + key), case.get(key)):
            if counter is not None:
                require(number(counter) == total)
        if key == "reasoning_tokens":
            proc[key] = total
        else:
            totals[key] = total
    return {**totals, "process": {**case.get("process", {}), **proc}}


def live_fields(directory, raw, text, *, legacy_zeros=True):
    """Read original events before preview redaction. Only return count metadata."""
    try:
        native = json.loads(text)
        require(native["agent_info"]["name"] == "automationbench-official")
        require(not native.get("step_results") and native["finished_at"])
        require(native["trial_name"] == directory.name == raw.get("trial_name", directory.name))
        task = native["task_name"]
        require(isinstance(task, str) and task)
        require(raw.get("case_id", task) in (task, task.removeprefix("automationbench/")))
        require(raw.get("finished_at", native["finished_at"]) == native["finished_at"])
        previous = raw.get("process") or {}
        if previous.get("events_sha256") and (
            previous.get("tokenizer_version") or not configured_tokenizer()
        ):
            return {}
        counters = native.get("agent_result") or {}
        updates = {}
        for key in ("input_tokens", "output_tokens"):
            count = number(counters.get("n_" + key))
            # The released adapter exports 0 when the optional counter is absent.
            missing_failure = (
                raw.get("status") == "failed"
                and native.get("exception_info")
                and "n_" + key in counters
                and counters["n_" + key] is None
            )
            if raw.get(key) is None or (
                (legacy_zeros or missing_failure) and not previous and raw.get(key) == 0
            ):
                updates[key] = count
    except INVALID:
        return {}
    # Terminal collection has only the verified trial directory until sample binding.
    identity = {"case_id": task, "finished_at": native["finished_at"], **raw}
    duration = verifier_seconds(identity, "AutomationBench", native)
    if duration is not None:
        updates["process"] = {**previous, "judging_seconds": duration}
    try:
        if (
            not legacy_zeros
            and not previous
            and raw.get("status") == "failed"
            and not (directory / "completion.json").exists()
            and not (directory / "agent/completion.json").exists()
        ):
            updates.update(_budget_observations(directory, native, {**raw, **updates}))
        else:
            updates.update(_observations(directory, native, {**raw, **updates}))
    except INVALID:
        # Partial trials retain independent native counters, timing and the original score.
        pass
    return updates
