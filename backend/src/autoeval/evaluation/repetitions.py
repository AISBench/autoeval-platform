"""Identity of a planned measurement, independent of retries and native attempts."""

import copy


def repetition_fields(item):
    if item.get("repeat_count", 1) > 1:
        return {"repeat_index": item["repeat_index"], "repeat_count": item["repeat_count"]}
    return {}


def section_key(item):
    """Internal projection key. Historical and single measurements keep their dataset key."""
    name = item.get("dataset_key") or item["dataset"]
    index = item.get("repeat_index", 1)
    return name if index == 1 else f"{name}#{index}"


def record_key(row):
    return section_key(
        {"dataset_key": row.dataset_key, "repeat_index": getattr(row, "repeat_index", 1) or 1}
    )


def expand_tasks(tasks):
    """Expand only after resource validation. Keep caller IDs for non-repeated tasks."""
    used = {task["task_id"] for task in tasks}
    for position, task in enumerate(tasks, 1):
        count = task.get("repeat_count", 1)
        if count == 1:
            yield task
            continue
        for index in range(1, count + 1):
            key = f"repeat_{position}_{index}"
            while key in used:
                key += "_"
            used.add(key)
            yield {
                **copy.deepcopy(task),
                "task_id": key,
                "source_task_id": task["task_id"],
                "repeat_index": index,
            }
