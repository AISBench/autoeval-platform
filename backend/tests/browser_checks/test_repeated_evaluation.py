"""Exercise the repeat controls and drilldown without contacting a model."""

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize("theme", ["紫色", "金黄色"])
def test_repeated_submission_and_sample_filter(browser_page, theme):
    page, url, artifacts = browser_page
    sent = []
    target = {"id": "target", "remote_model": "fixture", "base_url": "https://fixture.invalid"}
    tasks = [
        {
            "dataset": "GPQA",
            "repeat_index": i,
            "repeat_count": 3,
            "id": str(i),
            "state": "succeeded",
            "selected_cases": 5,
        }
        for i in range(1, 4)
    ]

    def mock(route):
        request = route.request
        parsed = urlsplit(request.url)
        path = parsed.path.split("/api/autoeval/v1")[-1]
        data = []
        if path == "/auth/me":
            data = {
                "id": "user",
                "login": "user",
                "display_name": "User",
                "role": "admin",
                "provider": "local",
            }
        elif path == "/system/capabilities":
            data = {"evaluation_enabled": True}
        elif path == "/target-bindings":
            data = [target]
        elif path == "/ssh-resources":
            data = [
                {"id": "ssh", "binding_key": "fixture-node", "host": "fixture.invalid", "port": 22}
            ]
        elif path == "/planning/options":
            data = {
                "compilations": [
                    {
                        "id": "config",
                        "target_id": "target",
                        "dataset": "GPQA",
                        "input_ready": True,
                        "sha256": "c" * 64,
                        "config": {"subcommand": "llm_accuracy", "params": {"batch_size": 1}},
                    }
                ],
                "manifests": [
                    {"id": "manifest", "dataset": "GPQA", "scope": "lite", "sample_count": 5}
                ],
                "curves": [],
            }
        elif path == "/planning/resources/preflight":
            assert len(request.post_data_json["tasks"]) == 1
            data = {
                "id": "preflight",
                "state": "completed",
                "result": {
                    "execution_ready": True,
                    "dataset_checks": [
                        {"dataset": "GPQA", "task_id": "GPQA", "blocking_reasons": []}
                    ],
                },
            }
        elif path == "/evaluation-tasks" and request.method == "POST":
            sent.append(request.post_data_json)
            data = {"run_id": "repeated", "state": "accepted"}
        elif path == "/planning/probes":
            route.fulfill(status=503, json={"detail": "探测执行器未启用"})
            return
        elif path == "/evaluation-tasks/repeated":
            data = {
                "id": "repeated",
                "state": "completed",
                "run_mode": "exploration",
                "datasets": tasks,
                "configuration_review": {"datasets": tasks, "service_name": "test"},
                "snapshot": {"parameters": {}, "sample_count": 15},
                "cleanup": {"state": "cleaned", "attempt_count": 0},
                "report": None,
            }
        elif path.endswith("/answer-quality"):
            data = {"datasets": {"GPQA#2": {"average": 42, "maximum": 43}}}
        elif path.endswith("/monitor"):
            data = {"collection_status": "not_collected", "stale": False}
        elif path == "/planning/active-probe":
            data = None
        route.fulfill(json={"data": data, "next_offset": None, "total": 0})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#console")
    page.get_by_role("button", name="外观设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="外观设置")
    dialog.get_by_role("button", name=theme).press("Enter")
    page.keyboard.press("Escape")
    page.get_by_label("规划模型服务", exact=True).click()
    page.locator(".planning-select-options button").filter(has_text="fixture").click()
    page.get_by_label("启用 GPQA", exact=True).check()
    page.locator('select[aria-label="GPQA 执行配置"]').select_option("snapshot:config", force=True)
    page.locator('select[aria-label="GPQA 样本范围"]').select_option("manifest", force=True)
    count = page.get_by_label("GPQA 测评次数")
    expect(count).to_have_value("1")
    count.fill("11")
    expect(page.locator(".planning-summary").get_by_text("测评次数须为 1 至 10 的整数。")).to_be_visible()
    count.fill("3")
    expect(page.locator(".planning-summary")).to_contain_text("3 个作业 · 15 个样本")
    strategy = page.locator(".strategy-datasets")
    strategy.get_by_text("串行执行", exact=True).click()
    strategy.get_by_text("并行执行", exact=True).click()
    select = strategy.locator("select")
    expect(select).to_have_value("3")
    select.select_option("2")
    page.get_by_role("button", name="环境检查", exact=True).click()
    submit = page.get_by_role("button", name="提交测评", exact=True)
    expect(submit).to_be_enabled()
    submit.hover()
    submit.focus()
    expect(submit).to_be_focused()
    page.evaluate("window.scrollTo(0, 415)")
    page.screenshot(
        path=artifacts / f"repeat-{theme}.png",
        clip={"x": 250, "y": 0, "width": 1180, "height": 865},
    )
    strategy.screenshot(path=artifacts / f"strategy-{theme}.png")
    submit.click()
    overview = page.get_by_role("region", name="指标概览")
    expect(overview.get_by_text("待生成")).to_have_count(6)
    selector = overview.get_by_label("数据集与测评序号")
    expect(selector.locator("option")).to_have_count(3)
    assert len(sent) == 1 and sent[0]["dataset_concurrency"] == 2
    assert len(sent[0]["tasks"]) == 1 and sent[0]["tasks"][0]["repeat_count"] == 3
    selector.select_option(index=1)
    with page.expect_request("**/case-executions?*repeat_index=2*") as cases:
        overview.get_by_text("查看样本", exact=True).click()
    assert parse_qs(urlsplit(cases.value.url).query)["dataset_key"] == ["GPQA"]
    with page.expect_request("**/answer-quality/attempts?*") as attempts:
        page.get_by_role("button", name="42 / 43", exact=True).click()
    query = parse_qs(urlsplit(attempts.value.url).query)
    assert query["dataset_key"] == ["GPQA"] and query["repeat_index"] == ["2"]

    selector = page.get_by_label("Case数据集筛选", exact=True)
    with page.expect_request("**/answer-quality/attempts?*repeat_index=3*"):
        selector.select_option(label="GPQA · 第 3 次")
    with page.expect_request("**/case-executions?*", timeout=5000) as all_cases:
        selector.select_option(value="")
    query = parse_qs(urlsplit(all_cases.value.url).query)
    assert not {"dataset_key", "repeat_index", "metric", "basis"}.intersection(query)
    with page.expect_request("**/case-executions?*repeat_index=1*"):
        selector.select_option(label="GPQA · 第 1 次")


def test_independent_scores_and_report_drilldown(browser_page):
    page, url, _ = browser_page
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf-8")
        + """
        const report = window.chartReport;
        report.dataset_results = [0, 75, null].map((accuracy, i) => ({
          dataset_key: "GPQA", repeat_index: i + 1, repeat_count: 3,
          actual_duration_sec: 10 + i, evidence_status: i === 2 ? "missing" : "verified",
          validity: i === 2 ? "failed" : "complete",
          baseline_comparison: {...report.baseline_comparison,
            difference: accuracy == null ? null : accuracy - 70},
          summary: {...report.summary, accuracy, token_coverage: {
            known_attempts: 4, total_attempts: 4, input_tokens_known_sum: 100 + i,
            output_tokens_known_sum: 0
          }}
        }));
        report.custom_configurations = report.dataset_results.map(row => ({
          dataset: "GPQA", repeat_index: row.repeat_index, repeat_count: 3,
          name: "fixture", version_label: "v1", differences: [],
          sample_count: 5, scope: "lite", manifest_name: "lite-5",
          output: 2048, temperature: 0, top_p: 1
        }));
        report.summary.accuracy = null;
        const original = window.fetch;
        window.fetch = async url => {
          if (String(url).includes("/runs/")) {
            if (String(url).includes("case-executions")) window.sampleUrl = String(url);
            if (String(url).includes("badcase-comparison")) {
              window.comparisonUrl = String(url);
              return new Response(JSON.stringify({data: {datasets: [], report: {}}}));
            }
            return new Response(JSON.stringify({data: [], total: 0, next_offset: null}));
          }
          return original(url);
        };
        """
    )
    page.goto(url + "/#report/chart-fixture")
    config = page.get_by_text("GPQA · 第 2 次 · 自定义配置 fixture · v1")
    expect(config).to_be_visible()
    config.click()
    expect(config.locator("..")).to_contain_text(
        "Lite · lite-5 · 5 个样本 · 输出上限 2048 tokens · 温度 0 · Top P 1"
    )
    page.get_by_role("tab", name="数据集结果").click()
    rows = page.locator(".report-datasets-tab tbody tr")
    expect(rows).to_have_count(3)
    expect(rows.first.locator("td").nth(2)).to_contain_text("0")
    expect(rows.nth(1)).to_contain_text("101 / 0")
    expect(rows.nth(1)).to_contain_text("11.0 秒")
    expect(rows.last.locator("td").nth(2)).not_to_contain_text("0")
    rows.nth(1).get_by_role("button", name="查看详情").click()
    expect(page.get_by_role("heading", name="GPQA · 第 2 次", exact=True)).to_be_visible()
    page.get_by_role("button", name="样本明细", exact=True).click()
    page.wait_for_function("window.sampleUrl?.includes('repeat_index=2')")
    assert "dataset_key=GPQA" in page.evaluate("window.sampleUrl")
    expect(page.locator(".unified-summary")).to_have_count(0)

    page.get_by_role("button", name="返回数据集结果").click()
    page.get_by_role("tab", name="Badcase 分析").click()
    page.wait_for_function("window.comparisonUrl?.includes('report_id=chart-fixture')")


def test_multi_repeat_weighted_total_matches_catalog_and_detail(browser_page):
    page, url, artifacts = browser_page
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf-8")
        + """
        const report = window.chartReport;
        const base = report.baseline_comparison;
        const summary = report.summary;
        report.task_type = "accuracy";
        report.dataset_key = "AutomationBench";
        report.validity = "partial";
        report.review_status = "pending";
        report.created_by_name = "Fixture";
        report.updated_at = report.created_at;
        report.dataset_results = [
          { dataset_key: "AutomationBench", repeat_index: 1, repeat_count: 2,
            actual_duration_sec: 10, validity: "complete", evidence_status: "verified",
            baseline_comparison: base,
            summary: { ...summary, accuracy: 100, expected_samples: 2,
              successful_samples: 2, failed_samples: 0, missing_samples: 0,
              metric_conversion: "verified_case_accuracy", scoring_status: "succeeded" } },
          { dataset_key: "AutomationBench", repeat_index: 2, repeat_count: 2,
            actual_duration_sec: 20, validity: "partial", evidence_status: "verified",
            baseline_comparison: base,
            summary: { ...summary, accuracy: 50, expected_samples: 4,
              successful_samples: 2, failed_samples: 2, missing_samples: 0,
              failed_samples_scored_zero: true,
              metric_conversion: "failed_as_zero_case_accuracy", scoring_status: "succeeded" } }
        ];
        report.summary = { ...summary, accuracy: (100 * 2 + 50 * 4) / 6,
          expected_samples: 6, successful_samples: 4, failed_samples: 2, missing_samples: 0,
          metric_scope: "selected_manifest", failed_samples_scored_zero: true };
        const chartFetch = window.fetch;
        window.fetch = async (requestUrl, ...args) => {
          if (String(requestUrl).includes("/reports?")) {
            return new Response(JSON.stringify({
              data: [report], total: 1, next_offset: null,
              filters: { models: [], analysis_statuses: [] }
            }), { headers: { "Content-Type": "application/json" } });
          }
          return chartFetch(requestUrl, ...args);
        };
        """
    )
    page.goto(url + "/#reports")
    row = page.locator(".reports-table tbody tr").filter(has_text="测试模型")
    expect(row).to_contain_text("66.67%")
    expect(row).to_contain_text("失败样本按 0 分计入")
    page.screenshot(path=artifacts / "report-catalog-weighted-total.png", full_page=True)
    page.get_by_role("button", name="查看报告").click()
    expect(page).to_have_url(url + "/#report/chart-fixture")
    total = page.get_by_test_id("report-weighted-total")
    expect(total).to_contain_text("任务加权总分")
    expect(total).to_contain_text("66.67%")
    expect(total).to_contain_text("失败样本按 0 分计入")
    table = page.locator(".report-score-table")
    expect(table).to_contain_text("100.00%")
    expect(table).to_contain_text("50.00%")
    page.screenshot(path=artifacts / "weighted-total.png", full_page=True)
    page.get_by_role("tab", name="数据集结果").click()
    rows = page.locator(".report-datasets-tab tbody tr")
    expect(rows.first).to_contain_text("100.00%")
    expect(rows.nth(1)).to_contain_text("50.00%")
    expect(rows.nth(1)).to_contain_text("失败样本按 0 分计入")
    page.screenshot(path=artifacts / "report-dataset-accuracy-note.png", full_page=True)


def test_task_detail_shows_weighted_accuracy_explanation(browser_page):
    page, url, artifacts = browser_page
    base_summary = {
        "expected_samples": 4,
        "executed_attempts": 4,
        "successful_samples": 4,
        "failed_samples": 0,
        "missing_samples": 0,
        "subset_scope": "lite",
        "dataset_samples": 113,
        "metric_scope": "selected_manifest",
        "scoring_status": "succeeded",
    }
    baseline = {
        "status": "missing",
        "baseline_key": None,
        "baseline_version": None,
        "baseline_value": None,
        "baseline_unit": None,
        "baseline_direction": None,
        "measured_value": None,
        "difference": None,
    }
    report_summary = {
        **base_summary,
        "accuracy": (100 * 2 + 50 * 4) / 6,
        "expected_samples": 6,
        "executed_attempts": 6,
        "successful_samples": 4,
        "failed_samples": 2,
        "failed_samples_scored_zero": True,
    }
    report = {
        "id": "report-weighted",
        "run_id": "task-weighted",
        "remote_model": "测试模型",
        "task_type": "accuracy",
        "dataset_key": "AutomationBench",
        "created_at": "2026-12-24T00:00:00Z",
        "validity": "partial",
        "evidence_status": "verified",
        "summary": report_summary,
        "dataset_results": [
            {
                "dataset_key": "AutomationBench",
                "repeat_index": 1,
                "repeat_count": 2,
                "validity": "complete",
                "evidence_status": "verified",
                "baseline_comparison": baseline,
                "summary": {**base_summary, "accuracy": 100, "expected_samples": 2,
                            "successful_samples": 2},
            },
            {
                "dataset_key": "AutomationBench",
                "repeat_index": 2,
                "repeat_count": 2,
                "validity": "partial",
                "evidence_status": "verified",
                "baseline_comparison": baseline,
                "summary": {**base_summary, "accuracy": 50, "expected_samples": 4,
                            "successful_samples": 2, "failed_samples": 2,
                            "failed_samples_scored_zero": True,
                            "metric_conversion": "failed_as_zero_case_accuracy"},
            },
        ],
        "sha256": "a" * 64,
        "snapshot_sha256": "b" * 64,
        "execution_origin": "real",
        "run_mode": "exploration",
        "analysis_status": "not_enabled",
        "review_status": "pending",
    }
    detail = {
        "id": "task-weighted",
        "state": "completed",
        "run_mode": "exploration",
        "created_at": report["created_at"],
        "datasets": [
            {"id": "job-1", "dataset": "AutomationBench", "state": "succeeded",
             "selected_cases": 2},
            {"id": "job-2", "dataset": "AutomationBench", "state": "succeeded",
             "selected_cases": 4, "repeat_index": 2, "repeat_count": 2},
        ],
        "snapshot": {"parameters": {}, "sample_count": 6},
        "outcome": {"state": "completed", "expected_cases": 6, "case_error_count": 2},
        "cleanup": {"state": "cleaned", "attempt_count": 0},
        "report": report,
    }
    task = {
        "id": "task-weighted",
        "remote_model": "测试模型",
        "datasets": ["AutomationBench"],
        "state": "completed",
        "created_at": report["created_at"],
    }
    reads = {
        "/auth/me": {"id": "user", "provider": "local", "login": "fixture",
                     "display_name": "Fixture", "role": "admin"},
        "/system/capabilities": {"evaluation_enabled": True},
        "/evaluation-tasks": [task],
        "/evaluation-tasks/task-weighted": detail,
        "/reports/report-weighted": report,
        "/target-bindings": [],
        "/ssh-resources": [],
        "/planning/options": {"compilations": [], "curves": [], "manifests": []},
        "/planning/active-probe": None,
    }

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix("/api/autoeval/v1")
        if request.method == "GET":
            data = reads.get(path, [])
        else:
            raise AssertionError(f"Unexpected write: {request.method} {path}")
        route.fulfill(json={"data": data, "next_offset": None, "total": 0})

    page.route("**/api/autoeval/v1/**", respond)
    page.goto(url + "/#run/task-weighted")
    expect(page.get_by_text(
        "判分准确率（按各次测评预期样本数加权；失败样本按 0 分计入）", exact=True
    )).to_be_visible()
    expect(page.locator(".run-metric-cards")).to_contain_text("66.67%")
    page.screenshot(path=artifacts / "task-weighted-accuracy-note.png", full_page=True)
