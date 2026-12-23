"""Recover only authenticated, unambiguous prediction observations."""

import hashlib
import json
from collections import defaultdict
from pathlib import PurePosixPath

from autoeval.reporting.automation_backfill import INVALID, _read_file
from autoeval_runtime.mini_events import LIMIT, combine, parse_mini, require
from autoeval_runtime.native_predictions import prediction_process, records
from autoeval_runtime.process_counts import number


def trial_index(report, jobs, read):
    candidates = defaultdict(list)
    for job in jobs:
        try:
            child = job.collection_key.removeprefix("job-outputs:")
            prefix = f"job-outputs/{report.run_id}/{child}"
            require(job.run_id == report.run_id and job.created_at <= report.created_at)
            require(job.object_key == f"{prefix}/{job.sha256}.json")
            doc = read(job)
            require(doc["child_id"] == child and doc["run_id"] == str(report.run_id))
            for entry in doc["files"]:
                path = PurePosixPath(entry["path"])
                if (
                    path.parts[-2:] == ("agent", "mini-swe-agent.trajectory.json")
                    and len(path.parts) >= 3
                    and ".." not in path.parts
                    and not path.is_absolute()
                ):
                    folder = path.parent
                    peers = [
                        e for e in doc["files"] if e["path"] == str(folder / "trajectory.json")
                    ]
                    candidates[folder.parent.name].append((prefix, entry, peers, job.sha256))
        except INVALID:
            continue
    return candidates


def mini_case(store, case, candidates, proofs, binding):
    name = case.get("trial_name") or case.get("trial_dir")
    try:
        ((prefix, entry, peers, sha),) = candidates.get(name, [])
        files = case["harbor_artifact"]["files"]
        native = json.loads(files["result.json"])
        require(native["trial_name"] == name and native["finished_at"] == case["finished_at"])
        require(native["task_name"] in (case["case_id"], "datacurve/" + case["case_id"]))
        if "agent/trajectory.json" in files:
            trajectory = json.loads(files["agent/trajectory.json"])
        else:
            (peer,) = peers
            trajectory = json.loads(_read_file(store, prefix, peer))
        proc = parse_mini(
            _read_file(store, prefix, entry, LIMIT), trajectory, binding, recover=True
        )
        prior = case.get("process") or {}
        if prior.get("events_sha256"):
            require(prior["events_sha256"] in (proc["events_sha256"], entry.get("original_sha256")))
        updated = combine(case, proc)
        proofs.append(
            {
                "sample_id": case["case_id"],
                "attempt": case["attempt"],
                "manifest_sha256": sha,
                "events_sha256": proc["events_sha256"],
                "verification": proc["rule_version"],
            }
        )
        return dict(case, **updated)
    except INVALID:
        return case


def prediction_index(artifacts, read, binding, remote):
    found = {}
    for art in artifacts:
        try:
            payload = read(art)
            require(payload["run_id"] == str(art.run_id))
            for f in payload["files"]:
                if "predictions/" not in f["path"] or not f["path"].endswith((".jsonl", ".json")):
                    continue
                require(hashlib.sha256(f["content"].encode()).hexdigest() == f["sha256"])
                for item in records(f["content"]):
                    if (
                        not item.get("uuid")
                        or "prediction" not in item
                        or type(item.get("success")) is not bool
                    ):
                        continue
                    ident = str(item["id"])
                    mapping = (payload.get("contract") or {}).get("slice_index_to_tool_id")
                    if mapping is not None:
                        ident = mapping.get(ident)
                    key = (
                        item["data_abbr"],
                        ident,
                        item.get("start_time"),
                        item.get("end_time"),
                        item["success"],
                    )
                    proc = prediction_process(item, binding, remote)
                    usage = {k: number(item.get(k)) for k in ("input_tokens", "output_tokens")}
                    found[key] = None if key in found else (usage, proc)
        except INVALID:
            continue
    return found


def prediction_case(task, case, index):
    dataset = task["dataset"]
    params = task.get("compilation", {}).get("config", {}).get("params", {})
    abbr = (
        params.get("dataset_abbr")
        or task.get("dataset_abbr")
        or {"GPQA": "GPQA_diamond", "MMMU-Pro": "mmmu_pro"}.get(dataset, dataset)
    )
    sample = next((s for s in task["samples"] if s["sample_id"] == case["case_id"]), {})
    identifier = str(sample.get("tool_case_id", case["case_id"]))
    key = (
        abbr,
        identifier,
        case.get("started_at"),
        case.get("finished_at"),
        case.get("status") == "success",
    )
    obs = index.get(key)
    if not obs or not (key[2] and key[3]):
        return case
    usage, obs = obs
    if any(case.get(k) is not None and case[k] != v for k, v in usage.items()):
        return case
    prior = case.get("process") or {}
    if any(
        prior.get(k) is not None and prior[k] != v
        for k, v in obs.items()
        if k not in ("generations", "inference_seconds", "judging_seconds")
    ):
        return case
    return dict(case, **usage, process={**obs, **prior})
