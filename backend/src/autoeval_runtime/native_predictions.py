"""Bounded observations of this job's native predictions, never score inference."""

import hashlib
import json
from pathlib import Path


def records(content):
    decoder = json.JSONDecoder(strict=False)
    offset = 0
    while offset < len(content):
        while offset < len(content) and content[offset].isspace():
            offset += 1
        if offset == len(content):
            return
        try:
            value, offset = decoder.raw_decode(content, offset)
        except ValueError:
            return  # The writer may still be appending its final record.
        if isinstance(value, dict) and "data_abbr" in value:
            yield value
        elif isinstance(value, dict):
            yield from (v for v in value.values() if isinstance(v, dict))
        elif isinstance(value, list):
            yield from (v for v in value if isinstance(v, dict))


def collect(output, contract):
    root = Path(output).resolve()
    files = []
    budget = 12 * 1024 * 1024
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if (
            path.suffix not in {".jsonl", ".json"}
            or "predictions" not in relative.parts
            or contract["model_abbr"] not in relative.parts
        ):
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError("Unsafe native prediction path")
        if not path.is_file():
            continue
        raw = path.read_bytes()
        budget -= len(raw)
        if budget < 0:
            raise ValueError("Native prediction evidence exceeds budget")
        files.append(
            {
                "path": str(relative.as_posix()),
                "content": raw.decode("utf-8"),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    return files


def selected(files, contract):
    allowed = set(contract["case_ids"])
    found = {}
    for file in files:
        if hashlib.sha256(file["content"].encode()).hexdigest() != file["sha256"]:
            raise ValueError("Native prediction checksum mismatch")
        for row in records(file["content"]):
            key = str(row.get("id"))
            mapping = contract.get("slice_index_to_tool_id")
            if mapping is not None:
                key = mapping.get(key)
            if row.get("data_abbr") != contract["dataset_abbr"] or key not in allowed:
                continue
            if type(row.get("success")) is not bool or (
                not isinstance(row.get("prediction"), str) and row.get("success") is not False
            ):
                continue
            previous = found.get(key)
            if previous and any(
                previous[0].get(k) != row.get(k) for k in ("uuid", "prediction", "success")
            ):
                raise ValueError("Conflicting native predictions for one case")
            found[key] = (row, file)
    return found


def judging_events(output, contract, found):
    """Count only AISBench details matched to this job's native prediction."""
    root = Path(output).resolve()
    # Dataset names come from the validated case contract. Compare literal
    # path components so neither globs nor path traversal can broaden selection.
    suffix = ("results", contract["model_abbr"], contract["dataset_abbr"] + ".json")
    paths = [p for p in root.rglob("*.json") if p.parts[-3:] == suffix]
    if len(paths) != 1:
        return None
    path = paths[0]
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        return None
    with path.open("rb") as stream:
        raw = stream.read(12 * 1024 * 1024 + 1)
    if len(raw) > 12 * 1024 * 1024:
        return None
    document = json.loads(raw)
    return matched_judgments(document, contract, found)


def matched_judgments(document, contract, found):
    details = document.get("details") if isinstance(document, dict) else None
    if not isinstance(details, dict):
        return None
    events = []
    for key, detail in details.items():
        mapping = contract.get("slice_index_to_tool_id")
        tool_id = mapping.get(key) if mapping is not None else key
        if tool_id not in found or not isinstance(detail, dict):
            continue
        row = found[tool_id][0]
        correct = detail.get("correct")
        if type(correct) is not bool and not (
            isinstance(correct, list) and correct and all(type(v) is bool for v in correct)
        ):
            continue
        if (
            row["success"]
            and row.get("origin_prompt") is not None
            and row["origin_prompt"] == detail.get("prompt")
            and row["prediction"] == detail.get("origin_prediction")
        ):
            events.append({"sample_id": tool_id, "status": "succeeded"})
    return events or None


def inference_events(found):
    # A prediction's terminal event and the evaluator's observation are independent.
    events = []
    for key, (row, _) in found.items():
        status = "succeeded" if row["success"] else "failed"
        error = row.get("error_info")
        if not row["success"] and isinstance(error, dict):
            code = error.get("exception_type") or error.get("type")
            if code in ("TimeoutError", "InferenceTimeoutError", "TimeoutExpired"):
                status = "timeout"
            elif code == "CancelledError":
                status = "cancelled"
        events.append({"sample_id": key, "status": status})
    return events


def prediction_stages(output, contract, found):
    result = {"inference": {"planned_ids": contract["case_ids"], "events": inference_events(found)}}
    try:
        judged = judging_events(output, contract, found) if found else None
    except (OSError, ValueError, RecursionError):
        # Results may still be in the middle of an append or rename.
        judged = None
    if judged:
        result["judging"] = {"events": judged}
    return result
