"""Recover only authenticated, unambiguous prediction observations."""

import hashlib
import json
from collections import defaultdict
from contextlib import closing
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


def _workspace_pair(store, prefix, job, entry, peer, case):
    """Read only the two sealed Pier files for a trial with a permission failure."""
    from autoeval.evaluation.workspace_archive import load_index
    from autoeval_runtime.automation_events import SHA

    require(prefix == f"job-outputs/{job.run_id}/{job.id}")
    require(job.payload["compilation"]["config"]["subcommand"] == "pier_agent")
    require(job.payload["dataset"] == case["dataset"])
    require(any(s["sample_id"] == case["case_id"] for s in job.payload["samples"]))
    index = load_index(store.settings, job.run_id, job)
    require(index["payload"] == job.payload)

    def read(item, name):
        require(item["state"] == "protected" and set(item) == {"path", "size", "state"})
        path = PurePosixPath(item["path"])
        require(path.parts[:1] == ("output",) and ".." not in path.parts)
        require(path.parts[-3:] == (case["trial_name"], "agent", name))
        info = index["files"][item["path"]]
        digest = info["sha256"]
        require(SHA.fullmatch(digest) and 0 < item["size"] == info["size"] <= LIMIT)
        key = f"workspaces/{job.run_id}/{job.id}/{digest}"
        with closing(
            store.client.get_object(Bucket=store.settings.s3_bucket, Key=key)["Body"]
        ) as f:
            raw = f.read(LIMIT + 1)
        require(len(raw) == info["size"] and hashlib.sha256(raw).hexdigest() == digest)
        return raw

    return read(entry, "mini-swe-agent.trajectory.json"), json.loads(read(peer, "trajectory.json"))


def mini_case(store, case, candidates, proofs, binding, *, workspaces=None):
    name = case.get("trial_name") or case.get("trial_dir")
    try:
        ((prefix, entry, peers, sha),) = candidates.get(name, [])
        files = case["harbor_artifact"]["files"]
        native = json.loads(files["result.json"])
        require(native["trial_name"] == name and native["finished_at"] == case["finished_at"])
        require(native["task_name"] in (case["case_id"], "datacurve/" + case["case_id"]))
        workspace = {}
        if workspaces and entry.get("state") == "protected":
            require(
                case["exception_type"]
                == native["exception_info"]["exception_type"]
                == "PermissionError"
            )
            (peer,) = peers
            job = workspaces[prefix.rsplit("/", 1)[1]]
            raw, trajectory = _workspace_pair(store, prefix, job, entry, peer, case)
            workspace["workspace_sha256"] = job.workspace_sha256
        else:
            raw = _read_file(store, prefix, entry, LIMIT)
            if "agent/trajectory.json" in files:
                trajectory = json.loads(files["agent/trajectory.json"])
            else:
                (peer,) = peers
                trajectory = json.loads(_read_file(store, prefix, peer))
        proc = parse_mini(raw, trajectory, binding, recover=not workspace)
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
                **workspace,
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
                    contract = payload.get("contract") or {}
                    found[key] = None if key in found else (usage, proc, contract)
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
    if not obs:
        return case
    usage, obs, contract = obs
    if not (key[2] and key[3]):
        # Some AISBench releases omit both timestamps. Only accept a unique
        # dispatch with the same frozen IDs, two native counts and request timer.
        seconds = obs.get("inference_seconds")
        if not (
            key[2:4] == (None, None)
            and key[4]
            and case.get("attempt") == 1
            and sample
            and contract.get("dataset") == dataset
            and contract.get("dataset_abbr") == abbr
            and params.get("abbr")
            and contract.get("model_abbr") == params["abbr"]
            and isinstance(contract.get("case_ids"), list)
            and identifier in contract["case_ids"]
            and isinstance(contract.get("sample_ids"), dict)
            and contract["sample_ids"].get(identifier) == case["case_id"]
            and seconds
            and seconds == (case.get("process") or {}).get("inference_seconds")
            and all(v is not None and case.get(k) == v for k, v in usage.items())
        ):
            return case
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
