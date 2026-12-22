"""Recover count-only AutomationBench observations from immutable job output archives."""

import hashlib
import json
import math
import re
from collections import defaultdict
from contextlib import closing
from pathlib import Path, PurePosixPath
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from autoeval.reporting.process_metrics import complete, number

MAX_BYTES = 64 * 1024 * 1024
MASK = "[REDACTED]"
SHA = re.compile("[0-9a-f]{64}")
INVALID = (
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    OverflowError,
    RecursionError,
    OSError,
    BotoCoreError,
    ClientError,
)


def tokenizer_for(model, digest, path):
    """Explicit offline binding. Never infer the tokenizer from a model alias."""
    if not model or not SHA.fullmatch(digest):
        raise ValueError("Expected a model name and lowercase SHA-256")
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Tokenizer digest mismatch")
    from tokenizers import Tokenizer

    try:
        tokenizer = Tokenizer.from_str(raw.decode("utf8"))
    except Exception as exc:
        raise ValueError("Cannot load tokenizer JSON") from exc
    if tokenizer.truncation or tokenizer.padding:
        raise ValueError("The tokenizer must not truncate or pad")
    return model, "sha256-" + digest, tokenizer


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


def _require(ok):
    if not ok:
        raise ValueError("Invalid AutomationBench evidence")


def _read_file(store, prefix, entry, limit=MAX_BYTES):
    if "content" in entry:
        raw = entry["content"].encode()
        _require(entry.get("state") is None and entry["end"] == entry["size"] == len(raw) <= limit)
        return raw
    digest = entry["file_sha256"]
    _require(entry["state"] == "stored" and entry["file_binary"] is False)
    _require(SHA.fullmatch(digest) and 0 < entry["file_size"] <= limit)
    response = store.client.get_object(
        Bucket=store.settings.s3_bucket, Key=f"{prefix}/files/{digest}"
    )
    with closing(response["Body"]) as stream:
        raw = stream.read(limit + 1)
    _require(len(raw) == entry["file_size"] and hashlib.sha256(raw).hexdigest() == digest)
    return raw


def trial_files(report, artifacts, read):
    """Index candidate bundles by trial name, scoped to the report's run and cutoff."""
    matches = defaultdict(list)
    for artifact in artifacts:
        if artifact.run_id != report.run_id or artifact.created_at > report.created_at:
            continue
        try:
            child = str(UUID(artifact.collection_key.removeprefix("job-outputs:")))
            prefix = f"job-outputs/{report.run_id}/{child}"
            _require(artifact.collection_key == "job-outputs:" + child)
            _require(artifact.object_key == f"{prefix}/{artifact.sha256}.json")
            doc = read(artifact)
            _require(doc["run_id"] == str(report.run_id) and doc["child_id"] == child)
            files = {}
            for item in doc["files"]:
                path = PurePosixPath(item["path"])
                _require(not path.is_absolute() and ".." not in path.parts and path not in files)
                files[path] = item
            for path in files:
                if (
                    len(path.parts) < 4
                    or path.parts[-2:] != ("agent", "events.jsonl")
                    or path.parents[2].name != "details"
                ):
                    continue
                folder = path.parent
                matches[folder.parent.name].append(
                    (
                        prefix,
                        artifact.sha256,
                        {
                            name: files[folder / name]
                            for name in ("completion.json", "events.jsonl", "rollout.json")
                            if folder / name in files
                        },
                    )
                )
        except INVALID:
            continue
    return matches


def _seconds(request, event):
    if event.get("duration_ms") is not None:
        value = number(event["duration_ms"], False)
        return value / 1000 if value is not None else None
    start, end = (number(row.get("time"), False) for row in (request, event))
    return end - start if start is not None and end is not None and end >= start else None


def _events(payload, completion, binding):
    rounds, generations, times, messages = [], [], [], []
    seen = set()
    request = None
    sequence = 0
    kind = None
    model = completion["model"]
    _require(isinstance(model, str) and model)
    for line in payload.split(b"\n"):
        if not line.strip():
            continue
        event = json.loads(line)
        sequence += 1
        _require(kind != "frozen" and number(event["sequence"]) == sequence)
        _require(event["trial_id"] == completion["trial_id"])
        kind = event["kind"]
        if kind == "model_request":
            _require(request is None and event["model"] == model)
            request = event
        elif kind == "model_response":
            _require(request is not None and MASK.encode() not in line)
            times.append(_seconds(request, event))
            request = None
            response = event["response"]
            identifier = response["id"]
            _require(isinstance(identifier, str) and identifier and identifier not in seen)
            seen.add(identifier)
            msg = response["message"]
            _require(response["model"] == model and msg["role"] == "assistant")
            messages.append((msg.get("content"), msg.get("reasoning_content")))
            usage = response.get("usage") or {}
            prompt = number(usage.get("prompt_tokens"))
            output = number(usage.get("completion_tokens"))
            reasoning = number(usage.get("reasoning_tokens"))
            if output is not None:
                _require(reasoning is None or reasoning <= output)
                if prompt is not None and usage.get("total_tokens") is not None:
                    _require(number(usage["total_tokens"]) == prompt + output)
            row = {
                "id": sequence,
                "input_tokens": prompt,
                "output_tokens": output,
                "reasoning_tokens": reasoning,
            }
            estimate = _estimate(binding, model, msg, reasoning, output)
            if estimate is not None:
                row.update(content_tokens=estimate, content_source="estimated")
            rounds.append(row)
            reason = msg.get("finish_reason")
            flag = msg.get("is_truncated")
            if flag is not None and flag is not (
                reason in ("length", "max_tokens", "max_output_tokens")
            ):
                reason = None
            generations.append(
                {"id": sequence, "finish_reason": reason if isinstance(reason, str) else None}
            )
        else:
            _require(request is None)
    _require(kind == "frozen" and rounds and sequence == number(completion["last_event_sequence"]))
    proc = {
        "iterations": rounds,
        "iterations_complete": True,
        "generations": generations,
        "generations_complete": True,
    }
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


def _cross_check(store, prefix, files, completion, trajectory, rounds, messages):
    # A sanitized snapshot cannot prove the original byte hash. Require separate
    # archived rollout totals and the report's ATIF transcript for every response.
    raw = _read_file(store, prefix, files["rollout.json"])
    rollout = json.loads(raw)
    (output,) = rollout["outputs"]
    model = completion["model"]
    _require(rollout["metadata"]["model"] == model == trajectory["agent"]["model_name"])
    _require(output["is_completed"] is True and output["num_turns"] == len(rounds))
    _require(trajectory["session_id"] == completion["trial_id"])
    for key in ("input_tokens", "output_tokens"):
        total = complete(r[key] for r in rounds)
        _require(total is not None and number(output["token_usage"][key], False) == total)
    replies = [r for r in output["completion"] if r["role"] == "assistant"]
    steps = [s for s in trajectory["steps"] if s["source"] == "agent"]
    for (body, thinking), reply, step in zip(messages, replies, steps, strict=True):
        _require((body or "") == (reply["content"] or "") == (step["message"] or ""))
        _require(thinking == reply["reasoning_content"] == step["reasoning_content"])


def _recover(store, case, bundle, binding):
    prefix, manifest_sha, files = bundle
    artifact = case["harbor_artifact"]
    native = json.loads(artifact["files"]["result.json"])
    trial = case.get("trial_name") or case["trial_dir"]
    _require(native["trial_name"] == artifact.get("trial_name", trial) == trial)
    _require(native["task_name"] in (case["case_id"], "automationbench/" + case["case_id"]))
    _require(native["finished_at"] and native["finished_at"] == case["finished_at"])
    _require(
        native["agent_info"]["name"] == "automationbench-official"
        and not native.get("step_results")
    )
    completion = json.loads(_read_file(store, prefix, files["completion.json"], 65536))
    _require(completion["schema_version"] == "1.0" and completion["termination"] == "completed")
    _require(native["id"] and completion["trial_id"] == native["id"])
    original = completion["files"]["events.jsonl"]
    _require(SHA.fullmatch(original))
    entry = files["events.jsonl"]
    payload = _read_file(store, prefix, entry)
    digest = hashlib.sha256(payload).hexdigest()
    redacted = digest != original
    if redacted:
        _require(entry.get("state") == "stored" and entry["size"] != len(payload))
        _require(MASK.encode() in payload)
        for line in payload.split(b"\n"):
            if MASK.encode() in line:
                ev = json.loads(line)
                field = {"model_request": "prompt", "tool_result": "message"}[ev["kind"]]
                _require(MASK in str(ev.pop(field)) and MASK not in str(ev))
    proc, messages = _events(payload, completion, binding)
    rounds = proc["iterations"]
    if redacted:
        trajectory = json.loads(artifact["files"]["agent/trajectory.json"])
        _cross_check(store, prefix, files, completion, trajectory, rounds, messages)
    for key in ("input_tokens", "output_tokens", "reasoning_tokens"):
        total = complete(r[key] for r in rounds)
        counter = (native.get("agent_result") or {}).get("n_" + key)
        for observed in (counter, case.get(key), case.get("process", {}).get(key)):
            if observed is not None and total is not None:
                _require(number(observed) == total)
    proc["events_sha256"] = digest
    proc["rule_version"] = (
        "automationbench-redacted-v1" if redacted else "automationbench-events-v1"
    )
    proof = {
        "sample_id": case["case_id"],
        "attempt": case["attempt"],
        "manifest_sha256": manifest_sha,
        "original_events_sha256": original,
        "events_sha256": digest,
        "verification": "redacted" if redacted else "original",
    }
    return dict(case, process={**case.get("process", {}), **proc}), proof


def enrich(store, case, matches, proofs, binding=None):
    """An unsupported or damaged optional log must not invalidate the original report."""
    name = case.get("trial_name") or case.get("trial_dir")
    if not isinstance(name, str) or not name or (case.get("process") or {}).get("events_sha256"):
        return case
    candidates = matches.get(name, [])
    if len(candidates) != 1:
        return case
    try:
        updated, proof = _recover(store, case, candidates[0], binding)
    except INVALID:
        return case
    proofs.append(proof)
    return updated
