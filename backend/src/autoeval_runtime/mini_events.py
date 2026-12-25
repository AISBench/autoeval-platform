"""Count-only Mini-SWE-Agent evidence. Also used by the standalone worker."""

import hashlib
import json
import math
import re

LIMIT = 64 * 1024 * 1024
INVALID = (KeyError, ValueError, TypeError, AttributeError, OSError, OverflowError, RecursionError)
REASONS = (
    "tool_calls",
    "stop",
    "length",
    "max_tokens",
    "max_output_tokens",
    "end_turn",
    "eos",
    "function_call",
)


def require(ok):
    if not ok:
        raise ValueError("Unverified Mini-SWE-Agent trial")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def responses(raw, expected, *, recover=False):
    require(0 < len(raw) <= LIMIT)
    text = raw.decode("utf8")
    decoder = json.JSONDecoder(object_pairs_hook=unique)
    try:
        root = decoder.decode(text)
    except json.JSONDecodeError:
        # Legacy pretty-printed files can contain broken escaping inside tool output.
        # Never scan arbitrary nested strings for a finish reason.
        if not recover or "[REDACTED]" not in text:
            raise
        marks = list(re.finditer(r'(?m)^        "response": (?=\{)', text))
        require(len(marks) == expected)
        return [decoder.raw_decode(text, m.end())[0] for m in marks], True, None
    requested = ((root.get("info") or {}).get("config") or {}).get("model")
    route = requested.get("model_name") if isinstance(requested, dict) else None
    replies = [m["extra"]["response"] for m in root["messages"] if m["role"] == "assistant"]
    return replies, False, route


def number(v):
    require(type(v) is int and 0 <= v < 2**63)
    return v


def split(step, msg, model, binding):
    if not binding or model != binding[0]:
        return "model_mismatch" if binding else "no_tokenizer"
    thought = msg.get("reasoning_content")
    body = msg.get("content")
    if "content" in msg and body is None and msg.get("tool_calls"):
        body = ""
    if (
        not isinstance(body, str)
        or not isinstance(thought, str)
        or step["reasoning_tokens"] is None
    ):
        return "missing_channel"
    if "[REDACTED]" in body or "[REDACTED]" in thought:
        return "redacted"
    try:
        sizes = [len(binding[2].encode(s, add_special_tokens=False).ids) for s in (thought, body)]
    except Exception:  # noqa: BLE001 - optional native tokenizer failure
        return "tokenizer_error"
    other = step["output_tokens"] - sum(sizes)
    if sizes[0] != step["reasoning_tokens"] or other < 0:
        return "token_mismatch"
    step.update(
        content_tokens=sizes[1],
        content_source="estimated",
        other_estimated=other,
        think_verified=sizes[0],
    )
    return None


def parse_mini(raw, trajectory, binding=None, *, recover=False):
    steps = trajectory["steps"]
    require(trajectory.get("complete") is not False)
    require(trajectory["final_metrics"]["total_steps"] == len(steps))
    agents = [s for s in steps if s["source"] == "agent"]
    require(agents and len({str(s["step_id"]) for s in agents}) == len(agents))
    replies, repaired, requested = responses(raw, len(agents), recover=recover)
    require(len(replies) == len(agents))
    # A gateway's response model can be a deployment ID. Bind the request only
    # when both native records agree with the frozen OpenAI-compatible route.
    # Never infer aliases from similar names or from a repaired JSON fragment.
    agent_model = trajectory["agent"]["model_name"]
    routed = bool(
        binding
        and "/" in binding[0]
        and requested == agent_model == "openai/" + binding[0]
        and replies[0]["model"] != binding[0]
    )
    if routed:
        require(len({r["model"] for r in replies}) == 1)
    rounds, events, seen = [], [], set()
    for st, resp in zip(agents, replies, strict=True):
        require(st.get("llm_call_count", 1) == 1)
        require(type(st["step_id"]) in (int, str))
        rid = resp["id"]
        require(isinstance(rid, str) and rid and rid not in seen and "[REDACTED]" not in rid)
        seen.add(rid)
        model = resp["model"]
        require(
            isinstance(model, str)
            and model
            and "[REDACTED]" not in model
            and (routed or agent_model in (model, "openai/" + model))
        )
        (choice,) = resp["choices"]
        msg = choice["message"]
        require(msg["role"] == "assistant" and (msg.get("content") or "") == (st["message"] or ""))
        ids = [t["id"] for t in msg.get("tool_calls") or []]
        require(all(isinstance(v, str) and v and "[REDACTED]" not in v for v in ids))
        require(
            len(set(ids)) == len(ids)
            and ids == [t["tool_call_id"] for t in st.get("tool_calls") or []]
        )
        require(ids or not repaired)
        usage, metric = resp["usage"], st["metrics"]
        inp, out = number(usage["prompt_tokens"]), number(usage["completion_tokens"])
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        other = ((metric.get("extra") or {}).get("completion_tokens_details") or {}).get(
            "reasoning_tokens"
        )
        if repaired or reasoning is not None or other is not None:
            require(number(reasoning) == number(other) <= out)
        require(
            inp == number(metric["prompt_tokens"]) and out == number(metric["completion_tokens"])
        )
        reason = choice.get("finish_reason")
        reason = reason if reason in REASONS else None
        digest = hashlib.sha256(rid.encode()).hexdigest()
        row = {
            "id": st["step_id"],
            "input_tokens": inp,
            "output_tokens": out,
            "reasoning_tokens": reasoning,
            "finish_reason": reason,
            "generation_sha256": digest,
        }
        duration = resp.get("duration_ms")
        if type(duration) in (int, float) and math.isfinite(duration) and duration >= 0:
            row["inference_seconds"] = duration / 1000
        failure = split(row, msg, binding[0] if routed else model, binding)
        if failure:
            row["split_reason"] = failure
        rounds.append(row)
        events.append({"id": digest, "finish_reason": reason})
    proc = {
        "iterations": rounds,
        "iterations_complete": True,
        "generations": events,
        "generations_complete": True,
        "events_sha256": hashlib.sha256(raw).hexdigest(),
        "rule_version": (
            "mini-recovered-v1" if repaired else "mini-route-v1" if routed else "mini-response-v1"
        ),
    }
    if all(s["reasoning_tokens"] is not None for s in rounds):
        proc["reasoning_tokens"] = sum(s["reasoning_tokens"] for s in rounds)
    if all("inference_seconds" in s for s in rounds):
        proc["inference_seconds"] = math.fsum(s["inference_seconds"] for s in rounds)
    if any("content_tokens" in s for s in rounds):
        proc.update(tokenizer_version=binding[1], estimated_fields=["content", "other"])
        if all("content_tokens" in s for s in rounds):
            proc.update(
                reasoning_is_thinking=True,
                content_tokens=sum(s["content_tokens"] for s in rounds),
                other_tokens=sum(s["other_estimated"] for s in rounds),
            )
    return proc


def combine(case, proc):
    prior = case.get("process") or {}
    for key in ("input_tokens", "output_tokens", "reasoning_tokens"):
        if any(s[key] is None for s in proc["iterations"]):
            continue
        total = sum(s[key] for s in proc["iterations"])
        require(case.get(key) in (None, total) and prior.get(key) in (None, total))
    for key in (
        "generations",
        "inference_seconds",
        "judging_seconds",
        "content_tokens",
        "other_tokens",
    ):
        if prior.get(key) is not None and key in proc and prior[key] != proc[key]:
            raise ValueError("Conflicting native evidence")
    old = prior.get("iterations") or []
    if old:
        for a, b in zip(old, proc["iterations"], strict=True):
            require(
                all(
                    a.get(k) in (None, b.get(k))
                    for k in ("id", "input_tokens", "output_tokens", "reasoning_tokens")
                )
            )
            for key in (
                "inference_seconds",
                "content_tokens",
                "content_source",
                "other_estimated",
                "think_verified",
            ):
                if a.get(key) is not None:
                    require(b.get(key) in (None, a[key]))
                    b[key] = a[key]
            # Replaying a masked archive cannot invalidate an already verified
            # pre-redaction split. Keep genuine count mismatches visible.
            if (
                b.get("split_reason") == "redacted"
                and not a.get("split_reason")
                and prior.get("tokenizer_version")
                and prior["tokenizer_version"] == proc.get("tokenizer_version")
                and a.get("think_verified") is not None
                and a.get("content_tokens") is not None
                and a.get("other_estimated") is not None
                and a["think_verified"] + a["content_tokens"] + a["other_estimated"]
                == b.get("output_tokens")
            ):
                b.pop("split_reason")
    return {"process": {**prior, **proc}}


def live_mini(directory, case, binding=None):
    try:
        paths = [
            directory / "agent" / name
            for name in ("mini-swe-agent.trajectory.json", "trajectory.json")
        ]
        if not all(
            p.is_file()
            and not p.is_symlink()
            and p.resolve().is_relative_to(directory.resolve())
            and p.stat().st_size <= LIMIT
            for p in paths
        ):
            return {}
        proc = parse_mini(paths[0].read_bytes(), json.loads(paths[1].read_bytes()), binding)
        return combine(case, proc)
    except INVALID:
        return {}
