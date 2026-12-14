"""UI contract checks; all API responses are simulated, never real model requests."""

from pathlib import Path

from playwright.sync_api import expect


def test_report_charts_comparison_and_missing_values(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=Path(__file__).with_name("charts.js"))
    page.goto(url + "/#report/chart-fixture")
    expect(page.locator(".report-charts")).to_contain_text("+5.00 个百分点")
    meters = page.locator(".report-charts [role=meter]")
    expect(meters).to_have_count(2)

    def change(code, name):
        # A new route forces a fresh report request without arbitrary sleeps.
        page.evaluate(code + f'; location.hash="report/{name}"')
        expect(page.locator(".breadcrumb")).to_contain_text("测评报告")

    change(
        "window.chartReport.summary.accuracy=0;"
        "window.chartReport.baseline_comparison.measured_value=0;"
        "window.chartReport.baseline_comparison.baseline_value=0",
        "zero",
    )
    expect(page.locator('.report-charts [aria-valuenow="0"]')).to_have_count(2)
    change('window.chartReport.baseline_comparison.status="missing"', "missing")
    expect(meters).to_have_count(1)
    change(
        'window.chartReport.baseline_comparison.status="matched";'
        'window.chartReport.validity="partial"',
        "partial",
    )
    expect(page.locator(".report-validity-badge")).to_have_text("部分有效")
    expect(meters).to_have_count(1)
    change('window.chartReport.evidence_status="missing"', "unverified")
    expect(meters).to_have_count(0)
    expect(page.locator(".report-score-empty")).to_contain_text("暂无可展示的准确率")
    expect(page.locator(".axis-plot")).to_have_count(0)


def test_dataset_row_opens_its_result_and_case_history(browser_page):
    page, url, _ = browser_page
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf-8")
        + """
        const report = window.chartReport;
        report.dataset_results = ['A', 'B'].map((key, i) => ({
            dataset_key: key, validity: 'complete', evidence_status: 'verified',
            summary: {...report.summary, accuracy: i ? 0 : 100, subset_scope: i ? 'full' : 'lite'},
            baseline_comparison: {...report.baseline_comparison, baseline_key: 'baseline-' + key,
                measured_value: i ? 0 : 100, difference: i ? -70 : 30},
        }));
        window.reads = [];
        const read = window.fetch;
        window.fetch = async (url, options) => {
            window.reads.push(String(url));
            if (String(url).includes('/runs/')) return new Response(JSON.stringify({data:[]}));
            return read(url, options);
        };
    """
    )
    page.goto(url + "/#report/chart-fixture")
    expect(page.get_by_role("tab", name="总览")).to_have_attribute("aria-selected", "true")
    expect(page.get_by_role("button", name="查看详情")).to_have_count(0)
    datasets = page.get_by_role("tab", name="数据集结果")
    datasets.click()
    for key, score in [("B", "0.00%"), ("A", "100.00%")]:
        row = page.get_by_role("row").filter(has=page.get_by_role("cell", name=key, exact=True))
        row.get_by_role("button", name="查看详情").click()
        expect(page.get_by_role("heading", name=key, exact=True)).to_be_visible()
        expect(page.locator(".report-quality-metrics strong").first).to_have_text(score)
        expect(page.get_by_test_id("baseline-comparison")).to_contain_text(f"baseline-{key}")
        page.get_by_role("button", name="样本明细").click()
        page.wait_for_function(
            "key => window.reads.some(u => u.includes('/case-executions?') && "
            "new URL(u, location.origin).searchParams.get('dataset_key') === key)",
            arg=key,
        )
        expect(page.get_by_label("Case数据集筛选")).to_have_count(0)
        page.get_by_role("button", name="报告证据").click()
        expect(page.get_by_role("button", name="读取并校验报告证据")).to_be_visible()
        assert not page.evaluate("window.reads.some(u => u.endsWith('/evidence'))")
        page.get_by_role("button", name="返回数据集结果").click()
        expect(datasets).to_have_attribute("aria-selected", "true")
    reads = page.evaluate("window.reads.filter(u => u.includes('/case-executions?'))")
    assert all("dataset_key=" in request for request in reads)
