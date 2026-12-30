"""Selected job, live refresh, historical fallback and both supported themes."""

import time
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize("theme", ["紫色", "金黄色"])
def test_route_views(browser_page, theme):
    page, origin, artifacts = browser_page
    base = "/evaluation-tasks/task"
    live = False
    checks = []
    jobs = [
        {
            "id": "job-1",
            "dataset": "GPQA",
            "round": 1,
            "repeat_index": 1,
            "repeat_count": 3,
            "state": "succeeded",
        },
        {
            "id": "job-2",
            "dataset": "GPQA",
            "round": 1,
            "repeat_index": 2,
            "repeat_count": 3,
            "state": "succeeded",
        },
        {
            "id": "job-3",
            "dataset": "MMMU-Pro",
            "round": 2,
            "repeat_index": 1,
            "repeat_count": 1,
            "state": "running",
        },
    ]

    def api(route):
        parsed = urlparse(route.request.url)
        path = parsed.path.split("/api/autoeval/v1", 1)[-1]
        data = []
        if path == "/auth/me":
            data = {
                "id": "fixture",
                "login": "fixture",
                "display_name": "验收用户",
                "role": "regular",
                "provider": "local",
            }
        elif path == "/system/capabilities":
            data = {"workspace_mode": "single", "foundation": True}
        elif path == base:
            data = {
                "id": "task",
                "state": "running",
                "run_mode": "exploration",
                "created_at": "2026-12-29T09:10:00Z",
                "snapshot": {
                    "parameters": {},
                    "sample_count": 5,
                    "remote_model": "example-chat",
                    "resource_kind": "customer_ssh",
                },
                "cleanup": {"state": "pending", "attempt_count": 0},
                "datasets": jobs,
                "report": None,
            }
        elif path == base + "/jobs":
            data = jobs
        elif path == base + "/rounds":
            data = {"rounds": []}
        elif path.endswith("/log"):
            data = {
                "state": "text",
                "source": "archive" if "job-3" not in path else "tool.log",
                "content": "工具日志 " + path.split("/")[-2] + (" 已更新" if live else ""),
                "start": 0,
                "end": 32,
                "size": 32,
                "sha256": "a" * 64,
            }
        elif path == base + "/route-events":
            job = parse_qs(parsed.query)["job_id"][0]
            data = [
                {
                    "job_id": job,
                    "kind": kind,
                    "created_at": "2026-12-29T09:11:06Z",
                    "seq": i,
                    "details": {
                        "source": "custom",
                        "model": "example-chat",
                        "service": "service-" + job,
                        "mode": "direct",
                    },
                }
                for i, kind in enumerate(
                    ["matched", "frozen", "routed", "dispatched"] if live else ["matched"]
                )
            ]
        elif path.endswith("/route-check"):
            job = path.split("/")[-2]
            checks.append(job)
            old = job == "job-1"
            mm = job == "job-3"
            rows = [
                ("model", "example-chat", "example-chat"),
                ("service", "service-A", "service-A"),
                ("dataset", "MMMU-Pro" if mm else "GPQA", "mmmu_pro" if mm else "GPQA_diamond"),
                ("max_tokens", 4096, 4096),
                ("concurrency", 8, 8 if mm else 1),
                ("temperature", 0.6, 0.6),
                ("top_p", 0.9, 0.9 if mm else None),
            ]
            data = {
                "source": "missing" if old else "live" if mm else "archive",
                "status": "pending" if old else "matched" if mm else "mismatch",
                "expected_samples": 5,
                "observed_samples": 0 if old else 5,
                "affected_samples": 0 if old or mm else 5,
                "requests": 0 if old else 5,
                "workers": [] if old else [8] if mm else [1],
                "send_errors": 0,
                "fields": [
                    {
                        "field": k,
                        "expected": v,
                        "actual": None if old else a,
                        "status": "pending"
                        if old or a is None
                        else "matched"
                        if v == a or k == "dataset"
                        else "mismatch",
                    }
                    for k, v, a in rows
                ],
            }
        route.fulfill(json={"data": data, "total": 0, "next_offset": None})

    page.set_default_timeout(6500)
    page.route("**/api/autoeval/v1/**", api)
    page.goto(origin + "/#run/task")
    page.get_by_role("button", name="外观设置", exact=True).click()
    page.get_by_role("dialog", name="外观设置").get_by_role("button", name=theme).press("Enter")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="执行日志", exact=True).click()
    section = page.get_by_role("region", name="执行日志", exact=True)
    select = section.get_by_label("执行作业")
    select.select_option("job-3")
    expect(section.get_by_text("工具日志 job-3", exact=True)).to_be_visible()
    start = time.monotonic()
    live = True
    expect(section.get_by_text("工具日志 job-3 已更新")).to_be_visible(timeout=10000)
    tool = time.monotonic() - start
    live = False
    section.get_by_role("button", name="平台执行日志").click()
    expect(section.get_by_text("配置匹配", exact=True)).to_be_visible()
    start = time.monotonic()
    live = True
    expect(section.get_by_text("作业派发", exact=True)).to_be_visible(timeout=10000)
    platform = time.monotonic() - start
    print("mock refresh seconds", theme, round(tool, 2), round(platform, 2))
    select.select_option("job-2")
    expect(section.get_by_text("service-job-2", exact=True).first).to_be_visible()
    tab = section.get_by_role("button", name="路由匹配校验")
    tab.focus()
    tab.press("Enter")
    expect(tab).to_have_attribute("aria-pressed", "true")
    table = section.get_by_role("table", name="路由参数比对")
    expect(table.get_by_text("GPQA_diamond")).to_be_visible()
    expect(table.get_by_role("row").filter(has_text="并发数量")).to_contain_text("不一致")
    expect(table.get_by_role("row").filter(has_text="top_p")).to_contain_text("待核验")
    selector = select.bounding_box()
    assert selector["y"] + selector["height"] < tab.bounding_box()["y"]
    assert section.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    section.screenshot(path=artifacts / ("route-" + theme + ".png"))
    select.select_option("job-1")
    expect(section.get_by_text("尚无可关联的推理证据")).to_be_visible()
    expect(table.get_by_text("GPQA_diamond")).to_have_count(0)
    section.get_by_role("button", name="AISBench 执行日志").click()
    expect(section.get_by_text("工具日志 job-1 已更新")).to_be_visible()
    page.set_viewport_size({"width": 420, "height": 900})
    select.select_option("job-3")
    expect(section.get_by_text("mmmu_pro", exact=True)).to_be_visible()
    expect(select).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    assert set(checks) == {"job-1", "job-2", "job-3"}
