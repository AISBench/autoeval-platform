"""Resolve benchmark identity from immutable sample provenance."""

import json

from sqlalchemy import case, func, literal_column

# 筛选可选项时把冻结任务与归档结果中的数据集名称收集为 JSON 数组文本。
TASK_DATASET_PATH = literal_column("'$[*].dataset'::jsonpath")
REPORT_DATASET_PATH = literal_column("'$[*].dataset_key'::jsonpath")


def dataset_array(values):
    """把可能缺失或不是数组的 JSONB 取值规范为空数组后再展开。"""
    return case(
        (func.jsonb_typeof(values) == "array", values),
        else_=literal_column("'[]'::jsonb"),
    )


def dataset_option_names(rows):
    """把 (数据集名称, 子数据集 JSON 数组文本, …) 行展开为去重后的名称列表。"""
    names = set()
    for row in rows:
        for value in row:
            if not value:
                continue
            text = str(value)
            if text.startswith("["):
                try:
                    names.update(str(item) for item in json.loads(text) if item)
                except ValueError:
                    continue
            else:
                names.add(text)
    return sorted(names)


def report_dataset(snapshot):
    if snapshot.get("dataset_key") in {"AutomationBench", "MMMU-Pro", "DeepSWE"}:
        return snapshot["dataset_key"]
    samples = snapshot.get("samples") or []
    tasks = (snapshot.get("inputs") or {}).get("tasks") or []
    if not samples and len(tasks) == 1:
        samples = tasks[0].get("samples") or []
    if samples and all(
        str(sample.get("sample_id", "")).startswith("gpqa_diamond:")
        for sample in samples
    ):
        return "GPQA-Diamond"
    return "GPQA"
