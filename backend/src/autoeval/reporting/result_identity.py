"""Allowed tool dataset names derived only from frozen compilation inputs."""

import copy
import json
import math
import re
from pathlib import PurePosixPath

DEEPSWE_APPLY_FAILED = "DEEPSWE_VERIFIER_APPLY_FAILED"


def deepswe_apply_failed(case):
    """Look for an explicit verifier marker in the scoring files attached to this trial."""
    artifact = case.get("harbor_artifact")
    files = artifact.get("files") if isinstance(artifact, dict) else None
    if not isinstance(files, dict):
        return False
    for path in ("verifier/reward.json", "result.json"):
        content = files.get(path)
        if not isinstance(content, str):
            continue
        try:
            reward = json.loads(content)
        except ValueError:
            continue
        if path == "result.json" and isinstance(reward, dict):
            verifier = reward.get("verifier_result")
            reward = verifier.get("rewards") if isinstance(verifier, dict) else None
        if isinstance(reward, dict) and reward.get("apply_failed") == 1:
            return True
    return False


def allowed_result_datasets(dataset, config):
    params = config["params"]
    aliases = {"GPQA": "GPQA_diamond", "MMMU-Pro": "mmmu_pro", "DeepSWE": "harbor_deepswe-v1.1"}
    names = {
        dataset,
        aliases.get(dataset),
        params.get("dataset_abbr"),
        *(params.get("datasets") or []),
    }
    if config.get("subcommand") == "harbor_agent" and not params.get("dataset_abbr"):
        source = params.get("dataset_name_version")
        base = (
            str(source).split("@", 1)[0].rsplit("/", 1)[-1]
            if source
            else PurePosixPath(str(params.get("path", "agent")).rstrip("/")).name
        )
        base = re.sub(r"[^0-9A-Za-z_.-]+", "_", base).strip("_") or "agent"
        names.add("harbor_" + base)
    return names - {None}


def result_case_aliases(dataset, samples):
    """Harbor filters local directory IDs, but the official adapter names results.

    Only the pinned benchmark namespaces are accepted; arbitrary prefixes
    and unknown sample IDs remain invalid.
    """
    aliases = {s["tool_case_id"]: s["sample_id"] for s in samples}
    # Pier 用 trial 目录名 ``<task>__<随机>`` 汇总结果：任务名按 ``name[:32].rstrip("_-")`` 截断；
    # 仅当截断结果能唯一对应一个样本时补别名，避免碰撞误映射。
    prefixes: dict[str, set[str]] = {}
    for sample in samples:
        for key in (sample["sample_id"], sample["tool_case_id"]):
            if len(key) > 32:
                short = key[:32]
                prefixes.setdefault(short, set()).add(sample["sample_id"])
                prefixes.setdefault(short.rstrip("_-"), set()).add(sample["sample_id"])
    for prefix, targets in prefixes.items():
        if len(targets) == 1:
            aliases.setdefault(prefix, next(iter(targets)))
    namespace = {"AutomationBench": "automationbench/", "DeepSWE": "datacurve/"}.get(dataset)
    if namespace:
        for sample in samples:
            native = sample["tool_case_id"]
            if not native.startswith(namespace):
                aliases[namespace + native] = sample["sample_id"]
                if len(native) > 32:
                    for short in (native[:32], native[:32].rstrip("_-")):
                        targets = prefixes.get(short)
                        if targets and len(targets) == 1:
                            aliases.setdefault(namespace + short, next(iter(targets)))
    return aliases


def normalize_result_identities(result, dataset, config, samples):
    value = copy.deepcopy(result)
    allowed = allowed_result_datasets(dataset, config)
    aliases = result_case_aliases(dataset, samples)
    sample_ids = {s["sample_id"] for s in samples}
    if not isinstance(value.get("cases"), list):
        raise ValueError("Invalid result cases")  # noqa: TRY004 - result validation contract
    selection = value.get("best_of_n")
    if isinstance(selection, dict) and isinstance(selection.get("samples"), dict):
        groups = selection["samples"]
        mapped = {aliases.get(key, key): group for key, group in groups.items()}
        # Missing groups reduce coverage. Unknown or colliding IDs invalidate the evidence.
        if mapped and len(groups) == len(mapped) and mapped.keys() <= sample_ids:
            selection["samples"] = mapped
        else:
            value.pop("best_of_n", None)
    pier = config.get("subcommand") == "pier_agent"
    recovered_score = False
    for index, case in enumerate(value["cases"]):
        if not isinstance(case, dict):
            raise ValueError("Invalid result case")  # noqa: TRY004 - result validation contract
        reported = case.get("dataset")
        # Harbor's per-trial contract omits dataset; the child input fixes it.
        if reported is not None and reported not in allowed:
            raise ValueError(f"Unexpected result dataset at cases[{index}].dataset")
        identifier = case.get("case_id")
        if not isinstance(identifier, str):
            raise ValueError(f"Invalid result sample at cases[{index}].case_id")  # noqa: TRY004
        if identifier in aliases:
            case["case_id"] = aliases[identifier]
        elif identifier not in sample_ids:
            raise ValueError(f"Unexpected result sample at cases[{index}].case_id")
        case["dataset"] = dataset
        if dataset == "AutomationBench" and case.get("status") == "success":
            missing_score = case.get("score") is None
            apply_automationbench_accuracy(case, pier=pier)
            recovered_score |= missing_score and case.get("score") is not None
    if recovered_score:
        # The adapter aggregate was computed without these named metrics. Preserve
        # it as provenance, rather than publishing its placeholder as a grade.
        value["upstream_adapter_total_score"] = value.get("total_score")
        value["total_score"] = None
        value["score_source"] = (
            "pier_native_verifier_accuracy" if pier else "harbor_native_verifier_accuracy"
        )
    return value


def apply_automationbench_accuracy(case, *, pier=False):
    """Recover the official named metric only when both native files agree.

    The original adapter output is archived separately by the caller. Do not
    infer a grade from execution success, a missing verifier, or other metrics.
    """
    if case.get("score") is not None:
        return
    files = (case.get("harbor_artifact") or {}).get("files", {})
    if "verifier/reward.json" not in files or "result.json" not in files:
        return
    try:
        reward = json.loads(files["verifier/reward.json"])
        native = json.loads(files["result.json"])
        accuracy = reward.get("accuracy")
        confirmed = (native.get("verifier_result") or {}).get("rewards", {}).get("accuracy")
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("Invalid native AutomationBench score") from exc
    if accuracy is None and confirmed is None:
        return
    if (
        type(accuracy) not in {int, float}
        or not math.isfinite(accuracy)
        or not 0 <= accuracy <= 1
        or type(confirmed) not in {int, float}
        or accuracy != confirmed
        or native.get("exception_info")
    ):
        raise ValueError("Native AutomationBench score evidence conflicts")
    case["score"] = accuracy
    case["score_name"] = "accuracy"
    case["score_source"] = "pier_native_verifier" if pier else "harbor_native_verifier"


def recover_cancelled_harbor_cases(task, trials, dispatch=None):
    """Use the pinned adaptor's trial-directory ordering for complete attempt groups."""
    if task["dataset"] not in {"AutomationBench", "DeepSWE"}:
        return None
    aliases = result_case_aliases(task["dataset"], task["samples"])
    dispatched = {}
    for entry in (dispatch or {}).get("trials", []):
        sample_id = aliases.get(entry["tool_case_id"])
        if sample_id is not None:
            dispatched.setdefault(sample_id, set()).add(entry["trial_name"])
    pier = task.get("compilation", {}).get("config", {}).get("subcommand") == "pier_agent"
    groups = {}
    for artifact in trials:
        try:
            native = json.loads(artifact["files"]["result.json"])
            sample_id = aliases.get(native["task_name"])
            if (
                sample_id is None
                or native["trial_name"] != artifact["trial_name"]
                or not native.get("finished_at")
            ):
                continue
            groups.setdefault(sample_id, []).append(
                {
                    "case_id": sample_id,
                    "attempt": 1,
                    "status": "success",
                    "score": None,
                    "trial_name": native["trial_name"],
                    "trial_dir": native["trial_name"],
                    "finished_at": native["finished_at"],
                    "harbor_artifact": artifact,
                    "native": native,
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    cases = []
    for sample_id, group in groups.items():
        names = {case["trial_name"] for case in group}
        if len(names) != len(group) or len(group) != task["attempts"]:
            continue
        if dispatch is not None and names != dispatched.get(sample_id):
            continue
        if dispatch is None and task["attempts"] != 1:
            continue
        scored = []
        for attempt, case in enumerate(sorted(group, key=lambda value: value["trial_name"]), 1):
            native = case.pop("native")
            artifact = case["harbor_artifact"]
            for field in ("input_tokens", "output_tokens", "process"):
                if field in artifact:
                    case[field] = artifact[field]
            case["attempt"] = attempt
            if native.get("exception_info"):
                case["status"] = "failed"
            elif task["dataset"] == "AutomationBench":
                try:
                    apply_automationbench_accuracy(case, pier=pier)
                except ValueError:
                    break
                if case["score"] is None:
                    break
            else:
                verifier = native.get("verifier_result")
                rewards = verifier.get("rewards") if isinstance(verifier, dict) else None
                score = rewards.get("reward") if isinstance(rewards, dict) else None
                if type(score) not in (int, float) or not math.isfinite(score):
                    break
                case["score"] = score
            scored.append(case)
        if len(scored) == len(group):
            cases.extend(scored)
    if not cases:
        return None
    runner = "pier" if pier else "harbor"
    metric = "accuracy" if task["dataset"] == "AutomationBench" else "reward"
    return {
        "schema_version": 1,
        "tool": "pier" if pier else "ais_bench",
        "subcommand": "pier_agent" if pier else "harbor_agent",
        "case_count": len(cases),
        "cases": cases,
        "score_source": f"{runner}_native_verifier_{metric}",
    }
