"""Recover count-only AutomationBench observations from immutable job output archives."""

import hashlib
import json
from collections import defaultdict
from contextlib import closing
from pathlib import PurePosixPath
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from autoeval_runtime.automation_events import (
    MASK,
    MAX_BYTES,
    SHA,
    parse_events,
    require,
)
from autoeval_runtime.process_counts import complete, number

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


def _read_file(store, prefix, entry, limit=MAX_BYTES):
    if "content" in entry:
        raw = entry["content"].encode()
        require(entry.get("state") is None and entry["end"] == entry["size"] and len(raw) <= limit)
        if entry.get("redaction_rule") == "json-v1":
            require(hashlib.sha256(raw).hexdigest() == entry["redacted_sha256"])
        else:
            require(entry["size"] == len(raw))
        return raw
    digest = entry["file_sha256"]
    require(entry["state"] == "stored" and entry["file_binary"] is False)
    require(SHA.fullmatch(digest) and 0 < entry["file_size"] <= limit)
    response = store.client.get_object(
        Bucket=store.settings.s3_bucket, Key=f"{prefix}/files/{digest}"
    )
    with closing(response["Body"]) as stream:
        raw = stream.read(limit + 1)
    require(len(raw) == entry["file_size"] and hashlib.sha256(raw).hexdigest() == digest)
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
            require(artifact.collection_key == "job-outputs:" + child)
            require(artifact.object_key == f"{prefix}/{artifact.sha256}.json")
            doc = read(artifact)
            require(doc["run_id"] == str(report.run_id) and doc["child_id"] == child)
            files = {}
            for item in doc["files"]:
                path = PurePosixPath(item["path"])
                require(not path.is_absolute() and ".." not in path.parts and path not in files)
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


def _cross_check(store, prefix, files, completion, trajectory, rounds, messages):
    # A sanitized snapshot cannot prove the original byte hash. Require separate
    # archived rollout totals and the report's ATIF transcript for every response.
    raw = _read_file(store, prefix, files["rollout.json"])
    rollout = json.loads(raw)
    (output,) = rollout["outputs"]
    model = completion["model"]
    require(rollout["metadata"]["model"] == model == trajectory["agent"]["model_name"])
    require(output["is_completed"] is True and output["num_turns"] == len(rounds))
    require(trajectory["session_id"] == completion["trial_id"])
    for key in ("input_tokens", "output_tokens"):
        total = complete(r[key] for r in rounds)
        require(total is not None and number(output["token_usage"][key], False) == total)
    replies = [r for r in output["completion"] if r["role"] == "assistant"]
    steps = [s for s in trajectory["steps"] if s["source"] == "agent"]
    for (body, thinking), reply, step in zip(messages, replies, steps, strict=True):
        require((body or "") == (reply["content"] or "") == (step["message"] or ""))
        require(thinking == reply["reasoning_content"] == step["reasoning_content"])


def _recover(store, case, bundle, binding):
    prefix, manifest_sha, files = bundle
    artifact = case["harbor_artifact"]
    native = json.loads(artifact["files"]["result.json"])
    trial = case.get("trial_name") or case["trial_dir"]
    require(native["trial_name"] == artifact.get("trial_name", trial) == trial)
    require(native["task_name"] in (case["case_id"], "automationbench/" + case["case_id"]))
    require(native["finished_at"] and native["finished_at"] == case["finished_at"])
    require(
        native["agent_info"]["name"] == "automationbench-official"
        and not native.get("step_results")
    )
    completion = json.loads(_read_file(store, prefix, files["completion.json"], 65536))
    require(completion["schema_version"] == "1.0" and completion["termination"] == "completed")
    require(native["id"] and completion["trial_id"] == native["id"])
    original = completion["files"]["events.jsonl"]
    require(SHA.fullmatch(original))
    entry = files["events.jsonl"]
    payload = _read_file(store, prefix, entry)
    digest = hashlib.sha256(payload).hexdigest()
    redacted = digest != original
    if redacted:
        if entry.get("redaction_rule") == "json-v1":
            require(entry["original_sha256"] == original)
        else:
            require(entry.get("state") == "stored" and entry["size"] != len(payload))
        require(MASK.encode() in payload)
        for line in payload.split(b"\n"):
            if MASK.encode() in line:
                ev = json.loads(line)
                field = {"model_request": "prompt", "tool_result": "message"}[ev["kind"]]
                require(MASK in str(ev.pop(field)) and MASK not in str(ev))
    proc, messages = parse_events(payload, completion, binding)
    rounds = proc["iterations"]
    if redacted:
        trajectory = json.loads(artifact["files"]["agent/trajectory.json"])
        _cross_check(store, prefix, files, completion, trajectory, rounds, messages)
    for key in ("input_tokens", "output_tokens", "reasoning_tokens"):
        total = complete(r[key] for r in rounds)
        counter = (native.get("agent_result") or {}).get("n_" + key)
        for observed in (counter, case.get(key), case.get("process", {}).get(key)):
            if observed is not None and total is not None:
                require(number(observed) == total)
    proc["events_sha256"] = digest
    proc.setdefault(
        "rule_version", "automationbench-redacted-v1" if redacted else "automationbench-events-v1"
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
    prior = case.get("process") or {}
    if not isinstance(name, str) or not name or not isinstance(prior, dict):
        return case
    digest = prior.get("events_sha256")
    if digest and (not binding or prior.get("tokenizer_version")):
        return case
    candidates = matches.get(name, [])
    if len(candidates) != 1:
        return case
    try:
        updated, proof = _recover(store, case, candidates[0], binding)
        if digest:
            # Re-encode a native-only executor observation only from the same sealed log.
            require(digest in (proof["original_events_sha256"], proof["events_sha256"]))
            proc = updated["process"]
            require(proc.get("tokenizer_version") == binding[1])
            for old, new in zip(prior["iterations"], proc["iterations"], strict=True):
                require(
                    all(
                        old.get(k) == new.get(k)
                        for k in ("id", "input_tokens", "output_tokens", "reasoning_tokens")
                    )
                )
                for k in ("finish_reason", "inference_seconds"):
                    if old.get(k) is not None:
                        new[k] = old[k]
            fields = (
                "iterations",
                "estimated_fields",
                "reasoning_is_thinking",
                "content_tokens",
                "other_tokens",
                "tokenizer_version",
                "rule_version",
            )
            updated = dict(case, process={**prior, **{k: proc[k] for k in fields if k in proc}})
    except INVALID:
        return case
    proofs.append(proof)
    return updated
