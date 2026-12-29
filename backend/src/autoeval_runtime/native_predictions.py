"""Bounded observations of this job's native predictions, never score inference."""

import hashlib
import json
import re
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


TAG = re.compile(r"<(/?)(think|thinking)>", re.IGNORECASE)


def split_usage(text, offsets):
    """Offsets are from one full-response encoding without added special tokens."""
    if not text or not offsets:
        return None
    spans = []
    opened = None
    last = 0
    for tag in TAG.finditer(text):
        if tag[1]:
            if opened != tag[2].lower():
                return None
            spans.append((last, tag.start(), "think"))
            opened = None
        else:
            if opened:
                return None
            spans.append((last, tag.start(), "content"))
            opened = tag[2].lower()
        spans.append((tag.start(), tag.end(), "other"))
        last = tag.end()
    if opened or not spans:
        return None
    spans.append((last, len(text), "content"))
    counts = {"think_tokens": 0, "content_tokens": 0, "other_tokens": 0}
    pos = index = 0
    for pair in offsets:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return None
        start, end = pair
        if (
            type(start) != int
            or type(end) != int
            or start != pos
            or end <= start
            or end > len(text)
        ):
            return None
        while spans[index][1] <= start:
            index += 1
        if end > spans[index][1]:
            return None
        counts[spans[index][2] + "_tokens"] += 1
        pos = end
    return counts if pos == len(text) else None


def prediction_process(item, binding, remote):
    if __package__:
        from .mini_events import REASONS
        from .process_counts import number
    else:
        from mini_events import REASONS
        from process_counts import number
    proc = {}
    for k in ("inference_seconds", "judging_seconds"):
        if number(item.get(k), False) is not None:
            proc[k] = item[k]
    usage = item.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    reasons = {
        v
        for source in (
            item,
            usage,
            usage.get("completion_tokens_details") or {},
            usage.get("output_tokens_details") or {},
        )
        if isinstance(source, dict) and (v := number(source.get("reasoning_tokens"))) is not None
    }
    output = number(item.get("output_tokens"))
    if len(reasons) == 1 and output is not None and max(reasons) <= output:
        proc["reasoning_tokens"] = max(reasons)
    if (
        isinstance(item.get("finish_reason"), str)
        and item["finish_reason"] in REASONS
        and item.get("uuid")
    ):
        proc.update(
            generations=[{"id": 1, "finish_reason": item["finish_reason"]}],
            generations_complete=True,
        )
    if not binding or remote != binding[0] or item.get("model", remote) != remote or output is None:
        return proc
    saved = item.get("ae_split")
    if isinstance(saved, dict) and saved.get("tokenizer_version") == binding[1]:
        keys = ("think_tokens", "content_tokens", "other_tokens")
        counts = {key: number(saved.get(key)) for key in keys}
        if (
            None not in counts.values()
            and sum(counts.values()) == output
            and (
                reasons == {counts["think_tokens"]}
                or (not reasons and saved.get("rule_version") == "think-v1")
            )
            and saved.get("rule_version") in ("think-v1", "channels-v1")
        ):
            return {**proc, **split_fields(counts, binding, saved["rule_version"])}
        return proc
    text = item.get("prediction")
    chunks = item.get("answer_fragments")
    if isinstance(chunks, list) and all(isinstance(c, str) for c in chunks):
        text = "".join(chunks)
    if not isinstance(text, str) or "[REDACTED]" in text or item.get("tool_calls"):
        return proc
    thought = item.get("reasoning_content")
    # AISBench Output._concate_reasoning_content inserts only a separator between
    # two channels. Never infer the boundary from a lone closing tag in free text.
    body = item.get("content")
    if (
        thought is None
        and item.get("success") is True
        and item.get("uuid")
        and item.get("data_abbr")
        and not chunks
        and isinstance(body, str)
        and body
        and text.endswith("</think>" + body)
        and len(TAG.findall(text)) == 1
    ):
        thought, text = text.removesuffix("</think>" + body), body
        if not thought:
            return proc
    if thought is not None:
        if not isinstance(thought, str) or "[REDACTED]" in thought or TAG.search(text):
            return proc
        if len(reasons) != 1:
            return proc
        try:
            think, content = (
                len(binding[2].encode(v, add_special_tokens=False).ids) for v in (thought, text)
            )
        except Exception:  # noqa: BLE001 - keep independent usage
            return proc
        if reasons == {think} and think + content <= output:
            counts = {
                "think_tokens": think,
                "content_tokens": content,
                "other_tokens": output - think - content,
            }
            proc.update(split_fields(counts, binding, "channels-v1"))
        return proc
    if (
        not text.lstrip().lower().startswith(("<think>", "<thinking>"))
        and item.get("template") != "think-v1"
    ):
        return proc
    try:
        enc = binding[2].encode(text, add_special_tokens=False)
        parts = split_usage(text, enc.offsets)
    except Exception:  # noqa: BLE001 - optional tokenizer
        return proc
    if (
        parts
        and sum(parts.values()) == output
        and (not reasons or reasons == {parts["think_tokens"]})
    ):
        proc.update(split_fields(parts, binding, "think-v1"))
    return proc


def split_fields(counts, binding, rule):
    fields = ["content", "other"]
    if rule == "think-v1":
        fields.append("think")
    return dict(counts, tokenizer_version=binding[1], rule_version=rule, estimated_fields=fields)


def prediction_fields(item):
    if __package__:
        from .process_counts import number
    else:
        from process_counts import number

    fields = {
        key: value
        for key in ("input_tokens", "output_tokens")
        if (value := number(item.get(key))) is not None
    }
    error = item.get("error_info")
    if item.get("success") is False and isinstance(error, dict):
        code = error.get("exception_type") or error.get("type")
        if code in (
            "TimeoutError",
            "InferenceTimeoutError",
            "TimeoutExpired",
            "CancelledError",
            "AgentError",
            "VerifierError",
            "ValueError",
            "RuntimeError",
        ):
            fields["exception_type"] = code
    return fields


def supplement_cases(result, files, contract, binding, remote):
    """This dispatch contains one generation per frozen tool case."""
    found = selected(files, contract)
    cases = result.get("cases") or []
    ids = [str(c["case_id"]) for c in cases]
    if len(ids) != len(set(ids)):
        return
    for case, key in zip(cases, ids, strict=True):
        if key not in found:
            continue
        item = found[key][0]
        if any(
            case.get(k) is not None and case[k] != item.get(k)
            for k in ("input_tokens", "output_tokens")
        ):
            continue
        if (case.get("status") == "success") != item["success"]:
            continue
        for field, value in prediction_fields(item).items():
            if case.get(field) is None:
                case[field] = value
        proc = prediction_process(item, binding, remote)
        if proc:
            case["process"] = {**proc, **(case.get("process") or {})}


def capture_predictions(captured, spec):
    """Calculate before masking, even if scoring happens only on a later collect."""
    if __package__:
        from .automation_events import configured_tokenizer
    else:
        from automation_events import configured_tokenizer
    try:
        params = spec["compilation"]["config"]["params"]
        remote = params.get("model") or params.get("path")
        files, contract = captured["native_files"], captured["case_contract"]
        binding = configured_tokenizer()
        if "unified_result" in captured:
            supplement_cases(captured["unified_result"], files, contract, binding, remote)
            return
        counts = {}
        for key, (row, file) in selected(files, contract).items():
            proc = prediction_process(row, binding, remote)
            fields = prediction_fields(row)
            if proc or fields:
                counts[key] = {
                    "sha256": file["sha256"],
                    "process": proc or {},
                    "success": row["success"],
                    "fields": fields,
                }
        if counts:
            captured["prediction_counts"] = counts
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        pass


def restore_predictions(cases, counts):
    for case in cases:
        saved = counts.get(str(case["case_id"]))
        if saved and case.get("native_prediction_sha256") == saved["sha256"]:
            if saved.get("success", True) != (case.get("status") == "success"):
                continue
            fields = saved.get("fields", {})
            if any(case.get(k) not in (None, value) for k, value in fields.items()):
                continue
            case.update(fields)
            if saved["process"]:
                case["process"] = {**saved["process"], **(case.get("process") or {})}
