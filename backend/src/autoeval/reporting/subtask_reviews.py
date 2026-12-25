"""报告子任务级历史审核状态读写。"""

CANONICAL_DATASETS = {
    "GPQA": "GPQA-Diamond",
    "GPQA-Diamond": "GPQA-Diamond",
    "GPQA_Diamond": "GPQA-Diamond",
    "GPQA_diamond": "GPQA-Diamond",
    "gpqa-diamond": "GPQA-Diamond",
    "gpqa_diamond": "GPQA-Diamond",
    "gpqa": "GPQA-Diamond",
    "MMMU-Pro": "MMMU-Pro",
    "MMMU_Pro": "MMMU-Pro",
    "MMMU_pro": "MMMU-Pro",
    "mmmu_pro": "MMMU-Pro",
    "DeepSWE": "DeepSWE",
    "deepswe": "DeepSWE",
    "AutomationBench": "AutomationBench",
    "automation_bench": "AutomationBench",
}
HISTORY_REVIEW_STATUSES = ("approved", "pending")
REVIEW_STATUSES = ("pending", "approved", "revoked")


def canonical_dataset_name(value):
    text = str(value or "").strip()
    return CANONICAL_DATASETS.get(text, text)


def review_key(dataset_key, repeat_index=1):
    return f"{canonical_dataset_name(dataset_key)}::{int(repeat_index or 1)}"


def section_repeat(section, task=None):
    value = section.get("repeat_index")
    if value is None and isinstance(task, dict):
        value = task.get("repeat_index")
    try:
        return max(1, int(value or 1))
    except (TypeError, ValueError):
        return 1


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def subtask_review_data(report, dataset_key, repeat_index=1):
    entries = getattr(report, "subtask_reviews", None)
    entries = entries if isinstance(entries, dict) else {}
    key = review_key(dataset_key, repeat_index)
    entry = entries.get(key)
    if isinstance(entry, dict):
        return {
            "review_status": entry.get("review_status", "pending"),
            "reviewed_by": entry.get("reviewed_by"),
            "reviewed_at": entry.get("reviewed_at"),
            "review_note": entry.get("review_note"),
            "source": "subtask",
        }
    # 兼容历史报告：没有子任务记录时沿用报告级审核字段
    return {
        "review_status": getattr(report, "review_status", "pending") or "pending",
        "reviewed_by": getattr(report, "reviewed_by", None),
        "reviewed_at": _iso(getattr(report, "reviewed_at", None)),
        "review_note": getattr(report, "review_note", None),
        "source": "report",
    }


def subtask_review_status(report, dataset_key, repeat_index=1):
    return subtask_review_data(report, dataset_key, repeat_index)["review_status"]


def aggregate_review_status(statuses):
    values = list(statuses)
    if not values:
        return "pending"
    if all(status == "approved" for status in values):
        return "approved"
    if all(status == "revoked" for status in values):
        return "revoked"
    return "pending"


def apply_subtask_review(report, targets, target_key, *, decision, actor, note, occurred_at):
    """写入单个子任务审核状态；首次局部审核时快照其他子任务的原有效状态。"""
    entries = dict(getattr(report, "subtask_reviews", None) or {})
    previous_status = getattr(report, "review_status", "pending") or "pending"
    previous_by = getattr(report, "reviewed_by", None)
    previous_at = _iso(getattr(report, "reviewed_at", None))
    previous_note = getattr(report, "review_note", None)
    known_targets = list(dict.fromkeys([*targets, target_key]))
    for key in known_targets:
        if key in entries:
            continue
        dataset_key, repeat = key.rsplit("::", 1)
        entries[key] = {
            "review_status": previous_status,
            "reviewed_by": previous_by,
            "reviewed_at": previous_at,
            "review_note": previous_note,
            "source": "report_fallback",
            "dataset_key": dataset_key,
            "repeat_index": int(repeat),
        }
    dataset_key, repeat = target_key.rsplit("::", 1)
    status = "approved" if decision == "approve" else "revoked"
    entry = {
        "review_status": status,
        "reviewed_by": actor,
        "reviewed_at": _iso(occurred_at),
        "review_note": note,
        "source": "subtask",
        "dataset_key": dataset_key,
        "repeat_index": int(repeat),
    }
    entries[target_key] = entry
    report.subtask_reviews = entries
    report.review_status = aggregate_review_status(
        entries.get(key, {}).get("review_status", previous_status)
        for key in known_targets
    )
    report.reviewed_by = actor
    report.reviewed_at = occurred_at
    report.review_note = note
    return entry


def subtask_review_entries(report):
    entries = getattr(report, "subtask_reviews", None)
    if not isinstance(entries, dict):
        return []
    rows = []
    for key, entry in sorted(entries.items()):
        if not isinstance(entry, dict):
            continue
        dataset_key, _, repeat = key.partition("::")
        rows.append(
            {
                "dataset_key": entry.get("dataset_key") or dataset_key,
                "repeat_index": entry.get("repeat_index")
                or int(repeat or 1),
                **{k: v for k, v in entry.items() if k not in {"dataset_key", "repeat_index"}},
            }
        )
    return rows
