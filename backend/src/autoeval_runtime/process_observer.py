"""Opt-in, count-only observers for the pinned accuracy worker processes."""

import asyncio
import hashlib
import inspect
import json
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from tempfile import NamedTemporaryFile


def _response(output, data):
    state = vars(output).setdefault("_ae_response", {})
    identifier = data.get("id")
    if identifier and state.setdefault("id", identifier) != identifier:
        state["ambiguous"] = True
    choices = data.get("choices") or []
    if len(choices) > 1 or (choices and choices[0].get("index", 0) != 0):
        state["ambiguous"] = True
    if choices and (reason := choices[0].get("finish_reason")):
        if "finish_reason" in state:
            state["ambiguous"] = True
        state["finish_reason"] = reason
    usage = data.get("usage") or {}
    if "completion_tokens" in usage:
        count = usage["completion_tokens"]
        if state.setdefault("completion_tokens", count) != count:
            state["ambiguous"] = True
    for field in (usage, usage.get("completion_tokens_details") or {}):
        value = field.get("reasoning_tokens")
        if (
            type(value) is int
            and 0 <= value < 2**63
            and state.setdefault("reasoning_tokens", value) != value
        ):
            state["reasoning_tokens"] = None


_stream = ContextVar("generation_parts", default=None)


def _fragment(data, output):
    """Accumulate only for the lifetime of this generate call, never on a serialized output."""
    parts = _stream.get()
    if not parts or parts["output"] is not output or parts.get("skip"):
        return
    if data.get("model", parts["model"]) != parts["model"]:
        parts["skip"] = True
        return
    choices = data.get("choices") or []
    if not choices:
        return
    choice = choices[0]
    msg = choice.get("delta") or choice.get("message") or {}
    if msg.get("tool_calls") or msg.get("function_call"):
        parts["skip"] = True
        return
    for name in ("reasoning_content", "content"):
        value = msg.get(name)
        if value is not None:
            if not isinstance(value, str) or parts["size"] + len(value) > 4 * 1024 * 1024:
                parts["skip"] = True
                return
            parts["size"] += len(value)
            parts.setdefault(name, []).append(value)


def _finish_split(parts, state, binding, output):
    if (
        parts.get("skip")
        or state.get("ambiguous")
        or not state.get("id")
        or not parts.get("content")
    ):
        return
    if __package__:
        from .native_predictions import prediction_process
    else:
        from native_predictions import prediction_process
    item = {
        "prediction": "".join(parts["content"]),
        "output_tokens": state.get("completion_tokens", getattr(output, "output_tokens", None)),
        "reasoning_tokens": state.get("reasoning_tokens"),
    }
    if "reasoning_content" in parts:
        item["reasoning_content"] = "".join(parts["reasoning_content"])
    proc = prediction_process(item, binding, parts["model"])
    if proc.get("tokenizer_version"):
        state["split"] = proc


def _signature(cls, name, *required, asynchronous=False):
    """Leave unfamiliar methods untouched, including descriptors and generators."""
    method = inspect.getattr_static(cls, name, None)
    if not inspect.isfunction(method) or inspect.iscoroutinefunction(method) != asynchronous:
        return None
    if inspect.isasyncgenfunction(method) or inspect.isgeneratorfunction(method):
        return None
    with suppress(TypeError, ValueError):
        signature = inspect.signature(method)
        if all(key in signature.parameters for key in required):
            return signature
    return None


def observe_predictions(model, handler, api):
    parse_sig = _signature(model, "_parse_usage", "output", asynchronous=True)
    generate_sig = _signature(api, "generate", "output", asynchronous=True)
    project_sig = _signature(handler, "get_prediction_result", "output")
    if not (parse_sig and generate_sig and project_sig):
        return
    payload = next((k for k in ("json_content", "data") if k in parse_sig.parameters), None)
    if not payload:
        return
    parse = model._parse_usage
    prediction = handler.get_prediction_result
    generate = api.generate

    @wraps(parse)
    async def usage(*args, **kwargs):
        result = await parse(*args, **kwargs)
        with suppress(Exception):
            values = parse_sig.bind(*args, **kwargs).arguments
            _response(values["output"], values[payload])
            _fragment(values[payload], values["output"])
        return result

    @wraps(generate)
    async def timed(*args, **kwargs):
        parts = output = None
        with suppress(Exception):
            output = generate_sig.bind(*args, **kwargs).arguments["output"]
            if __package__:
                from .automation_events import configured_tokenizer
            else:
                from automation_events import configured_tokenizer
            binding = configured_tokenizer()
            if binding:
                parts = {"model": binding[0], "output": output, "size": 0}
        reset = _stream.set(parts)
        started_at = datetime.now(UTC).isoformat()
        start = time.perf_counter()
        try:
            return await generate(*args, **kwargs)
        finally:
            _stream.reset(reset)
            with suppress(Exception):
                output._ae_inference = time.perf_counter() - start
                output._ae_window = {
                    "started_at": started_at,
                    "finished_at": datetime.now(UTC).isoformat(),
                }
            if parts:
                with suppress(Exception):
                    _finish_split(parts, output._ae_response, binding, output)
                parts.clear()

    @wraps(prediction)
    def project(*args, **kwargs):
        row = prediction(*args, **kwargs)
        with suppress(Exception):
            output = project_sig.bind(*args, **kwargs).arguments["output"]
            if hasattr(output, "_ae_inference"):
                row["inference_seconds"] = output._ae_inference
                if hasattr(output, "_ae_window"):
                    row["ae_inference_window"] = output._ae_window
            state = getattr(output, "_ae_response", {})
            if not state.get("ambiguous") and row.get("success") is True:
                reason = state.get("finish_reason")
                if reason in (
                    "stop",
                    "length",
                    "tool_calls",
                    "max_tokens",
                    "max_output_tokens",
                    "eos",
                    "end_turn",
                    "function_call",
                ) and row.get("uuid"):
                    row.update(finish_reason=reason, generation_id=row["uuid"])
                reasoning = state.get("reasoning_tokens")
                if reasoning is not None and reasoning <= row["output_tokens"]:
                    row["reasoning_tokens"] = reasoning
                if state.get("split"):
                    row["ae_split"] = state["split"]
        return row

    model._parse_usage = usage
    api.generate = timed
    handler.get_prediction_result = project


def install_predictions():
    from ais_bench.benchmark.models.api_models.base_api import BaseAPIModel
    from ais_bench.benchmark.models.api_models.vllm_custom_api_chat import VLLMCustomAPIChat
    from ais_bench.benchmark.openicl.icl_inferencer.output_handler.gen_inferencer_output_handler import (
        GenInferencerOutputHandler,
    )

    observe_predictions(VLLMCustomAPIChat, GenInferencerOutputHandler, BaseAPIModel)


def _write(folder, key, data):
    # Optional observations may fail without interrupting, retrying or rescoring a task.
    with suppress(Exception):
        root = Path(folder) / "phase-progress"
        root.mkdir(exist_ok=True, mode=0o700)
        with NamedTemporaryFile(dir=root, mode="w", delete=False) as file:
            json.dump(data, file)
        Path(file.name).replace(root / key)


def _failure(error):
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, TimeoutError) or type(error).__name__ in (
        "AgentTimeoutError",
        "VerifierTimeoutError",
    ):
        return "timeout"
    return "failed"


@contextmanager
def evaluation_phase(folder):
    """Observe one scoring batch, independent of how many candidates it grades."""
    event = {"started_at": datetime.now(UTC).isoformat()}
    _write(folder, "evaluation", dict(event, status="running"))
    start = time.perf_counter()
    try:
        yield
    except BaseException as exc:
        _write(
            folder,
            "evaluation",
            dict(event, status=_failure(exc), finished_at=datetime.now(UTC).isoformat()),
        )
        raise
    _write(
        folder,
        "evaluation",
        dict(
            event,
            status="succeeded",
            elapsed=time.perf_counter() - start,
            finished_at=datetime.now(UTC).isoformat(),
        ),
    )


def observe_evaluator(evaluator, folder, count):
    signature = _signature(evaluator, "evaluate", "k", "n", "original_dataset")
    if not signature:
        return
    original = evaluator.evaluate

    @wraps(original)
    def evaluate(*args, **kwargs):
        matched = False
        with suppress(Exception):
            fields = signature.bind(*args, **kwargs).arguments
            matched = fields["n"] == 1 and len(fields["original_dataset"]) == count == len(
                kwargs["predictions"]
            )
        if not matched:
            return original(*args, **kwargs)
        with evaluation_phase(folder):
            return original(*args, **kwargs)

    evaluator.evaluate = evaluate


def observe_harbor(trial, folder, aliases, *, pier=False):
    # The two pinned CLIs have different Trial APIs. Observe only the outer
    # single-task methods, not verifier retries or individual multi-step calls.
    phases = (
        {"_execute_agent": "inference", "_run_verification": "judging"}
        if pier
        else {
            "_run_agent_phase": "inference",
            "_run_shared_verifier": "judging",
            "_run_separate_verifier": "judging",
        }
    )

    def wrap(original, phase):
        @wraps(original)
        async def observe(*args, **kwargs):
            event = None
            with suppress(Exception):
                task = getattr(args[0], "_task" if pier else "task", None)
                case = aliases.get(getattr(task, "name", None))
                config = getattr(args[0], "config", None)
                name = getattr(config, "trial_name", None)
                if (
                    case is not None
                    and name
                    and kwargs.get("step_cfg") is None
                    and not (pier and getattr(task, "has_steps", False))
                ):
                    key = hashlib.sha256(json.dumps([phase, case, name]).encode()).hexdigest()
                    event = {
                        "phase": phase,
                        "started_at": datetime.now(UTC).isoformat(),
                        "sample_id": case,
                        "trial": hashlib.sha256(name.encode()).hexdigest(),
                        "judge": getattr(getattr(config, "verifier", None), "disable", None)
                        is False,
                    }
                    _write(folder, key, dict(event, status="running"))
            if event is None:
                return await original(*args, **kwargs)
            status = "succeeded"
            try:
                return await original(*args, **kwargs)
            except BaseException as exc:
                status = _failure(exc)
                raise
            finally:
                with suppress(Exception):
                    _write(
                        folder,
                        key,
                        dict(event, status=status, finished_at=datetime.now(UTC).isoformat()),
                    )

        return observe

    for attr, phase in phases.items():
        if _signature(trial, attr, asynchronous=True):
            setattr(trial, attr, wrap(getattr(trial, attr), phase))


def _read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        return {}
    value = json.loads(path.read_bytes())
    return value if isinstance(value, dict) else {}


def _status(events, expected):
    if len(events) != expected:
        return "running"
    return next(
        (s for s in ("timeout", "failed", "cancelled") if any(e["status"] == s for e in events)),
        "succeeded",
    )


def llm_stages(folder, stages, found):
    inference = stages["inference"]
    ids = inference["planned_ids"]
    if found or any(
        (Path(folder) / "sample-dispatch" / key).is_file() for key in ids if key.isdigit()
    ):
        inference["status"] = _status(inference["events"], len(ids))
        windows = [row.get("ae_inference_window") for row, _ in found.values()]
        if set(found) == set(ids) and all(isinstance(w, dict) for w in windows):
            _phase_window(inference, windows)
    if not ids or set(found) != set(ids) or not all(v[0]["success"] for v in found.values()):
        return
    evaluation = _read(Path(folder) / "phase-progress" / "evaluation")
    if evaluation:
        phase = stages.setdefault("judging", {"events": []})
        status = evaluation["status"]
        phase.update(planned_ids=ids, status=status)
        _phase_window(phase, [evaluation])
        # A failed batch cannot identify which individual cases failed.
        if len(ids) == 1 and status in ("failed", "timeout", "cancelled") and not phase["events"]:
            phase["events"].append({"sample_id": ids[0], "status": status})


def singleton_timing(folder, result, stages):
    phase = stages.get("judging", {})
    cases = result.get("cases") or []
    if (
        len(cases) != 1
        or phase.get("status") != "succeeded"
        or len(phase.get("planned_ids", [])) != 1
    ):
        return
    case = cases[0]
    if phase.get("events") != [{"sample_id": str(case["case_id"]), "status": "succeeded"}]:
        return
    evaluation = _read(Path(folder) / "phase-progress" / "evaluation")
    elapsed = evaluation.get("elapsed")
    if type(elapsed) in (float, int) and 0 <= elapsed < 1e12:
        case.setdefault("process", {}).setdefault("judging_seconds", elapsed)


def _phase_window(stage, entries):
    """Preserve even short-lived phases after the running snapshot is overwritten."""
    if entries and all(isinstance(e.get("started_at"), str) for e in entries):
        stage["started_at"] = min(e["started_at"] for e in entries)
        if stage["status"] != "running" and all(
            isinstance(e.get("finished_at"), str) for e in entries
        ):
            stage["finished_at"] = max(e["finished_at"] for e in entries)


def harbor_stages(folder, ids, attempts):
    if not ids or type(attempts) is not int or attempts < 1:
        return {}
    batches = {"inference": {}, "judging": {}}
    enabled = set()
    allowed = set(ids)
    for path in (Path(folder) / "phase-progress").glob("?" * 64):
        entry = _read(path)
        case = entry.get("sample_id")
        if case not in allowed or entry.get("phase") not in batches:
            continue
        if entry.get("judge"):
            enabled.add(case)
        batches[entry["phase"]].setdefault(case, {})[entry["trial"]] = entry
    if not any(batches.values()):
        return {}
    stages = {}
    for phase, rows in batches.items():
        planned = phase == "inference" or allowed == enabled
        if not rows and not planned:
            continue
        events = []
        for case, trials in rows.items():
            values = list(trials.values())
            if len(values) == attempts and all(v["status"] != "running" for v in values):
                events.append({"sample_id": case, "status": _status(values, attempts)})
        stage = {"events": sorted(events, key=lambda e: e["sample_id"])}
        if planned:
            stage["planned_ids"] = ids
        stage["status"] = _status(events, len(ids)) if rows else "waiting"
        _phase_window(stage, [e for trials in rows.values() for e in trials.values()])
        stages[phase] = stage
    return stages


def observe_completions(provider, folder):
    """Time synchronous, non-streaming Mini-SWE-Agent API calls only."""
    original = provider.completion

    @wraps(original)
    def timed(*args, **kwargs):
        start = time.perf_counter()
        response = original(*args, **kwargs)
        elapsed = time.perf_counter() - start
        with suppress(Exception):
            rid = response.get("id")
            if isinstance(rid, str) and rid and not kwargs.get("stream"):
                key = "call-" + hashlib.sha256(rid.encode()).hexdigest()
                root = Path(folder) / "phase-progress"
                root.mkdir(exist_ok=True, mode=0o700)
                try:
                    with (root / key).open("x") as f:
                        json.dump({"seconds": elapsed}, f)
                except FileExistsError:
                    _write(folder, key, {"ambiguous": True})
        return response

    provider.completion = timed


def attach_timings(folder, result):
    for case in result.get("cases", []):
        proc = case.get("process") or {}
        steps = proc.get("iterations") or []
        if not steps or not proc.get("iterations_complete"):
            continue
        for step in steps:
            key = step.get("generation_sha256")
            if (
                isinstance(key, str)
                and len(key) == 64
                and all(c in "0123456789abcdef" for c in key)
            ):
                elapsed = _read(Path(folder) / "phase-progress" / ("call-" + key)).get("seconds")
                if type(elapsed) in (float, int) and 0 <= elapsed < 1e12:
                    step.setdefault("inference_seconds", elapsed)
        if all(type(s.get("inference_seconds")) in (int, float) for s in steps):
            proc.setdefault("inference_seconds", sum(s["inference_seconds"] for s in steps))
