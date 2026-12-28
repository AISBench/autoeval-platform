"""Monitoring is read-only, including when displaying repeated jobs and retries."""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize("theme", ["紫色", "金黄色"])
@pytest.mark.parametrize("last_status,label", [("succeeded", "执行成功"), ("completed", "已完成")])
def test_monitor_jobs(browser_page, theme, last_status, label):
    page, url, artifacts = browser_page
    measurements = [{"dataset": "GPQA", "repeat_index": i, "repeat_count": 2} for i in (1, 2)]
    datasets = [
        {
            **measurement,
            "id": str(i),
            "state": "succeeded",
            "summary": {"expected_cases": 5, "observed_cases": 5},
            "outcome": {"state": "succeeded", "expected_cases": 5, "case_error_count": i},
        }
        for i, measurement in enumerate(measurements)
    ]
    jobs = [
        {
            **measurements[index],
            "job_id": job,
            "round": number,
            "environment": {
                "tool": "aisbench",
                "revision": "a" * 40,
                "state": "cleaned" if number == 2 else "cleanup_pending",
                "host_output_path": f"/outputs/{job}/" + "b" * 80,
                "host": "fixture.invalid",
                "container_id": job,
            },
        }
        for index, number, job in [(1, 2, "retry"), (0, 1, "first"), (1, 1, "second")]
    ]

    def mock(route):
        path = urlsplit(route.request.url).path.split("/api/autoeval/v1")[-1]
        data = []
        if path == "/auth/me":
            data = {"id": "user", "login": "user", "display_name": "User", "role": "admin"}
        elif path == "/evaluation-tasks/fixture":
            data = {
                "id": "fixture",
                "state": "completed",
                "run_mode": "exploration",
                "datasets": datasets,
                "job_environments": jobs,
                "snapshot": {"parameters": {}, "sample_count": 10},
                "cleanup": {"state": "cleaned", "attempt_count": 0},
                "report": None,
            }
        elif path == "/runs/fixture/monitor":
            data = {
                "collection_status": "collected",
                "quality": [
                    {
                        "dataset_key": "GPQA",
                        "repeat_count": 2,
                        "repeat_index": 2,
                        "report_id": "fixture-report",
                        "counts": {
                            "case_failure_rate": {"hits": 0, "observed": 5, "expected": 5},
                            "case_timeout_rate": {"hits": None, "observed": 0, "expected": 5},
                            "attempt_error_rate": {"hits": 2, "observed": 8, "expected": 10},
                            "truncated_case_rate": {"hits": 1, "observed": 4, "expected": 5},
                        },
                    }
                ],
                "datasets": [
                    {
                        **measurements[index],
                        "attempt": attempt,
                        "tool_status": status,
                        "stages": {
                            "inference": {
                                "started_at": "2026-12-25T10:00:00Z",
                                "finished_at": "2026-12-25T10:00:04Z",
                                "finish_count": 5,
                                "total_count": 5,
                                "status": "succeeded" if index else "failed",
                                "failed_count": 0 if index else 1,
                                "timeout_count": 0,
                            },
                            "judging": {
                                "finish_count": 4,
                                "total_count": 5,
                                "status": "failed",
                                "failed_count": 1,
                                "timeout_count": 1,
                                "cancelled_count": 1,
                            },
                        },
                        "finish_count": 3,
                        "total_count": 5,
                        "snapshot_kind": "final",
                    }
                    for index, attempt, status in [
                        (0, 1, "failed"),
                        (1, 2, "failed"),
                        (1, 3, last_status),
                    ]
                ],
            }
        route.fulfill(json={"data": data, "next_offset": None, "total": 0})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#run/fixture")
    page.get_by_role("button", name="外观设置", exact=True).click()
    page.get_by_role("dialog", name="外观设置").get_by_role("button", name=theme).press("Enter")
    page.keyboard.press("Escape")
    progress = page.get_by_label("数据集最新执行进度")
    expect(progress).to_contain_text("推理 · 执行成功 · 完成 5 / 5")
    expect(progress).to_contain_text("判分 · 执行失败 · 完成 4 / 5")
    expect(progress.locator('span[title*="2026-12-25T10:00:04Z"]').first).to_contain_text("结束")
    expect(progress).to_contain_text("本版截断 1 / 4 例")
    page.get_by_role("button", name="监控快照", exact=True).click()
    quality = page.get_by_role("region", name="报告执行质量")
    for value in ("0 / 5 · 0%", "未采集", "2 / 8 · 25%", "覆盖 8/10 次", "1 / 4 · 25%"):
        expect(quality).to_contain_text(value)
    assert "fixture-report?process=GPQA" in quality.get_by_role("link").get_attribute("href")
    jobs_view = page.locator(".monitor-jobs")
    rows = jobs_view.locator("summary")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("执行失败")
    second = rows.nth(1)
    for text in ["第 2 次", label, "1 个", "5 / 5", "已归档", "已回收"]:
        expect(second).to_contain_text(text)
    expect(second.locator(".run-status.success")).to_have_text(label)
    expect(jobs_view.locator("details[open]")).to_have_count(0)
    rows.first.click()
    first = jobs_view.locator("details[open]")
    expect(first).to_contain_text("推理 · 执行失败 · 完成 5 / 5")
    expect(first).to_contain_text("失败 1（超时 0）")
    first.screenshot(path=artifacts / f"inference-failure-{theme}-{last_status}.png")
    rows.first.click()
    second.hover()
    second.press("Enter")
    opened = jobs_view.locator("details[open]")
    expect(opened).to_have_count(1)
    expect(opened).to_contain_text("判分 · 执行失败 · 完成 4 / 5 · 失败 1（超时 1） · 取消 1")
    expect(opened).to_contain_text("a" * 40)
    expect(opened.locator(".monitor-output-path code")).to_have_text(
        [jobs[i]["environment"]["host_output_path"] for i in (2, 0)]
    )
    expect(opened.get_by_role("button", name="复制路径")).to_have_count(2)
    jobs_view.screenshot(path=artifacts / f"monitor-stages-{theme}-{last_status}.png")
    page.set_viewport_size({"width": 390, "height": 900})
    assert jobs_view.evaluate("el => el.scrollWidth <= el.clientWidth")
    jobs_view.screenshot(path=artifacts / f"monitor-jobs-{theme}-{last_status}.png")
    second.press("Space")
    expect(opened).to_have_count(0)
    page.get_by_role("button", name="查看原始数据").click()
    expect(page.get_by_test_id("monitor-raw")).to_contain_text("succeeded")
