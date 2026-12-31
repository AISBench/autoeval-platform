"""Read-only consistency check for explicitly selected local report versions."""

import os
from math import ceil
from urllib.parse import urlencode
from uuid import UUID

import pytest


def check_distribution(distribution, dimension, rows):
    key = dimension.removesuffix("_estimated")
    values = []
    for row in rows:
        usage = row["usage"]
        if key in {"think", "content", "other"}:
            source = usage.get("sources", {}).get(key, usage.get("source"))
            if source != distribution["source"]:
                continue
        if usage.get(key) is not None:
            values.append(usage[key])
    values.sort()
    assert distribution["expected"] == len(rows)
    assert distribution["observed"] == len(values)
    assert distribution["numerator"] == (sum(values) if values else None)
    if values:
        assert distribution["value"] == pytest.approx(sum(values) / len(values))
    else:
        assert distribution["value"] is None
    for p in (50, 90, 95):
        expected = values[ceil(p * len(values) / 100) - 1] if values else None
        assert distribution.get(f"p{p}") == expected
    bins = distribution["bins"]
    assert sum(b["count"] for b in bins) == len(values)
    for i, bucket in enumerate(bins):
        lower, upper = bucket["lower"], bucket["upper"]
        assert lower == (bins[i - 1]["upper"] if i else 0)
        assert (upper is None) == (i == len(bins) - 1)
        assert bucket["count"] == sum(lower <= v and (upper is None or v < upper) for v in values)


def check_cases(get, path, dataset):
    process = dataset["process_metrics"]
    assert process["metrics"]["accuracy"]["value"] == dataset["summary"]["accuracy"]
    groups = []
    for scope in ("selected", "cumulative"):
        params = {
            "dataset_key": dataset["dataset_key"],
            "repeat_index": dataset.get("repeat_index", 1),
            "scope": scope,
            "limit": 100,
        }
        rows = []
        while True:
            result = get(path + "/process-metrics/cases", **params, offset=len(rows))
            rows.extend(result["items"])
            if len(rows) >= result["total"]:
                break
            assert result["items"]
        ids = {row["sample_id"] for row in rows}
        assert len(ids) == len(rows) == result["total"] == dataset["summary"]["expected_samples"]
        groups.append(ids)
        for dimension, distribution in process[scope]["case_token_distribution"].items():
            check_distribution(distribution, dimension, rows)
        for field, name in (
            ("failed", "case_failure_rate"),
            ("timeout", "case_timeout_rate"),
            ("truncated", "truncated_case_rate"),
            ("truncation", "mean_case_truncation_rate"),
        ):
            values = [r[field] for r in rows if r[field] is not None]
            metric = process["metrics"][name]
            assert metric["observed"] == len(values)
            if values:
                assert metric["value"] == pytest.approx(100 * sum(values) / len(values))
            else:
                assert metric["value"] is None
    assert groups[0] == groups[1]


def test_archived_process_reports(live_page):
    page, url, artifacts = live_page
    ids = os.environ.get("AE_PROCESS_REPORT_IDS")
    if not ids:
        pytest.skip("Specify archived report UUIDs in AE_PROCESS_REPORT_IDS")

    def get(path, **params):
        response = page.request.get(
            url + "/api/autoeval/v1/" + path, params=params, max_redirects=0
        )
        try:
            assert response.ok, (path, response.status)
            return response.json()["data"]
        finally:
            response.dispose()

    for value in ids.split(","):
        path = f"reports/{UUID(value.strip())}"
        report = get(path)
        datasets = [d for d in report["dataset_results"] if d.get("process_metrics")]
        assert datasets, "Report lacks verified process evidence"
        for dataset in datasets:
            check_cases(get, path, dataset)
        ref = report.get("process_tokenizer")
        if ref and any(d["process_metrics"].get("tokenizer_status") for d in datasets):
            from playwright.sync_api import expect

            selected = next(d for d in datasets if d["process_metrics"].get("tokenizer_status"))
            label = selected["dataset_key"]
            if selected.get("repeat_count", 1) > 1:
                label += f" · 第 {selected['repeat_index']} 次"
            params = urlencode({"process": label, "scope": "selected"})
            page.goto(url + f"/#report/{report['id']}?{params}")
            notice = page.locator(".process-tokenizer")
            expect(notice).to_contain_text(ref["version"])
            expect(notice).to_contain_text(ref["sha256"])
            process = selected["process_metrics"]
            if process["agent"]:
                expect(page.get_by_text("未启用 Best-of-N · 不适用")).to_have_count(0)
                expect(page.get_by_role("heading", name="Agent 迭代")).to_be_visible()
            else:
                expect(page.get_by_role("heading", name="Agent 迭代")).to_have_count(0)
            capture = os.environ.get("AE_PROCESS_CAPTURE") == "1"
            label_id = str(report["id"])[:8]
            if capture:
                page.set_viewport_size({"width": 1800, "height": 1080})
                page.locator(".process-bins button:enabled").first.click()
                expect(page.get_by_role("button", name="清除区间")).to_be_visible()
                expect(page.locator(".process-table tbody tr").first).to_be_visible()
                block = page.locator(".process-block").filter(has=page.locator(".process-table"))
                block.screenshot(path=artifacts / f"{label_id}-filter.png")
            page.locator(".process-table").get_by_role("button", name="查看详情").first.click()
            expect(page.get_by_role("dialog")).to_be_visible()
            if capture and process["agent"]:
                rounds = page.locator(".process-rounds").first
                expect(rounds).to_be_visible()
                if "100%" not in rounds.inner_text():
                    rounds.get_by_label("筛选轮次").select_option("split")
                    expect(rounds.locator("tbody tr").first).to_be_visible()
                rounds.screenshot(path=artifacts / f"{label_id}-rounds.png")
            if os.environ.get("AE_PROCESS_CHECK_STAGES") == "1":
                run = report["run_id"]
                monitor = get(f"runs/{run}/monitor")
                page.goto(url + f"/#run/{run}")
                overview = page.locator(".run-summary")
                for key, label in (("inference", "推理"), ("judging", "判分")):
                    stage = monitor["stages"][key]
                    assert stage["status"] == "succeeded"
                    assert stage["finish_count"] == stage["total_count"] > 0
                    line = overview.get_by_text(f"{label} ·").first
                    expect(line).to_contain_text(
                        f"完成 {stage['finish_count']} / {stage['total_count']}"
                    )
                    if stage.get("source") == "workspace-native-v1":
                        expect(line).to_contain_text("（作业归档）")
                if capture:
                    page.locator(".task-progress-panel").screenshot(
                        path=artifacts / f"{label_id}-stage.png"
                    )


def test_report_drilldown_live(live_page):
    """Capture a verified, scored single-case report without touching model endpoints."""
    from playwright.sync_api import expect

    page, url, artifacts = live_page
    value = os.environ.get("AE_DRILL_REPORT")
    if not value:
        pytest.skip("Select a scored single-case report")
    report_id = UUID(value)
    response = page.request.get(f"{url}/api/autoeval/v1/reports/{report_id}")
    assert response.ok
    report = response.json()["data"]
    assert report["evidence_status"] == "verified"
    assert len(report["dataset_results"]) == 1
    page.set_viewport_size({"width": 1800, "height": 1080})
    page.goto(url + "/#run/" + report["run_id"])
    progress = page.locator(".task-progress-panel")
    expect(progress).to_contain_text("判分 ·")
    expect(progress).to_contain_text("完成 1 / 1")
    progress.screenshot(path=artifacts / "stage.png")
    overview = page.get_by_role("region", name="指标概览")
    overview.get_by_label("Token 范围").select_option("cumulative")
    overview.screenshot(path=artifacts / "overview.png")
    with page.expect_response(
        lambda r: f"/reports/{report_id}/process-metrics/cases?" in r.url
        and "outcome=scored" in r.url
        and "scope=cumulative" in r.url
    ) as loaded:
        overview.get_by_role("button", name="查看已评分样本").click()
    assert loaded.value.ok
    row, = loaded.value.json()["data"]["items"]
    assert row["score"] is not None
    expect(page.get_by_label("样本结果")).to_have_value("scored")
    expect(page.locator(".process-table")).to_contain_text(row["sample_id"])
    page.locator(".process-bins button:enabled").first.click()
    expect(page.locator(".process-table")).to_contain_text(row["sample_id"])
    page.locator(".process-block").filter(has=page.locator(".process-table")).screenshot(
        path=artifacts / "filtered.png"
    )
    page.get_by_role("button", name="查看样本明细 →").click()
    expect(page.get_by_label("样本结果")).to_have_value("scored")
    expect(page.get_by_label("Token 范围")).to_have_value("cumulative")
    expect(page.get_by_role("button", name="清除区间")).to_be_visible()
    expect(page.locator(".process-table")).to_contain_text(row["sample_id"])
    page.locator(".process-block").filter(has=page.locator(".process-table")).screenshot(
        path=artifacts / "linked.png"
    )
    page.get_by_role("button", name="返回过程指标").click()
    expect(page.locator(".process-bins button[aria-pressed=true]")).to_have_count(1)

    page.goto(url + "/#report/" + str(report_id))
    page.reload()
    cards = page.locator(".process-block").filter(has_text="本版选中用量")
    expect(cards.get_by_text("查看已评分样本")).to_be_visible()
    cards.screenshot(path=artifacts / "report-overview.png")
    cards.get_by_role("button", name="查看执行失败样本").click()
    expect(page.get_by_label("样本结果")).to_have_value("failed")
    expect(page.get_by_label("Token 范围")).to_have_value("selected")
    page.get_by_text("结果分析", exact=True).click()
    page.get_by_role("button", name="查看总量分布").click()
    expect(page.get_by_label("样本结果")).to_have_value("all")
    expect(page.locator(".process-table")).to_contain_text(row["sample_id"])
    page.get_by_role("button", name="查看输入分布").click()
    expect(page.get_by_role("button", name="输入", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(page.locator(".process-table")).to_contain_text(row["sample_id"])
