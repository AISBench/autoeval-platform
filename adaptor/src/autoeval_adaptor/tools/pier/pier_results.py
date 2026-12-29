"""Pier job/trial 产物到统一结果的解析。

Pier 的目录布局（与 Harbor 同源）::

    <work_dir>/<timestamp>/jobs/<job-name>/
        result.json                     job 级统计（含 metrics[].reward）
        <task>__<id>/result.json        trial 级 reward 与 token
        <task>__<id>/verifier/          reward.json / ctrf.json
        <task>__<id>/agent/             mini-swe-agent 轨迹
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from ..base import PreparedRun

SCHEMA_VERSION = 1
CANCELLED_ERROR_TYPE = "CancelledError"

_SUMMARY_KEYS = (
    "n_completed_trials",
    "n_errored_trials",
    "n_cancelled_trials",
    "n_retries",
    "n_trials",
    "n_errors",
)


def collect_pier_results(prepared: PreparedRun, output_dir: Path) -> dict:
    """从 Pier 时间戳目录提取统一结果。"""
    work_dir = Path(output_dir)
    jobs_dir = work_dir / "jobs" if (work_dir / "jobs").is_dir() else work_dir
    job_dir = _select_job(jobs_dir, prepared.summary.get("job_name"))

    job_result = _read_json(job_dir / "result.json") if job_dir else None
    trials = _collect_cases(job_dir) if job_dir is not None else []

    total_score = _score_from_job(job_result)
    score_source = "pier_job_result" if total_score is not None else None
    if total_score is None and trials:
        total_score = _score_from_trials(trials)
        score_source = "trials"

    return {
        "schema_version": SCHEMA_VERSION,
        "tool": prepared.tool,
        "subcommand": prepared.subcommand,
        "total_score": total_score,
        "score_source": score_source,
        "case_count": len(trials),
        "summary": _build_summary(job_result),
        "cases": trials,
        "source": {
            "job_dir": str(job_dir) if job_dir is not None else None,
            "job_result": (
                str(job_dir / "result.json")
                if job_dir is not None and (job_dir / "result.json").is_file()
                else None
            ),
        },
    }


def _select_job(jobs_dir: Path, job_name) -> Path | None:
    if not jobs_dir.is_dir():
        return None
    if job_name:
        candidate = jobs_dir / str(job_name)
        if candidate.is_dir():
            return candidate
    candidates = [path for path in jobs_dir.iterdir() if path.is_dir()]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def _collect_cases(job_dir: Path) -> list[dict]:
    trial_dirs = sorted(_trial_dirs(job_dir))
    attempts: dict[str, int] = {}
    cases: list[dict] = []
    for trial_dir in trial_dirs:
        result = _read_json(trial_dir / "result.json")
        case_id = _case_id(trial_dir, result)
        attempt = attempts.get(case_id, 0) + 1
        attempts[case_id] = attempt
        cases.append(_build_case(trial_dir, result, case_id, attempt))
    return cases


def _trial_dirs(job_dir: Path) -> set[Path]:
    return {
        path
        for path in job_dir.iterdir()
        if path.is_dir() and (path / "result.json").is_file()
    }


def _build_case(
    trial_dir: Path,
    result: dict | None,
    case_id: str,
    attempt: int,
) -> dict:
    if result is None:
        return {
            "case_id": case_id,
            "trial_name": trial_dir.name,
            "trial_dir": trial_dir.name,
            "attempt": attempt,
            "status": "other",
            "score": None,
            "started_at": None,
            "finished_at": None,
            "duration_sec": None,
            "input_tokens": None,
            "output_tokens": None,
            "exception_type": None,
            "exception_message": None,
        }

    exception_info = result.get("exception_info")
    started_at = result.get("started_at")
    finished_at = result.get("finished_at")
    input_tokens, output_tokens = _tokens_from_result(result)

    return {
        "case_id": case_id,
        "trial_name": result.get("trial_name") or trial_dir.name,
        "trial_dir": trial_dir.name,
        "attempt": attempt,
        "status": _case_status(exception_info),
        "score": _score_from_result(result),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_sec": _duration_sec(started_at, finished_at),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "exception_type": (
            exception_info.get("exception_type")
            if isinstance(exception_info, dict)
            else None
        ),
        "exception_message": (
            exception_info.get("exception_message")
            if isinstance(exception_info, dict)
            else None
        ),
    }


def _case_id(trial_dir: Path, result: dict | None) -> str:
    """优先使用 trial 结果里的完整任务名；目录名会在长任务名时被截断。"""
    if result is not None:
        task_name = result.get("task_name")
        if isinstance(task_name, str) and task_name:
            if "/" in task_name:
                return task_name.split("/", 1)[1]
            return task_name.split("__", 1)[0] if "__" in task_name else task_name
    return trial_dir.name.split("__", 1)[0]


def _case_status(exception_info: object) -> str:
    if exception_info is None:
        return "success"
    if isinstance(exception_info, dict):
        if exception_info.get("exception_type") == CANCELLED_ERROR_TYPE:
            return "other"
    return "failed"


def _score_from_result(result: dict) -> float | None:
    verifier = result.get("verifier_result")
    if not isinstance(verifier, dict):
        return None
    rewards = verifier.get("rewards")
    if not isinstance(rewards, dict):
        return None
    return _as_float(rewards.get("reward"))


def _score_from_job(job_result: dict | None) -> float | None:
    if not isinstance(job_result, dict):
        return None
    stats = job_result.get("stats")
    if isinstance(stats, dict):
        evals = stats.get("evals")
        if isinstance(evals, dict):
            for entry in evals.values():
                if not isinstance(entry, dict):
                    continue
                metrics = entry.get("metrics")
                if isinstance(metrics, list) and metrics:
                    last = metrics[-1]
                    if isinstance(last, dict):
                        score = _as_float(last.get("reward"))
                        if score is not None:
                            return round(score, 4)
    for key in ("avg_score", "reward", "pass_rate"):
        score = _as_float(job_result.get(key))
        if score is not None:
            return round(score, 4)
    return None


def _score_from_trials(trials: list[dict]) -> float | None:
    if not trials:
        return None
    values = []
    for case in trials:
        value = case.get("score")
        values.append(
            float(value)
            if isinstance(value, (int, float)) and not isinstance(value, bool)
            else 0.0
        )
    return round(sum(values) / len(values), 4)


def _build_summary(job_result: dict | None) -> dict:
    if not isinstance(job_result, dict):
        return {}
    stats = job_result.get("stats")
    if not isinstance(stats, dict):
        stats = job_result
    summary = {
        key: stats[key] for key in _SUMMARY_KEYS if stats.get(key) is not None
    }
    evals = stats.get("evals")
    if isinstance(evals, dict):
        summary["evals"] = sorted(str(key) for key in evals)
    return summary


def _tokens_from_result(result: dict) -> tuple[int | None, int | None]:
    contexts = []
    agent_result = result.get("agent_result")
    if isinstance(agent_result, dict):
        contexts.append(agent_result)
    step_results = result.get("step_results")
    if isinstance(step_results, list):
        for step in step_results:
            if isinstance(step, dict) and isinstance(step.get("agent_result"), dict):
                contexts.append(step["agent_result"])
    if not contexts:
        return None, None
    return (
        _token_sum(contexts, "n_input_tokens"),
        _token_sum(contexts, "n_output_tokens"),
    )


def _token_sum(contexts: list[dict], key: str) -> int:
    total = 0
    for context in contexts:
        value = context.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            total += int(value)
    return total


def _duration_sec(started_at: object, finished_at: object) -> float | None:
    if not started_at or not finished_at:
        return None
    try:
        start = _parse_iso(started_at)
        end = _parse_iso(finished_at)
        return round((end - start).total_seconds(), 3)
    except (TypeError, ValueError):
        return None


def _parse_iso(value: object) -> datetime:
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _as_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None
