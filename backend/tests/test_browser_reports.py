import os

import pytest
from playwright.sync_api import expect, sync_playwright


@pytest.mark.skipif(
    not os.environ.get("AE_BROWSER_URL") or not os.environ.get("AE_REPORTS_TEST"),
    reason="Live real report required",
)
def test_browser_real_report_evidence_and_direct_reload():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("AE_CHROME_PATH") or None, headless=True
        )
        try:
            page = browser.new_page()
            base = os.environ["AE_BROWSER_URL"]
            page.goto(base + "/#reports")
            prefix = base + "/api/autoeval/v1/reports"
            response = page.request.get(prefix + "?limit=100&offset=0")
            assert response.ok
            report = next((row for row in response.json()["data"]
                           if row["task_type"] == "accuracy"), None)
            if report is None:
                pytest.skip("No archived accuracy report")
            page.goto(base + "/#report/" + report["id"])
            detail = page.get_by_test_id("real-report-detail")
            expect(detail.locator(".report-meta")).to_contain_text(report["remote_model"])
            expect(detail.get_by_role("tab")).to_have_count(4)
            expect(detail.get_by_role("tab", name="总览")).to_have_attribute("aria-selected", "true")
            detail.get_by_role("button", name="报告标识与校验值", exact=False).click()
            ids = page.get_by_role("dialog", name="报告标识与校验值")
            for value in [report["id"], report["sha256"], report["snapshot_sha256"]]:
                expect(ids).to_contain_text(value)
            page.keyboard.press("Escape")
            detail.get_by_role("tab", name="数据集结果").click()
            first = detail.locator(".report-datasets-tab tbody tr").first
            name = first.locator("td").first.inner_text()
            accuracy = first.locator("td").nth(2).inner_text()
            first.get_by_role("button", name="查看详情").click()
            expect(detail.get_by_role("heading", name=name, exact=True)).to_be_visible()
            expect(detail.locator(".report-quality-metrics strong").first).to_have_text(accuracy)
            expect(page.get_by_test_id("baseline-comparison")).to_be_visible()
            evidence_requests = []
            page.on(
                "request",
                lambda request: (
                    evidence_requests.append(request.url)
                    if request.url.endswith(f"/reports/{report['id']}/evidence")
                    else None
                ),
            )
            assert evidence_requests == []
            detail.get_by_role("button", name="报告证据", exact=True).click()
            detail.get_by_role("button", name="读取并校验报告证据", exact=True).click()
            drawer = page.get_by_role("dialog", name="报告证据详情", exact=True)
            expect(drawer).to_be_visible()
            if report["evidence_status"] == "verified":
                expect(page.get_by_test_id("real-report-evidence")).to_contain_text(
                    report["run_id"]
                )
            else:
                expect(page.get_by_test_id("report-evidence-health")).to_be_visible()
                expect(page.get_by_test_id("real-report-evidence")).to_have_count(0)
                expect(drawer.get_by_role("status")).to_contain_text("不能据此确认报告有效")
            assert len(evidence_requests) == 1
            drawer.get_by_role("button", name="关闭", exact=True).click()

            page.reload()
            expect(page.get_by_test_id("real-report-detail")).to_contain_text(
                report["remote_model"]
            )
            expect(page.get_by_test_id("real-report-evidence")).to_have_count(0)
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.get_by_test_id("real-report-detail")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        finally:
            browser.close()
