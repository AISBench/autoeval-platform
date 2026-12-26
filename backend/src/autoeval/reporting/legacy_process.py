"""Read legacy execution evidence without changing the original scoring inputs."""

import hashlib
import json
from datetime import datetime

from autoeval.reporting.process_metrics import complete, number


def _trajectory(trajectory):
    steps = trajectory.get("steps") or []
    final = trajectory.get("final_metrics") or {}
    if not steps or final.get("total_steps") != len(steps) or trajectory.get("complete") is False:
        return {}
    rounds = []
    seen = set()
    for step in steps:
        if step["source"] != "agent":
            continue
        key = step.get("step_id")
        if type(key) not in (str, int) or str(key) in seen:
            return {}
        seen.add(str(key))
        metrics = step.get("metrics") or {}
        extra = metrics.get("extra") or {}
        details = extra.get("completion_tokens_details") or {}
        rounds.append(
            {
                "id": key,
                "input_tokens": number(metrics.get("prompt_tokens")),
                "output_tokens": number(metrics.get("completion_tokens")),
                "reasoning_tokens": number(
                    metrics.get("reasoning_tokens", details.get("reasoning_tokens"))
                ),
            }
        )
    reasoning = complete(r["reasoning_tokens"] for r in rounds)
    return {
        "iterations": rounds,
        "iterations_complete": bool(rounds),
        "reasoning_tokens": reasoning
        if reasoning is not None
        else number((final.get("extra") or {}).get("total_reasoning_tokens")),
    }


def legacy_harbor(case, dataset):
    """Old Harbor exporters summed missing counters to zero. Require native corroboration."""
    if case.get("process"):
        return case
    result = dict(case)
    for key in ("input_tokens", "output_tokens"):
        if result.get(key) == 0:
            result[key] = None
    artifact = case.get("harbor_artifact") or {}
    files = artifact.get("files") or {}
    if not files.get("result.json"):
        return result
    native = json.loads(files["result.json"])
    trial = case.get("trial_name") or case.get("trial_dir")
    sample = case["case_id"]
    prefix = {"DeepSWE": "datacurve/", "AutomationBench": "automationbench/"}.get(dataset, "")
    if (
        not trial
        or native.get("trial_name") != trial
        or artifact.get("trial_name", trial) != trial
        or native.get("task_name") not in {sample, prefix + sample}
        or native.get("finished_at") != case.get("finished_at")
    ):
        return result
    contexts = [
        v["agent_result"]
        for v in [native, *(native.get("step_results") or [])]
        if isinstance(v.get("agent_result"), dict)
    ]
    for key in ("input_tokens", "output_tokens"):
        count = complete(number(c.get("n_" + key)) for c in contexts)
        if count is not None:
            result[key] = count if result.get(key) in (None, count) else None
    proc = {}
    timing = native.get("verifier") or {}
    if timing.get("started_at") and timing.get("finished_at"):
        start, end = (datetime.fromisoformat(timing[k]) for k in ("started_at", "finished_at"))
        if start.tzinfo and end.tzinfo and end >= start:
            proc["judging_seconds"] = (end - start).total_seconds()
    trajectory = files.get("agent/trajectory.json") or files.get("trajectory.json")
    if trajectory:
        proc.update(_trajectory(json.loads(trajectory)))
    return dict(result, process=proc)


def archived_attempt(record, read):
    data = read(record)
    if data["schema_version"] == "case-evidence.v1":
        if data["attempt_id"] != str(record.id) or data["state"] != record.state:
            raise ValueError("Attempt identity mismatch")
        usage = data.get("usage") or {}
        process = {}
        if data.get("finish_reason"):
            process = {
                "generations": [{"id": record.attempt_no, "finish_reason": data["finish_reason"]}],
                "generations_complete": True,
            }
        return {
            "case_id": record.sample_id,
            "attempt": record.attempt_no,
            "status": "success" if record.state == "succeeded" else "failed",
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "process": process,
        }
    if (
        data["schema_version"] != "unified-case.v1"
        or data["dataset_key"] != record.dataset_key
        or data.get("repeat_index", 1) != record.repeat_index
        or data["sample_id"] != record.sample_id
        or data["attempt_no"] != record.attempt_no
        or data["raw"]["case_id"] != record.sample_id
        or data["raw"].get("dataset", record.dataset_key) != record.dataset_key
        or data["raw"]["status"] != ("success" if record.state == "succeeded" else "failed")
    ):
        raise ValueError("Case identity mismatch")
    return dict(data["raw"], attempt=record.attempt_no)


def legacy_section(frozen, body, records, read):
    """Bind single-dataset v1 records to the frozen GPQA manifest, never by position."""
    if not records:
        return
    datasets = {a.dataset_key for a in records}
    if len(datasets) != 1 or any(a.repeat_index != 1 for a in records):
        raise ValueError("Ambiguous v1 dataset")
    dataset = datasets.pop()
    if body["schema_version"] == "planned-report.v1":
        (task,) = frozen["inputs"]["tasks"]
        (section,) = body["datasets"]
        if task["dataset"] != dataset or section["dataset"] != dataset:
            raise ValueError("Wrong planned dataset")
    else:
        if dataset not in ("GPQA", "GPQA_diamond"):
            raise ValueError("Unexpected GPQA variant")
        task = {"dataset": dataset, "samples": frozen["samples"]}
    ids = [item["sample_id"] for item in task["samples"]]
    if dataset == "GPQA_diamond" and all(k.startswith("gpqa_diamond:") for k in ids):
        ids = [k.removeprefix("gpqa_diamond:") for k in ids]
        task = dict(task, samples=[{"sample_id": k} for k in ids])
    if (
        len(ids) != body["summary"]["expected_samples"]
        or len(set(ids)) != len(ids)
        or not {a.sample_id for a in records}.issubset(ids)
    ):
        raise ValueError("Wrong frozen samples")
    if "attempts" in body:
        expected = {(a["attempt_id"], a["sample_id"], a["state"]) for a in body["attempts"]}
        if expected != {(str(a.id), a.sample_id, a.state) for a in records}:
            raise ValueError("Wrong attempt group")
    if len(records) != body["summary"]["executed_attempts"]:
        raise ValueError("Incomplete legacy attempts")
    cases = [archived_attempt(a, read) for a in records]
    yield task, body["summary"], {"cases": cases, "subcommand": "llm_accuracy"}, []


def prediction_timings(artifacts, read):
    """Join native generate timings by identity AND exact execution observations."""
    timings = {}
    for artifact in artifacts:
        payload = read(artifact)
        if payload.get("run_id") != str(artifact.run_id):
            raise ValueError("Wrong native run")
        for file in payload.get("files", []):
            path = file.get("path", "")
            if "predictions/" not in path or not path.endswith(".jsonl"):
                continue
            content = file["content"]
            if hashlib.sha256(content.encode()).hexdigest() != file["sha256"]:
                raise ValueError("Wrong prediction digest")
            for line in content.split("\n"):
                if not line.strip():
                    continue
                item = json.loads(line)
                if (
                    not item.get("uuid")
                    or "prediction" not in item
                    or type(item.get("success")) is not bool
                ):
                    continue
                start, end = item.get("start_time"), item.get("end_time")
                if not start or not end:
                    continue
                a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
                if not a.tzinfo or not b.tzinfo or b < a:
                    continue
                key = (
                    item.get("data_abbr"),
                    str(item.get("id")),
                    start,
                    end,
                    item.get("input_tokens"),
                    item.get("output_tokens"),
                    item["success"],
                )
                timings[key] = None if key in timings else (b - a).total_seconds()
    return timings


def llm_timings(task, raw, timings):
    ids = {s["sample_id"]: str(s.get("tool_case_id", s["sample_id"])) for s in task["samples"]}
    dataset = task["dataset"]
    abbr = {"GPQA": "GPQA_diamond", "MMMU-Pro": "mmmu_pro"}.get(dataset, dataset)
    cases = []
    for case in raw["cases"]:
        key = (
            abbr,
            ids[case["case_id"]],
            case.get("started_at"),
            case.get("finished_at"),
            case.get("input_tokens"),
            case.get("output_tokens"),
            case.get("status") == "success",
        )
        if (
            timings.get(key) is not None
            and (case.get("process") or {}).get("inference_seconds") is None
        ):
            case = dict(
                case, process={**(case.get("process") or {}), "inference_seconds": timings[key]}
            )
        cases.append(case)
    return dict(raw, cases=cases)
